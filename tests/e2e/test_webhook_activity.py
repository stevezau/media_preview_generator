"""Webhook activity page: history filters, their empty and error states, and names."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from ._helpers import _activity
from ._mocks import _fulfill_json

pytestmark = pytest.mark.e2e


def test_activity_filters_compose_and_distinguish_empty_errors(authed_page, app_url):
    _activity(authed_page)
    authed_page.goto(app_url + "/webhook-activity")
    expect(authed_page.locator("#historyFilterCount")).to_have_text("2 of 2 webhooks")
    authed_page.locator("#historySearch").fill("episode.mkv")
    expect(authed_page.locator("#historyFilterCount")).to_have_text("1 of 2 webhooks")
    authed_page.locator('#historyOutcomeTabs [data-value="error"]').click()
    expect(authed_page.locator("#historyNoMatches")).to_be_visible()
    expect(authed_page.locator("#historyEmpty")).to_be_hidden()
    authed_page.get_by_role("button", name="Reset filters").click()
    authed_page.get_by_role("button", name="Filter by server").click()
    authed_page.locator('#historyServerMenu [data-value="j"]').click()
    expect(authed_page.locator("#historyBody")).to_contain_text("Another movie")
    expect(authed_page.locator("#historyBody")).not_to_contain_text("The Example")
    # A screen reader hears the chosen server, not only what the button is for.
    expect(
        authed_page.get_by_role("button", name=re.compile(r"^Server: Home Jellyfin ?, filter by server$"))
    ).to_be_visible()
    authed_page.route("**/api/webhooks/history", lambda route: _fulfill_json(route, {"error": "offline"}, status=503))
    authed_page.locator("#historyRefresh").click()
    expect(authed_page.locator("#historyError")).to_be_visible()
    expect(authed_page.locator("#historyRefresh")).to_be_enabled()


def test_history_filters_show_names_as_the_table_does(authed_page, app_url):
    events = [
        {"timestamp": "2026-12-01T10:00:00Z", "source": "path", "status": "queued", "title": "A",
         "server_id": "s1", "server_name": "attic plex", "server_type": "plex"},
        {"timestamp": "2026-12-01T10:01:00Z", "source": "radarr", "status": "queued", "title": "B",
         "server_type": "emby"},
    ]  # fmt: skip
    authed_page.route("**/api/webhooks/history", lambda route: _fulfill_json(route, {"events": events}))
    authed_page.goto(app_url + "/webhook-activity")
    expect(authed_page.locator("#historyBody .source-badge")).to_have_text(["File path", "Radarr"])
    authed_page.get_by_role("button", name="filter by server").click()
    items = authed_page.locator("#historyServerMenu .dropdown-item")
    expect(items).to_have_text(["All", "attic plex", "Emby"])
    # The DOM text was always right; a stylesheet rule changed the capitals on screen.
    expect(items.nth(1)).to_have_css("text-transform", "none")
    items.nth(1).click()
    expect(authed_page.locator("#historyServerLabel")).to_have_text("attic plex")
    expect(authed_page.locator("#historyServerLabel")).to_have_css("text-transform", "none")
    expect(authed_page.locator("#historySourceMenu .dropdown-item")).to_have_text(["All", "File path", "Radarr"])
