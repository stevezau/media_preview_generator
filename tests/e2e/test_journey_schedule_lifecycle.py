"""Backend-real E2E: the buttons on a schedule's row, against the real ScheduleManager.

The schedule belongs to a Plex server that doesn't answer, so the job Run now starts ends at once. Adding and editing
a schedule in its dialog are covered by ``test_schedules.py``.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from tests.helpers.waiting import wait_for

from ._backend import api
from .conftest import accept_app_confirm

_SEEDED_SERVER = {
    "id": "plex-sched",
    "type": "plex",
    "name": "Sched Plex",
    "enabled": True,
    "url": "http://plex.invalid:32400",
    "auth": {"method": "token", "token": "x" * 20},
    "verify_ssl": True,
    "timeout": 60,
    "libraries": [
        {"id": "1", "name": "Movies", "remote_paths": [], "enabled": True},
    ],
    "path_mappings": [],
    "exclude_paths": [],
    "output": {
        "adapter": "plex_bundle",
        "plex_config_folder": "/tmp",
        "frame_interval": 10,
    },
}


def _schedules(app_url: str) -> list[dict]:
    response = api("GET", app_url, "/api/schedules")
    assert response.ok, response.text
    return response.json()["schedules"]


@pytest.mark.e2e
@pytest.mark.parametrize(
    "shared_backend_app",
    [{"media_servers": [_SEEDED_SERVER]}],
    indirect=True,
)
def test_disable_enable_run_now_and_delete_from_the_schedule_row(
    shared_backend_page: Page,
    shared_backend_app: tuple[str, str],
) -> None:
    app_url, _ = shared_backend_app
    created = api(
        "POST",
        app_url,
        "/api/schedules",
        json={
            "name": "Row Buttons",
            "cron_expression": "0 3 * * *",
            "library_id": None,
            "library_ids": [],
            "library_name": "All Libraries",
            "server_id": "plex-sched",
            "enabled": True,
            "priority": 2,
            "config": {"job_type": "full_library"},
        },
    )
    assert created.ok, created.text
    schedule_id = created.json()["id"]

    def enabled() -> bool:
        return next(s["enabled"] for s in _schedules(app_url) if s["id"] == schedule_id)

    shared_backend_page.goto(f"{app_url}/automation#schedules")
    row = shared_backend_page.locator("#scheduleList tr", has_text="Row Buttons")

    row.get_by_role("button", name="Disable schedule").click()
    expect(row).to_contain_text("Disabled")
    assert enabled() is False

    row.get_by_role("button", name="Enable schedule").click()
    expect(row).to_contain_text("Enabled")
    assert enabled() is True

    row.get_by_role("button", name="Run now").click()

    def started_jobs() -> list[dict]:
        # page=0 asks for every job, so the one this schedule started can't be on a later page.
        jobs = api("GET", app_url, "/api/jobs?page=0").json()["jobs"]
        return [job for job in jobs if job.get("parent_schedule_id") == schedule_id]

    wait_for(started_jobs, timeout=15, what="Run now started no job")

    row.get_by_role("button", name="Delete schedule").click()
    accept_app_confirm(shared_backend_page)
    expect(row).to_have_count(0)
    assert all(s["id"] != schedule_id for s in _schedules(app_url))
