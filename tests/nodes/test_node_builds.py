"""What the Plex database node's builds and installers have to agree on."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from media_preview_generator.nodes import protocol

NODES = Path(__file__).resolve().parents[2] / "nodes"
PIN = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;\\]+)", re.M)
INSTALLER = (NODES / "windows" / "install.ps1").read_text(encoding="utf-8")


def _pins(path: Path) -> dict[str, str]:
    return {name.lower(): version for name, version in PIN.findall(path.read_text(encoding="utf-8"))}


def test_the_windows_and_macos_builds_pin_every_library_the_docker_node_locks():
    lock = _pins(NODES / "plex-db" / "requirements.lock.txt")
    windows = _pins(NODES / "windows" / "requirements-windows.txt")

    assert lock
    assert {name: windows.get(name) for name in lock} == lock


def _wanted(path: Path, sys_platform: str) -> dict[str, str]:
    """The ``name==version`` lines of a requirements file, and of the files it includes, that apply on a platform."""
    wanted = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("-r "):
            wanted |= _wanted(path.parent / line.removeprefix("-r "), sys_platform)
        elif line.strip() and not line.startswith("#"):
            requirement = Requirement(line)
            if requirement.marker is None or requirement.marker.evaluate({"sys_platform": sys_platform}):
                [specifier] = requirement.specifier
                assert specifier.operator == "==", line
                wanted[canonicalize_name(requirement.name)] = specifier.version
    return wanted


@pytest.mark.parametrize(("platform", "sys_platform"), [("windows", "win32"), ("macos", "darwin")])
def test_a_node_build_lock_has_every_pin_of_its_requirements(platform, sys_platform):
    wanted = _wanted(NODES / platform / f"requirements-{platform}.txt", sys_platform)
    lock = _pins(NODES / platform / f"requirements-{platform}.lock.txt")

    assert "pyinstaller" in wanted
    assert {name: lock.get(name) for name in wanted} == wanted


@pytest.mark.parametrize("platform", ["windows", "macos"])
def test_a_node_build_lock_agrees_with_the_build_tools_lock(platform):
    # The build installs both into one environment: a second version of a package would replace the first.
    tools = _pins(NODES.parent / "docker" / "build-requirements.txt")
    lock = _pins(NODES / platform / f"requirements-{platform}.lock.txt")
    shared = tools.keys() & lock.keys()

    assert "setuptools" in shared
    assert {name: lock[name] for name in shared} == {name: tools[name] for name in shared}


def test_the_docker_node_takes_the_thread_count_from_the_server():
    dockerfile = (NODES / "plex-db" / "Dockerfile").read_text(encoding="utf-8")
    command = next(line for line in dockerfile.splitlines() if line.startswith("CMD ["))

    assert "nodes.server.wsgi" in command
    assert "--threads" not in command


def test_the_windows_installer_has_the_node_check_the_key_before_it_stops_the_running_one():
    checked = INSTALLER.index("--config-dir $NodeDir --store-key")

    assert checked < INSTALLER.index("Stop-ScheduledTask -TaskName $TaskName")
    assert checked < INSTALLER.index("Get-OwnNode | Stop-Process")


def test_the_windows_installer_looks_for_a_busy_port_before_it_changes_anything():
    looked = INSTALLER.index("Get-NetTCPConnection -LocalPort $Port -State Listen")

    assert looked < INSTALLER.index("--config-dir $NodeDir --store-key")


def test_the_windows_installer_asks_for_its_own_node_before_it_reports_success():
    asked = INSTALLER.index("/v1/info")

    assert asked < INSTALLER.index('"Paste both into the app')
    assert f'"{protocol.PROTOCOL_HEADER}" = "{protocol.NODE_PROTOCOL}"' in INSTALLER
    assert "if ($answered -ne $nodeId) {" in INSTALLER
