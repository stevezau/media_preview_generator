"""What the navbar's browser tests share: opening a page in one of two fonts, and scrolling it."""

from __future__ import annotations

from playwright.sync_api import Page, expect

# Layout runs in this machine's font and in DejaVu Sans, a wider font a Linux browser falls back to (the CI runner's
# fonts wrapped a bar that fit here).
WIDE_FONT = '* { font-family: "DejaVu Sans", sans-serif !important; }'
FONTS = ["page-font", "wide-font"]


def open_under_navbar(page: Page, url: str, font: str = "page-font") -> None:
    """Go to ``url``, wait for the navbar and, for ``wide-font``, put the whole page in the wide font."""
    page.goto(url)
    expect(page.locator("nav.navbar")).to_be_visible()
    if font == "wide-font":
        page.add_style_tag(content=WIDE_FONT)
        assert "DejaVu Sans" in page.evaluate(
            "() => getComputedStyle(document.querySelector('.navbar-brand')).fontFamily"
        )


def scroll_down(page: Page, px: int) -> None:
    """Make the page tall enough to scroll ``px`` and scroll there instantly (some pages set smooth scrolling)."""
    page.evaluate(
        """(px) => {
            const spacer = document.createElement('div');
            spacer.style.height = (px + window.innerHeight) + 'px';
            document.querySelector('main').appendChild(spacer);
            window.scrollTo({top: px, left: 0, behavior: 'instant'});
        }""",
        px,
    )
    page.wait_for_function("(px) => window.scrollY === px", arg=px)
