"""Backend-real E2E: cancel/kill a running job from the dashboard.

Audit gap #3: stuck "Cancelling…" state, ghost workers, double-cancel,
job ending in "failed" instead of "cancelled". The existing tests stop at
"button POSTed correctly"; this drives the real cancel flow through the
real JobManager state machine and asserts the job lands in CANCELLED
(NOT FAILED) with the cancellation log line in its history.

The job's `webhook_paths` point to nonexistent files so the orchestrator
finishes near-instantly, but we use the same lifecycle (pending → running
→ terminal) — and the cancel endpoint is allowed for both PENDING and
RUNNING states, so we cover the queued-cancel path too.
"""

from __future__ import annotations

import time

import pytest
import requests
from playwright.sync_api import Page, expect

from .conftest import accept_app_confirm

_AUTH_HEADERS = {"X-Auth-Token": "e2e-test-token"}
_AUTH_JSON_HEADERS = {"X-Auth-Token": "e2e-test-token", "Content-Type": "application/json"}
_API_TIMEOUT = 60


def _post_manual_job(app_url: str, file_path: str) -> str:
    """POST a real manual job via the real /api/jobs/manual; return its id.

    Uses requests (not page.request) to avoid the Playwright IPC stall.
    """
    resp = requests.post(
        f"{app_url}/api/jobs/manual",
        headers=_AUTH_JSON_HEADERS,
        data=f'{{"file_paths": ["{file_path}"]}}',
        timeout=_API_TIMEOUT,
    )
    assert resp.ok, f"POST /api/jobs/manual failed: {resp.status_code} {resp.text}"
    return resp.json()["id"]


def _wait_for_status(app_url: str, job_id: str, statuses: set[str], timeout_s: float = 30) -> str | None:
    """Poll the real /api/jobs/<id> endpoint until status hits one of `statuses`."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = requests.get(
            f"{app_url}/api/jobs/{job_id}",
            headers=_AUTH_HEADERS,
            timeout=_API_TIMEOUT,
        )
        if r.ok:
            status = r.json().get("status")
            if status in statuses:
                return status
        time.sleep(0.1)
    return None


@pytest.mark.e2e
class TestCancelKillRunningJob:
    """Cancel-button flows: cancel-while-pending and cancel-while-running."""

    def test_cancel_endpoint_returns_200_and_job_reaches_terminal(
        self,
        shared_backend_page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """Cancel endpoint must accept the request + the job must reach terminal.

        With no servers configured, the orchestrator may race the cancel
        request: if the worker hits its error-handling path first (no
        media servers → unresolved → FAILED) the cancel arrives at a
        terminal job and is a no-op. The cancel endpoint MUST handle
        that without 5xx, and the job must end terminal one way or another.

        The strict cancel-vs-fail discrimination only matters when there's
        actual work in flight; the last test holds the job first.
        """
        app_url, _ = shared_backend_app

        shared_backend_page.goto(f"{app_url}/")
        shared_backend_page.wait_for_load_state("domcontentloaded")
        shared_backend_page.wait_for_function("() => typeof io === 'function'", timeout=5000)

        job_id = _post_manual_job(app_url, "/tmp/cancel_target.mkv")

        cancel_resp = requests.post(
            f"{app_url}/api/jobs/{job_id}/cancel",
            headers=_AUTH_HEADERS,
            timeout=_API_TIMEOUT,
        )
        # 200/201 must always come back — even when cancel arrived after
        # the job already terminated, the endpoint should idempotently
        # return the current job dict.
        assert cancel_resp.status_code in (200, 201), f"cancel returned {cancel_resp.status_code}: {cancel_resp.text}"
        # Body must be a valid job dict with an id field, not an error.
        body = cancel_resp.json()
        assert body.get("id") == job_id, f"cancel response body shape wrong: {body}"
        assert "status" in body, f"cancel response missing status field: {body}"

        terminal = _wait_for_status(
            app_url,
            job_id,
            statuses={"cancelled", "completed", "failed"},
            timeout_s=15,
        )
        # Any terminal state is fine — what we're catching is the bug
        # where cancel leaves the job stuck in a non-terminal limbo.
        assert terminal is not None, f"Job {job_id} never reached a terminal state"

    def test_cancel_logs_include_user_cancellation_marker(
        self,
        shared_backend_page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """The cancel endpoint must record a 'Cancellation requested by user' log line.

        This is the breadcrumb users look for in the job history when
        debugging "why did this stop?". If the line is missing, the job
        looks identical to one that completed normally.
        """
        app_url, _ = shared_backend_app

        shared_backend_page.goto(f"{app_url}/")
        shared_backend_page.wait_for_load_state("domcontentloaded")

        job_id = _post_manual_job(app_url, "/tmp/cancel_log_target.mkv")

        cancel_resp = requests.post(
            f"{app_url}/api/jobs/{job_id}/cancel",
            headers=_AUTH_HEADERS,
            timeout=_API_TIMEOUT,
        )
        assert cancel_resp.status_code in (200, 201)

        # Wait for terminal so the log is fully flushed.
        assert (
            _wait_for_status(app_url, job_id, statuses={"cancelled", "completed", "failed"}, timeout_s=15) is not None
        ), f"Job {job_id} never reached a terminal state"

        logs_resp = requests.get(
            f"{app_url}/api/jobs/{job_id}/logs",
            headers=_AUTH_HEADERS,
            timeout=_API_TIMEOUT,
        )
        assert logs_resp.ok, f"GET /api/jobs/{job_id}/logs returned {logs_resp.status_code}"
        body = logs_resp.json()
        # Endpoint returns either {"logs": [...]} or a list of strings.
        log_lines = body.get("logs", body) if isinstance(body, dict) else body
        joined = "\n".join(str(line) for line in (log_lines or []))
        assert "Cancellation requested by user" in joined, (
            f"Cancel endpoint did not record the 'Cancellation requested by user' log line. Logs were: {joined[:500]}"
        )

    def test_cancel_button_on_the_row_cancels_a_held_job(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """The row's own Cancel button, through the confirmation, to a row that says Cancelled."""
        app_url, _ = shared_backend_app

        # Held by Pause all, the job can't finish (or fail) before the click.
        paused = requests.post(f"{app_url}/api/processing/pause", headers=_AUTH_HEADERS, timeout=_API_TIMEOUT)
        assert paused.ok, paused.text
        shared_backend_page.goto(f"{app_url}/")
        job_id = _post_manual_job(app_url, "/tmp/cancel_button_target.mkv")
        row = shared_backend_page.locator(f"#job-row-{job_id}")
        expect(row.locator(".status-dot")).to_have_text("Paused", timeout=10000)

        row.locator('[aria-label="Cancel job"]').click()
        accept_app_confirm(shared_backend_page)

        expect(row).to_have_count(0, timeout=10000)
        shared_backend_page.locator("#jobStatusFilter").select_option("")
        expect(row.locator(".status-dot")).to_have_text("Cancelled")
        assert _wait_for_status(app_url, job_id, {"cancelled"}, timeout_s=10) == "cancelled"
