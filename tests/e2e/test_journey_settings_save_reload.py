"""Backend-real E2E: Settings save -> reload -> values persist.

Existing settings tests only verify the click handler fires and POSTs the
right payload. None verify that after a real Flask backend writes the new
values to settings.json, a page reload reads them back. The bug class:
Save fires, the toast says "Saved successfully", but the value never made
it through `settings_manager.set()` and the next visit shows the OLD value.
This test catches that.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path

import pytest
import requests
from playwright.sync_api import Page, expect

from .test_journey_edit_existing_server import _seeded_server

_AUTH_JSON_HEADERS = {"X-Auth-Token": "e2e-test-token", "Content-Type": "application/json"}
_API_TIMEOUT = 60


def _wait_for_settings_on_disk(config_dir: str, accept: Callable[[dict], bool], timeout: float = 8.0) -> dict:
    """Poll settings.json until ``accept`` likes it; return the last contents read (``{}`` if unreadable)."""
    path = Path(config_dir) / "settings.json"
    on_disk: dict = {}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            on_disk = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            on_disk = {}
        if accept(on_disk):
            return on_disk
        time.sleep(0.05)
    return on_disk


@pytest.mark.e2e
class TestSettingsSaveAndReloadPersists:
    def test_three_settings_persist_across_page_reload(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        app_url, config_dir = shared_backend_app

        shared_backend_page.goto(f"{app_url}/settings")
        shared_backend_page.wait_for_load_state("domcontentloaded")

        # Wait for the form to populate from the seeded settings.json.
        # Default seeded thumbnail_interval = 5 (we picked an unusual value
        # so a regression where the form falls back to the JS default of 2
        # would be visible).
        expect(shared_backend_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
        expect(shared_backend_page.locator("#workerGroupRows")).to_be_visible()
        expect(shared_backend_page.locator("#tonemapAlgorithm")).to_have_value("hable")

        # Change three different settings to NEW values.
        shared_backend_page.locator("#thumbnailInterval").fill("7")
        shared_backend_page.locator("#workerGroupAdd").click()
        shared_backend_page.locator("#workerGroupMembers [data-member] [data-count]").fill("3")
        shared_backend_page.locator("#workerGroupApply").click()
        expect(shared_backend_page.locator("#workerGroupMessage")).to_contain_text("saved")
        shared_backend_page.locator("#tonemapAlgorithm").select_option("mobius")

        # The Save button is in the page action bar — submit by invoking
        # the page's saveAllSettings() handler directly so we don't have to
        # locate a particular button (the layout changes between sections).
        shared_backend_page.evaluate("void saveAllSettings()")

        def has_all_three(disk: dict) -> bool:
            return (
                disk.get("thumbnail_interval") == 7
                and any(
                    g.get("name") == "New worker group" and [m.get("count") for m in g.get("members", [])] == [3]
                    for g in disk.get("worker_groups", [])
                )
                and disk.get("tonemap_algorithm") == "mobius"
            )

        on_disk = _wait_for_settings_on_disk(config_dir, has_all_three)
        settings_path = Path(config_dir) / "settings.json"
        assert has_all_three(on_disk), (
            f"After saveSettings(), the on-disk file at {settings_path} did NOT contain all three "
            f"new values. Current contents: {settings_path.read_text() if settings_path.exists() else '<missing>'}\n"
            "This is the persistence bug class: UI POSTs, success toast fires, but the value "
            "never landed in settings.json."
        )

        # NOW reload the page and verify the form re-populates from disk.
        shared_backend_page.reload()
        shared_backend_page.wait_for_load_state("domcontentloaded")

        expect(shared_backend_page.locator("#thumbnailInterval")).to_have_value("7", timeout=5000)
        saved_group = next(
            g
            for g in on_disk["worker_groups"]
            if g["name"] == "New worker group" and [m["count"] for m in g["members"]] == [3]
        )
        row = shared_backend_page.locator(f'[data-group-id="{saved_group["id"]}"]')
        expect(row.locator(".worker-group-control-label")).to_have_text("Workers")
        expect(row.locator('[aria-label="Configured workers"]')).to_have_text("3")
        expect(shared_backend_page.locator("#tonemapAlgorithm")).to_have_value("mobius")

    def test_log_level_change_persists_via_dedicated_endpoint(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """Log level uses /api/settings/log-level (separate code path).

        Catches the regression where the log-level dropdown writes via a
        different settings_manager.set() call than the bulk save.
        """
        app_url, config_dir = shared_backend_app

        # Fire the dedicated endpoint directly — the UI handler builds a POST
        # to /api/settings/log-level. (The dropdown's onchange handler may be
        # bound elsewhere in the page lifecycle; calling the endpoint avoids
        # depending on that timing while still exercising the real backend
        # handler that the UI uses.)
        shared_backend_page.goto(f"{app_url}/settings")
        shared_backend_page.wait_for_load_state("domcontentloaded")

        # Endpoint is PUT (not POST) per api_settings.py. Use requests
        # to avoid the Playwright IPC stall.
        resp = requests.put(
            f"{app_url}/api/settings/log-level",
            headers=_AUTH_JSON_HEADERS,
            data='{"log_level": "DEBUG"}',
            timeout=_API_TIMEOUT,
        )
        assert resp.ok, f"PUT /api/settings/log-level: {resp.status_code} {resp.text}"

        disk = _wait_for_settings_on_disk(config_dir, lambda d: d.get("log_level") == "DEBUG")
        assert disk.get("log_level") == "DEBUG", f"log_level not persisted to settings.json; on disk: {disk}"

        # Reload and assert the form now shows DEBUG.
        shared_backend_page.reload()
        shared_backend_page.wait_for_load_state("domcontentloaded")
        expect(shared_backend_page.locator("#logLevel")).to_have_value("DEBUG", timeout=5000)

    def test_intro_credits_source_order_persists_across_reload_without_a_publish_rule(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """Settings → Intro & Credits: a reordered source list survives a reload, and no publish rule is saved.

        Drives the real ``POST /api/settings`` (``markers.settings.validate_global``) and the real GET that masks the
        TheIntroDB key, so a regression anywhere between the form and settings.json shows up after the reload.
        """
        app_url, config_dir = shared_backend_app

        shared_backend_page.goto(f"{app_url}/settings")
        shared_backend_page.wait_for_load_state("domcontentloaded")
        expect(shared_backend_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
        expect(shared_backend_page.locator("#markersHowItDecides")).to_be_visible(timeout=5000)
        expect(shared_backend_page.locator("input[name='markersPublishWhen']")).to_have_count(0)

        with shared_backend_page.expect_response(
            lambda r: "/api/settings" in r.url and r.request.method == "POST"
        ) as saved:
            shared_backend_page.locator(
                "#markersSourceList .markers-source[data-id='skipdb'] .markers-source-up"
            ).click()
        assert saved.value.ok

        expected_order = [
            "chapters",
            "theintrodb",
            "skipdb",
            "introdb",
            "season_audio",
            "credits_text",
            "server_markers",
        ]
        disk = _wait_for_settings_on_disk(
            config_dir,
            lambda d: [s["id"] for s in (d.get("markers") or {}).get("sources", [])] == expected_order,
        )
        on_disk = disk.get("markers") or {}
        assert [s["id"] for s in on_disk.get("sources", [])] == expected_order, (
            f"Intro & Credits settings not persisted; markers on disk: {on_disk}"
        )

        assert "publish_when" not in on_disk

        shared_backend_page.reload()
        shared_backend_page.wait_for_load_state("domcontentloaded")
        expect(shared_backend_page.locator("#markersHowItDecides")).to_be_visible(timeout=5000)
        # The static help and default rows render before the saved settings GET completes.
        sources = shared_backend_page.locator("#markersSourceList .markers-source")
        expect(sources).to_have_count(len(expected_order))
        for index, source_id in enumerate(expected_order):
            expect(sources.nth(index)).to_have_attribute("data-id", source_id)

    def test_retries_switched_off_stay_off_across_a_reload_and_the_next_save(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """A stored retry count of 0 is "retries off" (the field's own help text says so).

        The loader read it as ``parseInt(...) || default``, so the page showed the default and the next save of
        anything on the page wrote the default back: retries came back on without being asked.
        """
        app_url, config_dir = shared_backend_app
        resp = requests.post(
            f"{app_url}/api/settings",
            headers=_AUTH_JSON_HEADERS,
            data='{"webhook_retry_count": 0}',
            timeout=_API_TIMEOUT,
        )
        assert resp.ok, f"POST /api/settings: {resp.status_code} {resp.text}"

        shared_backend_page.goto(f"{app_url}/settings")
        shared_backend_page.wait_for_load_state("domcontentloaded")
        expect(shared_backend_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)  # the form is loaded
        expect(shared_backend_page.locator("#webhookRetryCount")).to_have_value("0")

        # Save something else; the interval reaching the disk says the save landed.
        shared_backend_page.locator("#thumbnailInterval").fill("9")
        shared_backend_page.evaluate("void saveAllSettings()")
        on_disk = _wait_for_settings_on_disk(config_dir, lambda d: d.get("thumbnail_interval") == 9)
        assert on_disk.get("thumbnail_interval") == 9, "the save never reached settings.json"
        assert on_disk["webhook_retry_count"] == 0

    def test_loudness_nice_level_loads_saves_and_reloads(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """The level defaults to 10, and 0 (no nice) and 19 survive a save and a reload as they are."""
        app_url, config_dir = shared_backend_app
        shared_backend_page.goto(f"{app_url}/settings")
        shared_backend_page.wait_for_load_state("domcontentloaded")
        expect(shared_backend_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
        expect(shared_backend_page.locator("#loudnessNiceLevel")).to_have_value("10")

        for level in ("19", "0"):
            shared_backend_page.locator("#loudnessNiceLevel").fill(level)
            shared_backend_page.evaluate("void saveAllSettings()")
            on_disk = _wait_for_settings_on_disk(
                config_dir, lambda d, level=level: d.get("loudness_nice_level") == int(level)
            )
            assert on_disk.get("loudness_nice_level") == int(level), "the save never reached settings.json"

            shared_backend_page.reload()
            shared_backend_page.wait_for_load_state("domcontentloaded")
            expect(shared_backend_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
            expect(shared_backend_page.locator("#loudnessNiceLevel")).to_have_value(level)

    def test_each_routing_rule_starts_on_its_default_and_its_switch_saves_and_reloads(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """Every rule the app has is listed on its default on a fresh install; flipping one auto-saves it under
        routing_rules, and each state survives a reload."""
        from media_preview_generator.jobs import routing

        app_url, config_dir = shared_backend_app
        shared_backend_page.goto(f"{app_url}/settings")
        shared_backend_page.wait_for_load_state("domcontentloaded")
        expect(shared_backend_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
        switches = shared_backend_page.locator("[data-routing-rule]")
        expect(switches).to_have_count(len(routing.RULES))
        for index, rule in enumerate(routing.RULES):
            if rule.default:
                expect(switches.nth(index)).to_be_checked()
            else:
                expect(switches.nth(index)).not_to_be_checked()
        rule_id = next(rule.id for rule in routing.RULES if not rule.default)
        switch = shared_backend_page.locator(f'[data-routing-rule="{rule_id}"]')

        for on in (True, False):
            switch.set_checked(on)
            on_disk = _wait_for_settings_on_disk(
                config_dir, lambda d, on=on: (d.get("routing_rules") or {}).get(rule_id) is on
            )
            assert (on_disk.get("routing_rules") or {}).get(rule_id) is on, "the auto-save never reached settings.json"

            shared_backend_page.reload()
            shared_backend_page.wait_for_load_state("domcontentloaded")
            expect(shared_backend_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
            if on:
                expect(switch).to_be_checked()
            else:
                expect(switch).not_to_be_checked()

    def test_the_retry_count_field_shows_each_stored_value_as_it_is(
        self,
        shared_backend_page: Page,
        shared_backend_app: tuple[str, str],
    ) -> None:
        """Every kind of stored count: in range (0 included) as it is, out of range clamped, missing or unreadable
        as the default."""
        app_url, _config_dir = shared_backend_app
        stored: dict = {}

        def with_the_stored_count(route) -> None:
            if route.request.method != "GET":
                route.continue_()
                return
            response = route.fetch()
            body = response.json()
            body.pop("webhook_retry_count", None)
            body.update(stored)
            route.fulfill(response=response, json=body)

        shared_backend_page.route("**/api/settings", with_the_stored_count)
        cells = [
            ({"webhook_retry_count": 0}, "0"),
            ({"webhook_retry_count": 3}, "3"),
            ({"webhook_retry_count": "7"}, "7"),
            ({"webhook_retry_count": 99}, "10"),
            ({"webhook_retry_count": -2}, "0"),
            ({"webhook_retry_count": "abc"}, "5"),
            ({"webhook_retry_count": None}, "5"),
            ({}, "5"),
        ]
        for settings, shown in cells:
            stored.clear()
            stored.update(settings)
            shared_backend_page.goto(f"{app_url}/settings")
            shared_backend_page.wait_for_load_state("domcontentloaded")
            expect(shared_backend_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
            expect(shared_backend_page.locator("#webhookRetryCount")).to_have_value(shown)


def _server_with_loudness_off() -> dict:
    server = _seeded_server()
    server["markers"] = {"enabled": False, "plex": {"db_write_confirmed_at": None}}
    server["output"]["chapter_thumbnails"] = True
    return server


def _server_with_chapter_helper() -> dict:
    server = _seeded_server()
    server["markers"] = {
        "enabled": False,
        "plex": {
            "agent": {
                "enabled": True,
                "url": "http://127.0.0.1:1",
                "token": "chapter-ui-fixture-key-0123456789",
            }
        },
    }
    return server


def _open_processing_tab(page: Page, url: str) -> None:
    page.goto(url + "/servers")
    page.locator(".edit-server-btn[data-id='plex-edit-test']").click()
    expect(page.locator("#editServerModal")).to_be_visible()
    page.locator("[data-bs-target='#edit-tab-processing']").click()


@pytest.mark.e2e
@pytest.mark.parametrize("shared_backend_app", [{"media_servers": [_server_with_loudness_off()]}], indirect=True)
def test_loudness_toggle_persists_without_marker_consent_or_changing_chapters(shared_backend_app, shared_backend_page):
    """Real browser/form/API/disk round-trip for independent loudness opt-in."""
    url, config_dir = shared_backend_app
    page = shared_backend_page
    for previous, desired in [(False, True), (True, False)]:
        _open_processing_tab(page, url)
        toggle = page.locator("#loudnessEnabled")
        expect(toggle).to_be_enabled()
        expect(toggle).to_be_checked(checked=previous)
        toggle.set_checked(desired)
        page.locator("#editServerSave").click()
        expect(page.locator("#editServerModal")).to_be_hidden(timeout=10000)
        saved = json.loads((Path(config_dir) / "settings.json").read_text())["media_servers"][0]
        assert saved["loudness"]["enabled"] is desired
        assert saved["markers"]["enabled"] is False
        assert not saved["markers"]["plex"].get("db_write_confirmed_at")
        assert saved["output"]["chapter_thumbnails"] is True


@pytest.mark.e2e
@pytest.mark.parametrize("shared_backend_app", [{"media_servers": [_server_with_chapter_helper()]}], indirect=True)
def test_chapter_toggle_persists_without_enabling_markers_or_losing_helper_key(shared_backend_app, shared_backend_page):
    """Real browser/form/API/disk round-trip for the independent chapter opt-in."""
    url, config_dir = shared_backend_app
    page = shared_backend_page
    for previous, desired in [(False, True), (True, False), (False, True)]:
        _open_processing_tab(page, url)
        toggle = page.locator("#editPlexChapterThumbnails")
        expect(toggle).to_be_checked(checked=previous)
        toggle.set_checked(desired)
        page.locator("#editServerSave").click()
        expect(page.locator("#editServerModal")).to_be_hidden(timeout=10000)
        settings = json.loads((Path(config_dir) / "settings.json").read_text())
        saved = settings["media_servers"][0]
        assert saved["output"]["chapter_thumbnails"] is desired
        assert saved["markers"]["enabled"] is False
        # Migration v24 moved the helper onto a node: the key lives on the node the server points at.
        node_id = saved["markers"]["plex"]["agent"]["node_id"]
        (node,) = [n for n in settings["nodes"] if n["id"] == node_id]
        assert node["key"] == "chapter-ui-fixture-key-0123456789"
    page.reload()
    page.locator(".edit-server-btn[data-id='plex-edit-test']").click()
    page.locator("[data-bs-target='#edit-tab-processing']").click()
    expect(page.locator("#editPlexChapterThumbnails")).to_be_checked()
