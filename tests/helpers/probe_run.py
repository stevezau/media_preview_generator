"""Runs a small test file under this suite's own conftest, in a process of its own, to test the conftest itself."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def run_probe(folder: Path, source: str, *options: str, env: dict[str, str] | None = None) -> str:
    """Run ``source`` as a test file, its tests one after another in the order written, and expect them all to pass.

    Args:
        folder: Where to write the file.
        source: The test file's text.
        options: Extra command-line options for the run.
        env: Environment variables to add for the run.

    Returns:
        The run's output.
    """
    probe = folder / "test_probe.py"
    probe.write_text(source, encoding="utf-8")
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--no-cov", "-n", "0", "-p", "no:cacheprovider", "-p", "tests.conftest",
         "-c", str(REPO_ROOT / "pyproject.toml"), "--rootdir", str(REPO_ROOT), *options, str(probe)],
        cwd=REPO_ROOT,
        env=os.environ | (env or {}),
        capture_output=True,
        text=True,
        timeout=60,
    )  # fmt: skip
    assert run.returncode == 0, run.stdout + run.stderr
    return run.stdout
