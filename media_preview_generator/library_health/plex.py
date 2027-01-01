"""Plex counters: previews, chapter thumbnails, loudness and intro/credits per library.

Reads Plex's own database read-only (one connection, a handful of queries) so a 100k-file library takes seconds. Without
database access (no Plex database node and no config folder) it falls back to Plex's API, which only knows previews.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, cast

from loguru import logger

from ..filesystem import filesystem_type, is_network_filesystem
from ..loudness import analyze
from ..loudness.plex_db import has_analysis
from ..loudness.undecodable import ffmpeg_identity, skipped_count_by_part_hash
from ..markers.publishers.plex_chapters import (
    other_version_refusal,
    own_chapter_starts,
)
from ..markers.publishers.plex_db import PlexMarkerPublisher
from ..markers.settings import load_server
from ..output.plex_bundle import PlexBundleAdapter
from ..path_mapping import path_to_canonical_local
from ..plex_db.database import LocalPlexDb
from ..plex_db.errors import PublishError
from ..plex_db.remote import RemotePlexDb, plex_database
from ..processing import plex_held_rereads
from ..processing.plex_refresh import queued_plex_refresh_paths
from ..servers.base import PHOTO_LIBRARY_KIND, MediaServer, ServerConfig
from ..servers.plex import PlexServer
from ..servers.plex_chapters import chapter_images_folder, chapter_manifest_path
from ..servers.plex_item_data import preview_flag_shown
from ..servers.plex_library import library_videos_key, whole_number
from ..voice.guard import create_voice_db
from ..voice.plex_db import mark_done, mark_of
from .disk import DiskLook, unseen_previews
from .markers_db import nfc_path
from .models import (
    Cell,
    CellState,
    CheckCancelled,
    Feature,
    LibraryResult,
    ServerResult,
    TodoFile,
    error_reason,
)
from .plex_rows import PHOTO_LIBRARY_CAPABILITY, PartRow, query_rows
from .scope import LibraryScope, excluded, library_scopes, outside_folders, set_not_covered

ACCESS_DIRECT = "Reads Plex's database directly"
ACCESS_NODE = "Reads Plex's database through the Plex database node"
ACCESS_API_ONLY = "No access to Plex's database"
NEEDS_DATABASE = "Needs access to Plex's database"

_DB_WAIT_S = 30.0
# The node build whose counts first include a Photo library's videos; named in the "update the node" message.
PHOTO_LIBRARY_AGENT_VERSION = "1.3.2"
_BIF_THREADS = 8
_BIF_CHUNK = 2000
_EPISODE = 4


@dataclass
class _Part:
    """One media part as read from Plex's database."""

    library_id: str
    item_id: int
    part_id: int
    path: str
    title: str
    bundle_hash: str
    extra_data: str
    media_id: int = 0
    bif_ok: bool = False
    bif_unseen: str = ""  # why the BIF couldn't be looked for; empty when bif_ok is an answer


@dataclass
class _Chapters:
    """One item's chapters: how many, (index, start ms) of each one Plex has no thumbnail for, and the version rule's
    input."""

    count: int
    missing: list[tuple[int, int]]
    starts: list[int] | None = None  # None for a single-version title, or from a node that predates the rule
    shown_from: set[int] = field(default_factory=set)  # media ids Plex's chapter thumbnails point at


@dataclass
class _PlexRows:
    """Everything the database queries returned, so the connection can close before any file is touched."""

    parts: list[PartRow]
    audio_counts: dict[int, int]
    loudness_streams: dict[int, list[str | None]]
    undecodable: dict[str, int] = field(default_factory=dict)
    markers: dict[int, set[str]] = field(default_factory=dict)
    chapters: dict[int, _Chapters] = field(default_factory=dict)
    durations: dict[int, int] = field(default_factory=dict)
    media_by_item: dict[int, set[int]] = field(default_factory=dict)


def _open_db(cfg: ServerConfig) -> LocalPlexDb | RemotePlexDb | None:
    """This server's Plex database: the local file, or its Plex database node when one is set up.

    None without a Plex config folder: the previews and chapter counts read Plex's bundles there, whichever side runs
    the database queries.
    """
    db = plex_database(
        load_server(cfg.markers, "plex"),
        path_provider=lambda: PlexMarkerPublisher.db_path_for(cfg),
        label=cfg.name or "",
    )
    if (cfg.output or {}).get("plex_config_folder"):
        return db
    return None


def _node_refusal(db: RemotePlexDb) -> str:
    """Why the node can't run the counts ("update the node", "can't reach it"), or "" when it can."""
    try:
        db.node_machine_identifier()
    except PublishError as exc:
        return error_reason(exc)
    return ""


def _network_share(cfg: ServerConfig) -> str | None:
    """The filesystem type when Plex's database is on a network share, else None.

    SQLite can't read a database in WAL mode over a network share: on Docker Desktop's 9p mount of a Windows folder it
    can't map the ``-shm`` file and fails with "disk I/O error", and over NFS or SMB it could read an inconsistent view.
    """
    path = PlexMarkerPublisher.db_path_for(cfg)
    if not path:
        return None
    fs_type = filesystem_type(os.path.realpath(path))
    return fs_type if is_network_filesystem(fs_type) else None


def count_plex(
    cfg: ServerConfig,
    server: MediaServer,
    *,
    nothing_found: dict[str, set[Feature]],
    cancel_check: Callable[[], bool],
    progress: Callable[[str, int, int], None],
    unreadable: Mapping[Feature, frozenset[str]] | None = None,
    markers_error: str = "",
    older: Mapping[Feature, frozenset[str]] | None = None,
    kept_items: Mapping[Feature, frozenset[str]] | None = None,
) -> ServerResult:
    """Count previews, loudness and intro/credits for every library of a Plex server.

    Args:
        cfg: The server's saved configuration.
        server: The live server client (used only when Plex's database can't be read).
        nothing_found: Canonical path -> features whose marker search ended with nothing (from markers.db).
        cancel_check: Returns True when the user cancelled the check.
        progress: Called as ``progress(step, done, total)``.
        unreadable: Per feature, the paths a job found it can never do (``failures.unreadable_paths``); counted as
            "can't" rather than to do.
        markers_error: Why ``nothing_found`` couldn't be read; intro and credits are then errors, not counts.
        older: Per intro/credits feature, the paths whose answer an earlier version made (``markers_db.older_answers``).
        kept_items: Per intro/credits feature, the item ids that show this server's own marker
            (``markers_db.kept_items``); their files never count as older.

    Returns:
        The server's per-library cells and the files still to do.

    Raises:
        CheckCancelled: ``cancel_check`` returned True.
    """
    db = _open_db(cfg)
    # A node checks its own disk; this app's view of the database path only matters when it opens the file itself.
    share = _network_share(cfg) if isinstance(db, LocalPlexDb) else None
    refused = _node_refusal(db) if isinstance(db, RemotePlexDb) else ""
    if db is not None and share is None and not refused:
        libraries, todo = _count_from_db(
            cfg,
            server,
            db,
            library_scopes(cfg, markers_error=markers_error),
            nothing_found=nothing_found,
            cancel_check=cancel_check,
            progress=progress,
            unreadable=unreadable,
            older=older,
            kept_items=kept_items,
        )
        access = ACCESS_NODE if isinstance(db, RemotePlexDb) else ACCESS_DIRECT
    else:
        unavailable, access = NEEDS_DATABASE, ACCESS_API_ONLY
        if refused:
            logger.warning("Library Health: the Plex database node for {} can't count: {}", cfg.name, refused)
            unavailable = refused
        elif share:
            logger.warning(
                "Library Health: Plex's database on {} is on a network share ({}); counting previews through Plex's API",
                cfg.name,
                share,
            )
            unavailable = f"Can't read Plex's database over a network share ({share})"
            access = f"Plex's database is on a network share ({share}), so only previews are counted"
        libraries, todo = _count_from_api(
            cfg,
            server,
            library_scopes(cfg),
            unavailable=unavailable,
            cancel_check=cancel_check,
            progress=progress,
            unreadable=unreadable,
        )
    return ServerResult(
        server_id=cfg.id, name=cfg.name, type=cfg.type.value, libraries=libraries, todo=todo, access=access
    )


def _episode_title(show: str | None, season_index: int | None, index: int | None, title: str | None) -> str:
    return f"{show} S{season_index or 0:02d}E{index or 0:02d}: {title}"


def _find_bif(plex_config_folder: str, bundle_hash: str, look: DiskLook) -> tuple[bool, str]:
    """``(the BIF is there, why it couldn't be looked for)``."""
    try:
        return os.stat(PlexBundleAdapter.bundle_bif_path(plex_config_folder, bundle_hash)).st_size > 0, ""
    except OSError as exc:
        return False, look.why_unseen(os.path.join(plex_config_folder, "Media", "localhost"), exc)


def _section_ids(scopes: list[LibraryScope]) -> list[int]:
    """Plex section ids of the libraries with anything to count."""
    ids = []
    for scope in scopes:
        if scope.to_count and scope.library_id.isdigit():
            ids.append(int(scope.library_id))
    return ids


def _parse_missing(text: str | None) -> list[tuple[int, int]]:
    missing = []
    for entry in (text or "").split(","):
        index, _, start = entry.partition(":")
        try:
            missing.append((int(index), int(start)))
        except ValueError:
            continue
    return missing


def _rows_from(raw: Mapping[str, Iterable[Sequence[Any]]], undecodable: dict[str, int]) -> _PlexRows:
    """The queries' rows (``plex_rows.query_rows``' cursors here, or a Plex database node's lists) as lookups.

    Raises:
        ValueError: A node sent rows in another shape.
    """
    try:
        loudness_streams: dict[int, list[str | None]] = defaultdict(list)
        for part_id, extra in raw["loudness_streams"]:
            loudness_streams[part_id].append(extra)
        rows = _PlexRows(
            [PartRow._make(row) for row in raw["parts"]],
            {part_id: count for part_id, count in raw["audio_counts"]},
            loudness_streams,
            undecodable,
        )
        for item_id, text in raw["markers"]:
            rows.markers.setdefault(item_id, set()).add(text)
        for item_id, count, missing in raw["chapters"]:
            rows.chapters[item_id] = _Chapters(count, _parse_missing(missing))
        # Absent from a Plex database node that predates the version rule: those titles keep today's count.
        for item_id, starts, shown_from in raw.get("chapter_versions", ()):
            chapters = rows.chapters.get(item_id)
            if chapters is not None:
                chapters.starts = [int(start) for start in (starts or "").split(",") if start]
                chapters.shown_from = {
                    int(media_id) for media_id in (shown_from or "").split(",") if media_id.isdigit()
                }
        for part_row in rows.parts:
            rows.media_by_item.setdefault(part_row.item_id, set()).add(part_row.media_id)
        rows.durations = {item_id: duration for item_id, duration in raw["durations"] if duration}
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Library Health rows in an unexpected shape: {exc}") from exc
    return rows


def _read_rows(
    db: LocalPlexDb | RemotePlexDb,
    section_ids: list[int],
    *,
    want_markers: bool,
    want_chapters: bool,
    machine_identifier: str = "",
) -> _PlexRows:
    # In the image this is always the bundled analyser the loudness job uses; outside it a custom ffmpeg_path makes
    # Health conservative (skips recorded by another ffmpeg don't count), never optimistic.
    ffmpeg = ffmpeg_identity(analyze.resolve_ffmpeg("ffmpeg"))
    deadline = time.monotonic() + _DB_WAIT_S
    if isinstance(db, RemotePlexDb):
        raw = db.library_health_rows(
            section_ids,
            want_markers=want_markers,
            want_chapters=want_chapters,
            deadline=deadline,
            machine_identifier=machine_identifier,
        )
        return _rows_from(raw, skipped_count_by_part_hash(ffmpeg))
    with db.database(read_only=True, deadline=deadline) as conn:
        queries = query_rows(conn, section_ids, want_markers=want_markers, want_chapters=want_chapters)
        return _rows_from(queries, skipped_count_by_part_hash(ffmpeg))


def _loudness_done(part_id: int, part_hash: str, rows: _PlexRows) -> bool:
    """Every audio stream of the part carries a complete result of this app's analysis or is known to be one it can't
    measure."""
    passing = 0
    for extra in rows.loudness_streams.get(part_id, ()):
        try:
            if has_analysis(extra):
                passing += 1
        except PublishError:
            continue
    # >=: a stream recorded as unmeasurable could later gain loudness data.
    return passing + rows.undecodable.get(part_hash, 0) >= rows.audio_counts[part_id]


def _read_voice_blobs(cfg: ServerConfig, server: MediaServer) -> tuple[frozenset[int], str]:
    """The ids of the parts that have a voice activity blob, or ``(empty, why not)``. One read for the whole server."""
    try:
        db = create_voice_db(cfg, server)
        return db.blob_part_ids(deadline=time.monotonic() + _DB_WAIT_S), ""
    except (PublishError, sqlite3.Error, ValueError) as exc:
        logger.warning("Library Health: could not read Plex's voice activity on {}: {}", cfg.name, exc)
        return frozenset(), error_reason(exc) or "Can't read Plex's voice activity"


def _voice_done(part: _Part, blobs: frozenset[int]) -> bool:
    """Plex's voice activity mark is at this app's version and the part has its blob (a mark alone isn't done)."""
    try:
        return part.part_id in blobs and mark_done(mark_of(part.extra_data))
    except PublishError:
        return False


def _chapter_manifest_state(folder: str, part: _Part, missing: set[int]) -> str:
    """Refine a to-do from this app's chapter manifest (``todo``, ``done`` or ``cant_do``).

    The manifest sits in the file's bundle, which Plex names after the file's content, so it describes this file
    (as the chapter step reads it). It records files the chapter step gave up on (unsupported, or a failure it won't
    retry until the content changes) and chapters that start after the video really ends, which Plex's duration can
    miss.
    """
    if not part.bundle_hash:
        return "todo"
    try:
        # A hash Plex can't have stored raises ValueError too: no manifest to read.
        manifest_path = chapter_manifest_path(chapter_images_folder(folder, part.bundle_hash))
        manifest = json.loads(manifest_path.read_text())
        if not isinstance(manifest, dict):
            return "todo"
    except (OSError, ValueError):
        return "todo"
    if any(isinstance(manifest.get(key), str) and manifest[key] for key in ("unsupported", "failed")):
        return "cant_do"
    images = manifest.get("images")
    if isinstance(images, dict) and all(
        isinstance(images.get(str(index)), dict) and images[str(index)].get("past_end") is True for index in missing
    ):
        return "done"
    return "todo"


def _chapter_state(folder: str, part: _Part, rows: _PlexRows, parts_per_media: Counter[int]) -> str:
    """Whether a part's chapter thumbnails are ``none`` (no chapters), ``done``, ``cant_do`` or ``todo``."""
    chapters = rows.chapters.get(part.item_id)
    if chapters is None:
        return "none"
    if parts_per_media[part.media_id] > 1:
        return "cant_do"  # the chapter step skips a version split into several files
    duration = rows.durations.get(part.item_id)
    needed = {index for index, start in chapters.missing if duration is None or start < duration}
    if not needed:
        # Every chapter starting after the video ends leaves no frame to show: the chapter step fails those.
        return "cant_do" if len(chapters.missing) >= chapters.count else "done"
    other_versions = rows.media_by_item.get(part.item_id, set()) - {part.media_id}
    if other_versions and chapters.starts is not None:
        # The chapter step refuses a title Plex shows from another version; it would never finish these.
        if other_version_refusal(
            part.media_id, other_versions, chapters.shown_from, own_chapter_starts(part.extra_data), chapters.starts
        ):
            return "cant_do"
    return _chapter_manifest_state(folder, part, needed)


def _build_parts(cfg: ServerConfig, rows: _PlexRows, scopes: list[LibraryScope]) -> dict[str, list[_Part]]:
    is_excluded = excluded(cfg)
    known = {scope.library_id for scope in scopes}
    by_library: dict[str, list[_Part]] = defaultdict(list)
    for row in rows.parts:
        library_id = str(row.section_id)
        if library_id not in known:
            continue
        path = path_to_canonical_local(row.file or "", cfg.path_mappings)
        if is_excluded(path):
            continue
        title = row.title or ""
        if row.metadata_type == _EPISODE:
            title = _episode_title(row.show, row.season_index, row.episode_number, row.title)
        by_library[library_id].append(
            _Part(
                library_id,
                row.item_id,
                row.part_id,
                path,
                title,
                row.bundle_hash or "",
                row.extra_data or "",
                row.media_id,
            )
        )
    return by_library


def _stat_bifs(
    folder: str,
    wanted: list[_Part],
    *,
    cancel_check: Callable[[], bool],
    progress: Callable[[str, int, int], None],
) -> None:
    """Set ``bif_ok`` and ``bif_unseen`` on each part; BIFs are on local disk so a small thread pool is enough."""
    look = DiskLook()
    total = len(wanted)
    with ThreadPoolExecutor(_BIF_THREADS) as pool:
        for start in range(0, total, _BIF_CHUNK):
            if cancel_check():
                raise CheckCancelled()
            progress("Checking previews", start, total)
            chunk = wanted[start : start + _BIF_CHUNK]
            found = pool.map(lambda p: _find_bif(folder, p.bundle_hash, look), chunk)
            for part, (ok, unseen) in zip(chunk, found, strict=True):
                part.bif_ok, part.bif_unseen = ok, unseen
    progress("Checking previews", total, total)


def _tally_library(
    scope: LibraryScope,
    parts: list[_Part],
    rows: _PlexRows,
    nothing_found: dict[str, set[Feature]],
    *,
    cfg: ServerConfig,
    folder: str = "",
    parts_per_media: Counter[int] | None = None,
    waiting_paths: frozenset[str] = frozenset(),
    unreadable: Mapping[Feature, frozenset[str]] | None = None,
    voice_blobs: frozenset[int] = frozenset(),
    voice_unavailable: str = "",
    older: Mapping[Feature, frozenset[str]] | None = None,
    kept_items: Mapping[Feature, frozenset[str]] | None = None,
    outside: Mapping[Feature, frozenset[str]] | None = None,
) -> tuple[LibraryResult, list[TodoFile]]:
    unreadable = unreadable or {}
    outside = outside or {}
    older = older or {}
    kept_items = kept_items or {}
    cells = scope.cells(Cell(CellState.COUNTED))
    counted = scope.to_count
    if voice_unavailable and Feature.VOICE in counted:
        counted.discard(Feature.VOICE)
        cells[Feature.VOICE] = Cell(CellState.UNAVAILABLE, reason=voice_unavailable)
    if Feature.PREVIEWS in counted:
        unseen = [part.bif_unseen for part in parts if part.bif_unseen]
        failed = unseen_previews(unseen, len(parts), library=scope.name, server=cfg.name)
        if failed is not None:
            counted.discard(Feature.PREVIEWS)
            cells[Feature.PREVIEWS] = failed
    todo: list[TodoFile] = []
    not_covered: defaultdict[Feature, list[str]] = defaultdict(list)

    def add_todo(feature: Feature, part: _Part, *, not_showing: bool = False) -> None:
        todo.append(TodoFile(feature, part.path, part.title, str(part.item_id), not_showing, scope.library_id))

    def add_unfinished(feature: Feature, part: _Part) -> None:
        if part.path in outside.get(feature, ()):
            not_covered[feature].append(part.path)
        else:
            add_todo(feature, part)

    for part in parts:
        if Feature.PREVIEWS in counted:
            cell = cells[Feature.PREVIEWS]
            cell.total += 1
            if part.bif_ok:
                cell.done += 1
                if not preview_flag_shown(part.extra_data):
                    if nfc_path(part.path) in waiting_paths:
                        cell.waiting += 1
                    else:
                        cell.not_showing += 1
                        add_todo(Feature.PREVIEWS, part, not_showing=True)
            elif nfc_path(part.path) in unreadable.get(Feature.PREVIEWS, ()):
                cell.cant_do += 1
            else:
                add_todo(Feature.PREVIEWS, part)
        if Feature.CHAPTERS in counted:
            cell = cells[Feature.CHAPTERS]
            cell.total += 1
            chapter_state = _chapter_state(folder, part, rows, parts_per_media or Counter())
            if chapter_state == "done":
                cell.done += 1
            elif chapter_state == "none":
                cell.nothing_found += 1
            # Chapter thumbnails come from the same decode as previews: a video no job could read can't have them.
            elif chapter_state == "cant_do" or nfc_path(part.path) in unreadable.get(Feature.PREVIEWS, ()):
                cell.cant_do += 1
            else:
                add_todo(Feature.CHAPTERS, part)
        if Feature.LOUDNESS in counted and rows.audio_counts.get(part.part_id):
            cell = cells[Feature.LOUDNESS]
            cell.total += 1
            if _loudness_done(part.part_id, part.bundle_hash, rows):
                cell.done += 1
            elif nfc_path(part.path) in unreadable.get(Feature.LOUDNESS, ()):
                cell.cant_do += 1
            else:
                add_unfinished(Feature.LOUDNESS, part)
        if Feature.VOICE in counted and rows.audio_counts.get(part.part_id):
            cell = cells[Feature.VOICE]
            cell.total += 1
            if _voice_done(part, voice_blobs):
                cell.done += 1
            elif nfc_path(part.path) in unreadable.get(Feature.VOICE, ()):
                cell.cant_do += 1
            else:
                add_unfinished(Feature.VOICE, part)
        for feature in (Feature.INTRO, Feature.CREDITS):
            if feature not in counted:
                continue
            cell = cells[feature]
            cell.total += 1
            key = nfc_path(part.path)
            if feature.value in rows.markers.get(part.item_id, ()):
                cell.done += 1
            elif feature in nothing_found.get(key, ()):
                cell.nothing_found += 1
            else:
                if key in unreadable.get(feature, ()):
                    cell.cant_do += 1
                else:
                    add_unfinished(feature, part)
                continue
            # A redo skips a file no saved folder holds, so counting it would never clear.
            if part.path not in outside.get(feature, ()):
                cell.older += key in older.get(feature, ()) and str(part.item_id) not in kept_items.get(feature, ())
    set_not_covered(cfg, cells, not_covered)
    return LibraryResult(scope.library_id, scope.name, scope.kind, len(parts), cells), todo


def _count_from_db(
    cfg: ServerConfig,
    server: MediaServer,
    db: LocalPlexDb | RemotePlexDb,
    scopes: list[LibraryScope],
    *,
    nothing_found: dict[str, set[Feature]],
    cancel_check: Callable[[], bool],
    progress: Callable[[str, int, int], None],
    unreadable: Mapping[Feature, frozenset[str]] | None = None,
    older: Mapping[Feature, frozenset[str]] | None = None,
    kept_items: Mapping[Feature, frozenset[str]] | None = None,
) -> tuple[list[LibraryResult], list[TodoFile]]:
    if cancel_check():
        raise CheckCancelled()
    section_ids = _section_ids(scopes)
    if not section_ids:
        return [
            LibraryResult(scope.library_id, scope.name, scope.kind, 0, scope.cells(Cell(CellState.COUNTED)))
            for scope in scopes
        ], []
    want_markers = any(
        scope.features.get(feature) is None for scope in scopes for feature in (Feature.INTRO, Feature.CREDITS)
    )
    want_chapters = any(scope.features.get(Feature.CHAPTERS) is None for scope in scopes)
    progress("Reading Plex's database", 0, 0)
    try:
        rows = _read_rows(
            db,
            section_ids,
            want_markers=want_markers,
            want_chapters=want_chapters,
            machine_identifier=str(getattr(cfg, "server_identity", None) or ""),
        )
    except (PublishError, sqlite3.Error, ValueError) as exc:
        logger.warning("Library Health: could not read Plex's database on {}: {}", cfg.name, exc)
        return [scope.uncounted(CellState.ERROR, str(exc)) for scope in scopes], []

    by_library = _build_parts(cfg, rows, scopes)
    folder = str(cfg.output["plex_config_folder"])
    wanted = [
        part
        for scope in scopes
        if scope.features.get(Feature.PREVIEWS) is None
        for part in by_library.get(scope.library_id, ())
        if part.bundle_hash
    ]
    _stat_bifs(folder, wanted, cancel_check=cancel_check, progress=progress)
    parts_per_media = Counter(row.media_id for row in rows.parts)
    voice_blobs, voice_unavailable = (
        _read_voice_blobs(cfg, server)
        if any(scope.features.get(Feature.VOICE) is None for scope in scopes)
        else (frozenset(), "")
    )
    asked = plex_held_rereads.held_paths(cfg.id) | queued_plex_refresh_paths(cfg.id)
    waiting_paths = frozenset(nfc_path(path) for path in asked)

    # Asked after the rows: their answer lists what the node can do.
    photo_needs_newer_node = isinstance(db, RemotePlexDb) and not db.can(PHOTO_LIBRARY_CAPABILITY)
    libraries: list[LibraryResult] = []
    todo: list[TodoFile] = []
    for scope in scopes:
        if photo_needs_newer_node and scope.kind == PHOTO_LIBRARY_KIND:
            reason = f"Update the Plex database node to {PHOTO_LIBRARY_AGENT_VERSION} to count this library"
            libraries.append(scope.uncounted(CellState.UNAVAILABLE, reason))
            continue
        try:
            library_parts = by_library.get(scope.library_id, [])
            result, library_todo = _tally_library(
                scope,
                library_parts,
                rows,
                nothing_found,
                cfg=cfg,
                folder=folder,
                parts_per_media=parts_per_media,
                waiting_paths=waiting_paths,
                unreadable=unreadable,
                voice_blobs=voice_blobs,
                voice_unavailable=voice_unavailable,
                older=older,
                kept_items=kept_items,
                outside=outside_folders(cfg, [part.path for part in library_parts]),
            )
        except Exception as exc:  # one library failing must not hide the others
            logger.warning("Library Health: could not count {} on {}: {}", scope.name, cfg.name, exc)
            libraries.append(scope.uncounted(CellState.ERROR, str(exc)))
            continue
        libraries.append(result)
        todo.extend(library_todo)
    return libraries, todo


def _count_from_api(
    cfg: ServerConfig,
    server: MediaServer,
    scopes: list[LibraryScope],
    *,
    unavailable: str,
    cancel_check: Callable[[], bool],
    progress: Callable[[str, int, int], None],
    unreadable: Mapping[Feature, frozenset[str]] | None = None,
) -> tuple[list[LibraryResult], list[TodoFile]]:
    is_excluded = excluded(cfg)
    no_preview_possible = (unreadable or {}).get(Feature.PREVIEWS, frozenset())
    libraries: list[LibraryResult] = []
    todo: list[TodoFile] = []
    for number, scope in enumerate(scopes):
        if cancel_check():
            raise CheckCancelled()
        progress("Checking previews", number, len(scopes))
        cells = scope.cells(Cell(CellState.UNAVAILABLE, reason=error_reason(unavailable)))
        total = 0
        if scope.features.get(Feature.PREVIEWS) is None:
            cell = Cell(CellState.COUNTED)
            library_todo: list[TodoFile] = []
            try:
                kind = "movie" if scope.is_movie_library else "episode"
                if scope.kind == PHOTO_LIBRARY_KIND:
                    kind = PHOTO_LIBRARY_KIND
                key = library_videos_key(scope.library_id, kind, sort="addedAt:desc")
                for video in cast(PlexServer, server).listing_videos(key, cancel_check=cancel_check):
                    if cancel_check():
                        raise CheckCancelled()
                    title = (
                        _episode_title(
                            video.get("grandparentTitle"),
                            whole_number(video.get("parentIndex")),
                            whole_number(video.get("index")),
                            video.get("title"),
                        )
                        if video.get("type") == "episode"
                        else video.get("title") or ""
                    )
                    for part in video.findall("Media/Part"):
                        path = path_to_canonical_local(part.get("file") or "", cfg.path_mappings)
                        if is_excluded(path):
                            continue
                        cell.total += 1
                        if part.get("indexes") == "sd":
                            cell.done += 1
                        elif nfc_path(path) in no_preview_possible:
                            cell.cant_do += 1
                        else:
                            library_todo.append(
                                TodoFile(
                                    Feature.PREVIEWS, path, title, video.get("ratingKey") or "", False, scope.library_id
                                )
                            )
                total = cell.total
                cells[Feature.PREVIEWS] = cell
                todo.extend(library_todo)
            except CheckCancelled:
                raise
            except Exception as exc:  # one library failing must not hide the others
                # A cancel while waiting to try a page again ends as that page's error.
                if cancel_check():
                    raise CheckCancelled() from exc
                logger.warning("Library Health: could not count {} on {}: {}", scope.name, cfg.name, exc)
                cells[Feature.PREVIEWS] = Cell(CellState.ERROR, reason=error_reason(exc))
        libraries.append(LibraryResult(scope.library_id, scope.name, scope.kind, total, cells))
    return libraries, todo
