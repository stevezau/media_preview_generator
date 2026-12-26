"""install-worker.sh: the model variables from the release's fetch scripts, and its app and macOS version checks."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from tests.nodes.macos_sh import MACOS, function_source, needs_bash, run_bash

INSTALLER = MACOS / "install-worker.sh"

pytestmark = needs_bash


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


@pytest.mark.parametrize(("macos", "warns"), [("14.8.1", True), ("15.0", False), ("26.1", False)])
def test_the_installer_warns_on_a_macos_opencv_has_no_build_for(macos, warns):
    text = INSTALLER.read_text(encoding="utf-8")
    oldest = re.search(r"^readonly prebuilt_macos=\d+\n", text, re.M)
    check = re.search(r'^macos="\$\(sw_vers .*\n.*\n.*\n', text, re.M)
    assert oldest and check

    result = run_bash(
        f"set -euo pipefail\nsw_vers() {{ echo {macos}; }}\n{oldest.group(0)}{check.group(0)}echo goes on"
    )

    assert result.returncode == 0, result.stderr
    assert (f"This Mac has macOS {macos}." in result.stdout) is warns
    assert result.stdout.endswith("goes on\n")


def test_the_macos_it_warns_below_is_the_one_the_locked_opencv_has_a_build_for():
    lock = (MACOS.parents[1] / "uv.lock").read_text(encoding="utf-8")
    oldest = re.search(r"^readonly prebuilt_macos=(\d+)$", INSTALLER.read_text(encoding="utf-8"), re.M)

    built_for = re.findall(r"opencv_python_headless-[^\"/]*-macosx_(\d+)_\d+_(?:arm64|universal2)\.whl", lock)

    assert oldest and oldest.group(1) == min(built_for, key=int)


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
