"""The amber Resume button keeps dark text and a dark icon, also on hover."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from ._helpers import _SOCKET_STUB
from ._mocks import _fulfill_json, mock_dashboard_defaults

pytestmark = pytest.mark.e2e

_ACCENT_INK = "rgb(26, 18, 3)"


def _resume_colors(page: Page) -> list[str]:
    return page.evaluate(
        """() => {
            const b = document.querySelector('.dash-resume'), i = b.querySelector('i');
            return [getComputedStyle(b).color, getComputedStyle(i).color];
        }"""
    )


def test_resume_button_text_and_icon_are_dark_on_amber(authed_page: Page, app_url: str) -> None:
    page = authed_page
    mock_dashboard_defaults(page)
    page.route("**/api/processing/state", lambda route: _fulfill_json(route, {"paused": True}))
    page.add_init_script(_SOCKET_STUB)
    page.goto(f"{app_url}/")
    resume = page.get_by_role("button", name="Resume all processing", exact=True)
    expect(resume).to_be_visible()

    assert _resume_colors(page) == [_ACCENT_INK, _ACCENT_INK]
    resume.hover()
    assert _resume_colors(page) == [_ACCENT_INK, _ACCENT_INK]
