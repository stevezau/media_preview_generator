"""What the tray and the Windows installer have to agree on, and that the tray and the node stay apart."""

from __future__ import annotations

import re
import subprocess
import sys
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


def test_neither_the_node_nor_the_icon_imports_the_other():
    script = (
        "import sys\n"
        "import media_preview_generator.nodes.desktop.tray\n"
        "assert not [m for m in sys.modules if m.startswith('media_preview_generator.nodes.server')]\n"
        "for name in [m for m in sys.modules if m.startswith('media_preview_generator')]:\n"
        "    del sys.modules[name]\n"
        "import media_preview_generator.nodes.server.app, media_preview_generator.nodes.server.plex_db\n"
        "assert not [m for m in sys.modules if m.startswith('media_preview_generator.nodes.desktop')]\n"
    )
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
