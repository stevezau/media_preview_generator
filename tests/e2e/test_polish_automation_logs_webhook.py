"""Polish-audit regressions for /automation, /logs and /webhook-activity."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._helpers import _logs
from ._mocks import _fulfill_json


@pytest.mark.e2e
class TestLogsPolish:
    def _open(self, authed_page: Page, app_url: str) -> None:
        _logs(authed_page)
        authed_page.goto(f"{app_url}/logs")
        expect(authed_page.locator(".log-line")).to_have_count(2)

    @pytest.mark.parametrize(("theme", "colour"), [("light", "rgb(30, 41, 59)"), ("dark", "rgb(11, 11, 20)")])
    def test_the_log_body_keeps_its_terminal_colour_in_both_themes(
        self, authed_page: Page, app_url: str, theme: str, colour: str
    ) -> None:
        self._open(authed_page, app_url)
        authed_page.evaluate("theme => document.documentElement.setAttribute('data-bs-theme', theme)", theme)
        expect(authed_page.locator("#logContainer")).to_have_css("background-color", colour)

    def test_level_word_is_semibold_sentence_case_when_rendered(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url)
        level = authed_page.locator(".log-line.log-level-info .log-lvl")
        # The word arrives in capitals: lower-cased, then its first letter capitalised.
        expect(level).to_have_css("text-transform", "lowercase")
        expect(level).to_have_css("font-weight", "600")
        assert level.evaluate("e => getComputedStyle(e, '::first-letter').textTransform") == "uppercase"


@pytest.mark.e2e
class TestWebhookActivityPolish:
    def _open(self, authed_page: Page, app_url: str) -> None:
        events = [
            {"timestamp": "2026-10-01T10:00:00", "source": "plex", "status": "triggered", "title": "A",
             "server_name": "Plex", "server_type": "plex", "files_preview": [], "path_count": 1},
            {"timestamp": "2026-10-01T10:01:00", "source": "sonarr", "status": "queued", "title": "B"},
            {"timestamp": "2026-10-01T10:02:00", "source": "sonarr", "status": "queued", "title": "C",
             "server_name": "Home Emby", "server_type": "emby"},
            {"timestamp": "2026-10-01T10:03:00", "source": "radarr", "status": "queued", "title": "D",
             "server_id": "all"},
        ]  # fmt: skip
        authed_page.route("**/api/webhooks/history**", lambda r: _fulfill_json(r, {"events": events}))
        authed_page.goto(f"{app_url}/webhook-activity")
        authed_page.wait_for_selector("#historyTable tbody tr.wh-row")

    def test_server_cell_is_empty_when_it_repeats_source_or_is_all(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url)
        cells = authed_page.locator("#historyTable tbody tr.wh-row td.wh-srv")
        texts = [cells.nth(i).inner_text().strip() for i in range(cells.count())]
        assert "" in texts
        assert "All" not in texts
        assert "Home Emby" in texts
        assert "Plex" not in texts

    def test_server_menu_tells_an_event_for_every_server_from_one_without_a_server(
        self, authed_page: Page, app_url: str
    ) -> None:
        self._open(authed_page, app_url)
        options = authed_page.locator("#historyServer option")
        expect(options.filter(has_text="Not recorded")).to_have_count(1)
        expect(options.filter(has_text="Sent to every server")).to_have_count(1)
        expect(options.filter(has_text="All servers")).to_have_count(0)

    def test_source_chip_is_neutral_when_rendered(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url)
        bg = authed_page.locator(".source-badge").first.evaluate("e => getComputedStyle(e).backgroundColor")
        inset = authed_page.evaluate("getComputedStyle(document.querySelector('.wh-seg')).backgroundColor")
        assert bg == inset


@pytest.mark.e2e
class TestAutomationPolish:
    def test_state_pill_is_hidden_when_switch_shows_state(self, authed_page: Page, app_url: str) -> None:
        authed_page.goto(f"{app_url}/automation")
        authed_page.wait_for_selector("#webhookEnabled", state="attached")
        assert not authed_page.locator("#webhookStatePill").is_visible()
