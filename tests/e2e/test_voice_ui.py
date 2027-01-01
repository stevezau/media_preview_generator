"""E2E: Plex voice activity in the UI: the server tab and library column, the manual and schedule dialogs,
Library Health, the Job details outcome filter and worker groups.

Every API is mocked with ``page.route``; the tests assert what the page sends and shows.
"""

from __future__ import annotations

import re
import time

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

from ._helpers import (
    _AGENT_BLOCKS,
    _capture_schedule_writes,
    _job,
    _mock_server_page,
    _open_manual,
    _open_new_schedule,
    _open_tab,
    _paste_paths,
    _plex_markers_on,
    _plex_ready_details,
    _plex_server,
    _save_and_read_put,
    _save_schedule,
    _seed_servers_for_schedule_modal,
    _status,
    _switch_tab,
    open_worker_groups_settings,
)
from ._mocks import _fulfill_json

pytestmark = pytest.mark.e2e


def _voice_plex(voice: dict | None = None) -> dict:
    server = _plex_server(_plex_markers_on())
    server["voice"] = voice or {"enabled": False, "library_ids": None}
    return server


def _open_voice(page: Page, app_url: str, server: dict) -> None:
    _mock_server_page(page, server, _status(server, "ready", details=_plex_ready_details()))
    _open_tab(page, app_url, server, tab="processing")


@pytest.mark.parametrize(("agent", "through_a_node"), _AGENT_BLOCKS)
def test_the_node_version_line_follows_how_plex_is_reached(
    authed_page: Page, app_url: str, agent: dict | None, through_a_node: bool
) -> None:
    server = _voice_plex()
    if agent is not None:
        server["markers"]["plex"]["agent"] = agent
    _open_voice(authed_page, app_url, server)
    expect(authed_page.locator("#voiceEnabled")).to_be_visible()
    hint = authed_page.locator("#voiceHelperHint")
    if through_a_node:
        expect(hint).to_be_visible()
        expect(hint).to_contain_text("1.3.0 or newer")
    else:
        expect(hint).to_be_hidden()


def test_server_tab_saves_and_reloads(authed_page: Page, app_url: str) -> None:
    page = authed_page
    _open_voice(page, app_url, _voice_plex())
    expect(page.locator("#edit-tab-voice")).to_be_visible()
    expect(page.locator("#edit-tab-voice")).to_contain_text("Voice activity")
    expect(page.locator("#voiceEnabled")).not_to_be_checked()
    _switch_tab(page, "libraries")
    expect(page.locator("#editLibraryTable th.voice-lib-col")).to_be_hidden()
    _switch_tab(page, "processing")
    page.locator("label[for='voiceEnabled']").click()
    _switch_tab(page, "libraries")
    expect(page.locator("#editLibraryTable th.voice-lib-col")).to_be_visible()
    expect(page.locator("#editLibraryTable th.voice-lib-col")).to_contain_text("Voice")
    # Movie and TV libraries start on.
    for lib_id in ("1", "2", "3"):
        expect(page.locator(f"#editLibraryList .voice-lib-toggle[data-id='{lib_id}']")).to_be_checked()
    page.locator("#editLibraryList .voice-lib-toggle[data-id='3']").click()
    body = _save_and_read_put(page, "plex-1")
    assert body["voice"] == {"enabled": True, "library_ids": ["1", "2"]}
    assert body["loudness"] == {"enabled": False, "library_ids": None}

    # A stored choice comes back as it was saved.
    stored = {"enabled": True, "library_ids": ["2"]}
    _open_voice(page, app_url, _voice_plex(stored))
    expect(page.locator("#voiceEnabled")).to_be_checked()
    _switch_tab(page, "libraries")
    expect(page.locator("#editLibraryList .voice-lib-toggle[data-id='2']")).to_be_checked()
    expect(page.locator("#editLibraryList .voice-lib-toggle[data-id='1']")).not_to_be_checked()
    body = _save_and_read_put(page, "plex-1")
    assert body["voice"] == stored


def test_manual_modal_starts_voice_job(creation_page) -> None:
    page, writes = creation_page
    _open_manual(page, "manualKindVoice")
    card = page.locator("#manualTriggerModal .ov-tcard[data-kind='voice']")
    expect(card).to_contain_text("Plex voice activity")
    # Bootstrap's tooltip moves the title into data-bs-original-title and adds "Click for more."
    expect(card.locator(".info-icon")).to_have_attribute(
        "data-bs-original-title",
        re.compile(r"^About Plex voice activity"),
    )
    detail = page.locator("#infoManualVoiceTpl").evaluate("tpl => tpl.content.textContent")
    assert "Plex Pass users can then turn on Auto-Sync Subtitles." in detail
    expect(page.locator("#manualKindHelp")).to_have_text("Speech map for subtitle auto-sync, stored in Plex.")
    expect(page.locator("#manualStartLabel")).to_have_text("Start voice activity job")
    expect(page.locator("#manualPriority")).to_have_value("3")
    _paste_paths(page, "/data/Movies/A.mkv")
    page.locator("#manualStartButton").click()
    expect(page.locator("#manualTriggerModal")).to_be_hidden()
    assert writes == [
        {"path": "/api/voice/jobs", "body": {"file_paths": ["/data/Movies/A.mkv"], "priority": 3}},
    ]


def test_schedule_offers_voice(authed_page: Page, app_url: str) -> None:
    page = authed_page
    _seed_servers_for_schedule_modal(page)
    captured = _capture_schedule_writes(page, [])
    _open_new_schedule(page, app_url)
    expect(page.locator("#scheduleKindVoice")).not_to_be_checked()
    expect(page.locator("#scheduleKindVoiceInfo")).to_have_attribute("data-bs-toggle", "tooltip")
    expect(page.locator(".ov-tcard[data-kind='voice'] .ov-tp").first).to_have_text(
        "Speech map for subtitle auto-sync, stored in Plex."
    )
    page.locator("#scheduleName").fill("Voice nightly")
    page.locator("#scheduleKindVoice").check()
    page.locator("#scheduleKindPreviews").uncheck()
    expect(page.locator("#scheduleSummary .ov-task")).to_have_text(["Plex voice activity"])
    expect(page.locator("#scheduleSortByGroup")).to_be_visible()
    page.locator("#scheduleSortBy").select_option("random")
    _save_schedule(page, "/api/schedules")
    assert captured[0][1]["config"] == {
        "job_kinds": ["voice"],
        "job_type": "full_library",
        "sort_by": "random",
        "added_filter": "all",
    }


def _voice_health(server_id: str = "e2e-plex", server_type: str = "plex") -> ServerResult:
    voice = (
        Cell(CellState.COUNTED, total=10, done=4)
        if server_type == "plex"
        else Cell(CellState.NOT_APPLICABLE, reason="Plex only")
    )
    library = LibraryResult(
        library_id="1",
        name="Movies",
        kind="movie",
        total=10,
        cells={
            Feature.PREVIEWS: Cell(CellState.COUNTED, total=10, done=10),
            Feature.VOICE: voice,
        },
    )
    todo = [
        TodoFile(Feature.VOICE, f"/media/Movies/V{i}/V{i}.mkv", f"V{i}", library_id="1")
        for i in range(1, 7)
        if server_type == "plex"
    ]
    return ServerResult(
        server_id=server_id,
        name=server_type.title(),
        type=server_type,
        libraries=[library],
        todo=todo,
        access="Reads Plex's database directly",
        checked_at=time.time() - 120,
        duration_s=3,
    )


@pytest.fixture
def seeded_voice_health(health_store: HealthStore) -> HealthStore:
    health_store.replace_server(_voice_health())
    return health_store


def test_library_health_voice_column_and_start(
    authed_page: Page, app_url: str, seeded_voice_health: HealthStore
) -> None:
    page = authed_page
    bodies: list[dict] = []

    def capture(route) -> None:
        bodies.append(route.request.post_data_json)
        route.fulfill(status=201, json={"id": "x"})

    page.route(
        re.compile(r".*/api/voice/jobs$"),
        lambda route: capture(route) if route.request.method == "POST" else route.continue_(),
    )
    page.goto(f"{app_url}/library-health")
    head = page.locator(".lh-table thead")
    expect(head).to_contain_text("Voice")
    cell = page.locator("td[data-label='Voice']")
    expect(cell).to_contain_text("4 of 10 done")
    cell.get_by_role("button", name="6 to do").click()
    modal = page.locator("#lhFilesModal")
    expect(modal.locator("#lhFilesTitle")).to_have_text("Movies · Voice")
    modal.get_by_role("button", name=re.compile("^Start voice activity job")).click()
    modal.get_by_role("button", name="Start", exact=True).click()
    expect(page.locator("#toastNotification")).to_contain_text("Job started")
    assert len(bodies) == 1
    assert len(bodies[0]["file_paths"]) == 6

    # A server that isn't Plex says so in the column.
    seeded_voice_health.replace_server(_voice_health("e2e-jf", "jellyfin"))
    page.goto(f"{app_url}/library-health")
    expect(page.locator(".lh-server", has_text="Jellyfin").locator("td[data-label='Voice']")).to_have_text("Plex only")

    # The finished column reads "All analysed".
    done = _voice_health()
    done.libraries[0].cells[Feature.VOICE] = Cell(CellState.COUNTED, total=10, done=10)
    done.todo = []
    seeded_voice_health.replace_server(done)
    seeded_voice_health.remove_missing_servers({"e2e-plex"})
    page.goto(f"{app_url}/library-health")
    expect(page.locator(".lh-server", has_text="Plex").locator("td[data-label='Voice']")).to_contain_text(
        "All analysed"
    )


def test_job_details_outcome_filter(dashboard) -> None:
    job = _job(
        "7c1f09aa-0000-4000-8000-0000000000aa",
        library_name="Plex voice activity: All Libraries",
        kind="voice",
        priority=3,
        config={"kind": "voice", "source": "manual", "libraries": [], "file_paths": []},
        progress={"outcome": {"voice_written": 5, "voice_up_to_date": 2}},
    )
    page = dashboard([job])
    page.route("**/api/jobs/*/logs**", lambda r: _fulfill_json(r, {"logs": [], "total_lines": 0}))
    page.route(
        "**/api/jobs/*/files**",
        lambda r: _fulfill_json(
            r,
            {
                "files": [],
                "page": 1,
                "total_pages": 1,
                "filtered_count": 0,
                "total": 0,
                "processed_total": 0,
                "list_truncated": False,
            },
        ),
    )
    expect(page.locator(f"#job-row-{job['id']}")).to_be_visible(timeout=5000)
    expect(page.locator(f"#job-row-{job['id']}")).to_contain_text("Plex voice activity")
    page.locator(f'#job-row-{job["id"]} button[aria-label="View logs"]').click()
    expect(page.locator("#logsModal")).to_be_visible(timeout=3000)
    page.locator("#filesTab").click()
    visible = page.locator("#fileOutcomeFilter option").evaluate_all(
        "opts => opts.filter(o => !o.hidden && !o.disabled).map(o => o.value)"
    )
    assert visible == [
        "",
        "voice_written",
        "voice_up_to_date",
        "voice_not_in_library",
        "voice_waiting",
        "voice_no_owners",
        "voice_skipped",
        "voice_left_to_job",
        "failed",
        "partly_failed",
        "skipped_file_not_found",
        "skipped_source_gone",
    ]
    with page.expect_request(re.compile(r".*/api/jobs/.*/files\?.*outcome=voice_written")):
        page.locator("#fileOutcomeFilter").select_option(label="Voice activity written")


def test_a_finished_voice_job_names_its_outcomes(dashboard) -> None:
    job = _job(
        "7c1f09aa-0000-4000-8000-0000000000ab",
        library_name="Plex voice activity: All Libraries",
        kind="voice",
        status="completed",
        config={"kind": "voice", "source": "manual", "libraries": [], "file_paths": []},
        progress={"outcome": {"voice_written": 5, "voice_no_owners": 2}},
    )
    page = dashboard([job])
    row = page.locator(f"#job-row-{job['id']}")
    expect(row).to_be_visible(timeout=5000)

    badge = row.locator(".status-dot")
    tooltip = badge.get_attribute("data-bs-original-title") or badge.get_attribute("title") or ""
    assert "Voice activity written: 5" in tooltip, tooltip
    row.locator(".queue-job-main button").first.click()
    expect(page.locator(f"#queue-publishers-{job['id']}")).to_contain_text("No server with Voice activity on")


def test_worker_group_cpu_only(authed_page: Page, app_url: str, group_api: dict) -> None:
    group_api["state"]["groups"][0]["members"][0]["job_types"] = ["voice"]
    open_worker_groups_settings(authed_page, app_url)
    page = authed_page
    page.locator('[data-edit="cpu-night"]').click()
    voice = page.locator('[data-member="m-cpu"] .jchip[data-kind="voice"]')
    expect(voice).to_be_enabled()
    expect(voice).to_have_attribute("aria-pressed", "true")
    page.locator('[data-member="m-cpu"] [data-pick]').select_option("nvidia0")
    expect(voice).to_be_disabled()
    expect(voice).to_have_attribute("aria-pressed", "false")
    expect(page.locator('[data-member="m-cpu"]')).to_contain_text("Voice activity removed: it runs on CPU only.")
    page.locator("#workerGroupApply").click()
    expect(page.locator("#workerGroupMessage")).to_have_text("NVIDIA card: choose at least one job type.")
    assert not group_api["writes"]
