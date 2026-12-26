"""Jellyfin's token, the refresh it sends after a preview, and its webhook payload."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.servers import (
    JellyfinServer,
    WebhookEvent,
)
from tests.helpers.jellyfin_server import (
    _jelly_config,
    jelly,  # noqa: F401 - fixtures
)


class TestTokenExtraction:
    def test_quick_connect_token(self):
        s = JellyfinServer(_jelly_config(auth={"method": "quick_connect", "access_token": "qc"}))
        assert s._token() == "qc"

    def test_password_flow_token(self):
        s = JellyfinServer(_jelly_config(auth={"method": "password", "access_token": "pw", "user_id": "u"}))
        assert s._token() == "pw"


class TestTriggerRefresh:
    def test_calls_plugin_bridge_then_per_item_refresh_when_id_known(self, jelly):
        # Two requests fire when an item_id is supplied: the Media Preview
        # Bridge plugin endpoint (HTTP 204 = trickplay registered, no
        # ffmpeg, no flag flip), then the standard /Items/{id}/Refresh.
        plugin_resp = MagicMock(status_code=204, text="")
        refresh_resp = MagicMock()
        refresh_resp.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request", side_effect=[plugin_resp, refresh_resp]) as req:
            jelly.register_preview("42")
            jelly.trigger_refresh(item_id="42", remote_path=None)

            assert req.call_count == 2
            assert req.call_args_list[0].args == ("POST", "/MediaPreviewBridge/Trickplay/42")
            assert req.call_args_list[1].args == ("POST", "/Items/42/Refresh")

    def test_item_ids_are_quoted_into_both_urls(self, jelly):
        # Ids arrive from webhook payloads: "../" or "?" must not reach another Jellyfin route.
        plugin_resp = MagicMock(status_code=204, text="")
        refresh_resp = MagicMock()
        refresh_resp.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request", side_effect=[plugin_resp, refresh_resp]) as req:
            jelly.register_preview("../System/Restart?x=")
            jelly.trigger_refresh(item_id="../System/Restart?x=", remote_path=None)

        assert [c.args for c in req.call_args_list] == [
            ("POST", "/MediaPreviewBridge/Trickplay/..%2FSystem%2FRestart%3Fx%3D"),
            ("POST", "/Items/..%2FSystem%2FRestart%3Fx%3D/Refresh"),
        ]

    def test_plugin_registration_uses_adapter_width_and_interval_not_hardcoded_defaults(self, set_frame_interval):
        """The plugin checks that ``<basename>.trickplay/<width> - 10x10/`` exists before it registers the row, so
        a width or interval other than the adapter's means a 404 and no previews until the next 3 AM scan.
        """
        custom_jelly = JellyfinServer(
            _jelly_config(),
        )
        # Inject non-default output settings on the wrapped config so
        # the plugin call has to read them, not fall back to defaults.
        custom_jelly._config.output = {"adapter": "jellyfin_trickplay"}
        set_frame_interval(5)

        plugin_resp = MagicMock(status_code=204, text="")

        with patch.object(JellyfinServer, "_request", return_value=plugin_resp) as req:
            custom_jelly.register_preview("42")

        # The plugin call's params must reflect the adapter's actual
        # configured values (width=320, interval=5s → 5000 ms), not the defaults.
        plugin_call = req.call_args_list[0]
        params = plugin_call.kwargs.get("params") or {}
        assert params.get("width") == 320, (
            f"Plugin width must be the width the adapter writes (320); got {params!r}. "
            "Any other width is a silent 404, and registration waits for the next 3 AM scan."
        )
        assert params.get("intervalMs") == 5000, (
            f"Plugin intervalMs must be the thumbnail interval in ms (5*1000=5000); got {params!r}."
        )
        # save_with_media unset → media-adjacent (the historical default).
        assert params.get("saveWithMedia") == "true", (
            f"saveWithMedia must mirror the adapter's storage mode; got {params!r}."
        )

    def test_plugin_registration_passes_save_with_media_false_for_off_media(self):
        """Off-media publishes must send ``saveWithMedia=false``: the plugin defaults to true, looks beside the
        video where off-media never writes, answers 404, and the previews wait for the next scheduled scan.
        """
        off_jelly = JellyfinServer(_jelly_config())
        off_jelly._config.output = {"adapter": "jellyfin_trickplay", "save_with_media": False}

        plugin_resp = MagicMock(status_code=204, text="")

        with patch.object(JellyfinServer, "_request", return_value=plugin_resp) as req:
            off_jelly.register_preview("42")

        params = req.call_args_list[0].kwargs.get("params") or {}
        assert params.get("saveWithMedia") == "false", (
            f"off-media (save_with_media=False) must send saveWithMedia=false to the plugin; got {params!r}"
        )

    def test_plugin_registration_falls_back_to_safe_defaults_when_output_missing(self):
        """Belt-and-braces — when ``server_config.output`` is empty
        (older configs, mid-migration), the plugin call still uses
        sensible defaults (width=320, intervalMs=10000) rather than
        raising. The 320/10000 case is the dominant default shape in
        production today, so a user who hasn't touched their settings
        keeps working unchanged.
        """
        bare_jelly = JellyfinServer(_jelly_config())
        bare_jelly._config.output = {}

        plugin_resp = MagicMock(status_code=204, text="")

        with patch.object(JellyfinServer, "_request", return_value=plugin_resp) as req:
            bare_jelly.register_preview("42")

        params = req.call_args_list[0].kwargs.get("params") or {}
        assert params.get("width") == 320
        assert params.get("intervalMs") == 10000
        assert params.get("saveWithMedia") == "true"  # empty output → media-adjacent default

    def test_continues_to_per_item_refresh_when_plugin_not_installed(self, jelly):
        # Plugin returns 404 (not installed) — log and continue to the
        # standard refresh so the call chain still fires.
        plugin_resp = MagicMock(status_code=404, text="not found")
        refresh_resp = MagicMock()
        refresh_resp.raise_for_status.return_value = None

        with patch.object(JellyfinServer, "_request", side_effect=[plugin_resp, refresh_resp]) as req:
            assert jelly.register_preview("42") is True
            jelly.trigger_refresh(item_id="42", remote_path=None)

            assert req.call_count == 2
            assert req.call_args_list[1].args == ("POST", "/Items/42/Refresh")

    def test_path_based_nudge_when_no_item_id(self, jelly):
        # With a remote_path but no item_id we use Jellyfin's
        # path-based scan-nudge (/Library/Media/Updated, same shape
        # as Emby's). Per-file, no global library scan.
        with patch.object(JellyfinServer, "_request") as req:
            response = MagicMock()
            response.raise_for_status.return_value = None
            req.return_value = response

            jelly.trigger_refresh(item_id=None, remote_path="/some/path.mkv")

            req.assert_called_once_with(
                "POST",
                "/Library/Media/Updated",
                json_body={"Updates": [{"Path": "/some/path.mkv", "UpdateType": "Created"}]},
            )

    def test_no_path_or_id_is_a_noop(self, jelly):
        # With nothing to refresh, no call is made: a full /Library/Refresh would be an expensive guess.
        with patch.object(JellyfinServer, "_request") as req:
            jelly.trigger_refresh(item_id=None, remote_path=None)
            req.assert_not_called()

    @staticmethod
    def _failing_path_nudge(full_refresh):
        """``_request`` stand-in: the per-path nudge always fails; ``full_refresh()`` answers /Library/Refresh."""

        def side_effect(method, endpoint, *args, **kwargs):
            if endpoint == "/Library/Media/Updated":
                raise RuntimeError("path nudge failed")
            return full_refresh()

        return side_effect

    @staticmethod
    def _full_refreshes(req) -> int:
        return len([c for c in req.call_args_list if c.args == ("POST", "/Library/Refresh")])

    def test_full_refresh_cooldown_outlives_the_server_object(self):
        """Server objects are rebuilt for every job, so a season pack's jobs each hold a new one."""
        ok = MagicMock(raise_for_status=MagicMock(return_value=None))

        with patch.object(JellyfinServer, "_request", side_effect=self._failing_path_nudge(lambda: ok)) as req:
            for _job in range(3):
                JellyfinServer(_jelly_config()).trigger_refresh(item_id=None, remote_path="/some/path.mkv")

            assert self._full_refreshes(req) == 1

    @pytest.mark.parametrize("failure", ["request_raises", "http_error_status"])
    def test_full_refresh_that_fails_does_not_start_the_cooldown(self, failure):
        ok = MagicMock(raise_for_status=MagicMock(return_value=None))
        refused = MagicMock(raise_for_status=MagicMock(side_effect=requests.HTTPError("503")))
        answers: list = [requests.ConnectionError("down") if failure == "request_raises" else refused, ok, ok]

        def full_refresh():
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with patch.object(JellyfinServer, "_request", side_effect=self._failing_path_nudge(full_refresh)) as req:
            for _job in range(3):
                JellyfinServer(_jelly_config()).trigger_refresh(item_id=None, remote_path="/some/path.mkv")

            # The failed one, then the one that got through; the third is inside that one's cooldown.
            assert self._full_refreshes(req) == 2

    def test_full_refresh_that_fails_after_its_cooldown_leaves_a_newer_ones_cooldown_alone(self):
        from media_preview_generator.servers import jellyfin_connection

        ok = MagicMock(raise_for_status=MagicMock(return_value=None))
        now = [1000.0]
        answers: list = ["outlives its cooldown, then fails", ok, ok]

        def trigger():
            JellyfinServer(_jelly_config()).trigger_refresh(item_id=None, remote_path="/some/path.mkv")

        def full_refresh():
            answer = answers.pop(0)
            if answer is ok:
                return ok
            # While this request is still out its cooldown ends, and another caller's refresh gets through.
            now[0] += jellyfin_connection._JELLYFIN_FULL_REFRESH_COOLDOWN_S + 1
            trigger()
            raise requests.ConnectionError("timed out")

        with (
            patch.object(JellyfinServer, "_request", side_effect=self._failing_path_nudge(full_refresh)) as req,
            patch.object(jellyfin_connection, "_monotonic", side_effect=lambda: now[0]),
        ):
            trigger()
            now[0] += 1
            trigger()

            # The one that failed and the newer one; the third is inside the newer one's cooldown.
            assert self._full_refreshes(req) == 2

    def test_full_refresh_cooldown_is_per_server(self):
        ok = MagicMock(raise_for_status=MagicMock(return_value=None))

        with patch.object(JellyfinServer, "_request", side_effect=self._failing_path_nudge(lambda: ok)) as req:
            for url in ("http://jelly-a:8096", "http://jelly-b:8096", "http://jelly-a:8096/"):
                JellyfinServer(_jelly_config(url=url)).trigger_refresh(item_id=None, remote_path="/some/path.mkv")

            assert self._full_refreshes(req) == 2

    def test_full_refresh_is_sent_again_once_the_cooldown_has_passed(self):
        from media_preview_generator.servers import jellyfin_connection

        ok = MagicMock(raise_for_status=MagicMock(return_value=None))
        cooldown = jellyfin_connection._JELLYFIN_FULL_REFRESH_COOLDOWN_S
        clock = iter([1000.0, 1000.0 + cooldown - 1, 1000.0 + cooldown])

        with (
            patch.object(JellyfinServer, "_request", side_effect=self._failing_path_nudge(lambda: ok)) as req,
            patch.object(jellyfin_connection, "_monotonic", side_effect=lambda: next(clock)),
        ):
            sent = []
            for _job in range(3):
                JellyfinServer(_jelly_config()).trigger_refresh(item_id=None, remote_path="/some/path.mkv")
                sent.append(self._full_refreshes(req))

            assert sent == [1, 1, 2]

    def test_path_nudge_failure_falls_back_to_full_refresh(self, jelly):
        # Path-based nudge raises (e.g. older Jellyfin without the
        # endpoint, or Jellyfin returns 5xx) — fall back to the
        # rate-limited full refresh so the SKIPPED_NOT_IN_LIBRARY
        # retry path still gets *some* scan triggered.
        path_exc = RuntimeError("path nudge failed")
        full_resp = MagicMock(raise_for_status=MagicMock(return_value=None))
        responses = [path_exc, full_resp]

        def side_effect(*args, **kwargs):
            value = responses.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        with patch.object(JellyfinServer, "_request", side_effect=side_effect) as req:
            jelly.trigger_refresh(item_id=None, remote_path="/some/path.mkv")

            assert req.call_count == 2
            assert req.call_args_list[0].args == (
                "POST",
                "/Library/Media/Updated",
            )
            assert req.call_args_list[1].args == ("POST", "/Library/Refresh")

    def test_falls_back_to_library_refresh_when_per_item_fails(self, jelly):
        # The per-item refresh raises → full library refresh fires as last-resort best-effort.
        refresh_exc = RuntimeError("refresh 404")
        library_resp = MagicMock(raise_for_status=MagicMock(return_value=None))
        responses = [refresh_exc, library_resp]

        def side_effect(*args, **kwargs):
            value = responses.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        with patch.object(JellyfinServer, "_request", side_effect=side_effect) as req:
            jelly.trigger_refresh(item_id="42", remote_path=None)

            assert [c.args for c in req.call_args_list] == [("POST", "/Items/42/Refresh"), ("POST", "/Library/Refresh")]


class TestRefreshIfFileChanged:
    """Jellyfin deletes an item's trickplay on its first refresh after the file changes; the plugin runs it first."""

    PATH = "/media/Movies/Foo (2024)/Foo (2024).mkv"

    def test_asks_the_plugin_with_the_quoted_id_and_a_long_timeout(self, jelly):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"refreshed": False}
        with patch.object(JellyfinServer, "_request", return_value=resp) as req:
            jelly.refresh_if_file_changed("../System/Restart?x=", self.PATH)

        req.assert_called_once()
        assert req.call_args.args == ("POST", "/MediaPreviewBridge/RefreshIfChanged/..%2FSystem%2FRestart%3Fx%3D")
        assert req.call_args.kwargs["timeout"] >= 60

    def test_logs_when_jellyfin_re_read_the_file(self, jelly, loguru_caplog):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"refreshed": True}
        with patch.object(JellyfinServer, "_request", return_value=resp):
            jelly.refresh_if_file_changed("42", self.PATH)

        infos = [r.getMessage() for r in loguru_caplog.records if r.levelname == "INFO"]
        assert infos == [
            f"{jelly.name} hadn't re-read {self.PATH} since it changed; it did so before the new preview was saved"
        ]

    @pytest.mark.parametrize(
        "status, body",
        [(200, {"refreshed": False}), (404, {}), (500, {})],
        ids=["unchanged", "older-plugin-or-no-plugin", "server-error"],
    )
    def test_says_nothing_at_info_otherwise(self, jelly, loguru_caplog, status, body):
        resp = MagicMock(status_code=status)
        resp.json.return_value = body
        with patch.object(JellyfinServer, "_request", return_value=resp):
            jelly.refresh_if_file_changed("42", self.PATH)

        assert not [r for r in loguru_caplog.records if r.levelname != "DEBUG"]

    def test_a_failed_call_does_not_stop_the_publish(self, jelly):
        with patch.object(JellyfinServer, "_request", side_effect=requests.ConnectionError("refused")):
            jelly.refresh_if_file_changed("42", self.PATH)


class TestParseWebhook:
    def test_itemadded_event(self, jelly):
        payload = {
            "NotificationType": "ItemAdded",
            "ItemId": "42",
            "ItemType": "Movie",
            "ServerId": "abc",
        }
        ev = jelly.parse_webhook(payload, headers={})
        assert isinstance(ev, WebhookEvent)
        assert ev.event_type == "ItemAdded", "event_type must be captured for downstream filtering"
        assert ev.item_id == "42"

    def test_itemadded_event_captures_path_when_template_provides_it(self, jelly):
        """Jellyfin's "Generic Destination" webhook template
        includes ``{{ItemPath}}``. Capturing it lets the dispatcher skip
        the per-item reverse lookup. A regression that drops this field
        forces every Jellyfin webhook to pay an extra HTTP roundtrip.
        """
        payload = {
            "NotificationType": "ItemAdded",
            "ItemId": "42",
            "ItemType": "Movie",
            "ItemPath": "/media/movies/Foo.mkv",
            "ServerId": "abc",
        }
        ev = jelly.parse_webhook(payload, headers={})
        assert ev is not None
        assert ev.item_id == "42"
        assert ev.remote_path == "/media/movies/Foo.mkv", (
            "Jellyfin's ItemPath template field was silently dropped — "
            "dispatcher will pay for an extra reverse-lookup roundtrip"
        )

    def test_irrelevant_events_return_none(self, jelly):
        for event in ["PlaybackStart", "PlaybackStop", "UserCreated"]:
            payload = {"NotificationType": event, "ItemId": "1"}
            assert jelly.parse_webhook(payload, headers={}) is None
