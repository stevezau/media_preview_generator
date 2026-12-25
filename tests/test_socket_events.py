"""Every live event the server sends has a page that listens for it, and pages listen only for events that are sent."""

from __future__ import annotations

import ast
import re
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "media_preview_generator"
# Raised by the Socket.IO client itself.
CLIENT_EVENTS = {"connect", "disconnect", "connect_error"}


def _names(node: ast.expr) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        return _names(node.body) | _names(node.orelse)
    return set()


def _sent() -> set[str]:
    sent: set[str] = set()
    for path in PACKAGE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if called in {"emit", "_emit_event"}:
                sent |= _names(node.args[0])
    return sent


def _listened() -> set[str]:
    web = PACKAGE / "web"
    pages = [*web.glob("static/js/*.js"), *web.glob("templates/*.html")]
    on = re.compile(r"[sS]ocket\.on\(\s*['\"](\w+)['\"]")
    return {name for path in pages for name in on.findall(path.read_text(encoding="utf-8"))} - CLIENT_EVENTS


def test_the_pages_listen_for_exactly_the_events_the_server_sends() -> None:
    sent = _sent()

    assert {"job_updated", "job_resumed", "log_message"} <= sent, "the scan missed known events"
    assert _listened() == sent
