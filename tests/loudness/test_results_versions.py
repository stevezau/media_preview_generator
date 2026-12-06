"""Loudness records the results version of the streams this app measures and redoes the older ones on request."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from media_preview_generator.loudness import job, measured, plex_db
from media_preview_generator.loudness.plex_db import PublishError, decode_extra_data
from media_preview_generator.results_versions import registry

from .test_job import _streams, ctx, media  # noqa: F401 - fixtures
from .test_plex_db import FIELDS, FILE, db  # noqa: F401 - the fixture
from .test_silent import MEASURED, _needed
from .test_undecodable import _fixed_identity, _part_hash, _run_with  # noqa: F401 - fixtures
from .test_undo import BEFORE, _extra, undo


def _plex_analysed_item(db):  # noqa: F811
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    plex_db.write_stream(db, 12, FIELDS, deadline=1e12)


def test_record_and_count_older(tmp_path):
    store = str(tmp_path / "loudness.db")
    measured.record("h1", 1, "aac", 1, path=store)
    measured.record("h1", 2, "aac", 1, path=store)
    measured.record("h2", 1, "aac", 2, path=store)
    assert measured.count_older(2, store) == 2
    assert measured.read_versions(store) == {("h1", 1, "aac"): 1, ("h1", 2, "aac"): 1, ("h2", 1, "aac"): 2}
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a database" * 100)
    assert measured.count_older(2, str(garbage)) is None
    assert measured.read_versions(str(garbage)) is None
    assert measured.record("", 1, "aac", 1, path=store) is False


def test_normal_job_does_not_remeasure_recorded_older_stream(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    measured.record(part_hash, 1, "aac", 1)
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    assert _needed(ctx, media) == []


def test_redo_older_remeasures_only_recorded_older(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    measured.record(part_hash, 1, "aac", 1)  # older
    measured.record(part_hash, 2, "aac", 2)  # current
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    assert _needed(ctx, media) == [1]

    unrecorded = {**measured.read_versions()}
    del unrecorded[(part_hash, 1, "aac")]
    ctx._measured = unrecorded  # Plex's own or pre-release: no record
    assert _needed(ctx, media) == []


def test_redo_older_writes_replace_stored_and_records_current_version(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    measured.record(part_hash, 1, "aac", 1)
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    db.verify_streams = MagicMock()

    outcome, _mark_item = _run_with(db, ctx, media, run_many=AssertionError("one stream"), run=[MEASURED])

    assert outcome.outcome_key == job.WRITTEN, outcome.message
    assert decode_extra_data(_streams(db)[11])[0]["ln:loudness"] == MEASURED["ln:loudness"]
    assert measured.read_versions()[(part_hash, 1, "aac")] == 2
    ctx._measured = None  # the next job
    assert _needed(ctx, media) == []


def test_write_records_current_version_after_local_write(ctx, db, media):  # noqa: F811
    plex_db.write_stream(db, 12, FIELDS, deadline=1e12)
    db.verify_streams = MagicMock()

    outcome, _mark_item = _run_with(db, ctx, media, run_many=AssertionError("one stream"), run=[MEASURED])

    assert outcome.outcome_key == job.WRITTEN, outcome.message
    assert measured.read_versions() == {(_part_hash(db), 1, "aac"): registry.LOUDNESS_VERSION}


def test_a_plex_database_node_stream_is_never_older(ctx, db, media):  # noqa: F811
    plex_db.write_stream(db, 12, FIELDS, deadline=1e12)
    db.verify_streams = MagicMock()
    remote = MagicMock(spec=job.RemoteLoudnessDb)
    remote.write_stream.return_value = True
    stream = job.read_streams(db, [FILE], deadline=1e12)[0][0]
    ctx.redo_older = True
    measured.record(stream.part_hash, stream.index, stream.codec, 0)
    assert job._redo_older_stream(ctx, remote, stream) is False


def test_replace_stored_refused_on_remote_database():
    node = MagicMock()
    with pytest.raises(PublishError, match="can't replace stored loudness"):
        plex_db.write_stream(node, 11, FIELDS, deadline=1e12, replace_stored=True)
    node.write_stream.assert_not_called()


def test_write_stream_replace_stored_keeps_other_fields_and_undo_log(db, tmp_path):  # noqa: F811
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    measured_again = {**FIELDS, "ln:loudness": "-21.75"}
    assert plex_db.write_stream(db, 11, measured_again, deadline=1e12) is False
    assert plex_db.write_stream(db, 11, measured_again, deadline=1e12, replace_stored=True) is True

    now = decode_extra_data(_extra(db._path(), 11))[0]
    assert now["ln:loudness"] == "-21.75"
    assert now["ma:audioChannelLayout"] == "stereo"
    assert undo(["--db", db._path(), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 0
    assert _extra(db._path(), 11) == BEFORE


def test_item_stays_marked_after_redo(db):  # noqa: F811
    _plex_analysed_item(db)
    assert plex_db.mark_item(db, 1, deadline=1e12) is True
    plex_db.write_stream(db, 11, {**FIELDS, "ln:loudness": "-20"}, deadline=1e12, replace_stored=True)
    assert plex_db.mark_item(db, 1, deadline=1e12) is False
    assert decode_extra_data(_item_extra(db))[0]["ln:loudnessAnalysisVersion"] == "0.02"


def _item_extra(db):  # noqa: F811
    import sqlite3

    with sqlite3.connect(db._path()) as conn:
        return conn.execute("SELECT extra_data FROM metadata_items WHERE id = 1").fetchone()[0]


def test_create_job_retry_and_api_carry_redo_older(monkeypatch):
    jm = MagicMock()
    monkeypatch.setattr(job, "get_job_manager", lambda: jm)
    monkeypatch.setattr(job, "start_loudness_job_async", lambda job_id: None)
    job.create_loudness_job(library_name="TV", priority=3, source="manual", redo_older=True)
    assert jm.create_job.call_args.kwargs["config"]["redo_older"] is True
    job.create_loudness_job(library_name="TV", priority=3, source="manual")
    assert "redo_older" not in jm.create_job.call_args.kwargs["config"]
    job.create_loudness_job(
        library_name="TV", priority=3, source="retry", redo_older=True, results_versions_redo="loudness"
    )
    assert jm.create_job.call_args.kwargs["config"]["results_versions_redo"] == "loudness"

    created = []
    monkeypatch.setattr(job, "create_loudness_job", lambda **kw: created.append(kw))
    monkeypatch.setattr(job, "retry_policy", lambda _sm: (3, 10))
    monkeypatch.setattr(job, "get_job_manager", lambda: MagicMock())
    monkeypatch.setattr(job, "_chain_state", lambda *a, **k: None)
    parent = MagicMock(id="j1", priority=3)
    job._queue_retry(parent, {"redo_older": True, "source": "manual"}, ["/m/a.mkv"], {})
    assert created[0]["redo_older"] is True
    assert "results_versions_redo" not in created[0]

    job._queue_retry(
        parent, {"redo_older": True, "results_versions_redo": "loudness", "source": "manual"}, ["/m/a.mkv"], {}
    )
    assert created[1]["results_versions_redo"] == "loudness"


def test_api_accepts_redo_older(client, monkeypatch):
    from tests.loudness.test_api import api_headers

    calls = []

    class _Job:
        def to_dict(self):
            return {"id": "x"}

    monkeypatch.setattr(job, "create_loudness_job", lambda **kw: calls.append(kw) or _Job())
    body = {"libraries": [{"server_id": "plex-1", "library_id": 4}], "redo_older": True}
    assert client.post("/api/loudness/jobs", json=body, headers=api_headers()).status_code == 201
    assert calls[0]["redo_older"] is True
