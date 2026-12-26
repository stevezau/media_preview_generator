"""Intro & Credits keeps the answers an earlier version of the code made until a ``redo_older`` job redoes them."""

from __future__ import annotations

import os
import sqlite3
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers import (
    intro_passes,
    pipeline_currency,
    pipeline_detectors,
    pipeline_lookups,
    triggers,
    versions,
)
from media_preview_generator.markers.credits import detector_due
from media_preview_generator.markers.models import Candidate, Marker, MarkerType, Source
from media_preview_generator.markers.pipeline_context import LocalDetectorSpec
from media_preview_generator.servers.base import ServerType
from tests.markers.conftest import api_headers as _api_headers
from tests.markers.fakes import editor_server, ready_publisher
from tests.markers.pipeline_helpers import DUR, _ctx, _registry, _run, detector_answer, store_file
from tests.markers.store_seeds import lock_marker

T = MarkerType
STEP = 1_000
CURRENT = 14
TEXT_CREDITS = Candidate(T.CREDITS, 1_300_000, DUR, Source.CREDITS_TEXT, 1.0, "")
CREDITS_ONLY = {"detect": {"intro": False, "credits": True}, "sources": [{"id": "chapters", "enabled": False}]}


SHARED_FLASK_APP = "signed_in"


@pytest.fixture
def episode(tmp_path):
    folder = tmp_path / "media" / "tv" / "Rick and Morty (2013) {tvdb-275274}" / "Season 01"
    folder.mkdir(parents=True)
    path = folder / "Rick and Morty (2013) - S01E01 - Pilot.mkv"
    path.write_bytes(b"x" * 100)
    return str(path)


def _text_spec(window_s: int = 0) -> LocalDetectorSpec:
    """Credit text as the pipeline registers it: its stored version carries the user's window above ``STEP``."""
    return LocalDetectorSpec(
        Source.CREDITS_TEXT,
        frozenset({T.CREDITS}),
        MagicMock(return_value=detector_answer(TEXT_CREDITS)),
        version=CURRENT,
        version_of=lambda rec, ctx: CURRENT + window_s * STEP,
        version_step=STEP,
    )


def _ctx_for(store, path, *, spec=None, **kwargs):
    return _ctx(
        store,
        _registry(path, ServerType.PLEX),
        detectors=(spec or _text_spec(),),
        settings_raw=CREDITS_ONLY,
        **kwargs,
    )


def _stored(store, path, version):
    """A file with credits decided from a credit text answer stored at ``version``."""
    _run(_ctx_for(store, path), path, {"plex-1": ready_publisher()}, stage="process")
    rec = store.get_file(path)
    store.replace_evidence(rec.id, Source.CREDITS_TEXT, [TEXT_CREDITS], version=version)
    return rec


def _pending(ctx, rec, *, refresh=False) -> bool:
    spec = ctx.local_detectors[0]
    types = frozenset({T.CREDITS})
    decisions = intro_passes.decide_from_stored(ctx, rec, types, None)
    return pipeline_detectors.detector_pending(ctx, rec, spec, decisions, types, refresh=refresh)


def test_normal_run_keeps_older_credit_text_answer(store, episode):
    rec = _stored(store, episode, CURRENT - 1)
    ctx = _ctx_for(store, episode)

    assert store.get_decisions(rec.id)[T.CREDITS].status.value == "decided"
    assert _pending(ctx, rec) is False
    assert pipeline_currency.stale_evidence(ctx, rec, Source.CREDITS_TEXT) is False


def test_redo_older_reads_only_stale_answer(store, episode):
    older = _stored(store, episode, CURRENT - 1)
    other = os.path.join(os.path.dirname(episode), "Rick and Morty (2013) - S01E02 - Two.mkv")
    with open(other, "wb") as fh:
        fh.write(b"y" * 100)
    current = _stored(store, other, CURRENT)

    assert _pending(_ctx_for(store, episode, redo_older=True), older) is True
    assert _pending(_ctx_for(store, other, redo_older=True), current) is False


def test_forced_run_reads_an_older_answer_again(store, episode):
    rec = _stored(store, episode, CURRENT - 1)
    assert _pending(_ctx_for(store, episode, force=True), rec) is True


def test_credits_window_change_is_still_automatic(store, episode):
    # The user's window setting changed (not the code): the stored answer was read with a 600 s window, now 300 s.
    rec = _stored(store, episode, CURRENT + 600 * STEP)
    ctx = _ctx_for(store, episode, spec=_text_spec(window_s=300))

    assert _pending(ctx, rec) is True


def test_rolled_back_newer_answer_counts_as_current(store, episode):
    rec = _stored(store, episode, CURRENT + 1)

    assert _pending(_ctx_for(store, episode, redo_older=True), rec) is False
    assert _pending(_ctx_for(store, episode), rec) is False


def test_locked_type_is_not_redone(store, episode):
    rec = _stored(store, episode, CURRENT - 1)
    lock_marker(store, rec.id, (Marker(T.CREDITS, 1_290_000, DUR, ("credits_text",), locked=True),))

    assert _pending(_ctx_for(store, episode, redo_older=True), rec) is False
    assert versions.count_files_with_older_answers(store.db_path) == 0


def test_cheap_rechecks_stay_automatic(store, episode):
    rec = _stored(store, episode, CURRENT)
    source = Source.THEINTRODB
    store.replace_evidence(rec.id, source, [], version=pipeline_lookups.PARSER_VERSIONS[source] - 1)

    assert pipeline_currency.stale_evidence(_ctx_for(store, episode), rec, source) is True


def _file(store, path, source, version):
    with open(path, "wb") as fh:
        fh.write(b"z" * 10)
    rec = store_file(store, path, is_movie=True)
    store.replace_evidence(rec.id, source, [], version=version)
    return rec


@pytest.mark.parametrize("key", ["credits_text", "season_audio"], ids=["with-a-step", "without"])
@pytest.mark.parametrize(("difference", "older"), [(-1, True), (0, False), (1, False)], ids=["older", "same", "newer"])
def test_a_stored_version_is_older_only_when_the_code_part_is(key, difference, older):
    answer = next(a for a in versions.answer_versions() if a.key == key)
    assert answer.is_older(answer.version + difference) is older
    if answer.version_step:
        # The user's window, above the step, is no part of the code's version.
        assert answer.is_older(answer.version + difference + 25 * answer.version_step) is older


def test_count_files_with_older_answers(store, tmp_path):
    from media_preview_generator.markers.audio.season_files import SEASON_AUDIO_ANSWER_VERSION

    _file(store, str(tmp_path / "a.mkv"), Source.CREDITS_TEXT, detector_due.CREDITS_TEXT_VERSION - 1)
    _file(store, str(tmp_path / "b.mkv"), Source.SEASON_AUDIO, SEASON_AUDIO_ANSWER_VERSION - 1)
    _file(store, str(tmp_path / "c.mkv"), Source.CREDITS_TEXT, detector_due.CREDITS_TEXT_VERSION)
    # A larger window part alone is not older.
    _file(store, str(tmp_path / "d.mkv"), Source.CREDITS_TEXT, detector_due.CREDITS_TEXT_VERSION + 600 * STEP)
    gone = _file(store, str(tmp_path / "e.mkv"), Source.CREDITS_TEXT, detector_due.CREDITS_TEXT_VERSION - 1)
    store.mark_missing(gone)

    assert versions.count_files_with_older_answers(store.db_path) == 2


def _sources_without(*off: str) -> dict:
    return {"sources": [{"id": name, "enabled": name not in off} for name in ("season_audio", "credits_text")]}


@pytest.mark.parametrize(
    ("markers", "server", "count"),
    [
        ({}, {}, 2),
        ({"detect": {"intro": False, "credits": True}}, {}, 1),
        ({"detect": {"intro": True, "credits": False}}, {}, 1),
        (_sources_without("season_audio"), {}, 1),
        (_sources_without("credits_text"), {}, 1),
        ({}, {"markers": {"enabled": True, "library_ids": ["another"]}}, 0),
        ({}, {"enabled": False}, 0),
        ({}, {"exclude_paths": [{"value": "a.mkv", "type": "regex"}]}, 1),
    ],
    ids=[
        "everything-on",
        "intros-off",
        "credits-off",
        "season-audio-off",
        "credit-text-off",
        "library-not-selected",
        "server-off",
        "one-file-excluded",
    ],
)
def test_the_settings_line_counts_what_a_redo_reads(app, store, media_root, monkeypatch, markers, server, count):
    from media_preview_generator.markers.audio.season_files import SEASON_AUDIO_ANSWER_VERSION
    from media_preview_generator.results_versions import report
    from media_preview_generator.web.settings_manager import get_settings_manager

    folder = media_root / "tv" / "Show"
    _file(store, str(folder / "a.mkv"), Source.CREDITS_TEXT, detector_due.CREDITS_TEXT_VERSION - 1)
    _file(store, str(folder / "b.mkv"), Source.SEASON_AUDIO, SEASON_AUDIO_ANSWER_VERSION - 1)
    elsewhere = media_root / "removed library"
    elsewhere.mkdir()
    _file(store, str(elsewhere / "c.mkv"), Source.CREDITS_TEXT, detector_due.CREDITS_TEXT_VERSION - 1)
    monkeypatch.setenv("CONFIG_DIR", os.path.dirname(store.db_path))
    get_settings_manager().set("markers", markers)
    get_settings_manager().set("media_servers", [{**editor_server("jf-1", "jellyfin", media_root), **server}])

    assert report._count_older("intro_credits") == count


def test_count_is_none_for_a_missing_or_corrupt_database(tmp_path):
    assert versions.count_files_with_older_answers(str(tmp_path / "nope.db")) is None
    broken = tmp_path / "markers.db"
    broken.write_bytes(b"this is not a database" * 100)
    assert versions.count_files_with_older_answers(str(broken)) is None
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    assert versions.count_files_with_older_answers(str(empty)) is None


def test_create_job_carries_redo_older(monkeypatch):
    jm = MagicMock()
    monkeypatch.setattr(triggers, "get_job_manager", lambda: jm)
    monkeypatch.setattr(triggers, "start_intro_credits_job_async", lambda job_id: None)

    triggers.create_intro_credits_job(library_name="x", priority=3, source="manual", redo_older=True)
    triggers.create_intro_credits_job(library_name="x", priority=3, source="manual")

    with_it, without = (call.kwargs["config"] for call in jm.create_job.call_args_list)
    assert with_it["redo_older"] is True
    assert "redo_older" not in without


def test_create_job_keeps_the_results_versions_redo_marker(monkeypatch):
    jm = MagicMock()
    monkeypatch.setattr(triggers, "get_job_manager", lambda: jm)
    monkeypatch.setattr(triggers, "start_intro_credits_job_async", lambda job_id: None)

    triggers.create_intro_credits_job(
        library_name="x", priority=3, source="retry", redo_older=True, results_versions_redo="intro_credits"
    )

    assert jm.create_job.call_args.kwargs["config"]["results_versions_redo"] == "intro_credits"


def test_api_creates_a_job_with_redo_older(client, created):
    resp = client.post("/api/markers/jobs", json={"redo_older": True}, headers=_api_headers())

    assert resp.status_code == 201
    assert created[0]["redo_older"] is True
