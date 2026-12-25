"""Backend-real E2E: a job's events over SocketIO, and its row on the Dashboard.

The Flask routes, JobManager, SocketIO stream, job persistence and Dashboard scripts are real; FFmpeg is a stand-in
script. No API call the page makes is mocked.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from tests.helpers.waiting import wait_for

from ._backend import api, socket_events
from ._helpers import _UNFINISHED_PLEX, _WEBHOOK_SERVERS

_JOB_EVENTS = ("job_created", "job_started", "job_completed", "job_failed")
_TERMINAL = {"job_completed", "job_failed"}


def _post_job(app_url: str, file_path: str) -> str:
    response = api("POST", app_url, "/api/jobs/manual", json={"file_paths": [file_path]})
    assert response.ok, response.text
    return response.json()["id"]


def _events_until_it_ends(app_url: str, file_path: str) -> tuple[str, list[tuple[str, dict]]]:
    """Post a job and return its id and its own events, up to the one that ends it."""
    with socket_events(app_url, *_JOB_EVENTS) as events:
        job_id = _post_job(app_url, file_path)

        def ended() -> bool:
            return any(name in _TERMINAL and data["id"] == job_id for name, data in list(events))

        wait_for(ended, timeout=30, what=lambda: f"no event ended job {job_id}: {events}")
    return job_id, [(name, data) for name, data in events if data["id"] == job_id]


@pytest.mark.e2e
class TestLiveJobLifecycle:
    @pytest.mark.parametrize("shared_backend_app", [{"media_servers": _UNFINISHED_PLEX}], indirect=True)
    def test_a_job_with_an_unfinished_server_reports_job_failed_over_socketio(
        self,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """The job stops in configuration validation: it is created, never started, and fails saying why."""
        app_url, _ = shared_backend_app

        _job_id, events = _events_until_it_ends(app_url, "/tmp/nonexistent_e2e_job.mkv")

        assert [name for name, _ in events] == ["job_created", "job_failed"]
        assert events[-1][1]["error"].startswith("Configuration validation failed"), events[-1][1]

    @pytest.mark.parametrize(
        "shared_backend_app",
        # A worker to run the job, and no retries, so a file that isn't there ends the job at once.
        [{"media_servers": _WEBHOOK_SERVERS, "cpu_threads": 1, "webhook_retry_count": 0}],
        indirect=True,
    )
    def test_a_job_that_runs_reports_started_then_an_end_over_socketio(
        self,
        shared_backend_app: tuple[str, str],
    ) -> None:
        app_url, _ = shared_backend_app

        _job_id, events = _events_until_it_ends(app_url, "/data/TV/Test Series/S01E09.mkv")

        names = [name for name, _ in events]
        assert names[:2] == ["job_created", "job_started"], events
        assert events[1][1]["status"] == "running"
        assert names[-1] in _TERMINAL

    @pytest.mark.parametrize("shared_backend_app", [{"media_servers": _UNFINISHED_PLEX}], indirect=True)
    def test_a_finished_job_leaves_the_unfinished_list_with_its_final_status(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        app_url, _ = shared_backend_app

        # Held by Pause all, the job is still on the list when the page draws it.
        paused = api("POST", app_url, "/api/processing/pause")
        assert paused.ok, paused.text
        try:
            shared_backend_page.goto(f"{app_url}/")
            job_id = _post_job(app_url, "/tmp/another_nonexistent.mkv")
            row = shared_backend_page.locator(f"#job-row-{job_id}")
            expect(row.locator(".status-dot")).to_have_text("Paused", timeout=10000)
        finally:
            resumed = api("POST", app_url, "/api/processing/resume")
        assert resumed.ok, resumed.text

        # With an unfinished server the job fails, and a finished job leaves the default Unfinished list.
        expect(row).to_have_count(0, timeout=30000)
        shared_backend_page.locator("#jobStatusFilter").select_option("")
        expect(row.locator(".status-dot")).to_have_text("Failed", timeout=10000)
