"""Support link wiring: navbar coffee cup, Star button, and FUNDING.yml.

The Ko-fi handle is duplicated across two files (base.html and
.github/FUNDING.yml). These tests pin them together so renaming the
account in one place fails loudly instead of shipping a dead link.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

import pytest

from tests.signed_in import sign_in

SPONSOR_URL = "https://ko-fi.com/stevezau"
STAR_URL = "https://github.com/stevezau/media_preview_generator"
REPO_ROOT = Path(__file__).resolve().parent.parent


SHARED_FLASK_APP = "signed_in"


@pytest.fixture
def authenticated_client(client):
    return sign_in(client)


@dataclass
class _Anchor:
    attrs: dict[str, str]
    icon_classes: list[set[str]] = field(default_factory=list)
    text: str = ""

    def has_icon(self, *required: str) -> bool:
        return any(set(required) <= classes for classes in self.icon_classes)


class _AnchorCollector(HTMLParser):
    """Collects each <a> with its attributes, descendant <i> classes, and text.

    The icon classes matter as much as the href: the sponsor CSS is keyed on them.
    """

    def __init__(self) -> None:
        super().__init__()
        self.anchors: list[_Anchor] = []
        self._open: _Anchor | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        if tag == "a":
            self._open = _Anchor(attrs=attr_map)
            self.anchors.append(self._open)
        elif tag == "i" and self._open is not None:
            self._open.icon_classes.append(set(attr_map.get("class", "").split()))

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._open = None

    def handle_data(self, data: str) -> None:
        if self._open is not None and data.strip():
            self._open.text = f"{self._open.text} {data.strip()}".strip()


def _anchors_to(html: str, href: str) -> list[_Anchor]:
    parser = _AnchorCollector()
    parser.feed(html)
    return [a for a in parser.anchors if a.attrs.get("href") == href]


def _sponsor_anchors(html: str) -> list[_Anchor]:
    return _anchors_to(html, SPONSOR_URL)


@pytest.fixture
def dashboard_html(authenticated_client) -> str:
    response = authenticated_client.get("/")
    assert response.status_code == 200
    return response.get_data(as_text=True)


class TestSponsorLinksInNavbar:
    def test_renders_only_the_navbar_cup(self, dashboard_html):
        """One entry point: the always-visible coffee cup. The Help menu no longer repeats it."""
        anchors = _sponsor_anchors(dashboard_html)

        assert [a.attrs.get("id", "") for a in anchors] == ["sponsorLinkBtn"]

    def test_help_menu_links_to_the_repo(self, dashboard_html):
        start = dashboard_html.index('aria-labelledby="helpMenuBtn"')
        help_menu = dashboard_html[start : dashboard_html.index("</ul>", start)]

        assert [a.text for a in _anchors_to(help_menu, STAR_URL)] == ["GitHub repository"]

    def test_the_cup_opens_safely_and_is_styled_and_labelled(self, dashboard_html):
        """All sponsor CSS keys on ``.sponsor-cup``; the desktop cup is icon-only and the phone menu shows the text."""
        (cup,) = _sponsor_anchors(dashboard_html)

        assert cup.attrs.get("target") == "_blank"
        assert cup.attrs.get("rel") == "noopener noreferrer"
        assert cup.attrs.get("aria-label") == "Buy me a coffee on Ko-fi"
        assert cup.attrs.get("title") == "Buy me a coffee on Ko-fi"
        assert cup.has_icon("bi", "bi-cup-hot-fill", "sponsor-cup"), cup.icon_classes
        assert cup.text == "Buy me a coffee"

    def test_cup_renders_on_every_page_not_just_the_dashboard(self, authenticated_client):
        """It lives in base.html, so a page that overrides blocks must keep it."""
        response = authenticated_client.get("/settings")
        assert response.status_code == 200

        assert len(_sponsor_anchors(response.get_data(as_text=True))) == 1


class TestStarButton:
    def test_star_opens_the_repo_in_a_new_tab_with_its_name(self, dashboard_html):
        """There is no URL that stars a repo, so Star opens the repo page where GitHub's button is."""
        star = next(a for a in _anchors_to(dashboard_html, STAR_URL) if a.attrs.get("id") == "navStarBtn")

        assert star.attrs.get("aria-label") == "Star Media Preview Generator on GitHub"
        assert star.attrs.get("title") == "Star Media Preview Generator on GitHub"
        assert star.attrs.get("target") == "_blank"
        assert star.attrs.get("rel") == "noopener noreferrer"
        assert star.has_icon("bi", "bi-star-fill", "navbar-star")
        # Desktop word, then the phone menu's longer label (CSS shows one of them).
        assert star.text == "Star Star on GitHub"


class TestFundingConfig:
    def test_funding_yml_targets_the_same_account_as_the_ui(self):
        """GitHub reads FUNDING.yml from the default branch to render the repo's Sponsor button."""
        funding = REPO_ROOT / ".github" / "FUNDING.yml"
        assert funding.is_file(), "FUNDING.yml is missing — the repo Sponsor button won't render"

        handle = SPONSOR_URL.rsplit("/", 1)[-1]
        # Match active directives only — a raw substring search would also pass on a
        # fully commented-out file, which renders no button at all.
        directives = [
            line.strip()
            for line in funding.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        assert f"ko_fi: {handle}" in directives, (
            f"FUNDING.yml must actively declare '{handle}' to match the in-app Ko-fi links; got {directives}"
        )
