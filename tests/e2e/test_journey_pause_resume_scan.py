"""Backend-real E2E: the Dashboard's Pause and Resume buttons, and the SocketIO event that keeps other tabs in step."""

from __future__ import annotations

import time

import pytest
from playwright.sync_api import Page, expect

from tests.helpers.waiting import wait_for

from ._backend import api, socket_events
from ._helpers import _UNFINISHED_PLEX


def _paused(app_url: str) -> bool:
    return api("GET", app_url, "/api/processing/state").json()["paused"]


@pytest.mark.e2e
class TestPauseResumeScan:
    @pytest.mark.parametrize("shared_backend_app", [{"media_servers": _UNFINISHED_PLEX}], indirect=True)
    def test_pause_button_holds_a_new_job_until_resume(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        app_url, _ = shared_backend_app
        controls = shared_backend_page.locator("#globalPauseResumeQueue")
        pause = controls.get_by_role("button", name="Pause all processing, including current files")
        resume = controls.get_by_role("button", name="Resume all processing")

        shared_backend_page.goto(f"{app_url}/")
        assert _paused(app_url) is False
        pause.click()
        try:
            expect(resume).to_be_visible()
            assert _paused(app_url) is True

            posted = api("POST", app_url, "/api/jobs/manual", json={"file_paths": ["/tmp/paused_job_target.mkv"]})
            assert posted.ok, posted.text
            job_id = posted.json()["id"]

            def status() -> str:
                return api("GET", app_url, f"/api/jobs/{job_id}").json()["status"]

            # A fixed window: while paused the job must never start, and there is nothing to wait for.
            statuses: set[str] = set()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                statuses.add(status())
                time.sleep(0.2)
            assert statuses == {"pending"}

            resume.click()
            expect(pause).to_be_visible()
            assert _paused(app_url) is False
            wait_for(lambda: status() != "pending", what="the held job never moved after Resume")
        finally:
            api("POST", app_url, "/api/processing/resume")

    def test_pause_resume_emits_socketio_state_change(
        self,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """``processing_paused_changed`` is what swaps the button in every other open tab."""
        app_url, _ = shared_backend_app

        with socket_events(app_url, "processing_paused_changed") as events:
            for action, paused in (("pause", True), ("resume", False)):
                events.clear()
                response = api("POST", app_url, f"/api/processing/{action}")
                assert response.ok, response.text
                wait_for(
                    lambda paused=paused: any(data["paused"] is paused for _, data in list(events)),
                    what=f"{action} to send processing_paused_changed(paused={paused})",
                )
