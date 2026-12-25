"""The shared per-module Flask app (``tests/module_app.py``) ends what it started."""

from types import SimpleNamespace

import pytest

from tests import module_app

pytestmark = pytest.mark.tooling


def test_the_apps_own_managers_are_ended_after_a_test_dropped_them(tmp_path_factory, monkeypatch):
    from media_preview_generator.web import jobs as jobs_mod
    from media_preview_generator.web import scheduler as sched_mod

    request = SimpleNamespace(module=SimpleNamespace(SHARED_FLASK_APP="signed_in"))
    fixture = module_app.module_flask_app.__wrapped__(request, tmp_path_factory)
    next(fixture)
    built_jobs, built_schedules = jobs_mod._job_manager, sched_mod._schedule_manager
    closed = []
    close = built_jobs.close
    monkeypatch.setattr(built_jobs, "close", lambda: (closed.append(True), close()))
    assert built_schedules.scheduler.running
    # What a test that simulates a restart does.
    jobs_mod._job_manager = None
    sched_mod._schedule_manager = None

    with pytest.raises(StopIteration):
        next(fixture)

    assert closed
    assert not built_schedules.scheduler.running
