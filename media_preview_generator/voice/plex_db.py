"""Plex's voice activity as it is stored: a blob in ``blobs.db``, a done mark on the part, and no stale subtitle shift.

Plex's Auto-Sync Subtitles reads a part's speech map from ``blobs.db`` (``blob_type`` 8, linked to the part) and trusts
the part's ``pv:voiceActivityDetectionVersion`` mark. Plex caches the shift it computed for each subtitle in
``media_stream_settings``, so a written map also clears those cached shifts. This is the only module that writes any
of the three. It reuses the Intro & Credits Plex database plumbing (``markers.publishers.plex_db``): this process's
lock on each file, ``BEGIN IMMEDIATE`` with busy waits, and Plex's own extra_data encoding.

A write takes the library's write lock first and holds it while the blob is swapped and committed in ``blobs.db``,
then commits the library. The blob is waited for only briefly (``BLOB_LOCK_WAIT_S``), so Plex holding ``blobs.db``
never keeps the library locked, and a busy file at either step leaves both databases as they were.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, NamedTuple

from loguru import logger

from ..loudness.plex_db import (
    AUDIO,
    NOT_OPTIMIZED_COPY,
    UPDATE_OF,
    SourceChangedError,
    SourceFingerprint,
    WrittenUnconfirmed,
)
from ..markers.publishers.base import Capability, DatabaseBusyError, PublishError
from ..markers.publishers.plex_db import (
    NEWER_PLEX_HINT,
    WORKER_BUSY_TIMEOUT_S,
    LocalPlexDb,
    _db_lock,
    _same_extra_data,
    _thread_state,
    decode_extra_data,
    encode_extra_data,
    publish_error_from_sqlite,
)
from . import blob as voice_blob
from .tracks import AudioTrack

# What a Plex database node advertises when it can run the reads and writes below on Plex's machine.
VOICE_CAPABILITY = "voice_v1"
MARK_FIELD = "pv:voiceActivityDetectionVersion"
MARK_VERSION = "2"
ERROR_FIELD = "pv:vadErrorCount"
OFFSET_PREFIX = "at:autoOffset"
# Plex's owner account: whose audio language and selected track decide which track is analysed.
OWNER_ACCOUNT = 1
SUBTITLE = 3
CANCELLED = "Voice activity cancelled before publication"
# How long a write waits for ``blobs.db``'s write lock while it holds the library's.
BLOB_LOCK_WAIT_S = 2.0

# The columns read or written, as in Plex Media Server 1.43.6.
_REQUIRED_COLUMNS = {
    "media_parts": {"id", "media_item_id", "file", "deleted_at", "hash", "size", "updated_at", "extra_data"},
    "media_items": {"id", "deleted_at", "duration", "metadata_item_id", "proxy_type"},
    "metadata_items": {"id", "metadata_type"},
    "media_streams": {"id", "media_part_id", "stream_type_id", "index", "codec", "language"},
    "accounts": {"id", "default_audio_language"},
    "media_part_settings": {"account_id", "media_part_id", "selected_audio_stream_id"},
    "media_stream_settings": {"id", "account_id", "media_stream_id", "extra_data"},
}
_BLOBS_COLUMNS = {"id", "blob", "linked_type", "linked_id", "linked_guid", "created_at", "blob_type"}
_BLOBS_UNIQUE = ["linked_type", "linked_id", "blob_type"]
_BLOB_COLUMNS = "id, blob, linked_type, linked_id, linked_guid, created_at, blob_type"


class LocalVoiceDb(LocalPlexDb):
    """A Plex library database file with the blobs database beside it (``blobs``), both opened by this process."""

    blobs: LocalPlexDb
    WAL_REFUSAL = "Voice activity writes require Plex's live WAL database"

    def _require_wal(self, conn: sqlite3.Connection) -> None:
        if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            raise PublishError(self.WAL_REFUSAL, state=Capability.NEEDS_LOCAL_DB)

    def read_parts(self, plex_paths: list[str], *, deadline: float) -> tuple[list[VoicePart], bool]:
        """``plex_db.read_parts`` on this database."""
        return read_parts(self, plex_paths, deadline=deadline)

    def blob_part_ids(self, *, deadline: float) -> frozenset[int]:
        """``plex_db.blob_part_ids`` on this database."""
        return blob_part_ids(self, deadline=deadline)

    def write_part(
        self,
        part_id: int,
        blob: bytes,
        *,
        deadline: float,
        expected: VoicePart,
        source: SourceFingerprint | None = None,
        cancel_check: Callable[[], bool] | None = None,
        replace_own: str | None = None,
    ) -> bool:
        """``plex_db.write_part`` on this database."""
        return write_part(
            self,
            part_id,
            blob,
            deadline=deadline,
            expected=expected,
            source=source,
            cancel_check=cancel_check,
            replace_own=replace_own,
        )

    def _prove_identity(self) -> None:
        """Prove the files are the connected Plex's before a write (a guarded database overrides this)."""

    @contextmanager
    def _write_connections(self, *, deadline: float) -> Iterator[tuple[sqlite3.Connection, sqlite3.Connection]]:
        """Write connections to the library database and ``blobs.db`` at once, both files proven ready first.

        The file checks run before either opens: their lock probe would drop the POSIX locks of a connection already
        open on the same file.

        Raises:
            PublishError: A file isn't ready, or a database isn't in WAL mode.
        """
        self._prove_identity()
        report = self.file_checks(deadline=deadline)
        if not report.ready:
            failure = DatabaseBusyError if report.details.get("db_busy") else PublishError
            raise failure(report.message, state=report.state)
        with (
            LocalPlexDb._database(self, read_only=False, deadline=deadline) as library,
            self.blobs._database(read_only=False, deadline=deadline) as blobs,
        ):
            for conn in (library, blobs):
                self._require_wal(conn)
            yield library, blobs

    @contextmanager
    def _blobs_database(self, *, read_only: bool, deadline: float) -> Iterator[sqlite3.Connection]:
        """A connection to ``blobs.db``, which a write opens only while both files pass ``file_checks``.

        Raises:
            PublishError: A file isn't ready, or ``blobs.db`` isn't in WAL mode.
        """
        if not read_only:
            report = self.file_checks(deadline=deadline)
            if not report.ready:
                failure = DatabaseBusyError if report.details.get("db_busy") else PublishError
                raise failure(report.message, state=report.state)
        with self.blobs._database(read_only=read_only, deadline=deadline) as conn:
            self._require_wal(conn)
            yield conn


class VoicePart(NamedTuple):
    """One live Plex part and what the track rule and the write checks need to know about it."""

    part_id: int
    media_item_id: int
    metadata_item_id: int
    metadata_type: int
    file: str
    part_hash: str | None
    size: int | None
    updated_at: int | None
    duration_ms: int | None
    mark: str | None
    tracks: tuple[AudioTrack, ...]
    selected_stream_id: int | None
    default_language: str | None

    def identity(self) -> VoicePart:
        """Everything that ties a result to this file and this track choice: all but the mark."""
        return self._replace(mark=None)


def _optional(value: Any, kind: type, name: str) -> Any:
    if value is not None and type(value) is not kind:
        raise ValueError(f"{name} must be {kind.__name__} or null")
    return value


def part_to_json(part: VoicePart) -> dict:
    """A part for the wire (the Plex database node's answer, and the ``expected`` of its write)."""
    fields = part._asdict()
    fields["tracks"] = [list(track) for track in part.tracks]
    return fields


def part_from_json(raw: Any) -> VoicePart:
    """The inverse of :func:`part_to_json`: equal to the part it was made from (its identity is compared field by
    field).

    Raises:
        ValueError: The value isn't a part.
    """
    if not isinstance(raw, dict) or set(raw) != set(VoicePart._fields):
        raise ValueError("not a voice activity part")
    for name in ("part_id", "media_item_id", "metadata_item_id", "metadata_type"):
        if type(raw[name]) is not int:
            raise ValueError(f"{name} must be a whole number")
    if not isinstance(raw["file"], str):
        raise ValueError("file must be a string")
    tracks = raw["tracks"]
    if not isinstance(tracks, list):
        raise ValueError("tracks must be a list")
    rebuilt = []
    for track in tracks:
        if not isinstance(track, list) or len(track) != len(AudioTrack._fields):
            raise ValueError("not an audio track")
        stream_id, index, codec, language = track
        if type(stream_id) is not int or type(index) is not int or not isinstance(codec, str):
            raise ValueError("not an audio track")
        rebuilt.append(AudioTrack(stream_id, index, codec, _optional(language, str, "language")))
    return VoicePart(
        raw["part_id"],
        raw["media_item_id"],
        raw["metadata_item_id"],
        raw["metadata_type"],
        raw["file"],
        _optional(raw["part_hash"], str, "part_hash"),
        _optional(raw["size"], int, "size"),
        _optional(raw["updated_at"], int, "updated_at"),
        _optional(raw["duration_ms"], int, "duration_ms"),
        _optional(raw["mark"], str, "mark"),
        tuple(rebuilt),
        _optional(raw["selected_stream_id"], int, "selected_stream_id"),
        _optional(raw["default_language"], str, "default_language"),
    )


def mark_done(mark: str | None) -> bool:
    """Whether a part's voice activity mark says it is done (a version of 2 or more).

    Raises:
        PublishError: The mark isn't a version number, so the part is left alone.
    """
    if mark is None:
        return False
    if not re.fullmatch(r"[0-9]+", mark):
        raise PublishError(f"Plex's voice activity mark {mark!r} isn't a version number; leaving the part unchanged")
    return int(mark) >= int(MARK_VERSION)


def mark_newer(mark: str | None) -> bool:
    """Whether a part's mark is a version newer than ``MARK_VERSION``: Plex's own newer analysis, never touched.

    Raises:
        PublishError: The mark isn't a version number.
    """
    return mark_done(mark) and int(mark or 0) > int(MARK_VERSION)


def _refusal(what: str) -> PublishError:
    return PublishError(
        f"Plex database looks different from the tested version ({what}); not writing voice activity. "
        f"{NEWER_PLEX_HINT}",
        state=Capability.UNSUPPORTED_SCHEMA,
    )


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}  # noqa: S608 - fixed table names


def check_schema(conn: sqlite3.Connection) -> None:
    """Refuse a library database whose tables differ from the tested version, or that has a trigger a write could fire.

    Raises:
        PublishError: UNSUPPORTED_SCHEMA.
    """
    for table, required in _REQUIRED_COLUMNS.items():
        if missing := required - _columns(conn, table):
            raise _refusal(f"table {table} lacks {sorted(missing)}")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='media_stream_settings'").fetchone():
        raise _refusal("it has a trigger on media_stream_settings")
    for (sql,) in conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name='media_parts'"):
        update = UPDATE_OF.search(sql or "")
        if update and (update.group(1) is None or "extra_data" in update.group(1).lower()):
            raise _refusal("it has a trigger on media_parts' extra_data")


def check_blobs_schema(conn: sqlite3.Connection) -> None:
    """Refuse a blobs database that differs from the tested version.

    Raises:
        PublishError: UNSUPPORTED_SCHEMA.
    """
    if missing := _BLOBS_COLUMNS - _columns(conn, "blobs"):
        raise _refusal(f"table blobs lacks {sorted(missing)}")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='blobs'").fetchone():
        raise _refusal("it has a trigger on blobs")
    unique = [
        row[1]
        for row in conn.execute("PRAGMA index_list(blobs)")
        if row[2] and not row[4] and [c[2] for c in conn.execute(f"PRAGMA index_info({row[1]!r})")] == _BLOBS_UNIQUE
    ]
    if not unique:
        raise _refusal("blobs has no unique index on linked_type, linked_id and blob_type")


_PART_SELECT = (
    "SELECT mp.id, mi.id, md.id, md.metadata_type, mp.file, mp.hash, mp.size, mp.updated_at, mi.duration, "
    "mp.extra_data FROM media_parts mp JOIN media_items mi ON mi.id = mp.media_item_id "
    "JOIN metadata_items md ON md.id = mi.metadata_item_id "
)
# Plex's optimized copies are never analysed, as for loudness.
_LIVE = "mp.deleted_at IS NULL AND mi.deleted_at IS NULL AND " + NOT_OPTIMIZED_COPY


def mark_of(extra_data: str | None) -> str | None:
    try:
        return decode_extra_data(extra_data)[0].get(MARK_FIELD)
    except PublishError:
        return "unreadable"


def _parts(conn: sqlite3.Connection, where: str, params: Sequence[object]) -> list[VoicePart]:
    rows = conn.execute(f"{_PART_SELECT}WHERE {where} AND {_LIVE} ORDER BY mp.id", params).fetchall()  # noqa: S608
    if not rows:
        return []
    language = conn.execute("SELECT default_audio_language FROM accounts WHERE id = ?", (OWNER_ACCOUNT,)).fetchone()
    parts = []
    for row in rows:
        tracks = tuple(
            AudioTrack(stream_id, int(index), str(codec or ""), stream_language)
            for stream_id, index, codec, stream_language in conn.execute(
                'SELECT id, "index", codec, language FROM media_streams '
                'WHERE media_part_id = ? AND stream_type_id = ? AND "index" IS NOT NULL ORDER BY "index"',
                (row[0], AUDIO),
            )
        )
        selected = conn.execute(
            "SELECT selected_audio_stream_id FROM media_part_settings WHERE media_part_id = ? AND account_id = ?",
            (row[0], OWNER_ACCOUNT),
        ).fetchone()
        parts.append(
            VoicePart(
                row[0],
                row[1],
                row[2],
                row[3],
                row[4],
                row[5],
                row[6],
                row[7],
                row[8],
                mark_of(row[9]),
                tracks,
                selected[0] or None if selected else None,
                language[0] if language else None,
            )
        )
    return parts


def _read_part(conn: sqlite3.Connection, part_id: int) -> VoicePart | None:
    found = _parts(conn, "mp.id = ?", (part_id,))
    return found[0] if found else None


def _same_part(current: VoicePart | None, expected: VoicePart) -> VoicePart:
    if current is None or current.identity() != expected.identity():
        raise SourceChangedError("Plex's file changed during analysis; retry after its scan")
    return current


def _check_schema_for_read(db: LocalVoiceDb, conn: sqlite3.Connection) -> None:
    # The guarded database skips the table check when it passed moments ago; any other runs it every time.
    getattr(db, "check_schema_for_read", check_schema)(conn)


def read_parts(db: LocalVoiceDb, plex_paths: list[str], *, deadline: float) -> tuple[list[VoicePart], bool]:
    """The live parts at these paths (as Plex names them), with their audio tracks and voice activity mark.

    Returns:
        The parts, and whether Plex has a live part there at all. A part of another type than movie or episode comes
        back with its ``metadata_type`` set; the job skips it.

    Raises:
        PublishError: The database couldn't be read or isn't the tested schema.
    """
    if not plex_paths:
        return [], False
    marks = ",".join("?" * len(plex_paths))
    try:
        with db._database(read_only=True, deadline=deadline) as conn:
            _check_schema_for_read(db, conn)
            parts = _parts(conn, f"mp.file IN ({marks})", plex_paths)
    except sqlite3.Error as exc:
        raise publish_error_from_sqlite(exc) from exc
    return parts, bool(parts)


def blob_part_ids(db: LocalVoiceDb, *, deadline: float) -> frozenset[int]:
    """The ids of the parts that have a voice activity blob, in one query."""
    try:
        with db._blobs_database(read_only=True, deadline=deadline) as conn:
            check_blobs_schema(conn)
            rows = conn.execute(
                "SELECT linked_id FROM blobs WHERE linked_type = ? AND blob_type = ?",
                (voice_blob.LINKED_TYPE, voice_blob.BLOB_TYPE),
            ).fetchall()
    except sqlite3.Error as exc:
        raise publish_error_from_sqlite(exc) from exc
    return frozenset(row[0] for row in rows if isinstance(row[0], int))


def _offset_rows(conn: sqlite3.Connection, part_id: int) -> Iterator[tuple[int, dict[str, str], bool]]:
    """The subtitle stream settings rows of a part that hold a cached shift: row id, fields and whether the row is
    URL-encoded. They are decoded to be matched, since a URL-encoded row spells the key ``at%3AautoOffset``.

    Raises:
        PublishError: A row isn't in a form this app knows.
    """
    rows = conn.execute(
        "SELECT mss.id, mss.extra_data FROM media_stream_settings mss "
        "JOIN media_streams ms ON ms.id = mss.media_stream_id WHERE ms.media_part_id = ? AND ms.stream_type_id = ?",
        (part_id, SUBTITLE),
    ).fetchall()
    for row_id, extra_data in rows:
        fields, url_form = decode_extra_data(extra_data)
        if any(key.startswith(OFFSET_PREFIX) for key in fields):
            yield row_id, fields, url_form


def clear_offsets(conn: sqlite3.Connection, part_id: int) -> int:
    """Remove Plex's cached ``at:autoOffset*`` shifts from every account's subtitle streams of a part.

    A row that held only those keys is deleted; any other row loses just them.

    Returns:
        How many rows changed.
    """
    changed = 0
    for row_id, fields, url_form in _offset_rows(conn, part_id):
        kept = {k: v for k, v in fields.items() if k != "url" and not k.startswith(OFFSET_PREFIX)}
        if kept:
            conn.execute(
                "UPDATE media_stream_settings SET extra_data = ? WHERE id = ?",
                (encode_extra_data(kept, url_form=url_form), row_id),
            )
        else:
            conn.execute("DELETE FROM media_stream_settings WHERE id = ?", (row_id,))
        changed += 1
    return changed


def _check_blob(blob: bytes, expected: VoicePart) -> None:
    if expected.duration_ms is None:
        raise PublishError("Plex has no duration for this file; not writing voice activity")
    try:
        seconds = len(voice_blob.decode(blob))
    except ValueError as exc:
        raise PublishError(f"Refusing a voice activity blob that isn't Plex's format: {exc}") from exc
    if seconds != voice_blob.seconds_for(expected.duration_ms):
        raise PublishError(
            f"Refusing a voice activity blob of the wrong length ({seconds} s for a file Plex lists as "
            f"{voice_blob.seconds_for(expected.duration_ms)} s)"
        )


def _blob_row(conn: sqlite3.Connection, part_id: int) -> tuple | None:
    return conn.execute(
        f"SELECT {_BLOB_COLUMNS} FROM blobs WHERE linked_type = ? AND linked_id = ? AND blob_type = ?",  # noqa: S608
        (voice_blob.LINKED_TYPE, part_id, voice_blob.BLOB_TYPE),
    ).fetchone()


def _commit(library: sqlite3.Connection) -> None:
    library.execute("COMMIT")


def _swap_blob(blobs: sqlite3.Connection, db: LocalVoiceDb, part_id: int, blob: bytes, deadline: float) -> tuple | None:
    """Replace the part's blob row with ours and commit; returns the row it replaced (None when there was none).

    Raises:
        DatabaseBusyError: Plex kept ``blobs.db``'s write lock past ``deadline``; nothing was changed.
    """
    db._begin_write(blobs, deadline)
    try:
        previous = _blob_row(blobs, part_id)
        blobs.execute(
            "DELETE FROM blobs WHERE linked_type = ? AND linked_id = ? AND blob_type = ?",
            (voice_blob.LINKED_TYPE, part_id, voice_blob.BLOB_TYPE),
        )
        blobs.execute(
            "INSERT INTO blobs (blob, linked_type, linked_id, linked_guid, created_at, blob_type) "
            "VALUES (?, ?, ?, NULL, ?, ?)",
            (blob, voice_blob.LINKED_TYPE, part_id, int(time.time()), voice_blob.BLOB_TYPE),
        )
        blobs.execute("COMMIT")
    except BaseException:
        if blobs.in_transaction:
            blobs.execute("ROLLBACK")
        raise
    return previous


def _restore_blob(
    db: LocalVoiceDb, blobs: sqlite3.Connection, part_id: int, ours: bytes, previous: tuple | None
) -> None:
    """Put the replaced blob row back, or delete ours when there was none. Runs on the open ``blobs.db`` connection
    with no new checks. A failure is logged, not raised: the error that made the write fail is the one to report."""
    try:
        db._begin_write(blobs, time.monotonic() + WORKER_BUSY_TIMEOUT_S)
        try:
            now = _blob_row(blobs, part_id)
            if now is not None and now[1] == ours:
                blobs.execute("DELETE FROM blobs WHERE id = ?", (now[0],))
                if previous is not None:
                    blobs.execute(f"INSERT INTO blobs ({_BLOB_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?)", previous)  # noqa: S608
            blobs.execute("COMMIT")
        except BaseException:
            if blobs.in_transaction:
                blobs.execute("ROLLBACK")
            raise
    except Exception as exc:
        logger.error("Voice activity: couldn't put back Plex's earlier blob for part {}: {}", part_id, exc)


def _already_done(current: VoicePart, existing: tuple | None, replace_own: str | None) -> bool:
    """Whether the part is done with a blob that isn't this app's to replace.

    Raises:
        PublishError: The mark is a newer version than this app writes (UNSUPPORTED_SCHEMA), or isn't a version.
    """
    if mark_newer(current.mark):
        raise _refusal("its voice activity mark is a newer version than this app writes")
    if mark_done(current.mark) and existing is not None:
        # A sha256 is never "", so a "" replace_own already fails the compare; this keeps it a deliberate second guard.
        return not replace_own or hashlib.sha256(existing[1]).hexdigest() != replace_own
    return False


def _merged_extra_data(conn: sqlite3.Connection, part_id: int) -> str | None:
    """The part's extra_data with the done mark and a zeroed error count; None when it is already so."""
    before = conn.execute("SELECT extra_data FROM media_parts WHERE id = ?", (part_id,)).fetchone()[0]
    fields, url_form = decode_extra_data(before)
    if not mark_done(fields.get(MARK_FIELD)):
        fields[MARK_FIELD] = MARK_VERSION
    if ERROR_FIELD in fields:
        fields[ERROR_FIELD] = "0"
    after = encode_extra_data(fields, url_form=url_form)
    return None if _same_extra_data(before, after) else after


def _begin_library_write(db: LocalVoiceDb, library: sqlite3.Connection, deadline: float) -> None:
    """``BEGIN IMMEDIATE`` on the library, with the library's process lock (not ``blobs.db``'s, opened after it) as the
    one marked waiting for Plex, so another task's busy message names Plex."""
    held_before = getattr(_thread_state, "holding", None)
    _thread_state.holding = _db_lock(db._path() or "")  # the library is open, so its path is known
    try:
        db._begin_write(library, deadline)
    finally:
        _thread_state.holding = held_before


def _write_both(
    db: LocalVoiceDb,
    library: sqlite3.Connection,
    blobs: sqlite3.Connection,
    part_id: int,
    blob: bytes,
    expected: VoicePart,
    *,
    deadline: float,
    source: SourceFingerprint | None,
    cancel_check: Callable[[], bool] | None,
    replace_own: str | None,
) -> bool:
    """The library transaction, with the blob swapped in ``blobs.db`` before it commits. False when the part turned
    out to be done already."""
    check_schema(library)
    check_blobs_schema(blobs)
    _begin_library_write(db, library, deadline)
    try:
        if source is not None:
            source.verify()
        current = _same_part(_read_part(library, part_id), expected)
        if _already_done(current, _blob_row(blobs, part_id), replace_own):
            library.execute("ROLLBACK")
            return False
        if cancel_check and cancel_check():
            raise PublishError(CANCELLED)
        after = _merged_extra_data(library, part_id)
        if after is not None:
            library.execute("UPDATE media_parts SET extra_data = ? WHERE id = ?", (after, part_id))
        clear_offsets(library, part_id)
        previous = _swap_blob(blobs, db, part_id, blob, min(deadline, time.monotonic() + BLOB_LOCK_WAIT_S))
        try:
            _commit(library)
        except BaseException:
            # Plex's library lock must not stay held through the restore's wait for blobs.db.
            if library.in_transaction:
                library.execute("ROLLBACK")
            _restore_blob(db, blobs, part_id, blob, previous)
            raise
    except BaseException:
        if library.in_transaction:
            library.execute("ROLLBACK")
        raise
    return True


def _read_back(db: LocalVoiceDb, part_id: int, blob: bytes, deadline: float) -> str | None:
    """What Plex's database doesn't show of the write, or None when it shows all of it."""
    with db._blobs_database(read_only=True, deadline=deadline) as conn:
        row = _blob_row(conn, part_id)
    if row is None or row[1] != blob:
        return "Plex's database doesn't hold the voice activity blob just written"
    with db._database(read_only=True, deadline=deadline) as conn:
        mark = conn.execute("SELECT extra_data FROM media_parts WHERE id = ?", (part_id,)).fetchone()
        if mark is None or not mark_done(mark_of(mark[0])):
            return "Plex's database doesn't show the voice activity mark just written"
        if next(_offset_rows(conn, part_id), None) is not None:
            return "Plex's database still holds the cached subtitle shift it should have dropped"
    return None


def write_part(
    db: LocalVoiceDb,
    part_id: int,
    blob: bytes,
    *,
    deadline: float,
    expected: VoicePart,
    source: SourceFingerprint | None = None,
    cancel_check: Callable[[], bool] | None = None,
    replace_own: str | None = None,
) -> bool:
    """Write a part's voice activity blob and done mark, and drop the cached subtitle shifts.

    The order is fixed so a failure leaves Plex as it was. The library transaction opens first and does every check
    and edit; then the blob is swapped and committed in ``blobs.db`` (waiting for its lock only ``BLOB_LOCK_WAIT_S``);
    then the library commits. Busy at either lock rolls the library back with ``blobs.db`` untouched. The earlier blob
    is put back only when the library commit itself fails.

    Args:
        db: The server's Plex database.
        part_id: ``media_parts.id``.
        blob: The speech map (``voice.blob.encode``).
        deadline: When to stop waiting for the database locks.
        expected: The part as read before analysis; checked again inside the transaction.
        source: The audio file's fingerprint from before analysis.
        cancel_check: Checked before the write and again inside the library transaction.
        replace_own: The sha256 of the blob this app wrote earlier. A done part with that blob is written again (a
            redo); a done part with any other blob is left alone.

    Returns:
        True when written; False when the part is done and has a blob (Plex, or another job, got there first).

    Raises:
        SourceChangedError: The part or the audio file changed since ``expected``.
        WrittenUnconfirmed: Written and committed, but the read-back didn't show all of it.
        PublishError: The write failed and Plex is as it was (UNSUPPORTED_SCHEMA when the part's mark is a newer
            version than this app writes).
    """
    _check_blob(blob, expected)
    try:
        with db._database(read_only=True, deadline=deadline) as conn:
            _check_schema_for_read(db, conn)
            current = _same_part(_read_part(conn, part_id), expected)
        with db._blobs_database(read_only=True, deadline=deadline) as conn:
            check_blobs_schema(conn)
            existing = _blob_row(conn, part_id)
        if _already_done(current, existing, replace_own):
            return False
        if cancel_check and cancel_check():
            raise PublishError(CANCELLED)
        with db._write_connections(deadline=deadline) as (library, blobs):
            written = _write_both(
                db,
                library,
                blobs,
                part_id,
                blob,
                expected,
                deadline=deadline,
                source=source,
                cancel_check=cancel_check,
                replace_own=replace_own,
            )
    except sqlite3.Error as exc:
        raise publish_error_from_sqlite(exc) from exc
    if not written:
        return False
    try:
        problem = _read_back(db, part_id, blob, deadline)
    except (sqlite3.Error, PublishError) as exc:
        problem = f"Voice activity was saved, but reading it back to confirm failed: {exc}"
    if problem:
        raise WrittenUnconfirmed(problem)
    return True
