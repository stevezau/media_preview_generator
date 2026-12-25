"""Every script the pages load must parse: one broken line stops all of a page's JavaScript."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "media_preview_generator" / "web"
NODE = shutil.which("node")
INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.DOTALL)

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")


def _scripts() -> list:
    """Each static/js file and each inline script in a template, named for the report."""
    scripts = [(path.name, path.read_text()) for path in sorted((WEB / "static" / "js").glob("*.js"))]
    for path in sorted((WEB / "templates").glob("*.html")):
        for number, source in enumerate(INLINE_SCRIPT.findall(path.read_text()), start=1):
            scripts.append((f"{path.name}#{number}", source))
    return [pytest.param(source, id=name) for name, source in scripts]


@pytest.mark.parametrize("source", _scripts())
def test_script_parses(source: str) -> None:
    result = subprocess.run([NODE, "--check", "-"], input=source, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr
