"""What ``loudness.plex_db`` refuses, leaves out, and reports as committed but unconfirmed."""

from __future__ import annotations

import builtins
import sqlite3

import pytest

from media_preview_generator.loudness import plex_db
from media_preview_generator.markers.publishers.base import PublishError
from media_preview_generator.markers.publishers.plex_db import encode_extra_data

from .plex_fixture import BEFORE, FIELDS, FILE, db  # noqa: F401 - the fixture


def _sql(path, statement, *args):
    with sqlite3.connect(path) as conn:
        rows = conn.execute(statement, args).fetchall()
    conn.close()
    return rows


def _item_extra(db):  # noqa: F811
    return _sql(db._path(), "SELECT extra_data FROM metadata_items WHERE id = 1")[0][0]


def test_an_item_marked_with_a_newer_loudness_version_is_neither_read_nor_marked(db):  # noqa: F811
    newer = encode_extra_data({"ln:loudnessAnalysisVersion": "99"})
    _sql(db._path(), "UPDATE metadata_items SET extra_data = ? WHERE id = 1", newer)

    with pytest.raises(PublishError, match="unsupported loudness analysis version"):
        plex_db.read_streams(db, [FILE], deadline=1e12)
    with pytest.raises(PublishError, match="unsupported loudness analysis version"):
        plex_db.mark_item(db, 1, deadline=1e12)

    assert _item_extra(db) == newer


@pytest.mark.parametrize(
    "fields",
    [{k: v for k, v in FIELDS.items() if k != "ln:lra"}, {**FIELDS, "ln:extra": "1"}],
    ids=["a field missing", "an extra field"],
)
def test_a_field_set_that_isnt_exactly_a_measurement_is_refused(db, fields):  # noqa: F811
    with pytest.raises(PublishError, match="Refusing an incomplete"):
        plex_db.write_stream(db, 11, fields, deadline=1e12)

    assert _sql(db._path(), "SELECT extra_data FROM media_streams WHERE id = 11")[0][0] == BEFORE


@pytest.mark.parametrize(
    ("folder", "optimized"),
    [("Plex Versions", True), ("plex versions", False)],
)
def test_reading_and_marking_agree_on_what_an_optimized_copy_is(db, folder, optimized):  # noqa: F811
    path = f"/data/{folder}/Optimized/ep.mp4"
    _sql(db._path(), "INSERT INTO media_items (id, metadata_item_id, duration, proxy_type) VALUES (2, 1, 1000, 42)")
    _sql(db._path(), "INSERT INTO media_parts (id, media_item_id, file) VALUES (2, 2, ?)", path)
    _sql(
        db._path(),
        'INSERT INTO media_streams (id, stream_type_id, "index", codec, media_part_id, media_item_id) '
        "VALUES (31, 2, 1, 'aac', 2, 2)",
    )
    for stream_id in (11, 12):
        plex_db.write_stream(db, stream_id, FIELDS, deadline=1e12)

    streams, _in_plex = plex_db.read_streams(db, [path], deadline=1e12)

    assert [s.id for s in streams] == ([] if optimized else [31])
    # The item is marked only when the reads wouldn't offer the copy's stream for analysis.
    assert plex_db.mark_item(db, 1, deadline=1e12) is optimized


def _fail_the_confirmation(monkeypatch, tmp_path):
    real_open, log, appends = builtins.open, str(tmp_path / "loudness-writes.jsonl"), []

    def failing(path, mode="r", *args, **kwargs):
        if str(path) == log and mode == "a":
            appends.append(1)
            if len(appends) == 2:
                raise OSError("disk full")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", failing)


def _fail_the_read_back(monkeypatch, db):  # noqa: F811
    connect = db._connect

    class Proxy:
        def __init__(self, conn):
            self.conn = conn
            self.committed = False

        def execute(self, statement, *args):
            if self.committed and statement.startswith("SELECT extra_data"):
                raise sqlite3.OperationalError("disk I/O error")
            self.committed = self.committed or statement == "COMMIT"
            return self.conn.execute(statement, *args)

        def __getattr__(self, name):
            return getattr(self.conn, name)

    monkeypatch.setattr(db, "_connect", lambda **kwargs: Proxy(connect(**kwargs)))


@pytest.mark.parametrize("failure", ["confirmation", "read-back"])
@pytest.mark.parametrize("write", ["stream", "mark"])
def test_a_committed_write_that_cant_be_confirmed_says_so(db, tmp_path, monkeypatch, failure, write):  # noqa: F811
    if write == "mark":
        for stream_id in (11, 12):
            plex_db.write_stream(db, stream_id, FIELDS, deadline=1e12)
        (tmp_path / "loudness-writes.jsonl").unlink()
    if failure == "confirmation":
        _fail_the_confirmation(monkeypatch, tmp_path)
    else:
        _fail_the_read_back(monkeypatch, db)

    with pytest.raises(plex_db.WrittenUnconfirmed):
        if write == "stream":
            plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
        else:
            plex_db.mark_item(db, 1, deadline=1e12)

    if write == "stream":
        stored = _sql(db._path(), "SELECT extra_data FROM media_streams WHERE id = 11")[0][0]
        assert "ln%3Aloudness" in stored or "ln:loudness" in stored
    else:
        assert _item_extra(db) is not None
