# PyInstaller spec for the macOS Plex database node (Apple silicon). Build with build.sh (from anywhere):
#   nodes/macos/build.sh
# One console program in a folder (onedir): PlexDbNode, which the launchd agent install.sh writes runs. PyInstaller
# signs the build ad hoc, which Apple silicon needs to run it at all; install.sh clears the download quarantine.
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
    hiddenimports=[*HIDDEN, "media_preview_generator.nodes.server.macplatform"],
    hookspath=[],
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PlexDbNode",
    console=True,
    upx=False,
    target_arch="arm64",
)
coll = COLLECT(exe, a.binaries, a.datas, name="PlexDbNode", upx=False)
