"""Which job a Redo starts, when a redo counts as done, and the date the settings line gives."""

import time
from datetime import datetime

import pytest

from media_preview_generator.results_versions import actions, registry, report, state
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import JobManager


@pytest.fixture
def manager(tmp_path, monkeypatch) -> JobManager:
    manager = JobManager(config_dir=str(tmp_path))
    monkeypatch.setattr("media_preview_generator.web.jobs.get_job_manager", lambda: manager)
    return manager


@pytest.fixture
def recorded(monkeypatch) -> list[str]:
    """The features marked redone."""
    keys: list[str] = []
    monkeypatch.setattr(state, "mark_redone", keys.append)
    return keys


def _chain(manager: JobManager, outcome: dict[str, int]):
    """A redo whose first job ended with ``outcome`` while a retry of its waiting files is queued."""
    head = manager.create_job(library_name="Redo", config={actions.REDO_MARKER: "previews"})
    manager.set_job_outcome(head.id, outcome)
    retry = manager.create_job(
        library_name="Retry", config={actions.REDO_MARKER: "previews", "is_retry": True, "parent_job_id": head.id}
    )
    return head, retry


def test_a_clean_retry_doesnt_finish_a_redo_that_failed_files(manager, recorded):
    _head, retry = _chain(manager, {"generated": 2, "failed": 3})

    manager.complete_job(retry.id)

    assert recorded == []


@pytest.mark.parametrize("ending", [JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.COMPLETED])
def test_a_clean_retry_doesnt_finish_a_redo_that_ended_badly(manager, recorded, ending):
    head, retry = _chain(manager, {"generated": 2})
    head.status = ending
    head.error = "2 files are still not in a server's library"

    manager.complete_job(retry.id)

    assert recorded == []


def test_a_clean_retry_finishes_a_redo_that_only_had_files_waiting(manager, recorded):
    _head, retry = _chain(manager, {"generated": 2, "skipped_not_indexed": 1})

    manager.complete_job(retry.id)

    assert recorded == ["previews"]


@pytest.mark.parametrize("key", registry.FEATURES)
def test_every_feature_starts_its_own_kind_of_job(monkeypatch, key):
    started: list[str] = []

    def creator(kind):
        def create(*args, **kwargs):
            started.append(kind)
            return type("Started", (), {"id": "job-1"})()

        return create

    monkeypatch.setattr("media_preview_generator.web.routes.api_jobs.create_scan_job", creator("scan"))
    monkeypatch.setattr("media_preview_generator.markers.triggers.create_intro_credits_job", creator("intro_credits"))
    monkeypatch.setattr("media_preview_generator.voice.job.create_voice_job", creator("voice"))
    monkeypatch.setattr("media_preview_generator.loudness.job.create_loudness_job", creator("loudness"))

    assert actions._start_job(key, "Redo older") == "job-1"

    assert started == ["scan" if key in ("previews", "chapter_thumbnails") else key]


def test_a_feature_without_a_job_of_its_own_starts_none(monkeypatch):
    monkeypatch.setattr("media_preview_generator.loudness.job.create_loudness_job", pytest.fail)

    with pytest.raises(KeyError):
        actions._start_job("new_feature", "Redo older")


@pytest.fixture
def brisbane():
    with pytest.MonkeyPatch.context() as zone:
        zone.setenv("TZ", "Australia/Brisbane")
        time.tzset()
        yield
    time.tzset()


def test_the_made_before_date_is_the_local_day(brisbane):
    since = datetime.fromisoformat("2026-12-24T22:00:00+00:00")

    line = report._line("previews", "Previews", None, since)

    assert line == "Previews made before 25 Dec 2026 use an earlier version."
