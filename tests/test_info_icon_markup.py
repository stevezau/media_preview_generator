"""Static checks on how ⓘ info icons are authored (the rendered rule is tests/e2e/test_info_icons.py).

app.js's ``_applyInfoIconAffordance`` owns "Click for more." and the pointer class, so authors write only the short
hover sentence and attach a detail; these checks keep the markup from drifting back to hand-written hints, bare
icons, walls of hover text, or a detail that points at nothing.
"""

from __future__ import annotations

import html
import re
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "media_preview_generator" / "web"
TEMPLATES = sorted((WEB / "templates").glob("*.html"))
SCRIPTS = sorted((WEB / "static" / "js").glob("*.js"))

ICON_TAG = re.compile(r'<(?:button|i|span|a)\b[^>]*class="[^"]*\binfo-icon\b[^"]*"[^>]*>', re.S)
TITLE = re.compile(r'\btitle="([^"]*)"')
# The longest hover allowed: about two lines of a wide tooltip.
MAX_HINT = 170
# Most script icons get their hover through a helper: (script, helper) -> which argument is the hover text.
HELPERS = {
    ("inspector.js", "infoIcon"): 0,
    ("library_health.js", "tip"): 0,
    ("markers_server_tab.js", "infoIcon"): 0,
    ("nodes.js", "infoIcon"): 0,
    ("path_rows.js", "cellLabel"): 1,
    ("worker_groups.js", "infoIcon"): 1,
}
# Objects whose values are handed to those helpers.
HOVER_TABLES = {("inspector.js", "TIPS"), ("library_health.js", "HEADER_TIP")}
# One JavaScript string literal.
LITERAL = r"""'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`"""
# The opening words of hovers already over the limit. Each must still be over it: shortening one removes its entry.
AWAITING_SHORTER_COPY = (
    "Counts chapter thumbnails Plex shows",
    "Counts loudness measured by this app",
    "Emby before 4.11.0.14 has no credits end",
    "This app’s devices come first",
)


def _icons(path: Path) -> list[tuple[int, str]]:
    text = path.read_text()
    return [(text.count("\n", 0, m.start()) + 1, m.group(0)) for m in ICON_TAG.finditer(text)]


def _argument(text: str, start: int, position: int) -> str | None:
    """The string literal that is argument ``position`` of the call whose arguments start at ``start``, if it is one."""
    depth, index, argument = 0, start, 0
    token = re.compile(rf"{LITERAL}|[()\[\]{{}},]", re.S)
    while argument < position or text[index:].lstrip()[:1] not in ("'", '"', "`"):
        found = token.search(text, index)
        if not found or (argument == position and depth == 0):
            return None
        index = found.end()
        if found[0] in ("(", "[", "{"):
            depth += 1
        elif found[0] in (")", "]", "}"):
            if depth == 0:
                return None
            depth -= 1
        elif found[0] == "," and depth == 0:
            argument += 1
    literal = re.compile(LITERAL, re.S).match(text, index + len(text[index:]) - len(text[index:].lstrip()))
    return literal[0][1:-1] if literal else None


def _script_hovers(path: Path) -> list[tuple[int, str]]:
    """(line, text) of every hover a script writes as a literal outside the tag: helper calls and tip tables."""
    text = path.read_text()
    found = []
    for (script, helper), position in HELPERS.items():
        if script != path.name:
            continue
        for call in re.finditer(rf"(?<!function )\b{helper}\(", text):
            if (hover := _argument(text, call.end(), position)) is not None:
                found.append((text.count("\n", 0, call.start()) + 1, hover))
    for script, table in HOVER_TABLES:
        if script != path.name:
            continue
        body = re.search(rf"const {table} = \{{(.*?)\n\s*\}};", text, re.S)
        assert body, f"{script} has no {table} object"
        for value in re.finditer(rf":\s*({LITERAL})", body[1]):
            found.append((text.count("\n", 0, body.start(1) + value.start()) + 1, value[1][1:-1]))
    return found


def _tag_hovers(path: Path) -> list[tuple[int, str]]:
    titles = [(line, TITLE.search(tag)) for line, tag in _icons(path)]
    return [(line, title[1]) for line, title in titles if title]


def test_no_icon_writes_its_own_click_hint() -> None:
    offenders = []
    for path in TEMPLATES + SCRIPTS:
        for line, tag in _icons(path):
            title = TITLE.search(tag)
            if title and re.search(r"click for (details|more)", title.group(1), re.I):
                offenders.append(f"{path.name}:{line}")
    assert not offenders, f"the helper adds 'Click for more.'; write only the hover sentence: {offenders}"


def test_no_bare_info_circle_tooltips() -> None:
    bare = {
        path.name: found
        for path in TEMPLATES + SCRIPTS
        if (found := re.findall(r"<i\b[^>]*\bbi-info-circle\b[^>]*\bdata-bs-toggle=", path.read_text(), re.S))
    }
    assert not bare, f'use a <button class="info-icon"> so the ⓘ rule applies: {bare}'


def test_hover_text_is_short() -> None:
    in_templates = [(path.name, *hover) for path in TEMPLATES for hover in _tag_hovers(path)]
    in_scripts = [(path.name, *hover) for path in SCRIPTS for hover in _tag_hovers(path) + _script_hovers(path)]
    assert in_templates and in_scripts, "no ⓘ hover found, update the patterns"

    too_long = [
        (name, line, hint)
        for name, line, raw in in_templates + in_scripts
        if len(hint := " ".join(html.unescape(raw).replace("\\'", "'").split())) > MAX_HINT
    ]
    new = [
        f"{n}:{line}: {len(h)} characters: {h}" for n, line, h in too_long if not h.startswith(AWAITING_SHORTER_COPY)
    ]
    assert not new, "move the rest of the hover into the detail a click opens:\n" + "\n".join(new)
    fixed = [start for start in AWAITING_SHORTER_COPY if not any(h.startswith(start) for _, _, h in too_long)]
    assert not fixed, f"no longer too long, remove from AWAITING_SHORTER_COPY: {fixed}"


@pytest.mark.parametrize(("script", "helper"), HELPERS)
def test_each_hover_helper_is_still_called(script: str, helper: str) -> None:
    text = (WEB / "static" / "js" / script).read_text()
    assert re.search(rf"(?<!function )\b{helper}\(", text), f"{script} no longer calls {helper}(), update HELPERS"


@pytest.mark.parametrize(
    ("arguments", "position", "expected"),
    [
        ("'hover', '<p>detail</p>')", 0, "hover"),
        ("`about ${name(a, b)}`, 'it\\'s, the hover')", 1, "it\\'s, the hover"),
        ("label(x, 'no'), \n    \"hover\")", 1, "hover"),
        ("title, detail)", 0, None),
        ("kind), other('not this one')", 1, None),
    ],
    ids=["first", "after-a-template", "after-a-call", "a-variable", "past-the-call"],
)
def test_the_hover_is_read_from_its_own_argument(arguments: str, position: int, expected: str | None) -> None:
    assert _argument(arguments, 0, position) == expected


def test_every_detail_template_an_icon_names_exists() -> None:
    defined = {m for path in TEMPLATES for m in re.findall(r'<template id="([^"]+)"', path.read_text())}
    named = {
        (path.name, m)
        for path in TEMPLATES + SCRIPTS
        for m in re.findall(r'data-explain-template="([A-Za-z][\w-]*)"', path.read_text())
    }
    assert named, "no ⓘ names a detail template at all"
    missing = sorted((name, tpl) for name, tpl in named if tpl not in defined)
    assert not missing, f"ⓘs name detail templates that don't exist: {missing}"
