"""The −/+ stepper on the numeric inputs of /settings: what a click shows and saves, and that it stops at the limits.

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
    page = open_settings(authed_page, app_url, settings={**SETTINGS_DEFAULTS, "scan_workers": 32})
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


@pytest.mark.parametrize(
    ("input_id", "lowest", "highest"),
    [
        ("scanWorkers", 0, 256),
        ("thumbnailInterval", 1, 60),
        ("logRetentionCount", 1, 50),
    ],
)
def test_a_click_past_a_limit_changes_nothing(settings_page: Page, input_id: str, lowest: int, highest: int) -> None:
    field = settings_page.locator(f"#{input_id}")
    minus, plus = _button(field, "minus"), _button(field, "plus")

    field.fill(str(lowest))
    minus.click()
    expect(field).to_have_value(str(lowest))
    plus.click()
    expect(field).to_have_value(str(lowest + 1))

    field.fill(str(highest))
    plus.click()
    expect(field).to_have_value(str(highest))
    minus.click()
    expect(field).to_have_value(str(highest - 1))


def test_the_minus_button_is_on_once_a_saved_value_above_the_limit_loads(authed_page: Page, app_url: str) -> None:
    page = open_settings(authed_page, app_url, settings={**SETTINGS_DEFAULTS, "scan_workers": 4})
    field = page.locator("#scanWorkers")

    expect(field).to_have_value("4")
    expect(_button(field, "minus")).to_be_enabled()
