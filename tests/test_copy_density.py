"""Visible helper lines under a setting label state purpose only; the rest lives in the label's ⓘ."""

from __future__ import annotations

import html
import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "media_preview_generator" / "web"
MAX_VISIBLE_HINT = 110

TEMPLATE_BLOCK = re.compile(r"<template\b.*?</template>", re.S)
# Any element with the sr-hint class, whatever its tag, up to that tag's closing tag (hints nest no tag of their own).
SR_HINT = re.compile(r'<(\w+)\b[^<>]*\bclass="(?:[^"]*\s)?sr-hint(?:\s[^"]*)?"[^<>]*>(.*?)</\1>', re.S)
TAGS = re.compile(r"<[^>]+>")
SOURCES = sorted((WEB / "templates").glob("*.html")) + sorted((WEB / "static" / "js").glob("*.js"))


def _visible_hints(path: Path) -> list[str]:
    text = TEMPLATE_BLOCK.sub("", path.read_text(encoding="utf-8"))
    return [" ".join(html.unescape(TAGS.sub("", body)).split()) for _tag, body in SR_HINT.findall(text)]


def test_sr_hints_stay_short_when_detail_moves_to_info_icon() -> None:
    hints = [hint for path in SOURCES for hint in _visible_hints(path)]

    assert hints, "no .sr-hint found, update the scope regex"
    too_long = [(len(h), h) for h in hints if len(h) > MAX_VISIBLE_HINT]
    assert not too_long, f"move the explanation into the label's ⓘ template: {too_long}"


def test_no_message_says_on_on() -> None:
    # "Turn that role on on the node" read as a typo; say which setting turns it on instead.
    package = WEB.parent
    sources = [*package.rglob("*.py"), *(WEB / "static" / "js").glob("*.js"), *(WEB / "templates").glob("*.html")]
    doubled = [str(path.relative_to(package)) for path in sources if " on on " in path.read_text(encoding="utf-8")]
    assert not doubled, f"' on on ' in: {doubled}"
