"""The macOS worker's conda environment is created from nodes/macos/worker-env.lock, an explicit file of hashed URLs."""

from __future__ import annotations

import re
import shutil

import pytest

from tests.nodes.macos_sh import MACOS, function_source, needs_bash, run_bash

LOCK = MACOS / "worker-env.lock"
GENERATOR = MACOS / "lock-worker-env.sh"
INSTALLER = MACOS / "install-worker.sh"

pytestmark = needs_bash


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
    calls = [line for line in text.splitlines() if re.search(r'"\$micromamba" (create|list|clean|install)', line)]
    assert len(calls) == 3
    assert all("--no-rc --no-env" in line for line in calls), calls


PINS = MACOS / "micromamba.pins"


def test_micromamba_pins_are_plain_assignments_both_scripts_source():
    lines = [line for line in PINS.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    assert [line.split("=", 1)[0] for line in lines] == [
        "micromamba_version",
        "micromamba_url",
        "micromamba_sha256",
        "micromamba_sha256_osx_64",
        "micromamba_sha256_linux_64",
        "micromamba_sha256_linux_aarch64",
    ]
    assert all(re.fullmatch(r"micromamba_[a-z0-9_]+=[^\s$`\"';&|()]+", line) for line in lines), lines
    assert all(re.fullmatch(r"[0-9a-f]{64}", line.split("=", 1)[1]) for line in lines[2:]), lines
    for script, source_line in ((GENERATOR, 'source "$here/micromamba.pins"'), (INSTALLER, 'source "$pins"')):
        text = script.read_text(encoding="utf-8")
        assert source_line in text.splitlines()
    assert "micromamba_sha256=" not in INSTALLER.read_text(encoding="utf-8")


def test_the_generator_reads_the_pinned_version():
    result = run_bash('here=.; source ./micromamba.pins; echo "$micromamba_version $micromamba_url"')
    version, url = result.stdout.split()
    assert f"/download/{version}/micromamba-osx-arm64" in url


@pytest.mark.parametrize(
    ("system", "machine"),
    [("Darwin", "arm64"), ("Darwin", "x86_64"), ("Linux", "x86_64"), ("Linux", "aarch64")],
)
def test_the_generator_runs_no_micromamba_whose_checksum_isnt_pinned(tmp_path, system, machine):
    for name in (GENERATOR.name, PINS.name):
        shutil.copy(MACOS / name, tmp_path / name)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    ran = tmp_path / "ran"
    for name, body in {
        "uname": f'case "$1" in -s) echo {system} ;; -m) echo {machine} ;; esac',
        # The download is a program that would leave a mark if it were run.
        "curl": f'while [ "$1" != -o ]; do shift; done; printf \'#!/bin/sh\\ntouch "{ran}"\\n\' > "$2"',
    }.items():
        (stubs / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (stubs / name).chmod(0o755)

    result = run_bash(f'PATH="{stubs}:$PATH" bash "{tmp_path / GENERATOR.name}"')

    assert result.returncode == 1
    assert "doesn't match the pinned checksum" in result.stderr
    assert not ran.exists()


def _build_wheels(tmp_path, *, locked: bool) -> list[str]:
    """Run install-worker.sh's build_wheels on a release's source; return the Python and uv commands it ran."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text('dev = [\n    "uv==1.2.3",\n]\n', encoding="utf-8")
    if locked:
        (source / "uv.lock").touch()
    calls = tmp_path / "calls"
    python = tmp_path / "python"
    uv = tmp_path / "uv" / "bin" / "uv"
    uv.parent.mkdir(parents=True)
    for stub, name in ((python, "python"), (uv, "uv")):
        stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\n', encoding="utf-8")
        stub.chmod(0o755)

    result = run_bash(
        f"set -euo pipefail\n{function_source(INSTALLER, 'build_wheels')}\n"
        f'py="{python}" src_dir="{tmp_path}" version=9.9.9\nbuild_wheels "{source}" "{tmp_path}/wheels"'
    )

    assert result.returncode == 0, result.stderr
    return calls.read_text(encoding="utf-8").replace(str(tmp_path), "T").splitlines()


def test_the_installer_builds_the_versions_in_the_releases_lock(tmp_path):
    install_uv, export, dependencies, app = _build_wheels(tmp_path, locked=True)

    assert install_uv.endswith("--target T/uv uv==1.2.3")
    assert export == "uv export --no-config --frozen --no-emit-project -q --project T/source -o T/requirements.txt"
    assert dependencies.endswith("--wheel-dir T/wheels --require-hashes -r T/requirements.txt")
    assert app.endswith("--wheel-dir T/wheels --no-deps T/source")


def test_the_installer_still_builds_a_release_without_a_lock(tmp_path):
    [app] = _build_wheels(tmp_path, locked=False)

    assert app.endswith("--wheel-dir T/wheels T/source")
    assert "--no-deps" not in app
