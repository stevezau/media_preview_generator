"""Voice activity shows in the results versions report and redoes only its older results."""

from __future__ import annotations

import pytest

from media_preview_generator.results_versions import actions, registry, report, state
from media_preview_generator.voice import job as voice_job
from media_preview_generator.voice import written
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import get_job_manager
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.helpers.results_versions import _entry


def _seed():
    get_settings_manager().set(
        "results_versions", {"voice": {**_entry(), "seen": list(registry.current_version("voice"))}}
    )


@pytest.fixture
def world(client, monkeypatch):
    monkeypatch.setattr(registry, "VOICE_VERSION", 1)  # the tests bump it to make a record older
    get_settings_manager().set("_pending_migration_notice", None)
    monkeypatch.setattr(report, "_is_enabled", lambda key: True)
    monkeypatch.setattr(voice_job, "start_voice_job_async", lambda *a: None)
    _seed()
    return client


def test_nothing_older_at_v1(world, tmp_path, monkeypatch):
    store = str(tmp_path / "voice.db")
    written.record("plex1", "h1", "a" * 64, path=store)
    monkeypatch.setattr(written, "db_path", lambda: store)
    row = report.build_report("voice")
    assert row.count == 0 and row.show is False


def test_older_counted_after_bump(world, tmp_path, monkeypatch):
    store = str(tmp_path / "voice.db")
    written.record("plex1", "h1", "a" * 64, path=store)
    written.record("plex1", "h2", "b" * 64, path=store)
    monkeypatch.setattr(written, "db_path", lambda: store)
    monkeypatch.setattr(registry, "VOICE_VERSION", 2)
    row = report.build_report("voice")
    assert row.count == 2
    assert row.show is True
    assert row.line == "2 files were analysed by an earlier version of voice activity."


def test_redo_creates_voice_job(world):
    (job_id,) = actions.redo("voice")
    job = get_job_manager().get_job(job_id)
    assert job.kind == "voice"
    assert job.config[registry.REDO_MARKER] == "voice"
    assert job.config["redo_older"] is True
    assert job.status == JobStatus.PENDING
    assert state.read_state()["voice"].offer == "redo"
    assert actions.redo("voice") == [job_id]
