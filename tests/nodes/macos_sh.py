"""Helpers for the tests that run pieces of the macOS installer scripts in bash."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MACOS = ROOT / "nodes" / "macos"


def run_bash(script: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run ``script`` in bash from nodes/macos, so ``source ./_common.sh`` works."""
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=MACOS, check=False, env=env)


def function_source(path: Path, name: str) -> str:
    """The text of ``name() { ... }`` cut out of a script (it ends at the first line that is only ``}``)."""
    match = re.search(rf"^{re.escape(name)}\(\) \{{\n.*?^\}}\n", path.read_text(encoding="utf-8"), re.M | re.S)
    assert match, f"{name}() not found in {path.name}"
    return match.group(0)
