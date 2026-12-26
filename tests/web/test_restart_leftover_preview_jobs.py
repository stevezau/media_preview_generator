"""Preview jobs a restart doesn't revive are settled, so a later resume can't start them.

A PENDING preview job older than the requeue window (or any, with auto-requeue
off) used to stay PENDING with no thread behind it. The next resume — Resume
all, a quiet-hours window ending, a Reprocess while paused — drains every
PENDING job, so it started days-old work the restart had decided not to revive.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import media_preview_generator.web.jobs as jobs_mod
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import JobManager
from tests.helpers.restart import boot_requeue, resume_all


def _restart_with(config_dir: str, *, stale_hours: float) -> tuple[JobManager, str, str]:
    """Persist one stale and one fresh PENDING preview job, then load them as a restarted process would."""
    os.makedirs(config_dir, exist_ok=True)
    before = JobManager(config_dir=config_dir)
    stale = before.create_job(library_name="old scan")
    fresh = before.create_job(library_name="new scan")
    stale.created_at = (datetime.now(UTC) - timedelta(hours=stale_hours)).isoformat()
    # An upsert keeps a row's created_at, so re-insert it.
    before._storage.delete(stale.id)
    before._storage.upsert(stale)

    after = JobManager(config_dir=config_dir)
    with jobs_mod.job_lock:
        jobs_mod.job_manager = after
    return after, stale.id, fresh.id


class TestLeftoverPreviewJobs:
    def test_resume_does_not_start_job_too_old_to_revive(self, tmp_path):
        jm, stale_id, fresh_id = _restart_with(str(tmp_path / "config"), stale_hours=20)

        assert boot_requeue(auto_requeue=True) == [fresh_id]
        started_by_resume = resume_all()

        assert stale_id not in started_by_resume
        stale = jm.get_job(stale_id)
        assert stale.status is JobStatus.FAILED
        assert stale.error == "Interrupted by a restart and not resumed"

    def test_resume_does_not_start_jobs_when_auto_requeue_is_off(self, tmp_path):
        jm, stale_id, fresh_id = _restart_with(str(tmp_path / "config"), stale_hours=20)

        assert boot_requeue(auto_requeue=False) == []
        started_by_resume = resume_all()

        assert started_by_resume == []
        assert jm.get_job(stale_id).status is JobStatus.FAILED
        assert jm.get_job(fresh_id).status is JobStatus.FAILED

    def test_revived_job_still_starts_and_stays_pending(self, tmp_path):
        jm, _stale_id, fresh_id = _restart_with(str(tmp_path / "config"), stale_hours=20)

        boot_requeue(auto_requeue=True)

        assert jm.get_job(fresh_id).status is JobStatus.PENDING
        assert fresh_id in resume_all()

    def test_settled_state_survives_the_next_restart(self, tmp_path):
        config_dir = str(tmp_path / "config")
        _jm, stale_id, _fresh_id = _restart_with(config_dir, stale_hours=20)

        boot_requeue(auto_requeue=True)

        assert JobManager(config_dir=config_dir).get_job(stale_id).status is JobStatus.FAILED

    def test_job_held_by_pause_waits_for_resume_however_old(self, tmp_path):
        """Pause survives a restart, and so do the jobs it was holding: Resume starts them, as the pause promised
        (a webhook queued during a weekend pause isn't re-sent)."""
        jm, stale_id, fresh_id = _restart_with(str(tmp_path / "config"), stale_hours=60)

        boot_requeue(auto_requeue=True, paused=True)

        assert jm.get_job(stale_id).status is JobStatus.PENDING
        assert set(resume_all()) == {stale_id, fresh_id}

    def test_auto_requeue_off_settles_jobs_even_while_paused(self, tmp_path):
        jm, stale_id, fresh_id = _restart_with(str(tmp_path / "config"), stale_hours=60)

        boot_requeue(auto_requeue=False, paused=True)

        assert resume_all() == []
        assert jm.get_job(stale_id).status is JobStatus.FAILED
        assert jm.get_job(fresh_id).status is JobStatus.FAILED
