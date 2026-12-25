"""Backend-real E2E: the notification bell's cards, and dismissing them from the page.

Two cards the app builds without probing the host are seeded: "Settings migrated", from
``_pending_migration_notice`` in settings.json, and the timezone card, from a container that runs in UTC with no
``TZ`` set.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Locator, Page, expect

from media_preview_generator.web.notifications import (
    SCHEMA_MIGRATION_ID,
    TIMEZONE_MISCONFIGURED_ID,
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

# An empty TZ is UTC and counts as unset, which raises the timezone card on any host.
SHARED_BACKEND_ENV = {"TZ": ""}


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
        expect(_entry(shared_backend_page, TIMEZONE_MISCONFIGURED_ID)).to_have_count(1)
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
        timezone = _entry(shared_backend_page, TIMEZONE_MISCONFIGURED_ID)
        migrated = _entry(shared_backend_page, SCHEMA_MIGRATION_ID)
        bell = shared_backend_page.locator("#notificationBellBtn")

        shared_backend_page.goto(f"{app_url}/")
        expect(timezone).to_have_count(1, timeout=8000)
        bell.click()
        timezone.get_by_role("button", name="Dismiss permanently").click()
        expect(timezone).to_have_count(0)

        shared_backend_page.reload()
        # The other card proves the list has rendered, so the dismissed one is really gone.
        expect(migrated).to_have_count(1, timeout=8000)
        expect(timezone).to_have_count(0)

        bell.click()
        shared_backend_page.locator("#notificationResetBtn").click()
        expect(timezone).to_have_count(1)
