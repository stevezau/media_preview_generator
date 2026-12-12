"""E2E: Settings → "Intro & Credits" (shared detection settings).

``GET /api/settings`` is mocked with a ``markers`` block and every autosave ``POST /api/settings`` is captured, so each
test asserts the ``markers`` block the page sends. ``/api/markers/sources/usage`` is mocked for the TheIntroDB usage
line.
"""

from __future__ import annotations

import copy
import json
import re
import time
from collections.abc import Callable

import pytest
from playwright.sync_api import Page, Route, expect

from ._mocks import mock_settings_backups, mock_setup_status, mock_system_status

SOURCE_ORDER = ["chapters", "theintrodb", "introdb", "skipdb", "season_audio", "credits_text", "server_markers"]


@pytest.fixture(scope="session", autouse=True)
def _complete_setup(complete_setup) -> None:
    return complete_setup


def _default_markers() -> dict:
    return {
        "detect": {"intro": True, "credits": True, "recap": False},
        "credits_window": {"tv_s": None, "movie_s": None},
        "sources": [
            {"id": "chapters", "enabled": True},
            {"id": "theintrodb", "enabled": False, "api_key": ""},
            {"id": "introdb", "enabled": True},
            {"id": "skipdb", "enabled": True},
            {"id": "season_audio", "enabled": True},
            {"id": "credits_text", "enabled": True},
            {"id": "server_markers", "enabled": True},
        ],
    }


def _settings_body(markers: dict) -> dict:
    return {
        "cpu_threads": 1,
        "thumbnail_interval": 10,
        "thumbnail_quality": 4,
        "tonemap_algorithm": "hable",
        "log_level": "INFO",
        "log_rotation_size": "10 MB",
        "log_retention_count": 5,
        "job_history_days": 31,
        "gpu_config": [],
        "path_mappings": [],
        "exclude_paths": [],
        "media_servers": [],
        "plex_verify_ssl": True,
        "markers": markers,
    }


def _mock_settings(page: Page, body: dict) -> list[dict]:
    """GET returns ``body``; every POST body is captured.

    One handler for both methods: ``mock_settings_get`` + ``capture_settings_save`` each ``continue_()`` the other
    method to the real backend, so registering both would serve the real settings for GET.
    """
    captured: list[dict] = []

    def handler(route: Route) -> None:
        if route.request.method == "POST":
            captured.append(route.request.post_data_json or {})
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"success": True}))
        else:
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/api/settings", handler)
    return captured


def _mock_usage(page: Page, body: object, status: int = 200) -> None:
    def handler(route: Route) -> None:
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    page.route("**/api/markers/sources/usage", handler)


def _mock_local_sources(page: Page, body: object, status: int = 200) -> None:
    def handler(route: Route) -> None:
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    page.route("**/api/markers/sources/local", handler)


AVAILABLE = {
    "season_audio": {"available": True, "ffmpeg": "/usr/lib/jellyfin-ffmpeg/ffmpeg", "message": ""},
    "credits_text": {"available": True, "message": ""},
}


def _open_settings(
    page: Page,
    app_url: str,
    markers: dict,
    usage: object | None = None,
    usage_status: int = 200,
    local: object | None = None,
) -> list[dict]:
    captured = _mock_settings(page, _settings_body(markers))
    mock_setup_status(page, complete=True, plex_authenticated=True)
    mock_system_status(page)
    mock_settings_backups(page)
    _mock_usage(
        page,
        usage
        if usage is not None
        else {"theintrodb": {"day": "2026-09-14", "used": 83, "limit": 500, "has_key": False}},
        usage_status,
    )
    _mock_local_sources(page, local if local is not None else AVAILABLE)
    page.goto(f"{app_url}/settings")
    page.wait_for_load_state("domcontentloaded")
    expect(page.locator("#section-markers")).to_be_visible(timeout=5000)
    # loadSettings() fills job history and Intro & Credits in one synchronous pass, so this value showing means the
    # mocked markers block is applied too (clicking earlier would race the load and be undone by it).
    expect(page.locator("#jobHistoryDays")).to_have_value("31", timeout=5000)
    return captured


def _open_settings_and_wait_for_local(
    page: Page,
    app_url: str,
    markers: dict,
    *,
    local: object | None = None,
    local_status: int = 200,
    local_abort: bool = False,
) -> list[dict]:
    """Like ``_open_settings``, but returns only once ``/api/markers/sources/local`` has actually answered (or
    failed): a bare ``page.goto`` returns as soon as the page's own ``load`` event fires, which can be before that
    fetch (started from a ``DOMContentLoaded`` handler) resolves. The caller still has to assert the row's resulting
    state itself — this only removes the race against the fetch settling.
    """
    captured = _mock_settings(page, _settings_body(markers))
    mock_setup_status(page, complete=True, plex_authenticated=True)
    mock_system_status(page)
    mock_settings_backups(page)
    _mock_usage(page, {"theintrodb": {"day": "2026-09-14", "used": 83, "limit": 500, "has_key": False}})
    if local_abort:
        page.route("**/api/markers/sources/local", lambda route: route.abort())
        with page.expect_event("requestfailed", lambda r: "/api/markers/sources/local" in r.url):
            page.goto(f"{app_url}/settings")
    else:
        _mock_local_sources(page, local if local is not None else AVAILABLE, local_status)
        with page.expect_response(lambda r: "/api/markers/sources/local" in r.url):
            page.goto(f"{app_url}/settings")
    page.wait_for_load_state("domcontentloaded")
    expect(page.locator("#section-markers")).to_be_visible(timeout=5000)
    expect(page.locator("#jobHistoryDays")).to_have_value("31", timeout=5000)
    return captured


def _wait_for_post(page: Page, captured: list[dict], predicate: Callable[[dict], bool], timeout_s: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for body in reversed(captured):
            if "markers" in body and predicate(body["markers"]):
                return body["markers"]
        page.wait_for_timeout(100)
    raise AssertionError(
        f"no POST /api/settings matched; last markers sent: {[b.get('markers') for b in captured][-1:]}"
    )


def _is_one_line(locator) -> bool:
    return locator.evaluate(
        "el => el.getBoundingClientRect().height < parseFloat(getComputedStyle(el).lineHeight) * 1.5"
    )


def _template_text(page: Page, template_id: str) -> str:
    return page.evaluate(f"document.getElementById('{template_id}').content.textContent.trim()")


def _source_ids(page: Page) -> list[str]:
    return page.locator("#markersSourceList .markers-source").evaluate_all("els => els.map((el) => el.dataset.id)")


@pytest.mark.e2e
class TestIntroCreditsSettings:
    def test_defaults_render(self, authed_page: Page, app_url: str) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        expect(authed_page.locator('a[href="#section-markers"]')).to_be_visible()
        expect(authed_page.locator("#markersDetectIntro")).to_be_checked()
        expect(authed_page.locator("#markersDetectCredits")).to_be_checked()
        expect(authed_page.locator("#markersDetectRecap")).not_to_be_checked()
        expect(authed_page.locator("#markersHowItDecides")).to_be_visible()
        expect(authed_page.locator("#markersCreditsWindowTv")).to_have_value("", timeout=5000)
        assert _source_ids(authed_page) == SOURCE_ORDER
        theintrodb = authed_page.locator("#markersSourceList .markers-source[data-id='theintrodb']")
        expect(theintrodb.locator(".markers-source-enabled")).not_to_be_checked()
        expect(authed_page.locator("#markersTheIntroDbKey")).to_have_attribute("type", "password")
        expect(authed_page.locator("#markersTheIntroDbKey")).to_have_attribute("placeholder", "(optional)")
        # Every source row explains itself.
        expect(authed_page.locator("#markersSourceList .markers-source .info-icon")).to_have_count(7)
        expect(authed_page.locator("#markersSourceList")).to_contain_text("Second opinion, never copied as-is")

    def test_local_sources_round_trip_their_stored_values(self, authed_page: Page, app_url: str) -> None:
        markers = _default_markers()
        by_id = {s["id"]: s for s in markers["sources"]}
        by_id["season_audio"]["enabled"] = False
        by_id["credits_text"]["enabled"] = True
        # Stored order puts the two local sources first.
        markers["sources"] = [by_id["credits_text"], by_id["season_audio"]] + [
            s for s in markers["sources"] if s["id"] not in ("credits_text", "season_audio")
        ]
        captured = _open_settings(authed_page, app_url, markers)
        expect(
            authed_page.locator("#markersSourceList .markers-source[data-id='season_audio'] .markers-source-enabled")
        ).not_to_be_checked()

        authed_page.locator("label[for='markersDetectRecap']").click()
        sent = _wait_for_post(authed_page, captured, lambda m: m["detect"]["recap"] is True)
        assert sent["sources"] == markers["sources"]

    def test_season_audio_note_is_one_line_with_its_cost_in_the_info_dialog(
        self, authed_page: Page, app_url: str
    ) -> None:
        _open_settings_and_wait_for_local(authed_page, app_url, _default_markers())
        row = authed_page.locator("#markersSourceList .markers-source[data-id='season_audio']")
        note = row.locator(".markers-source-note")
        expect(note).to_have_text("Matches a season's shared theme · CPU")
        assert _is_one_line(note)
        assert _template_text(authed_page, "infoSeasonAudioTpl") == (
            "Finds intros by matching the theme tune across a season's episodes, even for shows no database has. Uses the CPU."
        )
        expect(row.locator(".info-icon")).to_have_attribute("data-explain-template", "infoSeasonAudioTpl")

    def test_no_source_is_coming_soon(self, authed_page: Page, app_url: str) -> None:
        _open_settings_and_wait_for_local(authed_page, app_url, _default_markers())
        expect(authed_page.locator("#markersSourceList .markers-source-soon-badge")).to_have_count(0)
        expect(authed_page.locator("#markersSourceList .markers-source-soon")).to_have_count(0)
        for source_id in SOURCE_ORDER:
            switch = authed_page.locator(
                f"#markersSourceList .markers-source[data-id='{source_id}'] .markers-source-enabled"
            )
            expect(switch).to_be_enabled()

    def test_credit_text_is_switchable_and_says_when_it_is_used(self, authed_page: Page, app_url: str) -> None:
        captured = _open_settings_and_wait_for_local(authed_page, app_url, _default_markers())
        row = authed_page.locator("#markersSourceList .markers-source[data-id='credits_text']")
        expect(row.locator(".markers-source-unavailable")).to_be_hidden()
        expect(row.locator(".markers-source-reason")).to_be_hidden()
        note = row.locator(".markers-source-note")
        expect(note).to_have_text("Reads the end of the file · GPU or CPU")
        assert _is_one_line(note)
        # The cost detail moved behind the info icon's dialog, not away.
        assert _template_text(authed_page, "infoCreditTextTpl") == (
            "Uses the GPU when that is faster, otherwise the CPU. Slower on 4K without a GPU."
        )
        expect(row.locator(".info-icon")).to_have_attribute("data-explain-template", "infoCreditTextTpl")
        tooltip = row.locator(".info-icon").evaluate(
            "el => el.getAttribute('data-bs-original-title') || el.getAttribute('title')"
        )
        assert tooltip == (
            "Reads the credit roll on screen near the end of the file. Used on its own for credits, and to correct a "
            "credits chapter's start. Click for more."
        )
        row.locator(".markers-source-enabled").click()
        sent = _wait_for_post(
            authed_page,
            captured,
            lambda m: next(s for s in m["sources"] if s["id"] == "credits_text")["enabled"] is False,
        )
        assert [s["id"] for s in sent["sources"]] == SOURCE_ORDER

    def test_credit_text_unavailable_says_why_and_keeps_the_stored_choice(
        self, authed_page: Page, app_url: str
    ) -> None:
        reason = (
            "Needs the text detection model, which the Docker image includes; it isn't at "
            "/app/models/ch_PP-OCRv4_det_infer.onnx"
        )
        local = {**AVAILABLE, "credits_text": {"available": False, "message": reason}}
        captured = _open_settings_and_wait_for_local(authed_page, app_url, _default_markers(), local=local)
        row = authed_page.locator("#markersSourceList .markers-source[data-id='credits_text']")
        expect(row.locator(".markers-source-unavailable")).to_have_text("Not available", timeout=5000)
        expect(row.locator(".markers-source-reason")).to_have_text(reason)
        expect(row.locator(".markers-source-enabled")).to_be_checked()
        season = authed_page.locator("#markersSourceList .markers-source[data-id='season_audio']")
        expect(season.locator(".markers-source-unavailable")).to_be_hidden()
        authed_page.locator("label[for='markersDetectRecap']").click()
        sent = _wait_for_post(authed_page, captured, lambda m: m["detect"]["recap"] is True)
        assert next(s for s in sent["sources"] if s["id"] == "credits_text")["enabled"] is True

    @pytest.mark.parametrize(
        ("unknown", "unavailable"), [("season_audio", "credits_text"), ("credits_text", "season_audio")]
    )
    def test_a_check_that_couldnt_run_leaves_its_row_while_the_other_says_why(
        self, authed_page: Page, app_url: str, unknown: str, unavailable: str
    ) -> None:
        # GET /api/markers/sources/local answers "available": null for a check that raised (not known either way).
        reason = "Needs ONNX Runtime and OpenCV, which the Docker image includes; they aren't installed here"
        local = {
            "season_audio": {
                "available": None,
                "ffmpeg": None,
                "message": "Couldn't check whether season audio can run here",
            },
            "credits_text": {"available": None, "message": "Couldn't check whether credit text can run here"},
        }
        local[unavailable] = {**local[unavailable], "available": False, "message": reason}
        _open_settings_and_wait_for_local(authed_page, app_url, _default_markers(), local=local)

        changed = authed_page.locator(f"#markersSourceList .markers-source[data-id='{unavailable}']")
        expect(changed.locator(".markers-source-unavailable")).to_be_visible(timeout=5000)
        expect(changed.locator(".markers-source-reason")).to_have_text(reason)
        left = authed_page.locator(f"#markersSourceList .markers-source[data-id='{unknown}']")
        expect(left.locator(".markers-source-unavailable")).to_be_hidden()
        expect(left.locator(".markers-source-reason")).to_be_hidden()
        expect(left.locator(".markers-source-reason")).to_have_text("")
        expect(left.locator(".markers-source-enabled")).to_be_checked()

    def test_an_answer_without_credit_text_leaves_its_row_as_is(self, authed_page: Page, app_url: str) -> None:
        # An app one version behind answers season audio only.
        _open_settings_and_wait_for_local(
            authed_page, app_url, _default_markers(), local={"season_audio": AVAILABLE["season_audio"]}
        )
        row = authed_page.locator("#markersSourceList .markers-source[data-id='credits_text']")
        expect(row.locator(".markers-source-enabled")).to_be_enabled()
        expect(row.locator(".markers-source-unavailable")).to_be_hidden()

    def test_season_audio_is_switchable_and_says_when_it_is_used(self, authed_page: Page, app_url: str) -> None:
        captured = _open_settings_and_wait_for_local(authed_page, app_url, _default_markers())
        row = authed_page.locator("#markersSourceList .markers-source[data-id='season_audio']")
        switch = row.locator(".markers-source-enabled")
        expect(switch).to_be_enabled()
        expect(row.locator(".markers-source-soon-badge")).to_have_count(0)
        expect(row.locator(".markers-source-unavailable")).to_be_hidden()
        expect(row.locator(".markers-source-reason")).to_be_hidden()
        # Bootstrap moves ``title`` into ``data-bs-original-title`` once the tooltip is initialised.
        tooltip = row.locator(".info-icon").evaluate(
            "el => el.getAttribute('data-bs-original-title') || el.getAttribute('title')"
        )
        assert tooltip == (
            "Finds the theme tune a season's episodes share, so shows no database has still get intros. Used on its own "
            "unless another source disagrees. Click for more."
        )

        switch.click()
        sent = _wait_for_post(
            authed_page,
            captured,
            lambda m: next(s for s in m["sources"] if s["id"] == "season_audio")["enabled"] is False,
        )
        assert [s["id"] for s in sent["sources"]] == SOURCE_ORDER

    def test_season_audio_without_chromaprint_says_why(self, authed_page: Page, app_url: str) -> None:
        reason = "Needs an ffmpeg with the chromaprint muxer (the Docker image's jellyfin-ffmpeg has it)"
        captured = _open_settings_and_wait_for_local(
            authed_page,
            app_url,
            _default_markers(),
            local={"season_audio": {"available": False, "ffmpeg": None, "message": reason}},
        )
        row = authed_page.locator("#markersSourceList .markers-source[data-id='season_audio']")
        expect(row.locator(".markers-source-unavailable")).to_be_visible(timeout=5000)
        expect(row.locator(".markers-source-unavailable")).to_have_text("Not available")
        expect(row.locator(".markers-source-reason")).to_be_visible()
        expect(row.locator(".markers-source-reason")).to_have_text(reason)
        expect(row.locator(".markers-source-enabled")).to_be_checked()

        # An unavailable local check only flags the row; the stored choice round-trips.
        authed_page.locator("label[for='markersDetectRecap']").click()
        sent = _wait_for_post(authed_page, captured, lambda m: m["detect"]["recap"] is True)
        assert next(s for s in sent["sources"] if s["id"] == "season_audio")["enabled"] is True

    def test_local_source_check_failing_leaves_the_row_as_is(self, authed_page: Page, app_url: str) -> None:
        _open_settings_and_wait_for_local(authed_page, app_url, _default_markers(), local={"error": "boom"})
        row = authed_page.locator("#markersSourceList .markers-source[data-id='season_audio']")
        expect(row.locator(".markers-source-enabled")).to_be_enabled()
        expect(row.locator(".markers-source-unavailable")).to_be_hidden()

    def test_local_source_check_500_leaves_the_row_as_is(self, authed_page: Page, app_url: str) -> None:
        # Exercises loadMarkersLocalSources()'s ``if (!response.ok) throw ...`` path.
        _open_settings_and_wait_for_local(
            authed_page, app_url, _default_markers(), local={"error": "boom"}, local_status=500
        )
        row = authed_page.locator("#markersSourceList .markers-source[data-id='season_audio']")
        expect(row.locator(".markers-source-enabled")).to_be_enabled()
        expect(row.locator(".markers-source-unavailable")).to_be_hidden()

    def test_local_source_check_network_failure_leaves_the_row_as_is(self, authed_page: Page, app_url: str) -> None:
        # Exercises loadMarkersLocalSources()'s ``catch`` path: fetch() itself rejects, no response at all.
        _open_settings_and_wait_for_local(authed_page, app_url, _default_markers(), local_abort=True)
        row = authed_page.locator("#markersSourceList .markers-source[data-id='season_audio']")
        expect(row.locator(".markers-source-enabled")).to_be_enabled()
        expect(row.locator(".markers-source-unavailable")).to_be_hidden()

    def test_where_we_check_says_what_each_source_is_without_benchmark_numbers(
        self, authed_page: Page, app_url: str
    ) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        expect(authed_page.locator("#markersSourcesLabel")).to_have_text("Where to check")
        expect(authed_page.locator("#section-markers")).not_to_contain_text("Where evidence comes from")
        tips = authed_page.locator("#markersSourceList .markers-source").evaluate_all(
            """rows => Object.fromEntries(rows.map((row) => {
                const icon = row.querySelector('.info-icon');
                return [row.dataset.id, icon.getAttribute('data-bs-original-title') || icon.getAttribute('title')];
            }))"""
        )
        # Each says what the source is and when it's used, per markers/decide.py at "medium".
        assert tips == {
            "chapters": (
                "Chapters named Intro, End Credits and so on, inside the file itself. Used on their own unless two "
                "other sources agree on different times."
            ),
            "theintrodb": (
                "A community database of intro and credits times, for TV and movies. Used when another source agrees "
                "with it. Click for more."
            ),
            "introdb": "A community database of intro and credits times. Used when another source agrees with it.",
            "skipdb": (
                "A community database of skip times, matched to your file's length. Used when another source agrees "
                "with it."
            ),
            "season_audio": (
                "Finds the theme tune a season's episodes share, so shows no database has still get intros. Used on "
                "its own unless another source disagrees. Click for more."
            ),
            "credits_text": (
                "Reads the credit roll on screen near the end of the file. Used on its own for credits, and to "
                "correct a credits chapter's start. Click for more."
            ),
            "server_markers": (
                "Intro and credits markers your servers already have. Used only to confirm another source, never on "
                "their own."
            ),
        }
        benchmark = re.compile(r"\d+ (of|right|wrong|missed)|verified set|tested alone|sampled", re.IGNORECASE)
        assert not [tip for tip in tips.values() if benchmark.search(tip)]

    def test_theintrodb_detail_keeps_the_key_note_and_makes_no_permission_claim(
        self, authed_page: Page, app_url: str
    ) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        authed_page.locator("#markersSourceList .markers-source[data-id='theintrodb'] .info-icon").click()
        expect(authed_page.locator("#globalInfoModal")).to_be_visible(timeout=5000)
        body = authed_page.locator("#globalInfoBody")
        expect(body).to_contain_text("500 lookups a day")
        expect(body).not_to_contain_text("written permission")
        expect(body).to_contain_text("IntroDB.app and TheIntroDB count as one source")

    def test_sharing_is_off_and_disabled_without_a_key(self, authed_page: Page, app_url: str) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        expect(authed_page.locator("#markersShare")).to_be_disabled()
        expect(authed_page.locator("#markersShare")).not_to_be_checked()
        expect(authed_page.locator("#markersShareModeSure")).to_be_disabled()
        expect(authed_page.locator("#markersShareModeMine")).to_be_disabled()
        expect(authed_page.locator("#markersShareNeedsKey")).to_have_text(
            "Add your own free TheIntroDB key above to share."
        )

    def test_typing_a_key_enables_sharing(self, authed_page: Page, app_url: str) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        authed_page.locator("#markersSourceList .markers-source[data-id='theintrodb'] .markers-source-enabled").check()
        authed_page.locator(".markers-key-toggle").click()
        authed_page.locator("#markersTheIntroDbKey").fill("my-new-key-123")
        expect(authed_page.locator("#markersShare")).to_be_enabled()
        expect(authed_page.locator("#markersShareNeedsKey")).to_be_hidden()

    def test_sharing_is_disabled_while_the_theintrodb_source_is_off(self, authed_page: Page, app_url: str) -> None:
        markers = _default_markers()
        markers["sources"][1] = {"id": "theintrodb", "enabled": False, "api_key": "****", "share": True}
        _open_settings(authed_page, app_url, markers)
        switch = authed_page.locator("#markersSourceList .markers-source[data-id='theintrodb'] .markers-source-enabled")
        expect(switch).not_to_be_checked()
        expect(authed_page.locator("#markersShare")).to_be_disabled()
        expect(authed_page.locator("#markersShareModeSure")).to_be_disabled()
        expect(authed_page.locator("#markersShareNeedsKey")).to_have_text("Turn on TheIntroDB above to share.")
        switch.check()
        expect(authed_page.locator("#markersShare")).to_be_enabled()
        expect(authed_page.locator("#markersShareNeedsKey")).to_be_hidden()
        switch.uncheck()
        expect(authed_page.locator("#markersShare")).to_be_disabled()

    def test_sharing_and_its_mode_are_saved_with_a_key(self, authed_page: Page, app_url: str) -> None:
        markers = _default_markers()
        markers["sources"][1] = {"id": "theintrodb", "enabled": True, "api_key": "****"}
        captured = _open_settings(authed_page, app_url, markers)
        expect(authed_page.locator("#markersShare")).to_be_enabled(timeout=5000)
        expect(authed_page.get_by_label("Share times this app finds")).not_to_be_checked()
        expect(authed_page.get_by_role("group", name="What to send")).to_be_visible()

        authed_page.locator("label[for='markersShare']").click()
        sent = _wait_for_post(
            authed_page, captured, lambda m: next(s for s in m["sources"] if s["id"] == "theintrodb")["share"] is True
        )
        theintrodb = next(s for s in sent["sources"] if s["id"] == "theintrodb")
        assert theintrodb["share_mode"] == "sure"

        authed_page.locator("label[for='markersShareModeMine']").click()
        sent = _wait_for_post(
            authed_page,
            captured,
            lambda m: next(s for s in m["sources"] if s["id"] == "theintrodb")["share_mode"] == "mine",
        )
        assert next(s for s in sent["sources"] if s["id"] == "theintrodb")["share"] is True

        authed_page.locator("label[for='markersShare']").click()
        sent = _wait_for_post(
            authed_page, captured, lambda m: next(s for s in m["sources"] if s["id"] == "theintrodb")["share"] is False
        )
        assert next(s for s in sent["sources"] if s["id"] == "theintrodb")["share_mode"] == "mine"

    def test_stored_sharing_choices_are_shown(self, authed_page: Page, app_url: str) -> None:
        markers = _default_markers()
        markers["sources"][1] = {
            "id": "theintrodb",
            "enabled": True,
            "api_key": "****",
            "share": True,
            "share_mode": "mine",
        }
        _open_settings(authed_page, app_url, markers)
        expect(authed_page.locator("#markersShare")).to_be_checked(timeout=5000)
        expect(authed_page.locator("#markersShareModeMine")).to_be_checked()

    def test_sharing_counts_line_shows_the_usage_answer(self, authed_page: Page, app_url: str) -> None:
        usage = {
            "theintrodb": {"day": "2026-09-14", "used": 83, "limit": 500, "has_key": True},
            "sharing": {"sent_today": 3, "waiting": 5, "already_there": 2},
        }
        _open_settings(authed_page, app_url, _default_markers(), usage=usage)
        expect(authed_page.locator("#markersShareCounts")).to_have_text(
            "3 sent today · 5 waiting · 2 already on TheIntroDB", timeout=5000
        )

    def test_how_it_decides_shows_four_steps(self, authed_page: Page, app_url: str) -> None:
        from media_preview_generator.markers.decide import CREDITS_START_TOLERANCE_MS, INTRO_END_TOLERANCE_MS

        _open_settings(authed_page, app_url, _default_markers())
        section = authed_page.locator("#section-markers #markersHowItDecides")
        expect(section).to_be_visible()
        expect(section).not_to_have_attribute("open", "")
        section.locator("summary").click()
        expect(section.locator(".markers-step").first).to_be_visible()
        expect(section.get_by_role("heading", level=3)).to_have_text("How it decides")
        expect(section.locator(".markers-step-num")).to_have_text(["1", "2", "3", "4"])
        expect(section.locator(".markers-step-title")).to_have_text(
            ["Ask the sources, in your order", "Check who agrees", "Decide", "Send to your servers"]
        )
        agree = section.locator(".markers-step").nth(1).inner_text().replace("\xa0", " ")
        assert f"intro ends are within {INTRO_END_TOLERANCE_MS // 1000} s" in agree
        assert f"credits starts within {CREDITS_START_TOLERANCE_MS // 1000} s" in agree
        decide = section.locator(".markers-step").nth(2).inner_text()
        assert "two independent sources agree" in decide

    def test_see_how_decisions_are_made_opens_the_three_blocks(self, authed_page: Page, app_url: str) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        authed_page.locator("#markersHowItDecides summary").click()
        link = authed_page.locator("#markersHowItDecides #markersHowItDecidesMore")
        expect(link).to_have_text("See how decisions are made")
        link.click()
        expect(authed_page.locator("#globalInfoModal")).to_be_visible(timeout=5000)
        expect(authed_page.locator("#globalInfoTitle")).to_have_text("How decisions are made")
        expect(authed_page.locator("#globalInfoBody").get_by_role("heading", level=3)).to_have_text(
            ["Who can decide alone", "The two outcomes", "Rules that surprise people"]
        )
        expect(authed_page.locator("#globalInfoBody .markers-outcomes dt")).to_have_text(
            ["Decided and sent", "Nothing found"]
        )

    def test_who_can_decide_alone_matches_the_decision_rules(self, authed_page: Page, app_url: str) -> None:
        # Checked against the decision rules over every source × marker type, not a copy of the strings: a list like
        # this drifted once (credit text left out). A new source fails here until it is mapped below.
        from media_preview_generator.markers.decide import _may_decide_alone
        from media_preview_generator.markers.models import Candidate, MarkerType, Source

        rows = {
            "Chapters in the file": {Source.CHAPTERS},
            "On-screen credit text": {Source.CREDITS_TEXT},
            "Season audio": {Source.SEASON_AUDIO},
            "IntroDB / TheIntroDB": {Source.INTRODB, Source.THEINTRODB},
            "SkipDB": {Source.SKIPDB},
            "Your servers' markers": {Source.SERVER_MARKERS, Source.SERVER_MARKERS_IMPORTED},
        }
        not_in_the_table = {
            Source.USER: "a marker you locked isn't detection evidence; a lock always wins",
            Source.SEASON_AUDIO_PREVIOUS: "last season's audio is a hint, not a source in Where to check; never alone",
        }
        assert set(Source) == set().union(*rows.values()) | not_in_the_table.keys()
        # The types a source can answer at all, where that's fewer than every type (spec §5.4: credit text).
        answers = {Source.CREDITS_TEXT: {MarkerType.CREDITS}}

        _open_settings(authed_page, app_url, _default_markers())
        table = dict(
            authed_page.evaluate(
                """() => Array.from(document.getElementById('markersDecisionsTpl').content.querySelectorAll('tr'))
                    .map((tr) => [tr.cells[0].textContent.trim(), tr.cells[1].textContent.trim()])"""
            )
        )
        assert table.keys() == rows.keys()
        for label, sources in rows.items():
            for source in sources:
                answerable = answers.get(source, set(MarkerType))
                decides = {
                    mtype
                    for mtype in answerable
                    if _may_decide_alone(Candidate(type=mtype, start_ms=0, end_ms=None, source=source))
                }
                if decides == answerable:
                    expected = "Alone"
                elif decides == {MarkerType.INTRO}:
                    expected = "Alone, intros only"
                else:
                    assert not decides, (source, decides)
                    expected = "Needs a second source"
                assert table[label] == expected, (label, source)

    def test_intros_toggle_tooltip_names_season_audio_as_live(self, authed_page: Page, app_url: str) -> None:
        # Season audio shipped before this feature; the tooltip must not still call it "(soon)".
        _open_settings(authed_page, app_url, _default_markers())
        icon = authed_page.locator("label[for='markersDetectIntro'] + .info-icon")
        tooltip = icon.evaluate("el => el.getAttribute('data-bs-original-title') || el.getAttribute('title')")
        assert tooltip == "Found from chapters, online databases, and by matching the theme tune across a season."

    def test_credits_toggle_tooltip_does_not_claim_season_audio(self, authed_page: Page, app_url: str) -> None:
        # Season audio only ever detects intros/recaps (markers/audio/season.py), never credits.
        _open_settings(authed_page, app_url, _default_markers())
        icon = authed_page.locator("label[for='markersDetectCredits'] + .info-icon")
        tooltip = icon.evaluate("el => el.getAttribute('data-bs-original-title') || el.getAttribute('title')")
        assert tooltip == "Found from chapters, online databases, and the on-screen credit roll."

    def test_stored_order_and_values_render(self, authed_page: Page, app_url: str) -> None:
        markers = _default_markers()
        markers["credits_window"] = {"tv_s": 600, "movie_s": 1800}
        markers["detect"]["intro"] = False
        markers["sources"] = [markers["sources"][3], *markers["sources"][:3], *markers["sources"][4:]]
        _open_settings(authed_page, app_url, markers)
        expect(authed_page.locator("#markersCreditsWindowTv")).to_have_value("600", timeout=5000)
        expect(authed_page.locator("#markersCreditsWindowMovie")).to_have_value("1800")
        expect(authed_page.locator("#markersDetectIntro")).not_to_be_checked()
        assert _source_ids(authed_page) == ["skipdb", "chapters", "theintrodb", "introdb", *SOURCE_ORDER[4:]]

    def test_toggle_recaps_sends_only_that_change(self, authed_page: Page, app_url: str) -> None:
        captured = _open_settings(authed_page, app_url, _default_markers())
        expect(authed_page.locator("#markersDetectRecap")).not_to_be_checked(timeout=5000)
        authed_page.locator("label[for='markersDetectRecap']").click()

        sent = _wait_for_post(authed_page, captured, lambda m: m["detect"]["recap"] is True)
        expected = _default_markers()
        expected["detect"]["recap"] = True
        assert sent == expected

    def test_the_publish_rule_is_gone_and_a_save_sends_none(self, authed_page: Page, app_url: str) -> None:
        # A block an older build stored still carries "high"; the page neither shows nor sends it.
        captured = _open_settings(authed_page, app_url, {**_default_markers(), "publish_when": "high"})
        expect(authed_page.locator("input[name='markersPublishWhen']")).to_have_count(0)
        expect(authed_page.locator("#markersPublishWhenLabel")).to_have_count(0)
        expect(authed_page.locator("#section-markers")).not_to_contain_text("Publish when")
        with authed_page.expect_response(lambda r: "/api/settings" in r.url and r.request.method == "POST") as saved:
            authed_page.locator("label[for='markersDetectRecap']").click()
        assert saved.value.ok
        sent = captured[-1]["markers"]
        assert "publish_when" not in sent
        assert sent == {**_default_markers(), "detect": {"intro": True, "credits": True, "recap": True}}

    def test_the_never_overwrite_switch_is_gone(self, authed_page: Page, app_url: str) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        expect(authed_page.locator("#markersRespectLocks")).to_have_count(0)
        expect(authed_page.locator("#section-markers")).not_to_contain_text("Never overwrite my edits")

    def test_advanced_is_collapsed_by_default_and_opens(self, authed_page: Page, app_url: str) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        toggle = authed_page.locator("#markersAdvancedToggle")
        expect(toggle).to_have_text("Advanced")
        expect(authed_page.get_by_role("heading", name="Advanced", level=3, exact=True)).to_be_visible()
        expect(authed_page.locator(".markers-advanced > p")).to_have_text("A window that is too short misses credits.")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(authed_page.locator("#markersAdvanced")).not_to_be_visible()
        expect(authed_page.locator("#markersCreditsWindowTv")).not_to_be_visible()
        toggle.click()
        expect(authed_page.locator("#markersAdvanced")).to_be_visible(timeout=5000)
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(authed_page.locator("#markersAdvanced").get_by_role("heading", level=3)).to_contain_text(
            "Where to look for credits"
        )

    def test_credits_window_selects_show_automatic_and_offer_every_window(
        self, authed_page: Page, app_url: str
    ) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        authed_page.locator("#markersAdvancedToggle").click()
        tv = authed_page.locator("#markersCreditsWindowTv")
        movie = authed_page.locator("#markersCreditsWindowMovie")
        expect(authed_page.locator("label[for='markersCreditsWindowTv']")).to_have_text("TV episodes")
        expect(authed_page.locator("label[for='markersCreditsWindowMovie']")).to_have_text("Movies")
        expect(tv).to_have_value("")
        expect(movie).to_have_value("")
        assert tv.locator("option").all_inner_texts() == [
            "Automatic (at least 7½ min)", "5 min", "10 min", "15 min", "20 min", "30 min",
        ]  # fmt: skip
        assert movie.locator("option").all_inner_texts() == [
            "Automatic (at least 15 min)", "5 min", "10 min", "15 min", "20 min", "30 min",
        ]  # fmt: skip
        assert tv.locator("option").evaluate_all("els => els.map((el) => el.value)") == [
            "", "300", "600", "900", "1200", "1800",
        ]  # fmt: skip

    def test_credits_window_tooltip_is_the_approved_text(self, authed_page: Page, app_url: str) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        icon = authed_page.locator("#markersAdvanced h3 .info-icon")
        tooltip = icon.evaluate("el => el.getAttribute('data-bs-original-title') || el.getAttribute('title')")
        assert tooltip == (
            # frames.EPISODE_TAIL_S / MOVIE_TAIL_S, and detector.find_credits's steps of rule_j.READ_BEFORE_TAIL_S.
            "Automatic reads the last 7½ minutes of an episode and 15 of a film "
            "(the last tenth of a longer file), then 2 minutes further back while credits still roll."
        )

    def test_changing_the_tv_window_sends_exactly_that(self, authed_page: Page, app_url: str) -> None:
        captured = _open_settings(authed_page, app_url, _default_markers())
        authed_page.locator("#markersAdvancedToggle").click()
        authed_page.locator("#markersCreditsWindowTv").select_option("1200")
        sent = _wait_for_post(authed_page, captured, lambda m: m["credits_window"]["tv_s"] == 1200)
        expected = _default_markers()
        expected["credits_window"] = {"tv_s": 1200, "movie_s": None}
        assert sent == expected

    def test_changing_the_movie_window_then_back_to_automatic(self, authed_page: Page, app_url: str) -> None:
        captured = _open_settings(authed_page, app_url, _default_markers())
        authed_page.locator("#markersAdvancedToggle").click()
        movie = authed_page.locator("#markersCreditsWindowMovie")
        movie.select_option("300")
        sent = _wait_for_post(authed_page, captured, lambda m: m["credits_window"]["movie_s"] == 300)
        assert sent["credits_window"] == {"tv_s": None, "movie_s": 300}
        movie.select_option("")
        sent = _wait_for_post(
            authed_page, captured, lambda m: m["credits_window"]["movie_s"] is None and len(captured) > 1
        )
        assert sent["credits_window"] == {"tv_s": None, "movie_s": None}

    def test_move_skipdb_to_top_with_up_button(self, authed_page: Page, app_url: str) -> None:
        captured = _open_settings(authed_page, app_url, _default_markers())
        up = authed_page.locator("#markersSourceList .markers-source[data-id='skipdb'] .markers-source-up")
        for _ in range(3):
            up.click()
        assert _source_ids(authed_page)[0] == "skipdb"

        sent = _wait_for_post(authed_page, captured, lambda m: m["sources"][0]["id"] == "skipdb")
        assert sorted(s["id"] for s in sent["sources"]) == sorted(SOURCE_ORDER)
        assert [s["id"] for s in sent["sources"]] == ["skipdb", "chapters", "theintrodb", "introdb", *SOURCE_ORDER[4:]]
        # Moving keeps each source's own switch.
        assert {s["id"]: s["enabled"] for s in sent["sources"]}["theintrodb"] is False

    def test_top_up_and_bottom_down_buttons_are_disabled(self, authed_page: Page, app_url: str) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        expect(
            authed_page.locator("#markersSourceList .markers-source[data-id='chapters'] .markers-source-up")
        ).to_be_disabled()
        expect(
            authed_page.locator("#markersSourceList .markers-source[data-id='server_markers'] .markers-source-down")
        ).to_be_disabled()

    def test_drag_and_drop_reorders_and_saves(self, authed_page: Page, app_url: str) -> None:
        # Tall enough that the whole list is on screen: a drag can't target a row scrolled out of view.
        authed_page.set_viewport_size({"width": 1280, "height": 1400})
        captured = _open_settings(authed_page, app_url, _default_markers())
        authed_page.locator("#markersSourceList").scroll_into_view_if_needed()
        source = authed_page.locator(
            "#markersSourceList .markers-source[data-id='server_markers'] .markers-source-grip"
        )
        target = authed_page.locator("#markersSourceList .markers-source[data-id='chapters']")
        source.drag_to(target, target_position={"x": 20, "y": 2})
        sent = _wait_for_post(authed_page, captured, lambda m: m["sources"][0]["id"] == "server_markers")
        assert [s["id"] for s in sent["sources"]] == ["server_markers", *SOURCE_ORDER[:-1]]

    def test_masked_key_round_trips_as_mask(self, authed_page: Page, app_url: str) -> None:
        markers = _default_markers()
        markers["sources"][1] = {"id": "theintrodb", "enabled": True, "api_key": "****"}
        captured = _open_settings(authed_page, app_url, markers)
        key = authed_page.locator("#markersTheIntroDbKey")
        expect(key).to_have_attribute("placeholder", "****", timeout=5000)
        expect(key).to_have_value("")

        authed_page.locator("label[for='markersDetectRecap']").click()
        sent = _wait_for_post(authed_page, captured, lambda m: m["detect"]["recap"] is True)
        theintrodb = next(s for s in sent["sources"] if s["id"] == "theintrodb")
        assert theintrodb == {"id": "theintrodb", "enabled": True, "api_key": "****"}

    def test_typed_key_is_sent_and_clear_key_sends_empty(self, authed_page: Page, app_url: str) -> None:
        markers = _default_markers()
        markers["sources"][1] = {"id": "theintrodb", "enabled": True, "api_key": "****"}
        captured = _open_settings(authed_page, app_url, markers)
        key = authed_page.locator("#markersTheIntroDbKey")
        expect(key).to_have_attribute("placeholder", "****", timeout=5000)

        key.fill("my-new-key-123")
        key.blur()
        _wait_for_post(
            authed_page,
            captured,
            lambda m: next(s for s in m["sources"] if s["id"] == "theintrodb")["api_key"] == "my-new-key-123",
        )

        authed_page.locator("#markersTheIntroDbClearKey").click()
        sent = _wait_for_post(
            authed_page, captured, lambda m: next(s for s in m["sources"] if s["id"] == "theintrodb")["api_key"] == ""
        )
        assert next(s for s in sent["sources"] if s["id"] == "theintrodb")["enabled"] is True
        expect(key).to_have_value("")
        expect(key).to_have_attribute("placeholder", "(optional)")

    def test_usage_line_shows_todays_lookups(self, authed_page: Page, app_url: str) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        expect(authed_page.locator("#markersTheIntroDbUsage")).to_have_text(
            "83 of today's lookups used · limit set by TheIntroDB", timeout=5000
        )

    def test_usage_line_unknown_shows_dash(self, authed_page: Page, app_url: str) -> None:
        _open_settings(authed_page, app_url, _default_markers(), usage={"error": "boom"}, usage_status=500)
        expect(authed_page.locator("#markersTheIntroDbUsage")).to_have_text("—", timeout=5000)

    @pytest.mark.parametrize("resets_at", ["2026-12-11T14:32:00+00:00", None])
    def test_usage_line_shows_daily_limit_reached_when_low_priority_is_exhausted(
        self, authed_page: Page, app_url: str, resets_at: str | None
    ) -> None:
        _open_settings(
            authed_page,
            app_url,
            _default_markers(),
            usage={
                "theintrodb": {
                    "day": "2026-09-14",
                    "used": 500,
                    "limit": 500,
                    "remaining": 0,
                    "has_key": False,
                    "low_priority_exhausted": True,
                    "resets_at": resets_at,
                }
            },
        )
        line = authed_page.locator("#markersTheIntroDbUsage")
        if resets_at:
            expect(line).to_contain_text("Daily limit reached. Lookups resume at ", timeout=5000)
        else:
            expect(line).to_have_text(
                "Daily limit reached. Lookups resume when TheIntroDB resets its daily limit.", timeout=5000
            )

    def test_the_share_hint_lists_what_is_sent(self, authed_page: Page, app_url: str) -> None:
        _open_settings(authed_page, app_url, _default_markers())
        hint = authed_page.locator("#markersShareHint")
        expect(hint).to_contain_text("Sends the title's id, the times and the file's length.", timeout=5000)
        expect(hint).to_contain_text("the season and episode numbers, the episode order your server uses")
        expect(hint).to_contain_text("the episode's TheTVDB id")
        expect(hint).to_contain_text("It never sends file paths, file names or server names.")

    def test_keyboard_move_down_with_enter(self, authed_page: Page, app_url: str) -> None:
        captured = _open_settings(authed_page, app_url, _default_markers())
        down = authed_page.locator("#markersSourceList .markers-source[data-id='chapters'] .markers-source-down")
        down.focus()
        authed_page.keyboard.press("Enter")
        assert _source_ids(authed_page)[:2] == ["theintrodb", "chapters"]
        # Focus stays on the moved row's button so repeated presses keep moving it.
        authed_page.keyboard.press("Enter")
        assert _source_ids(authed_page)[:3] == ["theintrodb", "introdb", "chapters"]
        sent = _wait_for_post(authed_page, captured, lambda m: m["sources"][2]["id"] == "chapters")
        assert [s["id"] for s in sent["sources"]] == ["theintrodb", "introdb", "chapters", *SOURCE_ORDER[3:]]

    def test_missing_markers_block_falls_back_to_defaults(self, authed_page: Page, app_url: str) -> None:
        body = _settings_body(copy.deepcopy(_default_markers()))
        body.pop("markers")
        _mock_settings(authed_page, body)
        mock_setup_status(authed_page, complete=True, plex_authenticated=True)
        mock_system_status(authed_page)
        mock_settings_backups(authed_page)
        _mock_usage(authed_page, {})
        authed_page.goto(f"{app_url}/settings")
        expect(authed_page.locator("#jobHistoryDays")).to_have_value("31", timeout=5000)
        expect(authed_page.locator("#markersDetectIntro")).to_be_checked()
        expect(authed_page.locator("#markersHowItDecides")).to_be_visible()
        assert _source_ids(authed_page) == SOURCE_ORDER
