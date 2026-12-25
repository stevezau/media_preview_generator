"""Loudness records the results version of the streams this app measures and redoes the older ones on request."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.loudness import job, measured, plex_db
from media_preview_generator.loudness.plex_db import PublishError, decode_extra_data
from media_preview_generator.results_versions import registry
from tests.loudness.conftest import record_at
from tests.retry_slot_fakes import NoLiveRetryJobManager

from .test_job import _streams, ctx, media  # noqa: F401 - fixtures
from .test_plex_db import FIELDS, db  # noqa: F401 - the fixture
from .test_silent import MEASURED, _needed
from .test_undecodable import _fixed_identity, _part_hash, _run_with  # noqa: F401 - fixtures
from .test_undo import BEFORE, _extra, undo

SHARED_FLASK_APP = "signed_in"


def read_versions(path=None):
    """Each record's results version by stream, or None when the store can't be read."""
    records = measured.read_records(path)
    return None if records is None else {key: version for key, (version, _) in records.items()}


def _plex_analysed_item(db):  # noqa: F811
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    plex_db.write_stream(db, 12, FIELDS, deadline=1e12)


def _fingerprint_of_row(db, stream_id):  # noqa: F811
    return measured.fingerprint(decode_extra_data(_streams(db)[stream_id])[0])


def test_record_and_count_older(tmp_path):
    store = str(tmp_path / "loudness.db")
    record_at(1, "plex1", "h1", 1, "aac", path=store, fingerprint="f")
    record_at(1, "plex1", "h1", 2, "aac", path=store, fingerprint="f")
    record_at(2, "plex1", "h2", 1, "aac", path=store, fingerprint="f")
    record_at(1, "plex1", "h3", 1, "aac", path=store)  # no fingerprint: no redo can reach it
    assert measured.count_older(2, store) == 2
    assert read_versions(store) == {
        ("plex1", "h1", 1, "aac"): 1,
        ("plex1", "h1", 2, "aac"): 1,
        ("plex1", "h2", 1, "aac"): 2,
        ("plex1", "h3", 1, "aac"): 1,
    }
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a database" * 100)
    assert measured.count_older(2, str(garbage)) is None
    assert read_versions(str(garbage)) is None
    assert record_at(1, "plex1", "", 1, "aac", path=store) is False


def test_normal_job_does_not_remeasure_recorded_older_stream(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    record_at(1, "plex1", part_hash, 1, "aac", fingerprint=_fingerprint_of_row(db, 11))
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    assert _needed(ctx, media) == []


def test_redo_older_remeasures_only_recorded_older(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    record_at(1, "plex1", part_hash, 1, "aac", fingerprint=_fingerprint_of_row(db, 11))  # older
    record_at(2, "plex1", part_hash, 2, "aac", fingerprint=_fingerprint_of_row(db, 12))  # current
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    assert _needed(ctx, media) == [1]

    unrecorded = {**measured.read_records()}
    del unrecorded[("plex1", part_hash, 1, "aac")]
    ctx._measured = unrecorded  # Plex's own or pre-release: no record
    assert _needed(ctx, media) == []


def test_redo_older_writes_replace_stored_and_records_current_version(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    record_at(1, "plex1", part_hash, 1, "aac", fingerprint=_fingerprint_of_row(db, 11))
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    db.verify_streams = MagicMock()

    outcome, _mark_item = _run_with(db, ctx, media, run_many=AssertionError("one stream"), run=[MEASURED])

    assert outcome.outcome_key == job.WRITTEN, outcome.message
    assert decode_extra_data(_streams(db)[11])[0]["ln:loudness"] == MEASURED["ln:loudness"]
    assert read_versions()[("plex1", part_hash, 1, "aac")] == 2
    ctx._measured = None  # the next job
    assert _needed(ctx, media) == []


def test_what_the_app_writes_is_recorded_with_its_version_and_fingerprint(ctx, db, media):  # noqa: F811
    plex_db.write_stream(db, 12, FIELDS, deadline=1e12)
    db.verify_streams = MagicMock()

    outcome, _mark_item = _run_with(db, ctx, media, run_many=AssertionError("one stream"), run=[MEASURED])

    assert outcome.outcome_key == job.WRITTEN, outcome.message
    assert measured.read_records() == {
        ("plex1", _part_hash(db), 1, "aac"): (registry.LOUDNESS_VERSION, _fingerprint_of_row(db, 11))
    }


def test_a_row_plex_measures_again_during_a_redo_is_left_alone(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    record_at(1, "plex1", part_hash, 1, "aac", fingerprint=_fingerprint_of_row(db, 11))
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    db.verify_streams = MagicMock()
    plexs = {**FIELDS, "ln:loudness": "-19.5"}

    def plex_measures_it_meanwhile(*args, **kwargs):
        plex_db.write_stream(db, 11, plexs, deadline=1e12, replace_own=_fingerprint_of_row(db, 11))
        return MEASURED

    outcome, _mark_item = _run_with(
        db, ctx, media, run_many=AssertionError("one stream"), run=plex_measures_it_meanwhile
    )

    assert outcome.outcome_key != job.FAILED, outcome.message
    assert decode_extra_data(_streams(db)[11])[0]["ln:loudness"] == "-19.5"


def test_replace_own_refused_on_remote_database():
    node = MagicMock()
    with pytest.raises(PublishError, match="can't replace stored loudness"):
        plex_db.write_stream(node, 11, FIELDS, deadline=1e12, replace_own="their-values")
    node.write_stream.assert_not_called()


def test_write_stream_replace_own_keeps_other_fields_and_undo_log(db, tmp_path):  # noqa: F811
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    measured_again = {**FIELDS, "ln:loudness": "-21.75"}
    assert plex_db.write_stream(db, 11, measured_again, deadline=1e12) is False
    # A row holding other values than the ones being redone was measured again meanwhile: left alone.
    assert plex_db.write_stream(db, 11, measured_again, deadline=1e12, replace_own="other-values") is False
    own = _fingerprint_of_row(db, 11)
    assert plex_db.write_stream(db, 11, measured_again, deadline=1e12, replace_own=own) is True

    now = decode_extra_data(_extra(db._path(), 11))[0]
    assert now["ln:loudness"] == "-21.75"
    assert now["ma:audioChannelLayout"] == "stereo"
    assert undo(["--db", db._path(), "--log", str(tmp_path / "loudness-writes.jsonl")]) == 0
    assert _extra(db._path(), 11) == BEFORE


def test_item_stays_marked_after_redo(db):  # noqa: F811
    _plex_analysed_item(db)
    assert plex_db.mark_item(db, 1, deadline=1e12) is True
    plex_db.write_stream(
        db, 11, {**FIELDS, "ln:loudness": "-20"}, deadline=1e12, replace_own=_fingerprint_of_row(db, 11)
    )
    assert plex_db.mark_item(db, 1, deadline=1e12) is False
    assert decode_extra_data(_item_extra(db))[0]["ln:loudnessAnalysisVersion"] == "0.02"


def _item_extra(db):  # noqa: F811
    import sqlite3

    with sqlite3.connect(db._path()) as conn:
        return conn.execute("SELECT extra_data FROM metadata_items WHERE id = 1").fetchone()[0]


def test_a_created_job_carries_redo_older(monkeypatch):
    jm = MagicMock()
    monkeypatch.setattr(audio_runner, "get_job_manager", lambda: jm)
    monkeypatch.setattr(job, "start_loudness_job_async", lambda job_id: None)
    job.create_loudness_job(library_name="TV", priority=3, source="manual", redo_older=True)
    assert jm.create_job.call_args.kwargs["config"]["redo_older"] is True
    job.create_loudness_job(library_name="TV", priority=3, source="manual")
    assert "redo_older" not in jm.create_job.call_args.kwargs["config"]
    job.create_loudness_job(
        library_name="TV", priority=3, source="retry", redo_older=True, results_versions_redo="loudness"
    )
    assert jm.create_job.call_args.kwargs["config"]["results_versions_redo"] == "loudness"


def test_a_retry_carries_redo_older_and_the_redo_marker(monkeypatch):
    created = []
    monkeypatch.setattr(
        job, "create_loudness_job", lambda **kw: created.append(kw) or SimpleNamespace(id="retry-1", config={})
    )
    monkeypatch.setattr(audio_runner, "retry_policy", lambda _sm: (3, 10))
    monkeypatch.setattr(audio_runner, "get_job_manager", lambda: NoLiveRetryJobManager())
    monkeypatch.setattr(audio_runner, "_chain_state", lambda *a, **k: None)
    parent = MagicMock(id="j1", priority=3)
    queued = audio_runner._queue_retry(
        parent, {"redo_older": True, "source": "manual"}, ["/m/a.mkv"], {}, spec=job.LOUDNESS_KIND
    )
    assert queued == ["/m/a.mkv"]
    assert created[0]["redo_older"] is True
    assert "results_versions_redo" not in created[0]

    queued = audio_runner._queue_retry(
        parent,
        {"redo_older": True, "results_versions_redo": "loudness", "source": "manual"},
        ["/m/a.mkv"],
        {},
        spec=job.LOUDNESS_KIND,
    )
    assert queued == ["/m/a.mkv"]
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


def test_a_stream_plex_measured_again_is_plexs_and_its_record_is_dropped(ctx, db, media, monkeypatch):  # noqa: F811
    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    record_at(1, "plex1", part_hash, 1, "aac", fingerprint=_fingerprint_of_row(db, 11))
    plex_db.write_stream(
        db, 11, {**FIELDS, "ln:loudness": "-19.5"}, deadline=1e12, replace_own=_fingerprint_of_row(db, 11)
    )
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True

    assert _needed(ctx, media) == []
    assert ("plex1", part_hash, 1, "aac") not in read_versions()


def test_an_older_record_of_a_stream_no_decoder_reads_is_dropped(ctx, db, media, monkeypatch):  # noqa: F811
    from media_preview_generator.loudness import analyze

    _plex_analysed_item(db)
    part_hash = _part_hash(db)
    record_at(1, "plex1", part_hash, 1, "aac", fingerprint=_fingerprint_of_row(db, 11))
    monkeypatch.setattr(registry, "LOUDNESS_VERSION", 2)
    ctx.redo_older = True
    db.verify_streams = MagicMock()

    _run_with(db, ctx, media, run_many=AssertionError("one stream"), run=analyze.LoudnessNoDecoder("no decoder"))

    assert ("plex1", part_hash, 1, "aac") not in read_versions()


def test_a_clean_loudness_redo_forgets_the_records_no_redo_can_reach(tmp_path, monkeypatch):
    from media_preview_generator.results_versions import actions

    store = str(tmp_path / "loudness.db")
    monkeypatch.setattr(measured, "db_path", lambda: store)
    record_at(0, "plex1", "gone", 1, "aac", fingerprint="f")
    record_at(registry.LOUDNESS_VERSION, "plex1", "kept", 1, "aac", fingerprint="f")
    jm = audio_runner.get_job_manager()
    redo = jm.create_job(library_name="Redo", config={actions.REDO_MARKER: "loudness"})

    jm.complete_job(redo.id)

    assert list(read_versions()) == [("plex1", "kept", 1, "aac")]
