"""Overlays redesign: the Start new job and schedule dialogs, Job details, notifications, toasts and the info dialog.

Each creation dialog is driven through its redesigned controls (type cards, segmented controls, switches) and the
exact request it sends is asserted, so a restyle cannot change what the app submits.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import _save_schedule, expect_modal_shown, open_job_from_row, show_queue, watch_modal_shown
from ._mocks import _fulfill_json, mock_dashboard_defaults, mock_media_servers_status, mock_servers_list, pick_job_kind

pytestmark = pytest.mark.e2e

_SERVERS = [
    {"id": "plex-1", "name": "Home Plex", "type": "plex", "enabled": True, "status": "connected"},
    {"id": "jf-1", "name": "Home Jellyfin", "type": "jellyfin", "enabled": True, "status": "connected"},
]
_LIBRARIES = [
    {"id": "1", "name": "Movies", "type": "movie", "server_id": "plex-1", "server_name": "Home Plex"},
    {"id": "2", "name": "TV Shows", "type": "show", "server_id": "plex-1", "server_name": "Home Plex"},
    {"id": "1", "name": "Anime", "type": "show", "server_id": "jf-1", "server_name": "Home Jellyfin"},
]
_NOTIFICATIONS = {
    "notifications": [
        {
            "id": "vk",
            "severity": "warning",
            "title": "Vulkan GPU probe failed",
            "source": "vulkan_probe",
            "body_html": "<p>HDR previews use the CPU path.</p>",
        },
        {
            "id": "mnt",
            "severity": "error",
            "title": "Media folder not mounted",
            "body_html": "<p>/data/movies is empty.</p>",
            "permanent_dismissable": False,
        },
    ]
}


@pytest.fixture
def overlay_page(authed_page: Page, app_url: str) -> tuple[Page, list[dict]]:
    """The dashboard with servers, libraries and notifications mocked; every write is captured and answered."""
    page = authed_page
    mock_dashboard_defaults(page)
    mock_media_servers_status(page, servers=_SERVERS)
    mock_servers_list(page, servers=_SERVERS)
    page.route("**/api/libraries**", lambda route: _fulfill_json(route, {"libraries": _LIBRARIES}))
    page.route("**/api/system/notifications", lambda route: _fulfill_json(route, _NOTIFICATIONS))
    page.route("**/api/schedules", lambda route: _fulfill_json(route, {"schedules": []}))
    writes: list[dict] = []

    def capture(route: Route) -> None:
        request = route.request
        if request.method in {"POST", "PUT"} and "/api/system/notifications" not in request.url:
            writes.append({"url": request.url.split("/api/", 1)[1], "body": request.post_data_json})
            _fulfill_json(route, {"id": "created", "job_id": "created", "status": "pending"})
        else:
            route.fallback()

    page.route("**/api/**", capture)
    page.goto(f"{app_url}/")
    page.wait_for_function("libraries.length === 3")
    return page, writes


def _segment(page: Page, select_id: str, name: str):
    return page.locator(f"#{select_id} + .ov-seg").get_by_role("radio", name=name)


def _open_start(page: Page) -> None:
    watch_modal_shown(page, "newJobModal")
    page.locator('.dashboard-quick-card button:has-text("Start new job")').click()
    expect_modal_shown(page, "newJobModal")


class TestStartNewJob:
    def test_previews_job_posts_servers_libraries_priority_and_filters(self, overlay_page) -> None:
        page, writes = overlay_page
        _open_start(page)
        expect(page.locator("#jobStartLabel")).to_have_text("Start previews job")
        expect(page.locator("#jobScopeBadge")).to_contain_text("every enabled library on all servers")
        page.locator("#jobLibraryAll").uncheck()
        page.locator('.job-library-checkbox[data-server-id="plex-1"][value="1"]').check()
        expect(page.locator("#jobScopeBadge")).to_contain_text("Home Plex")
        expect(page.locator("#jobScopeBadge")).to_have_attribute("data-scope", "one")
        page.locator('.job-library-checkbox[data-server-id="jf-1"]').check()
        expect(page.locator("#jobScopeBadge")).to_have_attribute("data-scope", "many")
        page.locator('.job-library-checkbox[data-server-id="jf-1"]').uncheck()
        _segment(page, "jobPriority", "High").click()
        expect(page.locator("#jobPriority")).to_have_value("1")
        page.locator("#jobRegenerateAll").check()
        expect(page.locator("#jobProcessingModeHint")).to_contain_text("Rebuilds every preview")
        page.locator("#jobSortBy").select_option("newest")
        page.locator("#jobScanFilters > summary").click()
        page.locator("#jobAddedFilter").select_option("last_days")
        page.locator("#jobAddedLastDays").fill("14")
        expect(page.locator("#jobSummary")).to_contain_text("1 library")
        page.locator("#jobStartButton").click()
        expect(page.locator("#newJobModal")).to_be_hidden()
        assert [w for w in writes if w["url"] == "jobs"][0]["body"] == {
            "library_ids": ["1"],
            "library_name": "Movies",
            "priority": 1,
            "config": {"force_generate": True, "sort_by": "newest", "added_filter": "last_days", "added_last_days": 14},
            "libraries": [{"server_id": "plex-1", "library_id": "1"}],
            "server_id": "plex-1",
        }

    def test_filter_errors_show_inline_beside_the_field(self, overlay_page) -> None:
        page, writes = overlay_page
        _open_start(page)
        page.locator("#jobScanFilters > summary").click()
        page.locator("#jobMovieYearMode").select_option("range")
        page.locator("#jobStartButton").click()
        expect(page.locator('#jobScanFilters [data-filter-error="movie_year_from"]')).to_contain_text(
            "Enter at least one release year."
        )
        assert not [w for w in writes if w["url"] == "jobs"]

    def test_no_library_ticked_shows_the_toast_and_an_inline_error(self, overlay_page) -> None:
        page, writes = overlay_page
        _open_start(page)
        page.locator("#jobLibraryAll").uncheck()
        page.locator("#jobStartButton").click()
        expect(page.locator("#toastBody")).to_have_text("Pick at least one library.")
        expect(page.locator("#jobLibrariesError")).to_be_visible()
        assert writes == []

    @pytest.mark.parametrize(
        ("radio", "label", "url", "priority"),
        [
            ("jobKindMarkers", "Start Intro & Credits job", "markers/jobs", 3),
            ("jobKindLoudness", "Start loudness job", "loudness/jobs", 3),
        ],
    )
    def test_own_runner_jobs_post_server_library_pairs_at_low_priority(
        self, overlay_page, radio: str, label: str, url: str, priority: int
    ) -> None:
        page, writes = overlay_page
        _open_start(page)
        pick_job_kind(page, radio)
        expect(page.locator("#jobStartLabel")).to_have_text(label)
        expect(page.locator("#jobPriority")).to_have_value(str(priority))
        expect(_segment(page, "jobPriority", "Low")).to_have_attribute("aria-checked", "true")
        expect(page.locator("#jobProcessingModeGroup")).to_be_hidden()
        expect(page.locator("#jobScanFilters")).to_be_visible()
        page.locator("#jobLibraryAll").uncheck()
        page.locator('.job-library-checkbox[data-server-id="jf-1"]').check()
        page.locator("#jobStartButton").click()
        expect(page.locator("#newJobModal")).to_be_hidden()
        body = [w for w in writes if w["url"] == url][0]["body"]
        assert body["libraries"] == [{"server_id": "jf-1", "library_id": "1"}]
        assert body["priority"] == priority
        assert body["scan_filters"] == {"added_filter": "all"}

    def test_type_cards_colour_the_dialog_by_the_first_ticked_type(self, overlay_page) -> None:
        page, _ = overlay_page
        _open_start(page)
        expect(page.locator("#newJobModal")).to_have_attribute("data-kind", "previews")
        pick_job_kind(page, "jobKindMarkers")
        expect(page.locator("#newJobModal")).to_have_attribute("data-kind", "intro_credits")
        pick_job_kind(page, "jobKindLoudness")
        expect(page.locator("#newJobModal")).to_have_attribute("data-kind", "loudness")

    def test_the_last_ticked_type_cannot_be_unticked(self, overlay_page) -> None:
        page, _ = overlay_page
        _open_start(page)
        page.locator("#jobKindPreviews").click()
        expect(page.locator("#jobKindPreviews")).to_be_checked()

    def test_footer_summary_chips_stay_inside_their_box_when_all_types_are_ticked(self, overlay_page) -> None:
        page, _ = overlay_page
        page.set_viewport_size({"width": 700, "height": 900})
        _open_start(page)
        page.locator("#jobKindMarkers").check()
        page.locator("#jobKindLoudness").check()
        overflow = page.evaluate(
            """() => {
                const box = document.getElementById('jobSummary').getBoundingClientRect();
                return Math.max(...[...document.getElementById('jobSummary').children]
                    .map(c => c.getBoundingClientRect().right)) - box.right;
            }"""
        )
        assert overflow <= 1

    def test_ticking_several_types_posts_one_job_each_previews_first(self, overlay_page) -> None:
        page, writes = overlay_page
        _open_start(page)
        page.locator("#jobKindMarkers").check()
        page.locator("#jobKindLoudness").check()
        expect(page.locator("#jobStartLabel")).to_have_text("Start 3 jobs")
        expect(page.locator("#jobPriority")).to_have_value("2")
        expect(page.locator("#jobProcessingModeGroup")).to_be_visible()
        expect(page.locator("#jobMarkersForce")).to_be_visible()
        page.locator("#jobStartButton").click()
        expect(page.locator("#newJobModal")).to_be_hidden()
        posted = [w["url"] for w in writes if w["url"] in ("jobs", "markers/jobs", "loudness/jobs")]
        assert posted == ["jobs", "markers/jobs", "loudness/jobs"]
        expect(page.locator("#toastBody")).to_have_text("Started 3 jobs.")

    def test_unticking_previews_hides_its_options_and_defaults_to_low(self, overlay_page) -> None:
        page, _ = overlay_page
        _open_start(page)
        page.locator("#jobKindLoudness").check()
        page.locator("#jobKindPreviews").uncheck()
        expect(page.locator("#jobProcessingModeGroup")).to_be_hidden()
        expect(page.locator("#jobSortByGroup")).to_be_visible()
        expect(page.locator("#jobScanFiltersGroup")).to_be_visible()
        expect(page.locator("#jobPriority")).to_have_value("3")
        expect(page.locator("#jobStartLabel")).to_have_text("Start loudness job")
        page.locator("#jobKindMarkers").check()
        page.locator("#jobKindLoudness").uncheck()
        expect(page.locator("#jobSortByGroup")).to_be_hidden()

    def test_a_loudness_job_posts_the_picked_processing_order(self, overlay_page) -> None:
        page, writes = overlay_page
        _open_start(page)
        page.locator("#jobKindLoudness").check()
        page.locator("#jobKindPreviews").uncheck()
        page.locator("#jobSortBy").select_option("random")
        page.locator("#jobStartButton").click()
        expect(page.locator("#newJobModal")).to_be_hidden()
        (body,) = [w["body"] for w in writes if w["url"] == "loudness/jobs"]
        assert body["sort_by"] == "random"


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


class TestNotificationsToastsAndInfo:
    def test_bell_shows_severity_cards_and_the_dismiss_rules(self, overlay_page) -> None:
        page, _ = overlay_page
        page.set_viewport_size({"width": 1440, "height": 900})
        expect(page.locator("#notificationBellBadge")).to_have_text("2")
        page.locator("#notificationBellBtn").click()
        warning = page.locator('.notification-entry[data-notification-id="vk"]')
        expect(warning).to_have_class(__import__("re").compile("ov-nt-warning"))
        expect(page.locator('.notification-entry[data-notification-id="mnt"]')).to_have_class(
            __import__("re").compile("ov-nt-error")
        )
        warning.get_by_text("Show details").click()
        expect(warning.get_by_text("Copy diagnostic bundle")).to_be_visible()
        expect(warning.get_by_role("button", name="Dismiss permanently")).to_be_visible()
        expect(
            page.locator('.notification-entry[data-notification-id="mnt"]').get_by_role(
                "button", name="Dismiss permanently"
            )
        ).to_have_count(0)
        # A session-only card still offers Dismiss.
        expect(
            page.locator('.notification-entry[data-notification-id="mnt"]').get_by_role(
                "button", name="Dismiss", exact=True
            )
        ).to_be_visible()
        expect(page.locator("#notificationResetBtn")).to_have_text("Restore dismissed")

    def test_toasts_stack_up_to_three_and_errors_stay_until_closed(self, overlay_page) -> None:
        page, _ = overlay_page
        page.clock.install()
        page.evaluate(
            "() => { showToast('One', 'first', 'success'); showToast('Two', 'second', 'danger');"
            " showToast('Three', 'third', 'warning'); showToast('Four', 'fourth', 'info'); }"
        )
        expect(page.locator(".toast-container .toast.show")).to_have_count(3)
        expect(page.locator("#toastTitle")).to_have_text("Four")
        expect(page.locator(".toast-container .toast[data-type='danger']")).to_have_count(1)
        page.clock.run_for(6000)
        expect(page.locator(".toast-container .toast[data-type='danger']")).to_be_visible()
        expect(page.locator("#toastNotification")).to_be_hidden()

    def test_info_dialog_opens_closes_and_returns_focus_to_the_icon(self, overlay_page) -> None:
        page, _ = overlay_page
        _open_start(page)
        info = page.locator("#jobKindMarkersInfo")
        info.focus()
        watch_modal_shown(page, "globalInfoModal")
        page.keyboard.press("Enter")
        expect_modal_shown(page, "globalInfoModal")
        expect(page.locator("#globalInfoTitle")).to_have_text("Intro & Credits job")
        page.keyboard.press("Escape")
        expect(page.locator("#globalInfoModal")).to_be_hidden()
        expect(info).to_be_focused()

    def test_confirm_focuses_cancel_for_danger_and_resolves_false_on_escape(self, overlay_page) -> None:
        page, _ = overlay_page
        page.evaluate(
            "() => { window._answer = null; appConfirm('Delete it?', {title: 'Delete', confirmText: 'Delete'})"
            ".then(v => { window._answer = v; }); }"
        )
        expect(page.locator("#appConfirmModal")).to_be_visible()
        expect(page.locator("#appConfirmModalCancelBtn")).to_be_focused()
        expect(page.locator("#appConfirmModalOkBtn")).to_have_text("Delete")
        expect(page.locator("#appConfirmModalIconTile")).to_have_attribute("data-variant", "danger")
        page.keyboard.press("Escape")
        page.wait_for_function("window._answer === false")

    def test_a_question_asked_while_the_last_one_still_closes_gets_its_own_answer(self, overlay_page) -> None:
        page, _ = overlay_page
        watch_modal_shown(page, "appConfirmModal")
        page.evaluate("() => { appConfirm('First?').then(v => { window._first = v; }); }")
        expect_modal_shown(page, "appConfirmModal")
        watch_modal_shown(page, "appConfirmModal")
        page.evaluate(
            "() => { document.getElementById('appConfirmModalCancelBtn').click();"
            " appConfirm('Second?', { confirmText: 'Yes' }).then(v => { window._second = v; }); }"
        )
        expect_modal_shown(page, "appConfirmModal")
        assert page.evaluate("[window._first, window._second]") == [False, None]

        page.locator("#appConfirmModalOkBtn").click()
        page.wait_for_function("window._second === true")
        expect(page.locator("#appConfirmModal")).to_be_hidden()
