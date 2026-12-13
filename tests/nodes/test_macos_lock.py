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
    assert [spec.split("=")[0] for spec in specs] == ["python", "pip"]
    lock = "\n".join(_lock_lines())
    for spec in specs:
        name, version, build = spec.split("=")
        assert re.search(rf"/{re.escape(name)}-{re.escape(version)}-{re.escape(build)}\.(conda|tar\.bz2)#", lock), spec


def test_the_lock_has_no_ffmpeg_or_vulkan():
    """FFmpeg is jellyfin-ffmpeg, which install-worker.sh downloads; nothing else needs conda-forge's or MoltenVK."""
    names = {line.rsplit("/", 1)[1].rsplit("-", 2)[0] for line in _lock_lines()[1:]}
    assert not names & {"ffmpeg", "libplacebo", "libvulkan-loader", "moltenvk"}, names


def test_install_worker_uses_the_lock():
    text = INSTALLER.read_text(encoding="utf-8")
    assert len(re.findall(r'"\$micromamba" create .*-f "\$lock"', text)) == 2
    assert "packages=(" not in text
    calls = [line for line in text.splitlines() if re.search(r'"\$micromamba" (create|list|clean|install)', line)]
    assert len(calls) == 3
    assert all("--no-rc --no-env" in line for line in calls), calls


PINS = MACOS / "micromamba.pins"


def test_micromamba_pins_are_plain_assignments_both_scripts_source():
    lines = [line for line in PINS.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    assert [line.split("=", 1)[0] for line in lines] == ["micromamba_version", "micromamba_url", "micromamba_sha256"]
    assert all(re.fullmatch(r"micromamba_[a-z0-9]+=[^\s$`\"';&|()]+", line) for line in lines), lines
    for script, source_line in ((GENERATOR, 'source "$here/micromamba.pins"'), (INSTALLER, 'source "$pins"')):
        text = script.read_text(encoding="utf-8")
        assert source_line in text.splitlines()
        assert "eval " not in text
    assert "micromamba_sha256=" not in INSTALLER.read_text(encoding="utf-8")


def test_the_generator_reads_the_pinned_version():
    result = run_bash('here=.; source ./micromamba.pins; echo "$micromamba_version $micromamba_url"')
    version, url = result.stdout.split()
    assert f"/download/{version}/micromamba-osx-arm64" in url
