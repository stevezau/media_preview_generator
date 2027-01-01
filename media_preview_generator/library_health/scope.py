"""Which libraries and features a health check should count, from a server's settings."""

from __future__ import annotations

import unicodedata
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from itertools import pairwise

from ..audio_jobs.settings import library_chosen
from ..config.paths import is_path_excluded
from ..loudness.settings import load_server_loudness, loudness_libraries
from ..markers.ownership import marker_libraries
from ..markers.settings import library_allowed, load_server
from ..path_mapping import local_folders
from ..processing.preview_sources import MOVIE_LIBRARY_KINDS
from ..servers.base import PHOTO_LIBRARY_KIND, Library, ServerConfig, ServerType, chapter_thumbnails_on
from ..servers.ownership import paths_in_libraries
from ..utils import normalise_server_path
from ..voice.settings import load_server_voice, voice_libraries
from .models import Cell, CellState, Feature, LibraryResult, error_reason

_NAMED_FOLDERS = 3
# A file name no real folder has: a probe called "x" would take a library saved as ".../x" for one of its files.
_PROBE = "\x01"


@dataclass(frozen=True)
class LibraryScope:
    """One library and, per feature, either None (count it) or a fixed cell."""

    library_id: str
    name: str
    kind: str | None
    is_movie_library: bool
    features: dict[Feature, Cell | None]

    @property
    def to_count(self) -> set[Feature]:
        """The features without a fixed cell."""
        return {feature for feature, fixed in self.features.items() if fixed is None}

    def cells(self, counted: Cell) -> dict[Feature, Cell]:
        """This library's cells: its fixed ones, and a copy of ``counted`` for every feature to be counted."""
        return {
            feature: replace(counted if fixed is None else fixed)  # copies: the counters fill them in
            for feature, fixed in self.features.items()
        }

    def uncounted(self, state: CellState, reason: str) -> LibraryResult:
        """The result of a library that couldn't be counted: every feature to be counted gets ``state``."""
        cells = self.cells(Cell(state, reason=error_reason(reason)))
        return LibraryResult(self.library_id, self.name, self.kind, 0, cells)


def library_scopes(cfg: ServerConfig, *, markers_error: str = "") -> list[LibraryScope]:
    """Work out what to count for each library of a server.

    Args:
        cfg: The server's saved configuration.
        markers_error: Why the Intro & Credits results can't be read; those features then get an ERROR cell.

    Returns:
        One scope per library; a feature mapped to None is to be counted, a Cell is its fixed state.
    """
    markers = load_server(cfg.markers, cfg.type.value)
    loudness = load_server_loudness(cfg) if cfg.type == ServerType.PLEX else None
    voice = load_server_voice(cfg) if cfg.type == ServerType.PLEX else None
    scopes: list[LibraryScope] = []
    for lib in cfg.libraries:
        is_movie = lib.kind in MOVIE_LIBRARY_KINDS
        features: dict[Feature, Cell | None] = {}

        if not lib.enabled:
            features[Feature.PREVIEWS] = Cell(CellState.OFF, reason="Previews are off for this library")
        else:
            features[Feature.PREVIEWS] = None

        if cfg.type != ServerType.PLEX:
            features[Feature.CHAPTERS] = Cell(CellState.NOT_APPLICABLE, reason="Plex only")
        elif not chapter_thumbnails_on(cfg):
            features[Feature.CHAPTERS] = Cell(CellState.OFF, reason="Chapter thumbnails are off for this server")
        elif not lib.enabled:
            # Chapter thumbnails are made by the preview job, so they follow the library's previews switch.
            features[Feature.CHAPTERS] = Cell(CellState.OFF, reason="Previews are off for this library")
        else:
            features[Feature.CHAPTERS] = None

        if loudness is None:
            features[Feature.LOUDNESS] = Cell(CellState.NOT_APPLICABLE, reason="Plex only")
        elif not loudness.enabled or not library_chosen(loudness, library_id=lib.id, kind=lib.kind):
            features[Feature.LOUDNESS] = Cell(CellState.OFF, reason="Loudness is off for this library")
        else:
            features[Feature.LOUDNESS] = None

        if voice is None:
            features[Feature.VOICE] = Cell(CellState.NOT_APPLICABLE, reason="Plex only")
        elif not voice.enabled or not library_chosen(voice, library_id=lib.id, kind=lib.kind):
            features[Feature.VOICE] = Cell(CellState.OFF, reason="Voice activity is off for this library")
        else:
            features[Feature.VOICE] = None

        markers_off = not markers.enabled or not library_allowed(
            markers, library_id=lib.id, library_name=lib.name, kind=lib.kind
        )
        off_reason = "Intro & Credits is off for this library"
        features[Feature.INTRO] = Cell(CellState.OFF, reason=off_reason) if markers_off else None
        features[Feature.CREDITS] = Cell(CellState.OFF, reason=off_reason) if markers_off else None
        if is_movie:
            features[Feature.INTRO] = Cell(CellState.NOT_APPLICABLE, reason="Films don't get intro markers")
        if lib.kind == PHOTO_LIBRARY_KIND:
            for feature in (Feature.CHAPTERS, Feature.INTRO, Feature.CREDITS, Feature.LOUDNESS, Feature.VOICE):
                features[feature] = Cell(CellState.NOT_APPLICABLE, reason="Movies and TV only")
        if markers_error:
            for feature in (Feature.INTRO, Feature.CREDITS):
                if features[feature] is None:
                    features[feature] = Cell(CellState.ERROR, reason=error_reason(markers_error))

        scopes.append(LibraryScope(lib.id, lib.name, lib.kind, is_movie, features))
    return scopes


def excluded(cfg: ServerConfig) -> Callable[[str], bool]:
    """A predicate for paths this server's exclude rules skip."""
    rules = cfg.exclude_paths
    return lambda path: is_path_excluded(path, rules)


def outside_folders(cfg: ServerConfig, paths: Collection[str]) -> dict[Feature, frozenset[str]]:
    """Per feature whose job matches files to libraries by their saved folders, the paths no such folder holds.

    Matched the way the jobs match, so a file counted as to do is one a job will take.

    Args:
        cfg: The server's saved configuration.
        paths: Local paths of the files.

    Returns:
        Intro and credits, and on Plex loudness and voice activity too, each with its uncovered paths.
    """

    def uncovered(libraries: list[Library]) -> frozenset[str]:
        return frozenset(paths) - paths_in_libraries(paths, replace(cfg, libraries=libraries))

    markers = uncovered(marker_libraries(cfg))
    outside = {Feature.INTRO: markers, Feature.CREDITS: markers}
    if cfg.type == ServerType.PLEX:
        outside[Feature.LOUDNESS] = uncovered(loudness_libraries(cfg))
        outside[Feature.VOICE] = uncovered(voice_libraries(cfg))
    return outside


# A folder as its root ("/", a drive, a "//server/share") and the names below it.
_Folder = tuple[str, tuple[str, ...]]


def _split_folder(path: str) -> _Folder:
    """``path`` in the form the exclude rules compare, so a folder put together from it works as a rule."""
    text = unicodedata.normalize("NFC", normalise_server_path(path))
    parts = [part for part in text.split("/") if part]
    if text.startswith("//"):
        return "//" + "/".join(parts[:2]), tuple(parts[2:])
    if text.startswith("/"):
        return "/", tuple(parts)
    if parts and parts[0].endswith(":"):
        return parts[0], tuple(parts[1:])
    return "", tuple(parts)


def _excludes(rule: str, path: str) -> bool:
    """Whether typing ``rule`` into Exclude paths would skip ``path``, as the jobs decide it."""
    return is_path_excluded(path, [{"value": rule, "type": "path"}])


def _inside_saved(folder: str, saved: Collection[str]) -> bool:
    """Whether ``folder`` is a saved library folder or lies in one."""
    # The matcher takes a rule of "/" to match nothing, but a library saved as "/" holds every folder.
    return any(held == "/" or _excludes(held, f"{folder}/{_PROBE}") for held in saved)


def _reaches_saved(folder: str, saved: Collection[str]) -> bool:
    """Whether excluding ``folder`` would skip files in a saved library folder."""
    return any(_excludes(folder, f"{held.rstrip('/')}/{_PROBE}") for held in saved)


def _cannot_retype(folder: str) -> bool:
    """Whether someone reading ``folder`` on the page could not type it back as a rule that means the same."""
    # The tooltip shows a run of spaces as one, and a saved rule loses the spaces at its ends.
    return any(
        part != part.strip() or any(a.isspace() and b.isspace() for a, b in pairwise(part))
        for part in folder.split("/")
    )


def name_folders(cfg: ServerConfig, paths: Collection[str]) -> tuple[tuple[str, ...], bool]:
    """A few folders that say where files are, each safe to type into Exclude paths.

    Args:
        cfg: The server's saved configuration.
        paths: Files outside the saved library folders.

    Returns:
        Up to three folders, the one with the most files first; True when there are more, or when some files are in
        no folder that can be named.
    """
    saved = [folder for library in cfg.libraries for folder in local_folders(library.remote_paths, cfg.path_mappings)]
    by_root: defaultdict[str, list[tuple[str, ...]]] = defaultdict(list)
    unnamed = 0
    for path in paths:
        root, parts = _split_folder(path)
        if parts:
            by_root[root].append(parts[:-1])
        else:
            unnamed += 1

    named: list[tuple[int, str]] = []

    def visit(root: str, folders: list[tuple[str, ...]]) -> None:
        nonlocal unnamed
        depth = 0
        for names in zip(*folders, strict=False):
            if len(set(names)) > 1:
                break
            depth += 1
        shared = folders[0][:depth]
        # A bare root is never worth excluding, so it is only ever split.
        if shared:
            folder = "/".join((root.rstrip("/"), *shared) if root else shared)
            if _inside_saved(folder, saved):
                unnamed += len(folders)
                return
            if not _reaches_saved(folder, saved) and not _cannot_retype(folder):
                named.append((len(folders), folder))
                return
        children: defaultdict[str, list[tuple[str, ...]]] = defaultdict(list)
        for parts in folders:
            if len(parts) > depth:
                children[parts[depth]].append(parts)
            else:
                unnamed += 1
        for child in children.values():
            visit(root, child)

    for root, folders in by_root.items():
        visit(root, folders)
    ranked = [folder for _count, folder in sorted(named, key=lambda item: (-item[0], item[1]))]
    return tuple(ranked[:_NAMED_FOLDERS]), len(ranked) > _NAMED_FOLDERS or unnamed > 0


def set_not_covered(cfg: ServerConfig, cells: Mapping[Feature, Cell], paths: Mapping[Feature, Collection[str]]) -> None:
    """Record on each cell the files its job skips for being outside the saved library folders."""
    for feature, skipped in paths.items():
        cell = cells[feature]
        cell.not_covered = len(skipped)
        cell.not_covered_folders, cell.not_covered_more_folders = name_folders(cfg, skipped)
