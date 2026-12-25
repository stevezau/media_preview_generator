"""Setup Health rows on the Emby and Jellyfin cards: ``overall_ok``, how previews are picked up, unread tasks."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.servers import EmbyServer, JellyfinServer, ServerConfig, ServerType

GOOD_OPTIONS = {
    "EnableTrickplayImageExtraction": True,
    "SaveTrickplayWithMedia": True,
    "ExtractTrickplayImagesDuringLibraryScan": False,
    "ExtractChapterImagesDuringLibraryScan": False,
    "EnableRealtimeMonitor": True,
}


def _server(vendor: type, **output):
    server_type = ServerType.EMBY if vendor is EmbyServer else ServerType.JELLYFIN
    return vendor(
        ServerConfig(
            id="s-1",
            type=server_type,
            name=vendor.vendor_name,
            enabled=True,
            url="http://server:8096",
            auth={"method": "api_key", "api_key": "k"},
            output={"width": 320, "frame_interval": 10, **output},
        )
    )


def _fake_request(*, options=None, triggers=1, task_status=200, posts=None, plugin=True):
    def request(method, url, **kwargs):
        if url == "/MediaPreviewBridge/Ping":
            if not plugin:
                return MagicMock(status_code=404, json=MagicMock(return_value={}))
            return MagicMock(status_code=200, json=MagicMock(return_value={"ok": True, "version": "10.11.0.2"}))
        if url == "/System/Info":
            return MagicMock(status_code=200, json=MagicMock(return_value={"Version": "10.11.8"}))
        if url == "/System/Configuration":
            geometry = {"TileWidth": 10, "TileHeight": 10, "Interval": 10000, "WidthResolutions": [320]}
            return MagicMock(status_code=200, json=MagicMock(return_value={"TrickplayOptions": geometry}))
        if url == "/Library/VirtualFolders":
            folders = [{"Name": "Movies", "ItemId": "m", "LibraryOptions": dict(options or GOOD_OPTIONS)}]
            return MagicMock(status_code=200, json=MagicMock(return_value=folders))
        if url == "/ScheduledTasks":
            task = {"Key": "RefreshTrickplayImages", "Id": "t", "Triggers": [{}] * triggers, "State": "Idle"}
            return MagicMock(status_code=task_status, json=MagicMock(return_value=[task]))
        if method == "POST":
            if posts is not None:
                posts.append(url)
            return MagicMock(status_code=204)
        raise AssertionError(f"unexpected {method} {url}")

    return request


def _readiness(server, **answers):
    with patch.object(type(server), "_request", side_effect=_fake_request(**answers)):
        return server.previews_readiness()


def _rows(payload) -> dict[str, dict]:
    return {check["id"]: check for section in payload["sections"] for check in section["checks"]}


class TestOverallOk:
    def test_recommended_failure_keeps_jellyfin_ok(self):
        options = {**GOOD_OPTIONS, "EnableRealtimeMonitor": False}

        payload = _readiness(_server(JellyfinServer), options=options)

        failed = [check for check in _rows(payload).values() if check["ok"] is False]
        assert {check["severity"] for check in failed} == {"recommended"}
        assert payload["overall_ok"] is True

    def test_unusable_config_folder_makes_jellyfin_not_ok(self, tmp_path):
        server = _server(JellyfinServer, save_with_media=False, jellyfin_config_folder=str(tmp_path / "missing"))

        payload = _readiness(server, options={**GOOD_OPTIONS, "SaveTrickplayWithMedia": False}, triggers=0)

        assert [key for key, check in _rows(payload).items() if check["ok"] is False] == ["config_folder_writable"]
        assert payload["overall_ok"] is False


class TestPickupWithoutThePlugin:
    RULE = "a library scan picks up a new or changed video's previews if scan-time extraction is on"

    @pytest.mark.parametrize("triggers", [0, 1])
    def test_the_plugin_row_and_the_task_row_state_the_same_rule(self, triggers):
        payload = _readiness(_server(JellyfinServer), plugin=False, triggers=triggers)

        rows = _rows(payload)
        for key in ("plugin_installed", "scheduled_trickplay_task"):
            assert self.RULE in rows[key]["explanation"], key
            assert "only way Jellyfin learns" not in rows[key]["explanation"], key

    def test_the_plugin_reason_does_not_say_never_while_the_daily_task_runs(self):
        payload = _readiness(_server(JellyfinServer), plugin=False)

        reason = _rows(payload)["plugin_installed"]["reason"]
        assert "their new previews wait for Jellyfin's daily 3 AM task" in reason
        assert "never picks up" not in reason


@pytest.mark.parametrize("vendor", [EmbyServer, JellyfinServer])
def test_an_empty_library_selection_changes_nothing(vendor):
    server = _server(vendor)
    posts: list[str] = []

    with patch.object(vendor, "_request", side_effect=_fake_request(posts=posts)):
        results = server.set_vendor_extraction(scan_extraction=True, library_ids=[])

    assert results == {}
    assert posts == []


@pytest.mark.parametrize(
    ("vendor", "plugin", "severity"),
    [(EmbyServer, False, "critical"), (JellyfinServer, False, "critical"), (JellyfinServer, True, "recommended")],
)
def test_a_task_list_that_cannot_be_read_is_a_failing_row(vendor, plugin, severity):
    payload = _readiness(_server(vendor), plugin=plugin, task_status=403)

    row = _rows(payload)["scheduled_trickplay_read"]
    assert (row["ok"], row["severity"], row["current"]) == (False, severity, "unknown")
    assert "HTTP 403" in row["reason"]
    assert payload["overall_ok"] is (severity != "critical")


def test_fix_all_says_why_a_library_change_failed():
    server = _server(JellyfinServer)
    failure = {"m:SaveTrickplayWithMedia": "error: HTTP 403 Forbidden"}

    with (
        patch.object(JellyfinServer, "_request", side_effect=_fake_request()),
        patch.object(JellyfinServer, "apply_recommended_settings", return_value=failure),
    ):
        result = server.trickplay_fix_all(install_plugin=False)

    assert result["ok"] is False
    assert result["error"] == ("Couldn't make 1 change to library settings. SaveTrickplayWithMedia: HTTP 403 Forbidden")
