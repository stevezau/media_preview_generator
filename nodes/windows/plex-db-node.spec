# PyInstaller spec for the Windows Plex database node. Build with build.ps1 (from the repository root):
#   powershell -File nodes/windows/build.ps1
# Three programs share one folder (onedir): PlexDbNode.exe, windowed, which the Startup entry runs,
# PlexDbNode-debug.exe, the same code with a console, for watching it start by hand, and MediaPreviewNode.exe, the
# notification area icon.
# -*- mode: python ; coding: utf-8 -*-

import os
import sys

HERE = SPECPATH  # noqa: F821 - PyInstaller defines it: the folder this spec is in
STANDALONE = os.path.join(HERE, "..", "standalone")
sys.path.insert(0, STANDALONE)

from bundle import EXCLUDES, HIDDEN  # found on the path just added
from PyInstaller.utils.hooks import copy_metadata

a = Analysis(
    [os.path.join(STANDALONE, "plex_db_node.py")],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=[*HIDDEN, "media_preview_generator.plex_db.winplatform"],
    hookspath=[],
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
)
pyz = PYZ(a.pure)

windowed = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PlexDbNode",
    console=False,
    upx=False,
)
debug = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PlexDbNode-debug",
    console=True,
    upx=False,
)
# The icon is its own program with its own imports: nothing of the node's server goes into it.
# pystray is LGPL-3.0: its licence texts go along, and its code stays as .py files a user can replace.
tray = Analysis(
    [os.path.join(HERE, "node_tray.py")],
    pathex=[],
    binaries=[],
    datas=copy_metadata("pystray"),
    hiddenimports=["media_preview_generator.nodes.desktop.windows", "pystray._win32"],
    hookspath=[],
    runtime_hooks=[],
    excludes=[*EXCLUDES, "media_preview_generator.nodes.server", "flask", "waitress"],
    module_collection_mode={"pystray": "py"},
    noarchive=False,
)
tray_exe = EXE(
    PYZ(tray.pure),
    tray.scripts,
    [],
    exclude_binaries=True,
    name="MediaPreviewNode",
    console=False,
    upx=False,
)
coll = COLLECT(
    windowed, debug, tray_exe, a.binaries, a.datas, tray.binaries, tray.datas, name="PlexDbNode", upx=False
)
