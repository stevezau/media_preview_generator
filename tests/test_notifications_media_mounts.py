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
    reset_session,
)
from tests.bell import silence_bell_sources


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
        assert str(empty) in notif["body_html"]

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
        path.mkdir()
    if state == "healthy":
        (path / "TV Shows").mkdir()
    return str(path)


class TestMediaMountCardIsNeverDismissedForGood:
    """The mount comes and goes; a card hidden for good would hide the next outage too."""

    @pytest.fixture(autouse=True)
    def _only_the_mount_source(self, monkeypatch):
        reset_session()
        silence_bell_sources(monkeypatch, "_build_unhealthy_media_mounts_notification")
        yield
        reset_session()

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

    def test_the_card_can_still_be_dismissed_until_the_next_restart(self, tmp_path):
        dismiss_session(MEDIA_MOUNT_UNHEALTHY_ID)

        assert self._active_ids(tmp_path, "empty", []) == []

    def test_the_card_tells_the_ui_not_to_offer_dismiss_permanently(self, tmp_path):
        (card,) = self._active(tmp_path, "empty", [])

        assert card["dismissable"] is True
        assert card["permanent_dismissable"] is False
