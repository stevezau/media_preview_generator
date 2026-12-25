# PyInstaller spec for the Windows Plex database node. Build with build.ps1 (from the repository root):
#   powershell -File nodes/windows/build.ps1
# Two programs share one folder (onedir): PlexDbNode.exe, windowed, which the Startup entry runs, and
# PlexDbNode-debug.exe, the same code with a console, for watching it start by hand.
# -*- mode: python ; coding: utf-8 -*-

import os
import sys

HERE = SPECPATH  # noqa: F821 - PyInstaller defines it: the folder this spec is in
STANDALONE = os.path.join(HERE, "..", "standalone")
sys.path.insert(0, STANDALONE)

from bundle import EXCLUDES, HIDDEN  # found on the path just added

a = Analysis(
    [os.path.join(STANDALONE, "plex_db_node.py")],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=[*HIDDEN, "media_preview_generator.nodes.server.winplatform"],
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
coll = COLLECT(windowed, debug, a.binaries, a.datas, name="PlexDbNode", upx=False)
