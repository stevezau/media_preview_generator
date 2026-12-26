"""Schedule dialog, driven through its controls (type cards, segmented controls, switches).

The exact request it sends is asserted, so a restyle cannot change what the app submits.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._helpers import _save_schedule
from ._mocks import _fulfill_json
from ._overlays import _segment

pytestmark = pytest.mark.e2e


def _schedule_page(page: Page, app_url: str) -> None:
    page.goto(f"{app_url}/automation#section-schedules-list")
    page.wait_for_function("libraries.length === 3")
    page.evaluate("showNewScheduleModal()")
    expect(page.locator("#newScheduleModal")).to_be_visible()


class TestSchedule:
    def test_specific_time_posts_days_as_cron_and_summarises_them(self, overlay_page, app_url: str) -> None:
        page, writes = overlay_page
        _schedule_page(page, app_url)
        expect(page.locator("#scheduleWhenSummary")).to_have_text("Weekdays at 02:00, app time")
        page.locator("#scheduleName").fill("Nightly")
        page.locator("#scheduleTime").fill("03:30")
        page.locator("#daySat").check()
        expect(page.locator("#scheduleWhenSummary")).to_have_text("Mon, Tue, Wed, Thu, Fri, Sat at 03:30, app time")
        page.locator("#scheduleStopTime").fill("06:00")
        _segment(page, "schedulePriority", "High").click()
        page.locator("#scheduleSubmitBtn").click()
        expect(page.locator("#newScheduleModal")).to_be_hidden()
        body = [w for w in writes if w["url"] == "schedules"][0]["body"]
        assert body["cron_expression"] == "30 3 * * 0,1,2,3,4,5"
        assert body["stop_time"] == "06:00"
        assert body["priority"] == 1
        assert body["enabled"] is True
        assert body["config"]["job_type"] == "full_library"

    @pytest.mark.parametrize(
        ("cron", "summary"),
        [("0 2 * * 0,1,2,3,4", "Weekdays at 02:00, app time"), ("*/15 * * * *", "Cron */15 * * * *, app time")],
    )
    def test_a_custom_cron_is_read_back_in_words_when_it_has_them(
        self, overlay_page, app_url: str, cron: str, summary: str
    ) -> None:
        page, _writes = overlay_page
        _schedule_page(page, app_url)
        page.locator("#scheduleTypeCron").check()
        page.locator("#scheduleCronInput").fill(cron)
        expect(page.locator("#scheduleWhenSummary")).to_have_text(summary)

    def test_interval_posts_minutes_and_drops_the_stop_time(self, overlay_page, app_url: str) -> None:
        page, writes = overlay_page
        _schedule_page(page, app_url)
        page.locator("#scheduleName").fill("Often")
        page.locator("#scheduleTypeInterval").check()
        expect(page.locator("#scheduleStopTimeGroup")).to_be_hidden()
        page.locator("#scheduleIntervalValue").fill("3")
        page.locator("#scheduleEnabled").uncheck()
        _save_schedule(page, "/api/schedules")
        body = [w for w in writes if w["url"] == "schedules"][0]["body"]
        assert body["interval_minutes"] == 180
        assert body["stop_time"] == ""
        assert body["enabled"] is False
        assert body["priority"] is None

    def test_cron_posts_the_expression_and_rejects_four_fields_inline(self, overlay_page, app_url: str) -> None:
        page, writes = overlay_page
        _schedule_page(page, app_url)
        page.locator("#scheduleName").fill("Cron")
        page.locator("#scheduleTypeCron").check()
        page.locator("#scheduleCronInput").fill("0 */2 * *")
        page.locator("#scheduleSubmitBtn").click()
        expect(page.locator("#scheduleCronError")).to_contain_text("must have 5 fields")
        assert writes == []
        page.locator("#scheduleCronInput").fill("0 */2 * * *")
        expect(page.locator("#scheduleCronError")).to_be_hidden()
        _save_schedule(page, "/api/schedules")
        assert [w for w in writes if w["url"] == "schedules"][0]["body"]["cron_expression"] == "0 */2 * * *"

    def test_missing_name_and_days_show_inline_errors(self, overlay_page, app_url: str) -> None:
        page, writes = overlay_page
        _schedule_page(page, app_url)
        page.locator("#scheduleSubmitBtn").click()
        expect(page.locator("#scheduleNameError")).to_have_text("Name is required.")
        page.locator("#scheduleName").fill("x")
        for day in ("Mon", "Tue", "Wed", "Thu", "Fri"):
            page.locator(f"#day{day}").uncheck()
        page.locator("#scheduleSubmitBtn").click()
        expect(page.locator("#scheduleDaysError")).to_have_text("Select at least one day.")
        assert writes == []

    def test_edit_schedule_prefills_and_puts_the_change(self, overlay_page, app_url: str) -> None:
        page, writes = overlay_page
        page.route(
            "**/api/schedules",
            lambda route: _fulfill_json(
                route,
                {
                    "schedules": [
                        {
                            "id": "sched-1",
                            "name": "Weekend",
                            "enabled": True,
                            "trigger_type": "interval",
                            "trigger_value": "120",
                            "priority": 3,
                            "library_ids": [],
                            "config": {"job_type": "full_library"},
                        }
                    ]
                },
            ),
        )
        page.goto(f"{app_url}/automation#section-schedules-list")
        page.wait_for_function("schedules.some(s => s.id === 'sched-1') && libraries.length === 3")
        page.evaluate("showEditScheduleModal('sched-1')")
        expect(page.locator("#scheduleModalTitle")).to_have_text("Edit schedule")
        expect(page.locator("#scheduleName")).to_have_value("Weekend")
        expect(page.locator("#scheduleTypeInterval")).to_be_checked()
        expect(_segment(page, "schedulePriority", "Low")).to_have_attribute("aria-checked", "true")
        expect(page.locator("#scheduleSubmitBtn")).to_contain_text("Save changes")
        page.locator("#scheduleIntervalValue").fill("4")
        _save_schedule(page, "/api/schedules/sched-1", method="PUT")
        body = [w for w in writes if w["url"] == "schedules/sched-1"][0]["body"]
        assert body["interval_minutes"] == 240
        assert body["priority"] == 3
