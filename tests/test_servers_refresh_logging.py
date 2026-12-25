"""Jellyfin and Emby log a line at INFO for each refresh they send, as Plex does, so a job log shows which path or
item was refreshed."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from media_preview_generator.servers.base import ServerConfig, ServerType
from media_preview_generator.servers.emby import EmbyServer
from media_preview_generator.servers.jellyfin import JellyfinServer


def _messages(caplog, level: str = "INFO") -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == level]


def _ok():
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.status_code = 204
    resp.text = ""
    return resp


def _jelly():
    return JellyfinServer(
        ServerConfig(
            id="jelly-1",
            type=ServerType.JELLYFIN,
            name="Test Jellyfin",
            enabled=True,
            url="http://jellyfin:8096",
            auth={"method": "quick_connect", "access_token": "tok", "user_id": "u"},
        )
    )


def _emby():
    return EmbyServer(
        ServerConfig(
            id="emby-1",
            type=ServerType.EMBY,
            name="Test Emby",
            enabled=True,
            url="http://emby:8096",
            auth={"method": "api_key", "api_key": "k"},
        )
    )


# ---------------------------------------------------------------------------
# Jellyfin
# ---------------------------------------------------------------------------


class TestJellyfinRefreshLogging:
    def test_path_refresh_success_logs_INFO_with_server_name_and_path(self, loguru_caplog):
        jelly = _jelly()
        with patch.object(JellyfinServer, "_request", return_value=_ok()):
            jelly._trigger_path_refresh("/movies/X/NEW.mkv")

        info_lines = _messages(loguru_caplog)
        assert any(
            "Test Jellyfin" in r and "/movies/X/NEW.mkv" in r and "Triggered partial scan" in r for r in info_lines
        ), f"Expected INFO line; got: {info_lines!r}"

    def test_item_refresh_success_logs_INFO_with_item_id(self, loguru_caplog):
        jelly = _jelly()
        # Two responses: plugin bridge (204), then per-item refresh (200).
        plugin_resp = _ok()
        refresh_resp = _ok()
        with patch.object(JellyfinServer, "_request", side_effect=[plugin_resp, refresh_resp]):
            jelly._trigger_item_refresh("42")

        info_lines = _messages(loguru_caplog)
        # Plugin-bridge success line.
        assert any("Test Jellyfin" in r and "Media Preview Bridge" in r and "42" in r for r in info_lines), (
            f"Expected plugin-bridge INFO; got: {info_lines!r}"
        )
        # /Items/{id}/Refresh success line.
        assert any("Test Jellyfin" in r and "Triggered item refresh" in r and "42" in r for r in info_lines), (
            f"Expected per-item refresh INFO; got: {info_lines!r}"
        )

    def test_path_refresh_failure_does_NOT_emit_info_success_line(self, loguru_caplog):
        """A failed nudge warns, names the path and falls back to a full refresh."""
        jelly = _jelly()

        bad = MagicMock()
        bad.raise_for_status.side_effect = RuntimeError("boom")
        bad.status_code = 503

        # The fallback is patched out so its own INFO line stays out of the log.
        with (
            patch.object(JellyfinServer, "_request", return_value=bad),
            patch.object(jelly, "_maybe_trigger_full_refresh") as full_refresh,
        ):
            jelly._trigger_path_refresh("/movies/X/NEW.mkv")

        assert not any("Triggered partial scan" in r for r in _messages(loguru_caplog))
        warnings = _messages(loguru_caplog, "WARNING")
        assert len(warnings) == 1 and "/movies/X/NEW.mkv" in warnings[0], warnings
        full_refresh.assert_called_once_with("path-based nudge failed")

    def test_plugin_bridge_404_does_NOT_emit_registration_info(self, loguru_caplog):
        """Plugin not installed (404) → quiet at INFO, only the per-item
        /Items/{id}/Refresh INFO fires when that succeeds."""
        jelly = _jelly()
        plugin_404 = MagicMock(status_code=404, text="not found")
        plugin_404.raise_for_status.return_value = None
        refresh_resp = _ok()
        with patch.object(JellyfinServer, "_request", side_effect=[plugin_404, refresh_resp]):
            jelly._trigger_item_refresh("42")

        info_lines = _messages(loguru_caplog)
        # No plugin-bridge "Registered" INFO when 404.
        assert not any("Registered trickplay via Media Preview Bridge" in r for r in info_lines)
        # Per-item refresh INFO still fires.
        assert any("Triggered item refresh" in r for r in info_lines)


# ---------------------------------------------------------------------------
# Emby
# ---------------------------------------------------------------------------


class TestEmbyRefreshLogging:
    def test_path_refresh_success_logs_INFO_with_server_name(self, loguru_caplog):
        emby = _emby()
        with patch.object(EmbyServer, "_request", return_value=_ok()):
            emby._trigger_path_refresh("/movies/X/NEW.mkv")

        info_lines = _messages(loguru_caplog)
        assert any(
            "Test Emby" in r and "/movies/X/NEW.mkv" in r and "Triggered partial scan" in r for r in info_lines
        ), f"Expected Emby INFO line; got: {info_lines!r}"

    def test_item_refresh_success_logs_INFO(self, loguru_caplog):
        emby = _emby()
        with patch.object(EmbyServer, "_request", return_value=_ok()):
            emby._trigger_item_refresh("99")

        info_lines = _messages(loguru_caplog)
        assert any("Test Emby" in r and "Triggered item refresh" in r and "99" in r for r in info_lines), (
            f"Expected Emby per-item refresh INFO; got: {info_lines!r}"
        )

    def test_deleted_path_nudge_logs_INFO(self, loguru_caplog):
        """The 'Deleted' nudge logs INFO too."""
        emby = _emby()
        with patch.object(EmbyServer, "_request", return_value=_ok()):
            emby._trigger_path_deleted("/movies/X/OLD.mkv")

        info_lines = _messages(loguru_caplog)
        assert any(
            "Test Emby" in r and "Notified deleted path" in r and "/movies/X/OLD.mkv" in r for r in info_lines
        ), f"Expected Emby deleted-path INFO; got: {info_lines!r}"
