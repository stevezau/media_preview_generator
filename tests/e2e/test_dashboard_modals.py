"""E2E tests for the dashboard's "Start New Job" + "Process a file or folder" modals."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import (
    _files_response,
    _job,
    _serve_jobs,
    expect_modal_shown,
    open_job_from_row,
    show_queue,
    watch_modal_shown,
)
from ._mocks import (
    _fulfill_json,
    capture_posts,
    mock_dashboard_defaults,
    mock_media_servers_status,
    mock_servers_list,
)


@pytest.fixture
def dashboard_page(authed_page: Page, app_url: str) -> Page:
    mock_dashboard_defaults(authed_page)
    mock_media_servers_status(
        authed_page,
        servers=[
            {
                "id": "plex-1",
                "name": "Home Plex",
                "type": "plex",
                "enabled": True,
                "status": "connected",
                "url": "http://plex.local:32400",
            }
        ],
    )
    # Libraries endpoint feeds the modal's library list.
    authed_page.route(
        "**/api/libraries**",
        lambda r: _fulfill_json(r, {"libraries": [{"id": "1", "name": "Movies", "type": "movie"}]}),
    )
    authed_page.goto(f"{app_url}/")
    authed_page.wait_for_load_state("domcontentloaded")
    return authed_page


@pytest.mark.e2e
def test_enter_pressed_twice_on_add_schedule_leaves_no_backdrop(authed_page: Page, app_url: str) -> None:
    authed_page.goto(f"{app_url}/automation#schedules")
    authed_page.get_by_role("button", name="Add schedule").focus()
    authed_page.keyboard.press("Enter")
    authed_page.keyboard.press("Enter")
    dialog = authed_page.locator("#newScheduleModal")
    expect(dialog).to_be_visible()
    # Fully open before closing: Bootstrap ignores a close while the dialog is still fading in.
    expect(dialog).to_have_css("opacity", "1")

    dialog.locator(".btn-close").click()

    expect(dialog).to_be_hidden()
    expect(authed_page.locator(".modal-backdrop")).to_have_count(0)


@pytest.mark.e2e
class TestManualTriggerModal:
    def test_manual_trigger_modal_opens(self, dashboard_page: Page) -> None:
        dashboard_page.get_by_role("button", name="Process a file or folder").click()
        # The primary controls are now the media-search box + browse button;
        # the server-scope picker is still present.
        expect(dashboard_page.locator("#manualSearchInput")).to_be_visible(timeout=2000)
        expect(dashboard_page.locator("#manualBrowseBtn")).to_be_visible()
        expect(dashboard_page.locator("#manualServerScope")).to_be_visible()
        # The free-text paste-paths box is now an escape hatch inside a
        # collapsed <details> — hidden until expanded, then revealed.
        expect(dashboard_page.locator("#manualFilePaths")).to_be_hidden()
        dashboard_page.locator("#manualAdvanced summary").click()
        expect(dashboard_page.locator("#manualFilePaths")).to_be_visible()

    def test_search_results_multiselect_adds_multiple_chips(self, dashboard_page: Page) -> None:
        """Tick several search results, then 'Add selected' adds them all as
        chips in one go (widowshyper's #266 request)."""
        results = {
            "query": "ben",
            "error": None,
            "results": [
                {
                    "kind": "show",
                    "title": "Ben 10: Ultimate Alien",
                    "year": 2010,
                    "paths": ["/data/TV/Ben 10 UA"],
                    "child_count": 52,
                    "servers": [{"id": "plex-1", "name": "Plex", "type": "plex"}],
                },
                {
                    "kind": "show",
                    "title": "Ben 10: Alien Force",
                    "year": 2008,
                    "paths": ["/data/TV/Ben 10 AF"],
                    "child_count": 46,
                    "servers": [{"id": "plex-1", "name": "Plex", "type": "plex"}],
                },
            ],
        }
        dashboard_page.route("**/api/media/search**", lambda route: _fulfill_json(route, results))

        dashboard_page.get_by_role("button", name="Process a file or folder").click()
        dashboard_page.locator("#manualSearchInput").fill("ben")
        # Debounced search renders one checkbox per result.
        checks = dashboard_page.locator("#manualSearchResults .manual-row-check")
        expect(checks).to_have_count(2, timeout=3000)

        checks.nth(0).check()
        checks.nth(1).check()
        expect(dashboard_page.locator("#manualSelectCount")).to_have_text("2")

        dashboard_page.locator("#manualAddSelectedBtn").click()
        # Both picks land as chips.
        expect(dashboard_page.locator("#manualChips .manual-chip")).to_have_count(2)


@pytest.mark.e2e
class TestStackedDialogs:
    def test_escape_closes_the_folder_picker_and_leaves_the_dialog_under_it(self, dashboard_page: Page) -> None:
        watch_modal_shown(dashboard_page, "manualTriggerModal")
        dashboard_page.get_by_role("button", name="Process a file or folder").click()
        expect_modal_shown(dashboard_page, "manualTriggerModal")
        watch_modal_shown(dashboard_page, "folderPickerModal")
        dashboard_page.locator("#manualBrowseBtn").click()
        expect_modal_shown(dashboard_page, "folderPickerModal")

        dashboard_page.keyboard.press("Escape")

        expect(dashboard_page.locator("#folderPickerModal")).to_be_hidden()
        expect(dashboard_page.locator("#manualTriggerModal")).to_be_visible()
        # The dialog underneath gets the keyboard back once the picker has finished closing.
        expect(dashboard_page.locator("#manualTriggerModal")).to_be_focused()
        dashboard_page.keyboard.press("Escape")
        expect(dashboard_page.locator("#manualTriggerModal")).to_be_hidden()

    def test_opening_a_dialog_twice_leaves_one_backdrop(self, dashboard_page: Page) -> None:
        watch_modal_shown(dashboard_page, "newJobModal")
        dashboard_page.evaluate("() => { showNewJobModal(); showNewJobModal(); }")
        expect_modal_shown(dashboard_page, "newJobModal")

        dashboard_page.locator("#newJobModal .btn-close").click()

        expect(dashboard_page.locator("#newJobModal")).to_be_hidden()
        expect(dashboard_page.locator(".modal-backdrop")).to_have_count(0)


@pytest.fixture
def jellyfin_dashboard_page(authed_page: Page, app_url: str) -> Page:
    """Dashboard with a Jellyfin-only registry — proves the new multi-server
    full-scan path is reachable from the UI on a non-Plex install."""
    mock_dashboard_defaults(authed_page)
    jellyfin_server = {
        "id": "jf-1",
        "name": "Home Jellyfin",
        "type": "jellyfin",
        "enabled": True,
        "status": "connected",
        "url": "http://jf.local:8096",
    }
    mock_media_servers_status(authed_page, servers=[jellyfin_server])
    # The dashboard's server-picker JS reads /api/servers — that's what
    # populates the dropdown options. /api/system/media-servers/status is
    # for the dashboard's status panel, separate from the picker.
    mock_servers_list(authed_page, servers=[jellyfin_server])
    # Libraries endpoint scoped to the Jellyfin server.
    authed_page.route(
        "**/api/libraries**",
        lambda r: _fulfill_json(
            r,
            {"libraries": [{"id": "lib-1", "name": "Movies", "type": "movie", "server_id": "jf-1"}]},
        ),
    )
    authed_page.goto(f"{app_url}/")
    authed_page.wait_for_load_state("domcontentloaded")
    return authed_page


@pytest.mark.e2e
class TestNewJobModalNonPlex:
    """Phase D regression: the New Job modal must accept Jellyfin/Emby targets
    and POST to /api/jobs *without* the Plex-only validation gate that used
    to silently zero-output the request."""

    def test_multi_plex_pin_to_second_server_sends_correct_server_id(self, authed_page: Page, app_url: str) -> None:
        """Issue #244 reproducer: two Plex servers, both have a library
        id="1" (Plex assigns ids per-server starting at 1). User picks
        the SECOND Plex's library. The submit MUST carry
        ``server_id="plex-calypso"`` — the id of the originating server,
        NOT ``"plex-kraken"`` which the library-id inference would
        wrongly pick first."""
        mock_dashboard_defaults(authed_page)
        servers = [
            {
                "id": "plex-kraken",
                "name": "Plex - Kraken",
                "type": "plex",
                "enabled": True,
                "url": "http://kraken:32400",
            },
            {
                "id": "plex-calypso",
                "name": "Plex - Calypso - 4k",
                "type": "plex",
                "enabled": True,
                "url": "http://calypso:32400",
            },
        ]
        mock_media_servers_status(authed_page, servers=servers)
        mock_servers_list(authed_page, servers=servers)
        # Both servers expose a library with id="1" — the collision is
        # the whole point of this regression.
        authed_page.route(
            "**/api/libraries**",
            lambda r: _fulfill_json(
                r,
                {
                    "libraries": [
                        {
                            "id": "1",
                            "name": "movies",
                            "type": "movie",
                            "server_id": "plex-kraken",
                            "server_name": "Plex - Kraken",
                            "server_type": "plex",
                        },
                        {
                            "id": "1",
                            "name": "4k Movies",
                            "type": "movie",
                            "server_id": "plex-calypso",
                            "server_name": "Plex - Calypso - 4k",
                            "server_type": "plex",
                        },
                    ],
                },
            ),
        )
        authed_page.goto(f"{app_url}/")
        authed_page.wait_for_load_state("domcontentloaded")

        captured = capture_posts(authed_page, "**/api/jobs", {"id": "job-1", "status": "pending"})

        authed_page.locator('.dashboard-quick-card button:has-text("Start new job")').click()
        expect(authed_page.locator("#newJobForm")).to_be_visible(timeout=2000)
        authed_page.locator("#jobLibraryAll").uncheck()
        # The SECOND Plex's "4k Movies": the same library id "1" as the first Plex's "movies".
        authed_page.locator('.job-library-checkbox[data-server-id="plex-calypso"][value="1"]').check()
        with authed_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/jobs")):
            authed_page.locator("#jobStartButton").click()

        assert captured == [
            {
                "library_ids": ["1"],
                "library_name": "4k Movies",
                "priority": 2,
                "config": {"force_generate": False, "sort_by": "default", "added_filter": "all"},
                "libraries": [{"server_id": "plex-calypso", "library_id": "1"}],
                "server_id": "plex-calypso",
            }
        ]

    def test_jellyfin_full_scan_posts_to_jobs_endpoint(self, jellyfin_dashboard_page: Page) -> None:
        """Ticking a Jellyfin-only library must submit ``library_ids``
        with the Jellyfin ids AND ``server_id`` set to the owning Jellyfin.

        Behaviour change after issue #244: pre-fix the client deliberately
        omitted ``server_id`` and let the backend infer it from
        ``library_ids``. The inference picks the first ``media_servers[]``
        entry whose ``libraries[]`` contains a matching id, which is
        wrong on multi-Plex installs (Plex assigns library ids per-server
        starting at "1", so the same id usually exists on both Plex
        servers). The fix: the UI knows which server each library tick
        belongs to (data-server-id attribute) and sends it explicitly
        when every tick resolves to one server.
        """
        page = jellyfin_dashboard_page
        captured = capture_posts(page, "**/api/jobs", {"id": "job-jf-1", "status": "pending"})

        page.locator('.dashboard-quick-card button:has-text("Start new job")').click()
        expect(page.locator("#newJobForm")).to_be_visible(timeout=2000)
        page.locator("#jobLibraryAll").uncheck()
        page.locator('.job-library-checkbox[data-server-id="jf-1"][value="lib-1"]').check()
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/jobs")):
            page.locator("#jobStartButton").click()

        # A single-server selection MUST carry server_id, so the backend doesn't infer it from library ids (#244).
        assert captured == [
            {
                "library_ids": ["lib-1"],
                "library_name": "Movies",
                "priority": 2,
                "config": {"force_generate": False, "sort_by": "default", "added_filter": "all"},
                "libraries": [{"server_id": "jf-1", "library_id": "lib-1"}],
                "server_id": "jf-1",
            }
        ]


@pytest.mark.e2e
class TestServerDropdownVendorBadges:
    """Phase F regression: every server <select> annotates options with a
    vendor type suffix so the user can tell Plex from Emby from Jellyfin
    at a glance — even when the server names look the same."""

    def test_new_job_modal_groups_libraries_by_server_vendor(self, authed_page: Page, app_url: str) -> None:
        """After dropping the Media Server dropdown, the library checkbox
        list is the sole scope control — it MUST group libraries under a
        per-server heading so same-named libraries on different servers
        ("Movies" on Plex vs "Movies" on Emby) stay visibly distinct.
        """
        mock_dashboard_defaults(authed_page)
        servers = [
            {"id": "p", "name": "Plex Main", "type": "plex", "enabled": True, "url": "http://p"},
            {"id": "e", "name": "Emby Alt", "type": "emby", "enabled": True, "url": "http://e"},
            {"id": "j", "name": "Jelly Alt", "type": "jellyfin", "enabled": True, "url": "http://j"},
        ]
        mock_media_servers_status(authed_page, servers=servers)
        mock_servers_list(authed_page, servers=servers)
        authed_page.route(
            "**/api/libraries**",
            lambda r: _fulfill_json(
                r,
                {
                    "libraries": [
                        {
                            "id": "p1",
                            "name": "Movies",
                            "type": "movie",
                            "server_id": "p",
                            "server_name": "Plex Main",
                            "server_type": "plex",
                        },
                        {
                            "id": "e1",
                            "name": "Movies",
                            "type": "movie",
                            "server_id": "e",
                            "server_name": "Emby Alt",
                            "server_type": "emby",
                        },
                        {
                            "id": "j1",
                            "name": "Shows",
                            "type": "tvshows",
                            "server_id": "j",
                            "server_name": "Jelly Alt",
                            "server_type": "jellyfin",
                        },
                    ]
                },
            ),
        )
        authed_page.goto(f"{app_url}/")
        authed_page.wait_for_load_state("domcontentloaded")
        authed_page.locator('.dashboard-quick-card button:has-text("Start new job")').click()
        expect(authed_page.locator("#jobLibraryList")).to_be_visible(timeout=2000)
        expect(authed_page.locator("#jobLibraryList")).to_contain_text("Plex Main")

        list_text = authed_page.locator("#jobLibraryList").inner_text()
        assert "Plex Main" in list_text, (
            f"Plex server heading missing from library list (regression — dropdown-removal broke the group-by-server render). Got: {list_text!r}"
        )
        assert "Emby Alt" in list_text, f"Emby server heading missing from library list. Got: {list_text!r}"
        assert "Jelly Alt" in list_text, f"Jellyfin server heading missing from library list. Got: {list_text!r}"

    def test_manual_trigger_dropdown_shows_vendor_in_option_text(self, authed_page: Page, app_url: str) -> None:
        mock_dashboard_defaults(authed_page)
        servers = [
            {"id": "p", "name": "Servers", "type": "plex", "enabled": True, "url": "http://p"},
            {"id": "j", "name": "Servers", "type": "jellyfin", "enabled": True, "url": "http://j"},
        ]
        mock_media_servers_status(authed_page, servers=servers)
        mock_servers_list(authed_page, servers=servers)
        authed_page.goto(f"{app_url}/")
        authed_page.wait_for_load_state("domcontentloaded")
        authed_page.get_by_role("button", name="Process a file or folder").click()
        expect(authed_page.locator("#manualServerScope")).to_be_visible(timeout=2000)
        expect(authed_page.locator("#manualServerScope")).to_contain_text("(Jellyfin)")

        option_texts = authed_page.locator("#manualServerScope option").all_text_contents()
        joined = " | ".join(option_texts)
        assert "(Plex)" in joined and "(Jellyfin)" in joined, option_texts


@pytest.mark.e2e
class TestJobModalFilesTabStickiness:
    """Regression: the Job Details modal's Files tab is sticky across opens
    (Bootstrap keeps the last-active tab in the hidden modal's DOM). If a job
    was closed while on the Files tab, the NEXT job opens on Files too — but
    ``onFilesTabActivated`` only fires on a real tab *click*, not on an
    already-active tab, so the per-file results never load and the
    "Click to load file results" placeholder sits there forever.

    User report: "close the job while on the files view, open another job —
    it says 'Click to load file results' but it should just load the files."
    """

    _PLACEHOLDER = "Click to load file results"

    def _stub_modal_endpoints(self, page: Page) -> None:
        page.route(
            "**/api/jobs/*/logs**",
            lambda r: _fulfill_json(r, {"logs": [], "total_lines": 0}),
        )

        def _files_handler(route: Route) -> None:
            # Distinct filename per job so step 3 proves the reopen loaded
            # *job-B's* results, not stale job-A data left in the DOM.
            name = "B.mkv" if "job-B" in route.request.url else "A.mkv"
            _fulfill_json(
                route,
                {
                    "files": [{"file": f"/data/Movies/{name}", "outcome": "generated", "servers": []}],
                    "page": 1,
                    "total_pages": 1,
                    "filtered_count": 1,
                    "total": 1,
                    "processed_total": 1,
                    "list_truncated": False,
                },
            )

        page.route("**/api/jobs/*/files**", _files_handler)
        show_queue(page, [_job("job-A", library_name="Movies A"), _job("job-B", library_name="Movies B")])

    def _open_modal(self, page: Page, job_id: str) -> None:
        open_job_from_row(page, job_id)
        expect(page.locator("#logsModalHeader")).to_contain_text("Movies A" if job_id == "job-A" else "Movies B")

    def _close_modal(self, page: Page) -> None:
        page.evaluate("() => hideModalSafely(document.getElementById('logsModal'))")
        expect(page.locator("#logsModal")).to_be_hidden(timeout=2000)

    def test_file_with_only_chapter_images_updated_says_chapters_updated(self, dashboard_page: Page) -> None:
        """A reused scrubber plus new chapter images counts as generated; the badge says what changed (#436)."""
        page = dashboard_page
        self._stub_modal_endpoints(page)

        def server(bif_status: str, updated: bool) -> dict:
            return {
                "name": "Plex",
                "status": "published",
                "artifacts": {"bif": {"status": bif_status}, "chapters": {"status": "ready", "updated": updated}},
            }

        files = [
            {
                "file": "/data/Movies/Chapters.mkv",
                "outcome": "generated",
                "servers": [server("skipped_output_exists", True)],
            },
            {
                "file": "/data/Movies/WithEmby.mkv",
                "outcome": "generated",
                "servers": [server("skipped_output_exists", True), {"name": "Emby", "status": "skipped_output_exists"}],
            },
            {"file": "/data/Movies/Both.mkv", "outcome": "generated", "servers": [server("published", True)]},
        ]
        page.route(
            "**/api/jobs/*/files**",
            lambda r: _fulfill_json(
                r,
                {
                    "files": files,
                    "page": 1,
                    "total_pages": 1,
                    "filtered_count": 3,
                    "total": 3,
                    "processed_total": 3,
                    "list_truncated": False,
                },
            ),
        )
        self._open_modal(page, "job-A")
        page.locator("#filesTab").click()

        rows = page.locator("#fileResultsBody tr")
        expect(rows.nth(0).locator("td[data-label=Outcome]")).to_have_text("Chapters updated", timeout=2000)
        expect(rows.nth(1).locator("td[data-label=Outcome]")).to_have_text("Chapters updated")
        expect(rows.nth(2).locator("td[data-label=Outcome]")).not_to_have_text("Chapters updated")

    def test_a_truncated_file_list_names_the_outcomes_that_are_full(self, dashboard_page: Page) -> None:
        page = dashboard_page
        self._stub_modal_endpoints(page)
        page.route(
            "**/api/jobs/*/files**",
            lambda r: _fulfill_json(
                r,
                {
                    "files": [{"file": "/data/Movies/A.mkv", "outcome": "generated", "servers": []}],
                    "page": 1,
                    "total_pages": 1,
                    "filtered_count": 1,
                    "total": 1,
                    "processed_total": 9000,
                    "list_truncated": True,
                    "truncated_outcomes": ["chapter_skipped", "generated"],
                },
            ),
        )
        self._open_modal(page, "job-A")
        page.locator("#filesTab").click()

        expect(page.locator("#filePaginationInfo")).to_contain_text(
            "9,000 items processed, list truncated for Chapters skipped, Generated"
        )

    def test_reopening_on_files_tab_auto_loads_results(self, dashboard_page: Page) -> None:
        page = dashboard_page
        self._stub_modal_endpoints(page)

        # 1. Open job A, switch to the Files tab — results load on click.
        self._open_modal(page, "job-A")
        page.locator("#filesTab").click()
        expect(page.locator("#fileResultsBody")).to_contain_text("A.mkv", timeout=2000)

        # 2. Close while the Files tab is still the active tab.
        self._close_modal(page)
        expect(page.locator("#filesTab")).to_have_class(re.compile(r"\bactive\b"))

        # 3. Open job B — it lands on the sticky Files tab. The placeholder
        #    must NOT remain; job B's own file results must auto-load.
        self._open_modal(page, "job-B")
        expect(page.locator("#filesTabPane")).to_have_class(re.compile(r"\bactive\b"))
        expect(page.locator("#fileResultsBody")).not_to_contain_text(self._PLACEHOLDER, timeout=2000)
        expect(page.locator("#fileResultsBody")).to_contain_text("B.mkv", timeout=2000)


@pytest.mark.e2e
class TestJobModalLiveUpdates:
    """The open job dialog keeps up with its job and never mixes in another job's or an older request's answer."""

    @staticmethod
    def _log_lines(count: int, prefix: str = "line") -> list[str]:
        return [f"[09:00:00] INFO - {prefix} {n}" for n in range(count)]

    @staticmethod
    def _answer_logs(route: Route, lines: list[str]) -> None:
        query = parse_qs(urlparse(route.request.url).query)
        offset = int(query.get("offset", ["0"])[0])
        limit = int(query.get("limit", [str(len(lines))])[0])
        _fulfill_json(route, {"logs": lines[offset : offset + limit], "total_lines": len(lines)})

    def test_every_new_line_shows_when_more_arrive_than_one_request_returns(self, dashboard_page: Page) -> None:
        page = dashboard_page
        lines = self._log_lines(3)
        page.route("**/api/jobs/*/logs**", lambda r: self._answer_logs(r, lines))
        show_queue(page, [_job("job-A")])
        open_job_from_row(page, "job-A")
        shown = page.locator("#logsContent .log-line")
        expect(shown).to_have_count(3)

        lines.extend(self._log_lines(1200, "later"))
        page.evaluate("() => pollNewLogs()")

        expect(shown).to_have_count(1203)
        assert shown.all_text_contents() == lines

    def test_two_overlapping_polls_add_each_line_once(self, dashboard_page: Page) -> None:
        page = dashboard_page
        lines = self._log_lines(3)
        held: list[Route] = []
        holding = [False]
        page.route(
            "**/api/jobs/*/logs**",
            lambda r: held.append(r) if holding[0] else self._answer_logs(r, lines),
        )
        show_queue(page, [_job("job-A")])
        open_job_from_row(page, "job-A")
        shown = page.locator("#logsContent .log-line")
        expect(shown).to_have_count(3)

        lines.extend(self._log_lines(2, "later"))
        holding[0] = True
        with page.expect_request("**/api/jobs/job-A/logs**"):
            page.evaluate("() => { window.polls = [pollNewLogs(), pollNewLogs()]; }")
        # A request the second poll had sent would be on its way by the time this one is.
        with page.expect_request("**/api/processing/state"):
            page.evaluate("() => { loadProcessingState(); }")
        holding[0] = False
        for route in held:
            self._answer_logs(route, lines)
        page.evaluate("() => Promise.all(window.polls)")

        assert shown.all_text_contents() == lines

    def test_a_job_opened_while_pending_follows_it_until_it_finishes(self, dashboard_page: Page) -> None:
        page = dashboard_page
        lines: list[str] = []
        log_requests: list[str] = []
        pending = _job("job-A", status="pending", started_at=None, completed_at=None)
        queue = {"jobs": [pending]}

        def logs(route: Route) -> None:
            log_requests.append(route.request.url)
            self._answer_logs(route, lines)

        page.clock.install()
        page.route("**/api/jobs/*/logs**", logs)
        page.route("**/api/jobs/job-A", lambda r: _fulfill_json(r, queue["jobs"][0]))
        _serve_jobs(page, queue)
        page.reload()
        open_job_from_row(page, "job-A")
        badge = page.locator("#logsModalHeader .ov-pill")
        expect(badge).to_have_text("pending", ignore_case=True)

        lines.extend(self._log_lines(2))
        results = [{"server_id": "p", "server_name": "Home Plex", "server_type": "plex", "counts": {"published": 1}}]
        queue["jobs"] = [_job("job-A", status="running", completed_at=None, publishers=results)]
        page.evaluate("() => loadJobs({ force: true })")
        page.clock.run_for(5000)

        expect(badge).to_have_text("running", ignore_case=True)
        expect(page.locator("#logsContent .log-line")).to_have_count(2)
        expect(page.locator("#logsModalPublishers")).to_contain_text("Home Plex")

        lines.extend(self._log_lines(1, "last"))
        queue["jobs"] = [_job("job-A", publishers=results)]
        page.evaluate("() => loadJobs({ force: true })")
        page.clock.run_for(5000)

        expect(badge).to_have_text("completed", ignore_case=True)
        expect(page.locator("#logsContent .log-line")).to_have_count(3)
        asked = len(log_requests)
        page.clock.run_for(20000)
        # Answered after anything the 20 s would have asked for.
        page.evaluate("() => loadProcessingState()")
        assert len(log_requests) == asked

    def test_retry_now_leaves_the_dialog_without_waiting_for_the_poll(self, dashboard_page: Page) -> None:
        page = dashboard_page
        chain = {"is_retry_chain": True, "retry_attempt": 1, "retry_max_attempts": 5}
        waiting = _job(
            "chain-1",
            status="pending",
            completed_at=None,
            config=chain,
            progress={"retry_eta": "2999-01-01T00:00:00+00:00"},
        )
        queue = {"jobs": [waiting]}

        def retry_now(route: Route) -> None:
            queue["jobs"] = [_job("chain-1", status="running", completed_at=None, config=chain)]
            _fulfill_json(route, {})

        page.route("**/api/jobs/*/logs**", lambda r: _fulfill_json(r, {"logs": [], "total_lines": 0}))
        page.route("**/api/jobs/chain-1/attempts**", lambda r: _fulfill_json(r, {"attempts": []}))
        page.route("**/api/jobs/chain-1/retry-now", retry_now)
        _serve_jobs(page, queue)
        page.reload()
        open_job_from_row(page, "chain-1")
        button = page.locator("#opActionRetryNow")
        expect(button).to_be_visible()

        button.click()

        # Less than the dialog's 5 s poll.
        expect(button).to_be_hidden(timeout=3000)

    def test_a_job_that_fails_to_load_leaves_no_tab_for_the_next_one(self, dashboard_page: Page) -> None:
        page = dashboard_page
        page.route("**/api/jobs/*/logs**", lambda r: _fulfill_json(r, {"logs": [], "total_lines": 0}))
        page.route("**/api/jobs/gone", lambda r: _fulfill_json(r, {"error": "Job not found"}, status=404))
        show_queue(page, [_job("job-A")])

        page.evaluate("() => openJobDetails('gone', 'files', 'requested')")
        expect(page.locator("#toastTitle")).to_have_text("Couldn't load this job")
        open_job_from_row(page, "job-A")

        expect(page.locator("#logsTab")).to_have_class(re.compile(r"\bactive\b"))
        expect(page.locator("#filesTab")).not_to_have_class(re.compile(r"\bactive\b"))

    def test_polling_a_removed_log_adds_no_lines(self, dashboard_page: Page) -> None:
        page = dashboard_page
        cleared = {
            "logs": ["Log file was cleared due to log retention policy."],
            "total_lines": 1,
            "log_cleared_by_retention": True,
        }
        page.route("**/api/jobs/*/logs**", lambda r: _fulfill_json(r, cleared))
        show_queue(page, [_job("job-A", status="running", completed_at=None)])
        open_job_from_row(page, "job-A")
        content = page.locator("#logsContent")
        expect(content).to_have_text("Logs for this job were removed by log retention.")

        page.evaluate("async () => { await pollNewLogs(); await pollNewLogs(); }")

        expect(content).to_have_text("Logs for this job were removed by log retention.")

    def test_a_failed_load_earlier_says_so(self, dashboard_page: Page) -> None:
        page = dashboard_page
        lines = self._log_lines(600)
        failing = [False]
        page.route(
            "**/api/jobs/*/logs**",
            lambda r: (
                _fulfill_json(r, {"error": "Disk read failed"}, status=500)
                if failing[0]
                else self._answer_logs(r, lines)
            ),
        )
        show_queue(page, [_job("job-A")])
        open_job_from_row(page, "job-A")
        expect(page.locator("#logsContent .log-line")).to_have_count(500)

        failing[0] = True
        page.locator("#logsLoadEarlierBtn").click()

        expect(page.locator("#toastTitle")).to_have_text("Couldn't load earlier logs")
        expect(page.locator("#toastBody")).to_contain_text("Disk read failed")

    def test_a_log_search_marks_the_text_and_clears_again(self, dashboard_page: Page) -> None:
        page = dashboard_page
        # The apostrophe is escaped to &#39; in the page, which a search for 39 must not match.
        lines = ["[09:00:00] INFO - Couldn't read 39 files"]
        page.route("**/api/jobs/*/logs**", lambda r: self._answer_logs(r, lines))
        show_queue(page, [_job("job-A")])
        open_job_from_row(page, "job-A")
        shown = page.locator("#logsContent .log-line")
        marks = page.locator("#logsContent mark")
        expect(shown).to_have_count(1)
        search = page.locator("#logsSearchInput")

        search.fill("39")
        expect(marks).to_have_text(["39"])
        expect(shown).to_have_text(lines)

        lines.append("[09:00:01] INFO - 39 more")
        page.evaluate("() => pollNewLogs()")
        expect(marks).to_have_text(["39", "39"])

        search.fill("")
        expect(marks).to_have_count(0)
        expect(shown).to_have_text(lines)

    def test_a_late_attempts_answer_leaves_the_next_job_alone(self, dashboard_page: Page) -> None:
        page = dashboard_page
        held: list[Route] = []
        page.route(
            "**/api/jobs/*/logs**",
            lambda r: self._answer_logs(r, self._log_lines(2, urlparse(r.request.url).path.split("/")[-2])),
        )
        page.route("**/api/jobs/job-A/attempts", lambda r: held.append(r))
        show_queue(page, [_job("job-A", config={"is_retry_chain": True}), _job("job-B")])
        with page.expect_request("**/api/jobs/job-A/attempts"):
            open_job_from_row(page, "job-A")
        page.evaluate("() => hideModalSafely(document.getElementById('logsModal'))")
        expect(page.locator("#logsModal")).to_be_hidden()
        open_job_from_row(page, "job-B")
        shown = page.locator("#logsContent .log-line")
        expect(shown.first).to_contain_text("job-B")

        with page.expect_response("**/api/jobs/job-A/attempts"):
            _fulfill_json(held[0], {"attempts": [{"id": "attempt-A", "status": "completed", "is_originating": True}]})
        page.evaluate("() => refreshLogs()")

        expect(shown).to_have_count(2)
        assert all("job-B" in line for line in shown.all_text_contents())
        expect(page.locator("#attemptsDropdownWrap")).to_be_hidden()
        expect(page.locator("#attemptsHint")).to_be_hidden()

    def test_a_refresh_keeps_an_open_path_and_a_failed_one_keeps_the_rows(self, dashboard_page: Page) -> None:
        page = dashboard_page
        row = {"file": "/data/Movies/A.mkv", "outcome": "generated", "servers": []}
        answer = {"status": 200, "files": [row]}
        page.route("**/api/jobs/*/logs**", lambda r: _fulfill_json(r, {"logs": [], "total_lines": 0}))
        page.route(
            "**/api/jobs/*/files**",
            lambda r: _fulfill_json(r, _files_response(answer["files"]), status=answer["status"]),
        )
        show_queue(page, [_job("job-A")])
        open_job_from_row(page, "job-A")
        page.locator("#filesTab").click()
        rows = page.locator("#fileResultsBody tr")
        rows.locator("summary").click()

        answer["files"] = [{**row, "reason": "checked again"}, {**row, "file": "/data/Movies/B.mkv"}]
        page.evaluate("() => refreshFileResults({ poll: true })")

        expect(rows).to_have_count(2)
        expect(rows.first).to_contain_text("checked again")
        expect(rows.first.locator("details")).to_have_attribute("open", "")

        answer["status"] = 500
        page.evaluate("() => refreshFileResults({ poll: true })")

        expect(page.locator("#fileResultsCount")).to_have_text(
            "Couldn't refresh the list. Showing the last one loaded."
        )
        expect(rows).to_have_count(2)

    def test_opening_and_closing_jobs_adds_no_history(self, dashboard_page: Page, app_url: str) -> None:
        page = dashboard_page
        page.route("**/api/jobs/*/logs**", lambda r: _fulfill_json(r, {"logs": [], "total_lines": 0}))
        show_queue(page, [_job("job-A"), _job("job-B")])
        before = page.evaluate("() => history.length")

        for job_id in ("job-A", "job-B"):
            open_job_from_row(page, job_id)
            assert f"job={job_id}" in page.url
            page.evaluate("() => hideModalSafely(document.getElementById('logsModal'))")
            expect(page.locator("#logsModal")).to_be_hidden()
            expect(page).to_have_url(f"{app_url}/")

        assert page.evaluate("() => history.length") == before


@pytest.mark.e2e
class TestStartNewJobSafety:
    def test_markup_in_a_library_id_and_type_shows_as_text(self, dashboard_page: Page) -> None:
        page = dashboard_page
        library_id = '"><img src=x class=injected>'
        library_type = "<img src=y class=injected>"
        page.route(
            "**/api/libraries**",
            lambda r: _fulfill_json(r, {"libraries": [{"id": library_id, "name": "Movies", "type": library_type}]}),
        )
        page.reload()

        page.locator('.dashboard-quick-card button:has-text("Start new job")').click()

        listed = page.locator("#jobLibraryList")
        expect(listed.locator(".job-library-checkbox")).to_have_attribute("value", library_id)
        expect(listed.locator(".ov-lib-tag")).to_contain_text("<img src=y class=injected>", ignore_case=True)
        expect(listed.locator("img.injected")).to_have_count(0)

    def test_a_start_that_gets_no_answer_is_sent_once(self, dashboard_page: Page) -> None:
        page = dashboard_page
        sent: list[str] = []

        def start(route: Route) -> None:
            if route.request.method != "POST":
                route.fallback()
                return
            sent.append(route.request.url)
            route.abort()

        page.route("**/api/jobs", start)
        page.locator('.dashboard-quick-card button:has-text("Start new job")').click()
        expect(page.locator("#newJobForm")).to_be_visible()

        page.locator("#jobStartButton").click()

        expect(page.locator("body")).to_contain_text("so the job may have started")
        assert len(sent) == 1


@pytest.mark.e2e
class TestJobModalSlowPathNote:
    """Issue #419: a job whose files needed a full decode says so, naming the user's thumbnail interval."""

    _TAIL = (
        "further apart than your 6-second thumbnail interval. "
        "A longer thumbnail interval lets more files take the fast path."
    )

    def _open(self, page: Page, progress: dict) -> None:
        page.route("**/api/jobs/*/logs**", lambda r: _fulfill_json(r, {"logs": [], "total_lines": 0}))
        show_queue(page, [_job("job-S", library_name="Movies", progress=progress)])
        open_job_from_row(page, "job-S")

    def test_plural_count_names_the_interval(self, dashboard_page: Page) -> None:
        self._open(dashboard_page, {"slow_path_files": 3, "slow_path_interval": 6})
        note = dashboard_page.locator("#jobSlowPathNote .alert-info")
        expect(note).to_have_text(
            "3 files were much slower to process: their built-in snapshot frames are " + self._TAIL
        )

    def test_single_file_uses_the_singular_wording(self, dashboard_page: Page) -> None:
        self._open(dashboard_page, {"slow_path_files": 1, "slow_path_interval": 6})
        expect(dashboard_page.locator("#jobSlowPathNote .alert-info")).to_have_text(
            "1 file was much slower to process: its built-in snapshot frames are " + self._TAIL
        )

    @pytest.mark.parametrize("progress", [{}, {"slow_path_files": 0, "slow_path_interval": 6}])
    def test_nothing_shows_without_slow_files(self, dashboard_page: Page, progress: dict) -> None:
        self._open(dashboard_page, progress)
        expect(dashboard_page.locator("#jobSlowPathNote .alert-info")).to_have_count(0)


@pytest.mark.e2e
class TestJobLogsPanelShowsIntroCreditsBlocks:
    """An Intro & Credits file's lines are separate log records, each with its own time and level; the detail lines
    start with two spaces after the level. The Logs panel shows every record as its own line and keeps that indent."""

    _LINES = [
        "[09:12:40] INFO - GPU Worker 2 (Intel UHD 770) picked up Accused S04E05",
        "[09:13:05] INFO - Accused S04E05: checking intro and credits",
        "[09:13:05] INFO -   Chapters: none",
        "[09:13:05] INFO -   IntroDB: intro 0:41–1:12",
        "[09:13:05] INFO -   Decided: intro 0:41–1:12 (IntroDB and season audio agree)",
        "[09:13:05] INFO -   Sent to Plex: intro 0:41–1:12",
        "[09:13:05] INFO - Accused S04E05: done in 25 s on GPU Worker 2",
        "[09:13:07] WARNING -   Sent to Emby: failed (Emby didn't answer; more info at the next check)",
        "[09:13:08] ERROR - Plex can't be reached. Further failures are logged at debug level",
    ]

    def test_each_record_is_its_own_line_and_keeps_its_indent(self, dashboard_page: Page) -> None:
        page = dashboard_page
        page.route(
            "**/api/jobs/*/logs**",
            lambda r: _fulfill_json(r, {"logs": self._LINES, "total_lines": len(self._LINES)}),
        )
        show_queue(page, [_job("job-ic", library_name="Intro & Credits · Accused", kind="intro_credits")])
        open_job_from_row(page, "job-ic")
        expect(page.locator("#logsModalHeader")).to_contain_text("Intro & Credits · Accused")
        lines = page.locator("#logsContent .log-line")
        expect(lines).to_have_count(len(self._LINES), timeout=2000)

        assert lines.all_text_contents() == self._LINES
        # The panel lays text out with its spaces kept, so the two-space indent shows: the detail line is wider than
        # the same line with a single space.
        white_space = page.evaluate("() => getComputedStyle(document.getElementById('logsContent')).whiteSpace")
        assert white_space in ("pre", "pre-wrap", "break-spaces"), white_space
        widths = lines.nth(2).evaluate(
            """el => {
                const probe = document.createElement('span');
                probe.style.display = 'inline';
                probe.textContent = el.textContent;
                const single = document.createElement('span');
                single.style.display = 'inline';
                single.textContent = el.textContent.replace('INFO -   ', 'INFO - ');
                el.parentElement.append(probe, single);
                const measured = [probe.getBoundingClientRect().width, single.getBoundingClientRect().width];
                probe.remove();
                single.remove();
                return measured;
            }"""
        )
        assert widths[0] > widths[1], widths
        # The colour follows the line's level, whatever level words its message holds.
        expect(lines.nth(7)).to_have_class(re.compile(r"\blog-level-warning\b"))
        expect(lines.nth(8)).to_have_class(re.compile(r"\blog-level-error\b"))
        expect(lines.nth(2)).to_have_class(re.compile(r"\blog-level-info\b"))
