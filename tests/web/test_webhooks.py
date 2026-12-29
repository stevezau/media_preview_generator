"""
Unit tests for Radarr/Sonarr/Custom webhook integration.

Covers: authentication, event routing, debouncing, history endpoints,
and the webhooks page route.
"""

import base64
import json
import os
from datetime import UTC
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

import pytest

pytest_plugins = ["tests.helpers.webhook_fixtures"]
pytestmark = pytest.mark.usefixtures("clean_webhook_state", "no_early_scan", "previews_on_for_every_path")

_BASE_SETTINGS = {"setup_complete": True, "webhook_enabled": True}


SHARED_FLASK_APP = True
MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}
MODULE_APP_SETTINGS = _BASE_SETTINGS
MODULE_APP_AUTH_TOKEN = "test-token-12345678"
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


@pytest.fixture()
def app(shared_flask_app):
    """The module's app with its settings as the module started them."""
    # The job manager starts its own timers on first use; make it now so a test that patches ``Timer`` sees only its
    # own.
    from media_preview_generator.web.jobs import get_job_manager

    get_job_manager()
    return shared_flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


def _auth_headers(token: str = "test-token-12345678") -> dict:
    return {"X-Auth-Token": token, "Content-Type": "application/json"}


@pytest.mark.parametrize(
    "stored,expected",
    [
        (-1, 1),  # negative → floor
        (0, 1),  # zero would bypass debouncing → floor
        (1, 1),  # at the floor
        (60, 60),  # the default, untouched
        (600, 600),
        (601, 601),  # above the former ceiling
        (3600, 3600),  # at the ceiling
        (3601, 3600),  # above ceiling → cap
        (86400, 3600),  # 24h foot-gun → cap
        ("abc", 60),  # non-numeric → fall back to the default 60
        (None, 60),  # missing → fall back to the default 60
    ],
)
def test_schedule_webhook_job_clamps_webhook_delay(stored, expected, app):
    """``webhook_delay`` flows into ``threading.Timer(delay, …)``; an out-of-range
    setting (hand-edited settings.json, bogus API call) must not park the timer
    for hours or fire instantly. Server-side belt-and-suspenders clamp to
    ``[1, 3600]`` seconds; non-numeric / missing falls back to the default 60.
    """
    import threading

    import media_preview_generator.web.webhooks as wh
    from media_preview_generator.web import webhook_batching

    settings = wh.get_settings_manager()
    settings.set("webhook_delay", stored)

    captured = {}

    class _FakeTimer:
        def __init__(self, delay, target, args=None, kwargs=None):
            captured["delay"] = delay
            self.daemon = False

        def start(self):
            pass

        def cancel(self):
            pass

    fake_job = MagicMock()
    fake_job.id = "test-job-id"

    with patch.object(threading, "Timer", _FakeTimer):
        with patch.object(webhook_batching, "get_job_manager") as mock_jm:
            mock_jm.return_value.create_job.return_value = fake_job
            with patch.object(webhook_batching, "resolve_webhook_server_context", return_value=(None, None, None)):
                with patch.object(webhook_batching, "_kick_early_scan"):
                    webhook_batching.schedule_webhook_job("sonarr", "Test Title", "/data/test.mkv")

    assert captured.get("delay") == expected, (
        f"webhook_delay stored={stored!r} should clamp to {expected}, got {captured.get('delay')!r}"
    )


def test_clean_title_from_basename():
    """_clean_title_from_basename collapses raw filenames to a Sonarr-style title."""
    from media_preview_generator.web.webhook_batching import clean_title_from_basename as f

    # Episode with year + dash separators (most common Sonarr layout)
    assert f("Margarita (2024) - S02E01 - TBA [AMZN WEBDL-1080p][EAC3 5.1][ES][h264].mkv") == "Margarita S02E01"
    assert f("The Show - S01E10 - Pilot.mkv") == "The Show S01E10"
    # A year-numbered season
    assert f("The Show - S2024E13 - Finale [1080p].mkv") == "The Show S2024E13"
    # Scene-style dot-separated names
    assert f("Some.Show.S04E07.WEBRip.x264-GROUP.mkv") == "Some.Show S04E07"
    # Movies (year present, no SxxEyy)
    assert f("The Matrix (1999) [imdb-tt0133093].mkv") == "The Matrix (1999)"
    assert f("Inception (2010).mkv") == "Inception (2010)"
    # Plain / unparseable filenames degrade gracefully
    assert f("plain_filename.mkv") == "plain_filename"
    assert f("NoExtension") == "NoExtension"
    assert f("") == ""


def test_format_sonarr_episode_title():
    """_format_sonarr_episode_title adds SxxExx from episodes to series title."""
    from media_preview_generator.web.webhook_arr import _format_sonarr_episode_title

    assert _format_sonarr_episode_title("Show Name", []) == "Show Name"
    assert _format_sonarr_episode_title("Show Name", None) == "Show Name"
    assert _format_sonarr_episode_title("Show", [{"seasonNumber": 1, "episodeNumber": 5}]) == "Show S01E05"
    assert (
        _format_sonarr_episode_title(
            "Murder at the Post Office",
            [{"seasonNumber": 1, "episodeNumber": 5}],
        )
        == "Murder at the Post Office S01E05"
    )
    assert (
        _format_sonarr_episode_title(
            "Show",
            [
                {"seasonNumber": 2, "episodeNumber": 3},
                {"seasonNumber": 2, "episodeNumber": 4},
            ],
        )
        == "Show S02E03, S02E04"
    )


# ---------------------------------------------------------------------------
# Radarr Webhook Tests
# ---------------------------------------------------------------------------


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_radarr_webhook_download_event(mock_schedule, client):
    """POST valid Radarr Download payload → 202 and schedules job with file path."""
    payload = {
        "eventType": "Download",
        "movie": {"title": "Inception", "folderPath": "/movies/Inception (2010)"},
        "movieFile": {"path": "/movies/Inception (2010)/Inception.mkv"},
    }
    resp = client.post("/api/webhooks/radarr", json=payload, headers=_auth_headers())
    assert resp.status_code == 202
    data = resp.get_json()
    assert data["success"] is True
    assert "Inception" in data["message"]
    mock_schedule.assert_called_once_with("radarr", "Inception", "/movies/Inception (2010)/Inception.mkv")


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_sonarr_webhook_download_event(mock_schedule, client):
    """POST valid Sonarr Download payload → 202 and schedules job with file path."""
    payload = {
        "eventType": "Download",
        "series": {"title": "Breaking Bad"},
        "episodeFile": {"path": "/tv/Breaking Bad/Season 01/S01E01.mkv"},
    }
    resp = client.post("/api/webhooks/sonarr", json=payload, headers=_auth_headers())
    assert resp.status_code == 202
    data = resp.get_json()
    assert data["success"] is True
    assert "Breaking Bad" in data["message"]
    mock_schedule.assert_called_once_with("sonarr", "Breaking Bad", "/tv/Breaking Bad/Season 01/S01E01.mkv")


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_sonarr_webhook_download_with_episode_info_includes_season_episode_in_title(mock_schedule, client):
    """Sonarr payload with episodes[] → title includes SxxExx in webhook and history."""
    payload = {
        "eventType": "Download",
        "series": {"title": "Murder at the Post Office"},
        "episodes": [
            {"seasonNumber": 1, "episodeNumber": 5, "title": "The Letter"},
        ],
        "episodeFile": {"path": "/tv/Murder at the Post Office/Season 01/S01E05.mkv"},
    }
    resp = client.post("/api/webhooks/sonarr", json=payload, headers=_auth_headers())
    assert resp.status_code == 202
    data = resp.get_json()
    assert data["success"] is True
    assert "S01E05" in data["message"]
    assert "Murder at the Post Office" in data["message"]
    mock_schedule.assert_called_once_with(
        "sonarr",
        "Murder at the Post Office S01E05",
        "/tv/Murder at the Post Office/Season 01/S01E05.mkv",
    )


def test_radarr_webhook_test_event(client):
    """POST Test event → 200 with success message."""
    payload = {"eventType": "Test"}
    resp = client.post("/api/webhooks/radarr", json=payload, headers=_auth_headers())
    assert resp.status_code == 200
    assert "configured successfully" in resp.get_json()["message"]


def test_radarr_webhook_grab_ignored(client):
    """POST Grab event → 200, ignored."""
    payload = {"eventType": "Grab", "movie": {"title": "Whatever"}}
    resp = client.post("/api/webhooks/radarr", json=payload, headers=_auth_headers())
    assert resp.status_code == 200
    assert "Ignored" in resp.get_json()["message"]


# ---------------------------------------------------------------------------
# Custom Webhook Tests
# ---------------------------------------------------------------------------


def test_custom_webhook_test_event(client):
    """POST Test event to custom endpoint → 200 with success message."""
    payload = {"eventType": "Test"}
    resp = client.post("/api/webhooks/custom", json=payload, headers=_auth_headers())
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert "configured successfully" in data["message"]


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_custom_webhook_single_file_path(mock_schedule, client):
    """POST with file_path string → 202 and schedules one job."""
    payload = {"file_path": "/media/movies/Movie (2024)/Movie.mkv"}
    resp = client.post("/api/webhooks/custom", json=payload, headers=_auth_headers())
    assert resp.status_code == 202
    data = resp.get_json()
    assert data["success"] is True
    assert "1 file" in data["message"]
    # No title was sent: each job is named after its own file when it is scheduled.
    mock_schedule.assert_called_once_with("custom", None, os.path.normpath("/media/movies/Movie (2024)/Movie.mkv"))


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_custom_webhook_multiple_file_paths(mock_schedule, client):
    """POST with file_paths array → 202 and schedules each distinct path once."""
    payload = {
        "file_paths": [
            "/tv/Show/S01E01.mkv",
            "/tv/Show/S01E02.mkv",
        ]
    }
    resp = client.post("/api/webhooks/custom", json=payload, headers=_auth_headers())
    assert resp.status_code == 202
    data = resp.get_json()
    assert data["success"] is True
    assert "2 files" in data["message"]
    assert mock_schedule.call_count == 2
    # _schedule_webhook_job(source, title, path) — pin SET of distinct paths.
    paths_sent = {call.args[2] for call in mock_schedule.call_args_list}
    expected_paths = {os.path.normpath(p) for p in payload["file_paths"]}
    assert paths_sent == expected_paths, (
        f"Expected dispatched paths {expected_paths!r}; got {paths_sent!r} "
        f"(would catch a regression that scheduled the same path twice)"
    )
    sources_sent = {call.args[0] for call in mock_schedule.call_args_list}
    assert sources_sent == {"custom"}, f"All calls must be source='custom'; got {sources_sent!r}"


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_custom_webhook_with_title(mock_schedule, client):
    """POST with optional title uses it as display label."""
    payload = {
        "file_path": "/tv/Show/S01E01.mkv",
        "title": "My Show S01E01",
    }
    resp = client.post("/api/webhooks/custom", json=payload, headers=_auth_headers())
    assert resp.status_code == 202
    mock_schedule.assert_called_once_with("custom", "My Show S01E01", os.path.normpath("/tv/Show/S01E01.mkv"))


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_custom_webhook_deduplicates_paths(mock_schedule, client):
    """POST with duplicate paths in file_path + file_paths → schedules only unique paths."""
    payload = {
        "file_path": "/movies/A.mkv",
        "file_paths": ["/movies/A.mkv", "/movies/B.mkv"],
    }
    resp = client.post("/api/webhooks/custom", json=payload, headers=_auth_headers())
    assert resp.status_code == 202
    assert mock_schedule.call_count == 2
    paths_sent = {call.args[2] for call in mock_schedule.call_args_list}
    assert paths_sent == {os.path.normpath("/movies/A.mkv"), os.path.normpath("/movies/B.mkv")}, (
        f"Dedup must keep exactly /movies/A.mkv AND /movies/B.mkv (one of each); got {paths_sent!r}"
    )


def test_custom_webhook_missing_paths_returns_400(client):
    """POST without file_path or file_paths → 400."""
    payload = {"title": "No paths here"}
    resp = client.post("/api/webhooks/custom", json=payload, headers=_auth_headers())
    assert resp.status_code == 400
    data = resp.get_json()
    assert data["success"] is False
    assert "file_path" in data["error"]


def test_custom_webhook_empty_body_returns_400(client):
    """POST with empty body → 400."""
    resp = client.post(
        "/api/webhooks/custom",
        data="",
        content_type="application/json",
        headers=_auth_headers(),
    )
    assert resp.status_code == 400


def test_custom_webhook_empty_file_paths_array_returns_400(client):
    """POST with empty file_paths array → 400."""
    payload = {"file_paths": []}
    resp = client.post("/api/webhooks/custom", json=payload, headers=_auth_headers())
    assert resp.status_code == 400


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_custom_webhook_disabled(mock_schedule, client, app):
    """When webhook_enabled is False → 200 with disabled message."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    with app.app_context():
        sm = get_settings_manager()
        sm.set("webhook_enabled", False)

    payload = {"file_path": "/movies/Test.mkv"}
    resp = client.post("/api/webhooks/custom", json=payload, headers=_auth_headers())
    assert resp.status_code == 200
    assert "disabled" in resp.get_json()["message"].lower()
    mock_schedule.assert_not_called()


def test_custom_webhook_no_auth(client):
    """POST without token → 401."""
    resp = client.post(
        "/api/webhooks/custom",
        json={"eventType": "Test"},
        content_type="application/json",
    )
    assert resp.status_code == 401


def test_custom_webhook_appears_in_history(authed_client):
    """Custom webhook events appear in history with source='custom'."""
    authed_client.post(
        "/api/webhooks/custom",
        json={"eventType": "Test"},
        headers=_auth_headers(),
    )
    resp = authed_client.get("/api/webhooks/history", headers=_auth_headers())
    assert resp.status_code == 200
    events = resp.get_json()["events"]
    custom_events = [e for e in events if e["source"] == "custom"]
    # Pin to exactly one — `>= 1` would let a double-record regression
    # (e.g. handler accidentally calling add_history_entry twice) pass
    # silently.
    assert len(custom_events) == 1, (
        f"expected exactly one custom history row, got {len(custom_events)}: {custom_events!r}"
    )


# ---------------------------------------------------------------------------
# Authentication Tests
# ---------------------------------------------------------------------------


def test_webhook_no_auth(client):
    """POST without token → 401."""
    resp = client.post(
        "/api/webhooks/radarr",
        json={"eventType": "Test"},
        content_type="application/json",
    )
    assert resp.status_code == 401


def test_webhook_invalid_token(client):
    """POST with bad token → 401."""
    resp = client.post(
        "/api/webhooks/radarr",
        json={"eventType": "Test"},
        headers=_auth_headers("wrong-token"),
    )
    assert resp.status_code == 401


def test_webhook_secret_auth(client, app):
    """Configure webhook_secret and authenticate with it (X-Auth-Token)."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    with app.app_context():
        sm = get_settings_manager()
        sm.set("webhook_secret", "my-webhook-secret-1234")

    payload = {"eventType": "Test"}
    resp = client.post(
        "/api/webhooks/radarr",
        json=payload,
        headers=_auth_headers("my-webhook-secret-1234"),
    )
    assert resp.status_code == 200
    assert resp.get_json()["success"] is True


def test_webhook_bearer_token_auth(client, app):
    """Webhook accepts Authorization: Bearer with webhook_secret."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    with app.app_context():
        sm = get_settings_manager()
        sm.set("webhook_secret", "bearer-secret-1234")

    resp = client.post(
        "/api/webhooks/radarr",
        json={"eventType": "Test"},
        headers={
            "Authorization": "Bearer bearer-secret-1234",
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 200
    assert resp.get_json()["success"] is True


def test_webhook_basic_auth_password_as_token(client):
    """Webhook accepts Basic auth with token in password (for Sonarr/Radarr Username/Password field)."""
    import base64

    creds = base64.b64encode(b":test-token-12345678").decode("ascii")
    resp = client.post(
        "/api/webhooks/radarr",
        json={"eventType": "Test"},
        headers={
            "Authorization": f"Basic {creds}",
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 200
    assert resp.get_json()["success"] is True


# ---------------------------------------------------------------------------
# Disabled / Malformed Tests
# ---------------------------------------------------------------------------


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_webhook_disabled(mock_schedule, client, app):
    """When webhook_enabled is False → 200 with disabled message."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    with app.app_context():
        sm = get_settings_manager()
        sm.set("webhook_enabled", False)

    payload = {
        "eventType": "Download",
        "movie": {"title": "Test"},
        "movieFile": {"path": "/movies/Test/Test.mkv"},
    }
    resp = client.post("/api/webhooks/radarr", json=payload, headers=_auth_headers())
    assert resp.status_code == 200
    assert "disabled" in resp.get_json()["message"].lower()
    mock_schedule.assert_not_called()


def test_webhook_malformed_payload(client):
    """POST with empty body → 400."""
    resp = client.post(
        "/api/webhooks/radarr",
        data="",
        content_type="application/json",
        headers=_auth_headers(),
    )
    assert resp.status_code == 400


@pytest.mark.parametrize("name", ["Radarr", "Sonarr", "Sportarr"])
@patch("media_preview_generator.web.webhooks.logger.warning")
def test_webhook_malformed_payload_logs_warning(mock_warning, client, name):
    """A body that can't be read is refused and logged with the sender's name."""
    resp = client.post(
        f"/api/webhooks/{name.lower()}",
        data="",
        content_type="application/json",
        headers=_auth_headers(),
    )
    assert resp.status_code == 400
    mock_warning.assert_called_once()
    template, *values = mock_warning.call_args.args
    assert f"{name} request ignored" in template.format(*values)


# ---------------------------------------------------------------------------
# History Tests
# ---------------------------------------------------------------------------


def test_webhook_history_endpoint(authed_client):
    """GET /api/webhooks/history returns one event per POST."""
    # Trigger a test event first to populate history
    authed_client.post(
        "/api/webhooks/radarr",
        json={"eventType": "Test"},
        headers=_auth_headers(),
    )

    resp = authed_client.get("/api/webhooks/history", headers=_auth_headers())
    assert resp.status_code == 200
    data = resp.get_json()
    assert "events" in data
    assert len(data["events"]) == 1, f"Expected exactly 1 history event for one POST; got {len(data['events'])}"
    assert data["events"][0]["source"] == "radarr"


def test_webhook_clear_history(authed_client):
    """DELETE /api/webhooks/history clears events."""
    authed_client.post(
        "/api/webhooks/radarr",
        json={"eventType": "Test"},
        headers=_auth_headers(),
    )

    resp = authed_client.delete("/api/webhooks/history", headers=_auth_headers())
    assert resp.status_code == 200
    assert resp.get_json()["success"] is True

    resp = authed_client.get("/api/webhooks/history", headers=_auth_headers())
    assert len(resp.get_json()["events"]) == 0


# ---------------------------------------------------------------------------
# Debounce Test
# ---------------------------------------------------------------------------


@patch("threading.Timer")
def test_webhook_debounce(mock_timer_cls, client):
    """Two rapid webhooks for same source should cancel the first timer."""
    first_timer, second_timer = MagicMock(), MagicMock()
    mock_timer_cls.side_effect = [first_timer, second_timer]

    payload = {
        "eventType": "Download",
        "movie": {"title": "Movie A"},
        "movieFile": {"path": "/movies/Movie A/Movie A.mkv"},
    }

    # First webhook
    client.post("/api/webhooks/radarr", json=payload, headers=_auth_headers())
    # Second webhook (same source — should debounce)
    payload["movie"]["title"] = "Movie B"
    payload["movieFile"]["path"] = "/movies/Movie B/Movie B.mkv"
    client.post("/api/webhooks/radarr", json=payload, headers=_auth_headers())

    first_timer.cancel.assert_called_once()
    second_timer.cancel.assert_not_called()
    assert mock_timer_cls.call_count == 2


@patch("media_preview_generator.web.webhooks.logger.warning")
def test_radarr_download_missing_file_path_logs_warning(mock_warning, client):
    """Missing Radarr file path should emit a warning log.

    One exact phrase is checked, not either of two, so a change to the wording is noticed.
    """
    payload = {"eventType": "Download", "movie": {"title": "No Path Movie"}}
    resp = client.post("/api/webhooks/radarr", json=payload, headers=_auth_headers())
    assert resp.status_code == 200
    all_msgs = " | ".join(str(call) for call in mock_warning.call_args_list)
    assert "didn't carry a file path" in all_msgs, (
        f"Expected canonical warning 'didn't carry a file path' in radarr logs, got: {all_msgs!r}"
    )
    # Source identifier must appear too so log filters by source still work.
    assert "radarr" in all_msgs.lower(), f"Warning must identify source as 'radarr', got: {all_msgs!r}"


def test_sonarr_download_missing_file_path_is_ignored(client):
    """Sonarr Download payload without file path should not queue a job."""
    payload = {"eventType": "Download", "series": {"title": "No Path Show"}}
    resp = client.post("/api/webhooks/sonarr", json=payload, headers=_auth_headers())
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert "no file path" in data["message"].lower()


def test_radarr_download_malformed_movie_file_payload_is_ignored(client):
    """Malformed movieFile payload should not crash and should be ignored."""
    payload = {
        "eventType": "Download",
        "movie": {"title": "Bad Payload", "folderPath": "/movies/Bad Payload"},
        "movieFile": ["not-a-dict"],
    }
    resp = client.post("/api/webhooks/radarr", json=payload, headers=_auth_headers())
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert "no file path" in data["message"].lower()


def test_sonarr_download_malformed_episode_file_payload_is_ignored(client):
    """Malformed episodeFile payload should not crash and should be ignored."""
    payload = {
        "eventType": "Download",
        "series": {"title": "Bad Show", "path": "/tv/Bad Show"},
        "episodeFile": ["not-a-dict"],
    }
    resp = client.post("/api/webhooks/sonarr", json=payload, headers=_auth_headers())
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert "no file path" in data["message"].lower()


def test_execute_webhook_job_batches_paths(webhook_mocks):
    """Debounced execution should pass batched webhook paths in one job."""
    from media_preview_generator.web import webhook_batching

    webhook_batching.schedule_webhook_job("radarr", "Movie A", "/movies/A.mkv")
    webhook_batching.schedule_webhook_job("radarr", "Movie B", "/movies/B.mkv")

    webhook_batching._execute_webhook_job(webhook_batching._debounce_key("radarr"))

    webhook_mocks.start.assert_called_once()
    config_overrides = webhook_mocks.start.call_args.args[1]
    assert sorted(config_overrides["webhook_paths"]) == [
        "/movies/A.mkv",
        "/movies/B.mkv",
    ]


@pytest.mark.parametrize(
    ("episodes", "shown"),
    [(1, "Murder at the Post Office S01E01"), (2, "2 files")],
)
def test_execute_webhook_job_names_the_job_after_the_title_or_the_file_count(webhook_mocks, episodes, shown):
    """At dispatch the job row is named after the one file's title, or the number of files."""
    from media_preview_generator.web import webhook_batching

    for number in range(1, episodes + 1):
        webhook_batching.schedule_webhook_job(
            "sonarr", f"Murder at the Post Office S01E{number:02d}", f"/tv/Murder/Season 01/S01E{number:02d}.mkv"
        )
    webhook_mocks.jobs.update_job_library_name.reset_mock()

    webhook_batching._execute_webhook_job(webhook_batching._debounce_key("sonarr"))

    webhook_mocks.jobs.update_job_library_name.assert_called_once_with("batch-job", shown)


def test_webhook_payload_path_in_job_config_for_mapping(webhook_mocks, client):
    """Path extracted from Radarr payload is passed in job config for mapping-aware resolution."""
    from media_preview_generator.web import webhook_batching

    webhook_mocks.values["webhook_enabled"] = True
    payload_path = "/data/Movies/Test Movie (2024)/Test Movie.mkv"
    payload = {
        "eventType": "Download",
        "movie": {
            "title": "Test Movie",
            "folderPath": "/data/Movies/Test Movie (2024)",
        },
        "movieFile": {"path": payload_path},
    }
    resp = client.post("/api/webhooks/radarr", json=payload, headers=_auth_headers())
    assert resp.status_code == 202

    webhook_batching._execute_webhook_job(webhook_batching._debounce_key("radarr"))

    webhook_mocks.start.assert_called_once()
    config_overrides = webhook_mocks.start.call_args.args[1]
    assert os.path.normpath(payload_path) in config_overrides["webhook_paths"]


def test_triggered_history_entry_includes_batch_metadata(webhook_mocks, authed_client):
    """Triggered webhook batch adds history entry with job_id, path_count, and files_preview."""
    from media_preview_generator.web import webhook_batching

    webhook_batching.schedule_webhook_job("sonarr", "Show", "/tv/Show/S01E01.mkv")
    webhook_batching.schedule_webhook_job("sonarr", "Show", "/tv/Show/S01E02.mkv")
    webhook_batching._execute_webhook_job(webhook_batching._debounce_key("sonarr"))

    resp = authed_client.get("/api/webhooks/history", headers=_auth_headers())
    assert resp.status_code == 200
    events = resp.get_json()["events"]
    triggered = [e for e in events if e.get("status") == "triggered"]
    assert len(triggered) >= 1
    evt = triggered[0]
    assert evt.get("job_id") == "batch-job"
    assert evt.get("title") == "Show"  # first batch title used for triggered entry
    assert evt.get("path_count") == 2
    assert evt.get("files_preview") == ["S01E01.mkv", "S01E02.mkv"]


# ---------------------------------------------------------------------------
# Dedup: drop duplicate webhook deliveries for the same (source, path)
# ---------------------------------------------------------------------------


def _seed_dispatch(source: str, server_id: str, path: str, age_s: float = 0) -> tuple:
    """Record a dispatch of ``path`` ``age_s`` seconds ago; returns its dedup key."""
    from datetime import datetime

    from media_preview_generator.web import webhook_batching

    key = (source, server_id, os.path.normpath(path).replace("\\", "/"), "")
    with webhook_batching.pending_lock:
        webhook_batching._recent_dispatches[key] = datetime.now(UTC).timestamp() - age_s
    return key


def test_schedule_webhook_job_dedupes_within_ttl(webhook_mocks, app):
    """A second call with the same (source, path) during the TTL window
    should be dropped without starting a new timer, and should log a
    'deduped' history entry."""
    from media_preview_generator.web import webhook_batching, webhook_history

    _seed_dispatch("sonarr", "", "/tv/Show/S01E01.mkv")

    result = webhook_batching.schedule_webhook_job("sonarr", "Show", "/tv/Show/S01E01.mkv")

    assert result is False
    webhook_mocks.timer.assert_not_called()
    assert webhook_batching._pending_batches.get(webhook_batching._debounce_key("sonarr")) is None
    assert any(e.get("source") == "sonarr" and e.get("status") == "deduped" for e in webhook_history.webhook_history)


def test_schedule_webhook_job_allows_dispatch_after_ttl(webhook_mocks, app):
    """Entries older than _RECENT_DISPATCH_TTL_SECONDS should be pruned
    and no longer block new dispatches."""
    from media_preview_generator.web import webhook_batching

    key = _seed_dispatch("sonarr", "", "/tv/Show/S01E01.mkv", age_s=webhook_batching._RECENT_DISPATCH_TTL_SECONDS + 5)
    stale_ts = webhook_batching._recent_dispatches[key]

    result = webhook_batching.schedule_webhook_job("sonarr", "Show", "/tv/Show/S01E01.mkv")

    assert result is True
    webhook_mocks.timer.assert_called_once()
    # The stale entry was pruned and replaced with one recorded at schedule time.
    assert webhook_batching._recent_dispatches[key] > stale_ts


def test_schedule_webhook_job_dedup_is_per_source(webhook_mocks, app):
    """A recent dispatch for ('plex', path) must not block ('sonarr', path)."""
    from media_preview_generator.web import webhook_batching

    _seed_dispatch("plex", "", "/tv/Show/S01E01.mkv")

    result = webhook_batching.schedule_webhook_job("sonarr", "Show", "/tv/Show/S01E01.mkv")

    assert result is True
    webhook_mocks.timer.assert_called_once()


def test_schedule_webhook_job_per_server_dedup_is_independent(webhook_mocks, app):
    """A dispatch scoped to one server must not block the same path on another server."""
    from media_preview_generator.web import webhook_batching

    _seed_dispatch("sonarr", "p1", "/tv/Show/S01E01.mkv")

    result = webhook_batching.schedule_webhook_job("sonarr", "Show", "/tv/Show/S01E01.mkv", server_id="e1")

    assert result is True
    webhook_mocks.timer.assert_called_once()


def test_schedule_webhook_job_per_server_keeps_separate_batches(webhook_mocks, app):
    """Two server-scoped webhooks for the same source land in separate batches."""
    from media_preview_generator.web import webhook_batching

    webhook_batching.schedule_webhook_job("sonarr", "Show", "/tv/Show/S01E01.mkv", server_id="p1")
    webhook_batching.schedule_webhook_job("sonarr", "Show", "/tv/Show/S01E01.mkv", server_id="e1")

    p1_key = webhook_batching._debounce_key("sonarr", "p1")
    e1_key = webhook_batching._debounce_key("sonarr", "e1")
    assert p1_key != e1_key
    assert webhook_batching._pending_batches[p1_key]["server_id"] == "p1"
    assert webhook_batching._pending_batches[e1_key]["server_id"] == "e1"


def test_duplicate_after_dispatch_is_dropped_end_to_end(webhook_mocks, app):
    """End-to-end: fire a batch, then a second 'retry' webhook for the same
    path. The second call must be dropped (no new timer, no second job)."""
    from media_preview_generator.web import webhook_batching

    webhook_batching.schedule_webhook_job("plex", "Show S01E01", "/tv/Show/S01E01.mkv")
    webhook_batching._execute_webhook_job(webhook_batching._debounce_key("plex"))
    assert webhook_mocks.start.call_count == 1

    webhook_mocks.timer.reset_mock()
    result = webhook_batching.schedule_webhook_job("plex", "Show S01E01", "/tv/Show/S01E01.mkv")
    assert result is False
    webhook_mocks.timer.assert_not_called()
    assert webhook_mocks.start.call_count == 1


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
@patch("media_preview_generator.web.webhooks.resolve_plex_webhook_paths_and_title")
@patch("media_preview_generator.web.webhooks.plex_url_sender", return_value=(None, False))
def test_plex_library_new_schedules_all_paths_regardless_of_return_value(
    mock_sender, mock_resolve_paths, mock_schedule, client
):
    """A ``library.new`` for a show or season resolves to many episodes: every path is handed to
    ``_schedule_webhook_job``, whatever the earlier ones answered."""
    episode_paths = [
        "/tv/Warrant/Season 01/Warrant - S01E01.mkv",
        "/tv/Warrant/Season 01/Warrant - S01E02.mkv",
        "/tv/Warrant/Season 01/Warrant - S01E03.mkv",
    ]
    mock_resolve_paths.return_value = (episode_paths, "Warrant")
    # A duplicate, a queued path, a duplicate: the last is still attempted.
    mock_schedule.side_effect = [False, True, False]

    resp = client.post(
        "/api/webhooks/plex",
        json={"event": "library.new", "Metadata": {"ratingKey": "12345", "type": "show"}},
        headers=_auth_headers(),
    )

    assert resp.status_code == 202
    scheduled = [call.args[2] for call in mock_schedule.call_args_list]
    assert scheduled == episode_paths, f"expected all {len(episode_paths)} episodes attempted, got {scheduled}"


@pytest.mark.parametrize(
    ("source", "file_key", "replaced"),
    [
        ("radarr", "movieFile", [{"path": "/media/old.mkv"}]),
        ("sonarr", "episodeFile", [{"path": "/media/old.mkv"}]),
        ("sportarr", "episodeFile", [{"path": "/media/old.mkv"}]),
        ("radarr", "movieFile", None),
        ("sonarr", "episodeFile", None),
        ("sportarr", "episodeFile", None),
    ],
)
def test_an_upgrade_webhook_passes_the_replaced_files_to_the_job(webhook_mocks, client, source, file_key, replaced):
    """``deletedFiles`` reaches the job so the replaced file's previews are cleaned up."""
    from media_preview_generator.web import webhook_batching

    webhook_mocks.values["webhook_enabled"] = True
    payload = {"eventType": "Download", file_key: {"path": "/media/new.mkv"}}
    if replaced is not None:
        payload["deletedFiles"] = replaced

    resp = client.post(f"/api/webhooks/{source}", json=payload, headers=_auth_headers())
    assert resp.status_code == 202
    webhook_batching._execute_webhook_job(webhook_batching._debounce_key(source))

    overrides = webhook_mocks.start.call_args.args[1]
    assert overrides["webhook_deleted_paths"] == (["/media/old.mkv"] if replaced else [])


# ---------------------------------------------------------------------------
# Page Route Test
# ---------------------------------------------------------------------------


def test_webhooks_page_requires_login(client):
    """GET /webhooks without session → redirect to login."""
    resp = client.get("/webhooks")
    assert resp.status_code == 302
    assert "/login" in resp.headers.get("Location", "")


def test_webhooks_page_redirects_to_automation(authed_client):
    """GET /webhooks with session → 302 redirect to /automation#webhooks."""
    resp = authed_client.get("/webhooks", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/automation#webhooks")


# ---------------------------------------------------------------------------
# create_vendor_webhook_job — direct unit tests for the vendor → Job bridge.
# Covers regenerate flag propagation, hint shape, dedup, and the override
# kwargs that flow into start_job_async.
# ---------------------------------------------------------------------------


@patch("media_preview_generator.jobs.start.start_job_async")
def test_create_vendor_webhook_job_regenerate_propagates_force_generate(mock_start, app):
    """``regenerate=True`` must surface as ``force_generate=True`` in the
    overrides handed to the job runner — that's what flips
    ``Config.regenerate_thumbnails`` which the worker reads when calling
    ``process_canonical_path(regenerate=...)``. The chain
    is ``regenerate → force_generate → regenerate_thumbnails → process_canonical_path``.
    """
    from media_preview_generator.web import webhook_batching

    with app.app_context():
        job_id = webhook_batching.create_vendor_webhook_job(
            source="plex",
            canonical_path="/data/movies/Foo.mkv",
            item_id_by_server={"plex-1": "12345"},
            regenerate=True,
        )
        assert job_id is not None
        assert webhook_batching.fire_pending_batch_now(webhook_batching.find_pending_batch_key_for_job(job_id))

    assert job_id, "job should have been created"
    assert mock_start.call_count == 1
    overrides = mock_start.call_args.args[1]
    # regenerate is the field under test
    assert overrides.get("force_generate") is True, (
        "regenerate=True must produce force_generate=True override (Config.regenerate_thumbnails)"
    )
    # ALSO assert path + hint shape made it through — a regression that
    # propagated force_generate but dropped the path/hint would otherwise pass.
    assert overrides.get("webhook_paths") == ["/data/movies/Foo.mkv"]
    assert overrides.get("webhook_item_id_hints") == {"/data/movies/Foo.mkv": {"plex-1": "12345"}}


@patch("media_preview_generator.jobs.start.start_job_async")
def test_starting_a_waiting_webhook_job_only_drops_its_wait_keys(mock_start, app):
    """Another thread may write a config key (a pause reason) while the job waits; starting it must keep it."""
    from media_preview_generator.web import webhook_batching
    from media_preview_generator.web.jobs import get_job_manager

    with app.app_context():
        job_id = webhook_batching.create_vendor_webhook_job(source="plex", canonical_path="/data/movies/Foo.mkv")
        get_job_manager().merge_job_config(job_id, {"slot_wait_since": "2026-10-04T00:00:00+00:00"})

        webhook_batching._start_ready_webhook_job(job_id)

    started = mock_start.call_args.args[1]
    assert started["slot_wait_since"] == "2026-10-04T00:00:00+00:00"
    assert started["webhook_paths"] == ["/data/movies/Foo.mkv"]
    assert not {"webhook_debounce_pending", "webhook_fire_at", "webhook_delay_mode"} & set(started)


@patch("media_preview_generator.jobs.start.start_job_async")
def test_create_vendor_webhook_job_dedupes_within_ttl(mock_start, app):
    """Same ``(source, server_id, path)`` within TTL → second call returns
    ``None`` and creates no job. Plex repeats ``library.new`` after
    metadata refresh — without dedup we'd spawn 2-4 Jobs per file."""
    from media_preview_generator.web import webhook_batching

    with app.app_context():
        first = webhook_batching.create_vendor_webhook_job(
            source="plex",
            canonical_path="/data/x.mkv",
            item_id_by_server={"plex-1": "k1"},
            server_id="plex-1",
        )
        assert first is not None
        assert webhook_batching.fire_pending_batch_now(webhook_batching.find_pending_batch_key_for_job(first))
        second = webhook_batching.create_vendor_webhook_job(
            source="plex",
            canonical_path="/data/x.mkv",
            item_id_by_server={"plex-1": "k1"},
            server_id="plex-1",
        )

    assert first is not None
    assert second is None, "second call must dedup against the first"
    assert mock_start.call_count == 1, "only the first call creates a job"


@patch("media_preview_generator.jobs.start.start_job_async")
def test_create_vendor_webhook_job_does_NOT_dedup_across_sources(mock_start, app):
    """Plex's ``library.new`` and Sonarr's import webhook for the same
    file are different events — they MUST produce separate Jobs.

    Also asserts SOURCE IDENTITY in each call so a regression that
    silently re-tagged sources (e.g. both stamped as ``plex``) wouldn't
    pass just because the call_count happens to be 2.
    """
    from media_preview_generator.web import webhook_batching

    with app.app_context():
        plex_job = webhook_batching.create_vendor_webhook_job(
            source="plex",
            canonical_path="/data/x.mkv",
            item_id_by_server={"plex-1": "k1"},
            server_id="plex-1",
        )
        assert plex_job is not None
        assert webhook_batching.fire_pending_batch_now(webhook_batching.find_pending_batch_key_for_job(plex_job))
        sonarr_job = webhook_batching.create_vendor_webhook_job(
            source="sonarr",
            canonical_path="/data/x.mkv",
            server_id=None,
        )
        assert sonarr_job is not None
        assert webhook_batching.fire_pending_batch_now(webhook_batching.find_pending_batch_key_for_job(sonarr_job))

    assert plex_job is not None
    assert sonarr_job is not None
    assert plex_job != sonarr_job, "two different sources must produce two different job IDs"
    assert mock_start.call_count == 2

    # Each stored job's config names its source.
    from media_preview_generator.web.jobs import get_job_manager

    jm = get_job_manager()
    plex_row = jm.get_job(plex_job)
    sonarr_row = jm.get_job(sonarr_job)
    assert plex_row.config.get("source") == "plex", f"Plex job mis-tagged: source={plex_row.config.get('source')!r}"
    assert sonarr_row.config.get("source") == "sonarr", (
        f"Sonarr job mis-tagged: source={sonarr_row.config.get('source')!r}"
    )


# ---------------------------------------------------------------------------
# Title fallback: the helper is tested above; these check create_vendor_webhook_job uses it for Job.library_name.
# ---------------------------------------------------------------------------


@patch("media_preview_generator.jobs.start.start_job_async")
def test_create_vendor_webhook_job_uses_clean_title_when_title_omitted(mock_start, app):
    """Without a payload title (the usual Plex/Emby/Jellyfin case) the Job row shows the cleaned basename, as
    Sonarr/Radarr rows do, not the raw filename."""
    from media_preview_generator.web import webhook_batching
    from media_preview_generator.web.jobs import get_job_manager

    with app.app_context():
        job_id = webhook_batching.create_vendor_webhook_job(
            source="plex",
            canonical_path="/data/movies/Margarita (2024) - S02E01 - TBA [AMZN].mkv",
            item_id_by_server={"plex-1": "12345"},
        )
        assert job_id is not None
        job = get_job_manager().get_job(job_id)

    assert job is not None
    assert job.library_name == "Margarita S02E01", (
        f"library_name should be the helper-cleaned title, not the raw basename. got {job.library_name!r}"
    )


@patch("media_preview_generator.jobs.start.start_job_async")
def test_create_vendor_webhook_job_uses_clean_title_for_movie_basename(mock_start, app):
    """Movie filename → "Title (Year)" format. Mirror test for the
    non-episode branch of _clean_title_from_basename so a regression
    that fixed only the SxxEyy path can't slip through silently.
    """
    from media_preview_generator.web import webhook_batching
    from media_preview_generator.web.jobs import get_job_manager

    with app.app_context():
        job_id = webhook_batching.create_vendor_webhook_job(
            source="plex",
            canonical_path="/data/movies/Inception (2010) [imdb-tt1375666].mkv",
            item_id_by_server={"plex-1": "1"},
        )
        job = get_job_manager().get_job(job_id)

    assert job.library_name == "Inception (2010)", (
        f"movie basename should produce 'Title (Year)'; got {job.library_name!r}"
    )


@patch("media_preview_generator.jobs.start.start_job_async")
def test_create_vendor_webhook_job_uses_explicit_title_when_provided(mock_start, app):
    """When the caller DOES pass a title (e.g. Plex webhook had a clean
    Metadata payload), it takes precedence over the basename helper. The
    fallback is only for callers that have no title to give.
    """
    from media_preview_generator.web import webhook_batching
    from media_preview_generator.web.jobs import get_job_manager

    with app.app_context():
        job_id = webhook_batching.create_vendor_webhook_job(
            source="plex",
            canonical_path="/data/movies/raw_filename.mkv",
            title="Pretty Movie Title from Plex Metadata",
            item_id_by_server={"plex-1": "1"},
        )
        job = get_job_manager().get_job(job_id)

    assert job.library_name == "Pretty Movie Title from Plex Metadata", (
        f"explicit title must win over basename fallback; got {job.library_name!r}"
    )


@patch("media_preview_generator.jobs.start.start_job_async")
def test_create_vendor_webhook_job_clean_title_used_when_title_is_empty_string(mock_start, app):
    """Empty string title (NOT None) should still trigger the basename fallback.

    Catches a regression that special-cased only ``title is None`` but
    accidentally passed the empty string through to library_name.
    """
    from media_preview_generator.web import webhook_batching
    from media_preview_generator.web.jobs import get_job_manager

    with app.app_context():
        job_id = webhook_batching.create_vendor_webhook_job(
            source="plex",
            canonical_path="/data/tv/The Show - S01E10 - Pilot.mkv",
            title="",  # empty string, not None
            item_id_by_server={"plex-1": "1"},
        )
        job = get_job_manager().get_job(job_id)

    assert job.library_name == "The Show S01E10", (
        f"empty-string title must fall through to basename helper; got {job.library_name!r}"
    )


@patch("media_preview_generator.jobs.start.start_job_async")
def test_create_vendor_webhook_job_handles_unicode_path(mock_start, app):
    """Unicode in canonical_path must round-trip cleanly through
    the dedup key + Job creation + override serialisation."""
    from media_preview_generator.web import webhook_batching

    unicode_path = "/data/Margarita (2024) [imdb-tt33145195]/Season 02/Margarita - S02E01 — Año Nuevo.mkv"
    with app.app_context():
        job_id = webhook_batching.create_vendor_webhook_job(
            source="plex",
            canonical_path=unicode_path,
            item_id_by_server={"plex-1": "12345"},
        )
        assert job_id is not None
        assert webhook_batching.fire_pending_batch_now(webhook_batching.find_pending_batch_key_for_job(job_id))

    assert job_id, "unicode path must produce a job"
    overrides = mock_start.call_args.args[1]
    assert overrides["webhook_paths"] == [unicode_path]
    assert overrides["webhook_item_id_hints"] == {unicode_path: {"plex-1": "12345"}}


@patch("media_preview_generator.jobs.start.start_job_async")
def test_create_vendor_webhook_job_empty_hint_dict_treated_as_no_hint(mock_start, app):
    """Empty ``item_id_by_server={}`` must NOT add a hints
    override (the orchestrator's hint short-circuit treats absence as
    "no hint" and falls through to library-prefix matching). An empty
    dict in the override would falsy-test as no-op anyway, but the
    explicit absence keeps the Job config clean."""
    from media_preview_generator.web import webhook_batching

    with app.app_context():
        queued_vendor_id = webhook_batching.create_vendor_webhook_job(
            source="plex",
            canonical_path="/data/x.mkv",
            item_id_by_server={},
        )
        assert queued_vendor_id is not None
        assert webhook_batching.fire_pending_batch_now(
            webhook_batching.find_pending_batch_key_for_job(queued_vendor_id)
        )

    overrides = mock_start.call_args.args[1]
    assert "webhook_item_id_hints" not in overrides, "empty hint dict must not produce a hints override"


@patch("media_preview_generator.jobs.start.start_job_async")
def test_create_vendor_webhook_job_filters_falsy_hint_keys(mock_start, app):
    """Hint dict with empty server_id or item_id values must
    be filtered out so the orchestrator's hint short-circuit doesn't
    receive garbage entries."""
    from media_preview_generator.web import webhook_batching

    with app.app_context():
        queued_vendor_id = webhook_batching.create_vendor_webhook_job(
            source="plex",
            canonical_path="/data/x.mkv",
            item_id_by_server={"": "k1", "plex-1": "", "valid-sid": "valid-id"},
        )
        assert queued_vendor_id is not None
        assert webhook_batching.fire_pending_batch_now(
            webhook_batching.find_pending_batch_key_for_job(queued_vendor_id)
        )

    overrides = mock_start.call_args.args[1]
    hints = overrides.get("webhook_item_id_hints")
    assert hints == {"/data/x.mkv": {"valid-sid": "valid-id"}}, (
        "falsy keys/values must be filtered, valid pair retained"
    )


@patch("media_preview_generator.jobs.start.start_job_async")
def test_create_vendor_webhook_job_server_id_filter_pins_publishers(mock_start, app):
    """``/api/webhooks/server/<id>`` callers pass ``server_id_filter`` —
    that becomes ``overrides["server_id"]`` which job_runner translates
    into ``Config.server_id_filter`` so the dispatcher pins publishers."""
    from media_preview_generator.web import webhook_batching

    # Different values for ``server_id`` (the originating server) and ``server_id_filter`` (the publish pin), so the
    # test can tell which one reaches ``overrides["server_id"]``.
    with app.app_context():
        queued_vendor_id = webhook_batching.create_vendor_webhook_job(
            source="jellyfin",
            canonical_path="/data/y.mkv",
            item_id_by_server={"jelly-1": "j1"},
            server_id="other-server",
            server_id_filter="jelly-1",
        )
        assert queued_vendor_id is not None
        assert webhook_batching.fire_pending_batch_now(
            webhook_batching.find_pending_batch_key_for_job(queued_vendor_id)
        )

    overrides = mock_start.call_args.args[1]
    assert overrides.get("server_id") == "jelly-1", (
        "overrides['server_id'] must come from the server_id_filter kwarg, "
        f"not the source server_id; got {overrides.get('server_id')!r}"
    )


# ---------------------------------------------------------------------------
# Payload shapes, content types, auth headers and the saved history
# ---------------------------------------------------------------------------


class TestExtractSonarrFilePathPayloadMatrix:
    """``_extract_sonarr_file_path`` payload shapes:

    1. ``episodeFile.path``                           — standard Sonarr
    2. ``series.path`` + ``episodeFile.relativePath`` — Sonarr fallback
    3. ``filePath`` (root level)                      — Sportarr flat
    4. all of the above missing                       — empty string
    5. precedence: standard wins over flat
    """

    def test_standard_episode_file_path(self):
        from media_preview_generator.web.webhook_arr import _extract_sonarr_file_path

        payload = {"episodeFile": {"path": "/tv/Show/S01E01.mkv"}}
        assert _extract_sonarr_file_path(payload) == "/tv/Show/S01E01.mkv"

    def test_series_path_plus_relative_path(self):
        from media_preview_generator.web.webhook_arr import _extract_sonarr_file_path

        payload = {
            "series": {"path": "/tv/Show"},
            "episodeFile": {"relativePath": "Season 01/S01E01.mkv"},
        }
        # _combine_path normalises and forward-slashes the result.
        assert _extract_sonarr_file_path(payload) == "/tv/Show/Season 01/S01E01.mkv"

    def test_sportarr_flat_file_path(self):
        """Sportarr sends a flat ``filePath``."""
        from media_preview_generator.web.webhook_arr import _extract_sonarr_file_path

        payload = {"filePath": "/sports/Match.mkv", "eventTitle": "Match Day"}
        assert _extract_sonarr_file_path(payload) == "/sports/Match.mkv"

    def test_empty_payload_returns_empty_string(self):
        from media_preview_generator.web.webhook_arr import _extract_sonarr_file_path

        assert _extract_sonarr_file_path({}) == ""

    def test_standard_wins_over_flat_when_both_present(self):
        """Precedence guard: a payload that carries both
        ``episodeFile.path`` AND ``filePath`` must take the nested
        path (the standard Sonarr shape) — otherwise a Sonarr deployment
        that someday adds the Sportarr key would silently switch shapes.
        """
        from media_preview_generator.web.webhook_arr import _extract_sonarr_file_path

        payload = {
            "episodeFile": {"path": "/tv/Real/S01E01.mkv"},
            "filePath": "/sports/Match.mkv",
        }
        assert _extract_sonarr_file_path(payload) == "/tv/Real/S01E01.mkv"


class TestWebhookContentTypeForceParse:
    """Webhook senders often POST JSON with a wrong Content-Type (``text/plain``, form-urlencoded, or none), so the
    body is parsed regardless of it."""

    @patch("media_preview_generator.web.webhooks.schedule_webhook_job")
    def test_radarr_with_wrong_content_type_still_parses_json(self, mock_schedule, client):
        """Radarr POST with Content-Type=text/plain — body is valid JSON.

        force=True bypasses Content-Type check; without it Flask would
        return ``None`` from get_json() and the endpoint 400s.
        """
        body = json.dumps(
            {
                "eventType": "Download",
                "movie": {"title": "Plain Text JSON"},
                "movieFile": {"path": "/movies/PT/PT.mkv"},
            }
        )
        resp = client.post(
            "/api/webhooks/radarr",
            data=body,
            headers={
                "X-Auth-Token": "test-token-12345678",
                # Deliberately wrong: Tdarr and Sportarr can be configured to send this.
                "Content-Type": "text/plain",
            },
        )
        assert resp.status_code == 202, (
            f"Expected 202 with force=True parsing the JSON despite "
            f"text/plain Content-Type; got {resp.status_code}: {resp.get_data(as_text=True)}"
        )
        assert mock_schedule.call_count == 1
        # Pin the actual extracted file path — proves the body really
        # was parsed and routed, not just that the endpoint returned 202
        # for some unrelated reason. _schedule_webhook_job is called
        # with positional (source, title, file_path).
        assert mock_schedule.call_args.args[2] == "/movies/PT/PT.mkv"

    @patch("media_preview_generator.web.webhooks.schedule_webhook_job")
    def test_custom_with_form_urlencoded_content_type(self, mock_schedule, client):
        """Custom POST with form-urlencoded Content-Type — body is JSON."""
        body = json.dumps({"file_path": "/media/Movie.mkv"})
        resp = client.post(
            "/api/webhooks/custom",
            data=body,
            headers={
                "X-Auth-Token": "test-token-12345678",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert resp.status_code == 202
        assert mock_schedule.call_count == 1


@pytest.mark.parametrize("stored", ["hook-secret", "  hook-secret \n"], ids=["clean", "saved-with-spaces"])
@pytest.mark.parametrize("sent", ["hook-secret", " hook-secret "], ids=["sent-clean", "sent-with-spaces"])
@pytest.mark.parametrize("way", ["x-auth-token", "bearer", "basic", "query"])
def test_a_secret_with_stray_space_matches_however_it_is_sent(client, stored, sent, way):
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().set("webhook_secret", stored)
    url, headers = "/api/webhooks/radarr", {}
    if way == "x-auth-token":
        headers = {"X-Auth-Token": sent}
    elif way == "bearer":
        headers = {"Authorization": f"Bearer {sent}"}
    elif way == "basic":
        headers = {"Authorization": "Basic " + base64.b64encode(f"arr:{sent}".encode()).decode()}
    else:
        url += "?" + urlencode({"token": sent})

    response = client.post(url, json={"eventType": "Test"}, headers=headers)

    assert response.status_code == 200


class TestWebhookAuthHeaderPrecedence:
    """``authenticate_webhook`` accepts a request when any token it carries matches: a junk ``Authorization`` header
    (a browser's or a proxy's) must not hide a valid ``X-Auth-Token``, or the reverse."""

    def test_valid_x_auth_token_accepted_when_invalid_bearer_also_present(self, client, app):
        """Both headers present, X-Auth-Token valid, Bearer junk → 200.

        This is the load-bearing matrix cell. A regression that swapped
        the auth back to "Bearer wins, X-Auth-Token only as fallback"
        would 401 this request because the junk Bearer token would be
        the only candidate tested.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        with app.app_context():
            sm = get_settings_manager()
            sm.set("webhook_secret", "the-real-secret")

        resp = client.post(
            "/api/webhooks/radarr",
            json={"eventType": "Test"},
            headers={
                "X-Auth-Token": "the-real-secret",  # valid
                "Authorization": "Bearer browser-leaked-jwt-xxxxxxx",  # junk
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 200, (
            f"X-Auth-Token must win over a junk Authorization Bearer "
            f"shadow header; got {resp.status_code}: {resp.get_data(as_text=True)}"
        )
        assert resp.get_json()["success"] is True

    def test_valid_bearer_accepted_when_invalid_x_auth_token_also_present(self, client, app):
        """Both headers present, Bearer valid, X-Auth-Token junk → 200.

        The inverse cell — the auth contract is "any candidate matches",
        not strict precedence either direction. Without this cell, a
        regression that ignored the Authorization header in favour of
        X-Auth-Token-only would silently break Bearer-style senders.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        with app.app_context():
            sm = get_settings_manager()
            sm.set("webhook_secret", "the-real-secret")

        resp = client.post(
            "/api/webhooks/radarr",
            json={"eventType": "Test"},
            headers={
                "X-Auth-Token": "stale-old-secret",  # junk
                "Authorization": "Bearer the-real-secret",  # valid
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 200, (
            f"A valid Bearer must be accepted when X-Auth-Token is junk; got {resp.status_code}"
        )

    def test_both_headers_invalid_returns_401(self, client, app):
        """Negative cell: both junk → 401.

        Without this, the matrix would accept "any header present at
        all".
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        with app.app_context():
            sm = get_settings_manager()
            sm.set("webhook_secret", "the-real-secret")

        resp = client.post(
            "/api/webhooks/radarr",
            json={"eventType": "Test"},
            headers={
                "X-Auth-Token": "junk-1",
                "Authorization": "Bearer junk-2",
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 401


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("radarr", {"eventType": "Test"}),
        ("custom", {"file_path": "/data/movies/Foo.mkv"}),
        ("server/gone", {"path": "/data/movies/Foo.mkv"}),
    ],
    ids=["test-event", "queued", "unknown-server"],
)
def test_a_history_entry_says_whether_it_was_meant_for_every_server(client, app, path, body):
    from media_preview_generator.web import webhook_history

    client.post(f"/api/webhooks/{path}", json=body, headers=_auth_headers())

    assert {entry["server_id"] for entry in webhook_history.webhook_history} == {
        "gone" if path == "server/gone" else "all"
    }


class TestWebhookHistoryDiskRoundTrip:
    """Webhook history survives a restart: ``add_history_entry`` writes ``$CONFIG_DIR/webhook_history.json`` and
    ``load_history_from_disk`` reads it back in order, capped at ``_HISTORY_MAX``."""

    def test_add_entry_writes_file_and_load_rehydrates_deque(self, tmp_path, monkeypatch):
        from media_preview_generator.web import webhook_history

        # Point the persistence at a fresh tmp config dir for isolation (the path is read per call).
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))

        webhook_history.webhook_history.clear()
        webhook_history.add_history_entry("radarr", "Download", "Movie A", "queued")
        webhook_history.add_history_entry("sonarr", "Download", "Show S01E01", "queued")

        history_file = tmp_path / "webhook_history.json"
        assert history_file.exists(), "add_history_entry must persist to disk"

        on_disk = json.loads(history_file.read_text())
        assert isinstance(on_disk, list)
        assert len(on_disk) == 2
        assert [e["source"] for e in on_disk] == ["radarr", "sonarr"]
        assert [e["title"] for e in on_disk] == ["Movie A", "Show S01E01"]
        assert [e["status"] for e in on_disk] == ["queued", "queued"]
        # ISO-8601 UTC timestamp recorded on each entry — guards against
        # a regression that drops the timestamp field, breaking the UI.
        for entry in on_disk:
            assert "T" in entry["timestamp"] and entry["timestamp"].endswith("+00:00")

        # Now blow away the in-memory deque and rehydrate from disk.
        webhook_history.webhook_history.clear()
        assert len(webhook_history.webhook_history) == 0
        webhook_history.load_history_from_disk()

        rehydrated = list(webhook_history.webhook_history)
        assert len(rehydrated) == 2
        assert [e["source"] for e in rehydrated] == ["radarr", "sonarr"], (
            "Load-from-disk must preserve append order so the UI shows "
            "events in the order they arrived (oldest first in deque, "
            "newest last)."
        )

    def test_load_enforces_history_max_cap(self, tmp_path, monkeypatch):
        """A persisted file with > _HISTORY_MAX entries must be tail-
        truncated on load. Otherwise an ever-growing webhook_history.json
        would slowly leak memory until the deque was overwritten.
        """
        from media_preview_generator.web import webhook_history

        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))

        oversized = [
            {
                "timestamp": "2026-01-01T00:00:00+00:00",
                "source": "radarr",
                "event_type": "Download",
                "title": f"Movie {i}",
                "status": "queued",
            }
            for i in range(webhook_history._HISTORY_MAX + 50)  # 50 over the cap
        ]
        (tmp_path / "webhook_history.json").write_text(json.dumps(oversized))

        webhook_history.webhook_history.clear()
        webhook_history.load_history_from_disk()

        assert len(webhook_history.webhook_history) == webhook_history._HISTORY_MAX, (
            f"Load must cap the deque at {webhook_history._HISTORY_MAX}; got {len(webhook_history.webhook_history)}"
        )
        # Tail-truncation: the LAST _HISTORY_MAX entries must be kept,
        # not the first. Catches a regression that does ``entries[:cap]``
        # and silently loses recent events on every restart.
        kept = list(webhook_history.webhook_history)
        assert kept[0]["title"] == f"Movie {50}", (
            "After truncation, the oldest kept entry must be index 50 (skipping the first 50 over the cap)."
        )
        assert kept[-1]["title"] == f"Movie {webhook_history._HISTORY_MAX + 49}"

    def test_load_silently_no_ops_when_file_missing(self, tmp_path, monkeypatch):
        """Fresh install: no webhook_history.json exists → load must
        not raise and the deque must remain empty."""
        from media_preview_generator.web import webhook_history

        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))

        webhook_history.webhook_history.clear()
        webhook_history.load_history_from_disk()  # must not raise
        assert len(webhook_history.webhook_history) == 0

    @pytest.mark.parametrize(
        ("content", "warns"),
        [(b'[{"source": "rad', True), (b"\xff\xfe\x00", True), (b'{"source": "radarr"}', False)],
        ids=["truncated", "not-utf8", "not-a-list"],
    )
    def test_load_starts_empty_when_the_file_is_unreadable(self, tmp_path, monkeypatch, loguru_caplog, content, warns):
        """The app loads the history while starting, so a damaged file must not stop it."""
        from media_preview_generator.web import webhook_history

        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        (tmp_path / "webhook_history.json").write_bytes(content)

        webhook_history.load_history_from_disk()  # must not raise

        assert len(webhook_history.webhook_history) == 0
        assert ("Couldn't load the saved webhook history" in loguru_caplog.text) is warns


# ---------------------------------------------------------------------------
# Sonarr v4 "Import Complete" event
# ---------------------------------------------------------------------------

_SONARR_SERIES = {
    "id": 412,
    "title": "Accused: Guilty or Innocent?",
    "titleSlug": "accused-guilty-or-innocent",
    "path": "/disk3/TV Shows/Accused Guilty or Innocent (2020) {tvdb-390742}",
    "tvdbId": 390742,
    "tvMazeId": 51004,
    "tmdbId": 112840,
    "imdbId": "tt13453126",
    "type": "standard",
    "year": 2020,
    "genres": ["Crime", "Documentary"],
    "images": [],
    "tags": [],
    "originalLanguage": {"id": 1, "name": "English"},
}
_SONARR_RELEASE = {
    "quality": "WEBDL-1080p",
    "qualityVersion": 1,
    "releaseGroup": "playWEB",
    "releaseTitle": "Accused.Guilty.or.Innocent.S04.1080p.AMZN.WEB-DL.DDP2.0.H.264-playWEB",
    "indexer": "Indexer (Prowlarr)",
    "size": 9876543210,
    "customFormatScore": 0,
    "customFormats": [],
    "indexerFlags": [],
    "releaseType": "seasonPack",
}


def _sonarr_episode(number: int) -> dict:
    return {
        "id": 90000 + number,
        "episodeNumber": number,
        "seasonNumber": 4,
        "title": f"Episode {number}",
        "airDate": "2026-09-01",
        "airDateUtc": "2026-09-01T02:00:00Z",
        "seriesId": 412,
        "tvdbId": 10500000 + number,
    }


def _sonarr_episode_file(number: int) -> dict:
    relative = (
        f"Season 04/Accused Guilty or Innocent (2020) - S04E{number:02d} - Episode {number} "
        "[AMZN][WEBDL-1080p][EAC3 2.0][h264]-playWEB.mkv"
    )
    return {
        "id": 70000 + number,
        "relativePath": relative,
        "path": f"{_SONARR_SERIES['path']}/{relative}",
        "quality": "WEBDL-1080p",
        "qualityVersion": 1,
        "releaseGroup": "playWEB",
        "sceneName": f"Accused.Guilty.or.Innocent.S04E{number:02d}.1080p.AMZN.WEB-DL.DDP2.0.H.264-playWEB",
        "size": 1234567890,
        "dateAdded": "2026-09-23T20:23:05Z",
        "languages": [{"id": 1, "name": "English"}],
        "mediaInfo": {"audioChannels": 2.0, "audioCodec": "EAC3", "height": 1080, "videoCodec": "h264", "width": 1920},
        "sourcePath": f"/downloads/complete/Accused.S04/Accused.S04E{number:02d}.mkv",
    }


def _sonarr_on_import_payload(number: int) -> dict:
    """Sonarr v4's per-file ``Download`` event ("On File Import"), as ``BuildOnDownloadPayload`` shapes it."""
    return {
        "series": dict(_SONARR_SERIES),
        "episodes": [_sonarr_episode(number)],
        "episodeFile": _sonarr_episode_file(number),
        "isUpgrade": False,
        "downloadClient": "qBittorrent",
        "downloadClientType": "qBittorrent",
        "downloadId": "A1B2C3D4E5F6",
        "customFormatInfo": {"customFormats": [], "customFormatScore": 0},
        "release": dict(_SONARR_RELEASE),
        "eventType": "Download",
        "instanceName": "Sonarr",
        "applicationUrl": "",
    }


def _sonarr_import_complete_payload(numbers: list[int]) -> dict:
    """Sonarr v4's "On Import Complete" event, as ``BuildOnImportCompletePayload`` shapes it: the same ``Download``
    event type, every file under ``episodeFiles[]``, no ``episodeFile``."""
    return {
        "series": dict(_SONARR_SERIES),
        "episodes": [_sonarr_episode(n) for n in numbers],
        "episodeFiles": [_sonarr_episode_file(n) for n in numbers],
        "release": dict(_SONARR_RELEASE),
        "downloadClient": "qBittorrent",
        "downloadClientType": "qBittorrent",
        "downloadId": "A1B2C3D4E5F6",
        "sourcePath": "/downloads/complete/Accused.S04",
        "destinationPath": f"{_SONARR_SERIES['path']}/Season 04",
        "isUpgrade": False,
        "eventType": "Download",
        "instanceName": "Sonarr",
        "applicationUrl": "",
    }


@pytest.fixture()
def _no_timer_threads():
    """Real batching, without the debounce Timer thread or the early scan-nudge thread."""
    with (
        patch("threading.Timer", return_value=MagicMock()),
        patch("media_preview_generator.web.webhook_batching._kick_early_scan"),
    ):
        yield


@pytest.mark.usefixtures("_no_timer_threads")
class TestSonarrImportComplete:
    """Sonarr v4 sends a per-file event for each imported file, then one "Import Complete" event listing them all
    under ``episodeFiles[]``. That second event is not a payload with no file path."""

    @staticmethod
    def _batch_paths(source: str = "sonarr", server_id: str | None = None) -> set[str]:
        from media_preview_generator.web import webhook_batching

        batch = webhook_batching._pending_batches.get(webhook_batching._debounce_key(source, server_id)) or {}
        return set(batch.get("file_paths") or set())

    @staticmethod
    def _statuses() -> list[str]:
        from media_preview_generator.web import webhook_history

        return [entry["status"] for entry in webhook_history.webhook_history]

    def test_import_complete_is_dropped_quietly_when_its_files_were_already_queued(self, client):
        with patch("media_preview_generator.web.webhooks.logger") as mock_logger:
            for number in (6, 7):
                resp = client.post(
                    "/api/webhooks/sonarr", json=_sonarr_on_import_payload(number), headers=_auth_headers()
                )
                assert resp.status_code == 202
            resp = client.post(
                "/api/webhooks/sonarr", json=_sonarr_import_complete_payload([6, 7]), headers=_auth_headers()
            )

        assert resp.status_code == 200
        assert "already has a job" in resp.get_json()["message"]
        assert self._batch_paths() == {_sonarr_episode_file(6)["path"], _sonarr_episode_file(7)["path"]}
        assert self._statuses() == ["queued", "queued"], "the summary event must add no history row"
        warnings = " | ".join(str(call) for call in mock_logger.warning.call_args_list)
        assert "didn't carry a file path" not in warnings
        assert any("import-complete" in str(call) for call in mock_logger.debug.call_args_list)

    def test_import_complete_queues_its_files_when_no_per_file_event_did(self, client):
        """Only "On Import Complete" enabled in Sonarr: its ``episodeFiles[]`` are the only paths we get."""
        resp = client.post(
            "/api/webhooks/sonarr", json=_sonarr_import_complete_payload([1, 2, 3]), headers=_auth_headers()
        )

        assert resp.status_code == 202
        assert "3 file(s)" in resp.get_json()["message"]
        assert self._batch_paths() == {_sonarr_episode_file(n)["path"] for n in (1, 2, 3)}
        assert self._statuses() == ["queued"]

    def test_import_complete_queues_only_the_files_no_per_file_event_queued(self, client):
        client.post("/api/webhooks/sonarr", json=_sonarr_on_import_payload(1), headers=_auth_headers())

        with patch("media_preview_generator.web.webhooks.schedule_webhook_job", return_value=True) as mock_schedule:
            resp = client.post(
                "/api/webhooks/sonarr", json=_sonarr_import_complete_payload([1, 2]), headers=_auth_headers()
            )

        assert resp.status_code == 202
        mock_schedule.assert_called_once_with(
            "sonarr",
            "Accused: Guilty or Innocent? S04E01, S04E02",
            _sonarr_episode_file(2)["path"],
            file_id=str(_sonarr_episode_file(2)["id"]),
        )

    def test_import_complete_forwards_the_server_pin(self, client):
        with patch("media_preview_generator.web.webhooks.schedule_webhook_job", return_value=True) as mock_schedule:
            client.post(
                "/api/webhooks/sonarr?server_id=plex-b",
                json=_sonarr_import_complete_payload([2]),
                headers=_auth_headers(),
            )

        assert mock_schedule.call_args.kwargs == {
            "server_id": "plex-b",
            "file_id": str(_sonarr_episode_file(2)["id"]),
        }

    @staticmethod
    def _age_webhook_memory(seconds: float) -> None:
        """Move every dedup and per-file-event timestamp ``seconds`` into the past, and let the batch fire."""
        from media_preview_generator.web import webhook_batching

        with webhook_batching.pending_lock:
            for key in list(webhook_batching._recent_dispatches):
                webhook_batching._recent_dispatches[key] -= seconds
            for key in list(webhook_batching._import_file_events):
                webhook_batching._import_file_events[key] -= seconds
            webhook_batching._pending_batches.clear()

    def test_a_slow_import_isnt_queued_again_when_import_complete_comes_after_the_dedup_window(self, client):
        """Per-file events 5 minutes apart, Import Complete at +15 minutes: the first file's 10-minute dedup entry has
        expired by then, and it must still not be queued a second time."""
        client.post("/api/webhooks/sonarr", json=_sonarr_on_import_payload(1), headers=_auth_headers())
        self._age_webhook_memory(5 * 60)
        client.post("/api/webhooks/sonarr", json=_sonarr_on_import_payload(2), headers=_auth_headers())
        self._age_webhook_memory(10 * 60)

        resp = client.post(
            "/api/webhooks/sonarr", json=_sonarr_import_complete_payload([1, 2]), headers=_auth_headers()
        )

        assert resp.status_code == 200, resp.get_json()
        assert "already has a job" in resp.get_json()["message"]
        assert self._batch_paths() == set()

    @pytest.mark.parametrize(
        ("download_id", "age_s"),
        [("OTHER-DOWNLOAD", 15 * 60), (None, 15 * 60), ("A1B2C3D4E5F6", 7 * 3600)],
        ids=["another-download", "no-download-id", "reported-hours-ago"],
    )
    def test_import_complete_queues_files_no_per_file_event_of_its_download_reported_recently(
        self, client, download_id, age_s
    ):
        client.post("/api/webhooks/sonarr", json=_sonarr_on_import_payload(1), headers=_auth_headers())
        self._age_webhook_memory(age_s)
        summary = _sonarr_import_complete_payload([1])
        summary["downloadId"] = download_id

        resp = client.post("/api/webhooks/sonarr", json=summary, headers=_auth_headers())

        assert resp.status_code == 202
        assert self._batch_paths() == {_sonarr_episode_file(1)["path"]}

    def test_import_complete_sends_one_early_scan_per_folder(self, client):
        payload = _sonarr_import_complete_payload([1, 2, 3])
        season5 = _sonarr_episode_file(4)
        season5["path"] = season5["path"].replace("Season 04/", "Season 05/").replace("S04E04", "S05E01")
        payload["episodeFiles"].append(season5)
        from media_preview_generator.web import webhook_batching

        with patch.object(webhook_batching, "_kick_early_scan") as kick:
            resp = client.post("/api/webhooks/sonarr?server_id=plex-a", json=payload, headers=_auth_headers())

        assert resp.status_code == 202
        job_id = webhook_batching._pending_batches[webhook_batching._debounce_key("sonarr", "plex-a")]["job_id"]
        # One call, so one thread, with a path per folder. "plex-a" isn't configured: refresh whoever owns them.
        assert [c.args for c in kick.call_args_list] == [
            (_sonarr_episode_file(1)["path"], None, job_id, season5["path"])
        ]

    def test_already_queued_check_is_per_server(self, client):
        """A per-file event pinned to one server doesn't cover the same file sent for another server."""
        client.post("/api/webhooks/sonarr?server_id=plex-a", json=_sonarr_on_import_payload(5), headers=_auth_headers())

        resp = client.post(
            "/api/webhooks/sonarr?server_id=plex-b",
            json=_sonarr_import_complete_payload([5]),
            headers=_auth_headers(),
        )

        assert resp.status_code == 202
        assert self._batch_paths(server_id="plex-b") == {_sonarr_episode_file(5)["path"]}

    def test_import_complete_uses_series_path_plus_relative_path_when_path_is_missing(self, client):
        payload = _sonarr_import_complete_payload([4])
        del payload["episodeFiles"][0]["path"]

        resp = client.post("/api/webhooks/sonarr", json=payload, headers=_auth_headers())

        assert resp.status_code == 202
        assert self._batch_paths() == {_sonarr_episode_file(4)["path"]}

    def test_import_complete_paths_are_normalised_like_a_per_file_event(self, client):
        payload = _sonarr_import_complete_payload([3])
        payload["episodeFiles"][0]["path"] = "/disk3/TV Shows/./Accused//Season 04/../Season 04/E03.mkv"

        client.post("/api/webhooks/sonarr", json=payload, headers=_auth_headers())

        assert self._batch_paths() == {"/disk3/TV Shows/Accused/Season 04/E03.mkv"}

    @pytest.mark.parametrize(
        "episode_files",
        [[], ["not-a-dict", 42, None], [{"id": 1}], [{"path": "   ", "relativePath": ""}], "not-a-list"],
    )
    def test_payload_without_any_usable_path_still_warns(self, client, episode_files):
        payload = _sonarr_import_complete_payload([1])
        payload["episodeFiles"] = episode_files
        with patch("media_preview_generator.web.webhooks.logger.warning") as mock_warning:
            resp = client.post("/api/webhooks/sonarr", json=payload, headers=_auth_headers())

        assert resp.status_code == 200
        assert "no file path" in resp.get_json()["message"].lower()
        assert "didn't carry a file path" in " | ".join(str(call) for call in mock_warning.call_args_list)
        assert self._statuses() == ["ignored_no_path"]


class TestWebhookBatchMaxWait:
    """Each webhook restarts a batch's delay; a batch still runs at most ``_WEBHOOK_BATCH_MAX_WAIT_SECONDS`` after its
    first webhook (342 Sonarr imports 10 s apart held one batch for 55 minutes)."""

    @pytest.fixture()
    def timers(self, app):
        import threading

        import media_preview_generator.web.webhooks as wh
        from media_preview_generator.web import webhook_batching

        wh.get_settings_manager().set("webhook_delay", 120)
        created: list[float] = []

        def _timer(delay, target, args=None, kwargs=None):
            created.append(delay)
            return MagicMock()

        with (
            patch.object(threading, "Timer", side_effect=_timer),
            patch.object(webhook_batching, "_kick_early_scan"),
            patch.object(webhook_batching, "resolve_webhook_server_context", return_value=(None, None, None)),
        ):
            yield created

    @staticmethod
    def _age_batch(seconds: float) -> dict:
        """Pretend the pending sonarr batch opened ``seconds`` ago."""
        from media_preview_generator.web import webhook_batching

        batch = webhook_batching._pending_batches[webhook_batching._debounce_key("sonarr")]
        batch["opened_at"] -= seconds
        return batch

    @staticmethod
    def _job_config(batch: dict) -> dict:
        from media_preview_generator.web.jobs import get_job_manager

        return get_job_manager().get_job(batch["job_id"]).config

    def test_webhook_merging_early_restarts_the_full_delay(self, timers):
        from media_preview_generator.web import webhook_batching

        webhook_batching.schedule_webhook_job("sonarr", "Show S01E01", "/tv/Show/S01E01.mkv")
        self._age_batch(30)
        webhook_batching.schedule_webhook_job("sonarr", "Show S01E02", "/tv/Show/S01E02.mkv")

        assert timers == [120, 120]

    def test_webhook_near_the_cap_only_waits_until_the_cap(self, timers):
        from media_preview_generator.web import webhook_batching
        from media_preview_generator.web.jobs import get_job_manager

        webhook_batching.schedule_webhook_job("sonarr", "Show S01E01", "/tv/Show/S01E01.mkv")
        batch = self._age_batch(webhook_batching._WEBHOOK_BATCH_MAX_WAIT_SECONDS - 50)
        webhook_batching.schedule_webhook_job("sonarr", "Show S01E02", "/tv/Show/S01E02.mkv")

        assert timers[0] == 120
        assert timers[1] == pytest.approx(50, abs=1)
        cap = batch["opened_at"] + webhook_batching._WEBHOOK_BATCH_MAX_WAIT_SECONDS
        assert batch["fire_at"] == pytest.approx(cap, abs=1)
        from datetime import datetime

        stored_fire_at = datetime.fromisoformat(self._job_config(batch)["webhook_fire_at"]).timestamp()
        assert stored_fire_at == pytest.approx(cap, abs=1), "the row's countdown must show the capped time"
        logs = " ".join(get_job_manager().get_logs(batch["job_id"]))
        assert "waits at most 10 minutes from its first webhook" in logs

    def test_webhook_after_the_cap_fires_the_batch_at_once(self, timers):
        """The Timer at the cap may not have run yet when the next webhook arrives; the batch must not wait again."""
        from media_preview_generator.web import webhook_batching

        webhook_batching.schedule_webhook_job("sonarr", "Show S01E01", "/tv/Show/S01E01.mkv")
        self._age_batch(webhook_batching._WEBHOOK_BATCH_MAX_WAIT_SECONDS + 5)
        webhook_batching.schedule_webhook_job("sonarr", "Show S01E02", "/tv/Show/S01E02.mkv")

        assert timers[1] == 0

    def test_webhook_after_the_batch_fired_starts_a_new_batch(self, timers):
        from media_preview_generator.web import webhook_batching

        webhook_batching.schedule_webhook_job("sonarr", "Show S01E01", "/tv/Show/S01E01.mkv")
        first = self._age_batch(webhook_batching._WEBHOOK_BATCH_MAX_WAIT_SECONDS)
        with patch("media_preview_generator.jobs.start.start_job_async") as mock_start:
            webhook_batching._execute_webhook_job(webhook_batching._debounce_key("sonarr"))
        webhook_batching.schedule_webhook_job("sonarr", "Show S01E02", "/tv/Show/S01E02.mkv")

        assert mock_start.call_args.args[1]["webhook_paths"] == ["/tv/Show/S01E01.mkv"]
        second = webhook_batching._pending_batches[webhook_batching._debounce_key("sonarr")]
        assert second["job_id"] != first["job_id"]
        assert second["file_paths"] == {"/tv/Show/S01E02.mkv"}
        assert timers == [120, 120]


class TestUntrustedInputHandling:
    """Receivers answer hostile input with 401/400, never a 500."""

    @pytest.mark.parametrize("header", ["X-Auth-Token", "Authorization"])
    def test_non_ascii_token_gets_401_not_500(self, client, app, header):
        from media_preview_generator.web.settings_manager import get_settings_manager

        with app.app_context():
            get_settings_manager().set("webhook_secret", "the-real-secret")
        value = "café-token" if header == "X-Auth-Token" else "Bearer café-token"

        resp = client.post("/api/webhooks/radarr", json={"eventType": "Test"}, headers={header: value})

        assert resp.status_code == 401

    def test_non_ascii_query_token_gets_401_not_500(self, client, app):
        from media_preview_generator.web.settings_manager import get_settings_manager

        with app.app_context():
            get_settings_manager().set("webhook_secret", "the-real-secret")

        resp = client.post("/api/webhooks/radarr?token=%C3%A9", json={"eventType": "Test"})

        assert resp.status_code == 401

    @pytest.mark.parametrize("path", ["radarr", "sonarr", "sportarr", "custom"])
    @pytest.mark.parametrize("body", [[1], "text", 5])
    def test_non_object_json_body_gets_400(self, client, path, body):
        resp = client.post(f"/api/webhooks/{path}", json=body, headers=_auth_headers())

        assert resp.status_code == 400
        assert resp.get_json()["success"] is False

    @pytest.mark.parametrize(
        "make",
        [
            lambda wh: wh.schedule_webhook_job("sonarr", "Show S01E01", "/tv/Show/S01E01.mkv"),
            lambda wh: wh.create_vendor_webhook_job(source="plex", canonical_path="/tv/Show/S01E01.mkv"),
        ],
        ids=["dedicated-url", "vendor"],
    )
    def test_failed_job_creation_does_not_block_the_senders_retry(self, app, make):
        import threading

        import media_preview_generator.web.webhooks as wh
        from media_preview_generator.web import webhook_batching

        with patch.object(webhook_batching, "get_job_manager") as get_jm, patch.object(threading, "Timer"):
            get_jm.return_value.create_job.side_effect = RuntimeError("db down")
            with pytest.raises(RuntimeError):
                make(wh)

            assert webhook_batching._recent_dispatches == {}
            assert not webhook_batching._pending_batches

            get_jm.return_value.create_job.side_effect = None
            get_jm.return_value.create_job.return_value.id = "retried"
            assert make(wh)
            assert get_jm.return_value.create_job.call_count == 2

    def test_failure_resolving_server_context_does_not_block_the_senders_retry(self, app):
        from media_preview_generator.web import webhook_batching

        with patch.object(webhook_batching, "resolve_webhook_server_context", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError):
                webhook_batching.schedule_webhook_job("sonarr", "Show S01E01", "/tv/Show/S01E01.mkv")

        assert webhook_batching._recent_dispatches == {}

    def test_duplicate_download_is_reported_as_duplicate_not_missing_path(self, client):
        import media_preview_generator.web.webhooks as wh
        from media_preview_generator.web import webhook_history

        payload = {"eventType": "Download", "movie": {"title": "Film"}, "movieFile": {"path": "/movies/Film.mkv"}}
        with patch.object(wh, "schedule_webhook_job", return_value=False):
            resp = client.post("/api/webhooks/radarr", json=payload, headers=_auth_headers())

        assert resp.status_code == 200
        assert "already started one" in resp.get_json()["message"]
        assert not any(e["status"] == "ignored_no_path" for e in webhook_history.webhook_history)

    def test_payload_without_path_is_reported_as_missing_path(self, client):
        from media_preview_generator.web import webhook_history

        resp = client.post(
            "/api/webhooks/radarr",
            json={"eventType": "Download", "movie": {"title": "Film"}},
            headers=_auth_headers(),
        )

        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        assert "no file path" in resp.get_json()["message"]
        assert any(e["status"] == "ignored_no_path" for e in webhook_history.webhook_history)


@patch("threading.Timer")
@patch("media_preview_generator.jobs.start.start_job_async")
def test_batch_timer_does_not_dispatch_while_shutting_down(mock_start_job, mock_timer_cls, app):
    """A stop in progress dispatches nothing: the job stays PENDING and the next start revives it."""
    from media_preview_generator.web import webhook_batching
    from media_preview_generator.web.job_models import JobStatus
    from media_preview_generator.web.jobs import get_job_manager

    mock_timer_cls.return_value = MagicMock(daemon=True)
    webhook_batching.schedule_webhook_job("radarr", "Movie A", "/movies/A.mkv")
    key = webhook_batching._debounce_key("radarr")
    job_id = webhook_batching._pending_batches[key]["job_id"]

    with patch.object(webhook_batching, "is_shutting_down", return_value=True):
        webhook_batching._execute_webhook_job(key)

    mock_start_job.assert_not_called()
    assert get_job_manager().get_job(job_id).status is JobStatus.PENDING
    assert key in webhook_batching._pending_batches
