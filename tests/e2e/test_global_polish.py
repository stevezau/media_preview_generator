"""Global layout polish: one page gutter, a queue table that is never cut off, and a phone row that cannot overlap."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from playwright.sync_api import Page, expect

from ._helpers import _job
from ._mocks import _fulfill_json, mock_dashboard_defaults

LONG_TITLE = "The Extremely Long Library Name For Television Shows (Remastered) S01E01-E24 Collection"


def _jobs() -> list[dict]:
    return [
        _job(
            f"{index:08x}-0000-4000-8000-000000000001",
            status=status,
            library_name=LONG_TITLE,
            config={"source": "sonarr"},
            progress={"percent": 40.0 if status == "running" else 0, "processed_items": 4, "total_items": 11},
        )
        for index, status in enumerate(["running", "pending", "failed"], start=1)
    ]


@pytest.mark.e2e
class TestQueueLayout:
    def test_jobs_table_is_not_cut_off_when_the_window_is_768_wide(self, dashboard: Callable[..., Page]) -> None:
        page = dashboard(_jobs())
        page.set_viewport_size({"width": 768, "height": 900})
        expect(page.locator("#jobQueue tr.job-row").first).to_be_visible()
        wrap = page.locator(".queue-table-wrap")
        assert wrap.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        card = page.locator(".dashboard-queue-card").bounding_box()
        for cell in ("queue-created", "queue-actions", "queue-progress-cell", "queue-status"):
            box = page.locator(f"#jobQueue tr.job-row td.{cell}").first.bounding_box()
            assert box["x"] >= card["x"], cell
            assert box["x"] + box["width"] <= card["x"] + card["width"] + 0.5, cell

    def test_no_header_wraps_mid_word_when_the_table_is_shown(self, dashboard: Callable[..., Page]) -> None:
        page = dashboard(_jobs())
        page.set_viewport_size({"width": 1280, "height": 900})
        expect(page.locator("#jobQueue tr.job-row").first).to_be_visible()
        assert page.locator(".jobs-table thead th").evaluate_all(
            "ths => ths.every(th => getComputedStyle(th).whiteSpace === 'nowrap')"
        )

    def test_priority_and_actions_do_not_overlap_when_the_window_is_390_wide(
        self, dashboard: Callable[..., Page]
    ) -> None:
        page = dashboard(_jobs())
        page.set_viewport_size({"width": 390, "height": 900})
        expect(page.locator("#jobQueue tr.job-row").first).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        rows = page.locator("#jobQueue tr.job-row")
        for index in range(rows.count()):
            boxes = {
                name: rows.nth(index).locator(f"td.{name}").bounding_box()
                for name in ("queue-status", "queue-priority", "queue-actions", "queue-progress-cell", "queue-created")
            }
            names = list(boxes)
            for i, first in enumerate(names):
                for second in names[i + 1 :]:
                    a, b = boxes[first], boxes[second]
                    overlap_x = min(a["x"] + a["width"], b["x"] + b["width"]) - max(a["x"], b["x"])
                    overlap_y = min(a["y"] + a["height"], b["y"] + b["height"]) - max(a["y"], b["y"])
                    assert not (overlap_x > 1 and overlap_y > 1), f"{first} overlaps {second} in row {index}"

    def test_row_shows_at_most_two_quiet_tags_when_it_has_one_server(self, dashboard: Callable[..., Page]) -> None:
        job = _job(
            "aaaaaaaa-0000-4000-8000-000000000009",
            status="running",
            library_names=["TV Shows"],
            server_id="plex-1",
            server_name="Home Plex",
            server_type="plex",
            config={"source": "sonarr"},
            publishers=[],
        )
        page = dashboard([job])
        metadata = page.locator(f"#job-row-{job['id']} .queue-metadata")
        expect(metadata.locator(".badge:not(.job-kind-badge)")).to_have_count(2)
        expect(metadata).not_to_contain_text("Home Plex")
        expect(page.locator(f"#job-row-{job['id']} .tico")).to_have_attribute("title", "Previews · Home Plex")

    def test_status_only_filter_does_not_repeat_the_job_count_when_a_tab_is_chosen(
        self, dashboard: Callable[..., Page]
    ) -> None:
        page = dashboard(_jobs())
        page.locator("#jobStatusTabs button[data-status='running']").click()
        expect(page.locator("#jobFilterCount")).to_be_hidden()
        page.locator("#jobSearch").fill("Extremely")
        expect(page.locator("#jobFilterCount")).to_be_visible()

    def test_running_row_has_no_animated_progress_stripes_when_rendered(self, dashboard: Callable[..., Page]) -> None:
        page = dashboard(_jobs())
        expect(page.locator("#jobQueue tr.job-row").first).to_be_visible()
        assert page.locator("#jobQueue .progress-bar-animated").count() == 0
        assert page.locator("#jobQueue .progress-bar-striped").count() == 0

    def test_dashboard_runs_at_most_two_infinite_animations_when_a_job_is_running(
        self, dashboard: Callable[..., Page]
    ) -> None:
        page = dashboard(_jobs())
        expect(page.locator("#jobQueue tr.job-row").first).to_be_visible()
        expect(page.locator("#jobQueue .progress-bar").first).to_be_visible()
        count = page.evaluate(
            "document.getAnimations().filter(a => a.effect && a.effect.getComputedTiming().iterations === Infinity).length"
        )
        assert count <= 2


@pytest.mark.e2e
class TestPageGutter:
    @pytest.mark.parametrize("width", [1920, 1440, 390])
    def test_every_page_starts_at_the_same_left_edge_when_loaded(
        self, authed_page: Page, app_url: str, width: int
    ) -> None:
        mock_dashboard_defaults(authed_page)
        authed_page.set_viewport_size({"width": width, "height": 900})
        edges: dict[str, tuple[float, str]] = {}
        for path in ("/", "/servers", "/automation", "/settings", "/inspector", "/webhook-activity"):
            authed_page.goto(f"{app_url}{path}")
            authed_page.wait_for_load_state("domcontentloaded")
            edges[path] = authed_page.evaluate(
                "() => { const m = document.getElementById('main-content');"
                " return [m.getBoundingClientRect().left, getComputedStyle(m).paddingLeft + '/' + getComputedStyle(m).maxWidth]; }"
            )
        assert len({tuple(value) for value in edges.values()}) == 1, edges

    @pytest.mark.parametrize("width", [1920, 1100, 390])
    def test_first_content_element_has_the_same_left_x_when_pages_are_compared(
        self, authed_page: Page, app_url: str, width: int
    ) -> None:
        """Pages must not add a container or margin of their own on top of ``.page-shell``."""
        mock_dashboard_defaults(authed_page)
        authed_page.set_viewport_size({"width": width, "height": 900})
        first_element = {
            "/": ".dashboard-layout .card",
            "/servers": ".servers-page h1",
            "/automation": ".automation-sidebar, .automation-mobile-nav",
            "/settings": ".settings-page .page-title",
            "/logs": ".log-heading .page-title",
            "/webhook-activity": ".wh-page .page-title",
            "/inspector": ".insp .page-title",
        }
        lefts: dict[str, float] = {}
        for path, selector in first_element.items():
            authed_page.goto(f"{app_url}{path}")
            authed_page.wait_for_load_state("domcontentloaded")
            lefts[path] = authed_page.evaluate(
                "(sel) => { const el = [...document.querySelectorAll(sel)].find(e => e.getBoundingClientRect().width > 0);"
                " return el.getBoundingClientRect().left; }",
                selector,
            )
        assert len({round(left, 1) for left in lefts.values()}) == 1, lefts

    def test_navbar_row_shares_the_page_gutter_when_wide(self, authed_page: Page, app_url: str) -> None:
        mock_dashboard_defaults(authed_page)
        authed_page.set_viewport_size({"width": 1920, "height": 900})
        authed_page.goto(f"{app_url}/")
        edges = authed_page.evaluate(
            "() => [document.querySelector('nav.navbar > .page-shell').getBoundingClientRect().left,"
            " document.getElementById('main-content').getBoundingClientRect().left]"
        )
        assert edges[0] == edges[1]


@pytest.mark.e2e
class TestConfigHealthBanner:
    def test_the_same_answer_keeps_the_banner_and_an_unsaved_dismissal_comes_back(
        self, authed_page: Page, app_url: str
    ) -> None:
        mock_dashboard_defaults(authed_page)
        health = {
            "config": {"writable": True, "warnings": [{"kind": "example", "message": "An advisory."}]},
            # Shown in the bell, where it can be dismissed, and nowhere else.
            "media_mount_issues": [{"path": "/media/tv", "issue": "not_answering"}],
        }
        authed_page.route("**/api/system/config-health", lambda route: _fulfill_json(route, health))
        authed_page.route(
            "**/api/system/config-health/dismiss", lambda route: _fulfill_json(route, {"error": "No"}, status=500)
        )
        authed_page.goto(f"{app_url}/")
        advisory = authed_page.locator("#configHealthBanner [role=alert]")
        expect(advisory).to_have_text("An advisory.")
        first = advisory.element_handle()

        authed_page.evaluate("() => checkConfigHealth()")

        assert first.evaluate("alert => alert.isConnected")
        authed_page.get_by_role("button", name="Dismiss this advisory").click()
        expect(advisory).to_have_count(0)

        authed_page.evaluate("() => checkConfigHealth()")

        expect(advisory).to_have_text("An advisory.")


_ADD_BUTTON = """([variant, disabled]) => {
    const button = document.createElement('button');
    button.id = 'probeButton';
    button.className = `btn ${variant}`;
    button.textContent = 'Probe button';
    button.disabled = disabled;
    button.style.transition = 'none';
    document.getElementById('main-content').prepend(button);
}"""


@pytest.mark.e2e
class TestAmberButtons:
    """Bootstrap's :disabled and :active rules read --bs-btn-*; anything recoloured another way turns blue there."""

    @pytest.mark.parametrize("variant", ["btn-primary", "btn-outline-primary", "btn-warning"])
    def test_button_keeps_its_own_colours_when_disabled(self, authed_page: Page, app_url: str, variant: str) -> None:
        authed_page.goto(f"{app_url}/logs", wait_until="domcontentloaded")
        probe = authed_page.locator("#probeButton")
        read = "el => [getComputedStyle(el).backgroundColor, getComputedStyle(el).borderTopColor]"
        authed_page.evaluate(_ADD_BUTTON, [variant, False])
        enabled = probe.evaluate(read)
        probe.evaluate("el => { el.disabled = true; }")
        assert probe.evaluate(read) == enabled

    @pytest.mark.parametrize("variant", ["btn-primary", "btn-warning"])
    def test_button_stays_amber_while_it_is_pressed(self, authed_page: Page, app_url: str, variant: str) -> None:
        authed_page.goto(f"{app_url}/logs", wait_until="domcontentloaded")
        authed_page.evaluate(_ADD_BUTTON, [variant, False])
        authed_page.locator("#probeButton").hover()
        authed_page.mouse.down()
        red, green, blue = authed_page.locator("#probeButton").evaluate(
            "el => getComputedStyle(el).backgroundColor.match(/\\d+/g).slice(0, 3).map(Number)"
        )
        authed_page.mouse.up()
        assert red > 150 and blue < 60 and red > green, (red, green, blue)


# Puts a button of the page's own kind into the page, so no dialog or wizard step has to be opened to reach one.
_PROBE_FILL = """([classes, wrapper, theme]) => {
    document.documentElement.setAttribute('data-bs-theme', theme);
    const host = document.body.appendChild(document.createElement('div'));
    host.className = wrapper;
    const button = host.appendChild(document.createElement('button'));
    button.type = 'button';
    button.className = classes;
    button.style.transition = 'none';
    const fill = getComputedStyle(button).backgroundColor;
    button.disabled = true;
    const disabled = getComputedStyle(button).backgroundColor;
    host.remove();
    return [fill, disabled];
}"""


@pytest.mark.e2e
class TestOnePrimaryFill:
    @pytest.mark.parametrize("theme", ["dark", "light"])
    @pytest.mark.parametrize(
        ("path", "classes", "wrapper"),
        [("/settings", "btn btn-primary", "settings-page"), ("/inspector", "btn insp-btn-primary", "insp")],
    )
    def test_a_page_primary_button_has_the_shared_fill(
        self, authed_page: Page, app_url: str, theme: str, path: str, classes: str, wrapper: str
    ) -> None:
        authed_page.goto(f"{app_url}/servers", wait_until="domcontentloaded")
        shared, shared_disabled = authed_page.evaluate(_PROBE_FILL, ["btn btn-primary", "", theme])
        authed_page.goto(f"{app_url}{path}", wait_until="domcontentloaded")

        fill, disabled = authed_page.evaluate(_PROBE_FILL, [classes, wrapper, theme])

        assert fill == shared
        assert "rgb(13, 110, 253)" not in (disabled, shared_disabled)

    @pytest.mark.parametrize("theme", ["dark", "light"])
    def test_plex_sign_in_button_has_the_shared_fill(self, wizard_page: Page, app_url_wizard: str, theme: str) -> None:
        wizard_page.goto(f"{app_url_wizard}/setup", wait_until="domcontentloaded")
        shared, _ = wizard_page.evaluate(_PROBE_FILL, ["btn btn-primary", "", theme])

        fill, _ = wizard_page.evaluate(_PROBE_FILL, ["btn plex-sign-in-btn", "", theme])

        assert fill == shared


@pytest.mark.e2e
class TestTableFills:
    def test_scrolled_files_header_hides_the_rows_under_it(self, dashboard: Callable[..., Page]) -> None:
        page = dashboard(_jobs())
        header = page.locator("#fileResultsTable thead th").first
        row = page.evaluate(
            """() => {
                const body = document.querySelector('#fileResultsTable tbody');
                body.innerHTML = '<tr><td>one</td></tr>';
                return getComputedStyle(body.querySelector('td')).backgroundColor;
            }"""
        )
        assert row == "rgba(0, 0, 0, 0)", "a cell paints the page colour over the dialog"
        fill = header.evaluate("el => getComputedStyle(el).backgroundColor")
        assert fill.startswith("rgb("), f"the sticky header is see-through: {fill}"


_PANE_CONTRAST = """() => {
    const pane = document.getElementById('logsContent');
    pane.innerHTML = 'Traceback line\\n' + ['debug', 'info', 'warning', 'error', 'critical']
        .map((level) => `<span class="log-line log-level-${level}">${level}</span>`).join('')
        + '<span class="text-muted">Loading</span><span class="text-danger">Failed</span>';
    const luminance = (rgb) => rgb.match(/\\d+/g).slice(0, 3).map(Number).map((c) => c / 255)
        .map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4))
        .reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);
    const fill = luminance(getComputedStyle(pane).backgroundColor);
    const buttons = [...document.querySelectorAll('#logsModal .log-nav-btn')];
    return [pane, ...pane.children, ...buttons].map((el) => {
        const text = luminance(getComputedStyle(el).color);
        return [el.className, (Math.max(text, fill) + 0.05) / (Math.min(text, fill) + 0.05)];
    });
}"""


@pytest.mark.e2e
class TestJobLogPalette:
    @pytest.mark.parametrize("theme", ["dark", "light"])
    def test_every_line_in_the_job_log_pane_is_readable(self, dashboard: Callable[..., Page], theme: str) -> None:
        page = dashboard(_jobs())
        page.evaluate("theme => document.documentElement.setAttribute('data-bs-theme', theme)", theme)
        measured = page.evaluate(_PANE_CONTRAST)
        assert len(measured) == 10
        assert [(name, round(ratio, 2)) for name, ratio in measured if ratio < 4.5] == []


@pytest.mark.e2e
class TestSharedControlTokens:
    def test_settings_input_and_toast_use_the_tokens_when_dark(self, authed_page: Page, app_url: str) -> None:
        authed_page.goto(f"{app_url}/settings", wait_until="load")
        authed_page.evaluate("document.documentElement.setAttribute('data-bs-theme', 'dark')")
        measured = authed_page.evaluate(
            """() => {
                const token = (name, property) => {
                    const probe = document.body.appendChild(document.createElement('div'));
                    probe.style[property] = `var(${name})`;
                    const value = getComputedStyle(probe)[property];
                    probe.remove();
                    return value;
                };
                const input = document.querySelector('.settings-page input.form-control');
                input.style.transition = 'none';
                const toast = document.body.appendChild(document.createElement('div'));
                toast.className = 'toast show border border-success';
                return {
                    fill: [getComputedStyle(input).backgroundColor, token('--inset', 'color')],
                    border: [getComputedStyle(input).borderTopColor, token('--line-strong', 'color')],
                    toast: [getComputedStyle(toast).borderTopColor, token('--bs-success', 'color')],
                };
            }"""
        )
        for name, (actual, wanted) in measured.items():
            assert actual == wanted, name
