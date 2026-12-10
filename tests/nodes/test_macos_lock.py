"""The macOS worker's conda environment is created from nodes/macos/worker-env.lock, an explicit file of hashed URLs."""

from __future__ import annotations

import re
import shutil
import sys

import pytest

from tests.nodes.macos_sh import MACOS, run_bash

LOCK = MACOS / "worker-env.lock"
GENERATOR = MACOS / "lock-worker-env.sh"
INSTALLER = MACOS / "install-worker.sh"

pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")


def _lock_lines() -> list[str]:
    return [line for line in LOCK.read_text(encoding="utf-8").splitlines() if line and not line.startswith("# ")]


def test_lock_is_explicit_and_hashed():
    lines = _lock_lines()
    assert lines[0] == "@EXPLICIT"
    package = re.compile(r"^https://conda\.anaconda\.org/conda-forge/(osx-arm64|noarch)/\S+#[0-9a-f]{64}$")
    assert all(package.match(line) for line in lines[1:])
    urls = [line.split("#")[0] for line in lines[1:]]
    assert len(urls) == len(set(urls))


def test_lock_holds_every_pin():
    block = re.search(r"readonly specs=\(\n(.*?)\n\)", GENERATOR.read_text(encoding="utf-8"), re.S)
    assert block
    specs = [line.strip() for line in block.group(1).splitlines()]
    assert len(specs) == 6
    lock = "\n".join(_lock_lines())
    for spec in specs:
        name, version, build = spec.split("=")
        assert re.search(rf"/{re.escape(name)}-{re.escape(version)}-{re.escape(build)}\.(conda|tar\.bz2)#", lock), spec


def test_install_worker_uses_the_lock():
    text = INSTALLER.read_text(encoding="utf-8")
    assert len(re.findall(r'"\$micromamba" create .*-f "\$lock"', text)) == 2
    assert "packages=(" not in text
    calls = [line for line in text.splitlines() if re.search(r'"\$micromamba" (create|list|clean|install)', line)]
    assert len(calls) == 3
    assert all("--no-rc --no-env" in line for line in calls), calls


def test_generator_pin_matches_installer():
    # The generator reads the pin out of install-worker.sh with a sed; run that sed from the generator's own text.
    generator = GENERATOR.read_text(encoding="utf-8")
    match = re.search(r"eval \"\$\(sed -n '(.*?)' \"\$here/install-worker\.sh\"\)\"", generator)
    assert match, "the generator's pin lookup moved; update this test"
    result = run_bash(f"sed -n '{match.group(1)}' install-worker.sh")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        line.removeprefix("readonly ")
        for line in INSTALLER.read_text(encoding="utf-8").splitlines()
        if line.startswith("readonly micromamba_")
    ]
    assert len(result.stdout.splitlines()) == 3
