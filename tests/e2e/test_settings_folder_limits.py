"""Settings, Folder limits: the rows save on their own, and only once every row is valid.

They are left out of the page's autosave. A row the server would refuse (a folder without a leading ``/``, an empty
number) shows what is wrong next to it and nothing is sent, so the stored folder limits stay as they were. The other
fields save as usual.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

STORED = [{"path": "/mnt/usb-share", "max_files": 2}]


def _wait_for_settings(config_dir: str, page: Page, done) -> dict:
    """Poll settings.json until ``done(settings)`` holds (the save is async), then return it."""
    path = Path(config_dir) / "settings.json"
    on_disk: dict = {}
    for _ in range(40):
        try:
            on_disk = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            on_disk = {}
        if done(on_disk):
            return on_disk
        page.wait_for_timeout(200)
    raise AssertionError(f"settings.json never reached the expected state: {on_disk.get('read_limits')!r}")


@pytest.mark.e2e
@pytest.mark.parametrize("backend_real_app", [{"read_limits": STORED}], indirect=True)
class TestFolderLimits:
    def test_a_half_typed_row_keeps_the_stored_limits_and_lets_other_fields_save(
        self, backend_real_page: Page, backend_real_app: tuple[str, str]
    ) -> None:
        app_url, config_dir = backend_real_app
        page = backend_real_page
        page.goto(f"{app_url}/settings")
        rows = page.locator("#readLimitRows .read-limit-row")
        expect(rows).to_have_count(1, timeout=5000)
        expect(rows.nth(0).locator(".read-limit-path")).to_have_value("/mnt/usb-share")

        page.locator("#addReadLimitBtn").click()
        new_row = rows.nth(1)
        # Record every control marked saved: the mark lasts a second, too short to catch with a poll.
        page.evaluate(
            """() => {
                window._markedSaved = new Set();
                new MutationObserver((changes) => changes.forEach((c) => {
                    if (c.target.classList.contains('is-saved')) window._markedSaved.add(c.target.id || c.target.className);
                })).observe(document.querySelector('.settings-content'), {attributes: true, attributeFilter: ['class'], subtree: true});
            }"""
        )
        # Typed for real: the row's own save waits for every row to be valid, while autosave saves the other field.
        new_row.locator(".read-limit-path").press_sequentially("mnt/half-typed")
        page.locator("#thumbnailInterval").fill("7")
        page.locator("#thumbnailInterval").press("Tab")  # a number field saves on change or blur

        on_disk = _wait_for_settings(config_dir, page, lambda s: s.get("thumbnail_interval") == 7)
        assert on_disk["read_limits"] == STORED
        expect(new_row.locator(".read-limit-error")).to_contain_text("Start the folder with /")
        expect(new_row.locator(".read-limit-path")).to_have_class(re.compile(r"(^|\s)is-invalid(\s|$)"))
        page.wait_for_function("window._markedSaved.has('thumbnailInterval')")
        marked = page.evaluate("Array.from(window._markedSaved)")
        assert not any("read-limit" in name for name in marked), f"the invalid row was marked saved: {marked}"

        # Clear the number first: a valid folder beside the default number is a complete row and saves on leaving it.
        new_row.locator(".read-limit-max").fill("")
        new_row.locator(".read-limit-path").fill("/mnt/nas")
        new_row.locator(".read-limit-path").press("Tab")
        expect(new_row.locator(".read-limit-error")).to_contain_text("Enter a whole number of files")
        assert _wait_for_settings(config_dir, page, lambda s: True)["read_limits"] == STORED

        new_row.locator(".read-limit-max").fill("3")
        new_row.locator(".read-limit-max").press("Tab")
        expected = [*STORED, {"path": "/mnt/nas", "max_files": 3}]
        _wait_for_settings(config_dir, page, lambda s: s.get("read_limits") == expected)
        expect(new_row.locator(".read-limit-error")).to_be_hidden()
        page.wait_for_function("Array.from(window._markedSaved).some((name) => name.includes('read-limit-max'))")

        # Another field's autosave leaves the folder limits alone.
        page.locator("#thumbnailInterval").fill("8")
        page.locator("#thumbnailInterval").press("Tab")
        on_disk = _wait_for_settings(config_dir, page, lambda s: s.get("thumbnail_interval") == 8)
        assert on_disk["read_limits"] == expected

        rows.nth(0).locator(".read-limit-remove").click()
        _wait_for_settings(config_dir, page, lambda s: s.get("read_limits") == [{"path": "/mnt/nas", "max_files": 3}])
