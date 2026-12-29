"""E2E tests for wizard step 4: per-GPU panel and worker groups.

Regressions covered:

* Per-GPU panel renders one card per detected GPU.
* Turning off a GPU worker group leaves the device tuning editable.
* Rescan GPUs redraws the panel with the rescanned GPUs.
* Next saves the edited worker groups.
* Thumbnail Quality copy states the qscale direction (issue #286).
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._helpers import drive_wizard_to, expect_wizard_step
from ._mocks import (
    WizardMocks,
    mock_settings_get,
    mock_system_rescan_gpus,
    mock_system_status,
    mock_wizard,
)


def _open_step4(page: Page, app_url: str, *, gpus: list[dict] | None = None) -> WizardMocks:
    """Step 4 with its Advanced part open, which holds the worker groups, GPU tuning and thumbnail settings."""
    mocks = mock_wizard(page, gpus=gpus)
    drive_wizard_to(page, app_url, 4)
    expect(page.locator("#step4Next")).to_be_enabled()
    page.locator("#setupHardwareAdvanced > summary").click()
    return mocks


@pytest.mark.e2e
def test_step_4_shows_the_saved_thumbnail_options(wizard_page: Page, app_url_wizard: str) -> None:
    mock_wizard(wizard_page)
    mock_settings_get(wizard_page, settings={"thumbnail_interval": 2, "thumbnail_quality": 6, "gpu_config": []})

    drive_wizard_to(wizard_page, app_url_wizard, 4)

    expect(wizard_page.locator("#thumbnailInterval")).to_have_value("2")
    expect(wizard_page.locator("#thumbnailQuality")).to_have_value("6")
    expect(wizard_page.locator("#qualityValue")).to_have_text("6")


@pytest.mark.e2e
class TestHardwareSummary:
    def test_a_found_gpu_is_named_with_its_workers(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = mock_wizard(
            wizard_page, gpus=[{"type": "NVIDIA", "device": "/dev/nvidia0", "name": "RTX", "status": "ok"}]
        )

        drive_wizard_to(wizard_page, app_url_wizard, 4)

        expect(wizard_page.locator("#hardwareTitle")).to_have_text("Found an NVIDIA GPU")
        rows = wizard_page.locator("#hardwareList li")
        expect(rows).to_have_text(["RTX1 worker", "CPU1 worker"])
        expect(wizard_page.locator("#setupHardwareAdvanced")).not_to_have_attribute("open", "")
        assert mocks.workers_added == [True]

    def test_no_gpu_says_the_cpu_does_the_work(self, wizard_page: Page, app_url_wizard: str) -> None:
        mock_wizard(wizard_page, gpus=[])

        drive_wizard_to(wizard_page, app_url_wizard, 4)

        expect(wizard_page.locator("#hardwareTitle")).to_have_text("No GPU found")
        expect(wizard_page.locator("#hardwareLead")).to_contain_text("The CPU makes the previews")
        expect(wizard_page.locator("#hardwareList li")).to_have_text(["CPU1 worker"])

    def test_the_summary_follows_an_edit_and_next_posts_the_groups_shown(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mocks = _open_step4(wizard_page, app_url_wizard)
        rows = wizard_page.locator("#hardwareList li")
        expect(rows).to_have_text(["Test GPU 01 worker", "Test GPU 1No workers", "CPU1 worker"])
        wizard_page.locator('[data-edit="cpu"]').click()
        wizard_page.locator("#workerGroupMembers [data-member] [data-count]").fill("3")
        wizard_page.locator("#workerGroupEditorApply").click()
        expect(rows.last).to_have_text("CPU3 workers")

        wizard_page.locator("#step4Next").click()

        expect_wizard_step(wizard_page, 5)
        (write,) = mocks.worker_groups["writes"]
        assert write["method"] == "PUT"
        assert [(g["id"], [m["count"] for m in g["members"]]) for g in write["body"]["groups"]] == [
            ("cpu", [3]),
            ("gpu", [1]),
        ]

    def test_next_without_edits_leaves_the_groups_and_finishes_setup(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        mocks = mock_wizard(wizard_page)
        drive_wizard_to(wizard_page, app_url_wizard, 5)

        assert mocks.worker_groups["writes"] == []
        (processing,) = [body for body in mocks.settings_saved if "gpu_config" in body]
        assert [g["device"] for g in processing["gpu_config"]] == ["/dev/nvidia0", "/dev/nvidia1"]
        assert mocks.completed == [True]


@pytest.mark.e2e
class TestPerGpuPanel:
    def test_renders_card_per_detected_gpu(self, wizard_page: Page, app_url_wizard: str) -> None:
        _open_step4(
            wizard_page,
            app_url_wizard,
            gpus=[
                {"type": "nvidia", "device": "/dev/nvidia0", "name": "GPU 0", "status": "ok"},
                {"type": "vaapi", "device": "/dev/dri/renderD128", "name": "iGPU", "status": "ok"},
            ],
        )
        cards = wizard_page.locator("#gpuConfigList .gpu-tuning-threads")
        expect(cards).to_have_count(2)

    def test_device_tuning_changes_threads(self, wizard_page: Page, app_url_wizard: str) -> None:
        _open_step4(wizard_page, app_url_wizard)  # default: 2 GPUs

        tuning = wizard_page.locator(".gpu-tuning-threads").first
        expect(tuning).to_have_value("2")
        tuning.fill("3")
        assert wizard_page.evaluate("collectGpuConfig()[0].ffmpeg_threads") == 3

    def test_zero_group_count_is_rejected(self, wizard_page: Page, app_url_wizard: str) -> None:
        _open_step4(wizard_page, app_url_wizard)

        wizard_page.locator('[data-edit="cpu"]').click()
        wizard_page.locator("#workerGroupMembers [data-member] [data-count]").fill("0")
        expect(wizard_page.locator("#workerGroupMembers [data-member] [data-msgs]")).to_contain_text(
            "enter 1 to 64 workers. Remove the device to use zero."
        )
        wizard_page.locator("#workerGroupEditorApply").click()
        expect(wizard_page.locator("#workerGroupEditorError")).to_contain_text("enter 1 to 64 workers")
        expect(wizard_page.locator("#workerGroupMessage")).to_contain_text("enter 1 to 64 workers")

    def test_disabling_gpu_group_keeps_tuning_editable(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = _open_step4(wizard_page, app_url_wizard)

        wizard_page.locator('[data-enable="gpu"]').uncheck()
        expect(wizard_page.locator("#workerGroupApplyRow")).to_be_visible()
        expect(wizard_page.locator(".gpu-tuning-threads").first).to_be_enabled()
        wizard_page.locator("#workerGroupApply").click()
        expect(wizard_page.locator("#workerGroupMessage")).to_contain_text("saved")
        (write,) = mocks.worker_groups["writes"]
        assert write["method"] == "PUT"
        assert [(g["id"], g["enabled"]) for g in write["body"]["groups"]] == [("cpu", True), ("gpu", False)]

    def test_rescan_gpus_redraws_the_panel(self, wizard_page: Page, app_url_wizard: str) -> None:
        rescanned = [{"type": "nvidia", "device": "/dev/nvidia0", "name": "Test GPU 0", "status": "ok"}]
        called = mock_system_rescan_gpus(wizard_page, rescanned)
        _open_step4(wizard_page, app_url_wizard)
        cards = wizard_page.locator("#gpuConfigList .gpu-tuning-threads")
        expect(cards).to_have_count(2)
        # The status the step reads after a rescan holds the rescan's result.
        mock_system_status(wizard_page, rescanned)

        button = wizard_page.locator("#gpuRescanBtn")
        with wizard_page.expect_response("**/api/system/rescan-gpus"):
            button.click()
        expect(cards).to_have_count(1)
        expect(wizard_page.locator("#gpuConfigList")).to_contain_text("Test GPU 0")
        expect(button).to_be_enabled()
        assert called == [True]

    def test_a_failed_gpu_check_is_shown_instead_of_no_gpu_found(self, wizard_page: Page, app_url_wizard: str) -> None:
        # An empty panel stands for a first check that found nothing.
        _open_step4(wizard_page, app_url_wizard)
        wizard_page.evaluate("document.getElementById('gpuConfigList').innerHTML = ''")
        failed = {"gpus": [], "gpu_check_unfinished": "", "gpu_check_error": "The GPU check failed: boom."}
        for endpoint in ("**/api/system/rescan-gpus", "**/api/system/status"):
            wizard_page.route(endpoint, lambda route: route.fulfill(json=failed))

        wizard_page.locator("#gpuRescanBtn").click()

        panel = wizard_page.locator("#gpuConfigList")
        expect(panel).to_contain_text("The GPU check failed: boom.")
        expect(panel).not_to_contain_text("No GPU found")


@pytest.mark.e2e
class TestWorkerGroupSave:
    def test_cpu_group_draft_saves_before_wizard_advances(self, wizard_page: Page, app_url_wizard: str) -> None:
        mocks = _open_step4(wizard_page, app_url_wizard)

        wizard_page.locator('[data-edit="cpu"]').click()
        cpu = wizard_page.locator("#workerGroupMembers [data-member] [data-count]")
        expect(cpu).to_have_value("1")
        cpu.fill("2")
        wizard_page.locator("#step4Next").click()
        expect(wizard_page.locator('div.setup-step[data-step="5"]')).to_have_class("setup-step active")
        (write,) = mocks.worker_groups["writes"]
        assert write["method"] == "PUT"
        assert [m["count"] for m in write["body"]["groups"][0]["members"]] == [2]


@pytest.mark.e2e
class TestThumbnailQualityDirection:
    """Issue #286 — the wizard's copy of the quality control drifted the same way.

    settings.html and setup.html are independent copies; both shipped the
    inverted scale, so both cells need a row.
    """

    def test_wizard_says_lower_is_sharper(self, wizard_page: Page, app_url_wizard: str) -> None:
        _open_step4(wizard_page, app_url_wizard)

        text = wizard_page.evaluate("document.getElementById('infoThumbnailQualityTpl').content.textContent")
        assert "2 is sharpest" in text

        # setup.html puts the visible hint in the .form-text under the
        # slider, not in the label like settings.html does.
        expect(wizard_page.locator("#qualityValue").locator("..")).to_contain_text("lower = sharper")


@pytest.mark.e2e
class TestWorkerGroupStyling:
    def test_worker_group_rows_are_styled_and_charted_when_wizard_reaches_step4(
        self, wizard_page: Page, app_url_wizard: str
    ) -> None:
        _open_step4(wizard_page, app_url_wizard)
        item = wizard_page.locator("#workerGroupSettings .wg-item").first
        expect(item).to_be_visible()
        # The settings stylesheet gives each group a bordered card; unstyled it would be 0px.
        assert item.evaluate("el => getComputedStyle(el).borderTopWidth") == "1px"
        expect(wizard_page.locator("#workerWeekGraph .wkg-row")).to_have_count(7)
