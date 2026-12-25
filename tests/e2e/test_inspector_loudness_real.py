"""Browser-to-Flask loudness contract; only external media-server calls are mocked."""

# ruff: noqa: F811 - imported pytest fixtures are used as test parameters.

from __future__ import annotations

from urllib.parse import quote

import pytest
from playwright.sync_api import Page, expect

from tests.test_inspector_loudness import film, media, native  # noqa: F401 - use the native XML fixture

from ._helpers import serve_flask, sign_in


@pytest.fixture
def app(served_app):
    """The name the borrowed ``native`` fixture asks for."""
    return served_app


@pytest.mark.e2e
def test_native_xml_reaches_browser_through_real_inspector_route(
    page: Page, app, signed_in_client, film, native
) -> None:
    with serve_flask(app) as url:
        sign_in(page, app, signed_in_client, url)
        page.goto(f"{url}/inspector?path={quote(film)}")
        card = page.locator("#inspLoudness [data-server-id='plex-loudness']")
        expect(card).to_contain_text("Available in Plex")
        expect(card).to_contain_text("Loudness analysis by this app is off")
        expect(card.locator("dd")).to_have_text(["-23.1 LUFS", "-2.5 dBTP", "8.2 LU", "-33.6 LUFS", "0.4 dB"])
        expect(card).to_contain_text("Normalization available")
        assert native.query.called
