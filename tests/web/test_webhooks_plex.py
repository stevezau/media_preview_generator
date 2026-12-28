"""Tests for the Plex native webhook endpoint (/api/webhooks/plex).

Verifies multipart payload parsing, library.new event filtering,
ratingKey -> file path resolution (both inline Media.Part.file and
fallback via Plex API), and the synthetic test.ping event.
"""

import io
import json
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from plexapi.exceptions import NotFound

pytest_plugins = ["tests.helpers.webhook_fixtures"]
pytestmark = pytest.mark.usefixtures("clean_webhook_state", "no_early_scan")

SHARED_FLASK_APP = True
MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}
MODULE_APP_SETTINGS = {"setup_complete": True, "webhook_enabled": True}
MODULE_APP_AUTH_TOKEN = "test-token-12345678"
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


@pytest.fixture()
def app(shared_flask_app):
    return shared_flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


_PLEX = {"id": "plex-a", "type": "plex", "name": "Plex A", "enabled": True, "url": "http://plex-a:32400",
         "auth": {"token": "tok-a"}}  # fmt: skip


def _seed_plex(*entries):
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().set("media_servers", list(entries or [_PLEX]))


@contextmanager
def _plex_answering(item=None, **connect):
    """The plexapi boundary: ``fetchItem`` answers ``item``; ``connect`` overrides how the connection behaves."""
    fake_plex = MagicMock()
    fake_plex.fetchItem.return_value = item
    with (
        patch("media_preview_generator.servers.plex_client.plex_server", **(connect or {"return_value": fake_plex})),
        patch(
            "media_preview_generator.servers.plex_client.retry_plex_call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)
        ),
    ):
        yield fake_plex


def _multipart_post(client, payload_dict):
    """POST a Plex-style multipart/form-data request to /api/webhooks/plex."""
    return client.post(
        "/api/webhooks/plex",
        data={"payload": (io.BytesIO(json.dumps(payload_dict).encode()), "payload.json")},
        content_type="multipart/form-data",
        headers={"X-Auth-Token": "test-token-12345678"},
    )


@patch("media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key")
@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_plex_webhook_extracts_paths_from_inline_media_part(mock_schedule, mock_resolve, client):
    """library.new with inline Media.Part.file paths should not require Plex API lookup."""
    mock_schedule.return_value = True
    payload = {
        "event": "library.new",
        "Metadata": {
            "ratingKey": "12345",
            "title": "Inline Movie",
            "type": "movie",
            "Media": [{"Part": [{"file": "/data/movies/Inline Movie/Inline Movie.mkv"}]}],
        },
    }

    resp = _multipart_post(client, payload)
    assert resp.status_code == 202
    assert mock_schedule.called
    args = mock_schedule.call_args[0]
    assert args[0] == "plex"
    assert args[1] == "Inline Movie"
    assert args[2] == "/data/movies/Inline Movie/Inline Movie.mkv"
    mock_resolve.assert_not_called()


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_plex_webhook_falls_back_to_plex_api_lookup(mock_schedule, client):
    """End-to-end: when Media.Part.file is missing, the webhook ROUTE must
    drive ``resolve_plex_files_from_rating_key`` which in turn must hit
    Plex via ``plex.fetchItem`` and walk media/parts. We mock at the
    plexapi boundary (``plex_server`` + ``fetchItem``) NOT at the resolver,
    so a regression like "route stops calling the resolver" or "resolver
    forgets to walk parts" fails loudly. Mocking ``resolve_plex_files_from_rating_key``
    directly was the pattern that hid bugs in the route → resolver coupling.
    """
    mock_schedule.return_value = True

    # Plex item has the file path on its first MediaPart (typical episode).
    fake_part = MagicMock(file="/data/tv/Show/S01E01.mkv")
    fake_item = MagicMock(
        media=[MagicMock(parts=[fake_part])],
        type="episode",
        title="Pilot",
        grandparentTitle="Show",
        parentIndex=1,
        index=1,
    )
    _seed_plex()

    payload = {
        "event": "library.new",
        "Metadata": {
            "ratingKey": "98765",
            "title": "Show S01E01",
            "type": "episode",
        },
    }

    with _plex_answering(fake_item) as fake_plex:
        resp = _multipart_post(client, payload)

    assert resp.status_code == 202
    # The route called fetchItem(98765) — NOT a stub of the resolver.
    fake_plex.fetchItem.assert_called_once_with(98765)
    assert mock_schedule.called
    assert mock_schedule.call_args[0][2] == "/data/tv/Show/S01E01.mkv"


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_plex_webhook_ignores_non_library_new_events(mock_schedule, client):
    """media.play and friends should be acknowledged but not processed."""
    payload = {"event": "media.play", "Metadata": {"ratingKey": "1"}}
    resp = _multipart_post(client, payload)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert "Ignored" in body["message"]
    mock_schedule.assert_not_called()


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_plex_webhook_test_ping_records_history(mock_schedule, client):
    """The synthetic test.ping event should respond OK without scheduling work."""
    resp = _multipart_post(client, {"event": "test.ping"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    mock_schedule.assert_not_called()

    from media_preview_generator.web import webhook_history

    assert [(e["source"], e["status"], e["server_id"]) for e in webhook_history.webhook_history] == [
        ("plex", "test", "all")
    ]


def test_plex_webhook_missing_rating_key_returns_400(client):
    """library.new without Metadata.ratingKey should return 400."""
    payload = {"event": "library.new", "Metadata": {"title": "Orphan"}}
    resp = _multipart_post(client, payload)
    assert resp.status_code == 400
    body = resp.get_json()
    assert "ratingKey" in body["error"]


def test_plex_webhook_disabled_when_master_off(client, app):
    """When the master webhook_enabled switch is False, library.new is ignored.

    There is no per-source plex_webhook_enabled gate — Plex Direct is
    "enabled" implicitly by the per-server registration. Pausing all webhooks
    is now a single global toggle.
    """
    from media_preview_generator.web.settings_manager import get_settings_manager

    sm = get_settings_manager()
    sm.set("webhook_enabled", False)
    try:
        payload = {
            "event": "library.new",
            "Metadata": {"ratingKey": "1", "title": "Should be ignored"},
        }
        resp = _multipart_post(client, payload)
        assert resp.status_code == 200
        body = resp.get_json()
        assert "disabled" in body["message"].lower()
    finally:
        sm.set("webhook_enabled", True)


def test_plex_webhook_requires_auth(client):
    """Missing auth token returns 401."""
    resp = client.post(
        "/api/webhooks/plex",
        data={"payload": (io.BytesIO(b"{}"), "p.json")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 401


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_plex_webhook_accepts_query_token(mock_schedule, client):
    """Plex's webhook UI has no header field — auth must work via ?token= query param."""
    mock_schedule.return_value = True
    payload = {
        "event": "library.new",
        "Metadata": {
            "ratingKey": "1",
            "title": "Query token test",
            "Media": [{"Part": [{"file": "/data/movies/Q.mkv"}]}],
        },
    }
    resp = client.post(
        "/api/webhooks/plex?token=test-token-12345678",
        data={
            "payload": (io.BytesIO(json.dumps(payload).encode()), "payload.json"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 202
    # Inspect the dispatch args — bare ``.called`` would let a regression
    # that schedules a job with empty/wrong values silently pass.
    assert mock_schedule.called
    args = mock_schedule.call_args[0]
    assert args[0] == "plex"
    assert args[1] == "Query token test"
    assert args[2] == "/data/movies/Q.mkv"


def test_plex_webhook_rejects_invalid_query_token(client):
    """A bad ?token= still returns 401."""
    resp = client.post(
        "/api/webhooks/plex?token=wrong",
        data={"payload": (io.BytesIO(b"{}"), "p.json")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 401


@pytest.mark.parametrize(
    ("route", "body", "key", "expected"),
    [
        ("plex", "not-json", "error", "invalid JSON in payload"),
        ("plex", "[1]", "error", "payload must be a JSON object"),
        ("incoming", "not-json", "reason", "Plex payload was not valid JSON"),
        ("incoming", "[1]", "reason", "request body was neither multipart nor JSON"),
    ],
)
def test_plex_webhook_invalid_payload_returns_400(client, route, body, key, expected):
    """A ``payload`` form field that isn't a JSON object is refused, not a server error."""
    resp = client.post(
        f"/api/webhooks/{route}",
        data={"payload": body},
        content_type="multipart/form-data",
        headers={"X-Auth-Token": "test-token-12345678"},
    )

    assert resp.status_code == 400
    assert expected in resp.get_json()[key]


def test_plex_webhook_invalid_json_in_a_file_part_returns_400(client):
    resp = client.post(
        "/api/webhooks/plex",
        data={"payload": (io.BytesIO(b"not-json"), "p.json")},
        content_type="multipart/form-data",
        headers={"X-Auth-Token": "test-token-12345678"},
    )
    assert resp.status_code == 400


@patch("media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key")
def test_plex_webhook_no_paths_resolved_returns_200_ignored(mock_resolve, client):
    """When neither inline paths nor Plex lookup yield anything, respond 200 (don't make Plex retry)."""
    mock_resolve.return_value = ([], None)
    payload = {
        "event": "library.new",
        "Metadata": {"ratingKey": "555", "title": "No paths"},
    }
    resp = _multipart_post(client, payload)
    assert resp.status_code == 200
    body = resp.get_json()
    # Pin the exact production response shape: success=True (so Plex doesn't
    # retry) AND a precise "No file paths found" message that includes the
    # title and ratingKey for operator diagnosis. The previous OR clause
    # passed for any success=True body and would have hidden a regression
    # where the message changed to e.g. "queued" or "ignored".
    assert body["success"] is True, f"PMS must not retry; got body={body!r}"
    assert body["message"] == "No file paths found for 'No paths' (ratingKey=555)", (
        f"unexpected no-paths message: {body['message']!r}"
    )


def _episode(number, *files):
    return MagicMock(
        type="episode",
        ratingKey=number,
        media=[MagicMock(parts=[MagicMock(file=file)]) for file in files],
    )


@pytest.mark.parametrize(
    ("answer", "warning"),
    [
        ({"side_effect": ConnectionError("refused")}, "couldn't ask Plex A about item ratingKey=1"),
        ({"side_effect": NotFound("(404) not_found")}, "Plex A doesn't know item ratingKey=1"),
    ],
    ids=["unreachable", "unknown-item"],
)
def test_a_lookup_that_fails_says_which_way_it_failed(app, loguru_caplog, answer, warning):
    from media_preview_generator.web.webhook_plex import resolve_plex_files_from_rating_key

    _seed_plex()

    with _plex_answering(**answer):
        assert resolve_plex_files_from_rating_key("1") == ([], None)

    assert any(warning in r.message and r.levelname == "WARNING" for r in loguru_caplog.records)


def testresolve_plex_files_from_rating_key_without_a_plex_server(app):
    from media_preview_generator.web.settings_manager import get_settings_manager
    from media_preview_generator.web.webhook_plex import resolve_plex_files_from_rating_key

    get_settings_manager().set("media_servers", [])
    with patch("media_preview_generator.servers.plex_client.plex_server") as connect:
        assert resolve_plex_files_from_rating_key("1") == ([], None)
    connect.assert_not_called()


def test_a_lookup_returns_every_part_and_the_title(app):
    from media_preview_generator.web.webhook_plex import resolve_plex_files_from_rating_key

    movie = MagicMock(type="movie", title="Movie A", year=2023)
    movie.media = [MagicMock(parts=[MagicMock(file="/data/movies/A/A.mkv"), MagicMock(file="/data/movies/A/B.mkv")])]
    _seed_plex()

    with _plex_answering(movie):
        files, display_title = resolve_plex_files_from_rating_key("777")

    assert [path for _rating_key, path in files] == ["/data/movies/A/A.mkv", "/data/movies/A/B.mkv"]
    assert display_title == "Movie A (2023)"


@pytest.mark.parametrize("item_type", ["show", "season"])
def test_a_lookup_of_a_show_or_season_returns_its_episodes_files(app, item_type):
    """GitHub #227: library.new for a whole series or season names an item with no file of its own."""
    from media_preview_generator.web.webhook_plex import resolve_plex_files_from_rating_key

    parent = MagicMock(media=[], type=item_type, title="Show")
    parent.episodes.return_value = [_episode(101, "/data/tv/1.mkv"), _episode(102, "/data/tv/2.mkv")]
    _seed_plex()

    with _plex_answering(parent):
        files, _title = resolve_plex_files_from_rating_key("99")

    assert files == [("101", "/data/tv/1.mkv"), ("102", "/data/tv/2.mkv")]


def test_an_episode_listing_that_fails_is_a_warning(app, loguru_caplog):
    from media_preview_generator.web.webhook_plex import resolve_plex_files_from_rating_key

    show = MagicMock(media=[], type="show", title="Show")
    show.episodes.side_effect = ConnectionError("reset")
    _seed_plex()

    with _plex_answering(show):
        assert resolve_plex_files_from_rating_key("99")[0] == []

    assert any("Couldn't list the episodes of 'Show'" in r.message for r in loguru_caplog.records)


@patch("media_preview_generator.web.webhooks.schedule_webhook_job", return_value=True)
def test_plex_webhook_for_a_whole_show_schedules_every_episode(mock_schedule, client):
    show = MagicMock(media=[], type="show", title="Show")
    show.episodes.return_value = [_episode(101, "/data/tv/1.mkv"), _episode(102, "/data/tv/2.mkv")]
    _seed_plex()

    with _plex_answering(show):
        resp = _multipart_post(client, {"event": "library.new", "Metadata": {"ratingKey": "99", "type": "show"}})

    assert resp.status_code == 202
    assert [c.args[2] for c in mock_schedule.call_args_list] == ["/data/tv/1.mkv", "/data/tv/2.mkv"]


@pytest.mark.parametrize(("count", "names"), [(1, "1.mkv"), (2, "1.mkv, 2.mkv"), (20, "1.mkv, 2.mkv, …")])
def test_season_duplicate_logs_one_line(app, loguru_caplog, count, names):
    from media_preview_generator.web.webhook_batching import create_vendor_webhook_job

    first, *others = [(f"/data/tv/{n}.mkv", {}) for n in range(1, count + 1)]
    with patch("media_preview_generator.web.webhook_batching.previews_wanted", return_value=True):
        create_vendor_webhook_job("plex", first[0], extra_files=others, title="Show")
        loguru_caplog.clear()
        with loguru_caplog.at_level("INFO"):
            assert create_vendor_webhook_job("plex", first[0], extra_files=others, title="Show") is None

    lines = [r.getMessage() for r in loguru_caplog.records if r.levelname == "INFO"]
    assert lines == [
        f"Webhook from plex: dropping {count} duplicate file(s) that an earlier webhook already queued "
        f"(Plex often repeats library.new after a metadata refresh): {names}"
    ]


# ---------------------------------------------------------------------------
# Title formatter unit tests
# ---------------------------------------------------------------------------


def test_format_plex_title_from_metadata_episode_full():
    from media_preview_generator.web.webhook_arr import format_plex_title_from_metadata

    metadata = {
        "type": "episode",
        "grandparentTitle": "Beyond Paradise",
        "parentIndex": 4,
        "index": 3,
        "title": "The Whispers",
    }
    assert format_plex_title_from_metadata(metadata) == "Beyond Paradise - S04E03 - The Whispers"


def test_format_plex_title_from_metadata_episode_drops_tautological_title():
    """When Plex uses the placeholder 'Episode N' as the episode title,
    the formatter should drop the redundant trailing segment."""
    from media_preview_generator.web.webhook_arr import format_plex_title_from_metadata

    metadata = {
        "type": "episode",
        "grandparentTitle": "Beyond Paradise",
        "parentIndex": 4,
        "index": 3,
        "title": "Episode 3",
    }
    assert format_plex_title_from_metadata(metadata) == "Beyond Paradise - S04E03"


def test_format_plex_title_from_metadata_episode_blank_title_drops_suffix():
    from media_preview_generator.web.webhook_arr import format_plex_title_from_metadata

    metadata = {
        "type": "episode",
        "grandparentTitle": "Show",
        "parentIndex": 1,
        "index": 1,
        "title": "",
    }
    assert format_plex_title_from_metadata(metadata) == "Show - S01E01"


def test_format_plex_title_from_metadata_movie_with_year():
    from media_preview_generator.web.webhook_arr import format_plex_title_from_metadata

    metadata = {"type": "movie", "title": "Dune: Part Two", "year": 2024}
    assert format_plex_title_from_metadata(metadata) == "Dune: Part Two (2024)"


def test_format_plex_title_from_metadata_movie_without_year():
    from media_preview_generator.web.webhook_arr import format_plex_title_from_metadata

    metadata = {"type": "movie", "title": "Unknown Movie"}
    assert format_plex_title_from_metadata(metadata) == "Unknown Movie"


def test_format_plex_title_from_metadata_missing_fields_returns_none():
    from media_preview_generator.web.webhook_arr import format_plex_title_from_metadata

    # Episode with no grandparentTitle
    assert format_plex_title_from_metadata({"type": "episode", "parentIndex": 1, "index": 1, "title": "t"}) is None
    # Episode with non-integer season/episode indices
    assert (
        format_plex_title_from_metadata(
            {
                "type": "episode",
                "grandparentTitle": "S",
                "parentIndex": "abc",
                "index": 1,
            }
        )
        is None
    )
    # Movie with empty title
    assert format_plex_title_from_metadata({"type": "movie", "title": ""}) is None
    # Unknown type
    assert format_plex_title_from_metadata({"type": "show", "title": "Foo"}) is None
    # Non-dict input
    assert format_plex_title_from_metadata(None) is None


# ---------------------------------------------------------------------------
# plex_webhook integration: title flows into _schedule_webhook_job
# ---------------------------------------------------------------------------


@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_plex_webhook_uses_formatted_episode_title(mock_schedule, client):
    """Rich Metadata should produce a descriptive 'Show - SxxExx - Title' label,
    not the raw Metadata.title."""
    mock_schedule.return_value = True
    payload = {
        "event": "library.new",
        "Metadata": {
            "ratingKey": "12345",
            "type": "episode",
            "grandparentTitle": "Beyond Paradise",
            "parentIndex": 4,
            "index": 3,
            "title": "The Whispers",
            "Media": [{"Part": [{"file": ("/data/tv/Beyond Paradise/Season 04/Beyond Paradise S04E03.mkv")}]}],
        },
    }

    resp = _multipart_post(client, payload)
    assert resp.status_code == 202
    assert mock_schedule.called
    args = mock_schedule.call_args[0]
    assert args[0] == "plex"
    assert args[1] == "Beyond Paradise - S04E03 - The Whispers"


@patch("media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key")
@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_plex_webhook_uses_ratingkey_title_when_metadata_is_sparse(mock_schedule, mock_resolve, client):
    """When Metadata lacks the fields needed to format a title but the ratingKey
    lookup returns one, the resolver-derived title should be used."""
    mock_schedule.return_value = True
    mock_resolve.return_value = (
        [("1", "/data/tv/Show/S01E01.mkv")],
        "Show - S01E01 - Pilot",
    )
    payload = {
        "event": "library.new",
        "Metadata": {
            "ratingKey": "98765",
            "title": "Some Raw Title",
            "type": "episode",
        },
    }

    resp = _multipart_post(client, payload)
    assert resp.status_code == 202
    assert mock_schedule.call_args[0][1] == "Show - S01E01 - Pilot"


@patch("media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key")
@patch("media_preview_generator.web.webhooks.schedule_webhook_job")
def test_plex_webhook_falls_back_to_raw_title_when_nothing_else_works(mock_schedule, mock_resolve, client):
    """If neither the metadata nor the ratingKey lookup produce a formatted
    title, the raw Metadata.title is used (prior behavior)."""
    mock_schedule.return_value = True
    mock_resolve.return_value = ([("1", "/data/tv/Show/unknown.mkv")], None)
    payload = {
        "event": "library.new",
        "Metadata": {
            "ratingKey": "98765",
            "title": "Some Raw Title",
        },
    }

    resp = _multipart_post(client, payload)
    assert resp.status_code == 202
    assert mock_schedule.call_args[0][1] == "Some Raw Title"
