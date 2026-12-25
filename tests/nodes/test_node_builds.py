"""What the Plex database node's builds and installers have to agree on."""

from __future__ import annotations

import re
from pathlib import Path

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
