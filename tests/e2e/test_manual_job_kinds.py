"""Creation flows dispatch explicit targets; Job Details retains real Inspector links."""

from __future__ import annotations

from urllib.parse import parse_qs, quote, urlparse

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import _job, _open_manual, _paste_paths, _serve_jobs, open_job_from_row, show_queue
from ._mocks import _fulfill_json, pick_job_kind

pytestmark = pytest.mark.e2e

_KINDS = [
    ("previews", "manualKindPreviews", "Start previews job", "/api/jobs/manual", "2"),
    ("intro_credits", "manualKindMarkers", "Start Intro & Credits job", "/api/markers/jobs", "3"),
    ("loudness", "manualKindLoudness", "Start loudness job", "/api/loudness/jobs", "3"),
]


@pytest.mark.parametrize(("kind", "radio", "label", "endpoint", "priority"), _KINDS)
@pytest.mark.parametrize("force", [False, True])
def test_manual_kind_posts_only_its_supported_fields(
    creation_page: tuple[Page, list[dict]], kind: str, radio: str, label: str, endpoint: str, priority: str, force: bool
) -> None:
    page, writes = creation_page
    _open_manual(page)
    page.locator("#manualServerScope").select_option("jf-1")
    page.locator("#" + radio).check()
    expect(page.locator("#manualPriority")).to_have_value(priority)
    expect(page.locator("#manualStartLabel")).to_have_text(label)
    expect(page.locator("#manualKindHelp")).not_to_be_empty()
    assert len(page.locator("#manualKindHelp").inner_text()) <= 90
    if kind != "previews":
        expect(page.locator("#manualPublishServerGroup")).to_be_hidden()
        page.locator("#manualSearchServer").select_option("plex-1")
    if kind == "previews":
        page.locator("#manualRegenerateAll" if force else "#manualMissingOnly").check()
        if force:
            expect(page.locator("#manualProcessingModeHint")).to_contain_text("Rebuilds every preview")
    elif kind == "intro_credits":
        page.locator("#manualMarkersForce").set_checked(force)
    else:
        expect(page.locator("#manualMarkersForceGroup")).to_be_hidden()
        expect(page.locator("#manualProcessingModeGroup")).to_be_hidden()
        page.evaluate(
            "force => { document.getElementById('manualMarkersForce').checked = force; "
            "document.getElementById('manualRegenerateAll').checked = force; }",
            force,
        )
    _paste_paths(page, " /data/Movies/A.mkv \n/data/TV/Series\n/data/Movies/A.mkv")
    page.locator("#manualPriority").select_option("1")
    page.locator("#manualStartButton").click()
    expect(page.locator("#manualTriggerModal")).to_be_hidden()
    expected = {"file_paths": ["/data/Movies/A.mkv", "/data/TV/Series"], "priority": 1}
    if kind == "previews":
        expected.update(force_regenerate=force, server_id="jf-1")
    elif kind == "intro_credits":
        expected["force"] = force
    assert writes == [{"path": endpoint, "body": expected}]


# One job kind is enough: the path check doesn't look at which kind is chosen.
@pytest.mark.parametrize("paths", ["", "relative/file.mkv", "/data/../private/file.mkv", "Z:\\Movies\\file.mkv"])
def test_manual_cannot_submit_empty_or_non_container_paths(creation_page: tuple[Page, list[dict]], paths: str) -> None:
    page, writes = creation_page
    _open_manual(page)
    _paste_paths(page, paths)
    expect(page.locator("#manualStartButton")).to_be_disabled()
    # Beside the field; an empty field has nothing to correct.
    expect(page.locator("#manualPathValidation")).to_have_text(
        "Paths must start with / and can't contain .." if paths else ""
    )
    page.evaluate("() => startManualJob()")
    expect(page.locator("#manualSubmissionError")).not_to_be_empty()
    assert writes == []


def test_the_type_can_change_and_the_dialog_reopen_while_a_job_starts(creation_page: tuple[Page, list[dict]]) -> None:
    page, _writes = creation_page
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    held: list[Route] = []
    page.route("**/api/jobs/manual", lambda route: held.append(route))
    _open_manual(page)
    _paste_paths(page, "/data/A.mkv")
    page.locator("#manualStartButton").click()
    expect(page.locator("#manualStartLabel")).to_have_text("Starting…")

    page.locator("#manualKindMarkers").check()
    page.locator("#manualTriggerModal .btn-close").click()
    expect(page.locator("#manualTriggerModal")).to_be_hidden()
    _open_manual(page, "manualKindLoudness")
    _fulfill_json(held[0], {"id": "sample-created-job", "status": "pending"})

    expect(page.locator("#manualStartLabel")).to_have_text("Start loudness job")
    expect(page.locator("#manualTriggerModal")).to_be_visible()
    assert errors == []


def test_a_second_start_while_the_first_runs_is_ignored(creation_page: tuple[Page, list[dict]]) -> None:
    page, writes = creation_page
    _open_manual(page)
    _paste_paths(page, "/data/A.mkv")

    page.evaluate("() => Promise.all([startManualJob(), startManualJob()])")

    assert [write["path"] for write in writes] == ["/api/jobs/manual"]


def test_a_start_while_the_dialog_fades_out_is_ignored(creation_page: tuple[Page, list[dict]]) -> None:
    page, writes = creation_page
    _open_manual(page)
    _paste_paths(page, "/data/A.mkv")

    page.evaluate(
        "() => { bootstrap.Modal.getInstance(document.getElementById('manualTriggerModal')).hide();"
        " return startManualJob(); }"
    )

    expect(page.locator("#manualTriggerModal")).to_be_hidden()
    assert writes == []


@pytest.mark.parametrize(("kind", "radio"), [(kind, radio) for kind, radio, *_ in _KINDS])
def test_search_scope_is_applied_without_changing_selection_or_submitting(
    creation_page: tuple[Page, list[dict]], kind: str, radio: str
) -> None:
    page, writes = creation_page
    queries: list[dict] = []

    def search(route: Route) -> None:
        queries.append(parse_qs(urlparse(route.request.url).query))
        _fulfill_json(route, {"results": []})

    page.route("**/api/media/search?**", search)
    _open_manual(page, radio)
    page.locator("#manualServerScope" if kind == "previews" else "#manualSearchServer").select_option("jf-1")
    page.locator("#manualSearchInput").fill("Movie")
    expect(page.locator("#manualSearchResults")).to_contain_text("No matches")
    assert queries[-1] == {"q": ["Movie"], "server_id": ["jf-1"]}
    assert writes == []


def test_clips_with_the_same_title_show_their_folders(creation_page: tuple[Page, list[dict]]) -> None:
    page, _writes = creation_page
    plex = [{"id": "plex-1", "name": "Plex", "type": "plex"}]
    clips = [
        {"kind": "clip", "title": "IMG_0001", "paths": [f"/data/Photos/{who}/IMG_0001.MOV"], "servers": plex}
        for who in ("Mum", "Dad")
    ]
    page.route("**/api/media/search?**", lambda route: _fulfill_json(route, {"results": clips}))
    _open_manual(page)
    page.locator("#manualSearchInput").fill("IMG_0001")

    results = page.locator("#manualSearchResults")
    expect(results.locator(".ov-gh")).to_have_text(["Videos"])
    expect(results.locator(".ov-meta")).to_have_text(["Mum", "Dad"])


def test_clear_all_clears_chips_and_pasted_paths(creation_page: tuple[Page, list[dict]]) -> None:
    page, writes = creation_page
    _open_manual(page)
    page.evaluate("() => manualAddSelection({kind:'file',label:'A',paths:['/data/A.mkv']})")
    _paste_paths(page, "/data/B.mkv")
    page.locator("#manualClearAll").click()
    expect(page.locator("#manualChips .manual-chip")).to_have_count(0)
    expect(page.locator("#manualFilePaths")).to_have_value("")
    expect(page.locator("#manualStartButton")).to_be_disabled()
    assert writes == []


def test_start_dialog_keeps_the_filters_for_every_kind_and_the_order_for_previews_and_loudness(
    creation_page: tuple[Page, list[dict]],
) -> None:
    page, writes = creation_page
    page.locator(".dashboard-quick-card").get_by_role("button", name="Start new job", exact=True).click()
    expect(page.locator("#jobScanFiltersGroup")).to_be_visible()
    expect(page.locator("#jobSortBy option")).to_have_text(
        ["Default (server order)", "Newest added first", "Oldest added first", "Random"]
    )
    page.locator("#jobScanFiltersGroup summary").click()
    expect(page.locator("#jobAddedFilter")).to_be_visible()
    page.locator("#jobSortBy").select_option("random")
    for radio, order in (("jobKindMarkers", "hidden"), ("jobKindLoudness", "visible")):
        pick_job_kind(page, radio)
        expect(page.locator("#jobScanFiltersGroup")).to_be_visible()
        expect(page.locator("#jobScanFilters")).to_be_visible()
        if order == "visible":
            expect(page.locator("#jobSortByGroup")).to_be_visible()
        else:
            expect(page.locator("#jobSortByGroup")).to_be_hidden()
    pick_job_kind(page, "jobKindPreviews")
    expect(page.locator("#jobSortByGroup")).to_be_visible()
    expect(page.locator("#jobSortBy")).to_have_value("random")
    assert writes == []


def test_files_use_native_inspector_links_and_keyboard_path_disclosure(
    creation_page: tuple[Page, list[dict]],
) -> None:
    page, writes = creation_page
    path = '/data/Movies/A "quoted" & special.mkv'
    bif = "/data/previews/Old Film.bif"
    files = [
        {"file": path, "outcome": "generated", "servers": [], "worker": "CPU Worker 2"},
        {"file": "Old Film", "bif_path": bif, "outcome": "generated", "servers": []},
        {"file": "Unknown file", "outcome": "failed", "servers": []},
    ]
    page.route("**/api/jobs/*/logs**", lambda route: _fulfill_json(route, {"logs": [], "total_lines": 0}))
    page.route(
        "**/api/jobs/*/files?**",
        lambda route: _fulfill_json(
            route,
            {"files": files, "page": 1, "total_pages": 1, "filtered_count": 3, "total": 3},
        ),
    )
    show_queue(page, [_job("inspector-links", library_name="Files")])
    open_job_from_row(page, "inspector-links")
    page.locator("#filesTab").click()
    rows = page.locator("#fileResultsBody tr")
    expect(rows).to_have_count(3)
    for index, name, expected in (
        (0, 'A "quoted" & special.mkv', "/inspector?path=" + quote(path, safe="")),
        (1, "Old Film", "/inspector?bif=" + quote(bif, safe="")),
    ):
        link = rows.nth(index).get_by_role("link", name=f"Open in the Inspector: {name}", exact=True)
        expect(link).to_have_attribute("href", expected)
        expect(link).to_have_attribute("target", "_blank")
        expect(link).to_have_attribute("rel", "noopener")
    expect(rows.nth(2).get_by_role("link")).to_have_count(0)
    summary = rows.first.locator("details summary")
    summary.focus()
    summary.press("Enter")
    expect(rows.first.locator("details code")).to_be_visible()
    expect(rows.first.locator("details code")).to_have_text(path)
    assert writes == []


def test_requested_paths_are_searchable_and_paged_without_invented_outcomes(
    creation_page: tuple[Page, list[dict]],
) -> None:
    page, writes = creation_page
    requests: list[str] = []
    page.route("**/api/jobs/*/logs**", lambda route: _fulfill_json(route, {"logs": [], "total_lines": 0}))

    def outcomes(route: Route) -> None:
        requests.append(route.request.url)
        _fulfill_json(route, {"files": [], "page": 1, "total_pages": 1, "filtered_count": 0, "total": 0})

    page.route("**/api/jobs/*/files?**", outcomes)
    paths = [f"/data/item-{index:05}" for index in range(10000)]
    paths[1] = paths[0]
    job = _job("requested-paths", library_name="Requested paths", status="pending", config={"webhook_paths": paths})
    show_queue(page, [job])
    page.locator("#job-files-toggle-requested-paths").click()
    page.locator("#job-detail-requested-paths").get_by_role("button", name="View all requested paths").click()
    rows = page.locator("#fileResultsBody tr")
    expect(rows).to_have_count(100)
    expect(page.locator("#filePaginationInfo")).to_contain_text("of 10,000 requested paths")
    expect(page.locator("#fileOutcomeFilter")).to_be_hidden()
    expect(rows.locator("a")).to_have_count(0)
    assert rows.nth(0).locator("code").text_content() == rows.nth(1).locator("code").text_content()
    assert requests == []
    # A queue filter or background page refresh can remove this job from the visible rows.
    _serve_jobs(page, {"jobs": []})
    page.evaluate("loadJobs({ force: true })")
    expect(page.locator("#job-row-requested-paths")).to_have_count(0)
    page.locator("#filePerPageSelect").select_option("500")
    expect(rows).to_have_count(500)
    page.locator("#filePerPageSelect").select_option("50")
    expect(rows).to_have_count(50)
    page.locator("#filePaginationControls").get_by_role("button", name="200", exact=True).click()
    expect(rows.last).to_contain_text("item-09999")
    page.locator("#fileResultsSearch").fill("item-09999")
    expect(rows).to_have_count(1)
    expect(rows.first.locator("code")).to_have_text("/data/item-09999")
    expect(page.locator("#filePaginationInfo")).to_contain_text("of 1 requested paths")
    page.locator("#fileResultsView").select_option("results")
    expect(page.locator("#requestedPathsNote")).to_be_hidden()
    expect(page.locator("#fileOutcomeFilter")).to_be_visible()
    expect(page.locator("#fileResultsBody")).to_contain_text("No matching files")
    assert len(requests) == 1
    assert writes == []


def test_worker_link_opens_job_outside_filtered_queue(creation_page: tuple[Page, list[dict]]) -> None:
    page, writes = creation_page
    target = {
        "id": "off-page-audio",
        "library_name": "Audio outside current queue filter",
        "kind": "loudness",
        "status": "running",
        "config": {"file_paths": ["/data/audio/movie.mkv"]},
        "publishers": [],
        "progress": {"processed_items": 1, "total_items": 3, "current_item": "Analysing audio"},
    }
    reads: list[str] = []

    def read_job(route: Route) -> None:
        reads.append(urlparse(route.request.url).path)
        _fulfill_json(route, target)

    page.route("**/api/jobs/off-page-audio", read_job)
    page.route("**/api/jobs/off-page-audio/logs**", lambda route: _fulfill_json(route, {"logs": [], "total_lines": 0}))
    page.route("**/api/jobs/off-page-audio/files?**", lambda route: _fulfill_json(route, {"files": [], "total": 0}))
    worker = {
        "worker_id": 12,
        "slot_number": 1,
        "worker_type": "CPU",
        "worker_name": "CPU Worker 1",
        "status": "processing",
        "job_id": "off-page-audio",
        "job_kind": "loudness",
        "current_title": "Audio movie",
        "current_file": "/data/audio/movie.mkv",
    }
    # From the workers API, so a late answer to the page's own reads can't remove the card before the click.
    page.route("**/api/jobs/workers", lambda route: _fulfill_json(route, {"workers": [worker]}))
    page.reload()
    page.locator('[data-worker-job][data-job-id="off-page-audio"]').click()
    expect(page.locator("#logsModal")).to_be_visible()
    expect(page.locator("#logsModalHeader")).to_contain_text(target["library_name"])
    expect(page.locator("#logsAutoScroll")).to_be_checked()
    page.locator("#filesTab").click()
    page.locator("#fileResultsView").select_option("requested")
    expect(page.locator("#fileResultsBody code")).to_have_text("/data/audio/movie.mkv")
    assert reads and set(reads) == {"/api/jobs/off-page-audio"}
    assert page.evaluate("logsRefreshInterval !== null")
    expect(page.locator("#job-row-off-page-audio")).to_have_count(0)
    assert writes == []


def test_files_footer_refreshes_files_and_logs_actions_return_on_logs(
    creation_page: tuple[Page, list[dict]],
) -> None:
    page, writes = creation_page
    page.set_viewport_size({"width": 390, "height": 844})
    file_reads: list[dict] = []
    page.route("**/api/jobs/footer-job/logs**", lambda route: _fulfill_json(route, {"logs": [], "total_lines": 0}))

    def files(route: Route) -> None:
        file_reads.append(parse_qs(urlparse(route.request.url).query))
        _fulfill_json(route, {"files": [], "total": 0, "filtered_count": 0, "total_pages": 1})

    page.route("**/api/jobs/footer-job/files?**", files)
    show_queue(page, [_job("footer-job", library_name="Movies")])
    open_job_from_row(page, "footer-job")
    page.locator("#filesTab").click()
    modal = page.locator("#logsModal")
    footer = modal.locator(".modal-footer")
    expect(footer).to_have_attribute("data-tab", "files")
    files_refresh = modal.get_by_role("button", name="Refresh files", exact=True)
    expect(files_refresh).to_be_visible()
    expect(footer.get_by_role("button", name="Close", exact=True)).to_be_visible()
    for label in ("Copy", "Download", "Refresh"):
        expect(footer.get_by_role("button", name=label, exact=True)).to_have_count(0)
    expect(page.locator("#fileResultsBody")).to_contain_text("No matching files")
    initial_reads = len(file_reads)
    with page.expect_response(lambda response: "/api/jobs/footer-job/files?" in response.url):
        files_refresh.click()
    assert len(file_reads) == initial_reads + 1
    assert all(read.get("page") == ["1"] and read.get("per_page") == ["100"] for read in file_reads)
    assert footer.bounding_box()["height"] < 100
    page.locator("#logsTab").click()
    expect(footer).to_have_attribute("data-tab", "logs")
    for label in ("Copy", "Download", "Refresh"):
        expect(modal.locator("#logsTabPane").get_by_role("button", name=label, exact=True)).to_be_visible()
    expect(files_refresh).to_be_hidden()
    page.locator("#filesTab").click()
    expect(modal.locator("#logsTabPane")).to_be_hidden()
    assert writes == []


@pytest.mark.parametrize("width", [1440, 390])
def test_manifest_requested_paths_page_search_error_and_stale_response(creation_page, width):
    page, writes = creation_page
    page.set_viewport_size({"width": width, "height": 900})
    paths = [f"/data/item-{index:04}.mkv" for index in range(1001)]
    damaged = [False]
    page.route("**/api/jobs/*/logs**", lambda route: _fulfill_json(route, {"logs": [], "total_lines": 0}))

    def files(route):
        args = parse_qs(urlparse(route.request.url).query)
        if args.get("view") != ["requested"]:
            _fulfill_json(route, {"files": [], "total": 0})
            return
        if damaged[0]:
            route.fulfill(
                status=503, content_type="application/json", body='{"error":"Could not read requested paths"}'
            )
            return
        search = args.get("search", [""])[0].lower()
        matches = [path for path in paths if search in path.lower()]
        per_page = int(args.get("per_page", [100])[0])
        total_pages = max(1, (len(matches) + per_page - 1) // per_page)
        number = min(int(args.get("page", [1])[0]), total_pages)
        offset = (number - 1) * per_page
        _fulfill_json(
            route,
            {
                "files": [{"file": path} for path in matches[offset : offset + per_page]],
                "page": number,
                "total_pages": total_pages,
                "total": len(paths),
                "filtered_count": len(matches),
            },
        )

    page.route("**/api/jobs/*/files?**", files)
    config = {"file_paths": [], "file_paths_ref": "input.json", "file_paths_count": 1001}
    job = _job("manifest-paths", library_name="Loudness library", kind="loudness", status="pending", config=config)
    first_files = {"files": [{"path": path} for path in paths[:5]], "total": 1001}
    page.route("**/api/jobs/manifest-paths/file-list*", lambda route: _fulfill_json(route, first_files))
    show_queue(page, [job])
    page.locator("#job-files-toggle-manifest-paths").click()
    page.locator("#job-detail-manifest-paths").get_by_role("button", name="View all requested paths").click()
    rows = page.locator("#fileResultsBody tr")
    expect(rows).to_have_count(100)
    expect(page.locator("#filePaginationInfo")).to_contain_text("of 1,001 requested paths")
    expect(page.locator("#fileResultsView")).to_be_visible()
    page.locator("#filePaginationControls").get_by_role("button", name="11", exact=True).click()
    expect(rows).to_have_count(1)
    expect(rows.first.locator("code")).to_have_text(paths[-1])
    page.locator("#fileResultsSearch").fill("item-1000")
    expect(page.locator("#filePaginationInfo")).to_contain_text("of 1 requested paths")
    expect(rows.first.locator("code")).to_have_text(paths[-1])
    # Stopped, so the pending job's own refresh can't redraw Try again away before it is clicked.
    page.evaluate("clearInterval(logsRefreshInterval)")
    damaged[0] = True
    page.evaluate("refreshFileResults()")
    expect(page.locator("#fileResultsBody")).to_contain_text("Couldn't load requested paths")
    damaged[0] = False
    page.get_by_role("button", name="Try again", exact=True).click()
    expect(rows.first.locator("code")).to_have_text(paths[-1])
    page.evaluate("""() => {
        const original = apiGet;
        apiGet = url => url.includes('view=requested') ? new Promise(resolve => window.lateRequested = resolve) : original(url);
        refreshFileResults();
    }""")
    page.locator("#fileResultsView").select_option("results")
    expect(page.locator("#fileResultsBody")).to_contain_text("No matching files")
    page.evaluate(
        """() => window.lateRequested({files:[{file:'/data/stale.mkv'}],page:1,total_pages:1,total:1,filtered_count:1})"""
    )
    expect(page.locator("#fileResultsBody")).to_contain_text("No matching files")
    assert writes == []
