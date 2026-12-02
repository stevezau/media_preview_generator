# PyInstaller spec for the macOS Plex database node (Apple silicon). Build with build.sh (from anywhere):
#   nodes/macos/build.sh
# One console program in a folder (onedir): PlexDbNode, which the launchd agent install.sh writes runs. PyInstaller
# signs the build ad hoc, which Apple silicon needs to run it at all; install.sh clears the download quarantine.
# -*- mode: python ; coding: utf-8 -*-

import os

HERE = SPECPATH  # noqa: F821 - PyInstaller defines it: the folder this spec is in

# What the Windows spec leaves out, for the same reasons: the worker role and the app's web UI, which the Plex
# database role never imports.
EXCLUDES = [
    "media_preview_generator.web",
    "media_preview_generator.gpu",
    "media_preview_generator.processing",
    "media_preview_generator.jobs",
    "media_preview_generator.nodes.server.ops",
    "numpy",
    "cv2",
    "onnxruntime",
    "sqlalchemy",
    "apscheduler",
    "plexapi",
    "flask_socketio",
    "pymediainfo",
    "tkinter",
    "gunicorn",
    "setuptools",
    "pkg_resources",
    "_distutils_hack",
    "PIL._avif",
    "PIL.AvifImagePlugin",
    "PIL._webp",
    "PIL.WebPImagePlugin",
    "PIL._imagingcms",
    "PIL.ImageCms",
    "PIL.ImageQt",
    "PIL.ImageTk",
]

# Loaded by name inside functions (create_node_app mounts the role; the entry point and plex_db ask macplatform on
# macOS only; --undo-loudness runs loudness.undo).
HIDDEN = [
    "media_preview_generator.loudness.undo",
    "media_preview_generator.nodes.server.app",
    "media_preview_generator.nodes.server.plex_db",
    "media_preview_generator.nodes.server.macplatform",
    "media_preview_generator.nodes.server.wsgi",
    "media_preview_generator.markers.publishers.plex_chapters",
    "waitress",
]

a = Analysis(
    [os.path.join(HERE, "..", "standalone", "plex_db_node.py")],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=HIDDEN,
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
