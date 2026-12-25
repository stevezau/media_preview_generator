"""Backend-real E2E: a Sonarr webhook becomes a job.

The real endpoint queues the file in a debounce batch; the batch fires, by its timer or by ``fire-now``, and the job
it makes is read back through ``/api/jobs``.
"""

from __future__ import annotations

from urllib.parse import quote

import pytest

from ._backend import api, wait_for
from ._helpers import _WEBHOOK_SERVERS


def _post_sonarr_webhook(app_url: str, file_path: str, series_title: str = "Test Series") -> None:
    """POST a minimal valid Sonarr Download payload."""
    payload = {
        "eventType": "Download",
        "series": {"title": series_title, "path": "/data/TV/Test Series"},
        "episodes": [{"seasonNumber": 1, "episodeNumber": 2, "title": "Test Episode"}],
        "episodeFile": {"path": file_path, "relativePath": "S01E02.mkv"},
    }
    response = api("POST", app_url, "/api/webhooks/sonarr", json=payload)
    assert response.ok, response.text


def _job_id_for(app_url: str, webhook_path: str, timeout: float) -> str | None:
    """The id of the job made for ``webhook_path``, once there is one."""

    def find() -> str | None:
        # /api/jobs already lists only the jobs a user sees.
        for job in api("GET", app_url, "/api/jobs?page=0").json()["jobs"]:
            if webhook_path in (job.get("config") or {}).get("webhook_paths", []):
                return job["id"]
        return None

    return wait_for(find, timeout=timeout)


@pytest.mark.e2e
class TestWebhookCreatesJob:
    # A 30 s delay, so the batch can't fire by its timer before it has been read as pending.
    @pytest.mark.parametrize(
        "shared_backend_app",
        [{"webhook_delay": 30, "media_servers": _WEBHOOK_SERVERS, "cpu_threads": 1}],  # a worker to run the job
        indirect=True,
    )
    def test_sonarr_webhook_creates_pending_batch_then_fire_now_dispatches(
        self,
        shared_backend_app: tuple[str, str],
    ) -> None:
        app_url, _ = shared_backend_app
        webhook_path = "/data/TV/Test Series/S01E02.mkv"
        _post_sonarr_webhook(app_url, webhook_path)

        pending = wait_for(lambda: api("GET", app_url, "/api/webhooks/pending").json().get("pending"), timeout=5)
        assert pending, "the webhook queued no pending batch"
        assert pending[0]["file_count"] == 1, pending
        assert pending[0]["source"] == "sonarr", pending

        fired = api("POST", app_url, f"/api/webhooks/pending/{quote(pending[0]['key'], safe='')}/fire-now")
        assert fired.status_code in (200, 202), fired.text

        job_id = _job_id_for(app_url, webhook_path, timeout=15)
        assert job_id, "fire-now made no job for the webhook's path"

        # The file isn't on disk, so the job ends or arms a retry on the same row, which goes back to pending: waiting
        # for an end status alone can miss it.
        def settled() -> bool:
            job = api("GET", app_url, f"/api/jobs/{job_id}").json()
            retry_armed = (job.get("config") or {}).get("is_retry_chain") and (job.get("progress") or {}).get(
                "retry_eta"
            )
            return bool(retry_armed) or job.get("status") in ("completed", "failed", "cancelled")

        assert wait_for(settled), f"job {job_id} neither ended nor armed a retry"

    @pytest.mark.parametrize("shared_backend_app", [{"media_servers": _WEBHOOK_SERVERS}], indirect=True)
    def test_natural_debounce_fires_without_explicit_fire_now(
        self,
        shared_backend_app: tuple[str, str],
    ) -> None:
        app_url, _ = shared_backend_app
        webhook_path = "/data/TV/Show Two/S02E03.mkv"
        _post_sonarr_webhook(app_url, webhook_path, series_title="Show Two")

        # The seeded webhook_delay is 1 s.
        assert _job_id_for(app_url, webhook_path, timeout=8), "the debounce timer never made a job"
