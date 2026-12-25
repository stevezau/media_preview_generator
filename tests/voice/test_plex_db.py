"""Reading Plex's voice activity state and writing a blob and the done mark the way Plex does."""

from __future__ import annotations

import json
import sqlite3
import time
from unittest.mock import MagicMock

import pytest

from media_preview_generator.loudness.plex_db import SourceChangedError
from media_preview_generator.markers.publishers.base import Capability, DatabaseBusyError, PublishError
from media_preview_generator.markers.publishers.plex_db import decode_extra_data, encode_extra_data
from media_preview_generator.voice import plex_db
from media_preview_generator.voice.plex_db import MARK_FIELD
from media_preview_generator.voice.tracks import AudioTrack
from tests.voice.conftest import FILE, OFFSETS_ONLY, execute, make_blob, query

DEADLINE = 1e12


def _read(plex):
    parts, in_plex = plex_db.read_parts(plex.db, [FILE], deadline=DEADLINE)
    assert in_plex
    return parts[0]


def _write(plex, blob=None, *, expected=None, **kwargs):
    part = expected or _read(plex)
    return plex_db.write_part(plex.db, 1, blob or make_blob(), deadline=DEADLINE, expected=part, **kwargs)


def _blob_rows(plex):
    return query(plex.blobs, "SELECT id, blob, linked_type, linked_id, linked_guid, created_at, blob_type FROM blobs")


def _part_extra(plex):
    return query(plex.lib, "SELECT extra_data FROM media_parts WHERE id = 1")[0][0]


def _set_part_extra(plex, fields, **kwargs):
    execute(plex.lib, "UPDATE media_parts SET extra_data = ? WHERE id = 1", (encode_extra_data(fields, **kwargs),))


def _add_blob(plex, data=None, part_id=1):
    execute(
        plex.blobs,
        "INSERT INTO blobs (blob, linked_type, linked_id, linked_guid, created_at, blob_type) "
        "VALUES (?, 'media_part', ?, NULL, 5, 8)",
        (data or make_blob(speech=(0,)), part_id),
    )


def test_read_parts_fields(plex):
    execute(
        plex.lib,
        "INSERT INTO media_part_settings (account_id, media_part_id, selected_audio_stream_id) VALUES (1, 1, 12)",
    )
    _set_part_extra(plex, {MARK_FIELD: "1"})
    part = _read(plex)
    assert part.part_id == 1 and part.media_item_id == 1 and part.metadata_item_id == 1
    assert part.metadata_type == 1
    assert (part.file, part.part_hash, part.size, part.updated_at) == (FILE, "abc", 4096, 1000)
    assert part.duration_ms == 10500
    assert part.mark == "1"
    assert part.tracks == (AudioTrack(11, 1, "aac", "ja"), AudioTrack(12, 2, "ac3", "en-US"))
    assert part.selected_stream_id == 12
    assert part.default_language == "en"


@pytest.mark.parametrize("field", plex_db.VoicePart._fields)
def test_identity_is_every_field_but_the_mark(plex, field):
    part = _read(plex)
    changed = part._replace(**{field: "something else"})

    assert (changed.identity() == part.identity()) is (field == "mark")


def test_read_parts_without_settings_or_mark(plex):
    part = _read(plex)
    assert part.mark is None and part.selected_stream_id is None


def test_read_parts_other_account_selection_ignored(plex):
    execute(
        plex.lib,
        "INSERT INTO media_part_settings (account_id, media_part_id, selected_audio_stream_id) VALUES (2, 1, 12)",
    )
    assert _read(plex).selected_stream_id is None


def test_read_parts_unknown_path(plex):
    assert plex_db.read_parts(plex.db, ["/nowhere.mkv"], deadline=DEADLINE) == ([], False)
    assert plex_db.read_parts(plex.db, [], deadline=DEADLINE) == ([], False)


def test_read_parts_excludes_optimized_and_deleted(plex):
    copy = "/data/Plex Versions/Optimized for TV/Film.mp4"
    execute(plex.lib, "INSERT INTO media_items (id, metadata_item_id, duration, proxy_type) VALUES (2, 1, 5000, 42)")
    execute(plex.lib, "INSERT INTO media_parts (id, media_item_id, file) VALUES (2, 2, ?)", (copy,))
    execute(plex.lib, "INSERT INTO media_parts (id, media_item_id, file, deleted_at) VALUES (3, 1, '/gone.mkv', 5)")
    assert plex_db.read_parts(plex.db, [copy, "/gone.mkv"], deadline=DEADLINE) == ([], False)
    execute(plex.lib, "UPDATE media_parts SET deleted_at = 5 WHERE id = 1")
    assert plex_db.read_parts(plex.db, [FILE], deadline=DEADLINE) == ([], False)


def test_extras_and_music_flagged(plex):
    execute(plex.lib, "UPDATE metadata_items SET metadata_type = 12 WHERE id = 1")
    assert _read(plex).metadata_type == 12
    execute(plex.lib, "UPDATE metadata_items SET metadata_type = 4 WHERE id = 1")
    assert _read(plex).metadata_type == 4


@pytest.mark.parametrize(("mark", "done"), [(None, False), ("1", False), ("2", True), ("3", True)])
def test_mark_done_each_value(mark, done):
    assert plex_db.mark_done(mark) is done


@pytest.mark.parametrize("mark", ["x", "", "-1", "2.0"])
def test_mark_done_junk_raises(mark):
    with pytest.raises(PublishError):
        plex_db.mark_done(mark)


def test_blob_part_ids_one_query_only_type8_media_part(plex):
    _add_blob(plex, part_id=7)
    execute(
        plex.blobs, "INSERT INTO blobs (blob, linked_type, linked_id, blob_type) VALUES (x'00', 'media_part', 8, 3)"
    )
    execute(
        plex.blobs, "INSERT INTO blobs (blob, linked_type, linked_id, blob_type) VALUES (x'00', 'metadata_item', 9, 8)"
    )
    seen = []
    real = sqlite3.connect

    def spy(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.set_trace_callback(lambda sql: seen.append(sql) if sql.lstrip().upper().startswith("SELECT") else None)
        return conn

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sqlite3, "connect", spy)
        ids = plex_db.blob_part_ids(plex.db, deadline=DEADLINE)
    assert ids == frozenset({7})
    assert len([s for s in seen if "FROM blobs" in s]) == 1


def test_write_inserts_blob_then_marks(plex):
    data = make_blob()
    before = int(time.time())
    assert _write(plex, data) is True
    [(row_id, stored, linked_type, linked_id, guid, created, blob_type)] = _blob_rows(plex)
    assert (stored, linked_type, linked_id, guid, blob_type) == (data, "media_part", 1, None, 8)
    assert before <= created <= int(time.time())
    fields, url_form = decode_extra_data(_part_extra(plex))
    assert fields[MARK_FIELD] == "2" and not url_form
    assert json.loads(_part_extra(plex))["url"]


def test_write_replaces_blob_without_mark(plex):
    _add_blob(plex)
    data = make_blob(speech=(5,))
    assert _write(plex, data) is True
    assert [r[1] for r in _blob_rows(plex)] == [data]
    assert decode_extra_data(_part_extra(plex))[0][MARK_FIELD] == "2"


def test_write_skips_done_part(plex):
    old = make_blob(speech=(0,))
    _add_blob(plex, old)
    _set_part_extra(plex, {MARK_FIELD: "2"})
    assert _write(plex, make_blob(speech=(5,))) is False
    assert [r[1] for r in _blob_rows(plex)] == [old]


def test_write_replaces_own_blob_for_redo(plex):
    import hashlib

    old = make_blob(speech=(0,))
    _add_blob(plex, old)
    _set_part_extra(plex, {MARK_FIELD: "2"})
    new = make_blob(speech=(5,))
    assert _write(plex, new, replace_own=hashlib.sha256(b"someone else's").hexdigest()) is False
    assert _write(plex, new, replace_own=hashlib.sha256(old).hexdigest()) is True
    assert [r[1] for r in _blob_rows(plex)] == [new]


def test_an_empty_replace_own_never_replaces_a_blob(plex):
    """ "" is the sentinel of a record that names no blob: it matches nothing, whatever Plex holds."""
    old = make_blob(speech=(0,))
    _add_blob(plex, old)
    _set_part_extra(plex, {MARK_FIELD: "2"})
    assert _write(plex, make_blob(speech=(5,)), replace_own="") is False
    assert [r[1] for r in _blob_rows(plex)] == [old]


@pytest.mark.parametrize("with_blob", [False, True])
def test_newer_mark_is_not_ours_to_touch(plex, with_blob):
    if with_blob:
        _add_blob(plex)
    _set_part_extra(plex, {MARK_FIELD: "3"})
    before_extra, before_blobs = _part_extra(plex), _blob_rows(plex)
    with pytest.raises(PublishError) as refused:
        _write(plex, replace_own="x")
    assert refused.value.state is Capability.UNSUPPORTED_SCHEMA
    assert _part_extra(plex) == before_extra and _blob_rows(plex) == before_blobs


@pytest.mark.parametrize(("mark", "newer"), [(None, False), ("1", False), ("2", False), ("3", True), ("10", True)])
def test_mark_newer_each_value(mark, newer):
    assert plex_db.mark_newer(mark) is newer


def test_mark_newer_junk_raises():
    with pytest.raises(PublishError):
        plex_db.mark_newer("x")


@pytest.mark.parametrize("present", [True, False])
def test_error_count_reset_only_if_present(plex, present):
    _set_part_extra(plex, {"pv:vadErrorCount": "4"} if present else {"ma:other": "x"})
    _write(plex)
    fields = decode_extra_data(_part_extra(plex))[0]
    assert fields.get("pv:vadErrorCount") == ("0" if present else None)
    assert fields[MARK_FIELD] == "2"
    assert fields.get("ma:other", "x") == "x"


def test_url_form_preserved(plex):
    _set_part_extra(plex, {"pv:vadErrorCount": "1"}, url_form=True)
    _write(plex)
    stored = _part_extra(plex)
    assert not stored.startswith("{")
    fields, url_form = decode_extra_data(stored)
    assert url_form and fields == {MARK_FIELD: "2", "pv:vadErrorCount": "0"}


def test_junk_mark_leaves_part_alone(plex):
    _set_part_extra(plex, {MARK_FIELD: "x"})
    before = _part_extra(plex)
    with pytest.raises(PublishError):
        _write(plex)
    assert _part_extra(plex) == before and _blob_rows(plex) == []


def _settings(plex, stream_id, extra, account=1):
    execute(
        plex.lib,
        "INSERT INTO media_stream_settings (account_id, media_stream_id, extra_data) VALUES (?, ?, ?)",
        (account, stream_id, extra),
    )


def test_offsets_cleared_all_accounts_subtitles_only(plex):
    execute(plex.lib, "INSERT INTO media_parts (id, media_item_id, file) VALUES (2, 1, '/other.mkv')")
    execute(
        plex.lib,
        'INSERT INTO media_streams (id, stream_type_id, "index", media_part_id, media_item_id) VALUES (31, 3, 3, 2, 1)',
    )
    mixed = encode_extra_data({"at:autoOffset": "-500", "at:autoOffsetVersion": "4", "ma:keep": "1"})
    _settings(plex, 21, OFFSETS_ONLY, account=1)
    _settings(plex, 21, OFFSETS_ONLY, account=2)
    _settings(plex, 22, mixed)
    _settings(plex, 11, OFFSETS_ONLY)  # an audio stream: left alone
    _settings(plex, 31, OFFSETS_ONLY)  # another part's subtitle: left alone
    _write(plex)
    rows = {
        (s, a): e
        for s, a, e in query(plex.lib, "SELECT media_stream_id, account_id, extra_data FROM media_stream_settings")
    }
    assert set(rows) == {(22, 1), (11, 1), (31, 1)}
    assert rows[(11, 1)] == OFFSETS_ONLY and rows[(31, 1)] == OFFSETS_ONLY
    assert decode_extra_data(rows[(22, 1)])[0] == {"ma:keep": "1", "url": "ma%3Akeep=1"}


def test_clear_offsets_returns_changed_row_count(plex):
    _settings(plex, 21, OFFSETS_ONLY)
    _settings(plex, 22, encode_extra_data({"ma:keep": "1"}))
    conn = sqlite3.connect(plex.lib, isolation_level=None)
    assert plex_db.clear_offsets(conn, 1) == 1
    assert plex_db.clear_offsets(conn, 1) == 0


@pytest.mark.parametrize("had_blob", [True, False])
def test_identity_change_leaves_previous_blob(plex, had_blob, monkeypatch):
    if had_blob:
        _add_blob(plex, make_blob(speech=(0,)))
    original_rows = _blob_rows(plex)
    expected = _read(plex)
    begin = plex.db._begin_write
    begun = []

    def begin_after_a_rescan(conn, deadline):
        # Plex rescans the file just before the first transaction, the library one.
        begun.append(1)
        if len(begun) == 1:
            execute(plex.lib, "UPDATE media_parts SET size = 1 WHERE id = 1")
        begin(conn, deadline)

    monkeypatch.setattr(plex.db, "_begin_write", begin_after_a_rescan)
    with pytest.raises(SourceChangedError):
        _write(plex, make_blob(speech=(7,)), expected=expected)
    assert _blob_rows(plex) == original_rows
    assert _part_extra(plex) is None


def test_identity_change_before_any_write_leaves_everything(plex):
    expected = _read(plex)
    execute(plex.lib, "UPDATE media_parts SET hash = 'other' WHERE id = 1")
    with pytest.raises(SourceChangedError):
        _write(plex, expected=expected)
    assert _blob_rows(plex) == []


def test_source_changed_restores(plex):
    old = make_blob(speech=(0,))
    _add_blob(plex, old)
    before = _blob_rows(plex)
    source = MagicMock()
    source.verify.side_effect = SourceChangedError("changed")
    with pytest.raises(SourceChangedError):
        _write(plex, source=source)
    assert _blob_rows(plex) == before and _part_extra(plex) is None


def test_cancel_before_commit_restores(plex):
    _settings(plex, 21, OFFSETS_ONLY)
    answers = iter([False, True])  # not before the blob is written, then inside the library transaction
    with pytest.raises(PublishError, match="cancelled"):
        _write(plex, cancel_check=lambda: next(answers))
    assert _blob_rows(plex) == [] and _part_extra(plex) is None
    assert query(plex.lib, "SELECT extra_data FROM media_stream_settings") == [(OFFSETS_ONLY,)]


def test_other_blob_rows_untouched_bytewise(plex):
    _add_blob(plex, make_blob(speech=(1,)), part_id=5)
    _add_blob(plex, make_blob(speech=(2,)), part_id=6)
    execute(
        plex.blobs,
        "INSERT INTO blobs (blob, linked_type, linked_id, linked_guid, created_at, blob_type) VALUES (x'ff00', 'media_part', 1, NULL, 9, 3)",
    )
    others = [r for r in _blob_rows(plex) if r[3] != 1 or r[6] != 8]
    _write(plex)
    after = _blob_rows(plex)
    assert [r for r in after if r[3] != 1 or r[6] != 8] == others
    assert len(after) == len(others) + 1


SECONDS_OFF = 12


def test_blob_of_wrong_length_refused(plex):
    with pytest.raises(PublishError, match="length"):
        _write(plex, make_blob(seconds=SECONDS_OFF))
    assert _blob_rows(plex) == []


def test_read_back_mismatch_raises_after_the_write_stands(plex, monkeypatch):
    monkeypatch.setattr(plex_db, "_read_back", lambda *a, **k: "Plex's blob differs")
    data = make_blob()
    with pytest.raises(plex_db.WrittenUnconfirmed, match="differs"):
        _write(plex, data)
    assert [r[1] for r in _blob_rows(plex)] == [data]
    assert decode_extra_data(_part_extra(plex))[0][MARK_FIELD] == "2"


@pytest.mark.parametrize("url_form", [False, True], ids=["json", "url-encoded"])
def test_a_shift_left_behind_is_not_confirmed(plex, monkeypatch, url_form):
    _settings(plex, 21, encode_extra_data({"at:autoOffset": "-500"}, url_form=url_form))
    monkeypatch.setattr(plex_db, "clear_offsets", lambda conn, part_id: 0)

    with pytest.raises(plex_db.WrittenUnconfirmed, match="subtitle shift"):
        _write(plex)


@pytest.mark.parametrize(
    ("duration_ms", "data", "message"),
    [(None, make_blob(), "no duration"), (10500, b"not gzip", "isn't Plex's format")],
    ids=["no duration", "not a blob"],
)
def test_a_blob_that_cannot_be_checked_is_refused(plex, duration_ms, data, message):
    expected = _read(plex)._replace(duration_ms=duration_ms)
    with pytest.raises(PublishError, match=message):
        _write(plex, data, expected=expected)
    assert _blob_rows(plex) == [] and _part_extra(plex) is None


@pytest.mark.parametrize(
    ("undo", "message"),
    [
        (lambda plex: execute(plex.blobs, "DELETE FROM blobs"), "doesn't hold the voice activity blob"),
        (lambda plex: execute(plex.lib, "UPDATE media_parts SET extra_data = NULL"), "doesn't show the voice activity"),
        (
            lambda plex: _settings(plex, 21, encode_extra_data({"at:autoOffset": "-500"})),
            "still holds the cached subtitle shift",
        ),
    ],
    ids=["blob", "mark", "shift"],
)
def test_read_back_sees_what_another_program_undid(plex, monkeypatch, undo, message):
    real = plex_db._read_back

    def undo_then_read_back(*args):
        undo(plex)
        return real(*args)

    monkeypatch.setattr(plex_db, "_read_back", undo_then_read_back)
    with pytest.raises(plex_db.WrittenUnconfirmed, match=message):
        _write(plex)


def _hold_write_lock(path):
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    return holder


def test_busy_library_never_touches_blobs(plex, monkeypatch):
    monkeypatch.setattr(plex_db, "_swap_blob", lambda *a, **k: pytest.fail("blobs.db written before the library lock"))
    holder = _hold_write_lock(plex.lib)
    try:
        with pytest.raises(DatabaseBusyError):
            plex_db.write_part(plex.db, 1, make_blob(), deadline=time.monotonic() + 0.5, expected=_read(plex))
    finally:
        holder.close()
    assert _blob_rows(plex) == [] and _part_extra(plex) is None


def test_busy_blobs_rolls_back_library(plex, monkeypatch):
    monkeypatch.setattr(plex_db, "BLOB_LOCK_WAIT_S", 0.3)
    _settings(plex, 21, OFFSETS_ONLY)
    holder = _hold_write_lock(plex.blobs)
    try:
        with pytest.raises(DatabaseBusyError):
            _write(plex)
    finally:
        holder.close()
    assert _blob_rows(plex) == [] and _part_extra(plex) is None
    assert query(plex.lib, "SELECT extra_data FROM media_stream_settings") == [(OFFSETS_ONLY,)]


@pytest.mark.parametrize("had_blob", [True, False])
def test_library_commit_failure_puts_the_blob_back_without_new_checks(plex, monkeypatch, had_blob):
    if had_blob:
        _add_blob(plex, make_blob(speech=(0,)))
    original = _blob_rows(plex)
    expected = _read(plex)

    def failing_commit(conn):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(plex_db, "_commit", failing_commit)
    checks = MagicMock(side_effect=plex.db.file_checks)
    monkeypatch.setattr(plex.db, "file_checks", checks)
    with pytest.raises(PublishError):
        _write(plex, make_blob(speech=(7,)), expected=expected)
    assert _blob_rows(plex) == original and _part_extra(plex) is None
    assert checks.call_count == 1


@pytest.mark.parametrize("had_blob", [True, False])
def test_a_failed_commit_leaves_a_blob_plex_wrote_meanwhile(plex, monkeypatch, had_blob):
    if had_blob:
        _add_blob(plex, make_blob(speech=(0,)))
    expected = _read(plex)
    plexs = make_blob(speech=(8,))

    def plex_replaces_the_blob_then_commit_fails(conn):
        execute(plex.blobs, "UPDATE blobs SET blob = ?", (plexs,))
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(plex_db, "_commit", plex_replaces_the_blob_then_commit_fails)
    with pytest.raises(PublishError):
        _write(plex, make_blob(speech=(7,)), expected=expected)
    assert [r[1] for r in _blob_rows(plex)] == [plexs]
    assert _part_extra(plex) is None


def _drop_column(path, table, column):
    conn = sqlite3.connect(path)
    for name, sql in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (table,)
    ).fetchall():
        if column in sql:
            conn.execute(f'DROP INDEX "{name}"')
    conn.execute(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')
    conn.commit()
    conn.close()


@pytest.mark.parametrize(
    ("table", "column"),
    [("media_parts", "extra_data"), ("media_items", "duration"), ("metadata_items", "metadata_type"),
     ("media_streams", "language"), ("accounts", "default_audio_language"),
     ("media_part_settings", "selected_audio_stream_id"), ("media_stream_settings", "extra_data")],
)  # fmt: skip
def test_schema_refusal_missing_column(plex, table, column):
    _drop_column(plex.lib, table, column)
    with pytest.raises(PublishError, match="looks different") as caught:
        plex_db.read_parts(plex.db, [FILE], deadline=DEADLINE)
    assert caught.value.state is Capability.UNSUPPORTED_SCHEMA


def test_schema_refusal_triggers(plex):
    conn = sqlite3.connect(plex.lib)
    conn.execute("CREATE TRIGGER t1 AFTER UPDATE OF size ON media_parts BEGIN SELECT 1; END")
    conn.commit()
    conn.close()
    plex_db.read_parts(plex.db, [FILE], deadline=DEADLINE)  # a trigger on other columns is fine
    execute(plex.lib, "CREATE TRIGGER t2 AFTER UPDATE ON media_parts BEGIN SELECT 1; END")
    with pytest.raises(PublishError, match="media_parts"):
        plex_db.read_parts(plex.db, [FILE], deadline=DEADLINE)
    execute(plex.lib, "DROP TRIGGER t2")
    execute(plex.lib, "CREATE TRIGGER t3 AFTER DELETE ON media_stream_settings BEGIN SELECT 1; END")
    with pytest.raises(PublishError, match="media_stream_settings"):
        plex_db.read_parts(plex.db, [FILE], deadline=DEADLINE)


def test_schema_refusal_blobs(plex):
    assert plex_db.blob_part_ids(plex.db, deadline=DEADLINE) == frozenset()
    execute(plex.blobs, "CREATE TRIGGER b1 AFTER INSERT ON blobs BEGIN SELECT 1; END")
    with pytest.raises(PublishError, match="trigger on blobs"):
        plex_db.blob_part_ids(plex.db, deadline=DEADLINE)
    execute(plex.blobs, "DROP TRIGGER b1")
    execute(plex.blobs, "DROP INDEX index_blobs_on_linked_type_linked_id_and_blob_type")
    with pytest.raises(PublishError, match="unique index"):
        plex_db.blob_part_ids(plex.db, deadline=DEADLINE)


def test_schema_refusal_blobs_missing_column(plex):
    execute(plex.blobs, "DROP INDEX index_blobs_on_linked_type_linked_id_and_blob_type")
    execute(plex.blobs, "DROP INDEX index_blobs_on_linked_type_linked_guid_and_blob_type")
    execute(plex.blobs, "ALTER TABLE blobs DROP COLUMN linked_guid")
    with pytest.raises(PublishError, match="looks different"):
        plex_db.blob_part_ids(plex.db, deadline=DEADLINE)


def test_a_busy_library_is_worded_as_plex_busy_to_another_task(plex, monkeypatch):
    """While the writer waits for Plex's library lock, the library lock (not blobs.db's) is the one marked waiting."""
    import threading

    from media_preview_generator.markers.publishers.plex_db import PLEX_BUSY_PREFIX, _DatabaseLock, _holding_db_lock

    waiting = threading.Event()
    start_waiting = _DatabaseLock.start_waiting_for_plex

    def announce_the_wait(lock):
        since = start_waiting(lock)
        waiting.set()
        return since

    monkeypatch.setattr(_DatabaseLock, "start_waiting_for_plex", announce_the_wait)
    holder = _hold_write_lock(plex.lib)
    outcome: dict = {}

    def writer():
        outcome["written"] = plex_db.write_part(
            plex.db, 1, make_blob(), deadline=time.monotonic() + 60, expected=expected
        )

    expected = _read(plex)
    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert waiting.wait(30)
        with pytest.raises(DatabaseBusyError) as caught:
            with _holding_db_lock(str(plex.lib), time.monotonic() + 0.3):
                pass
    finally:
        holder.close()
        thread.join(30)
    assert str(caught.value).startswith(PLEX_BUSY_PREFIX)
    assert outcome == {"written": True}


def test_library_commit_failure_releases_the_library_before_restoring(plex, monkeypatch):
    expected = _read(plex)
    seen = {}

    def failing_commit(conn):
        raise sqlite3.OperationalError("disk I/O error")

    def restore(db, blobs, part_id, ours, previous):
        probe = sqlite3.connect(plex.lib, timeout=0, isolation_level=None)
        try:
            probe.execute("BEGIN IMMEDIATE")
            seen["free"] = True
            probe.execute("ROLLBACK")
        except sqlite3.OperationalError:
            seen["free"] = False
        finally:
            probe.close()

    monkeypatch.setattr(plex_db, "_commit", failing_commit)
    monkeypatch.setattr(plex_db, "_restore_blob", restore)
    with pytest.raises(PublishError):
        _write(plex, expected=expected)
    assert seen == {"free": True}
