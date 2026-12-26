"""Which libraries and features a health check should count, from a server's settings."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from ..audio_jobs.settings import library_chosen
from ..config.paths import is_path_excluded
from ..loudness.settings import load_server_loudness
from ..markers.settings import library_allowed, load_server
from ..processing.preview_sources import MOVIE_LIBRARY_KINDS
from ..servers.base import PHOTO_LIBRARY_KIND, ServerConfig, ServerType, chapter_thumbnails_on
from ..voice.settings import load_server_voice
from .models import Cell, CellState, Feature, LibraryResult, error_reason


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
