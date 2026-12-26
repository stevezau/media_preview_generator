"""What the tray and the Windows installer have to agree on."""

from __future__ import annotations

import re
from pathlib import Path

NODES = Path(__file__).resolve().parents[2] / "nodes" / "windows"
DESKTOP = Path(__file__).resolve().parents[2] / "media_preview_generator" / "nodes" / "desktop"
COMMON = (NODES / "_common.ps1").read_text(encoding="utf-8")
INSTALLER = (NODES / "install.ps1").read_text(encoding="utf-8")


def _constant(name: str) -> str:
    # Read from the source: the module itself imports only on Windows.
    text = (DESKTOP / "windows.py").read_text(encoding="utf-8")
    return re.search(rf'^{name} = r?"([^"]+)"', text, re.M).group(1)


def test_the_tray_looks_where_the_installer_puts_things():
    assert f'$RunValue = "{_constant("RUN_VALUE")}"' in COMMON
    assert f'$TaskName = "{_constant("TASK_NAME").format(user="$env:USERNAME")}"' in COMMON
    assert f'"{_constant("TASK_MARKER")}"' in COMMON
    assert _constant("RUN_KEY") in COMMON
    assert "MediaPreviewNode.exe" in COMMON


def test_the_installer_adds_the_icon_only_after_the_node_has_answered():
    assert INSTALLER.index("/v1/info") < INSTALLER.index("Set-ItemProperty -Path $RunKey -Name $TrayRunValue")


def test_the_installer_stops_the_icon_before_it_replaces_the_folder():
    assert INSTALLER.index("Stop-OwnTray") < INSTALLER.index("Remove-Item -Recurse -Force $InstallDir")


def test_an_elevated_installer_without_explorer_starts_no_icon():
    elevated = INSTALLER.split("if ($elevatedHere) {", 1)[1].split("} else {", 1)[0]
    assert "Get-Process -Name explorer" in elevated and "$TrayExe" not in elevated
