"""Every API route the app serves is in docs/reference.md, under the methods it answers."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from flask import Flask

pytestmark = [pytest.mark.tooling, pytest.mark.docs]

REFERENCE = (Path(__file__).parents[1] / "docs" / "reference.md").read_text(encoding="utf-8")
METHOD = r"(?:GET|POST|PUT|PATCH|DELETE)"
METHODS = rf"{METHOD}(?:, *{METHOD})*"
# Where the page names a call: a table row (methods, then a cell of paths), a heading, or `METHOD /path` in a sentence.
TABLE_ROW = re.compile(rf"^\| *({METHODS}) *\|([^|]*)\|")
HEADING_CALL = re.compile(rf"({METHOD}) +(/\S+)")
IN_TEXT = re.compile(rf"`({METHODS}) +(/[^`\s]*)`((?:(?:,| and|, and) +`/[^`\s]*`)*)")
BACKTICKED_PATH = re.compile(r"`((?:\.\.\.)?/[^`\s]*)`")


def _same_shape(path: str) -> str:
    """``path`` without its query, with every variable written ``{}``."""
    return re.sub(r"\{[^}]*\}|<[^>]*>", "{}", path.split("?")[0]).rstrip("/")


def _spelled_out(paths: list[str]) -> list[str]:
    """``/undismiss`` or ``.../undismiss`` after a full path stands for that path with its last part swapped."""
    full: list[str] = []
    for path in paths:
        if full and not path.startswith("/api/"):
            path = f"{full[-1].rsplit('/', 1)[0]}/{path.rsplit('/', 1)[1]}"
        full.append(path)
    return full


def documented_calls(text: str) -> set[tuple[str, str]]:
    """Every (method, path) the page names."""
    found: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if row := TABLE_ROW.match(line):
            found.append((row[1], BACKTICKED_PATH.findall(row[2])))
        if line.startswith("#"):
            found.extend((method, [path]) for method, path in HEADING_CALL.findall(line))
        for methods, first, rest in IN_TEXT.findall(line):
            found.append((methods, [first, *BACKTICKED_PATH.findall(rest)]))
    return {
        (method, _same_shape(path))
        for methods, paths in found
        for method in re.findall(METHOD, methods)
        for path in _spelled_out(paths)
    }


def test_short_forms_are_read_as_the_routes_they_stand_for():
    text = (
        "| POST | `/api/a/{id}/dismiss` and `/undismiss` | x |\n"
        "| GET, POST | `/api/b?x=...` | x |\n"
        "`POST /api/w/radarr`, `/sonarr` and `/custom`\n"
        "#### GET /api/c/{id} and DELETE /api/d"
    )

    assert documented_calls(text) == {
        ("POST", "/api/a/{}/dismiss"),
        ("POST", "/api/a/{}/undismiss"),
        ("GET", "/api/b"),
        ("POST", "/api/b"),
        ("POST", "/api/w/radarr"),
        ("POST", "/api/w/sonarr"),
        ("POST", "/api/w/custom"),
        ("GET", "/api/c/{}"),
        ("DELETE", "/api/d"),
    }


def test_every_api_route_and_method_is_in_the_reference(flask_app: Flask):
    served = {
        (method, _same_shape(rule.rule))
        for rule in flask_app.url_map.iter_rules()
        if rule.rule.startswith("/api/") and not rule.rule.startswith("/api/__test")
        for method in rule.methods - {"HEAD", "OPTIONS"}
    }
    assert len(served) > 100, "the walk covers the real routes"

    assert sorted(served - documented_calls(REFERENCE)) == []
