"""Loudness and voice activity each keep their own record of what version made a result: finishing a redo forgets the
older records of that feature's store only, and the report counts from it."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.loudness import measured
from media_preview_generator.results_versions import actions, registry, report, state
from media_preview_generator.voice import written
from media_preview_generator.web.job_models import JobStatus

STORES = {"loudness": measured, "voice": written}


@pytest.fixture
def stores(monkeypatch):
    mocks = {}
    for key, module in STORES.items():
        mocks[key] = MagicMock(
            forget_older=MagicMock(), count_older=MagicMock(return_value={"loudness": 7, "voice": 3}[key])
        )
        monkeypatch.setattr(module, "forget_older", mocks[key].forget_older)
        monkeypatch.setattr(module, "count_older", mocks[key].count_older)
    return mocks


def _finished_redo(key):
    return SimpleNamespace(
        id="j1",
        config={registry.REDO_MARKER: key},
        status=JobStatus.COMPLETED,
        error=None,
        progress=SimpleNamespace(outcome={}),
    )


@pytest.mark.parametrize("key", ["loudness", "voice"])
def test_a_clean_redo_forgets_older_records_in_that_features_store_only(stores, monkeypatch, key):
    monkeypatch.setattr(actions, "_live_redo_job_id", lambda *a, **kw: None)
    marked = MagicMock()
    monkeypatch.setattr(state, "mark_redone", marked)

    actions.mark_redone_if_clean(_finished_redo(key))

    marked.assert_called_once_with(key)
    stores[key].forget_older.assert_called_once_with(getattr(registry, f"{key.upper()}_VERSION"))
    other = "voice" if key == "loudness" else "loudness"
    stores[other].forget_older.assert_not_called()


@pytest.mark.parametrize("key", ["loudness", "voice"])
def test_a_redo_that_left_files_waiting_forgets_nothing(stores, monkeypatch, key):
    monkeypatch.setattr(actions, "_live_redo_job_id", lambda *a, **kw: None)
    job = _finished_redo(key)
    job.progress.outcome = {f"{key}_waiting": 2}

    actions.mark_redone_if_clean(job)

    for mock in stores.values():
        mock.forget_older.assert_not_called()


@pytest.mark.parametrize(("key", "expected"), [("loudness", 7), ("voice", 3)])
def test_the_older_count_comes_from_that_features_store(stores, key, expected):
    assert report._count_older(key) == expected

    stores[key].count_older.assert_called_once_with(registry.current_version(key)[0])
    other = "voice" if key == "loudness" else "loudness"
    stores[other].count_older.assert_not_called()


def test_a_store_that_cannot_be_read_counts_nothing(stores):
    stores["voice"].count_older.side_effect = RuntimeError("locked")

    assert report._count_older("voice") is None


@pytest.mark.parametrize("key", ["intro_credits", "loudness", "voice"])
def test_a_redo_that_left_a_file_to_a_paused_job_is_not_done(stores, monkeypatch, key):
    monkeypatch.setattr(actions, "_live_redo_job_id", lambda *a, **kw: None)
    marked = MagicMock()
    monkeypatch.setattr(state, "mark_redone", marked)
    job = _finished_redo(key)
    job.progress.outcome = {f"{'markers' if key == 'intro_credits' else key}_left_to_job": 1}

    actions.mark_redone_if_clean(job)

    marked.assert_not_called()
    for mock in stores.values():
        mock.forget_older.assert_not_called()


@pytest.mark.parametrize("key", ["intro_credits", "loudness", "voice"])
def test_a_clean_retry_of_a_redo_that_left_a_file_does_not_finish_it(stores, monkeypatch, key):
    monkeypatch.setattr(actions, "_live_redo_job_id", lambda *a, **kw: None)
    marked = MagicMock()
    monkeypatch.setattr(state, "mark_redone", marked)
    head = _finished_redo(key)
    head.progress.outcome = {f"{'markers' if key == 'intro_credits' else key}_left_to_job": 1}
    manager = MagicMock()
    manager.get_job.return_value = head
    monkeypatch.setattr(actions.jobs, "get_job_manager", lambda: manager)
    retry = _finished_redo(key)
    retry.id, retry.config["parent_job_id"] = "j2", "j1"

    actions.mark_redone_if_clean(retry)

    marked.assert_not_called()
    for mock in stores.values():
        mock.forget_older.assert_not_called()
