"""Every dialog closes through ``hideModalSafely`` (app.js): Bootstrap ignores ``hide()`` while one is still opening."""

from __future__ import annotations

import re
from pathlib import Path

JS = Path(__file__).parents[2] / "media_preview_generator" / "web" / "static" / "js"
_MODAL_HIDE = re.compile(r"Modal\.get(?:OrCreate)?Instance\([^;]*\.hide\(\)|\bmodal\??\.hide\(\)")


def test_only_hide_modal_safely_hides_a_dialog():
    found = [
        f"{path.name}: {line.strip()}"
        for path in sorted(JS.rglob("*.js"))
        if not path.name.endswith(".min.js")
        for line in path.read_text(encoding="utf-8").splitlines()
        if _MODAL_HIDE.search(line)
    ]
    assert found == [
        "app.js: modalEl.addEventListener('shown.bs.modal', () => modal.hide(), { once: true });",
        "app.js: modal.hide();",
    ]
