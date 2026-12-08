"""loudness.measured: the results version of each stream this app measured, per Plex server."""

from __future__ import annotations

import dataclasses
import sqlite3
import threading
from contextlib import closing
from unittest.mock import MagicMock

import pytest

from media_preview_generator.loudness import analyze, job, measured, plex_db
from media_preview_generator.results_versions import registry

from .test_job import _streams, ctx, media  # noqa: F401 - fixtures
from .test_plex_db import FIELDS, FILE, db  # noqa: F401 - the fixture
from .test_results_versions import _fingerprint_of_row, _plex_analysed_item
from .test_silent import _needed
from .test_undecodable import (  # noqa: F401 - fixtures
    _fixed_identity,
    _only_stream_1_has_no_decoder,
    _part_hash,
    _run_with,
    _three_streams,
)

OLD_ROWS = [("h1", 1, "aac", 1, "t1", "fp-1"), ("h1", 2, "ac3", 1, "t2", None), ("h2", 1, "aac", 2, "t3", "fp-3")]


@pytest.fixture
def store(tmp_path):
    return str(tmp_path / "loudness.db")


def _old_store(path: str, *, fingerprint_column: bool = True) -> None:
    """A loudness.db as a released version left it: ``measured_streams`` only, with or without ``fingerprint``."""
    columns = ", fingerprint TEXT" if fingerprint_column else ""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TABLE measured_streams (part_hash TEXT NOT NULL, stream_index INTEGER NOT NULL, "
            f"codec TEXT NOT NULL, results_version INTEGER NOT NULL, recorded_at TEXT NOT NULL{columns}, "
            "PRIMARY KEY (part_hash, stream_index, codec))"
        )
        for h, i, c, v, at, fp in OLD_ROWS:
            if fingerprint_column:
                conn.execute("INSERT INTO measured_streams VALUES (?, ?, ?, ?, ?, ?)", (h, i, c, v, at, fp))
            else:
                conn.execute("INSERT INTO measured_streams VALUES (?, ?, ?, ?, ?)", (h, i, c, v, at))
        conn.commit()


def _new_rows(path: str) -> list[tuple]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            "SELECT server_id, part_hash, stream_index, codec, results_version FROM measured_streams_by_server "
            "ORDER BY part_hash, stream_index"
        ).fetchall()


@pytest.mark.parametrize("fingerprint_column", [True, False], ids=["current-old-schema", "pre-fingerprint-schema"])
def test_migration_copies_old_rows_as_legacy(store, fingerprint_column):
    _old_store(store, fingerprint_column=fingerprint_column)
    records = measured.read_records(store)
    assert records == {
        ("", "h1", 1, "aac"): (1, "fp-1" if fingerprint_column else None),
        ("", "h1", 2, "ac3"): (1, None),
        ("", "h2", 1, "aac"): (2, "fp-3" if fingerprint_column else None),
    }
    assert [row[0] for row in _new_rows(store)] == ["", "", ""]


def test_migration_runs_once_and_does_not_resurrect_forgotten_rows(store):
    _old_store(store)
    assert len(measured.read_records(store)) == 3
    measured.forget_older(99, store)
    assert measured.read_records(store) == {}
    assert measured.read_records(store) == {}  # reconnecting does not copy the old table again


def test_old_release_can_still_read_and_write_old_table(store):
    _old_store(store)
    measured.read_records(store)
    measured.record("plex1", "h9", 1, "aac", 1, store, fingerprint="f")
    with closing(sqlite3.connect(store)) as conn:
        assert conn.execute(
            "SELECT part_hash, results_version, fingerprint FROM measured_streams ORDER BY 1"
        ).fetchall() == [
            ("h1", 1, "fp-1"),
            ("h1", 1, None),
            ("h2", 2, "fp-3"),
        ]
        # What the previous release runs against the file.
        conn.execute("INSERT OR REPLACE INTO measured_streams VALUES ('h1', 1, 'aac', 1, 't9', 'fp-9')")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM measured_streams").fetchone()[0] == 3


def test_a_fresh_install_has_no_old_table(store):
    measured.record("plex1", "h1", 1, "aac", 1, store, fingerprint="f")
    with closing(sqlite3.connect(store)) as conn:
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "measured_streams" not in names and "measured_streams_by_server" in names


@pytest.mark.parametrize("fingerprint_column", [True, False], ids=["current-old-schema", "pre-fingerprint-schema"])
def test_migration_concurrent_first_connect(store, fingerprint_column):
    _old_store(store, fingerprint_column=fingerprint_column)
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def open_store():
        try:
            barrier.wait()
            with closing(measured._connect(store)):
                pass
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=open_store) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(_new_rows(store)) == 3


def test_the_loser_of_a_creation_race_does_not_copy_again(store, monkeypatch):
    """Both connections saw no table before taking the write lock; the second must re-check inside it."""
    from media_preview_generator.results_versions import store as results_store

    _old_store(store)
    real, seen = results_store._has_table, set()

    def blind_first_look(conn, table):
        if table == "measured_streams_by_server" and id(conn) not in seen:
            seen.add(id(conn))
            return False
        return real(conn, table)

    monkeypatch.setattr(results_store, "_has_table", blind_first_look)
    for _ in range(2):
        with closing(measured._connect(store)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM measured_streams_by_server").fetchone()[0] == 3
    assert len(seen) == 2


def test_record_for_server_b_does_not_overwrite_server_a(store):
    measured.record("plex1", "h1", 1, "aac", 1, store, fingerprint="fp-a")
    measured.record("plex2", "h1", 1, "aac", 2, store, fingerprint="fp-b")
    assert measured.read_records(store) == {
        ("plex1", "h1", 1, "aac"): (1, "fp-a"),
        ("plex2", "h1", 1, "aac"): (2, "fp-b"),
    }


def test_forget_for_a_leaves_b_and_legacy(store):
    _old_store(store)
    measured.record("plex1", "h1", 1, "aac", 1, store, fingerprint="fp-a")
    measured.record("plex2", "h1", 1, "aac", 1, store, fingerprint="fp-b")
    measured.forget("plex1", [("h1", 1, "aac")], store)
    records = measured.read_records(store)
    assert ("plex1", "h1", 1, "aac") not in records
    assert records[("plex2", "h1", 1, "aac")] == (1, "fp-b")
    assert records[("", "h1", 1, "aac")] == (1, "fp-1")


def test_lookup_prefers_own_then_legacy():
    records = {("", "h", 1, "aac"): (1, "legacy"), ("a", "h", 1, "aac"): (2, "own"), ("", "x", 1, "aac"): (1, "l")}
    assert measured.lookup(records, "a", "h", 1, "aac") == (2, "own")  # both: own wins
    assert measured.lookup(records, "b", "h", 1, "aac") == (1, "legacy")  # legacy only
    assert measured.lookup({("a", "h", 1, "aac"): (2, "own")}, "a", "h", 1, "aac") == (2, "own")  # own only
    assert measured.lookup(records, "a", "nope", 1, "aac") is None


def test_count_older_counts_the_table_with_a_fingerprint_and_leaves_out_sentinels(store):
    _old_store(store)  # legacy: h1/1 (v1, fp), h1/2 (v1, no fp), h2/1 (v2)
    measured.record("plex1", "h5", 1, "aac", 1, store, fingerprint="f")
    measured.record("plex1", "h6", 1, "aac", 1, store)  # no fingerprint
    measured.record("plex2", "h1", 1, "aac", 1, store, fingerprint=measured.NEVER_MATCHES)
    assert measured.count_older(2, store) == 2  # legacy h1/1 and plex1 h5/1


def test_forget_older_drops_every_row_below_the_version_including_legacy(store, monkeypatch):
    _old_store(store)
    monkeypatch.setattr(measured, "db_path", lambda: store)
    measured.record("plex1", "kept", 1, "aac", registry.LOUDNESS_VERSION, fingerprint="f")
    measured.record("plex1", "gone", 1, "aac", 0, fingerprint="f")
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    measured.record("plex1", "kept2", 1, "aac", 2, fingerprint="f")
    measured.forget_older(2, store)
    assert sorted(h for _s, h, _i, _c in measured.read_records(store)) == ["h2", "kept2"]


# -- job level: one Plex database stands in for both servers' (the fixture has one) -------------------------------


def _other_server(ctx, db, media):  # noqa: F811
    cfg = job.owners(media, ctx.registry)[0]
    other = dataclasses.replace(cfg, id="plex2")
    ctx._dbs[other.id], ctx._ready[other.id] = db, ctx._ready[cfg.id]
    return cfg, other


def test_redo_older_legacy_hit_redoes_when_fingerprint_matches(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    measured.record("", _part_hash(db), 1, "aac", 1, fingerprint=_fingerprint_of_row(db, 11))
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    assert _needed(ctx, media) == [1]


def test_redo_older_legacy_mismatch_returns_false_and_keeps_legacy_row(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    measured.record("", part_hash, 1, "aac", 1, fingerprint="written-by-another-server")
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    before = _streams(db)
    db.verify_streams = MagicMock()

    assert _needed(ctx, media) == []
    outcome, _mark = _run_with(db, ctx, media, run_many=AssertionError("no measuring"), run=AssertionError("no"))

    assert _streams(db) == before  # Plex's row is not replaced
    records = measured.read_records()
    assert records[("", part_hash, 1, "aac")] == (1, "written-by-another-server")  # the other server may still match
    assert records[("plex1", part_hash, 1, "aac")] == (2, measured.NEVER_MATCHES)  # this server stops asking
    assert outcome.outcome_key != job.FAILED


def test_a_refused_legacy_row_is_left_alone_on_later_redos_and_not_counted(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    measured.record("", part_hash, 1, "aac", 1, fingerprint="other")
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    assert _needed(ctx, media) == []
    ctx._measured = None  # the next job
    assert _needed(ctx, media) == []
    assert measured.read_records()[("plex1", part_hash, 1, "aac")] == (2, measured.NEVER_MATCHES)
    assert measured.count_older(2) == 1  # only the legacy row: the sentinel names no values


def test_a_mismatch_on_the_servers_own_row_drops_it_without_a_legacy_row(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    measured.record("plex1", part_hash, 1, "aac", 1, fingerprint="stale")
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    assert _needed(ctx, media) == []
    assert ("plex1", part_hash, 1, "aac") not in measured.read_records()


def test_two_servers_redo_independently(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    fp = _fingerprint_of_row(db, 11)
    cfg_a, cfg_b = _other_server(ctx, db, media)
    measured.record("plex1", part_hash, 1, "aac", 1, fingerprint=fp)
    measured.record("plex2", part_hash, 1, "aac", 1, fingerprint=fp)
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    measured.record("plex1", part_hash, 1, "aac", 2, fingerprint=fp)  # server A redone first
    ctx.redo_older = True
    stream = _stream_of(db)

    assert job._redo_older_stream(ctx, cfg_a, db, stream) is False
    assert job._redo_older_stream(ctx, cfg_b, db, stream) is True  # B's older record still triggers B's redo
    assert measured.read_records()[("plex2", part_hash, 1, "aac")] == (1, fp)

    plex_db.write_stream(db, 11, {**FIELDS, "ln:loudness": "-19.5"}, deadline=1e12, replace_stored=True)
    stream = _stream_of(db)
    assert job._redo_older_stream(ctx, cfg_b, db, stream) is False  # B's own fingerprint gates the replace
    assert measured.read_records()[("plex1", part_hash, 1, "aac")] == (2, fp)  # and A's record is untouched


def _stream_of(db):  # noqa: F811
    return next(s for s in job.read_streams(db, [FILE], deadline=1e12)[0] if s.index == 1)


def test_a_stream_with_no_record_is_never_redone(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    cfg, _ = _other_server(ctx, db, media)
    stream = _stream_of(db)
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    assert job._redo_older_stream(ctx, cfg, db, stream) is False


@pytest.mark.parametrize("remote", [False, True], ids=["local-plex-database", "plex-database-node"])
def test_a_recorded_stream_is_redone_on_a_local_database_but_never_on_a_node(ctx, db, media, monkeypatch, remote):  # noqa: F811
    _plex_analysed_item(db)
    cfg, _ = _other_server(ctx, db, media)
    stream = _stream_of(db)
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    target = MagicMock(spec=job.RemoteLoudnessDb) if remote else db
    measured.record("", stream.part_hash, 1, "aac", 1, fingerprint=_fingerprint_of_row(db, 11))
    ctx._measured = None
    assert job._redo_older_stream(ctx, cfg, target, stream) is (not remote)  # a node can't replace stored loudness


def test_an_undecodable_stream_keeps_its_legacy_row_and_gets_the_sentinel_row(ctx, db, media):  # noqa: F811
    _three_streams(db)
    db.verify_streams = MagicMock()
    part_hash = _part_hash(db)
    measured.record("", part_hash, 1, "av3a", 1, fingerprint="written-by-another-server")

    _run_with(
        db,
        ctx,
        media,
        run_many=analyze.LoudnessNoDecoder("no decoder found for: none"),
        run=_only_stream_1_has_no_decoder,
    )

    records = measured.read_records()
    assert records[("", part_hash, 1, "av3a")] == (1, "written-by-another-server")  # another server may still match
    assert records[("plex1", part_hash, 1, "av3a")] == (registry.LOUDNESS_VERSION, measured.NEVER_MATCHES)
