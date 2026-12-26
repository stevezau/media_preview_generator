"""The docs site's stylesheet on a narrow phone."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import Page

pytestmark = pytest.mark.e2e
CSS = (Path(__file__).parents[2] / "docs/assets/css/main.css").read_text(encoding="utf-8")


def test_a_long_button_label_wraps_on_a_320px_phone(page: Page) -> None:
    # On one line it pushed the landing page sideways.
    page.set_viewport_size({"width": 320, "height": 640})
    page.set_content(
        f'<style>{CSS}</style><div class="wrap"><p>'
        '<a class="btn btn--ghost" href="#">See the side-by-side comparison of every server</a></p></div>'
    )
    assert page.evaluate("document.documentElement.scrollWidth") == 320
