"""loudness.undo restores only tracks still holding what the job wrote."""

from __future__ import annotations

import builtins
import json
import shutil
import sqlite3

import pytest

from media_preview_generator.loudness import plex_db
from media_preview_generator.loudness.undo import main as undo
from media_preview_generator.loudness.undo import restored
from media_preview_generator.markers.publishers.base import PublishError
from media_preview_generator.markers.publishers.plex_db import decode_extra_data, encode_extra_data

from .test_plex_db import BEFORE, FIELDS, PLEX_ANALYSED, db  # noqa: F401 - the fixture


def _extra(path, stream_id):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT extra_data FROM media_streams WHERE id = ?", (stream_id,)).fetchone()[0]
    finally:
        conn.close()


def test_restores_what_it_wrote_and_leaves_what_changed_since(db, tmp_path):  # noqa: F811
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    plex_db.write_stream(db, 12, FIELDS, deadline=1e12)
    conn = sqlite3.connect(db._path())
    conn.execute("UPDATE media_streams SET extra_data = 'changed by Plex' WHERE id = 12")
    conn.commit()
    conn.close()
    log = str(tmp_path / "loudness-writes.jsonl")

    assert undo(["--db", db._path(), "--log", log, "--dry-run"]) == 0
    assert _extra(db._path(), 11) == PLEX_ANALYSED
    assert undo(["--db", db._path(), "--log", log]) == 0
    assert _extra(db._path(), 11) == BEFORE
    assert _extra(db._path(), 12) == "changed by Plex"


def test_the_items_mark_is_restored_with_its_tracks(db, tmp_path):  # noqa: F811
    for stream_id in (11, 12):
        plex_db.write_stream(db, stream_id, FIELDS, deadline=1e12)
    assert plex_db.mark_item(db, 1, deadline=1e12) is True
    assert undo(["--db", db._path(), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 0
    conn = sqlite3.connect(db._path())
    try:
        assert conn.execute("SELECT extra_data FROM metadata_items WHERE id = 1").fetchone()[0] is None
    finally:
        conn.close()
    assert _extra(db._path(), 11) == BEFORE


def test_a_torn_last_line_is_skipped_and_the_rest_restored(db, tmp_path):  # noqa: F811
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    log = tmp_path / "loudness-writes.jsonl"
    with open(log, "a", encoding="utf-8") as fh:
        fh.write('{"stream_id": 12, "bef')
    assert undo(["--db", db._path(), "--log", str(log)]) == 0
    assert _extra(db._path(), 11) == BEFORE


@pytest.mark.parametrize("dry_run", [False, True], ids=["restore", "dry-run"])
def test_a_mistyped_db_path_is_one_plain_line_and_creates_nothing(tmp_path, capsys, dry_run):
    # A host path typed in the container, or "Application Support" unquoted: it was a sqlite3 traceback.
    log = tmp_path / "loudness-writes.jsonl"
    log.write_text("")
    missing = tmp_path / "nope" / "no-such.db"
    argv = ["--db", str(missing), "--log", str(log)]

    assert undo([*argv, "--dry-run"] if dry_run else argv) == 2
    said = capsys.readouterr().err.strip()
    assert said == f"Can't open the Plex database {missing} (unable to open database file); nothing changed."
    assert not missing.exists()


def test_a_file_that_isnt_a_database_is_one_plain_line(tmp_path, capsys):
    log = tmp_path / "loudness-writes.jsonl"
    log.write_text("")
    not_a_db = tmp_path / "com.plexapp.plugins.library.db"
    not_a_db.write_bytes(b"not sqlite" * 100)

    assert undo(["--db", str(not_a_db), "--log", str(log), "--dry-run"]) == 2
    said = capsys.readouterr().err.strip().splitlines()
    assert said == [f"Can't use the Plex database {not_a_db} (file is not a database); nothing changed."]


def test_a_database_plex_has_changed_the_schema_of_is_one_plain_line(tmp_path, capsys):
    # Plex updated since the tested version: check_schema's refusal, not its traceback.
    log = tmp_path / "loudness-writes.jsonl"
    log.write_text("")
    other = tmp_path / "com.plexapp.plugins.library.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE media_streams (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    assert undo(["--db", str(other), "--log", str(log), "--dry-run"]) == 2
    said = capsys.readouterr().err.strip().splitlines()
    assert len(said) == 1 and said[0].startswith("Plex database looks different from the tested version")


def test_a_missing_undo_record_is_one_plain_line_and_changes_nothing(db, tmp_path, capsys):  # noqa: F811
    # It was a FileNotFoundError traceback.
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    missing = tmp_path / "no-such.jsonl"

    assert undo(["--db", db._path(), "--log", str(missing)]) == 2
    said = capsys.readouterr().err.strip()
    assert said == f"Can't read the undo record {missing} (No such file or directory); nothing changed."
    assert _extra(db._path(), 11) == PLEX_ANALYSED


def test_a_row_plex_changed_since_loses_only_the_fields_the_job_added(db, tmp_path):  # noqa: F811
    for stream_id in (11, 12):
        plex_db.write_stream(db, stream_id, FIELDS, deadline=1e12)
    assert plex_db.mark_item(db, 1, deadline=1e12) is True
    conn = sqlite3.connect(db._path())
    marked = conn.execute("SELECT extra_data FROM metadata_items WHERE id = 1").fetchone()[0]
    newer = encode_extra_data({**decode_extra_data(marked)[0], "pv:thumbBlurHash": "new poster"})
    conn.execute("UPDATE metadata_items SET extra_data = ? WHERE id = 1", (newer,))
    conn.commit()
    conn.close()
    assert undo(["--db", db._path(), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 0
    conn = sqlite3.connect(db._path())
    try:
        item = conn.execute("SELECT extra_data FROM metadata_items WHERE id = 1").fetchone()[0]
    finally:
        conn.close()
    assert item == encode_extra_data({"pv:thumbBlurHash": "new poster"})  # the mark gone, Plex's change kept
    assert _extra(db._path(), 11) == BEFORE


def test_restored_leaves_a_row_whose_added_fields_changed():
    before = encode_extra_data({"ma:a": "1"})
    after = encode_extra_data({"ma:a": "1", "ln:loudness": "-20.00"})
    assert restored(before, after, after) == before
    assert restored(before, after, encode_extra_data({"ma:a": "2", "ln:loudness": "-20.00"})) == encode_extra_data(
        {"ma:a": "2"}
    )
    assert restored(before, after, encode_extra_data({"ma:a": "1", "ln:loudness": "-19.00"})) is False


def test_restored_leaves_a_row_it_cant_read():
    assert restored(None, encode_extra_data({"ln:loudness": "-20.00"}), "[1]") is False


def test_legacy_unscoped_records_are_refused(tmp_path):
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    log = tmp_path / "loudness-writes.jsonl"
    log.write_text('{"stream_id": 1, "before": null, "after": "x"}\n')
    assert undo(["--db", str(empty), "--log", str(log)]) == 2


def test_undo_refuses_while_plex_has_the_database_open(db, tmp_path, monkeypatch, capsys):  # noqa: F811
    from media_preview_generator.loudness import undo as undo_module

    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)  # something to undo
    monkeypatch.setattr(undo_module, "shm_lock_held_elsewhere", lambda path: True)

    assert undo(["--db", db._path(), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 2
    assert capsys.readouterr().err == "Plex has the database open; stop Plex first.\n"
    assert _extra(db._path(), 11) == PLEX_ANALYSED


def test_record_for_another_database_cannot_remove_native_analysis(db, tmp_path):  # noqa: F811
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    another = tmp_path / "another-plex.db"
    shutil.copyfile(db._path(), another)
    assert undo(["--db", str(another), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 2
    assert _extra(str(another), 11) == PLEX_ANALYSED
    assert _extra(db._path(), 11) == PLEX_ANALYSED


def test_shared_log_restores_only_requested_database(db, tmp_path):  # noqa: F811
    from media_preview_generator.markers.publishers.plex_db import LocalPlexDb

    another = tmp_path / "another-plex.db"
    shutil.copyfile(db._path(), another)
    other = LocalPlexDb(lambda: str(another))
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    plex_db.write_stream(other, 11, FIELDS, deadline=1e12)
    log = str(tmp_path / "loudness-writes.jsonl")
    assert undo(["--db", db._path(), "--log", log]) == 0
    assert _extra(db._path(), 11) == BEFORE
    assert _extra(str(another), 11) == PLEX_ANALYSED
    assert undo(["--db", str(another), "--log", log]) == 0
    assert _extra(str(another), 11) == BEFORE


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE media_streams SET created_at = 1234 WHERE id = 11",
        "UPDATE media_parts SET hash = 'replacement-source' WHERE id = 1",
        "UPDATE media_parts SET file = '/reused/row.mkv' WHERE id = 1",
    ],
)
def test_undo_preserves_reused_stream_target(db, tmp_path, mutation):  # noqa: F811
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    with sqlite3.connect(db._path()) as conn:
        conn.execute(mutation)
    conn.close()
    assert undo(["--db", db._path(), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 0
    assert _extra(db._path(), 11) == PLEX_ANALYSED


def test_undo_preserves_a_reused_item_id(db, tmp_path):  # noqa: F811
    for stream_id in (11, 12):
        plex_db.write_stream(db, stream_id, FIELDS, deadline=1e12)
    plex_db.mark_item(db, 1, deadline=1e12)
    with sqlite3.connect(db._path()) as conn:
        before = conn.execute("SELECT extra_data FROM metadata_items WHERE id=1").fetchone()[0]
        conn.execute("UPDATE metadata_items SET guid='new-media-identity' WHERE id=1")
    conn.close()
    assert undo(["--db", db._path(), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 0
    with sqlite3.connect(db._path()) as conn:
        assert conn.execute("SELECT extra_data FROM metadata_items WHERE id=1").fetchone()[0] == before
    conn.close()


def test_restoring_changed_fields_puts_previous_values_back():
    before = encode_extra_data({"ln:gainOffset": "old", "unrelated": "before"})
    after = encode_extra_data({"ln:gainOffset": "new", "unrelated": "before"})
    now = encode_extra_data({"ln:gainOffset": "new", "unrelated": "changed-by-plex"})
    assert restored(before, after, now) == encode_extra_data({"ln:gainOffset": "old", "unrelated": "changed-by-plex"})


def test_failed_commit_intent_cannot_undo_later_native_identical_measurements(db, tmp_path, monkeypatch):  # noqa: F811
    original_connect = db._connect

    class FailingCommit:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, statement, *args):
            if statement == "COMMIT":
                raise sqlite3.OperationalError("simulated commit disk failure")
            return self.conn.execute(statement, *args)

        def __getattr__(self, name):
            return getattr(self.conn, name)

    with monkeypatch.context() as patch:
        patch.setattr(db, "_connect", lambda **kwargs: FailingCommit(original_connect(**kwargs)))
        with pytest.raises(PublishError):
            plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    assert _extra(db._path(), 11) == BEFORE
    log = tmp_path / "loudness-writes.jsonl"
    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert [record["kind"] for record in records] == ["intent"]
    with sqlite3.connect(db._path()) as conn:
        conn.execute("UPDATE media_streams SET extra_data=? WHERE id=11", (PLEX_ANALYSED,))
    conn.close()
    assert undo(["--db", db._path(), "--log", str(log)]) == 0
    assert _extra(db._path(), 11) == PLEX_ANALYSED


def test_missing_commit_receipt_reports_committed_write_and_does_not_guess_on_undo(db, tmp_path, monkeypatch):  # noqa: F811
    real_open = builtins.open
    log = tmp_path / "loudness-writes.jsonl"
    appends = 0

    def failed_receipt(path, mode="r", *args, **kwargs):
        nonlocal appends
        if str(path) == str(log) and mode == "a":
            appends += 1
            if appends == 2:
                raise OSError("simulated receipt append failure")
        return real_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", failed_receipt)
        with pytest.raises(PublishError, match="committed") as caught:
            plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    assert "rolled back" not in str(caught.value)
    assert _extra(db._path(), 11) == PLEX_ANALYSED
    assert [json.loads(line)["kind"] for line in log.read_text().splitlines()] == ["intent"]
    assert undo(["--db", db._path(), "--log", str(log)]) == 0
    assert _extra(db._path(), 11) == PLEX_ANALYSED


def test_replaced_source_keeps_its_native_item_mark_and_streams(db, tmp_path):  # noqa: F811
    for stream_id in (11, 12):
        plex_db.write_stream(db, stream_id, FIELDS, deadline=1e12)
    plex_db.mark_item(db, 1, deadline=1e12)
    with sqlite3.connect(db._path()) as conn:
        marked = conn.execute("SELECT extra_data FROM metadata_items WHERE id=1").fetchone()[0]
        conn.execute("UPDATE media_parts SET hash='replacement-native-source' WHERE id=1")
    conn.close()
    assert undo(["--db", db._path(), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 0
    assert _extra(db._path(), 11) == PLEX_ANALYSED
    with sqlite3.connect(db._path()) as conn:
        assert conn.execute("SELECT extra_data FROM metadata_items WHERE id=1").fetchone()[0] == marked
    conn.close()


@pytest.mark.docs
def test_the_documented_command_uses_the_interpreter_the_images_ship():
    """The app image (Alpine, linuxserver/ffmpeg) has ``python3`` and no ``python``: ``docker exec ... python`` fails
    with "executable file not found" exactly when someone needs to undo."""
    from pathlib import Path

    import media_preview_generator.loudness.undo as undo_module

    page = (Path(__file__).resolve().parents[2] / "docs" / "plex-loudness-normalization.md").read_text()
    commands = [line for line in page.splitlines() if "media_preview_generator.loudness.undo" in line]
    assert commands and all("python3 -m" in line for line in commands), commands
    assert "python3 -m media_preview_generator.loudness.undo" in (undo_module.__doc__ or "")


def test_a_silent_stream_measured_again_is_undone_back_to_before_the_first_write(db, tmp_path):  # noqa: F811
    plex_db.write_stream(db, 11, {**FIELDS, "ln:loudness": "-inf", "ln:gainOffset": "inf"}, deadline=1e12)
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12, replace_silent=True)
    assert _extra(db._path(), 11) == PLEX_ANALYSED

    assert undo(["--db", db._path(), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 0
    assert _extra(db._path(), 11) == BEFORE


@pytest.mark.parametrize(
    "changed_by_plex",
    [
        'UPDATE metadata_items SET extra_data = \'{"ln:loudnessAnalysisVersion":"0.03"}\' WHERE id = 1',
        "UPDATE metadata_items SET extra_data = 'not json' WHERE id = 1",
        "UPDATE metadata_items SET metadata_type = 10 WHERE id = 1",
    ],
    ids=["newer mark", "unreadable mark", "retyped"],
)
def test_one_item_plex_changed_leaves_the_rest_of_the_undo_to_run(db, tmp_path, changed_by_plex):  # noqa: F811
    with sqlite3.connect(db._path()) as conn:
        conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (2, 4, 'Other')")
        conn.execute("INSERT INTO media_items (id, metadata_item_id, duration) VALUES (2, 2, 1000)")
        conn.execute("INSERT INTO media_parts (id, media_item_id, file) VALUES (2, 2, '/other.mkv')")
        conn.execute(
            'INSERT INTO media_streams (id, stream_type_id, "index", codec, media_part_id, media_item_id) '
            "VALUES (21, 2, 1, 'aac', 2, 2)"
        )
    conn.close()
    for stream_id in (11, 12, 21):
        plex_db.write_stream(db, stream_id, FIELDS, deadline=1e12)
    assert plex_db.mark_item(db, 1, deadline=1e12) is True
    with sqlite3.connect(db._path()) as conn:
        conn.execute(changed_by_plex)
        kept = conn.execute("SELECT extra_data FROM metadata_items WHERE id = 1").fetchone()[0]
    conn.close()

    assert undo(["--db", db._path(), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 0

    assert _extra(db._path(), 21) is None
    assert _extra(db._path(), 11) == BEFORE
    with sqlite3.connect(db._path()) as conn:
        assert conn.execute("SELECT extra_data FROM metadata_items WHERE id = 1").fetchone()[0] == kept
    conn.close()


def test_the_summary_counts_changed_other_database_and_unconfirmed_writes_apart(db, tmp_path, capsys):  # noqa: F811
    from media_preview_generator.markers.publishers.plex_db import LocalPlexDb

    another = tmp_path / "another-plex.db"
    shutil.copyfile(db._path(), another)
    plex_db.write_stream(LocalPlexDb(lambda: str(another)), 11, FIELDS, deadline=1e12)
    for stream_id in (11, 12):
        plex_db.write_stream(db, stream_id, FIELDS, deadline=1e12)
    log = tmp_path / "loudness-writes.jsonl"
    lines = log.read_text().splitlines()
    log.write_text("\n".join(lines[:-1]) + "\n")  # stream 12's confirmation is lost
    with sqlite3.connect(db._path()) as conn:
        conn.execute("UPDATE media_streams SET extra_data = 'changed by Plex' WHERE id = 11")
    conn.close()

    assert undo(["--db", db._path(), "--log", str(log)]) == 0

    said = capsys.readouterr()
    assert said.out.splitlines() == [
        "Restored 0 track(s) and item mark(s); left 1 that changed since or were already restored.",
        "Left 1 write(s) to other Plex databases unchanged.",
    ]
    assert said.err.strip() == "Left 1 unconfirmed write intent(s) unchanged; preserve the journal for recovery."


def test_a_row_written_twice_is_undone_newest_first_and_a_clean_run_reports_only_the_count(db, tmp_path, capsys):  # noqa: F811
    plex_db.write_stream(db, 11, {**FIELDS, "ln:loudness": "-inf", "ln:gainOffset": "inf"}, deadline=1e12)
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12, replace_silent=True)

    assert undo(["--db", db._path(), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 0

    assert capsys.readouterr().out.strip() == "Restored 2 track(s) and item mark(s)."
    assert _extra(db._path(), 11) == BEFORE
