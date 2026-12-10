"""install-worker.sh adopts an environment when micromamba lists every pinned package at its exact version and build.

The check is a Python snippet inside the script; it is cut out and run here against micromamba's ``list --json``.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "nodes" / "macos" / "install-worker.sh"
PINS = ["python=3.12.16=hd05a0c4_0_cpython", "ffmpeg=9.1.0=gpl_hc5df374_101"]


def _check() -> str:
    match = re.search(
        r"list -p \"\$env_dir\" --json 2>/dev/null \| \"\$env_dir/bin/python\" -I -c '(.*?)'",
        SCRIPT.read_text(encoding="utf-8"),
        re.S,
    )
    assert match, "the adoption check moved; update this test"
    return match.group(1)


def _package(name: str, version: str, build: str) -> dict:
    return {"name": name, "version": version, "build_string": build, "channel": "conda-forge"}


def _adopts(listed: object) -> bool:
    result = subprocess.run(
        [sys.executable, "-I", "-c", _check(), *PINS], input=json.dumps(listed), text=True, check=False
    )
    return result.returncode == 0


EXACT = [_package("python", "3.12.16", "hd05a0c4_0_cpython"), _package("ffmpeg", "9.1.0", "gpl_hc5df374_101")]


@pytest.mark.parametrize(
    "listed",
    [
        pytest.param({"log_history": [], "packages": EXACT}, id="micromamba 2 object"),
        pytest.param(EXACT, id="bare list"),
    ],
)
def test_every_pin_at_its_build_is_adopted(listed):
    assert _adopts(listed)


def test_another_build_is_not_adopted():
    other = [EXACT[0], _package("ffmpeg", "9.1.0", "lgpl_h0000000_100")]
    assert not _adopts({"log_history": [], "packages": other})


def test_a_missing_package_is_not_adopted():
    assert not _adopts({"log_history": [], "packages": EXACT[:1]})
