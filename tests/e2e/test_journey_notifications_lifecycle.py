"""Backend-real E2E: the notification bell's cards, and dismissing them from the page.

Two cards the app builds without probing the host are seeded: "Settings migrated", from
``_pending_migration_notice`` in settings.json, and the deprecated-image card, from ``DOCKER_IMAGE_NAME``.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Locator, Page, expect

from media_preview_generator.web.notifications import (
    DEPRECATED_IMAGE_ID,
    DEPRECATED_IMAGE_NAME,
    SCHEMA_MIGRATION_ID,
)

_SEEDED_OVERRIDES = {
    "_pending_migration_notice": {
        "from": 6,
        "to": 11,
        "at": "2026-01-01T00:00:00+00:00",
        "backup": "/tmp/settings.json.bak",
        "notes": ["v7: synthesised media_servers", "v11: seeded frame_reuse"],
    },
}

# Read at boot by the deprecated-image notification builder; the module's shared backend starts with it.
SHARED_BACKEND_ENV = {"DOCKER_IMAGE_NAME": DEPRECATED_IMAGE_NAME}


def _entry(page: Page, notification_id: str) -> Locator:
    return page.locator(f'.notification-entry[data-notification-id="{notification_id}"]')


@pytest.mark.e2e
@pytest.mark.parametrize(
    "shared_backend_app",
    [_SEEDED_OVERRIDES],
    indirect=True,
)
class TestNotificationsLifecycle:
    def test_bell_dropdown_renders_notification_in_dom(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        app_url, _ = shared_backend_app

        shared_backend_page.goto(f"{app_url}/")

        expect(_entry(shared_backend_page, SCHEMA_MIGRATION_ID)).to_have_count(1, timeout=8000)
        expect(_entry(shared_backend_page, DEPRECATED_IMAGE_ID)).to_have_count(1)
        badge = shared_backend_page.locator("#notificationBellBadge")
        expect(badge).not_to_have_class(re.compile(r"\bd-none\b"))
        assert int(badge.inner_text().strip()) >= 2

    def test_dismiss_permanently_survives_a_reload_until_restore_dismissed(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """Both buttons, clicked: the card stays gone across a reload, and Restore dismissed brings it back."""
        app_url, _ = shared_backend_app
        deprecated = _entry(shared_backend_page, DEPRECATED_IMAGE_ID)
        migrated = _entry(shared_backend_page, SCHEMA_MIGRATION_ID)
        bell = shared_backend_page.locator("#notificationBellBtn")

        shared_backend_page.goto(f"{app_url}/")
        expect(deprecated).to_have_count(1, timeout=8000)
        bell.click()
        deprecated.get_by_role("button", name="Dismiss permanently").click()
        expect(deprecated).to_have_count(0)

        shared_backend_page.reload()
        # The other card proves the list has rendered, so the dismissed one is really gone.
        expect(migrated).to_have_count(1, timeout=8000)
        expect(deprecated).to_have_count(0)

        bell.click()
        shared_backend_page.locator("#notificationResetBtn").click()
        expect(deprecated).to_have_count(1)

    def test_dismiss_and_restore_say_when_they_fail(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        app_url, _ = shared_backend_app
        shared_backend_page.route(
            "**/api/system/notifications/reset-dismissed",
            lambda r: r.fulfill(status=500, json={"ok": False, "error": "disk full"}),
        )
        shared_backend_page.route(
            f"**/api/system/notifications/{DEPRECATED_IMAGE_ID}/dismiss",
            lambda r: r.fulfill(status=502, body="<html>bad</html>"),
        )
        shared_backend_page.goto(f"{app_url}/")
        deprecated = _entry(shared_backend_page, DEPRECATED_IMAGE_ID)
        expect(deprecated).to_have_count(1, timeout=8000)
        toast = shared_backend_page.locator("#toastNotification")
        shared_backend_page.locator("#notificationBellBtn").click()

        shared_backend_page.locator("#notificationResetBtn").click()
        expect(toast).to_contain_text("Couldn't restore dismissed notifications")
        expect(toast).to_contain_text("disk full")

        shared_backend_page.evaluate("id => dismissNotificationSession(id)", DEPRECATED_IMAGE_ID)
        expect(toast).to_contain_text("Couldn't dismiss the notification")
        # An answer that isn't JSON must not reach the reader as a parser message.
        expect(toast).not_to_contain_text("JSON")
