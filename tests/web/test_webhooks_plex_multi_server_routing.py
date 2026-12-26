"""Regression: a native Plex ``library.new`` webhook fired by Plex-B
must resolve the ratingKey against Plex-B, not media_servers[0].

The multi-Plex shadow of issue #244 in the webhook flow: when Plex's payload omits file paths under
``Metadata.Media[].Part[].file``, the item is looked up by ratingKey, and the lookup must use the Plex that sent the
webhook, not ``media_servers[0]``.

The router has the information needed to disambiguate: Plex's webhook
payload carries ``Server.uuid`` (the source server's machineIdentifier).
``servers.registry.server_config_from_dict`` already stores each
configured Plex's ``server_identity`` from the test-connection probe,
so the webhook handler can match the inbound uuid to a media_servers[]
entry and forward that entry's id to the resolver.
"""

from __future__ import annotations

import io
import json
from unittest.mock import patch

import pytest

pytest_plugins = ["tests.helpers.webhook_fixtures"]
pytestmark = pytest.mark.usefixtures("clean_webhook_state", "no_early_scan")

SHARED_FLASK_APP = True
MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}
MODULE_APP_SETTINGS = {"setup_complete": True, "webhook_enabled": True}
MODULE_APP_AUTH_TOKEN = "test-token-12345678"
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


@pytest.fixture
def app(shared_flask_app):
    return shared_flask_app


@pytest.fixture()
def two_plex_servers():
    """Inject a two-Plex ``media_servers`` array via the live singleton
    AFTER create_app has bound it to the tmp config dir. Returns the
    raw list so tests can mutate it before posting if needed."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    entries = [
        {
            "id": "plex-a",
            "type": "plex",
            "enabled": True,
            "server_identity": "mid-a",
            "url": "http://plex-a:32400",
            "auth": {"token": "tok-a"},
        },
        {
            "id": "plex-b",
            "type": "plex",
            "enabled": True,
            "server_identity": "mid-b",
            "url": "http://plex-b:32400",
            "auth": {"token": "tok-b"},
        },
    ]
    get_settings_manager().set("media_servers", entries)
    return entries


@pytest.fixture()
def client(app):
    return app.test_client()


def _multipart_post(client, payload_dict, query: str = ""):
    """POST a Plex-style multipart/form-data request to /api/webhooks/plex."""
    return client.post(
        f"/api/webhooks/plex{query}",
        data={"payload": (io.BytesIO(json.dumps(payload_dict).encode()), "payload.json")},
        content_type="multipart/form-data",
        headers={"X-Auth-Token": "test-token-12345678"},
    )


class TestLookupConnectsAsTheSendingServer:
    """The ratingKey lookup connects with every connection setting of the server it asks."""

    def test_url_token_ssl_and_timeout_are_that_servers(self, app, two_plex_servers):
        from media_preview_generator.web.settings_manager import get_settings_manager
        from media_preview_generator.web.webhook_plex import resolve_plex_files_from_rating_key

        two_plex_servers[0].update(verify_ssl=True, timeout=45)
        two_plex_servers[1].update(verify_ssl=False, timeout=17)
        get_settings_manager().set("media_servers", two_plex_servers)

        with patch("media_preview_generator.servers.plex_client.plex_server") as connect:
            resolve_plex_files_from_rating_key("777", server_id="plex-b")

        used = (*connect.call_args.args, connect.call_args.kwargs["verify_ssl"], connect.call_args.kwargs["timeout"])
        assert used == ("http://plex-b:32400", "tok-b", False, 17)

    def test_nothing_is_looked_up_when_several_servers_could_be_meant(self, app, two_plex_servers, loguru_caplog):
        """The same ratingKey is another film on another server, so a guess would queue the wrong file."""
        from media_preview_generator.web.settings_manager import get_settings_manager
        from media_preview_generator.web.webhook_plex import resolve_plex_files_from_rating_key

        get_settings_manager().set("media_servers", two_plex_servers)

        with patch("media_preview_generator.servers.plex_client.plex_server") as connect:
            assert resolve_plex_files_from_rating_key("777") == ([], None)

        connect.assert_not_called()
        assert any("couldn't tell which Plex server" in r.message for r in loguru_caplog.records)


class TestPlexWebhookRoutesToOriginatingServer:
    """Integration: a ``library.new`` POST carrying ``Server.uuid=mid-b``
    must trigger a ratingKey lookup against Plex-B, not Plex-A."""

    def test_uuid_match_routes_to_originating_plex(self, client, two_plex_servers):
        """Plex-B has machineIdentifier ``mid-b``. A webhook from Plex-B
        must cause the ratingKey resolver to be called with
        ``server_id="plex-b"`` — so the lookup uses Plex-B's URL/token
        instead of defaulting to ``media_servers[0]``."""
        payload = {
            "event": "library.new",
            "Server": {"title": "Plex", "uuid": "mid-b"},
            "Metadata": {"ratingKey": "777", "type": "movie", "title": "Test"},
        }

        with (
            patch(
                "media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key",
                return_value=([("1", "/data/movies/Foo.mkv")], "Test Movie"),
            ) as mock_resolve,
            patch(
                "media_preview_generator.web.webhooks.schedule_webhook_job",
                return_value=True,
            ) as mock_schedule,
        ):
            resp = _multipart_post(client, payload)

        assert resp.status_code == 202, resp.get_data(as_text=True)
        mock_resolve.assert_called_once()
        # Bug-blind guard #1 (ratingKey resolver): assert the ACTUAL
        # server_id forwarded — not just that the resolver was called.
        assert mock_resolve.call_args.kwargs.get("server_id") == "plex-b", (
            f"resolver must receive server_id='plex-b' for a mid-b webhook, "
            f"got kwargs={mock_resolve.call_args.kwargs!r}"
        )
        # Bug-blind guard #2 (dispatch site): the Sonarr handler already
        # threads server_id into _schedule_webhook_job.
        # The Plex handler MUST do the same — without it (a) the Job UI's
        # source chip shows generic "plex" instead of "Plex-B", (b) the
        # dedup key ``(source, server_id, canonical_path)`` collapses
        # Plex-A and Plex-B events for the same path on the 60s window,
        # silently dropping the second one, and (c) the orchestrator gate
        # (`enabled_plex_count >= 2`) routes to multi-server fan-out with
        # no pin so the path gets processed against BOTH Plex servers
        # instead of just Plex-B.
        mock_schedule.assert_called()
        sched_kwargs = mock_schedule.call_args.kwargs
        assert sched_kwargs.get("server_id") == "plex-b", (
            f"dispatch must receive server_id='plex-b' so the Job is "
            f"pinned to the originating Plex; got kwargs={sched_kwargs!r}"
        )

    def test_an_event_from_another_plex_server_is_ignored(self, client, two_plex_servers):
        """``library.new`` also arrives for other people's shared servers. Its ratingKey means a different item (or
        none) on the configured ones, so nothing is looked up or queued."""
        payload = {
            "event": "library.new",
            "Server": {"title": "Plex", "uuid": "mid-ghost"},
            "Metadata": {"ratingKey": "777", "type": "movie", "title": "Test"},
        }

        with (
            patch("media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key") as mock_resolve,
            patch("media_preview_generator.web.webhooks.schedule_webhook_job") as mock_schedule,
        ):
            resp = _multipart_post(client, payload)

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert "another Plex server" in resp.get_json()["message"]
        mock_resolve.assert_not_called()
        mock_schedule.assert_not_called()

    def test_unknown_uuid_is_kept_when_the_server_has_no_saved_identity(self, client, two_plex_servers):
        """A server added while it was offline has no identity to compare, so its webhooks still work."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set("media_servers", [{**entry, "server_identity": None} for entry in two_plex_servers])
        payload = {
            "event": "library.new",
            "Server": {"title": "Plex", "uuid": "mid-ghost"},
            "Metadata": {"ratingKey": "777", "type": "movie", "title": "Test"},
        }

        with (
            patch(
                "media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key",
                return_value=([("1", "/data/movies/Foo.mkv")], "Test Movie"),
            ) as mock_resolve,
            patch("media_preview_generator.web.webhooks.schedule_webhook_job", return_value=True),
        ):
            resp = _multipart_post(client, payload)

        assert resp.status_code == 202, resp.get_data(as_text=True)
        mock_resolve.assert_called_once()
        assert mock_resolve.call_args.kwargs.get("server_id") is None, (
            f"unknown uuid must yield server_id=None (fall back, don't pin to "
            f"media_servers[0]), got {mock_resolve.call_args.kwargs!r}"
        )

    def test_disabled_pin_falls_through_to_payload_uuid(self, client):
        """A ``?server_id=`` pin pointing at a DISABLED Plex must not
        be silently honoured — ``derive_legacy_plex_view`` would then
        fail to match and return the first enabled Plex's view, the
        exact first-Plex ghost this fix exists to eliminate. The pin
        must be rejected and the resolver must fall through to
        payload-uuid matching (which here finds the enabled Plex)."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "enabled": True,
                    "server_identity": "mid-a",
                    "url": "http://plex-a:32400",
                    "auth": {"token": "tok-a"},
                },
                {
                    "id": "plex-b-disabled",
                    "type": "plex",
                    "enabled": False,
                    "server_identity": "mid-b",
                    "url": "http://plex-b:32400",
                    "auth": {"token": "tok-b"},
                },
            ],
        )
        payload = {
            "event": "library.new",
            "Server": {"title": "Plex", "uuid": "mid-a"},
            "Metadata": {"ratingKey": "777", "type": "movie", "title": "Test"},
        }

        with (
            patch(
                "media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key",
                return_value=([("1", "/data/movies/Foo.mkv")], "Test"),
            ) as mock_resolve,
            patch("media_preview_generator.web.webhooks.schedule_webhook_job", return_value=True),
        ):
            resp = _multipart_post(client, payload, query="?server_id=plex-b-disabled")

        assert resp.status_code == 202
        # Pin rejected → payload-uuid path took over → plex-a chosen.
        assert mock_resolve.call_args.kwargs.get("server_id") == "plex-a", (
            f"disabled pin must NOT be honoured; payload uuid should win, got {mock_resolve.call_args.kwargs!r}"
        )

    def test_non_plex_pin_falls_through_to_payload_uuid(self, client):
        """``?server_id=`` pointing at an Emby/Jellyfin entry by mistake
        must not be accepted. Same first-Plex-ghost concern as the
        disabled case."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "enabled": True,
                    "server_identity": "mid-a",
                    "url": "http://plex-a:32400",
                    "auth": {"token": "tok-a"},
                },
                {"id": "emby-1", "type": "emby", "enabled": True, "url": "http://emby:8096"},
            ],
        )
        payload = {
            "event": "library.new",
            "Server": {"title": "Plex", "uuid": "mid-a"},
            "Metadata": {"ratingKey": "777", "type": "movie", "title": "Test"},
        }

        with (
            patch(
                "media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key",
                return_value=([("1", "/data/movies/Foo.mkv")], "Test"),
            ) as mock_resolve,
            patch("media_preview_generator.web.webhooks.schedule_webhook_job", return_value=True),
        ):
            resp = _multipart_post(client, payload, query="?server_id=emby-1")

        assert resp.status_code == 202
        assert mock_resolve.call_args.kwargs.get("server_id") == "plex-a", (
            f"emby pin must NOT route the Plex webhook to emby; payload uuid should win, "
            f"got {mock_resolve.call_args.kwargs!r}"
        )

    def test_identity_collision_warns_and_does_not_pin(self, client, loguru_caplog):
        """Two Plex servers sharing the same machineIdentifier (cloned-
        VM edge case) — neither can be picked: a warning, no pin, and the
        lookup (given no server id) then asks neither."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "enabled": True,
                    "server_identity": "mid-shared",
                    "url": "http://plex-a:32400",
                    "auth": {"token": "tok-a"},
                },
                {
                    "id": "plex-b",
                    "type": "plex",
                    "enabled": True,
                    "server_identity": "mid-shared",
                    "url": "http://plex-b:32400",
                    "auth": {"token": "tok-b"},
                },
            ],
        )
        payload = {
            "event": "library.new",
            "Server": {"title": "Plex", "uuid": "mid-shared"},
            "Metadata": {"ratingKey": "777", "type": "movie", "title": "Test"},
        }

        with (
            patch(
                "media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key",
                return_value=([("1", "/data/movies/Foo.mkv")], "Test"),
            ) as mock_resolve,
            patch("media_preview_generator.web.webhooks.schedule_webhook_job", return_value=True),
        ):
            resp = _multipart_post(client, payload)

        assert resp.status_code == 202
        assert mock_resolve.call_args.kwargs.get("server_id") is None, (
            f"identity collision must yield server_id=None (refuse-to-guess), got {mock_resolve.call_args.kwargs!r}"
        )
        # The operator's only signal that collision is happening — pin it.
        warning_text = loguru_caplog.text
        assert "share the same" in warning_text and "Plex servers" in warning_text, (
            f"missing collision warning that tells the operator to fix it; got logs={warning_text!r}"
        )

    def test_empty_server_uuid_falls_back_to_no_pin(self, client, two_plex_servers):
        """``{"Server": {"uuid": ""}}`` is "no signal" not "match the
        empty-string identity". Must yield server_id=None."""
        payload = {
            "event": "library.new",
            "Server": {"title": "Plex", "uuid": ""},
            "Metadata": {"ratingKey": "777", "type": "movie", "title": "Test"},
        }
        with (
            patch(
                "media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key",
                return_value=([("1", "/data/movies/Foo.mkv")], "Test"),
            ) as mock_resolve,
            patch("media_preview_generator.web.webhooks.schedule_webhook_job", return_value=True),
        ):
            resp = _multipart_post(client, payload)
        assert resp.status_code == 202
        assert mock_resolve.call_args.kwargs.get("server_id") is None

    def test_missing_server_block_falls_back_to_no_pin(self, client, two_plex_servers):
        """No ``Server`` key at all in the payload — fall back to None
        (single-Plex installs sometimes look like this)."""
        payload = {
            "event": "library.new",
            "Metadata": {"ratingKey": "777", "type": "movie", "title": "Test"},
        }
        with (
            patch(
                "media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key",
                return_value=([("1", "/data/movies/Foo.mkv")], "Test"),
            ) as mock_resolve,
            patch("media_preview_generator.web.webhooks.schedule_webhook_job", return_value=True),
        ):
            resp = _multipart_post(client, payload)
        assert resp.status_code == 202
        assert mock_resolve.call_args.kwargs.get("server_id") is None

    def test_query_string_server_id_overrides_payload_uuid(self, client, two_plex_servers):
        """Operator pin: when ``?server_id=plex-b`` is in the URL, it
        wins over the payload's ``Server.uuid``, as on the Sonarr
        URL: explicit user intent beats payload heuristics."""
        payload = {
            "event": "library.new",
            "Server": {"title": "Plex", "uuid": "mid-a"},
            "Metadata": {"ratingKey": "777", "type": "movie", "title": "Test"},
        }

        with (
            patch(
                "media_preview_generator.web.webhook_plex.resolve_plex_files_from_rating_key",
                return_value=([("1", "/data/movies/Foo.mkv")], "Test Movie"),
            ) as mock_resolve,
            patch("media_preview_generator.web.webhooks.schedule_webhook_job", return_value=True),
        ):
            resp = _multipart_post(client, payload, query="?server_id=plex-b")

        assert resp.status_code == 202, resp.get_data(as_text=True)
        mock_resolve.assert_called_once()
        assert mock_resolve.call_args.kwargs.get("server_id") == "plex-b", (
            f"explicit ?server_id= must override payload uuid, got {mock_resolve.call_args.kwargs!r}"
        )
