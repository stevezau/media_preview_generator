"""Register complete external chapter images using Plex's existing chapter rows.

The local writer and the Plex database node use the same guarded transaction. No chapters
are created: chapterless and unindexed items stay distinct. Plex keeps one chapter list
per title, so with several versions one owner version supplies its thumbnails; a version
split into several files is unsupported.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import Any

from loguru import logger
from PIL import Image

from ..fs import PROC_MOUNTINFO
from ..settings import load_server
from .base import Capability, CapabilityReport, DatabaseBusyError, PublishError
from .plex_db import (
    MIN_PMS_LABEL,
    NEWER_PLEX_HINT,
    WORKER_BUSY_TIMEOUT_S,
    LocalPlexDb,
    beside_another_plex,
    is_supported_pms_version,
    node_wording,
    plex_db_path,
    plex_machine_identifier,
    pms_version_refusal,
    publish_error_from_sqlite,
    raise_unless_ready,
    report_of_failure,
)
from .plex_remote import (
    ANSWER_GRACE_S,
    CHAPTERS_WAIT_FOR_THE_NODE,
    PING_TIMEOUT_S,
    AgentClient,
    AgentError,
    node_connection,
    node_refusal,
    report_from_json,
    saved_server_node_id,
)

CHAPTER_CAPABILITY = "chapters_v1"
CHAPTERS_AGENT_VERSION = "1.1.0"  # the Plex database node version that first ran chapter thumbnails
# Chapters are read and registered by a job's worker, which previews need, and a failed attempt is retried: every
# database wait here is a worker's.
_DB_WAIT_S = WORKER_BUSY_TIMEOUT_S
MAX_CHAPTERS = 1000
MAX_JPEG_BYTES = 16 * 1024 * 1024
_HASH = re.compile(r"[0-9a-f]{40}\Z")
# A bundle hash as a folder name: Plex puts a small file's size (under 65536) before the 40 hex digits.
_BUNDLE_FOLDER_HASH = re.compile(r"[0-9]{0,5}[0-9a-f]{40}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_THUMB_MEDIA_ID = re.compile(r"/library/media/(\d+)/chapterImages/")
_OUR_URL_MARK = "?mpgChapter="
_SERVER_CHANGED = "Connected Plex server changed during chapter generation"

# A library check asks the same two questions of every file: "which Plex is this?" and "is its database usable?".
# Read-only checks may reuse a recent answer; anything that writes asks again.
_RECENT_CHECK_TTL_S = 60.0
_recent_lock = threading.Lock()
_recent_identity: weakref.WeakKeyDictionary[Any, tuple[float, str, str]] = weakref.WeakKeyDictionary()
_recent_database_checks: dict[tuple[str, str, str], float] = {}


def _valid_bundle_hash(bundle_hash: str, source_size: int) -> bool:
    """Plex prefixes small-file hashes with their decimal size (output.plex_hash)."""
    if source_size < 65_536:
        prefix = str(source_size)
        return bundle_hash.startswith(prefix) and bool(_HASH.fullmatch(bundle_hash[len(prefix) :]))
    return bool(_HASH.fullmatch(bundle_hash))


class ChapterCode(str, Enum):
    """What a chapter refusal means for the file: skipped, waiting, retried or failed. The values go over the wire."""

    REGISTRATION = "registration"
    UNSUPPORTED = "unsupported"
    UNSUPPORTED_SOURCE = "unsupported_source"
    PENDING_INDEX = "pending_index"
    SEVERAL_ITEMS = "several_items"
    NO_CHAPTERS = "no_chapters"
    OTHER_VERSION = "other_version"
    SOURCE_CHANGED = "source_changed"

    @classmethod
    def from_wire(cls, value: object) -> ChapterCode:
        """The code a Plex database node sent; ``REGISTRATION`` for none or one this app doesn't know."""
        try:
            return cls(value)
        except ValueError:
            return cls.REGISTRATION


class ChapterError(PublishError):
    """A chapter refusal with a stable retry classification."""

    def __init__(
        self, message: str, *, code: ChapterCode | str = ChapterCode.REGISTRATION, state: Capability | None = None
    ) -> None:
        super().__init__(message, state=state)
        self.code = ChapterCode(code)


@dataclass(frozen=True)
class Chapter:
    """One existing Plex chapter, including the optimistic-concurrency identity."""

    index: int
    start_ms: int
    end_ms: int
    thumb_url: str
    row_id: int
    tag_id: int


@dataclass(frozen=True)
class ChapterTarget:
    """Exact indexed source and chapter rows read before generating any images."""

    rating_key: int
    media_id: int
    part_id: int
    bundle_hash: str
    source_path: str
    source_size: int
    source_updated_at: int | None
    chapters: tuple[Chapter, ...]
    machine_identifier: str
    # Plex has analysed this part (duration and audio/video streams recorded); chapters are written at that step, so
    # only then does an empty chapter list mean "no chapters". A backend that can't tell leaves it False. Derived, so
    # not part of the snapshot's identity: an app older than this field sends none, and register's whole-snapshot
    # comparison must not read that as Plex having changed the source.
    analysed: bool = field(default=False, compare=False)


def _target_changes(before: ChapterTarget, after: ChapterTarget) -> tuple[str, ...]:
    """Describe optimistic-concurrency changes without exposing source values."""
    changed = [
        field.name
        for field in fields(ChapterTarget)
        if field.name not in {"chapters", "analysed"}  # prose-ok: a field name and wire key
        and getattr(before, field.name) != getattr(after, field.name)
    ]
    if len(before.chapters) != len(after.chapters):
        changed.append("chapters.count")
    else:
        changed.extend(
            f"chapters.{field.name}"
            for field in fields(Chapter)
            if any(
                getattr(left, field.name) != getattr(right, field.name)
                for left, right in zip(before.chapters, after.chapters, strict=True)
            )
        )
    return tuple(changed)


def target_to_json(target: ChapterTarget) -> dict:
    """Serialize a snapshot for the fixed node protocol."""
    return asdict(target)


def _integer(value: Any, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError("Expected a nonnegative whole number")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Expected text")
    return value


def target_from_json(raw: Any) -> ChapterTarget:
    """Reject malformed wire snapshots before opening the database."""
    if not isinstance(raw, dict) or not isinstance(raw.get("chapters"), list | tuple):
        raise ValueError("Expected a chapter snapshot")
    if len(raw["chapters"]) > MAX_CHAPTERS:
        raise ValueError("Too many chapters")
    chapters = tuple(
        Chapter(
            _integer(c["index"], minimum=1),
            _integer(c["start_ms"]),
            _integer(c["end_ms"]),
            _text(c["thumb_url"]),
            _integer(c["row_id"], minimum=1),
            _integer(c["tag_id"], minimum=1),
        )
        for c in raw["chapters"]
    )
    target = ChapterTarget(
        _integer(raw["rating_key"], minimum=1),
        _integer(raw["media_id"], minimum=1),
        _integer(raw["part_id"], minimum=1),
        _text(raw["bundle_hash"]),
        _text(raw["source_path"]),
        _integer(raw["source_size"]),
        None if raw["source_updated_at"] is None else _integer(raw["source_updated_at"]),
        chapters,
        _text(raw["machine_identifier"]),
        raw.get("analysed") is True,  # prose-ok: a field name and wire key
    )
    if (
        not _valid_bundle_hash(target.bundle_hash, target.source_size)
        or not target.machine_identifier
        or not target.source_path
    ):
        raise ValueError("Invalid source identity")
    if [c.index for c in chapters] != list(range(1, len(chapters) + 1)):
        raise ValueError("Chapter indexes must be consecutive and start at one")
    for chapter in chapters:
        if chapter.end_ms < chapter.start_ms:
            raise ValueError(
                f"Invalid chapter timing for chapter {chapter.index}: "
                f"start {chapter.start_ms}ms, end {chapter.end_ms}ms"
            )
    for left, right in pairwise(chapters):
        # Images use chapter starts; Plex can round very short chapters to
        # zero duration or retain overlapping ends. Never rewrite that timing.
        if left.start_ms > right.start_ms:
            raise ValueError(
                f"Chapter start times are out of order: chapter {left.index} starts at {left.start_ms}ms "
                f"but chapter {right.index} starts at {right.start_ms}ms"
            )
    return target


def chapter_url(media_id: int, index: int, revision: str) -> str:
    """Native image route with a content revision for Plex's image cache."""
    return f"/library/media/{media_id}/chapterImages/{index}{_OUR_URL_MARK}{revision}"


def is_our_chapter_url(url: str, media_id: int) -> bool:
    """Whether a chapter's thumbnail URL is one this app registered for this version (``chapter_url``)."""
    return url.startswith(f"/library/media/{media_id}/chapterImages/") and _OUR_URL_MARK in url


def chapter_images_folder(plex_config_folder: str | Path, bundle_hash: str) -> Path:
    """Where Plex reads the chapter images of one bundle.

    Args:
        plex_config_folder: Plex's config folder.
        bundle_hash: The media part's hash, which becomes folder names.

    Returns:
        The bundle's ``Chapters`` folder.

    Raises:
        ValueError: ``bundle_hash`` isn't a Plex bundle hash.
    """
    if not _BUNDLE_FOLDER_HASH.fullmatch(bundle_hash):
        raise ValueError("Not a Plex bundle hash")
    bundle = Path(plex_config_folder) / "Media" / "localhost" / bundle_hash[0] / f"{bundle_hash[1:]}.bundle"
    return bundle / "Contents" / "Chapters"


def chapter_image_path(folder: Path, index: int | str) -> Path:
    """One chapter's image in a bundle's ``Chapters`` folder (:func:`chapter_images_folder`)."""
    return folder / f"chapter{index}.jpg"


def chapter_manifest_path(folder: Path) -> Path:
    """This app's record of what it made and gave up on, beside the images (``processing/chapters.py`` writes it)."""
    return folder / "chapter-thumbnails.mpg.json"


def own_chapter_starts(extra_data: Any) -> list[int] | None:
    """Read a part's own chapter starts (ms) from Plex's ``pv:chapters``, or None if unreadable."""
    try:
        chapter_list = json.loads(json.loads(extra_data)["pv:chapters"])["Chapters"].get("Chapter", [])
        if isinstance(chapter_list, dict):
            chapter_list = [chapter_list]
        return [round(float(chapter["start"]) * 1000) for chapter in chapter_list]
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def chapters_match(own_starts: list[int] | None, shared_starts: list[int]) -> bool:
    """True when a part's own chapters are the shared rows (starts within 1s, rounding aside)."""
    if not own_starts or len(own_starts) != len(shared_starts):
        return False
    return all(abs(own - shared) <= 1000 for own, shared in zip(own_starts, shared_starts, strict=True))


def other_version_refusal(
    media_id: int,
    other_versions: set[int],
    shown_from: set[int],
    own_starts: list[int] | None,
    shared_starts: list[int],
) -> str:
    """Why a title with several versions can't take this version's chapter thumbnails, or "" when it can.

    Args:
        media_id: This version's media id.
        other_versions: The title's other live versions' media ids.
        shown_from: Media ids the shared chapter rows' thumbnails point at.
        own_starts: This part's own chapter starts (``own_chapter_starts``).
        shared_starts: The shared chapter rows' starts, in order.
    """
    if shown_from & other_versions:
        return "Plex shows this title's chapter thumbnails from another version"
    # Plex shows the thumbnails of the version whose own chapters it picked for the shared rows.
    if media_id not in shown_from and not chapters_match(own_starts, shared_starts):
        return "Plex's chapter list for this title comes from another version"
    return ""


class LocalChapters:
    """Chapter operations sharing the marker writer's filesystem and SQLite locks.

    Args:
        config_dir: Plex's config folder.
        mountinfo_path: For tests.
        on_node: It runs on a Plex database node, so a database file check's refusal is said about the node
            (``node_wording``), as markers and loudness say it, rather than about this app.
    """

    def __init__(self, config_dir: str, *, mountinfo_path: str = PROC_MOUNTINFO, on_node: bool = False) -> None:
        self.folder = Path(config_dir)
        self.database = LocalPlexDb(lambda: plex_db_path(config_dir), mountinfo_path=mountinfo_path)
        self._on_node = on_node

    @property
    def _who(self) -> str:
        """Who reads Plex's folder here, as refusals name it."""
        return "the Plex database node" if self._on_node else "this app"

    def _identity(self, expected: str, version: str) -> None:
        actual = plex_machine_identifier(str(self.folder))
        if not expected or not actual or expected != actual:
            raise ChapterError(
                "Cannot prove this database belongs to the connected Plex server",
                code=ChapterCode.UNSUPPORTED,
                state=Capability.MISCONFIGURED,
            )
        if not is_supported_pms_version(version):
            raise ChapterError(
                pms_version_refusal("Chapter thumbnails", version),
                code=ChapterCode.UNSUPPORTED,
                state=Capability.UNSUPPORTED_SCHEMA,
            )

    @staticmethod
    def _schema(conn: sqlite3.Connection) -> None:
        required = {
            "tags": {"id", "tag_type"},
            "taggings": {"id", "metadata_item_id", "tag_id", "index", "time_offset", "end_time_offset", "thumb_url"},
            "media_items": {"id", "metadata_item_id", "deleted_at", "proxy_type", "duration"},
            "media_streams": {"id", "media_part_id", "stream_type_id"},
            "media_parts": {"id", "media_item_id", "file", "hash", "size", "updated_at", "deleted_at", "extra_data"},
        }
        for table, columns in required.items():
            present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}  # fixed names
            if columns - present:
                raise ChapterError(
                    "Plex chapter database schema differs from the tested schema. " + NEWER_PLEX_HINT,
                    code=ChapterCode.UNSUPPORTED,
                    state=Capability.UNSUPPORTED_SCHEMA,
                )
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='taggings'").fetchone():
            raise ChapterError(
                "Plex chapter table has unsupported triggers. " + NEWER_PLEX_HINT,
                code=ChapterCode.UNSUPPORTED,
                state=Capability.UNSUPPORTED_SCHEMA,
            )
        if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            raise ChapterError(
                "Plex chapter writes require its live WAL database",
                code=ChapterCode.UNSUPPORTED,
                state=Capability.NEEDS_LOCAL_DB,
            )

    def _guard(self, machine_identifier: str, version: str, deadline: float) -> None:
        # Plex keeps Preferences.xml readable by its own user only: a writer running as another user can't read the
        # identity either, and "can't write Plex's database" is the problem to name, not "can't prove which Plex".
        identity_readable = bool(plex_machine_identifier(str(self.folder)))
        if not identity_readable:
            self._file_checks(deadline)
        self._identity(machine_identifier, version)
        self._media_root()
        if identity_readable:
            self._file_checks(deadline)

    def _file_checks(self, deadline: float) -> None:
        report = self.database.file_checks(deadline=deadline)
        try:
            # The refusal travels as its message alone, so a node words it before it is sent.
            raise_unless_ready(node_wording(report) if self._on_node else report)
        except DatabaseBusyError:
            raise
        except PublishError as exc:
            raise ChapterError(str(exc), state=exc.state) from exc

    def _media_root(self) -> Path:
        """Trust Plex's configured Media relocation, then confine images to that root."""
        media = self.folder / "Media"
        if media.is_symlink() and not media.is_dir():
            raise ChapterError(
                f"Plex's Media link target is missing or inaccessible. Mount its target where {self._who} can read it.",
                state=Capability.MISCONFIGURED,
            )
        return media.resolve()

    def capability(self, machine_identifier: str, version: str, *, deadline: float) -> CapabilityReport:
        """Check readiness without requiring a chapter or marker tag to exist."""
        try:
            self._guard(machine_identifier, version, deadline)
            with self.database.database(read_only=True, deadline=deadline) as conn:
                self._schema(conn)
        except PublishError as exc:
            return report_of_failure(exc, Capability.UNREACHABLE)
        except sqlite3.Error as exc:
            return report_of_failure(publish_error_from_sqlite(exc), Capability.UNREACHABLE)
        return CapabilityReport(
            Capability.READY,
            "Plex chapter registration is ready",
            {"capability": CHAPTER_CAPABILITY, "min_pms_version": MIN_PMS_LABEL},
        )

    @staticmethod
    def _read(
        conn: sqlite3.Connection, source_path: str, machine_identifier: str, item_id_hint: int | None
    ) -> ChapterTarget:
        rows = conn.execute(
            "SELECT mi.metadata_item_id, mi.id, mp.id, mp.hash, mp.file, mp.size, mp.updated_at, mp.extra_data, "
            "mi.duration > 0 AND EXISTS (SELECT 1 FROM media_streams ms WHERE ms.media_part_id=mp.id "
            "AND ms.stream_type_id IN (1, 2)) "
            "FROM media_parts mp JOIN media_items mi ON mi.id=mp.media_item_id "
            "WHERE mp.file=? AND mp.deleted_at IS NULL AND mi.deleted_at IS NULL "
            "AND (mi.proxy_type IS NULL OR mi.proxy_type=0)",
            (source_path,),
        ).fetchall()
        if item_id_hint is not None:
            rows = [row for row in rows if row[0] == item_id_hint]
        if not rows:
            raise ChapterError("Plex has not indexed this source yet", code=ChapterCode.PENDING_INDEX)
        if len(rows) != 1:
            # One file in two libraries, or a double episode: the caller names each item in turn.
            raise ChapterError("Plex lists this file as more than one item", code=ChapterCode.SEVERAL_ITEMS)
        row = rows[0]
        live_parts = conn.execute(
            "SELECT mi.id, mp.id FROM media_parts mp JOIN media_items mi ON mi.id=mp.media_item_id "
            "WHERE mi.metadata_item_id=? AND mp.deleted_at IS NULL AND mi.deleted_at IS NULL "
            "AND (mi.proxy_type IS NULL OR mi.proxy_type=0)",
            (row[0],),
        ).fetchall()
        if sum(1 for media_id, _ in live_parts if media_id == row[1]) != 1:
            raise ChapterError(
                "Chapter thumbnails do not support a version split into multiple files",
                code=ChapterCode.UNSUPPORTED_SOURCE,
            )
        chapters = conn.execute(
            "SELECT t.\"index\", t.time_offset, t.end_time_offset, COALESCE(t.thumb_url, ''), t.id, t.tag_id "
            "FROM taggings t JOIN tags ON tags.id=t.tag_id WHERE t.metadata_item_id=? AND tags.tag_type=9 "
            'ORDER BY t."index", t.id',
            (row[0],),
        ).fetchall()
        other_versions = {media_id for media_id, _ in live_parts if media_id != row[1]}
        if other_versions:
            if not chapters:
                raise ChapterError("No chapters", code=ChapterCode.NO_CHAPTERS)
            shown_from = {int(m.group(1)) for c in chapters if (m := _THUMB_MEDIA_ID.search(c[3]))}
            refusal = other_version_refusal(
                row[1], other_versions, shown_from, own_chapter_starts(row[7]), [c[1] for c in chapters]
            )
            if refusal:
                raise ChapterError(refusal, code=ChapterCode.OTHER_VERSION)
        try:
            target = ChapterTarget(
                row[0],
                row[1],
                row[2],
                row[3],
                row[4],
                row[5],
                row[6],
                tuple(Chapter(*c) for c in chapters),
                machine_identifier,
                bool(row[8]),
            )
            return target_from_json(target_to_json(target))
        except ValueError as exc:
            raise ChapterError(
                f"Plex source or chapter metadata is incomplete or unsupported: {exc}", code=ChapterCode.UNSUPPORTED
            ) from exc
        except (KeyError, TypeError) as exc:
            raise ChapterError(
                "Plex source or chapter metadata is incomplete or unsupported", code=ChapterCode.UNSUPPORTED
            ) from exc

    def read(
        self,
        source_path: str,
        machine_identifier: str,
        version: str,
        *,
        item_id_hint: int | None = None,
        deadline: float,
        reuse_recent_checks: bool = False,
    ) -> ChapterTarget:
        """Read one exact source under the common database lock.

        Args:
            reuse_recent_checks: Read side only (writes always prove identity again): skip the identity, file and
                schema checks when they all passed for this database within the last minute. The database is still
                opened and queried for every read, so the lock is never held between files.
        """
        key = (str(self.folder), machine_identifier, version)
        checked = reuse_recent_checks and _database_checked_recently(key)
        if not checked:
            self._guard(machine_identifier, version, deadline)
        try:
            with self.database.database(read_only=True, deadline=deadline) as conn:
                if not checked:
                    self._schema(conn)
                    _remember_database_checked(key)
                return self._read(conn, source_path, machine_identifier, item_id_hint)
        except sqlite3.Error as exc:
            raise publish_error_from_sqlite(exc) from exc

    @staticmethod
    def _within_deadline(deadline: float) -> None:
        if time.monotonic() >= deadline:
            raise ChapterError("Timed out validating chapter registration; no references changed")

    def _image_path(self, target: ChapterTarget, index: int) -> Path:
        return chapter_image_path(chapter_images_folder(self.folder, target.bundle_hash), index)

    def _images(
        self, target: ChapterTarget, revisions: dict[int, str], *, deadline: float
    ) -> dict[int, tuple[int, int]]:
        """Read, hash and decode each revised chapter image, outside Plex's write lock.

        Decoding up to 1000 JPEGs is slow.

        Chapters that start after the video ends have no image, so ``revisions`` may be a non-empty subset.

        Returns:
            Each image's (size, mtime_ns) as it was read, for :meth:`_images_unchanged` inside the transaction.
        """
        if not revisions or not set(revisions) <= {chapter.index for chapter in target.chapters}:
            raise ChapterError("Registration requires images for existing chapters only")
        root = self._media_root()
        seen: dict[int, tuple[int, int]] = {}
        for index, revision in revisions.items():
            self._within_deadline(deadline)
            if type(index) is not int or not isinstance(revision, str) or not _SHA256.fullmatch(revision):
                raise ChapterError("Invalid chapter image revision")
            path = self._image_path(target, index)
            try:
                if not path.resolve().is_relative_to(root) or path.is_symlink():
                    raise ChapterError(
                        f"Chapter {index} image at {path} is a link or leads outside Plex's Media folder",
                    )
                with path.open("rb") as stream:
                    data = stream.read(MAX_JPEG_BYTES + 1)
                if len(data) > MAX_JPEG_BYTES:
                    raise ChapterError(f"Chapter {index} image at {path} is over the size limit")
                if hashlib.sha256(data).hexdigest() != revision:
                    raise ChapterError(_image_differs(index, path))
                with Image.open(io.BytesIO(data)) as image:
                    if (
                        image.format != "JPEG"
                        or image.width > 8192
                        or image.height > 8192
                        or image.width * image.height > 16_000_000
                    ):
                        raise ValueError("Not a supported JPEG")
                    image.load()
                stat = path.stat()
                seen[index] = (stat.st_size, stat.st_mtime_ns)
            except FileNotFoundError as exc:
                raise ChapterError(_image_not_found(index, path)) from exc
            except PermissionError as exc:
                runs, writes = ("The node", "the app") if self._on_node else ("This app", "it")
                raise ChapterError(
                    f"{self._who[0].upper()}{self._who[1:]} can't read chapter {index} image at {path}: permission "
                    f"denied. {runs} must run as a user that can read the files {writes} writes into Plex's folder."
                ) from exc
            except OSError as exc:
                raise ChapterError(
                    f"{self._who[0].upper()}{self._who[1:]} couldn't read chapter {index} image at {path}: {exc}"
                ) from exc
            except (ValueError, Image.DecompressionBombError) as exc:
                raise ChapterError(f"Chapter {index} image at {path} isn't a JPEG {self._who} can read") from exc
        return seen

    def _images_unchanged(self, target: ChapterTarget, seen: dict[int, tuple[int, int]]) -> None:
        """Inside the write transaction: every image is still the file :meth:`_images` validated."""
        for index, signature in seen.items():
            try:
                stat = self._image_path(target, index).stat()
            except OSError as exc:
                raise ChapterError(f"Chapter {index} image is missing, invalid, or changed") from exc
            if (stat.st_size, stat.st_mtime_ns) != signature:
                raise ChapterError(f"Chapter {index} image is missing, invalid, or changed")

    def register(self, target: ChapterTarget, revisions: dict[int, str], version: str, *, deadline: float) -> None:
        """Compare the whole snapshot and update only the revised chapters' thumb_url, all or nothing."""
        target = target_from_json(target_to_json(target))
        self._guard(target.machine_identifier, version, deadline)
        seen = self._images(target, revisions, deadline=deadline)
        try:
            with self.database.database(read_only=False, deadline=deadline) as conn:
                self.database.begin_write(conn, deadline)
                try:
                    self._identity(target.machine_identifier, version)
                    self._schema(conn)
                    current = self._read(conn, target.source_path, target.machine_identifier, target.rating_key)
                    if current != target:
                        raise ChapterError(
                            "Plex source or chapters changed while images were generated "
                            f"(changed fields: {', '.join(_target_changes(target, current))})",
                            code=ChapterCode.SOURCE_CHANGED,
                        )
                    self._images_unchanged(target, seen)
                    for chapter in target.chapters:
                        if chapter.index not in revisions:
                            # Drop only our own earlier registration; Plex-native thumbs stay.
                            if is_our_chapter_url(chapter.thumb_url, target.media_id):
                                conn.execute("UPDATE taggings SET thumb_url='' WHERE id=?", (chapter.row_id,))
                            continue
                        self._within_deadline(deadline)
                        desired = chapter_url(target.media_id, chapter.index, revisions[chapter.index])
                        if chapter.thumb_url != desired:
                            conn.execute("UPDATE taggings SET thumb_url=? WHERE id=?", (desired, chapter.row_id))
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
        except sqlite3.Error as exc:
            raise publish_error_from_sqlite(exc) from exc


def _image_not_found(index: int, path: Path) -> str:
    """The refusal of a chapter image that isn't where Plex reads it.

    Through a Plex database node the app writes the images into its own Plex config folder and the node looks for them
    in Plex's: a folder of another Plex (or a copy) on the app's side leaves every image missing here.
    """
    return (
        f"Chapter {index} image isn't at {path}, where this Plex reads it. The Plex config folder chapter images are "
        "written to must be this Plex's own folder."
    )


def _image_differs(index: int, path: Path) -> str:
    """The refusal of a chapter image whose bytes aren't the ones the app wrote and hashed.

    Two causes: Plex's own chapter thumbnail job wrote its image over the app's, or the app writes into a
    different Plex config folder than the one this node reads (a copy, or another Plex's) that holds Plex's image.
    """
    return (
        f"Chapter {index} image at {path} isn't the image the app wrote. Either Plex replaced it (turn off Generate "
        "chapter thumbnails in Plex Settings → Library), or the app's Plex config folder for this server isn't the "
        "folder this Plex uses."
    )


def _another_plexs_folder(config: Any, machine: str) -> str:
    """Why this app's Plex config folder for the server is another Plex's, or "" when it isn't (or can't tell).

    Through a Plex database node, this app still writes the chapter images (into that folder) and the node registers
    them in Plex's database: images written into another Plex's folder are never where this Plex reads them, so each
    file would fail its retries one by one.
    """
    folder = str((getattr(config, "output", None) or {}).get("plex_config_folder") or "").strip()
    theirs = plex_machine_identifier(folder) if folder else ""
    if not theirs or not machine or theirs == machine:
        return ""
    return (
        f"This server's Plex config folder ({folder}) belongs to a different Plex server, so chapter images written "
        "there never reach this one. Set it to this Plex's own config folder in Edit → Connection."
    )


def _database_checked_recently(key: tuple[str, str, str]) -> bool:
    with _recent_lock:
        checked_at = _recent_database_checks.get(key)
    return checked_at is not None and time.monotonic() - checked_at < _RECENT_CHECK_TTL_S


def _remember_database_checked(key: tuple[str, str, str]) -> None:
    with _recent_lock:
        _recent_database_checks[key] = time.monotonic()


def _server_identity(server: Any, plex: Any, *, reuse_recent: bool) -> tuple[str, str]:
    """The connected Plex's machine identifier and version; only successful answers are kept."""
    if reuse_recent:
        recent = None
        with _recent_lock, contextlib.suppress(TypeError):
            recent = _recent_identity.get(server)
        if recent is not None and time.monotonic() - recent[0] < _RECENT_CHECK_TTL_S:
            return recent[1], recent[2]
    identity = plex.query("/identity")
    machine = identity.get("machineIdentifier") or ""
    version = identity.get("version") or ""
    if machine and version:
        with _recent_lock, contextlib.suppress(TypeError):
            _recent_identity[server] = (time.monotonic(), machine, version)
    return machine, version


def _context(server: Any, server_config: Any = None, *, reuse_recent: bool = False) -> tuple[Any, str, str, Any]:
    try:
        plex = server.connect()
        machine, version = _server_identity(server, plex, reuse_recent=reuse_recent)
    except Exception as exc:
        with _recent_lock, contextlib.suppress(TypeError):
            _recent_identity.pop(server, None)  # a server that just failed is not one to trust from memory
        reason = type(exc).__name__  # the type only: an HTTP error's text can carry the server's URL or token
        logger.debug("Couldn't check which Plex server this is for chapter registration: {}", reason)
        raise ChapterError(
            f"Couldn't check which Plex server this is for chapter registration ({reason})",
            state=Capability.UNREACHABLE,
        ) from exc
    config = server_config if server_config is not None else server.server_config
    settings = load_server(getattr(config, "markers", None), "plex")
    backend: AgentClient | LocalChapters
    if settings.agent_enabled:
        # The server's own config is the job's copy from when it started: compare its node with the saved one.
        live = partial(saved_server_node_id, str(getattr(config, "id", "") or "")) if server_config is None else None
        refusal = node_refusal(settings, live)
        if refusal is not None:
            raise ChapterError(refusal.message, state=refusal.state)
        wrong_folder = _another_plexs_folder(config, machine)
        if wrong_folder:
            raise ChapterError(wrong_folder, code=ChapterCode.UNSUPPORTED, state=Capability.MISCONFIGURED)
        backend = AgentClient(settings.agent_url, settings.agent_token, **node_connection(settings, live))
    else:
        folder = str((getattr(config, "output", None) or {}).get("plex_config_folder") or "")
        if not folder:
            raise ChapterError(
                "Set a local Plex config folder or choose a Plex database node in Edit → Connection",
                state=Capability.NEEDS_LOCAL_DB,
            )
        backend = LocalChapters(folder)
    return backend, machine, version, plex


def _server_name(server: Any, server_config: Any = None) -> str:
    config = server_config if server_config is not None else server.server_config
    return str(getattr(config, "name", "") or "")


# Not ``RemotePlexDb._feature_call``: the which-Plex check sits before the post, refusals are ``ChapterError``s, and the
# chapters backend is an ``AgentClient``, not a ``RemotePlexDb``.
def _remote(
    client: AgentClient, operation: str, machine: str, version: str, *, server_name: str = "", **body: Any
) -> dict:
    """One chapter operation on the Plex database node, after the checks that it can run it for this Plex.

    Args:
        client: The server's Plex database node.
        operation: ``check``, ``read`` or ``register``.
        machine: The connected Plex's machine identifier.
        version: The connected Plex's version.
        server_name: The server's name, for the refusal of a node beside a different Plex.
        **body: The operation's own fields.
    """
    identity = client.ping(timeout=PING_TIMEOUT_S)
    try:
        client.require(CHAPTER_CAPABILITY, feature="chapter thumbnails", needs=CHAPTERS_AGENT_VERSION, verb="need")
        client.require_for_plex(version, feature="chapter thumbnails", verb="need")
    except AgentError as exc:
        raise ChapterError(str(exc), state=exc.state) from exc
    if not machine:
        raise ChapterError(
            f"Plex didn't say which server it is, so this app can't tell whether the Plex database node "
            f"{client.describe()} is beside it.",
            state=Capability.MISCONFIGURED,
        )
    # A node that can't say (it can't read Plex's Preferences.xml: usually it runs as another user than Plex) is asked
    # anyway: its own checks name what it can't read or write, and it refuses every operation until it can prove
    # which Plex it is beside.
    theirs = identity.get("machine_identifier")
    if theirs and theirs != machine:
        raise ChapterError(
            beside_another_plex(client.url, server_name, "chapter thumbnails", client.name),
            state=Capability.MISCONFIGURED,
        )
    result = client.post(
        f"/v1/chapters/{operation}",
        {
            "machine_identifier": machine,
            "pms_version": version,
            "deadline_s": _DB_WAIT_S,
            **body,
        },
        timeout=_DB_WAIT_S + ANSWER_GRACE_S,
        unreachable=CHAPTERS_WAIT_FOR_THE_NODE,
    )
    if result.get("capability") != CHAPTER_CAPABILITY:
        raise ChapterError(
            f"The Plex database node {client.describe()} sent no chapter answer. Update the node.",
            state=Capability.PLUGIN_OUTDATED,
        )
    return result


def chapter_capability(server: Any, server_config: Any = None) -> CapabilityReport:
    """Readiness independently of marker settings, consent, or Plex Pass."""
    try:
        backend, machine, version, _ = _context(server, server_config)
        if not isinstance(backend, AgentClient):
            return backend.capability(machine, version, deadline=time.monotonic() + _DB_WAIT_S)
        try:
            checked = _remote(backend, "check", machine, version, server_name=_server_name(server, server_config))
            return report_from_json(checked["report"])
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("Couldn't read the Plex database node's chapter answer: {}", type(exc).__name__)
            return CapabilityReport(
                Capability.AGENT_UNAVAILABLE,
                f"The Plex database node {backend.describe()} sent a chapter answer this app can't read",
            )
    except PublishError as exc:
        return CapabilityReport(exc.state or Capability.UNREACHABLE, str(exc))


def resolve_chapter_target(
    server: Any, canonical_path: str, *, item_id_hint: int | None = None, reuse_recent_checks: bool = False
) -> ChapterTarget:
    """Resolve Plex's original source path to a guarded chapter snapshot.

    Args:
        server: The Plex server.
        canonical_path: Plex's original path of the source.
        item_id_hint: Plex's item id, when known.
        reuse_recent_checks: Read-side checks only: reuse a Plex identity and local database check made in the last
            minute instead of repeating them for every file. The Plex connection is still made every time, and
            writes (:func:`register_chapters`, :meth:`LocalChapters.register`) always prove identity again.
    """
    backend, machine, version, _ = _context(server, reuse_recent=reuse_recent_checks)
    if isinstance(backend, AgentClient):
        try:
            result = _remote(
                backend,
                "read",
                machine,
                version,
                server_name=_server_name(server),
                source_path=canonical_path,
                item_id_hint=item_id_hint,
            )
            target = target_from_json(result["target"])
            if target.machine_identifier != machine or target.source_path != canonical_path:
                raise ValueError("Wrong source identity")
            return target
        except (KeyError, TypeError, ValueError) as exc:
            raise ChapterError(
                f"The Plex database node {backend.describe()} sent a chapter snapshot this app can't read"
            ) from exc
    return backend.read(
        canonical_path,
        machine,
        version,
        item_id_hint=item_id_hint,
        deadline=time.monotonic() + _DB_WAIT_S,
        reuse_recent_checks=reuse_recent_checks,
    )


def register_chapters(
    server: Any,
    target: ChapterTarget,
    revisions: dict[int, str],
    *,
    verify_source: Callable[[], None] | None = None,
) -> None:
    """Register and verify images, allowing one guarded timestamp-only refresh.

    A source-fingerprint verifier is required to refresh an otherwise identical
    snapshot. Changed chapter references remain a conflict, even if another
    publisher generated them while this job was extracting its images.
    """
    backend, machine, version, _ = _context(server)
    if machine != target.machine_identifier:
        raise ChapterError(_SERVER_CHANGED, code=ChapterCode.SOURCE_CHANGED)

    def register(snapshot: ChapterTarget) -> None:
        if isinstance(backend, AgentClient):
            _remote(
                backend,
                "register",
                machine,
                version,
                server_name=_server_name(server),
                target=target_to_json(snapshot),
                revisions=[{"index": index, "sha256": sha} for index, sha in revisions.items()],
            )
        else:
            backend.register(snapshot, revisions, version, deadline=time.monotonic() + _DB_WAIT_S)

    if verify_source is not None:
        verify_source()
    try:
        register(target)
    except ChapterError as exc:
        if exc.code is not ChapterCode.SOURCE_CHANGED or verify_source is None:
            raise
        fresh = resolve_chapter_target(server, target.source_path, item_id_hint=target.rating_key)
        verify_source()
        changed = _target_changes(target, fresh)
        if changed != ("source_updated_at",):
            raise ChapterError(
                "Plex source or chapters changed while images were generated "
                f"(changed fields: {', '.join(changed) or 'unconfirmed concurrent change'})",
                code=ChapterCode.SOURCE_CHANGED,
            ) from exc
        # The second write still compares its complete snapshot inside the
        # transaction. A further change fails normally; there is no retry loop.
        register(fresh)
        target = fresh
    if verify_source is not None:
        verify_source()
    verify_chapters(server, target, revisions)
    if verify_source is not None:
        verify_source()


def verify_chapters(server: Any, target: ChapterTarget, revisions: dict[int, str]) -> None:
    """Verify references even when an earlier commit succeeded but API read-back failed.

    Raises:
        ChapterError: Another Plex server answers now, Plex doesn't show the registered chapters (yet), or they
            couldn't be read back.
    """
    try:
        plex = server.connect()
        if plex.query("/identity").get("machineIdentifier") != target.machine_identifier:
            raise ChapterError(_SERVER_CHANGED, code=ChapterCode.SOURCE_CHANGED)
        result = plex.query(f"/library/metadata/{target.rating_key}?includeChapters=1")
        observed = {int(c.get("index")): c.get("thumb") for c in result.findall(".//Chapter")}
        expected = {index: chapter_url(target.media_id, index, revision) for index, revision in revisions.items()}
        if {index: observed.get(index) for index in expected} != expected:
            raise ChapterError("Chapter images await verification through Plex's API")
    except ChapterError:
        raise
    except Exception as exc:
        reason = type(exc).__name__  # the type only: an HTTP error's text can carry the server's URL or token
        logger.debug("Couldn't read the chapters back from Plex: {}", reason)
        raise ChapterError(f"Couldn't read the chapters back from Plex ({reason})") from exc
