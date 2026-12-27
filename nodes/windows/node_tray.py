"""Entry point of ``MediaPreviewNode.exe``, the notification area icon (``plex-db-node.spec``)."""

import sys

from media_preview_generator.nodes.desktop.tray import main

if __name__ == "__main__":
    sys.exit(main())
