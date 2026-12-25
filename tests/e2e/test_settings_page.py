"""E2E tests for /settings — full page interaction coverage."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest
from playwright.sync_api import Page, Route, expect

from ._helpers import DESKTOP, open_settings, wait_until
from ._mocks import (
    NEW_ACCESS_TOKEN,
    SETTINGS_DEFAULTS,
    _fulfill_json,
    capture_settings_backups_restore,
    capture_settings_save,
    mock_full_backup_restore,
    mock_settings_backups,
    mock_settings_get,
    mock_setup_status,
    mock_system_rescan_gpus,
    mock_system_status,
    mock_token_regenerate,
    mock_token_set,
    mock_worker_groups,
)
from .conftest import accept_app_confirm

# A button's accessible name starts with its icon font's glyph, so "Set" is matched at the end of the name.
SET_BUTTON = re.compile(r"\bSet$")


@pytest.mark.e2e
class TestSettingsLayout:
    def test_sidebar_links_present(self, settings_page: Page) -> None:
        for href in (
            "#section-processing",
            "#section-logging",
            "#section-auth",
            "#section-backups",
            "#section-about",
        ):
            expect(settings_page.locator(f'a[href="{href}"]')).to_be_visible()

    def test_the_sidebar_links_to_the_nodes_page_after_workers(self, settings_page: Page) -> None:
        links = settings_page.locator("#settings-sidebar a.nav-link")
        assert links.evaluate_all("els => els.map(e => e.textContent.trim())")[:2] == ["Workers", "Nodes"]
        expect(settings_page.locator('#settings-sidebar a[href="/nodes"]')).to_be_visible()

    def test_per_gpu_panel_renders_cards(self, settings_page: Page) -> None:
        # mock_system_status renders 2 GPUs by default.
        expect(settings_page.locator("#gpuDetecting")).to_be_hidden(timeout=3000)
        expect(settings_page.locator("#gpuConfigList .gpu-tuning-threads")).to_have_count(2)

    def test_rescan_gpus_redraws_the_panel(self, settings_page: Page) -> None:
        called = mock_system_rescan_gpus(settings_page)
        cards = settings_page.locator("#gpuConfigList .gpu-tuning-threads")
        expect(cards).to_have_count(2)

        button = settings_page.locator("#gpuRescanBtn")
        with settings_page.expect_response("**/api/system/rescan-gpus"):
            button.click()
        expect(cards).to_have_count(1)
        expect(settings_page.locator("#gpuConfigList")).to_contain_text("Test GPU 0")
        expect(button).to_be_enabled()
        assert called == [True]

    def test_a_rescan_whose_check_failed_keeps_the_list_and_says_why(self, settings_page: Page) -> None:
        cards = settings_page.locator("#gpuConfigList .gpu-tuning-threads")
        expect(cards).to_have_count(2)
        settings_page.route(
            "**/api/system/rescan-gpus",
            lambda route: route.fulfill(
                json={"gpus": [], "gpu_check_unfinished": "", "gpu_check_error": "The GPU check failed: boom."}
            ),
        )

        settings_page.locator("#gpuRescanBtn").click()

        expect(settings_page.locator(".toast").filter(has_text="The GPU check failed: boom.")).to_be_visible()
        expect(cards).to_have_count(2)

    def test_a_failed_gpu_check_is_not_reported_as_no_gpu(self, authed_page: Page, app_url: str) -> None:
        mock_settings_get(authed_page)
        mock_worker_groups(authed_page)
        mock_setup_status(authed_page, complete=True, plex_authenticated=True)
        authed_page.route("**/api/system/status", lambda r: r.fulfill(status=500, json={"error": "driver crashed"}))
        authed_page.goto(f"{app_url}/settings")

        gpus = authed_page.locator("#gpuConfigList")
        expect(gpus).to_contain_text("Couldn't detect GPUs: driver crashed")
        expect(gpus).not_to_contain_text("No GPU detected")

    def test_gpu_tuning_does_not_edit_worker_allocation(self, settings_page: Page) -> None:
        expect(settings_page.locator("#gpuDetecting")).to_be_hidden(timeout=3000)
        tuning = settings_page.locator(".gpu-tuning-threads").first
        tuning.fill("4")
        config = settings_page.evaluate("collectGpuConfig()")
        assert config[0]["ffmpeg_threads"] == 4
        assert all("workers" not in gpu and "enabled" not in gpu for gpu in config)


@pytest.mark.e2e
class TestSettingsSteppers:
    def test_cpu_group_count_is_staged_until_apply(self, settings_page: Page) -> None:
        settings_page.locator('[data-edit="cpu"]').click()
        count = settings_page.locator("#workerGroupMembers [data-member] [data-count]")
        expect(count).to_have_value("1")
        count.fill("2")
        expect(settings_page.locator("#workerGroupApplyRow")).to_be_visible()
        settings_page.locator("#workerGroupApply").click()
        row = settings_page.locator('[data-group-id="cpu"]')
        expect(row.locator(".worker-group-control-label")).to_have_text("Workers")
        expect(row.locator('[aria-label="Configured workers"]')).to_have_text("2")
        settings_page.reload()
        expect(row.locator('[aria-label="Configured workers"]')).to_have_text("2")


@pytest.mark.e2e
class TestSettingsLoadFailure:
    def test_nothing_is_saved_when_the_settings_did_not_load(self, authed_page: Page, app_url: str) -> None:
        """The page then shows its HTML defaults, which must never be posted over the stored settings."""
        mock_worker_groups(authed_page)
        mock_setup_status(authed_page, complete=True, plex_authenticated=True)
        mock_system_status(authed_page)
        mock_settings_backups(authed_page)
        posted = capture_settings_save(authed_page)

        def refuse(route) -> None:
            if route.request.method == "GET":
                route.fulfill(status=500, json={"error": "boom"})
            else:
                route.fallback()

        authed_page.route("**/api/settings", refuse)
        authed_page.goto(f"{app_url}/settings")
        expect(authed_page.locator("#settingsLoadError")).to_be_visible()
        expect(authed_page.locator("#configBackupKeep")).to_be_disabled()

        field = authed_page.locator("#thumbnailInterval")
        field.fill("7")
        field.press("Tab")
        authed_page.wait_for_timeout(1500)  # past auto-save's debounce

        assert posted == []


@pytest.mark.e2e
class TestSettingsAuth:
    def test_the_set_button_posts_both_copies_of_the_new_token(self, settings_page: Page) -> None:
        captured = mock_token_set(settings_page, ok=True)
        settings_page.locator("#customAuthToken").fill("brand-new-tok-1")
        settings_page.locator("#customAuthTokenConfirm").fill("brand-new-tok-1")
        settings_page.locator("#section-auth").get_by_role("button", name=SET_BUTTON).click()

        with settings_page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/token/set"), timeout=5000
        ):
            accept_app_confirm(settings_page)

        assert captured == [{"token": "brand-new-tok-1", "confirm_token": "brand-new-tok-1"}]

    @pytest.mark.parametrize(
        ("token", "confirmation", "message"),
        [
            ("", "", "Enter an access token first."),
            ("short", "short", "The access token must be at least 8 characters."),
            ("brand-new-tok-1", "brand-new-tok-2", "The two access tokens do not match."),
        ],
        ids=["empty", "too_short", "different"],
    )
    def test_a_refused_token_says_why_and_is_not_sent(
        self, settings_page: Page, token: str, confirmation: str, message: str
    ) -> None:
        captured = mock_token_set(settings_page, ok=True)
        settings_page.locator("#customAuthToken").fill(token)
        settings_page.locator("#customAuthTokenConfirm").fill(confirmation)

        settings_page.locator("#section-auth").get_by_role("button", name=SET_BUTTON).click()

        expect(settings_page.locator("#customTokenResult")).to_have_text(message)
        expect(settings_page.locator("#appConfirmModal")).to_be_hidden()
        assert captured == []

    def test_the_regenerate_button_calls_the_endpoint(self, settings_page: Page) -> None:
        called = mock_token_regenerate(settings_page)
        settings_page.get_by_role("button", name="Regenerate token").click()

        with settings_page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/token/regenerate"), timeout=5000
        ):
            accept_app_confirm(settings_page)

        assert called == [True]
        expect(settings_page.locator("#newTokenValue")).to_have_value(NEW_ACCESS_TOKEN)

    def test_a_refused_copy_of_the_new_token_does_not_report_success(self, settings_page: Page) -> None:
        mock_token_regenerate(settings_page)
        settings_page.get_by_role("button", name="Regenerate token").click()
        accept_app_confirm(settings_page)
        expect(settings_page.locator("#newTokenValue")).to_have_value(NEW_ACCESS_TOKEN)
        # Both ways of copying refuse, as a browser may over plain http.
        settings_page.evaluate(
            "Object.defineProperty(navigator, 'clipboard', { value: undefined }); document.execCommand = () => false;"
        )

        settings_page.locator("#newTokenCopyBtn").click()

        expect(settings_page.locator("#toastBody")).to_have_text("Select the token and copy it yourself.")

        expect(settings_page.locator("#newTokenValue")).to_have_value(NEW_ACCESS_TOKEN)


@pytest.mark.e2e
class TestSettingsAutosave:
    def test_nothing_is_saved_until_the_settings_load(self, authed_page: Page, app_url: str) -> None:
        mock_worker_groups(authed_page)
        mock_setup_status(authed_page, complete=True, plex_authenticated=True)
        mock_system_status(authed_page)
        mock_settings_backups(authed_page)
        saved = capture_settings_save(authed_page)
        app_is_up = [False]

        def settings(route: Route) -> None:
            if route.request.method == "GET" and not app_is_up[0]:
                route.fulfill(status=500, json={"error": "The app is restarting"})
            else:
                route.fallback()

        mock_settings_get(authed_page)
        authed_page.route("**/api/settings", settings)
        authed_page.goto(f"{app_url}/settings")

        error = authed_page.locator("#settingsLoadError")
        expect(error).to_contain_text("The app is restarting")
        expect(authed_page.locator("#section-processing")).to_have_attribute("inert", "")
        # Even a change the page hears about saves nothing: the form still shows its defaults.
        authed_page.locator("#thumbnailInterval").dispatch_event("change")

        app_is_up[0] = True
        authed_page.locator("#settingsLoadRetry").click()

        expect(error).to_be_hidden()
        expect(authed_page.locator("#gpuConfigList .gpu-tuning-threads")).to_have_count(2)
        interval = authed_page.locator("#thumbnailInterval")
        # A field that loses focus unchanged saves nothing, so the first post is the change below.
        interval.focus()
        interval.blur()
        with authed_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/settings")):
            interval.fill("7")
            interval.blur()
        assert [body["thumbnail_interval"] for body in saved] == [7]

    def test_picking_a_backup_and_typing_a_token_save_nothing(self, settings_page: Page) -> None:
        saved = capture_settings_save(settings_page)
        backup = settings_page.locator("#backupSelect-0")
        oldest = backup.locator("option").last.get_attribute("value")

        backup.select_option(oldest)
        token = settings_page.locator("#customAuthToken")
        token.fill("a-token-being-typed")
        token.blur()
        # A change autosave does save proves the two above had their chance to post first.
        interval = settings_page.locator("#thumbnailInterval")
        with settings_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/settings")):
            interval.fill("7")
            interval.blur()

        assert [body["thumbnail_interval"] for body in saved] == [7]
        expect(backup).to_have_value(oldest)


@pytest.mark.e2e
class TestAutosaveRetry:
    @staticmethod
    def _saves(page: Page) -> list[Route]:
        """Hold every settings save, so the test decides which one fails."""
        held: list[Route] = []

        def settings(route: Route) -> None:
            if route.request.method == "POST":
                held.append(route)
            else:
                route.fallback()

        page.route("**/api/settings", settings)
        return held

    def test_retry_clears_the_mark_on_the_field_that_failed(self, settings_page: Page) -> None:
        held = self._saves(settings_page)
        field = settings_page.locator("#thumbnailInterval")
        field.fill("7")
        field.blur()
        wait_until(settings_page, lambda: len(held) == 1)
        held[0].fulfill(status=500, json={"error": "read-only"})
        expect(field).to_have_class(re.compile(r"\bis-save-error\b"))

        settings_page.get_by_text("Not saved. Retry").click()
        wait_until(settings_page, lambda: len(held) == 2)
        held[1].fulfill(json={"success": True})

        expect(settings_page.locator("#saveStatusIndicator")).to_contain_text("Saved")
        expect(field).not_to_have_class(re.compile(r"\bis-save-error\b"))

    def test_a_save_queued_behind_a_failed_one_clears_its_mark_too(self, settings_page: Page) -> None:
        held = self._saves(settings_page)
        interval = settings_page.locator("#thumbnailInterval")
        interval.fill("7")
        interval.blur()
        wait_until(settings_page, lambda: len(held) == 1)
        settings_page.locator("#thumbnailQuality").fill("6")
        held[0].fulfill(status=500, json={"error": "read-only"})
        wait_until(settings_page, lambda: len(held) == 2)
        held[1].fulfill(json={"success": True})

        expect(settings_page.locator("#saveStatusIndicator")).to_contain_text("Saved")
        expect(interval).not_to_have_class(re.compile(r"\bis-save-error\b"))


@pytest.mark.e2e
class TestSettingsBackupsPanel:
    def test_panel_renders_three_entries_newest_first(self, settings_page: Page) -> None:
        # The default mock holds two dated backups and one legacy .bak of settings.json, newest first.
        expect(settings_page.locator("#backupRestorePanel")).to_contain_text("legacy", timeout=3000)
        select = settings_page.locator("#backupSelect-0")
        assert select.locator("option").evaluate_all("options => options.map(o => o.value)") == [
            "settings.json.20260201-100000.bak",
            "settings.json.20260101-100000.bak",
            "settings.json.bak",
        ]
        expect(select).to_have_value("settings.json.20260201-100000.bak")

    def test_restore_specific_backup_posts_filename(self, settings_page: Page) -> None:
        captured = capture_settings_backups_restore(settings_page)
        # The dropdown defaults to the first <option> (the newest
        # 20260201-100000 timestamp from the default mock). The lone
        # "Restore selected" button reads the select's value, so a
        # plain click on it posts the newest backup filename. Restore
        # is gated by an appConfirm modal — accept it to fire the POST.
        settings_page.locator("#backupRestorePanel button:has-text('Restore')").first.click()
        with settings_page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/settings/backups/restore"),
            timeout=5000,
        ) as req_info:
            accept_app_confirm(settings_page)
        req_info.value  # noqa: B018 — waiting for the response, not the request, means the mock has recorded the body
        assert captured, "POST /api/settings/backups/restore never fired"
        assert captured[0]["file"] == "settings.json"
        # Newest entry is the timestamped one.
        assert "20260201-100000" in (captured[0].get("backup") or "")

    def test_picking_a_backup_saves_nothing_and_restore_names_it(self, settings_page: Page) -> None:
        saves = capture_settings_save(settings_page)
        captured = capture_settings_backups_restore(settings_page)
        picked = "settings.json.20260101-100000.bak"
        select = settings_page.locator("#backupSelect-0")

        select.select_option(picked)
        # Autosave rings a control as soon as it saves for it, and the ring fades: read it once, at once.
        assert "is-sav" not in select.get_attribute("class")
        settings_page.locator('[data-restore-file="settings.json"]').click()
        with settings_page.expect_response("**/api/settings/backups/restore", timeout=5000):
            accept_app_confirm(settings_page)

        assert captured == [{"file": "settings.json", "backup": picked}]
        assert saves == []

    def test_after_a_restore_the_page_shows_the_restored_values_and_saves_nothing(self, settings_page: Page) -> None:
        capture_settings_backups_restore(settings_page)
        interval = settings_page.locator("#thumbnailInterval")
        expect(interval).to_have_value("2")
        # From here on the server answers with what the backup holds.
        mock_settings_get(settings_page, {**SETTINGS_DEFAULTS, "thumbnail_interval": 9})
        saved = capture_settings_save(settings_page)

        settings_page.locator("#backupRestorePanel button:has-text('Restore')").first.click()
        accept_app_confirm(settings_page)

        expect(settings_page.locator("#toastNotification")).to_contain_text("settings.json restored from")
        expect(interval).to_have_value("9")
        # Leaving a field would auto-save anything the page still held from before the restore.
        interval.focus()
        interval.blur()
        settings_page.wait_for_timeout(1500)
        assert saved == []

    def test_a_backup_that_cant_be_read_cant_be_picked(self, authed_page: Page, app_url: str) -> None:
        """The server refuses it (cut short, say), so it is marked and skipped, and a file with no other is left
        without a Restore button to press."""

        def backup(name: str, stamp: str, mtime: float, readable: bool) -> dict:
            filename = f"{name}.{stamp}.bak"
            return {
                "filename": filename,
                "path": f"/config/{filename}",
                "timestamp": stamp,
                "mtime": mtime,
                "legacy": False,
                "readable": readable,
            }

        def row(name: str, backups: list[dict]) -> dict:
            return {
                "name": name,
                "live_path": f"/config/{name}",
                "live_mtime": 1000.0,
                "backups": backups,
                "has_bak": True,
                "bak_newer": False,
            }

        files = [
            row(
                "settings.json",
                [
                    backup("settings.json", "20260201-100000", 3000.0, False),
                    backup("settings.json", "20260101-100000", 500.0, True),
                ],
            ),
            row("schedules.json", [backup("schedules.json", "20260201-100000", 3000.0, False)]),
        ]
        mock_settings_get(authed_page)
        mock_worker_groups(authed_page)
        mock_setup_status(authed_page, complete=True, plex_authenticated=True)
        mock_system_status(authed_page)
        mock_settings_backups(authed_page, files)
        capture_settings_save(authed_page)
        captured = capture_settings_backups_restore(authed_page)
        authed_page.goto(f"{app_url}/settings")
        authed_page.wait_for_load_state("domcontentloaded")

        panel = authed_page.locator("#backupRestorePanel")
        cut_short = panel.locator('option[value="settings.json.20260201-100000.bak"]')
        expect(cut_short).to_contain_text("(can't be read)", timeout=3000)
        expect(cut_short).to_be_disabled()
        expect(panel.locator('[data-restore-file="schedules.json"]')).to_be_disabled()
        panel.locator('[data-restore-file="settings.json"]').click()
        with authed_page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/settings/backups/restore"),
            timeout=5000,
        ) as req_info:
            accept_app_confirm(authed_page)
        req_info.value  # noqa: B018 — waiting for the response, not the request, means the mock has recorded the body
        assert captured == [{"file": "settings.json", "backup": "settings.json.20260101-100000.bak"}]


@pytest.mark.e2e
class TestSettingsPauseScheduleLoad:
    def test_a_failed_load_leaves_the_card_read_only_until_check_again_works(
        self, authed_page: Page, app_url: str
    ) -> None:
        failing = [True]

        def quiet_hours(route: Route) -> None:
            if failing[0]:
                route.fulfill(status=500, json={"error": "The app is restarting"})
            else:
                window = {"start": "09:00", "end": "17:00", "days": ["mon"]}
                route.fulfill(json={"enabled": True, "windows": [window]})

        authed_page.route("**/api/quiet-hours", quiet_hours)
        open_settings(authed_page, app_url)
        ids = ("quietHoursEnabled", "quietHoursAddWindowBtn", "quietHoursSaveBtn")
        controls = [authed_page.locator(f"#{control_id}") for control_id in ids]
        error = authed_page.locator("#quietHoursLoadError")
        expect(error).to_contain_text("The app is restarting")
        for control in controls:
            expect(control).to_be_disabled()

        failing[0] = False
        error.get_by_role("button", name="Check again").click()

        expect(error).to_have_count(0)
        for control in controls:
            expect(control).to_be_enabled()
        expect(authed_page.locator(".qh-window-start")).to_have_value("09:00")


@pytest.mark.e2e
class TestThumbnailQualityDirection:
    """Issue #286 — the page must not invert the qscale.

    ``thumbnail_quality`` is passed verbatim to FFmpeg's ``-q:v``, so lower
    is better.  The tooltip claimed the opposite and users cranked the
    slider up expecting sharper thumbs.
    """

    def test_the_info_dialog_states_lower_is_better(self, settings_page: Page) -> None:
        text = settings_page.evaluate("document.getElementById('infoThumbnailQualityTpl').content.textContent")
        assert "2 is sharpest" in text

    def test_visible_label_hints_direction_without_hovering(self, settings_page: Page) -> None:
        label = settings_page.locator('label[for="thumbnailQuality"]')
        expect(label).to_contain_text("lower = sharper")


@pytest.mark.e2e
class TestSettingsPolish:
    def test_pause_chart_is_hidden_when_quiet_hours_are_off(self, settings_page: Page) -> None:
        enabled = settings_page.locator("#quietHoursEnabled")
        if enabled.is_checked():
            enabled.evaluate("el => { el.checked = false; el.dispatchEvent(new Event('change', { bubbles: true })); }")
        expect(settings_page.locator("#pauseWeekCard")).to_be_hidden()
        expect(settings_page.locator("#quietHoursNextHint")).to_have_text(
            "Windows are saved but not applied while this is off."
        )

    def test_the_sidebar_dot_follows_the_state_of_the_pause_badge(self, settings_page: Page) -> None:
        dot = settings_page.locator("#settingsNavPauseDot")
        badge = settings_page.locator("#quietHoursStateBadge")
        set_state = "(el, state) => { el.dataset.state = state; el.textContent = 'reworded'; }"

        badge.evaluate(set_state, "scheduled")
        expect(dot).not_to_have_attribute("hidden", "")

        badge.evaluate(set_state, "off")
        expect(dot).to_have_attribute("hidden", "")

    def test_pause_chart_shows_when_quiet_hours_are_on(self, settings_page: Page) -> None:
        enabled = settings_page.locator("#quietHoursEnabled")
        enabled.evaluate("el => { el.checked = true; el.dispatchEvent(new Event('change', { bubbles: true })); }")
        expect(settings_page.locator("#pauseWeekCard")).to_be_visible()

    def test_removing_the_last_pause_window_says_there_are_none(self, authed_page: Page, app_url: str) -> None:
        saved = {"enabled": True, "windows": [{"start": "23:00", "end": "07:00", "days": ["mon"]}]}
        authed_page.route("**/api/quiet-hours", lambda route: _fulfill_json(route, saved))
        page = open_settings(authed_page, app_url)
        empty = page.locator("#quietHoursEmpty")
        rows = page.locator("#quietHoursWindows .qh-window")
        expect(rows).to_have_count(1)
        expect(empty).to_be_hidden()

        rows.locator(".qh-window-remove").click()
        expect(empty).to_be_visible()

        page.locator("#quietHoursAddWindowBtn").click()
        expect(empty).to_be_hidden()

    def test_a_failed_pause_schedule_load_does_not_claim_there_are_no_windows(
        self, authed_page: Page, app_url: str
    ) -> None:
        authed_page.route("**/api/quiet-hours", lambda route: _fulfill_json(route, {"error": "boom"}, 500))
        page = open_settings(authed_page, app_url)

        expect(page.locator("#quietHoursLoadError")).to_be_visible()
        expect(page.locator("#quietHoursEmpty")).to_be_hidden()

    def test_pause_hint_uses_the_app_time_zone_when_the_worker_groups_answer_comes_late(
        self, authed_page: Page, app_url: str
    ) -> None:
        # Monday 00:30 in the browser's zone (UTC) is Monday 11:30 in the app's (Australia/Sydney).
        authed_page.context.new_cdp_session(authed_page).send("Emulation.setTimezoneOverride", {"timezoneId": "UTC"})
        authed_page.clock.set_fixed_time(datetime(2026, 1, 5, 0, 30, tzinfo=UTC))
        saved = {"enabled": True, "windows": [{"start": "11:00", "end": "12:00", "days": ["mon"]}]}
        authed_page.route("**/api/quiet-hours", lambda route: _fulfill_json(route, saved))
        mock_settings_get(authed_page)
        groups = mock_worker_groups(authed_page)["state"]
        held: list = []
        authed_page.route("**/api/worker-groups", lambda route: held.append(route))
        mock_setup_status(authed_page, complete=True, plex_authenticated=True)
        mock_system_status(authed_page)
        authed_page.goto(f"{app_url}/settings")
        hint = authed_page.locator("#quietHoursNextHint")
        expect(hint).to_contain_text("Next pause")
        wait_until(authed_page, lambda: held)

        _fulfill_json(held[0], groups)

        expect(hint).to_have_text("Everything is paused, including current files.")

    def test_pause_rules_sentence_lives_in_the_info_dialog_when_page_loads(self, settings_page: Page) -> None:
        assert "Missed scheduled jobs are not caught up" in settings_page.evaluate(
            "document.getElementById('infoPauseRulesTpl').content.textContent"
        )

    def test_a_checked_switch_is_filled_with_the_accent_colour(self, settings_page: Page) -> None:
        switch = settings_page.locator("#frameReuseEnabled")
        expect(switch).to_be_checked()
        accent = settings_page.evaluate(
            """() => {
                const probe = document.createElement('div');
                probe.style.background = 'var(--accent-fill)';
                document.body.appendChild(probe);
                const colour = getComputedStyle(probe).backgroundColor;
                probe.remove();
                return colour;
            }"""
        )
        expect(switch).to_have_css("background-color", accent)

    def test_markers_decision_link_has_an_accessible_name(self, settings_page: Page) -> None:
        link = settings_page.locator("#markersHowItDecidesMore")
        # The link sits in a collapsed fold, so read its text rather than its rendered text.
        assert (link.text_content() or "").strip() or link.get_attribute("aria-label")

    def test_section_subtitles_fit_on_one_line_when_desktop(self, settings_page: Page) -> None:
        settings_page.set_viewport_size(DESKTOP)
        subtitles = settings_page.locator(".sec-desc:visible")
        expect(subtitles.first).to_be_visible()
        lines = subtitles.evaluate_all(
            "els => els.map(e => Math.round(e.getBoundingClientRect().height / parseFloat(getComputedStyle(e).lineHeight)))"
        )
        assert lines == [1] * len(lines)

    def test_backup_restore_panel_is_neutral_when_page_loads(self, settings_page: Page) -> None:
        expect(settings_page.locator("#section-backups .danger-zone")).to_have_count(0)
        expect(settings_page.locator("#section-backups .restore-zone")).to_be_visible()


@pytest.mark.e2e
class TestSettingsFullBackup:
    def test_block_shows_buttons_and_token_warning(self, settings_page: Page) -> None:
        block = settings_page.locator("#fullBackupBlock")

        expect(block.get_by_role("button", name="Download backup")).to_be_visible()
        expect(block.get_by_role("button", name="Restore from backup")).to_be_visible()
        expect(block).to_contain_text("This file holds the tokens")
        expect(settings_page.locator("#fullBackupPending")).to_be_hidden()

    def test_restore_confirms_then_posts_multipart(self, settings_page: Page) -> None:
        captured = mock_full_backup_restore(settings_page)

        settings_page.locator("#fullBackupFile").set_input_files(
            {"name": "backup.zip", "mimeType": "application/zip", "buffer": b"PK\x03\x04zipbytes"}
        )
        with settings_page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/settings/full-backup/restore"),
            timeout=5000,
        ) as response_info:
            accept_app_confirm(settings_page)
        response_info.value  # noqa: B018 — waiting for the response means the mock has recorded the request

        assert captured, "POST /api/settings/full-backup/restore never fired"
        assert captured[0]["content_type"].startswith("multipart/form-data")
        assert b'name="backup"' in captured[0]["body"]
        assert b"zipbytes" in captured[0]["body"]
        expect(settings_page.locator("#toastNotification")).to_contain_text("Restored settings.json, auth.json")

    def test_pending_notice_when_list_reports_it(self, authed_page: Page, app_url: str) -> None:
        mock_settings_get(authed_page)
        mock_worker_groups(authed_page)
        mock_setup_status(authed_page, complete=True, plex_authenticated=True)
        mock_system_status(authed_page)
        mock_settings_backups(authed_page, markers_restore_pending=True)
        authed_page.goto(f"{app_url}/settings")
        authed_page.wait_for_load_state("domcontentloaded")

        expect(authed_page.locator("#fullBackupPending")).to_be_visible()
        expect(authed_page.locator("#fullBackupPending")).to_contain_text("Restart the container")


@pytest.mark.e2e
class TestSettingsAutoSavePostsOnlyChanges:
    """Each POST writes settings.json and a backup, so only a real change may send one, once."""

    def test_leaving_an_untouched_field_posts_nothing_and_an_edit_posts_once(self, settings_page: Page) -> None:
        posted = capture_settings_save(settings_page)
        days = settings_page.locator("#jobHistoryDays")
        days.focus()
        days.blur()

        with settings_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/settings")):
            days.fill("45")
            days.press("Tab")
        settings_page.wait_for_timeout(500)  # a second POST would be sent straight after the first

        assert [body["job_history_days"] for body in posted] == [45]

    def test_a_gpu_thread_edit_posts_once(self, settings_page: Page) -> None:
        posted = capture_settings_save(settings_page)
        threads = settings_page.locator("#gpuConfigList .gpu-tuning-threads").first

        with settings_page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/settings")):
            threads.fill("4")
            threads.press("Tab")
        settings_page.wait_for_timeout(500)

        assert [body["gpu_config"][0]["ffmpeg_threads"] for body in posted] == [4]
