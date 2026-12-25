"""Pure functions of ``static/js/app.js``, run under node."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parent.parent / "media_preview_generator" / "web" / "static" / "js" / "app.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")


def _function_source(name: str) -> str:
    """A top-level ``function name(...) {...}`` of app.js, which targets the browser and exports nothing."""
    match = re.search(rf"^function {name}\(.*?^}}$", APP_JS.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL)
    assert match, f"app.js has no top-level function {name}"
    return match.group(0)


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0s"), (6, "6s"), (68, "1m 8s"), (8040, "2h 14m"), (3600, "1h"), (68.9, "1m 8s"), (-5, "0s")],
)
def test_format_duration_counts_hours_minutes_and_seconds(seconds, text):
    script = f"{_function_source('formatDuration')}\nconsole.log(JSON.stringify(formatDuration({seconds})));"

    run = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30, check=True)

    assert json.loads(run.stdout) == text
