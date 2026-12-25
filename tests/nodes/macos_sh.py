"""Helpers for the tests that run pieces of the macOS installer scripts in bash."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MACOS = ROOT / "nodes" / "macos"
# On Windows "bash" may be WSL's, which can't see this checkout; Linux and macOS CI run these.
needs_bash = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")
# Below the suite's 30 s test timeout: a hung script then fails its test instead of taking the xdist worker with it.
BASH_TIMEOUT_S = 20

needs_bash = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")


def run_bash(script: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run ``script`` in bash from nodes/macos, so ``source ./_common.sh`` works.

    On macOS that is /bin/bash, the 3.2 the installers' shebang runs, not a newer bash on PATH.
    """
    bash = "/bin/bash" if sys.platform == "darwin" else "bash"
    return subprocess.run(
        [bash, "-c", script], capture_output=True, text=True, cwd=MACOS, check=False, env=env, timeout=BASH_TIMEOUT_S
    )


def function_source(path: Path, name: str) -> str:
    """The text of ``name() { ... }`` cut out of a script (it ends at the first line that is only ``}``)."""
    match = re.search(rf"^{re.escape(name)}\(\) \{{\n.*?^\}}\n", path.read_text(encoding="utf-8"), re.M | re.S)
    assert match, f"{name}() not found in {path.name}"
    return match.group(0)
