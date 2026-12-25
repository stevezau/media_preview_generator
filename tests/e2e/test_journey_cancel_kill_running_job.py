"""Backend-real E2E: cancel a job with the button on its Dashboard row.

The real route and JobManager cancel the job, and it has to end Cancelled, not Failed: the job runs with no media
server, so left alone it fails.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from tests.helpers.waiting import wait_for

from ._backend import api
from .conftest import accept_app_confirm


@pytest.mark.e2e
def test_cancel_button_on_the_row_cancels_a_held_job(
    shared_backend_page: Page,
    shared_backend_app: tuple[str, str],
) -> None:
    """The row's own Cancel button, through the confirmation, to a job that stays Cancelled after Resume."""
    app_url, _ = shared_backend_app

    def status() -> str:
        return api("GET", app_url, f"/api/jobs/{job_id}").json()["status"]

    # Held by Pause all, the job can't finish (or fail) before the click.
    paused = api("POST", app_url, "/api/processing/pause")
    assert paused.ok, paused.text
    try:
        shared_backend_page.goto(f"{app_url}/")
        posted = api("POST", app_url, "/api/jobs/manual", json={"file_paths": ["/tmp/cancel_button_target.mkv"]})
        assert posted.ok, posted.text
        job_id = posted.json()["id"]
        row = shared_backend_page.locator(f"#job-row-{job_id}")
        expect(row.locator(".status-dot")).to_have_text("Paused", timeout=10000)

        row.locator('[aria-label="Cancel job"]').click()
        accept_app_confirm(shared_backend_page)

        expect(row).to_have_count(0, timeout=10000)
        shared_backend_page.locator("#jobStatusFilter").select_option("")
        expect(row.locator(".status-dot")).to_have_text("Cancelled")
        assert status() == "cancelled"
        logs = api("GET", app_url, f"/api/jobs/{job_id}/logs").json()["logs"]
        assert any("Cancellation requested by user" in line for line in logs), logs
    finally:
        resumed = api("POST", app_url, "/api/processing/resume")
    assert resumed.ok, resumed.text

    # Resume must not revive it: the job's thread was waiting on the pause, so give it time to act on the resume.
    with pytest.raises(AssertionError, match="Timed out"):
        wait_for(lambda: status() != "cancelled", timeout=3)
