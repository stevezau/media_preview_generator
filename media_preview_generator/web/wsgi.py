"""WSGI entry point for gunicorn.

Usage (production — via wrapper.sh):
    gunicorn \\
        --bind 0.0.0.0:8080 \\
        --worker-class gthread \\
        --workers 1 \\
        --threads 32 \\
        "media_preview_generator.web.wsgi:app"

Usage (development):
    python -m media_preview_generator.web.app
"""

import sys

from loguru import logger

from ..shutdown import install_shutdown_hooks
from ..upgrade import SchemaDowngradeError
from .app import TimezoneSettingError, create_app
from .auth import ProxyAuthConfigError

# gunicorn's exit code for a worker that cannot boot: the master stops instead of starting the worker again.
WORKER_BOOT_ERROR = 3

install_shutdown_hooks()
try:
    app = create_app()
except (ProxyAuthConfigError, SchemaDowngradeError, TimezoneSettingError) as exc:
    # One plain line: a traceback buries the fix above gunicorn's own "Worker failed to boot".
    logger.error("Couldn't start: {}", exc)
    sys.exit(WORKER_BOOT_ERROR)
