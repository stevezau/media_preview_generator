"""E2E: the navbar's Automation, Settings and Tools hover menus (base.html, nav_menus.js).

On the full-width bar (1200px and up) each word is a link to its page, and hovering it opens a list of the page's
sections. Tools is the same, except that its list is of pages and its word opens the first of them, the Inspector.
Keyboard: Enter follows the link, ArrowDown / ArrowUp / Space open the list, Escape closes it. In the phone menu a tap
on the word expands the same list. Each section item lands on its section, under the pinned navbar, and is marked as
current while the URL points at it.
"""

from __future__ import annotations

import re
from collections.abc import Generator
from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import Browser, Locator, Page, expect

from ._helpers import DESKTOP, PHONE, _box, _expect_landed
from ._navbar import FONTS, open_under_navbar

ACTIVE = re.compile(r"(^|\s)active(\s|$)")

MENUS = {
    "automation": {
        "toggle": "#navAutomationDropdown",
        "list": "#navAutomationMenu",
        "page": "/automation",
        "items": [
            ("Triggers", "section-webhooks-overview", "Triggers: webhooks that start jobs as new media arrives"),
            ("Schedules", "section-schedules-list", "Schedules: recurring jobs"),
        ],
    },
    "settings": {
        "toggle": "#navSettingsDropdown",
        "list": "#navSettingsMenu",
        "page": "/settings",
        "items": [
            ("Workers", "section-workers", "Workers: groups, job permissions and availability"),
            # Not a section: the Nodes page sits in this list under Workers (its "anchor" is its address).
            ("Nodes", "/nodes", "Nodes: other machines that lend this app their GPU, CPU or Plex database"),
            (
                "Pause schedule",
                "section-worker-quiet-hours",
                "Pause schedule: times when all processing pauses",
            ),
            (
                "Processing options",
                "section-processing",
                "Processing options: job limits, device tuning and thumbnails",
            ),
            ("Intro & Credits", "section-markers", "Intro & Credits: intro and credits markers"),
            ("Logging", "section-logging", "Logging: log level, log files and job history"),
            ("Authentication", "section-auth", "Authentication: the access token that signs in to this app"),
            ("Backups", "section-backups", "Backups: earlier copies of the config files"),
            ("About", "section-about", "About: version and project links"),
        ],
    },
}
OTHER = {"automation": "settings", "settings": "automation"}
SECTION_LINKS = [
    (name, text, anchor)
    for name, menu in MENUS.items()
    for text, anchor, _ in menu["items"]
    if not anchor.startswith("/")
]
# Tools lists pages rather than sections: (text, href, aria-label), and its word opens the first of them.
TOOLS = {
    "toggle": "#navToolsDropdown",
    "list": "#navToolsMenu",
    "page": "/inspector",
    "items": [
        ("Inspector", "/inspector", None),
        ("Library Health", "/library-health", None),
        ("Logs", "/logs", None),
        ("Webhook activity", "/webhook-activity", None),
    ],
}
HOVER_MENUS = {**MENUS, "tools": TOOLS}
# Opened for real below.
TOOLS_PAGES = [(text, href) for text, href, _ in TOOLS["items"]]


@pytest.fixture
def nav_page(authed_page: Page) -> Generator[Page, None, None]:
    """The signed-in page, failing the test on any uncaught script error (a key reaching Bootstrap's handler throws)."""
    errors: list[str] = []
    script_network: list[str] = []
    authed_page.on("pageerror", lambda error: errors.append(str(error)))
    authed_page.on(
        "requestfailed",
        lambda request: (
            script_network.append(f"{request.url}: {request.failure}") if request.resource_type == "script" else None
        ),
    )
    authed_page.on(
        "response",
        lambda response: (
            script_network.append(f"{response.status} {response.url}") if "socket.io" in response.url else None
        ),
    )
    yield authed_page
    assert errors == [], {"page_errors": errors, "script_network": script_network}


def _open(page: Page, app_url: str, path: str = "/", viewport: dict = DESKTOP, font: str = "page-font") -> None:
    page.set_viewport_size(viewport)
    open_under_navbar(page, f"{app_url}{path}", font)


def _items(page: Page, name: str) -> Locator:
    return page.locator(f"{HOVER_MENUS[name]['list']} .dropdown-item")


def _texts(name: str) -> list[str]:
    return [text for text, _, _ in HOVER_MENUS[name]["items"]]


def _hrefs(name: str) -> list[str]:
    if name == "tools":
        return [href for _, href, _ in TOOLS["items"]]
    return [
        anchor if anchor.startswith("/") else f"{MENUS[name]['page']}#{anchor}" for _, anchor, _ in MENUS[name]["items"]
    ]


def _others(name: str) -> list[str]:
    return [other for other in HOVER_MENUS if other != name]


def _expect_open(page: Page, name: str) -> None:
    expect(page.locator(HOVER_MENUS[name]["list"])).to_be_visible()
    expect(page.locator(HOVER_MENUS[name]["toggle"])).to_have_attribute("aria-expanded", "true")


def _expect_closed(page: Page, name: str) -> None:
    expect(page.locator(HOVER_MENUS[name]["list"])).to_be_hidden()
    expect(page.locator(HOVER_MENUS[name]["toggle"])).to_have_attribute("aria-expanded", "false")


def _freeze_clock(page: Page) -> None:
    """Stop the page's fake clock, which ``clock.install()`` leaves running in real time.

    A test that counts the menu's open and close delays with ``clock.run_for`` needs the delays to pass only when it
    says so; on a busy machine the real time between two steps would otherwise fire a delay early.
    """
    page.clock.pause_at(datetime.now(UTC) + timedelta(seconds=10))


def _expect_pointer_over(page: Page, name: str, part: str | None) -> None:
    """Wait until the browser has registered the pointer over the menu's ``toggle`` or ``list`` (None: over neither).

    The tests that drive the page's timers by hand advance the clock right after a move, and the browser sorts out
    which element the pointer is over on its own schedule: on a busy machine the leave or enter can land after the
    clock has moved on, which counts the close delay from the wrong moment.
    """
    for candidate in ("toggle", "list"):
        hovered = page.locator(f"{HOVER_MENUS[name][candidate]}:hover")
        expect(hovered).to_have_count(1 if candidate == part else 0)


def _expect_current(page: Page, name: str, anchor: str | None) -> None:
    """Only the item for ``anchor`` (none when None) is marked current."""
    for _, item_anchor, _ in MENUS[name]["items"]:
        if item_anchor.startswith("/"):
            continue
        item = page.locator(f'{MENUS[name]["list"]} .dropdown-item[data-anchor="{item_anchor}"]')
        if item_anchor == anchor:
            expect(item).to_have_class(ACTIVE)
            expect(item).to_have_attribute("aria-current", "location")
        else:
            expect(item).not_to_have_class(ACTIVE)
            expect(item).not_to_have_attribute("aria-current", "location")


@pytest.mark.e2e
class TestDesktopHover:
    @pytest.mark.parametrize("name", list(HOVER_MENUS))
    def test_hovering_the_word_opens_its_list_and_leaving_closes_it(
        self, nav_page: Page, app_url: str, name: str
    ) -> None:
        menu = HOVER_MENUS[name]
        _open(nav_page, app_url)
        toggle = nav_page.locator(menu["toggle"])
        expect(toggle).to_have_attribute("href", menu["page"])
        expect(toggle).to_have_attribute("aria-haspopup", "true")
        expect(toggle).to_have_attribute("aria-controls", menu["list"].lstrip("#"))
        expect(toggle).not_to_have_attribute("data-bs-toggle", "dropdown")
        _expect_closed(nav_page, name)

        toggle.hover()

        _expect_open(nav_page, name)
        items = _items(nav_page, name)
        expect(items.locator("b")).to_have_text(_texts(name))
        assert [items.nth(i).get_attribute("href") for i in range(items.count())] == _hrefs(name)
        assert [items.nth(i).get_attribute("aria-label") for i in range(items.count())] == [
            label for _, _, label in menu["items"]
        ]
        # The list hangs from the word, not somewhere else on the bar.
        word, box = _box(nav_page, menu["toggle"]), _box(nav_page, menu["list"])
        assert word["y"] + word["height"] <= box["y"] <= word["y"] + word["height"] + 12
        assert abs(box["x"] - word["x"]) <= 2
        for other in _others(name):
            _expect_closed(nav_page, other)

        nav_page.mouse.move(700, 800)
        _expect_closed(nav_page, name)

    @pytest.mark.parametrize("name", list(HOVER_MENUS))
    def test_the_list_opens_only_once_the_pointer_rests_on_the_word(
        self, nav_page: Page, app_url: str, name: str
    ) -> None:
        nav_page.clock.install()
        _open(nav_page, app_url)
        _freeze_clock(nav_page)
        word = _box(nav_page, HOVER_MENUS[name]["toggle"])
        x, y = word["x"] + word["width"] / 2, word["y"] + word["height"] / 2
        is_open = nav_page.locator(HOVER_MENUS[name]["list"]).is_visible

        # Passing over the word on the way somewhere else.
        nav_page.mouse.move(x, y)
        _expect_pointer_over(nav_page, name, "toggle")
        nav_page.clock.run_for(60)
        nav_page.mouse.move(x, 1)
        _expect_pointer_over(nav_page, name, None)
        nav_page.clock.run_for(1000)
        assert not is_open()

        nav_page.mouse.move(x, y)
        _expect_pointer_over(nav_page, name, "toggle")
        nav_page.clock.run_for(80)
        assert not is_open()
        nav_page.clock.run_for(40)
        assert is_open()

    @pytest.mark.parametrize("name", list(HOVER_MENUS))
    def test_a_short_trip_off_the_list_does_not_close_it(self, nav_page: Page, app_url: str, name: str) -> None:
        nav_page.clock.install()
        _open(nav_page, app_url)
        _freeze_clock(nav_page)
        word = _box(nav_page, HOVER_MENUS[name]["toggle"])
        nav_page.mouse.move(word["x"] + word["width"] / 2, word["y"] + word["height"] / 2)
        _expect_pointer_over(nav_page, name, "toggle")
        nav_page.clock.run_for(150)
        is_open = nav_page.locator(HOVER_MENUS[name]["list"]).is_visible
        assert is_open()
        box = _box(nav_page, HOVER_MENUS[name]["list"])
        last = _items(nav_page, name).last.bounding_box()
        off_the_list = (box["x"] + box["width"] + 30, box["y"] + 20)

        # A sloppy diagonal: off the list's right edge for a moment, then back onto its last item.
        nav_page.mouse.move(*off_the_list)
        _expect_pointer_over(nav_page, name, None)
        nav_page.clock.run_for(200)
        assert is_open()
        nav_page.mouse.move(last["x"] + 20, last["y"] + last["height"] / 2)
        _expect_pointer_over(nav_page, name, "list")
        nav_page.clock.run_for(1000)
        assert is_open()

        nav_page.mouse.move(*off_the_list)
        _expect_pointer_over(nav_page, name, None)
        nav_page.clock.run_for(200)
        assert is_open()
        nav_page.clock.run_for(100)
        assert not is_open()

    @pytest.mark.parametrize("first,second", [("automation", "settings"), ("settings", "tools")])
    def test_moving_to_the_next_word_swaps_the_lists(
        self, nav_page: Page, app_url: str, first: str, second: str
    ) -> None:
        _open(nav_page, app_url)
        nav_page.locator(HOVER_MENUS[first]["toggle"]).hover()
        _expect_open(nav_page, first)

        nav_page.locator(HOVER_MENUS[second]["toggle"]).hover()

        _expect_open(nav_page, second)
        _expect_closed(nav_page, first)

    @pytest.mark.parametrize("name", list(HOVER_MENUS))
    def test_clicking_the_word_opens_its_page(self, nav_page: Page, app_url: str, name: str) -> None:
        _open(nav_page, app_url)

        nav_page.locator(HOVER_MENUS[name]["toggle"]).click()

        nav_page.wait_for_url(f"{app_url}{HOVER_MENUS[name]['page']}")
        expect(nav_page.locator(HOVER_MENUS[name]["toggle"])).to_have_class(ACTIVE)
        for other in _others(name):
            expect(nav_page.locator(HOVER_MENUS[other]["toggle"])).not_to_have_class(ACTIVE)

    def test_hovering_leaves_focus_in_the_field_being_edited(self, nav_page: Page, app_url: str) -> None:
        _open(nav_page, app_url, "/settings")
        field = nav_page.locator("#webhookRetryCount")
        field.focus()

        nav_page.locator(MENUS["automation"]["toggle"]).hover()

        _expect_open(nav_page, "automation")
        expect(field).to_be_focused()

    def test_one_navbar_list_open_at_a_time(self, nav_page: Page, app_url: str) -> None:
        _open(nav_page, app_url)
        # Help is one of Bootstrap's click-opened lists.
        help_menu = nav_page.locator('.dropdown-menu[aria-labelledby="helpMenuBtn"]')
        nav_page.locator("#helpMenuBtn").click()
        expect(help_menu).to_be_visible()

        nav_page.locator(TOOLS["toggle"]).hover()
        _expect_open(nav_page, "tools")
        expect(help_menu).to_be_hidden()

        nav_page.locator("#helpMenuBtn").click()
        expect(help_menu).to_be_visible()
        _expect_closed(nav_page, "tools")

    @pytest.mark.parametrize("name", list(MENUS))
    def test_clicking_the_caret_opens_the_list_and_stays_on_the_page(
        self, nav_page: Page, app_url: str, name: str
    ) -> None:
        _open(nav_page, app_url)
        url = nav_page.url
        word = _box(nav_page, MENUS[name]["toggle"])

        nav_page.mouse.click(word["x"] + word["width"] - 10, word["y"] + word["height"] / 2)

        _expect_open(nav_page, name)
        assert nav_page.url == url

    def test_the_settings_list_is_in_the_sidebars_named_groups(self, nav_page: Page, app_url: str) -> None:
        _open(nav_page, app_url)

        nav_page.locator(MENUS["settings"]["toggle"]).hover()

        expect(nav_page.locator(f"{MENUS['settings']['list']} .dropdown-header")).to_have_text(
            ["Run", "System", "Info"]
        )


@pytest.mark.e2e
class TestKeyboard:
    @pytest.mark.parametrize("name", list(HOVER_MENUS))
    def test_arrow_keys_open_and_walk_the_list_and_escape_closes_it(
        self, nav_page: Page, app_url: str, name: str
    ) -> None:
        _open(nav_page, app_url)
        toggle = nav_page.locator(HOVER_MENUS[name]["toggle"])
        items = _items(nav_page, name)
        toggle.focus()

        nav_page.keyboard.press("ArrowDown")
        _expect_open(nav_page, name)
        expect(items.first).to_be_focused()
        nav_page.keyboard.press("ArrowDown")
        expect(items.nth(1)).to_be_focused()
        nav_page.keyboard.press("End")
        expect(items.last).to_be_focused()
        nav_page.keyboard.press("ArrowDown")
        expect(items.first).to_be_focused()
        nav_page.keyboard.press("ArrowUp")
        expect(items.last).to_be_focused()
        nav_page.keyboard.press("Home")
        expect(items.first).to_be_focused()

        nav_page.keyboard.press("Escape")
        _expect_closed(nav_page, name)
        expect(toggle).to_be_focused()

        nav_page.keyboard.press("ArrowUp")
        _expect_open(nav_page, name)
        expect(items.last).to_be_focused()
        nav_page.keyboard.press("Escape")
        _expect_closed(nav_page, name)

    @pytest.mark.parametrize("name", list(HOVER_MENUS))
    def test_space_opens_the_list_without_scrolling_the_page(self, nav_page: Page, app_url: str, name: str) -> None:
        _open(nav_page, app_url)
        nav_page.locator(HOVER_MENUS[name]["toggle"]).focus()

        nav_page.keyboard.press("Space")

        _expect_open(nav_page, name)
        expect(_items(nav_page, name).first).to_be_focused()
        assert nav_page.evaluate("() => window.scrollY") == 0

    @pytest.mark.parametrize("name", list(HOVER_MENUS))
    def test_enter_on_the_word_opens_its_page(self, nav_page: Page, app_url: str, name: str) -> None:
        _open(nav_page, app_url)
        nav_page.locator(HOVER_MENUS[name]["toggle"]).focus()

        nav_page.keyboard.press("Enter")

        nav_page.wait_for_url(f"{app_url}{HOVER_MENUS[name]['page']}")

    def test_enter_on_an_item_opens_its_section(self, nav_page: Page, app_url: str) -> None:
        _open(nav_page, app_url)
        nav_page.locator(MENUS["settings"]["toggle"]).focus()

        logging_index = next(i for i, item in enumerate(MENUS["settings"]["items"]) if item[1] == "section-logging")
        for _ in range(logging_index + 1):
            nav_page.keyboard.press("ArrowDown")
        nav_page.keyboard.press("Enter")

        nav_page.wait_for_url(f"{app_url}/settings#section-logging", timeout=10000)
        _expect_landed(nav_page, "section-logging")

    def test_enter_on_a_tools_item_opens_its_page(self, nav_page: Page, app_url: str) -> None:
        _open(nav_page, app_url)
        nav_page.locator(TOOLS["toggle"]).focus()

        for key in ("ArrowDown", "ArrowDown", "ArrowDown", "Enter"):
            nav_page.keyboard.press(key)

        nav_page.wait_for_url(f"{app_url}/logs")

    def test_tabbing_out_of_the_list_closes_it(self, nav_page: Page, app_url: str) -> None:
        _open(nav_page, app_url)
        nav_page.locator(MENUS["automation"]["toggle"]).focus()
        nav_page.keyboard.press("ArrowDown")
        _expect_open(nav_page, "automation")

        nav_page.keyboard.press("Shift+Tab")
        expect(nav_page.locator(MENUS["automation"]["toggle"])).to_be_focused()
        _expect_open(nav_page, "automation")
        nav_page.keyboard.press("Shift+Tab")

        _expect_closed(nav_page, "automation")


@pytest.mark.e2e
class TestSectionLinks:
    @pytest.mark.parametrize("name,text,anchor", SECTION_LINKS, ids=[a for _, _, a in SECTION_LINKS])
    def test_each_item_lands_on_its_section_and_is_marked_current(
        self, nav_page: Page, app_url: str, name: str, text: str, anchor: str
    ) -> None:
        menu = MENUS[name]
        _open(nav_page, app_url)
        nav_page.locator(menu["toggle"]).hover()
        _expect_open(nav_page, name)

        nav_page.locator(f"{menu['list']} .dropdown-item", has_text=text).click()

        nav_page.wait_for_url(f"{app_url}{menu['page']}#{anchor}")
        expect(nav_page.locator(f"#{anchor}")).to_be_visible()
        _expect_landed(nav_page, anchor)
        expect(nav_page.locator(menu["toggle"])).to_have_class(ACTIVE)
        _expect_current(nav_page, name, anchor)
        _expect_current(nav_page, OTHER[name], None)

    def test_automation_items_switch_tabs_on_the_page_itself(self, nav_page: Page, app_url: str) -> None:
        _open(nav_page, app_url, "/automation")
        expect(nav_page.locator("#pane-triggers")).to_be_visible()
        toggle = nav_page.locator(MENUS["automation"]["toggle"])

        toggle.hover()
        _items(nav_page, "automation").filter(has_text="Schedules").click()

        _expect_closed(nav_page, "automation")
        expect(nav_page.locator("#pane-schedules")).to_be_visible()
        expect(nav_page.locator("#pane-triggers")).to_be_hidden()
        assert nav_page.evaluate("() => window.location.hash") == "#section-schedules-list"
        _expect_landed(nav_page, "section-schedules-list")
        _expect_current(nav_page, "automation", "section-schedules-list")

        toggle.hover()
        _items(nav_page, "automation").filter(has_text="Triggers").click()

        expect(nav_page.locator("#pane-triggers")).to_be_visible()
        expect(nav_page.locator("#pane-schedules")).to_be_hidden()
        _expect_landed(nav_page, "section-webhooks-overview")
        _expect_current(nav_page, "automation", "section-webhooks-overview")

    def test_settings_items_scroll_the_page_itself(self, nav_page: Page, app_url: str) -> None:
        _open(nav_page, app_url, "/settings")
        _expect_current(nav_page, "settings", None)

        nav_page.locator(MENUS["settings"]["toggle"]).hover()
        _items(nav_page, "settings").filter(has_text="Backups").click()

        _expect_closed(nav_page, "settings")
        _expect_landed(nav_page, "section-backups")
        _expect_current(nav_page, "settings", "section-backups")

        # The page's own sidebar moves the highlight too.
        nav_page.locator('#settings-sidebar a[href="#section-logging"]').click()
        _expect_landed(nav_page, "section-logging")
        _expect_current(nav_page, "settings", "section-logging")

    def test_only_the_page_the_url_is_on_is_highlighted(self, nav_page: Page, app_url: str) -> None:
        _open(nav_page, app_url)
        for name in HOVER_MENUS:
            expect(nav_page.locator(HOVER_MENUS[name]["toggle"])).not_to_have_class(ACTIVE)
        for name in MENUS:
            _expect_current(nav_page, name, None)
        expect(nav_page.locator(f"{TOOLS['list']} .dropdown-item.active")).to_have_count(0)


@pytest.mark.e2e
class TestToolsPages:
    @pytest.mark.parametrize("text,href", TOOLS_PAGES, ids=[href for _, href in TOOLS_PAGES])
    def test_each_item_opens_its_page_and_is_marked_current(
        self, nav_page: Page, app_url: str, text: str, href: str
    ) -> None:
        _open(nav_page, app_url)
        nav_page.locator(TOOLS["toggle"]).hover()
        _expect_open(nav_page, "tools")

        _items(nav_page, "tools").filter(has_text=text).click()

        nav_page.wait_for_url(f"{app_url}{href}")
        expect(nav_page.locator(TOOLS["toggle"])).to_have_class(ACTIVE)
        for name in MENUS:
            expect(nav_page.locator(MENUS[name]["toggle"])).not_to_have_class(ACTIVE)
        items = _items(nav_page, "tools")
        for i, (_, item_href, _) in enumerate(TOOLS["items"]):
            if item_href == href:
                expect(items.nth(i)).to_have_class(ACTIVE)
            else:
                expect(items.nth(i)).not_to_have_class(ACTIVE)


@pytest.mark.e2e
class TestPhoneMenu:
    @pytest.mark.parametrize("font", FONTS)
    def test_each_word_expands_to_the_same_list(self, nav_page: Page, app_url: str, font: str) -> None:
        _open(nav_page, app_url, viewport=PHONE, font=font)
        nav_page.locator(".navbar-toggler").click()
        expect(nav_page.locator("#navbarNav.show")).to_be_visible()
        drawer = _box(nav_page, "#navbarNav")

        for name in HOVER_MENUS:
            nav_page.locator(HOVER_MENUS[name]["toggle"]).click()

            _expect_open(nav_page, name)
            for other in _others(name):
                _expect_closed(nav_page, other)
            assert nav_page.url == f"{app_url}/"
            items = _items(nav_page, name)
            expect(items.locator("b")).to_have_text(_texts(name))
            for i in range(items.count()):
                row = items.nth(i).bounding_box()
                assert drawer["x"] <= row["x"] and row["x"] + row["width"] <= drawer["x"] + drawer["width"]
            assert nav_page.evaluate("() => document.documentElement.scrollWidth") == PHONE["width"]

        nav_page.locator(TOOLS["toggle"]).click()
        _expect_closed(nav_page, "tools")
        expect(nav_page.locator("#navbarNav.show")).to_be_visible()

    def test_log_out_stays_in_view_with_the_menus_open(self, nav_page: Page, app_url: str) -> None:
        _open(nav_page, app_url, viewport=PHONE)
        nav_page.locator(".navbar-toggler").click()
        drawer = nav_page.locator("#navbarNav.show")
        expect(drawer).to_be_visible()

        for name, menu in HOVER_MENUS.items():
            nav_page.locator(menu["toggle"]).click()
            _expect_open(nav_page, name)

        expect(drawer.locator("#navLogoutBtn")).to_be_in_viewport()

    def test_a_tools_page_closes_the_menu_and_opens(self, nav_page: Page, app_url: str) -> None:
        _open(nav_page, app_url, viewport=PHONE)
        nav_page.locator(".navbar-toggler").click()
        expect(nav_page.locator("#navbarNav.show")).to_be_visible()
        nav_page.locator(TOOLS["toggle"]).click()

        _items(nav_page, "tools").filter(has_text="Logs").click()

        nav_page.wait_for_url(f"{app_url}/logs")
        expect(nav_page.locator("#navbarNav")).to_be_hidden()

    @pytest.mark.parametrize(
        "name,text,anchor",
        [
            ("settings", "Authentication", "section-auth"),
            ("automation", "Schedules", "section-schedules-list"),
        ],
    )
    def test_a_section_closes_the_menu_and_lands_on_it(
        self, nav_page: Page, app_url: str, name: str, text: str, anchor: str
    ) -> None:
        _open(nav_page, app_url, viewport=PHONE)
        nav_page.locator(".navbar-toggler").click()
        expect(nav_page.locator("#navbarNav.show")).to_be_visible()
        nav_page.locator(MENUS[name]["toggle"]).click()

        _items(nav_page, name).filter(has_text=text).click()

        nav_page.wait_for_url(f"{app_url}{MENUS[name]['page']}#{anchor}")
        expect(nav_page.locator("#navbarNav")).to_be_hidden()
        _expect_landed(nav_page, anchor)


@pytest.mark.e2e
class TestLayout:
    @pytest.mark.parametrize("font", FONTS)
    @pytest.mark.parametrize("width", [1200, 1280, 1440])
    def test_open_lists_fit_the_window(self, nav_page: Page, app_url: str, width: int, font: str) -> None:
        viewport = {"width": width, "height": 900}
        _open(nav_page, app_url, viewport=viewport, font=font)
        expect(nav_page.locator(".navbar-toggler")).to_be_hidden()

        for name in HOVER_MENUS:
            nav_page.locator(HOVER_MENUS[name]["toggle"]).hover()
            _expect_open(nav_page, name)
            box = _box(nav_page, HOVER_MENUS[name]["list"])
            assert 0 <= box["x"] and box["x"] + box["width"] <= width
            assert box["y"] + box["height"] <= viewport["height"]
            assert _box(nav_page, "nav.navbar")["height"] == 57
            assert nav_page.evaluate("() => document.documentElement.scrollWidth") == width


@pytest.mark.e2e
class TestPhoneMenuRows:
    def test_every_row_starts_at_the_left_and_fills_the_menu_on_a_touch_screen(
        self, browser: Browser, app_url: str, session_cookie: dict
    ) -> None:
        context = browser.new_context(viewport=PHONE, has_touch=True, is_mobile=True)
        context.add_cookies([session_cookie])
        page = context.new_page()
        page.goto(f"{app_url}/")
        page.locator(".navbar-toggler").click()
        expect(page.locator("#navbarNav")).to_have_class(re.compile(r"\bshow\b"))
        page.wait_for_function("!document.querySelector('#navbarNav').classList.contains('showing')")
        rows = page.locator("#navbarNav .nav-item > .nav-link:visible").evaluate_all(
            "els => els.slice(0, -1).map(e => [Math.round(e.getBoundingClientRect().width),"
            " Math.round(e.querySelector('.bi').getBoundingClientRect().left)])"
        )
        menu_width = page.locator("#navbarNav").evaluate("e => e.clientWidth")
        context.close()
        assert len(rows) >= 8, rows
        assert min(width for width, _ in rows) >= 0.9 * menu_width, (rows, menu_width)
        assert max(left for _, left in rows) - min(left for _, left in rows) <= 4, rows
