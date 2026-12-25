"""What both PyInstaller specs (``nodes/windows`` and ``nodes/macos``) leave out of and put into the Plex database
node's program. Each spec adds only its own platform module to :data:`HIDDEN`."""

# The Plex database role is plex_db, the markers publishers and the node server; everything below is the worker role
# or the app's own web UI, never imported with roles=["plex_db"] but reachable through lazy imports PyInstaller would
# follow.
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
    # Build tooling some library imports optionally; nothing here runs it.
    "setuptools",
    "pkg_resources",
    "_distutils_hack",
    # Pillow only checks that chapter images are JPEGs: its AVIF (7.6 MB), WebP and colour-profile parts stay out.
    "PIL._avif",
    "PIL.AvifImagePlugin",
    "PIL._webp",
    "PIL.WebPImagePlugin",
    "PIL._imagingcms",
    "PIL.ImageCms",
    "PIL.ImageQt",
    "PIL.ImageTk",
]

# Loaded by name inside functions (create_node_app mounts the role; --undo-loudness runs loudness.undo).
HIDDEN = [
    "media_preview_generator.loudness.undo",
    "media_preview_generator.nodes.server.app",
    "media_preview_generator.nodes.server.plex_db",
    "media_preview_generator.nodes.server.wsgi",
    "media_preview_generator.markers.publishers.plex_chapters",
    "waitress",
]
