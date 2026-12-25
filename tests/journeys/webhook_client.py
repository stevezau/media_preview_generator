"""Posting a webhook to the app and checking it was queued, for the journeys and the live-server tests."""

from __future__ import annotations

import json

WEBHOOK_SECRET = "integration-secret"


def post_webhook(app, payload: dict, url: str = "/api/webhooks/incoming"):
    """Post a JSON webhook with the app's secret."""
    return app.test_client().post(
        url,
        headers={"X-Auth-Token": WEBHOOK_SECRET, "Content-Type": "application/json"},
        data=json.dumps(payload),
    )


def assert_webhook_queued(response, kind: str, canonical: str) -> None:
    """Assert a webhook was accepted, classified as ``kind`` and queued as one Job for ``canonical``.

    Webhooks only queue a Job (run later by the job runner), so the response
    cannot say anything about published output.
    """
    from media_preview_generator.web.jobs import get_job_manager

    assert response.status_code == 202, response.get_data(as_text=True)
    body = response.get_json()
    assert body["status"] == "queued", body
    assert body["kind"] == kind, body
    assert body["canonical_path"] == canonical, body
    job = get_job_manager().get_job(body["job_id"])
    assert job is not None, body
    assert job.config["webhook_paths"] == [canonical], job.config
