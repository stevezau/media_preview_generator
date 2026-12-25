"""install-worker.sh takes the model variables from the release's fetch scripts, and refuses older apps."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.nodes.macos_sh import MACOS, function_source, run_bash

INSTALLER = MACOS / "install-worker.sh"

pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")


def _at_least(version: str) -> int:
    source = function_source(INSTALLER, "version_at_least")
    return run_bash(f'{source}\nversion_at_least "{version}" 5.4.0').returncode


@pytest.mark.parametrize("version", ["5.4.0", "5.4.1", "5.10.0", "6.0.0", "05.04.00"])
def test_version_at_least_accepts(version):
    assert _at_least(version) == 0


@pytest.mark.parametrize("version", ["5.3.9", "4.99.0", "5.3.10", "0.0.0"])
def test_version_at_least_refuses(version):
    assert _at_least(version) != 0


@pytest.mark.parametrize(("version", "installs"), [("5.5.0", False), ("5.6.0", True)])
def test_the_installer_refuses_an_older_app(version, installs):
    text = INSTALLER.read_text(encoding="utf-8")
    minimum = re.search(r'^readonly min_version="[^"]+"\n', text, re.M)
    guard = re.search(r'^version_at_least "\$version" "\$min_version" \\\n.*\n', text, re.M)
    assert minimum and guard
    script = (
        'set -euo pipefail\nfail() { echo "$*"; exit 1; }\n'
        f"{function_source(INSTALLER, 'version_at_least')}{minimum.group(0)}version={version}\n{guard.group(0)}"
    )

    result = run_bash(script)

    assert (result.returncode == 0) is installs, result.stdout + result.stderr


def _model_block(tmp_path: Path, fetch_script: str) -> subprocess.CompletedProcess[str]:
    """Run the installer's model step on a release whose two fetch scripts are ``fetch_script`` (bash)."""
    scripts = tmp_path / "source" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("fetch_textdet_model.py", "fetch_voice_model.py"):
        (scripts / name).write_text(fetch_script, encoding="utf-8")
    python = tmp_path / "py"
    python.write_text('#!/bin/sh\nshift\nexec bash "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    loop = re.search(r"^model_env=\(\)\n.*?^done\n", INSTALLER.read_text(encoding="utf-8"), re.M | re.S)
    assert loop
    return run_bash(
        'set -euo pipefail\nfail() { echo "$*"; exit 1; }\n'
        f"py='{python}' src_dir='{tmp_path}' models_dir='{tmp_path}/models' version=5.6.0\n"
        f'{loop.group(0)}printf "%s\\n" "${{model_env[@]}}"'
    )


def test_the_model_variables_are_the_ones_the_fetch_scripts_print(tmp_path):
    result = _model_block(tmp_path, 'if [ "${3:-}" = --print-env ]; then echo "VAR=$(basename "$0")"; fi\n')

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-2:] == ["VAR=fetch_textdet_model.py", "VAR=fetch_voice_model.py"]


def test_a_fetch_script_that_cant_name_its_variables_stops_the_install(tmp_path):
    result = _model_block(tmp_path, 'if [ "${3:-}" = --print-env ]; then echo "broken here" >&2; exit 2; fi\n')

    assert result.returncode == 1
    assert "Couldn't work out where version 5.6.0 looks for the models" in result.stdout
    assert "broken here" in result.stderr
