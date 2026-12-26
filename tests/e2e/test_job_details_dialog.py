"""Job details dialog: facts, tabs, footer actions and the retry chain, on desktop and phone widths."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._helpers import open_job_from_row, show_queue
from ._mocks import _fulfill_json

pytestmark = pytest.mark.e2e


def _open_job(page: Page, job: dict, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    page.route("**/api/jobs/*/logs**", lambda route: _fulfill_json(route, {"logs": [], "total_lines": 0}))
    page.route(
        "**/api/jobs/*/files**",
        lambda route: _fulfill_json(
            route,
            {
                "files": [{"file": "/media/film.mkv", "outcome": "generated", "worker": "GPU 1"}],
                "total": 1,
                "filtered_count": 1,
                "total_pages": 1,
                "page": 1,
            },
        ),
    )
    show_queue(page, [job])
    open_job_from_row(page, job["id"])


_JOB = {
    "id": "job-detail-1",
    "library_name": "Movies",
    "kind": "previews",
    "status": "failed",
    "error": "Plex returned 401",
    "priority": 2,
    "created_at": "2026-10-01T10:00:00+00:00",
    "started_at": "2026-10-01T10:00:05+00:00",
    "completed_at": "2026-10-01T10:00:20+00:00",
    "config": {"source": "manual", "file_paths": ["/media/film.mkv"], "file_paths_count": 1},
    "progress": {"processed_items": 1, "total_items": 1},
    "publishers": [
        {"server_id": "plex-1", "server_name": "Home Plex", "server_type": "plex", "counts": {"published": 1}}
    ],
}


@pytest.mark.parametrize("width", [1440, 390])
class TestJobDetails:
    def test_facts_error_tabs_and_log_tools_are_visible(self, overlay_page, width: int) -> None:
        page, _ = overlay_page
        _open_job(page, _JOB, width)
        modal = page.locator("#logsModal")
        expect(modal.locator("#jobDetailsError")).to_contain_text("Plex returned 401")
        facts = modal.locator(".job-details-facts")
        for text in ("Files", "1 of 1 processed", "Priority", "Normal", "Created", "Started", "Finished"):
            expect(facts).to_contain_text(text)
        expect(modal.locator("#logsJobId")).to_contain_text("job-detail-1")
        expect(modal.get_by_role("button", name="Copy Job ID", exact=True)).to_be_visible()
        for label in ("Copy", "Download", "Refresh"):
            expect(modal.locator("#logsTabPane").get_by_role("button", name=label, exact=True)).to_be_visible()
        expect(modal.get_by_role("textbox", name="Filter logs", exact=True)).to_be_visible()
        expect(modal.locator("#logsAutoScroll")).to_be_attached()
        modal.get_by_role("tab", name="Files", exact=True).click()
        expect(modal.locator("#fileResultsBody")).to_contain_text("film.mkv")
        expect(modal.locator("#filesTabCount")).to_have_text("1")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    def test_job_actions_live_in_the_footer_and_the_sheet_fills_a_phone(self, overlay_page, width: int) -> None:
        page, writes = overlay_page
        _open_job(page, _JOB, width)
        footer = page.locator("#logsModal .modal-footer")
        expect(page.locator("#opActionReprocess")).to_have_text("Re-run job")
        expect(page.locator("#opActionRetryNow")).to_be_hidden()
        expect(page.locator("#opActionCancelChain")).to_be_hidden()
        expect(footer.get_by_role("button", name="Close", exact=True)).to_be_visible()
        for label in ("Copy", "Download"):
            expect(footer.get_by_role("button", name=label, exact=True)).to_have_count(0)
        box = page.locator("#logsModal .modal-content").bounding_box()
        if width == 390:
            assert box["width"] >= 389 and box["height"] >= 840
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/jobs/job-detail-1/reprocess")
        ):
            page.locator("#opActionReprocess").click()
        assert writes == [{"url": "jobs/job-detail-1/reprocess", "body": {}}]

    def test_retry_chain_shows_attempts_and_operator_actions(self, overlay_page, width: int) -> None:
        page, _ = overlay_page
        chain = {
            **_JOB,
            "id": "chain-1",
            "status": "pending",
            "error": None,
            "config": {"is_retry_chain": True, "retry_attempt": 1, "retry_max_attempts": 5, "source": "webhook"},
            "progress": {"retry_eta": "2999-01-01T00:00:00+00:00", "processed_items": 0, "total_items": 1},
        }
        page.route("**/api/jobs/chain-1/attempts**", lambda route: _fulfill_json(route, {"attempts": []}))
        _open_job(page, chain, width)
        expect(page.locator("#attemptsDropdownWrap")).to_be_visible()
        expect(page.locator("#opActionRetryNow")).to_be_visible()
        expect(page.locator("#opActionCancelChain")).to_be_visible()
        expect(page.locator("#logsLiveHint")).to_be_hidden()
