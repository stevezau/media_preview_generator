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


def assert_webhook_queued(response, kind: str, canonical: str, *, sent_path: bool = True) -> None:
    """Assert a webhook was accepted, classified as ``kind`` and queued as one Job for ``canonical``.

    Webhooks only queue a Job (run later by the job runner), so the response
    cannot say anything about published output. A sender that named the file by
    its id (``sent_path=False``) must not be told its path.
    """
    from media_preview_generator.web.jobs import get_job_manager

    assert response.status_code == 202, response.get_data(as_text=True)
    body = response.get_json()
    assert body["status"] == "queued", body
    assert body["kind"] == kind, body
    if sent_path:
        assert body["canonical_path"] == canonical, body
    else:
        assert canonical not in response.get_data(as_text=True), body
        assert "canonical_path" not in body, body
    job = get_job_manager().get_job(body["job_id"])
    assert job is not None, body
    assert job.config["webhook_paths"] == [canonical], job.config


def source_payload(source: str, path: str = "/data/show/one.mkv", *, test: bool = False) -> dict:
    """The body ``source`` posts for a new file at ``path``, or for its test button."""
    if test:
        return {"event": "test.ping"} if source == "plex" else {"eventType": "Test"}
    if source == "radarr":
        return {"eventType": "Download", "movie": {"title": "Movie"}, "movieFile": {"path": path}}
    if source in ("sonarr", "sportarr"):
        return {"eventType": "Download", "series": {"title": "Show"}, "episodeFile": {"path": path}}
    if source == "plex":
        return {
            "event": "library.new",
            "Metadata": {"ratingKey": "42", "type": "movie", "title": "Movie", "Media": [{"Part": [{"file": path}]}]},
        }
    return {"file_path": path}
