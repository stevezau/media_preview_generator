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
from pathlib import Path

import pytest
import requests
from playwright.sync_api import Page, expect

_AUTH_JSON_HEADERS = {"X-Auth-Token": "e2e-test-token", "Content-Type": "application/json"}
_API_TIMEOUT = 60


@pytest.mark.e2e
class TestSettingsSaveAndReloadPersists:
    def test_three_settings_persist_across_page_reload(
        self,
        backend_real_page: Page,
        backend_real_app: tuple[str, str],
    ) -> None:
        app_url, config_dir = backend_real_app

        backend_real_page.goto(f"{app_url}/settings")
        backend_real_page.wait_for_load_state("domcontentloaded")

        # Wait for the form to populate from the seeded settings.json.
        # Default seeded thumbnail_interval = 5 (we picked an unusual value
        # so a regression where the form falls back to the JS default of 2
        # would be visible).
        expect(backend_real_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
        expect(backend_real_page.locator("#workerGroupRows")).to_be_visible()
        expect(backend_real_page.locator("#tonemapAlgorithm")).to_have_value("hable")

        # Change three different settings to NEW values.
        backend_real_page.locator("#thumbnailInterval").fill("7")
        backend_real_page.locator("#workerGroupAdd").click()
        backend_real_page.locator("#workerGroupMembers [data-member] [data-count]").fill("3")
        backend_real_page.locator("#workerGroupApply").click()
        expect(backend_real_page.locator("#workerGroupMessage")).to_contain_text("saved")
        backend_real_page.locator("#tonemapAlgorithm").select_option("mobius")

        # The Save button is in the page action bar — submit by invoking
        # the page's saveAllSettings() handler directly so we don't have to
        # locate a particular button (the layout changes between sections).
        backend_real_page.evaluate("void saveAllSettings()")

        # Real backend POST hits /api/settings — the handler returns 200 and
        # toast appears. We need to wait for the actual disk write to complete
        # before reloading; poll the on-disk settings.json.
        settings_path = Path(config_dir) / "settings.json"
        deadline_check = 0
        for _ in range(40):  # ~8s @ 200ms
            if settings_path.exists():
                try:
                    on_disk = json.loads(settings_path.read_text())
                except (json.JSONDecodeError, OSError):
                    on_disk = {}
                if (
                    on_disk.get("thumbnail_interval") == 7
                    and any(
                        g.get("name") == "New worker group" and [m.get("count") for m in g.get("members", [])] == [3]
                        for g in on_disk.get("worker_groups", [])
                    )
                    and on_disk.get("tonemap_algorithm") == "mobius"
                ):
                    deadline_check = 1
                    break
            backend_real_page.wait_for_timeout(200)

        assert deadline_check, (
            f"After saveSettings(), the on-disk file at {settings_path} did NOT contain all three "
            f"new values. Current contents: {settings_path.read_text() if settings_path.exists() else '<missing>'}\n"
            "This is the persistence bug class: UI POSTs, success toast fires, but the value "
            "never landed in settings.json."
        )

        # NOW reload the page and verify the form re-populates from disk.
        backend_real_page.reload()
        backend_real_page.wait_for_load_state("domcontentloaded")

        expect(backend_real_page.locator("#thumbnailInterval")).to_have_value("7", timeout=5000)
        saved_group = next(
            g
            for g in on_disk["worker_groups"]
            if g["name"] == "New worker group" and [m["count"] for m in g["members"]] == [3]
        )
        row = backend_real_page.locator(f'[data-group-id="{saved_group["id"]}"]')
        expect(row.locator(".worker-group-control-label")).to_have_text("Workers")
        expect(row.locator('[aria-label="Configured workers"]')).to_have_text("3")
        expect(backend_real_page.locator("#tonemapAlgorithm")).to_have_value("mobius")

    def test_log_level_change_persists_via_dedicated_endpoint(
        self,
        backend_real_page: Page,
        backend_real_app: tuple[str, str],
    ) -> None:
        """Log level uses /api/settings/log-level (separate code path).

        Catches the regression where the log-level dropdown writes via a
        different settings_manager.set() call than the bulk save.
        """
        app_url, config_dir = backend_real_app

        # Fire the dedicated endpoint directly — the UI handler builds a POST
        # to /api/settings/log-level. (The dropdown's onchange handler may be
        # bound elsewhere in the page lifecycle; calling the endpoint avoids
        # depending on that timing while still exercising the real backend
        # handler that the UI uses.)
        backend_real_page.goto(f"{app_url}/settings")
        backend_real_page.wait_for_load_state("domcontentloaded")

        # Endpoint is PUT (not POST) per api_settings.py. Use requests
        # to avoid the Playwright IPC stall.
        resp = requests.put(
            f"{app_url}/api/settings/log-level",
            headers=_AUTH_JSON_HEADERS,
            data='{"log_level": "DEBUG"}',
            timeout=_API_TIMEOUT,
        )
        assert resp.ok, f"PUT /api/settings/log-level: {resp.status_code} {resp.text}"

        settings_path = Path(config_dir) / "settings.json"
        for _ in range(40):
            if settings_path.exists():
                try:
                    disk = json.loads(settings_path.read_text())
                except (json.JSONDecodeError, OSError):
                    disk = {}
                if disk.get("log_level") == "DEBUG":
                    break
            backend_real_page.wait_for_timeout(200)
        else:
            raise AssertionError(
                f"log_level not persisted to {settings_path} — current: "
                f"{json.loads(settings_path.read_text()).get('log_level') if settings_path.exists() else 'missing'}"
            )

        # Reload and assert the form now shows DEBUG.
        backend_real_page.reload()
        backend_real_page.wait_for_load_state("domcontentloaded")
        expect(backend_real_page.locator("#logLevel")).to_have_value("DEBUG", timeout=5000)

    def test_intro_credits_source_order_persists_across_reload_without_a_publish_rule(
        self,
        backend_real_page: Page,
        backend_real_app: tuple[str, str],
    ) -> None:
        """Settings → Intro & Credits: a reordered source list survives a reload, and no publish rule is saved.

        Drives the real ``POST /api/settings`` (``markers.settings.validate_global``) and the real GET that masks the
        TheIntroDB key, so a regression anywhere between the form and settings.json shows up after the reload.
        """
        app_url, config_dir = backend_real_app

        backend_real_page.goto(f"{app_url}/settings")
        backend_real_page.wait_for_load_state("domcontentloaded")
        expect(backend_real_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
        expect(backend_real_page.locator("#markersHowItDecides")).to_be_visible(timeout=5000)
        expect(backend_real_page.locator("input[name='markersPublishWhen']")).to_have_count(0)

        with backend_real_page.expect_response(
            lambda r: "/api/settings" in r.url and r.request.method == "POST"
        ) as saved:
            backend_real_page.locator("#markersSourceList .markers-source[data-id='skipdb'] .markers-source-up").click()
        assert saved.value.ok

        settings_path = Path(config_dir) / "settings.json"
        expected_order = [
            "chapters",
            "theintrodb",
            "skipdb",
            "introdb",
            "season_audio",
            "credits_text",
            "server_markers",
        ]
        on_disk: dict = {}
        for _ in range(40):
            if settings_path.exists():
                try:
                    on_disk = json.loads(settings_path.read_text()).get("markers") or {}
                except (json.JSONDecodeError, OSError):
                    on_disk = {}
                if [s["id"] for s in on_disk.get("sources", [])] == expected_order:
                    break
            backend_real_page.wait_for_timeout(200)
        else:
            raise AssertionError(
                f"Intro & Credits settings not persisted to {settings_path}; markers on disk: {on_disk}"
            )

        assert "publish_when" not in on_disk

        backend_real_page.reload()
        backend_real_page.wait_for_load_state("domcontentloaded")
        expect(backend_real_page.locator("#markersHowItDecides")).to_be_visible(timeout=5000)
        # The static help and default rows render before the saved settings GET completes.
        sources = backend_real_page.locator("#markersSourceList .markers-source")
        expect(sources).to_have_count(len(expected_order))
        for index, source_id in enumerate(expected_order):
            expect(sources.nth(index)).to_have_attribute("data-id", source_id)

    def test_retries_switched_off_stay_off_across_a_reload_and_the_next_save(
        self,
        backend_real_page: Page,
        backend_real_app: tuple[str, str],
    ) -> None:
        """A stored retry count of 0 is "retries off" (the field's own help text says so).

        The loader read it as ``parseInt(...) || default``, so the page showed the default and the next save of
        anything on the page wrote the default back: retries came back on without being asked.
        """
        app_url, config_dir = backend_real_app
        resp = requests.post(
            f"{app_url}/api/settings",
            headers=_AUTH_JSON_HEADERS,
            data='{"webhook_retry_count": 0}',
            timeout=_API_TIMEOUT,
        )
        assert resp.ok, f"POST /api/settings: {resp.status_code} {resp.text}"

        backend_real_page.goto(f"{app_url}/settings")
        backend_real_page.wait_for_load_state("domcontentloaded")
        expect(backend_real_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)  # the form is loaded
        expect(backend_real_page.locator("#webhookRetryCount")).to_have_value("0")

        # Save something else; the interval reaching the disk says the save landed.
        backend_real_page.locator("#thumbnailInterval").fill("9")
        backend_real_page.evaluate("void saveAllSettings()")
        settings_path = Path(config_dir) / "settings.json"
        on_disk: dict = {}
        for _ in range(40):
            try:
                on_disk = json.loads(settings_path.read_text())
            except (json.JSONDecodeError, OSError):
                on_disk = {}
            if on_disk.get("thumbnail_interval") == 9:
                break
            backend_real_page.wait_for_timeout(200)
        assert on_disk.get("thumbnail_interval") == 9, f"the save never reached {settings_path}"
        assert on_disk["webhook_retry_count"] == 0

    def test_loudness_nice_level_loads_saves_and_reloads(
        self,
        backend_real_page: Page,
        backend_real_app: tuple[str, str],
    ) -> None:
        """The level defaults to 10, and 0 (no nice) and 19 survive a save and a reload as they are."""
        app_url, config_dir = backend_real_app
        backend_real_page.goto(f"{app_url}/settings")
        backend_real_page.wait_for_load_state("domcontentloaded")
        expect(backend_real_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
        expect(backend_real_page.locator("#loudnessNiceLevel")).to_have_value("10")

        settings_path = Path(config_dir) / "settings.json"
        for level in ("19", "0"):
            backend_real_page.locator("#loudnessNiceLevel").fill(level)
            backend_real_page.evaluate("void saveAllSettings()")
            on_disk: dict = {}
            for _ in range(40):
                try:
                    on_disk = json.loads(settings_path.read_text())
                except (json.JSONDecodeError, OSError):
                    on_disk = {}
                if on_disk.get("loudness_nice_level") == int(level):
                    break
                backend_real_page.wait_for_timeout(200)
            assert on_disk.get("loudness_nice_level") == int(level), f"the save never reached {settings_path}"

            backend_real_page.reload()
            backend_real_page.wait_for_load_state("domcontentloaded")
            expect(backend_real_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
            expect(backend_real_page.locator("#loudnessNiceLevel")).to_have_value(level)

    def test_each_routing_rule_starts_on_its_default_and_its_switch_saves_and_reloads(
        self,
        backend_real_page: Page,
        backend_real_app: tuple[str, str],
    ) -> None:
        """Every rule the app has is listed on its default on a fresh install; flipping one auto-saves it under
        routing_rules, and each state survives a reload."""
        from media_preview_generator.jobs import routing

        app_url, config_dir = backend_real_app
        backend_real_page.goto(f"{app_url}/settings")
        backend_real_page.wait_for_load_state("domcontentloaded")
        expect(backend_real_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
        switches = backend_real_page.locator("[data-routing-rule]")
        expect(switches).to_have_count(len(routing.RULES))
        for index, rule in enumerate(routing.RULES):
            if rule.default:
                expect(switches.nth(index)).to_be_checked()
            else:
                expect(switches.nth(index)).not_to_be_checked()
        rule_id = next(rule.id for rule in routing.RULES if not rule.default)
        switch = backend_real_page.locator(f'[data-routing-rule="{rule_id}"]')

        settings_path = Path(config_dir) / "settings.json"
        for on in (True, False):
            switch.set_checked(on)
            on_disk: dict = {}
            for _ in range(40):
                try:
                    on_disk = json.loads(settings_path.read_text())
                except (json.JSONDecodeError, OSError):
                    on_disk = {}
                if (on_disk.get("routing_rules") or {}).get(rule_id) is on:
                    break
                backend_real_page.wait_for_timeout(200)
            assert (on_disk.get("routing_rules") or {}).get(rule_id) is on, (
                f"the auto-save never reached {settings_path}"
            )

            backend_real_page.reload()
            backend_real_page.wait_for_load_state("domcontentloaded")
            expect(backend_real_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
            if on:
                expect(switch).to_be_checked()
            else:
                expect(switch).not_to_be_checked()

    def test_the_retry_count_field_shows_each_stored_value_as_it_is(
        self,
        backend_real_page: Page,
        backend_real_app: tuple[str, str],
    ) -> None:
        """Every kind of stored count: in range (0 included) as it is, out of range clamped, missing or unreadable
        as the default."""
        app_url, _config_dir = backend_real_app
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

        backend_real_page.route("**/api/settings", with_the_stored_count)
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
            backend_real_page.goto(f"{app_url}/settings")
            backend_real_page.wait_for_load_state("domcontentloaded")
            expect(backend_real_page.locator("#thumbnailInterval")).to_have_value("5", timeout=5000)
            expect(backend_real_page.locator("#webhookRetryCount")).to_have_value(shown)
