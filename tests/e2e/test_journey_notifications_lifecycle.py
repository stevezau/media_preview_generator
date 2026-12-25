"""Backend-real E2E: the notification bell's cards, and dismissing them from the page.

Two cards the app builds without probing the host are seeded: "Settings migrated", from
``_pending_migration_notice`` in settings.json, and "previews are made but Plex isn't showing them", from the Library
Health results in the config folder.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from playwright.sync_api import Locator, Page, expect

from media_preview_generator.library_health.models import Cell, CellState, Feature, LibraryResult, ServerResult
from media_preview_generator.library_health.store import HealthStore
from media_preview_generator.web.notifications import LIBRARY_HEALTH_NOT_SHOWING_ID, SCHEMA_MIGRATION_ID

_SEEDED_OVERRIDES = {
    "_pending_migration_notice": {
        "from": 6,
        "to": 11,
        "at": "2026-01-01T00:00:00+00:00",
        "backup": "/tmp/settings.json.bak",
        "notes": ["v7: synthesised media_servers", "v11: seeded frame_reuse"],
    },
}


@pytest.fixture(autouse=True)
def previews_plex_is_not_showing(shared_backend_app: tuple[str, str]) -> None:
    """A stored Library Health result with previews Plex hasn't re-read: the card that can be dismissed for good."""
    _, config_dir = shared_backend_app
    cell = Cell(CellState.COUNTED, total=100, done=100, not_showing=7)
    library = LibraryResult("1", "Movies", "movie", 100, {Feature.PREVIEWS: cell})
    store = HealthStore(str(Path(config_dir) / "library_health.db"))
    store.replace_server(ServerResult("plex-1", "Plex", "plex", [library], []))


def _entry(page: Page, notification_id: str) -> Locator:
    return page.locator(f'.notification-entry[data-notification-id="{notification_id}"]')


@pytest.mark.e2e
def test_an_unchanged_list_is_not_redrawn(authed_page: Page, app_url: str) -> None:
    # A redraw closes an open "Show details" and drops the keyboard focus, so a poll with nothing new leaves the cards.
    card = {"id": "x", "title": "Card", "body_html": "<p>more</p>", "dismissable": True}
    authed_page.route("**/api/system/notifications", lambda route: route.fulfill(json={"notifications": [card]}))
    authed_page.goto(f"{app_url}/logs")
    authed_page.locator("#notificationList .notification-entry").wait_for(state="attached")
    authed_page.evaluate("document.querySelector('.notification-entry').dataset.kept = '1'")
    kept = "document.querySelector('.notification-entry').dataset.kept || ''"

    authed_page.evaluate("loadNotifications()")
    assert authed_page.evaluate(kept) == "1"

    authed_page.evaluate("reloadNotifications()")
    assert authed_page.evaluate(kept) == ""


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
        expect(_entry(shared_backend_page, LIBRARY_HEALTH_NOT_SHOWING_ID)).to_have_count(1)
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
        not_showing = _entry(shared_backend_page, LIBRARY_HEALTH_NOT_SHOWING_ID)
        migrated = _entry(shared_backend_page, SCHEMA_MIGRATION_ID)
        bell = shared_backend_page.locator("#notificationBellBtn")

        shared_backend_page.goto(f"{app_url}/")
        expect(not_showing).to_have_count(1, timeout=8000)
        bell.click()
        not_showing.get_by_role("button", name="Dismiss permanently").click()
        expect(not_showing).to_have_count(0)

        shared_backend_page.reload()
        # The other card proves the list has rendered, so the dismissed one is really gone.
        expect(migrated).to_have_count(1, timeout=8000)
        expect(not_showing).to_have_count(0)

        bell.click()
        shared_backend_page.locator("#notificationResetBtn").click()
        expect(not_showing).to_have_count(1)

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
            f"**/api/system/notifications/{LIBRARY_HEALTH_NOT_SHOWING_ID}/dismiss",
            lambda r: r.fulfill(status=502, body="<html>bad</html>"),
        )
        shared_backend_page.goto(f"{app_url}/")
        not_showing = _entry(shared_backend_page, LIBRARY_HEALTH_NOT_SHOWING_ID)
        expect(not_showing).to_have_count(1, timeout=8000)
        toast = shared_backend_page.locator("#toastNotification")
        shared_backend_page.locator("#notificationBellBtn").click()

        shared_backend_page.locator("#notificationResetBtn").click()
        expect(toast).to_contain_text("Couldn't restore dismissed notifications")
        expect(toast).to_contain_text("disk full")

        shared_backend_page.evaluate("id => dismissNotificationSession(id)", LIBRARY_HEALTH_NOT_SHOWING_ID)
        expect(toast).to_contain_text("Couldn't dismiss the notification")
        # An answer that isn't JSON must not reach the reader as a parser message.
        expect(toast).not_to_contain_text("JSON")
