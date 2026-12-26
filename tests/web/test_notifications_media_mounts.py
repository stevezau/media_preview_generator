"""Notification-center surfacing of unhealthy media mounts.

Mirrors the startup WARNING into the dashboard bell so the operator sees
"this disk looks unmounted" in the UI — not just buried in the log.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from media_preview_generator.web.notifications import (
    MEDIA_MOUNT_UNHEALTHY_ID,
    _build_unhealthy_media_mounts_notification,
    build_active_notifications,
    dismiss_session,
)
from tests.helpers.bell import silence_bell_sources


def _settings_with_servers(servers):
    return SimpleNamespace(get=lambda key, default=None: servers if key == "media_servers" else default)


def _mapping(local):
    return {"plex_prefix": local, "local_prefix": local, "webhook_prefixes": ["/data"]}


class TestUnhealthyMediaMountsNotification:
    def test_fires_with_warning_when_a_mount_is_empty(self, tmp_path):
        empty = tmp_path / "disk3"
        empty.mkdir()
        servers = [{"name": "Plex", "path_mappings": [_mapping(str(empty))]}]

        with patch(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            return_value=_settings_with_servers(servers),
        ):
            notif = _build_unhealthy_media_mounts_notification()

        assert notif is not None
        assert notif["id"] == MEDIA_MOUNT_UNHEALTHY_ID
        assert notif["severity"] == "warning"
        assert notif["title"] == "Can't read a media folder"
        assert notif["sections"][0]["text"].startswith(f"{empty} is empty inside the container.")

    def test_folders_with_the_same_problem_share_a_line_that_shows_without_opening_details(self):
        issues = [
            {"path": "/a", "issue": "not_answering"},
            {"path": "/<b>", "issue": "missing"},
            {"path": "/c", "issue": "not_answering"},
            {"path": "/d", "issue": "not_answering"},
        ]
        with (
            patch(
                "media_preview_generator.web.settings_manager.get_settings_manager",
                return_value=_settings_with_servers([]),
            ),
            patch("media_preview_generator.config.media_mount_issues", return_value=issues),
        ):
            notif = _build_unhealthy_media_mounts_notification()

        assert notif["title"] == "Can't read 4 media folders"
        assert [section["text"] for section in notif["sections"]] == [
            "/a, /c and /d aren't answering. Check the share or disk on the host.",
            "/<b> doesn't exist inside the container. Check the volume mount and the path mapping on the Servers page.",
            "Jobs for files there wait or fail until this is fixed.",
        ]
        assert notif["body_html"] == ""

    def test_only_an_empty_folder_explains_a_share_mounted_after_the_container(self, tmp_path):
        empty = tmp_path / "disk3"
        empty.mkdir()
        servers = [{"name": "Plex", "path_mappings": [_mapping(str(empty))]}]

        with patch(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            return_value=_settings_with_servers(servers),
        ):
            notif = _build_unhealthy_media_mounts_notification()

        assert "slave" in notif["body_html"]

    def test_returns_none_when_all_mounts_healthy(self, tmp_path):
        good = tmp_path / "disk"
        good.mkdir()
        (good / "TV Shows").mkdir()
        servers = [{"name": "Plex", "path_mappings": [_mapping(str(good))]}]

        with patch(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            return_value=_settings_with_servers(servers),
        ):
            assert _build_unhealthy_media_mounts_notification() is None

    def test_returns_none_when_no_servers_configured(self):
        with patch(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            return_value=_settings_with_servers([]),
        ):
            assert _build_unhealthy_media_mounts_notification() is None


def _mount(tmp_path, state):
    """A media folder in one of the three states the health probe tells apart."""
    path = tmp_path / f"media_{state}"
    if state != "missing":
        path.mkdir(exist_ok=True)
    if state == "healthy":
        (path / "TV Shows").mkdir()
    return str(path)


class TestMediaMountCardIsNeverDismissedForGood:
    """The mount comes and goes; a card hidden for good would hide the next outage too."""

    @pytest.fixture(autouse=True)
    def _only_the_mount_source(self, monkeypatch):
        silence_bell_sources(monkeypatch, "_build_unhealthy_media_mounts_notification")

    def _active(self, tmp_path, state, stored):
        servers = [{"name": "Plex", "path_mappings": [_mapping(_mount(tmp_path, state))]}]
        with patch(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            return_value=_settings_with_servers(servers),
        ):
            return build_active_notifications(dismissed_permanent=stored)

    def _active_ids(self, tmp_path, state, stored):
        return [n["id"] for n in self._active(tmp_path, state, stored)]

    @pytest.mark.parametrize(
        ("state", "stored", "expected"),
        [
            ("empty", [], [MEDIA_MOUNT_UNHEALTHY_ID]),
            ("empty", [MEDIA_MOUNT_UNHEALTHY_ID], [MEDIA_MOUNT_UNHEALTHY_ID]),
            ("missing", [], [MEDIA_MOUNT_UNHEALTHY_ID]),
            ("missing", [MEDIA_MOUNT_UNHEALTHY_ID], [MEDIA_MOUNT_UNHEALTHY_ID]),
            ("healthy", [], []),
            ("healthy", [MEDIA_MOUNT_UNHEALTHY_ID], []),
        ],
    )
    def test_a_stored_permanent_dismissal_never_hides_the_card(self, tmp_path, state, stored, expected):
        assert self._active_ids(tmp_path, state, stored) == expected

    def test_a_dismissed_card_stays_hidden_while_nothing_new_is_wrong(self, tmp_path):
        assert self._active_ids(tmp_path, "empty", []) == [MEDIA_MOUNT_UNHEALTHY_ID]
        dismiss_session(MEDIA_MOUNT_UNHEALTHY_ID)

        assert self._active_ids(tmp_path, "empty", []) == []
        assert self._active_ids(tmp_path, "empty", []) == []

    @pytest.mark.parametrize("next_states", [["missing"], ["healthy", "empty"]], ids=["another-folder", "came-back"])
    def test_a_new_problem_shows_the_dismissed_card_again(self, tmp_path, next_states):
        self._active_ids(tmp_path, "empty", [])
        dismiss_session(MEDIA_MOUNT_UNHEALTHY_ID)

        shown = [self._active_ids(tmp_path, state, []) for state in next_states]

        assert shown[-1] == [MEDIA_MOUNT_UNHEALTHY_ID]

    def test_repairing_one_of_two_folders_keeps_the_dismissed_card_hidden(self, tmp_path):
        first, second = _mapping(_mount(tmp_path, "empty")), _mapping(_mount(tmp_path, "missing"))
        servers = [{"name": "Plex", "path_mappings": [first, second]}]

        with patch(
            "media_preview_generator.web.settings_manager.get_settings_manager",
            return_value=_settings_with_servers(servers),
        ):
            assert len(build_active_notifications()) == 1
            dismiss_session(MEDIA_MOUNT_UNHEALTHY_ID)
            (tmp_path / "media_empty" / "TV Shows").mkdir()

            assert build_active_notifications() == []

    def test_the_card_tells_the_ui_not_to_offer_dismiss_permanently(self, tmp_path):
        (card,) = self._active(tmp_path, "empty", [])

        assert card["dismissable"] is True
        assert card["permanent_dismissable"] is False
