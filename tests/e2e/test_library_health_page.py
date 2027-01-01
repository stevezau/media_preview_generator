"""E2E: Tools -> Library Health renders a stored check, lists to-do files, and opens the Plex fix dialog."""

from __future__ import annotations

import re
import time
from urllib.parse import quote

import pytest
from playwright.sync_api import Page, expect

from media_preview_generator.library_health.models import (
    Cell,
    CellState,
    Feature,
    LibraryResult,
    ServerResult,
    TodoFile,
)
from media_preview_generator.library_health.store import HealthStore

from ._helpers import expect_modal_shown, wait_until, watch_modal_shown

TODO_PATHS = [f"/media/Movies/Film {n}/Film {n}.mkv" for n in (1, 2, 3)]


def _result() -> ServerResult:
    movies = LibraryResult(
        library_id="1",
        name="Movies",
        kind="movie",
        total=10,
        cells={
            Feature.PREVIEWS: Cell(CellState.COUNTED, total=10, done=7, not_showing=3),
            Feature.LOUDNESS: Cell(CellState.COUNTED, total=10, done=2),
            Feature.INTRO: Cell(CellState.NOT_APPLICABLE, reason="Not used for films"),
            Feature.CREDITS: Cell(CellState.OFF, reason="Off for this library"),
        },
    )
    todo = [TodoFile(Feature.PREVIEWS, path, f"Film {i}", library_id="1") for i, path in enumerate(TODO_PATHS, 1)]
    todo += [
        TodoFile(Feature.PREVIEWS, f"/media/Movies/Shown {i}/Shown {i}.mkv", f"Shown {i}", f"{i}", True, "1")
        for i in range(1, 4)
    ]
    return ServerResult(
        server_id="e2e-plex",
        name="Plex",
        type="plex",
        libraries=[movies],
        todo=todo,
        access="Reads Plex's database directly",
        checked_at=time.time() - 120,
        duration_s=12,
    )


@pytest.fixture
def seeded_health(health_store: HealthStore) -> HealthStore:
    health_store.replace_server(_result())
    return health_store


@pytest.mark.e2e
class TestLibraryHealthPage:
    def test_card_renders_every_cell_state(self, authed_page: Page, app_url: str, seeded_health) -> None:
        authed_page.goto(f"{app_url}/library-health")

        card = authed_page.locator(".lh-server")
        expect(card).to_be_visible()
        expect(card).to_contain_text("Plex")
        expect(card).to_contain_text("10 files · 1 library")
        expect(card).to_contain_text("Reads Plex's database directly")
        expect(card.get_by_role("button", name="3 to do")).to_be_visible()
        expect(card.get_by_role("button", name="8 to do")).to_be_visible()
        expect(card).to_contain_text("Not used for films")
        expect(card).to_contain_text("Off for this library")
        expect(card.get_by_role("link", name="Change in Servers")).to_have_attribute("href", "/servers")
        expect(authed_page.locator("#lhSide")).to_contain_text("Last checked")
        expect(authed_page.locator("#lhSide").get_by_role("button", name="Check again")).to_be_visible()
        expect(authed_page.get_by_role("button", name="3 not showing in Plex")).to_be_visible()
        expect(authed_page.get_by_role("progressbar")).to_have_count(0)
        # Each info button says which column or setting it is about.
        for subject in ("Previews", "Loudness", "Intro", "Credits", "the nightly check time"):
            expect(authed_page.get_by_role("button", name=f"About {subject}", exact=True)).to_be_visible()

    def test_the_page_fits_a_phone_with_an_address_in_an_error(
        self, authed_page: Page, app_url: str, health_store: HealthStore
    ) -> None:
        error = f"500 Server Error for url: http://plex.example:32400/library/sections/1/all?{'type=1&' * 40}"
        result = _result()
        result.error = error
        result.libraries[0].cells[Feature.CREDITS] = Cell(CellState.ERROR, reason=error)
        health_store.replace_server(result)
        authed_page.set_viewport_size({"width": 390, "height": 844})

        authed_page.goto(f"{app_url}/library-health")

        expect(authed_page.locator(".lh-server")).to_contain_text("type=1&type=1")
        assert authed_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    def test_empty_library_says_no_files_instead_of_all_done(
        self, authed_page: Page, app_url: str, seeded_health: HealthStore
    ) -> None:
        result = _result()
        result.libraries.append(
            LibraryResult(
                library_id="2",
                name="Empty",
                kind="movie",
                total=0,
                cells={
                    Feature.PREVIEWS: Cell(CellState.COUNTED),
                    Feature.LOUDNESS: Cell(CellState.COUNTED),
                    Feature.INTRO: Cell(CellState.NOT_APPLICABLE, reason="Not used for films"),
                    Feature.CREDITS: Cell(CellState.COUNTED),
                },
            )
        )
        result.duration_s = 0.2
        seeded_health.replace_server(result)

        authed_page.goto(f"{app_url}/library-health")

        row = authed_page.locator(".lh-table tbody tr", has_text="Empty")
        expect(row).to_contain_text("No files")
        expect(row).not_to_contain_text("All made")
        expect(row).not_to_contain_text("All checked")
        expect(authed_page.locator("#lhSide")).to_contain_text("took under 1 s")

    def test_todo_number_opens_file_list_with_inspector_links(
        self, authed_page: Page, app_url: str, seeded_health
    ) -> None:
        authed_page.goto(f"{app_url}/library-health")
        authed_page.locator(".lh-server").get_by_role("button", name="3 to do").click()

        modal = authed_page.locator("#lhFilesModal")
        expect(modal).to_be_visible()
        expect(modal.locator("#lhFilesTitle")).to_have_text("Movies · Previews")
        rows = modal.locator(".lh-file")
        expect(rows).to_have_count(3)
        links = modal.get_by_role("link", name=re.compile("^Open in the Inspector: "))
        for index, path in enumerate(TODO_PATHS):
            href = links.nth(index).get_attribute("href")
            assert href is not None and href.startswith("/inspector?path=")
            assert href == f"/inspector?path={quote(path, safe='')}"
        expect(modal.get_by_role("button", name="Start preview job for these 3 files")).to_be_visible()

    def test_one_file_to_do_says_file_not_files(self, authed_page: Page, app_url: str, seeded_health) -> None:
        result = _result()
        result.libraries[0].cells[Feature.VOICE] = Cell(CellState.COUNTED, total=10, done=9)
        result.todo.append(TodoFile(Feature.VOICE, TODO_PATHS[0], "Film 1", library_id="1"))
        seeded_health.replace_server(result)
        authed_page.goto(f"{app_url}/library-health")
        authed_page.locator(".lh-server").get_by_role("button", name="1 to do").click()

        modal = authed_page.locator("#lhFilesModal")
        expect(modal.locator("#lhFilesCount")).to_have_text("1 file")
        start = modal.get_by_role("button", name="Start voice activity job for this file")
        start.click()
        expect(modal.locator("#lhFilesConfirmText")).to_have_text("Start a voice activity job for 1 file in Movies?")

    def test_not_showing_note_lists_the_three_files(self, authed_page: Page, app_url: str, seeded_health) -> None:
        authed_page.goto(f"{app_url}/library-health")
        authed_page.get_by_role("button", name="3 not showing in Plex").click()

        expect(authed_page.locator("#lhFilesModal .lh-file")).to_have_count(3)
        expect(authed_page.locator("#lhFilesModal")).to_contain_text("Shown 1")

    def test_review_and_fix_opens_the_dialog(self, authed_page: Page, app_url: str, seeded_health) -> None:
        authed_page.goto(f"{app_url}/library-health")
        expect(authed_page.locator(".lh-attn")).to_contain_text("3 previews are made but Plex isn't showing them")
        authed_page.get_by_role("button", name="Review & fix").click()

        dialog = authed_page.locator("#lhFixModal")
        expect(dialog).to_be_visible()
        expect(dialog.locator("#lhFixTitle")).to_have_text("Ask Plex to show 3 previews")
        expect(dialog).to_contain_text("Movies")
        expect(dialog.get_by_role("button", name="Start")).to_be_visible()
        expect(dialog.get_by_role("button", name="Cancel")).to_be_visible()

    def test_a_count_of_one_is_worded_as_one(self, authed_page: Page, app_url: str, seeded_health) -> None:
        result = _result()
        cells = result.libraries[0].cells
        cells[Feature.PREVIEWS] = Cell(CellState.COUNTED, total=10, done=9, not_showing=1)
        cells[Feature.INTRO] = Cell(CellState.COUNTED, total=10, done=1)
        result.todo = [TodoFile(Feature.PREVIEWS, "/media/Movies/Shown 1/Shown 1.mkv", "Shown 1", "1", True, "1")]
        seeded_health.replace_server(result)

        authed_page.goto(f"{app_url}/library-health")

        expect(authed_page.locator(".lh-attn")).to_contain_text("1 preview is made but Plex isn't showing it")
        expect(authed_page.locator(".lh-server")).to_contain_text("1 has an intro")
        authed_page.get_by_role("button", name="Review & fix").click()
        expect(authed_page.locator("#lhFixModal #lhFixTitle")).to_have_text("Ask Plex to show 1 preview")

    def test_intro_and_credits_off_together_show_one_notice(
        self, authed_page: Page, app_url: str, seeded_health: HealthStore
    ) -> None:
        result = _result()
        off = "Intro & Credits is off for this library"
        result.libraries.append(
            LibraryResult(
                library_id="2",
                name="Sports",
                kind="show",
                total=4,
                cells={
                    Feature.PREVIEWS: Cell(CellState.COUNTED, total=4, done=4),
                    Feature.LOUDNESS: Cell(CellState.COUNTED, total=4, done=4),
                    Feature.INTRO: Cell(CellState.OFF, reason=off),
                    Feature.CREDITS: Cell(CellState.OFF, reason=off),
                },
            )
        )
        result.libraries.append(
            LibraryResult(
                library_id="3",
                name="TV Shows",
                kind="show",
                total=5,
                cells={
                    Feature.PREVIEWS: Cell(CellState.COUNTED, total=5, done=5),
                    Feature.LOUDNESS: Cell(CellState.COUNTED, total=5, done=5),
                    Feature.INTRO: Cell(CellState.COUNTED, total=5, done=2, nothing_found=1),
                    Feature.CREDITS: Cell(CellState.COUNTED, total=5, done=5),
                },
            )
        )
        seeded_health.replace_server(result)

        authed_page.goto(f"{app_url}/library-health")

        sports = authed_page.locator(".lh-table tbody tr", has_text="Sports")
        expect(sports.get_by_text(off)).to_have_count(1)
        expect(sports.get_by_role("link", name="Change in Servers")).to_have_count(1)
        expect(sports.locator("td[colspan='2']")).to_have_count(1)
        expect(sports).to_contain_text("4 done")
        tv = authed_page.locator(".lh-table tbody tr", has_text="TV Shows")
        expect(tv.get_by_role("button", name="2 to do")).to_be_visible()
        expect(tv).not_to_contain_text("not checked")
        expect(tv.locator("td[data-label='Intro']")).to_contain_text("2 have an intro · 1 looked, no intro")
        expect(authed_page.locator("#lhLegend")).to_contain_text("Striped: nothing to do")
        expect(authed_page.locator("#lhLegend")).not_to_contain_text("Has it")

    def test_fix_link_from_the_dashboard_opens_the_dialog(self, authed_page: Page, app_url: str, seeded_health) -> None:
        authed_page.goto(f"{app_url}/library-health?fix=e2e-plex")

        expect(authed_page.locator("#lhFixModal")).to_be_visible()
        expect(authed_page.locator("#lhFixTitle")).to_have_text("Ask Plex to show 3 previews")
        assert "fix=" not in authed_page.url

    def test_bell_notice_links_to_review_and_fix(self, authed_page: Page, app_url: str, seeded_health) -> None:
        authed_page.goto(f"{app_url}/")
        authed_page.locator("#notificationBellBtn").click()

        notice = authed_page.locator("#notificationList")
        expect(notice).to_contain_text("3 previews are made but Plex isn't showing them")
        notice.get_by_role("link", name="Review & fix").click()

        expect(authed_page.locator("#lhFixModal")).to_be_visible()
        expect(authed_page.locator("#lhFixTitle")).to_have_text("Ask Plex to show 3 previews")

    def test_no_servers_shows_the_empty_state(self, authed_page: Page, app_url: str) -> None:
        authed_page.goto(f"{app_url}/library-health")

        empty = authed_page.locator(".lh-empty")
        expect(empty).to_contain_text("No media servers set up yet")
        expect(empty.get_by_role("link", name="Set up a server")).to_have_attribute("href", "/servers")
        expect(authed_page.locator("#lhSide").get_by_role("button", name="Check now")).to_be_visible()

    @pytest.mark.parametrize(
        ("first", "other", "held_url", "answer", "said"),
        [
            ("3 to do", "8 to do", r".*/api/jobs/manual$", {"job_id": "x"}, "Job started"),
            # No loudness rows are stored, so the first dialog has nothing to start and would redraw its footer.
            (
                "8 to do",
                "3 to do",
                r".*/api/library-health/files\?.*limit=500.*",
                {"files": [], "total": 0},
                "Nothing left to do",
            ),
        ],
        ids=["job-started", "nothing-to-start"],
    )
    def test_a_late_answer_leaves_the_next_dialog_as_it_is(
        self,
        authed_page: Page,
        app_url: str,
        seeded_health,
        first: str,
        other: str,
        held_url: str,
        answer: dict,
        said: str,
    ) -> None:
        held: list = []
        authed_page.route(re.compile(held_url), lambda route: held.append(route))
        authed_page.goto(f"{app_url}/library-health")
        card = authed_page.locator(".lh-server")
        modal = authed_page.locator("#lhFilesModal")
        watch_modal_shown(authed_page, "lhFilesModal")
        card.get_by_role("button", name=first).click()
        expect_modal_shown(authed_page, "lhFilesModal")
        modal.locator("#lhFilesStart").click()
        modal.get_by_role("button", name="Start", exact=True).click()
        wait_until(authed_page, lambda: held)
        modal.locator(".btn-close").click()
        expect(modal).to_be_hidden()
        watch_modal_shown(authed_page, "lhFilesModal")
        card.get_by_role("button", name=other).click()
        expect_modal_shown(authed_page, "lhFilesModal")
        modal.locator("#lhFilesStart").click()
        question = modal.locator("#lhFilesConfirmText")
        expect(question).to_be_visible()

        held[0].fulfill(status=200, json=answer)
        # The toast shows the late answer has been acted on.
        expect(authed_page.locator("#toastNotification")).to_contain_text(said)

        # A dialog that is being closed loses "show" at once but stays visible while it fades.
        expect(modal).to_have_class(re.compile(r"\bshow\b"))
        expect(question).to_be_visible()

    def test_stale_count_with_no_file_rows_starts_no_job(self, authed_page: Page, app_url: str, seeded_health) -> None:
        # Loudness shows "8 to do" but the store holds no loudness rows: an empty path list would mean "every library".
        posts: list[str] = []
        authed_page.route(
            re.compile(r".*/api/(jobs|loudness/jobs|markers/jobs)(/manual)?$"),
            lambda route: (
                (posts.append(route.request.url), route.abort())
                if route.request.method == "POST"
                else route.continue_()
            ),
        )
        authed_page.goto(f"{app_url}/library-health")
        authed_page.locator(".lh-server").get_by_role("button", name="8 to do").click()
        modal = authed_page.locator("#lhFilesModal")
        modal.get_by_role("button", name="Start loudness job for these 8 files").click()
        expect(modal.locator("#lhFilesConfirmText")).to_have_text("Start a loudness job for 8 files in Movies?")
        modal.get_by_role("button", name="Start", exact=True).click()

        expect(authed_page.locator("#toastNotification")).to_contain_text(
            "Nothing left to do. Run Check again to refresh."
        )
        assert posts == []

    @pytest.mark.parametrize(
        ("todo_count", "row_count", "expect_library_job"),
        [(1000, 1000, False), (1001, 5, True)],
        ids=["at-the-limit-sends-paths", "over-the-limit-sends-library"],
    )
    def test_job_body_switches_from_paths_to_library_at_the_limit(
        self,
        authed_page: Page,
        app_url: str,
        seeded_health: HealthStore,
        todo_count: int,
        row_count: int,
        expect_library_job: bool,
    ) -> None:
        result = _result()
        result.libraries[0].cells[Feature.LOUDNESS] = Cell(CellState.COUNTED, total=todo_count, done=0)
        result.todo = [
            TodoFile(Feature.LOUDNESS, f"/media/Movies/L{i}/L{i}.mkv", f"L{i}", library_id="1")
            for i in range(row_count)
        ]
        seeded_health.replace_server(result)
        bodies: list[dict] = []

        def capture(route) -> None:
            bodies.append(route.request.post_data_json)
            route.fulfill(status=200, json={"job_id": "x"})

        authed_page.route(
            re.compile(r".*/api/loudness/jobs$"),
            lambda route: capture(route) if route.request.method == "POST" else route.continue_(),
        )
        authed_page.goto(f"{app_url}/library-health")
        authed_page.locator(".lh-server").get_by_role("button", name=re.compile(r"^1,?00[01] to do$")).click()
        modal = authed_page.locator("#lhFilesModal")
        modal.get_by_role("button", name=re.compile("^Start loudness job")).click()
        modal.get_by_role("button", name="Start", exact=True).click()

        expect(authed_page.locator("#toastNotification")).to_contain_text("Job started")
        assert len(bodies) == 1
        if expect_library_job:
            assert bodies[0] == {"libraries": [{"server_id": "e2e-plex", "library_id": "1"}]}
        else:
            assert len(bodies[0]["file_paths"]) == todo_count

    def test_saved_result_without_chapters_has_no_chapters_column(
        self, authed_page: Page, app_url: str, seeded_health
    ) -> None:
        authed_page.goto(f"{app_url}/library-health")

        expect(authed_page.locator(".lh-table thead")).to_contain_text("Previews")
        expect(authed_page.locator(".lh-table thead")).not_to_contain_text("Chapters")

    def test_chapters_column_lists_files_and_starts_a_chapter_job(
        self, authed_page: Page, app_url: str, seeded_health: HealthStore
    ) -> None:
        result = _result()
        # 1,500 to do: above the path-job limit, which must not turn a chapter job into a library job.
        result.libraries[0].cells[Feature.CHAPTERS] = Cell(
            CellState.COUNTED, total=1600, done=60, nothing_found=30, cant_do=10
        )
        result.todo += [
            TodoFile(Feature.CHAPTERS, f"/media/Movies/C{i}/C{i}.mkv", f"C{i}", str(100 + i), library_id="1")
            for i in range(3)
        ]
        seeded_health.replace_server(result)
        bodies: list[dict] = []

        def capture(route) -> None:
            bodies.append(route.request.post_data_json)
            route.fulfill(status=202, json={"started": True, "files": 3})

        authed_page.route(
            re.compile(r".*/api/library-health/chapters-job$"),
            lambda route: capture(route) if route.request.method == "POST" else route.continue_(),
        )
        authed_page.goto(f"{app_url}/library-health")

        headers = authed_page.locator(".lh-table thead th")
        expect(headers.nth(1)).to_contain_text("Previews")
        expect(headers.nth(2)).to_contain_text("Chapters")
        cell = authed_page.locator("td[data-label='Chapters']")
        expect(cell).to_contain_text("60 done · 30 have no chapters in the file · 10 can't get thumbnails")
        cell.get_by_role("button", name="1,500 to do").click()
        modal = authed_page.locator("#lhFilesModal")
        expect(modal.locator("#lhFilesTitle")).to_have_text("Movies · Chapters")
        expect(modal.locator(".lh-file")).to_have_count(3)
        modal.get_by_role("button", name="Start chapter thumbnail job for these 1,500 files").click()
        modal.get_by_role("button", name="Start", exact=True).click()

        expect(authed_page.locator("#toastNotification")).to_contain_text("Job started")
        assert bodies == [{"server_id": "e2e-plex", "library_id": "1"}]


@pytest.mark.e2e
def test_a_running_check_updates_in_place_and_is_announced_once(authed_page: Page, app_url: str) -> None:
    payload = {
        "running": {"kind": "check", "server_name": "Home", "done": 1, "total": 10},
        "servers": [],
        "servers_configured": 1,
    }
    authed_page.route("**/api/library-health", lambda route: route.fulfill(json=payload))
    authed_page.goto(f"{app_url}/library-health")
    label = authed_page.locator("#lhProgress .lh-progress-label")
    status = authed_page.locator("#lhStatus")
    expect(label).to_have_text("Home: Checking · 1 of 10")
    expect(status).to_have_text("Checking Home")
    cancel = authed_page.locator("#lhProgress [data-action='cancel']")
    cancel.focus()

    payload["running"]["done"] = 2

    expect(label).to_have_text("Home: Checking · 2 of 10")
    expect(cancel).to_be_focused()
    expect(status).to_have_text("Checking Home")

    payload["running"] = None

    expect(status).to_have_text("Check finished")
    expect(authed_page.locator("#lhProgress .lh-progress")).to_have_count(0)


def _older_result() -> ServerResult:
    result = _result()
    cells = result.libraries[0].cells
    cells[Feature.INTRO] = Cell(CellState.COUNTED, total=10, done=10, older=1)
    cells[Feature.CREDITS] = Cell(CellState.COUNTED, total=200_000, done=199_997, older=63_600)
    return result


@pytest.fixture
def redo_offered(authed_page: Page, app_url: str):
    """The redo POST is answered here; ``older`` and ``redo_running`` are what the page is served."""
    posts: list[dict] = []
    served = {"running": False}
    seeded_older = {"intro": 1, "credits": 63_600}

    def answer_health(route):
        response = route.fetch()
        body = response.json()
        for server in body["servers"]:
            for library in server["libraries"]:
                for feature in ("intro", "credits"):
                    cell = library["cells"].get(feature)
                    if cell is not None:
                        cell["older"] = seeded_older.get(feature, 0)
                        cell["redo_running"] = served["running"]
        route.fulfill(response=response, json=body)

    def answer_redo(route):
        posts.append(route.request.post_data_json)
        served["running"] = True
        route.fulfill(status=202, json={"job_ids": ["j1"]})

    authed_page.route(re.compile(r"/api/library-health$"), answer_health)
    authed_page.route("**/api/results-versions/intro_credits/redo", answer_redo)
    return posts, seeded_older


@pytest.mark.e2e
class TestOlderResults:
    def test_the_line_replaces_all_checked_and_sits_under_to_do(
        self, authed_page: Page, app_url: str, health_store: HealthStore, redo_offered
    ) -> None:
        health_store.replace_server(_older_result())

        authed_page.goto(f"{app_url}/library-health")

        intro = authed_page.locator('.lh-table td[data-label="Intro"]')
        expect(intro.locator(".lh-older")).to_have_text("1 from an earlier version · Redo")
        expect(intro).not_to_contain_text("All checked")
        credits = authed_page.locator('.lh-table td[data-label="Credits"]')
        expect(credits.locator(".lh-older")).to_have_text(re.compile(r"^63,600 from an earlier version · Redo$"))
        order = credits.locator(".lh-cell > *").evaluate_all("els => els.map(e => e.className)")
        assert order[:3] == ["lh-big", "lh-older", "lh-bar"]
        button = credits.get_by_role("button", name="Redo older Intro & Credits results in Movies")
        assert button.bounding_box()["height"] >= 24
        expect(intro.get_by_role("button", name="Redo older Intro & Credits results in Movies")).to_be_visible()

    def test_the_dot_stays_on_the_line_with_redo(
        self, authed_page: Page, app_url: str, health_store: HealthStore, redo_offered
    ) -> None:
        _posts, older = redo_offered
        older["credits"] = 63_593
        health_store.replace_server(_older_result())
        authed_page.set_viewport_size({"width": 1440, "height": 900})

        authed_page.goto(f"{app_url}/library-health")

        line = authed_page.locator('.lh-table td[data-label="Credits"] .lh-older')
        expect(line).to_have_text("63,593 from an earlier version · Redo")
        dot, button = line.evaluate(
            """el => {
                const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
                let node;
                while ((node = walker.nextNode()) && !node.data.includes('·')) {}
                const range = document.createRange();
                range.setStart(node, node.data.indexOf('·'));
                range.setEnd(node, node.data.indexOf('·') + 1);
                return [range.getBoundingClientRect(), el.querySelector('button').getBoundingClientRect()]
                    .map(r => ({ left: r.left, right: r.right, middle: (r.top + r.bottom) / 2,
                                 top: r.top, bottom: r.bottom }));
            }"""
        )
        assert button["top"] < dot["middle"] < button["bottom"], (dot, button)
        assert dot["right"] <= button["left"], (dot, button)

    def test_nothing_older_changes_nothing(
        self, authed_page: Page, app_url: str, health_store: HealthStore, redo_offered
    ) -> None:
        _posts, older = redo_offered
        older.clear()
        health_store.replace_server(_older_result())

        authed_page.goto(f"{app_url}/library-health")

        expect(authed_page.locator('.lh-table td[data-label="Intro"]')).to_contain_text("All checked")
        expect(authed_page.locator(".lh-older")).to_have_count(0)

    def test_redo_posts_the_server_and_library_then_says_redoing(
        self, authed_page: Page, app_url: str, health_store: HealthStore, redo_offered
    ) -> None:
        posts, _older = redo_offered
        health_store.replace_server(_older_result())
        authed_page.goto(f"{app_url}/library-health")

        credits = authed_page.locator('.lh-table td[data-label="Credits"]')
        credits.get_by_role("button", name="Redo older Intro & Credits results in Movies").click()

        expect(credits.locator(".lh-older")).to_have_text("63,600 from an earlier version · Redoing")
        expect(credits.locator(".lh-older button")).to_have_count(0)
        assert posts == [{"server_id": "e2e-plex", "library_id": "1"}]

    def test_the_line_fits_a_phone(
        self, authed_page: Page, app_url: str, health_store: HealthStore, redo_offered
    ) -> None:
        health_store.replace_server(_older_result())
        authed_page.set_viewport_size({"width": 320, "height": 800})

        authed_page.goto(f"{app_url}/library-health")

        expect(authed_page.locator(".lh-older")).to_have_count(2)
        assert authed_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def _new_folders_tip(where: str = "", exclude: str = "", *, one: bool = False) -> str:
    files, them = ("this file", "it") if one else ("these files", "them")
    sentence = f" {where}." if where else ""
    leave_out = f"To leave {them} out, add {exclude} under Edit → Exclude paths. " if exclude else ""
    return (
        f"Jobs skip {files}.{sentence} To include {them}, click Refresh libraries on the server's card on Servers. "
        f"{leave_out}Then click Check again."
    )


@pytest.mark.e2e
def test_files_in_new_folders(authed_page: Page, app_url: str, health_store: HealthStore) -> None:
    result = _result()
    cells = result.libraries[0].cells
    cells[Feature.CREDITS] = Cell(
        CellState.COUNTED,
        total=400,
        done=9,
        not_covered=388,
        not_covered_folders=("/media/.trailer-clips/films",),
    )
    cells[Feature.LOUDNESS] = Cell(
        CellState.COUNTED, total=10, done=9, not_covered=1, not_covered_folders=('/a/"<img src=x>',)
    )
    cells[Feature.VOICE] = Cell(
        CellState.COUNTED,
        total=10,
        done=5,
        not_covered=5,
        not_covered_folders=("/a/b", "/c/d", "/e/f"),
        not_covered_more_folders=True,
    )
    cells[Feature.INTRO] = Cell(
        CellState.ERROR,
        total=10,
        done=8,
        not_covered=2,
        not_covered_folders=("/a/b", "/c/d"),
        reason="db locked",
    )
    cells[Feature.PREVIEWS] = Cell(CellState.COUNTED, total=10, done=7, not_covered=3, not_covered_more_folders=True)
    one_and_more = Cell(
        CellState.COUNTED,
        total=10,
        done=5,
        not_covered=4,
        not_covered_folders=("/a/b",),
        not_covered_more_folders=True,
    )
    result.libraries.append(LibraryResult("2", "Shows", "show", 10, {Feature.PREVIEWS: one_and_more}))
    health_store.replace_server(result)

    authed_page.goto(f"{app_url}/library-health")

    def column(label: str, library: str = "Movies"):
        row = authed_page.locator(".lh-table tbody tr", has_text=library)
        return row.locator(f'td[data-label="{label}"]')

    def expect_tip(label: str, text: str, library: str = "Movies") -> None:
        column(label, library).get_by_role("button", name="About files in new folders").hover()
        expect(authed_page.locator(".tooltip")).to_have_text(text)
        authed_page.mouse.move(0, 0)
        expect(authed_page.locator(".tooltip")).to_have_count(0)

    credits = column("Credits")
    expect(credits.get_by_role("button", name="3 to do")).to_be_visible()
    expect(credits.locator(".lh-new")).to_contain_text("388 in new folders")
    expect(credits.get_by_role("link", name="Change in Servers")).to_have_attribute("href", "/servers")
    loudness = column("Loudness")
    expect(loudness.locator(".lh-new")).to_contain_text("1 in a new folder")
    expect(loudness).not_to_contain_text("All measured")
    expect(column("Voice")).not_to_contain_text("All analysed")
    intro = column("Intro")
    expect(intro.locator(".lh-new")).to_contain_text("2 in new folders")
    expect(intro).to_contain_text("db locked")

    several = "the folders named here"
    expect_tip("Credits", _new_folders_tip("They are in /media/.trailer-clips/films", "that folder"))
    expect_tip("Loudness", _new_folders_tip('It is in /a/"<img src=x>', "that folder", one=True))
    expect_tip("Voice", _new_folders_tip("They are in /a/b, /c/d, /e/f and other folders", several))
    expect_tip("Intro", _new_folders_tip("They are in /a/b and /c/d", several))
    expect_tip("Previews", _new_folders_tip("They are in /a/b and other folders", several), "Shows")
    expect_tip("Previews", _new_folders_tip())
    expect(authed_page.locator(".lh-table img, .tooltip img")).to_have_count(0)
