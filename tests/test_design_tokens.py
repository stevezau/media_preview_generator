"""Design tokens in style.css keep AA contrast on the surfaces they are drawn on, in both themes."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "media_preview_generator" / "web"
CSS = WEB / "static" / "css"
STYLE = (CSS / "style.css").read_text()

Colour = tuple[float, float, float]


def _rules(selector: str) -> list[str]:
    """The bodies of every rule whose selector is exactly ``selector``, in cascade order."""
    bodies = re.findall(rf"^{re.escape(selector)} \{{(.*?)\}}", STYLE, re.M | re.S)
    assert bodies, f"style.css has no rule for {selector}"
    return [re.sub(r"/\*.*?\*/", "", body, flags=re.S) for body in bodies]


def _block(selector: str) -> dict[str, str]:
    """Return the custom properties declared in the first rule for ``selector``."""
    return {name: value.strip() for name, value in re.findall(r"(--[\w-]+):\s*([^;]+);", _rules(selector)[0])}


def _paint(value: str, under: Colour, tokens: dict[str, str]) -> Colour:
    """What a CSS colour (hex, rgb, rgba or var) looks like when painted over ``under``."""
    value = value.replace("!important", "").strip()
    if var := re.fullmatch(r"var\((--[\w-]+)\)", value):
        return _paint(tokens[var[1]], under, tokens)
    if re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        return (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16))
    parts = re.fullmatch(r"rgba?\(([^)]*)\)", value)
    assert parts, f"not a colour this test can read: {value}"
    red, green, blue, *alpha = (float(part) for part in parts[1].split(","))
    a = alpha[0] if alpha else 1.0
    r, g, b = (top * a + bottom * (1 - a) for top, bottom in zip((red, green, blue), under, strict=True))
    return (r, g, b)


def _hex(colour: Colour) -> str:
    return "#{:02x}{:02x}{:02x}".format(*(round(channel) for channel in colour))


def _background(selector: str, under: Colour, tokens: dict[str, str]) -> Colour:
    """The fill the cascade leaves on an element matched by ``selector``, painted over ``under``."""
    values = [
        value for body in _rules(selector) for value in re.findall(r"(?<![-\w])background(?:-color)?:\s*([^;]+);", body)
    ]
    return _paint(values[-1], under, tokens | _block(selector)) if values else under


def _surfaces(theme: str, tokens: dict[str, str]) -> dict[str, str]:
    """The fills text is drawn on, composited from the stylesheet the way the browser paints them."""
    white: Colour = (255, 255, 255)
    page = _paint(tokens["--bs-body-bg"], white, tokens)
    card = _background(f'html[data-bs-theme="{theme}"] .card', page, tokens)
    surfaces = {
        "page": page,
        "card": card,
        "inset": _paint(tokens["--inset"], card, tokens),
        "panel": _paint(tokens["--panel-2"], page, tokens),
    }
    if theme == "light":
        surfaces["navbar"] = _background('html[data-bs-theme="light"] nav.navbar.sticky-top', page, tokens)
    return {name: _hex(value) for name, value in surfaces.items()}


def _luminance(colour: str) -> float:
    channels = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(foreground: str, background: str) -> float:
    lighter, darker = sorted((_luminance(foreground), _luminance(background)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def _tokens(theme: str) -> dict[str, str]:
    tokens = _block(":root")
    tokens.update(_block('html[data-bs-theme="dark"]'))
    if theme == "light":
        tokens.update(_block('html[data-bs-theme="light"]'))
    # A token that names another one (var(--faint)) reads as that one's colour.
    for name, value in tokens.items():
        if alias := re.fullmatch(r"var\((--[\w-]+)\)", value):
            tokens[name] = tokens[alias[1]]
    return tokens


@pytest.fixture(scope="module")
def dark() -> dict[str, str]:
    return _tokens("dark")


@pytest.fixture(scope="module")
def light() -> dict[str, str]:
    return _tokens("light")


@pytest.fixture(scope="module")
def dark_surfaces(dark: dict[str, str]) -> dict[str, str]:
    return _surfaces("dark", dark)


@pytest.fixture(scope="module")
def light_surfaces(light: dict[str, str]) -> dict[str, str]:
    return _surfaces("light", light)


def _cases(tokens: list[str], surfaces: list[str]) -> list[tuple[str, str]]:
    return [(token, surface) for token in tokens for surface in surfaces]


DARK_SURFACES = ["page", "card", "inset", "panel"]
LIGHT_SURFACES = ["page", "card", "inset", "navbar"]
STATUS = ["ok", "bad", "run", "warn"]
JOB_TYPES = ["t-previews", "t-intro", "t-loud", "t-voice"]
SERVER_TEXT = ["--v-plex-text", "--v-emby-text", "--v-jellyfin-text"]


class TestDarkTokens:
    @pytest.mark.parametrize(
        ("token", "surface"),
        _cases(
            ["--muted", "--faint", "--bs-tertiary-color", "--ok", "--bad", "--run", "--accent-text", *SERVER_TEXT],
            DARK_SURFACES,
        ),
    )
    def test_text_tokens_reach_aa_when_drawn_on_any_dark_surface(self, dark, dark_surfaces, token, surface) -> None:
        assert contrast(dark[token], dark_surfaces[surface]) >= 4.5, f"{token} on {surface}"

    @pytest.mark.parametrize("surface", DARK_SURFACES)
    def test_body_text_is_comfortable_and_not_harsh_when_on_dark_surfaces(self, dark, dark_surfaces, surface) -> None:
        # 7:1 is the AAA line for body text; above 15:1 light text on a dark page starts to glare.
        ratio = contrast(dark["--bs-body-color"], dark_surfaces[surface])
        assert 7 <= ratio <= 15, ratio

    def test_headings_stay_below_pure_white_when_dark(self, dark, dark_surfaces) -> None:
        assert dark["--bs-emphasis-color"].lower() != "#ffffff"
        assert contrast(dark["--bs-emphasis-color"], dark_surfaces["page"]) <= 15

    def test_bootstrap_surfaces_are_the_page_colour_when_dark(self, dark) -> None:
        # --bs-body-bg is what Bootstrap fills the page, cards' children and unchecked controls with.
        assert dark["--bs-body-bg"] == "#1a1a2e"

    @pytest.mark.parametrize("theme", ["dark", "light"])
    @pytest.mark.parametrize("name", ["--bs-body-bg", "--bs-secondary-bg", "--bs-tertiary-bg", "--bs-body-color"])
    def test_rgb_twin_matches_its_colour_when_a_bootstrap_variable_is_overridden(self, theme: str, name: str) -> None:
        tokens = _tokens(theme)
        colour = _paint(tokens[name], (255, 255, 255), tokens)
        assert [int(part) for part in tokens[f"{name}-rgb"].split(",")] == list(colour)

    def test_faint_is_weaker_than_muted_when_dark(self, dark, dark_surfaces) -> None:
        card = dark_surfaces["card"]
        assert contrast(dark["--faint"], card) < contrast(dark["--muted"], card)

    def test_button_ink_reaches_aa_on_the_amber_button_fill(self, dark) -> None:
        assert contrast(dark["--accent-ink"], dark["--accent-fill"]) >= 4.5

    def test_modal_dropdown_and_offcanvas_surface_is_lighter_than_the_page(self, dark_surfaces) -> None:
        assert _luminance(dark_surfaces["panel"]) > _luminance(dark_surfaces["page"])


class TestLightTokens:
    @pytest.mark.parametrize(
        ("token", "surface"),
        _cases(
            [
                "--bs-body-color",
                "--bs-secondary-color",
                "--bs-tertiary-color",
                "--muted",
                "--faint",
                "--ok",
                "--bad",
                "--run",
                "--warn",
            ]
            + ["--accent-text", "--bs-link-color", *SERVER_TEXT],
            LIGHT_SURFACES,
        ),
    )
    def test_text_tokens_reach_aa_when_drawn_on_any_light_surface(self, light, light_surfaces, token, surface) -> None:
        assert contrast(light[token], light_surfaces[surface]) >= 4.5, f"{token} on {surface}"

    def test_navbar_brand_uses_the_dark_amber_text_token_when_light(self) -> None:
        assert re.search(r'html\[data-bs-theme="light"\] \.navbar-brand \{\s*color: var\(--accent-text\)', STYLE)

    def test_card_edge_is_visible_against_the_light_card(self, light, light_surfaces) -> None:
        assert contrast(light["--bs-border-color"], light_surfaces["card"]) >= 1.4
        assert contrast(light["--line"], light_surfaces["card"]) >= 1.4

    def test_button_ink_reaches_aa_on_the_light_amber_fill(self, light) -> None:
        assert contrast(light["--accent-ink"], light["--accent-fill"]) >= 4.5


class TestPills:
    """A state or job-type colour drawn as text on its own ``-soft`` tint, in both themes."""

    @pytest.mark.parametrize(
        ("name", "surface"),
        _cases(STATUS, ["page", "card"]) + _cases(JOB_TYPES, ["page", "panel", "card"]),
    )
    def test_pill_text_reaches_aa_on_its_own_tint_when_dark(self, dark, dark_surfaces, name, surface) -> None:
        fill = _hex(_paint(dark[f"--{name}-soft"], _paint(dark_surfaces[surface], (0, 0, 0), dark), dark))
        assert contrast(dark[f"--{name}"], fill) >= 4.5, f"{name} on its pill over {surface}"

    @pytest.mark.parametrize(
        ("name", "surface"),
        _cases(STATUS, ["page", "card"]) + _cases(JOB_TYPES, ["page", "panel", "card"]),
    )
    def test_pill_text_reaches_aa_on_its_own_tint_when_light(self, light, light_surfaces, name, surface) -> None:
        fill = _hex(_paint(light[f"--{name}-soft"], _paint(light_surfaces[surface], (0, 0, 0), light), light))
        assert contrast(light[f"--{name}"], fill) >= 4.5, f"{name} on its pill over {surface}"


class TestTintedBadges:
    def test_no_rule_overrides_the_text_colour_of_a_tinted_badge(self) -> None:
        # "badge bg-warning text-dark" takes the badge rule's amber text; a .text-dark override here replaces it.
        assert not re.findall(r"\.badge\.text-dark\s*\{", STYLE)


class TestLogPalette:
    """Both log panes are a dark terminal in either theme, drawn with one set of --log-* colours."""

    @pytest.mark.parametrize("theme", ["dark", "light"])
    @pytest.mark.parametrize("name", ["text", "faint", "muted", "info", "warn", "bad"])
    def test_log_text_reaches_aa_on_the_terminal_fill(self, theme: str, name: str) -> None:
        tokens = _block(":root")
        if theme == "light":
            tokens |= _block('html[data-bs-theme="light"]')
        assert contrast(tokens[f"--log-{name}"], tokens["--log-bg"]) >= 4.5, f"--log-{name} in {theme}"


class TestSharedControls:
    @pytest.mark.parametrize("selector", [".form-control", ".form-select", "code", ".toast", ".modal-content"])
    def test_shared_control_is_not_styled_per_theme(self, selector: str) -> None:
        # A theme-scoped rule outranks a page's own rule for the control; themes set tokens only.
        themed = re.findall(rf"html\[data-bs-theme[^\]]*\] {re.escape(selector)}(?![\w-])[^,{{]*[,{{]", STYLE)
        assert themed == []


class TestTokenNames:
    def test_every_token_a_stylesheet_reads_is_declared_somewhere(self) -> None:
        # A var() naming a token nobody declares paints nothing, with no error.
        sources = {path: re.sub(r"/\*.*?\*/", "", path.read_text(), flags=re.S) for path in CSS.rglob("*.css")}
        sources |= {path: path.read_text() for path in (*WEB.glob("templates/*.html"), *WEB.glob("static/js/*.js"))}
        declared = {name for text in sources.values() for name in re.findall(r"(--[\w-]+)\s*:", text)}
        declared |= {name for text in sources.values() for name in re.findall(r"setProperty\(['\"](--[\w-]+)", text)}
        undeclared = {
            f"{path.name}: {name}"
            for path, text in sources.items()
            for name in re.findall(r"var\((--[\w-]+)\s*\)", text)
            if name not in declared and not name.startswith("--bs-")
        }
        assert not undeclared, sorted(undeclared)

    def test_no_stylesheet_gives_a_root_token_a_second_value(self) -> None:
        # style.css always declares it, so a fallback never paints and only goes stale.
        root = _block(":root")
        stale = [
            f"{path.name}: {name}"
            for path in CSS.rglob("*.css")
            for name in re.findall(r"var\((--[\w-]+)\s*,", path.read_text())
            if name in root
        ]
        assert not stale, stale


class TestJobColours:
    def test_every_job_type_has_a_colour_in_the_one_mapping(self) -> None:
        # A type without a rule shows in the default colour, with no error.
        offered = set(
            re.findall(
                r'name="manualJobKind"[^>]*value="(\w+)"', (WEB / "templates" / "_manual_job_modal.html").read_text()
            )
        )
        assert offered >= {"previews", "intro_credits", "loudness", "voice"}
        mapped = set(re.findall(r'\[data-kind="(\w+)"\]', STYLE))
        assert offered | {"chapters", "intro", "credits"} <= mapped, mapped


class TestOneAccentForControls:
    def test_checked_controls_use_the_single_accent_fill_when_in_the_global_layer(self) -> None:
        assert re.search(r"\.form-check-input:checked \{ background-color: var\(--accent-fill\)", STYLE)

    def test_no_page_stylesheet_recolours_switches_checkboxes_or_radios_when_css_is_read(self) -> None:
        offenders = [
            f"{path.relative_to(CSS)}: {line.strip()[:80]}"
            for path in CSS.rglob("*.css")
            if path.name != "style.css"
            for line in path.read_text().splitlines()
            # --insp-amber is the Inspector's name for var(--accent).
            if ".form-check-input:checked" in line
            or re.search(r"accent-color:(?!\s*var\((--accent|--insp-amber)\))", line)
        ]
        assert not offenders, offenders

    def test_inspector_amber_is_the_shared_accent(self) -> None:
        assert re.search(r"--insp-amber:\s*var\(--accent\);", (CSS / "pages" / "inspector.css").read_text())


# logout.html is the one page on the base layout that brings its own container.
SHELL_PAGES = sorted(
    path.name
    for path in (WEB / "templates").glob("*.html")
    if path.name != "logout.html" and re.search(r"\{%\s*extends\s+[\"']base\.html[\"']", path.read_text())
)


# font-size, the size in a font shorthand, and a script's style.fontSize. A line height after "/" is not a size.
FONT_DECLARATION = re.compile(r"(?:(?<![\w-])font(?:-size)?\s*:\s*|fontSize\s*=\s*['\"])([^;}\"'<>/]+)")
FONT_LENGTH = re.compile(r"(?<![\w.#-])(\d*\.?\d+)(px|rem)\b")


class TestTypeSizes:
    def test_every_font_size_is_a_whole_number_of_pixels(self) -> None:
        # At the browser's 16px root; em and percentages depend on the parent and are not checked.
        files = [*CSS.rglob("*.css"), *WEB.glob("templates/*.html"), *WEB.glob("static/js/*.js")]
        fractional = [
            f"{path.name}: {number}{unit}"
            for path in files
            for value in FONT_DECLARATION.findall(path.read_text())
            for number, unit in FONT_LENGTH.findall(value)
            if not (float(number) * (16 if unit == "rem" else 1)).is_integer()
        ]
        assert not fractional, fractional


class TestPageShell:
    def test_navbar_main_and_banner_share_the_one_page_shell_when_rendered(self) -> None:
        base = (WEB / "templates" / "base.html").read_text()
        assert base.count("page-shell") == 3
        assert 'class="page-shell"' in base

    def test_page_shell_uses_the_gutter_and_width_tokens(self) -> None:
        match = re.search(r"\.page-shell \{([^}]*)\}", STYLE)
        assert match
        assert "var(--page-gutter)" in match.group(1)
        assert "var(--page-max)" in match.group(1)

    def test_the_pages_on_the_shell_are_found(self) -> None:
        assert {"index.html", "settings.html", "setup.html"} <= set(SHELL_PAGES)

    def test_no_page_stylesheet_resizes_the_shared_page_title(self) -> None:
        # A page's own size is more specific than the shared phone size, so its title would not shrink on a phone.
        offenders = [
            f"{path.relative_to(CSS)}: {selector.strip()}"
            for path in CSS.rglob("*.css")
            if path.name != "style.css"
            for selector, body in re.findall(
                r"([^{}\n]*\.page-header[^{}]*(?:\.page-title|h1))\s*\{([^}]*)\}", path.read_text()
            )
            if "font-size" in body
        ]
        assert not offenders, offenders

    @pytest.mark.parametrize("template", SHELL_PAGES)
    def test_page_template_adds_no_container_of_its_own_when_it_extends_the_shell(self, template: str) -> None:
        source = (WEB / "templates" / template).read_text()
        classes = {name for value in re.findall(r'class="([^"]*)"', source) for name in value.split()}
        bootstrap = {"container", "container-fluid", "container-xxl", "container-xl", "container-lg"}
        assert not classes & bootstrap, template
