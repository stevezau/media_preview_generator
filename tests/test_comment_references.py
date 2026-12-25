"""Comments in the app name what they point at: a line number is wrong as soon as anyone edits that file."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

PACKAGE = Path(__file__).resolve().parent.parent / "media_preview_generator"
# ``file.py:123`` or ``file.js:123``, anywhere in a source file.
LINE_REFERENCE = re.compile(r"\b[\w-]+\.(?:py|js):\d+")


def test_no_comment_points_at_a_line_number() -> None:
    sources = [*PACKAGE.rglob("*.py"), *(PACKAGE / "web" / "static" / "js").glob("*.js")]
    found = [
        f"{path.relative_to(PACKAGE)}: {match}"
        for path in sources
        for match in LINE_REFERENCE.findall(path.read_text(encoding="utf-8"))
    ]

    assert sources
    assert not found, f"name the function instead of a line number: {found}"
