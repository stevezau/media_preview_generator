"""Keep queue controls stable during hover, and apply fresh rows after hover ends.

The unified queue replaces its tbody on refresh. Rebuilding between mousedown
and mouseup can swallow a Cancel click, so a hovered queue must defer the
replacement without permanently freezing the displayed jobs.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._helpers import _job, _logs


def _running(job_id: str, name: str) -> dict:
    return _job(job_id, status="running", library_name=name, completed_at=None)


@pytest.mark.e2e
class TestQueueHoverDefer:
    @pytest.mark.parametrize("target", ["row", "button"])
    def test_queue_keeps_its_rows_while_hovered_and_refreshes_when_the_pointer_leaves(
        self, authed_page: Page, dashboard, target: str
    ) -> None:
        # The fake clock holds the five-second poll, which would otherwise refresh the row after the pointer left.
        authed_page.clock.install()
        page = dashboard([_running("hover-job", "Original library")])
        row = page.locator("#job-row-hover-job")
        title = row.locator(".queue-job-title")
        expect(title).to_have_text("Original library")
        page.clock.pause_at(page.evaluate("Date.now()") + 60_000)
        (row if target == "row" else row.get_by_role("button").first).hover()
        # Taken once the pointer is on the row: until then, the reads the page makes as it loads may redraw it.
        original = row.element_handle()

        dashboard.jobs_ref["jobs"] = [_running("hover-job", "Updated library")]
        page.evaluate("loadJobs()")

        assert page.evaluate("jobs[0].library_name") == "Updated library"
        assert original.is_visible(), "the hovered row was replaced"
        expect(title).to_have_text("Original library")

        page.locator("nav.navbar .navbar-brand").hover()

        expect(title).to_have_text("Updated library")

    def test_queue_replaces_stale_rows_when_not_hovered(self, authed_page: Page, dashboard) -> None:
        page = dashboard([_running("old-job", "Library A")])
        expect(page.locator("#job-row-old-job .queue-job-title")).to_have_text("Library A")
        page.mouse.move(0, 0)

        dashboard.jobs_ref["jobs"] = [_running("new-job", "Library B")]
        page.evaluate("loadJobs()")

        expect(page.locator("#job-row-new-job .queue-job-title")).to_have_text("Library B")
        expect(page.locator("#job-row-old-job")).to_have_count(0)
        expect(page.locator("#jobQueue .job-row")).to_have_count(1)


@pytest.mark.e2e
@pytest.mark.parametrize("path", ["/automation", "/settings", "/"])
def test_reduced_motion_stops_pulses_and_smooth_scroll(authed_page: Page, app_url: str, path: str) -> None:
    authed_page.emulate_media(reduced_motion="reduce")
    authed_page.goto(f"{app_url}{path}")

    assert authed_page.evaluate("getComputedStyle(document.documentElement).scrollBehavior") == "auto"
    # A progress spinner keeps turning: a frozen one looks like a hang.
    names = authed_page.evaluate("""() => ['dot live', 'spinner-border'].map((c) => {
        const el = document.createElement('span');
        el.className = c;
        document.body.append(el);
        const name = getComputedStyle(el).animationName;
        el.remove();
        return name;
    })""")
    assert names == ["none", "spinner-border"]


@pytest.mark.e2e
@pytest.mark.parametrize(("motion", "behavior"), [("reduce", "auto"), ("no-preference", "smooth")])
def test_reduced_motion_stops_scripted_smooth_scrolling(
    authed_page: Page, app_url: str, motion: str, behavior: str
) -> None:
    """A scroll a script asks to be smooth overrides the stylesheet, so the script has to ask for none."""
    _logs(authed_page)
    authed_page.emulate_media(reduced_motion=motion)
    authed_page.goto(f"{app_url}/logs")
    authed_page.evaluate("""() => {
        window.asked = [];
        Element.prototype.scrollTo = function (options) { window.asked.push(options.behavior); };
    }""")

    authed_page.locator("#logScrollTop").click()

    assert authed_page.evaluate("window.asked") == [behavior]
