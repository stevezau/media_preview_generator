"""The −/+ stepper on the numeric inputs of /settings: what a click shows and saves, and where it stops.

test_settings_page.py covers the worker group counts, which have their own controls.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from playwright.sync_api import Locator, Page, expect

from ._helpers import open_settings
from ._mocks import SETTINGS_DEFAULTS

pytestmark = pytest.mark.e2e


def _button(field: Locator, direction: str) -> Locator:
    return field.locator("..").locator(f".stepper-{direction}")


def _click_and_expect_save(page: Page, button: Locator, sent: Callable[[dict], object], value: object) -> None:
    """Click, then wait for a save of the settings that carries ``value``."""

    def carries_it(response) -> bool:
        request = response.request
        if request.method != "POST" or not request.url.endswith("/api/settings"):
            return False
        return sent(request.post_data_json) == value

    with page.expect_response(carries_it, timeout=5000):
        button.click()


@pytest.mark.parametrize(
    ("input_id", "start", "step", "sent"),
    [
        ("scanWorkers", 32, 1, lambda body: body.get("scan_workers")),
        ("thumbnailInterval", 2, 1, lambda body: body.get("thumbnail_interval")),
        ("logRotationSize", 10, 1, lambda body: body.get("log_rotation_size")),
        ("logRetentionCount", 5, 1, lambda body: body.get("log_retention_count")),
        ("jobHistoryDays", 30, 1, lambda body: body.get("job_history_days")),
        ("frameReuseMaxDiskMb", 2048, 64, lambda body: body.get("frame_reuse", {}).get("max_cache_disk_mb")),
        ("configBackupKeep", 10, 1, lambda body: body.get("config_backup_keep")),
    ],
)
def test_plus_and_minus_change_the_value_by_its_step_and_save_it(
    authed_page: Page, app_url: str, input_id: str, start: int, step: int, sent: Callable[[dict], object]
) -> None:
    page = open_settings(
        authed_page, app_url, settings={**SETTINGS_DEFAULTS, "scan_workers": 32, "config_backup_keep": 10}
    )
    field = page.locator(f"#{input_id}")
    if input_id == "configBackupKeep":
        page.locator("summary", has_text="Pruning rules").click()
    expect(field).to_have_value(str(start))

    def saved(value: int) -> object:
        return f"{value} MB" if input_id == "logRotationSize" else value

    _click_and_expect_save(page, _button(field, "plus"), sent, saved(start + step))
    expect(field).to_have_value(str(start + step))
    _click_and_expect_save(page, _button(field, "minus"), sent, saved(start))
    expect(field).to_have_value(str(start))


def test_saved_values_above_the_minimum_load_with_both_buttons_on(authed_page: Page, app_url: str) -> None:
    saved = {**SETTINGS_DEFAULTS, "scan_workers": 32, "config_backup_keep": 10, "config_backup_max_age_days": 30}
    page = open_settings(authed_page, app_url, settings=saved)
    page.locator("summary", has_text="Pruning rules").click()

    for input_id, value in (("scanWorkers", "32"), ("configBackupKeep", "10"), ("configBackupMaxAgeDays", "30")):
        field = page.locator(f"#{input_id}")
        expect(field).to_have_value(value)
        expect(_button(field, "minus")).to_be_enabled()
        expect(_button(field, "plus")).to_be_enabled()


@pytest.mark.parametrize(
    ("input_id", "lowest", "highest"),
    [
        ("scanWorkers", 0, 256),
        ("thumbnailInterval", 1, 60),
        ("logRetentionCount", 1, 50),
    ],
)
def test_each_button_is_off_at_its_limit(settings_page: Page, input_id: str, lowest: int, highest: int) -> None:
    field = settings_page.locator(f"#{input_id}")
    minus, plus = _button(field, "minus"), _button(field, "plus")

    field.fill(str(lowest))
    expect(minus).to_be_disabled()
    expect(plus).to_be_enabled()
    plus.click()
    expect(minus).to_be_enabled()

    field.fill(str(highest))
    expect(plus).to_be_disabled()
    expect(minus).to_be_enabled()
    minus.click()
    expect(plus).to_be_enabled()
    expect(field).to_have_value(str(highest - 1))
