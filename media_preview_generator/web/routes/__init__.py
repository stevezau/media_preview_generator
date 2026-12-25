"""Routes package for the web interface.

Splits route handlers into domain-specific modules while maintaining a
single public API. All previously-importable names remain accessible
from ``media_preview_generator.web.routes``.
"""

import os

from flask import Blueprint, jsonify

from ...markers.store import MarkerStoreUnavailable

# Create blueprints (must be defined before sub-modules import them)
main = Blueprint("main", __name__)
api: Blueprint = Blueprint("api", __name__, url_prefix="/api")


@api.errorhandler(MarkerStoreUnavailable)
def _marker_store_unavailable(error: MarkerStoreUnavailable):
    """markers.db can't be opened: say why and what to do, instead of a bare 500."""
    return jsonify({"error": str(error)}), 503


def reset_routes_enabled() -> bool:
    """Whether the e2e suite's ``/api/__test/`` routes exist: they wipe the app's state and ask for no sign-in."""
    return os.environ.get("MPG_TEST_RESET") == "1"


# Import sub-modules to register their route decorators with the blueprints.
# Order doesn't matter; each module imports `main` or `api` from this package.
from . import (  # noqa: E402
    api_bif,  # noqa: F401
    api_inspector,  # noqa: F401
    api_jobs,  # noqa: F401
    api_libraries,  # noqa: F401
    api_library_health,  # noqa: F401
    api_loudness,  # noqa: F401
    api_markers,  # noqa: F401
    api_nodes,  # noqa: F401
    api_plex,  # noqa: F401
    api_plex_webhook,  # noqa: F401
    api_results_versions,  # noqa: F401
    api_schedules,  # noqa: F401
    api_server_auth,  # noqa: F401
    api_servers,  # noqa: F401
    api_settings,  # noqa: F401
    api_system,  # noqa: F401
    api_vendor_webhook,  # noqa: F401
    api_voice,  # noqa: F401
    api_vulkan,  # noqa: F401
    api_worker_groups,  # noqa: F401
    pages,  # noqa: F401
)

if reset_routes_enabled():
    from . import api_test  # noqa: E402, F401

# Re-export names used by other modules (app.py, webhooks.py, tests)
from ._helpers import (  # noqa: E402, F401
    MEDIA_ROOT,
    PLEX_DATA_ROOT,
    _is_within_base,
    _param_to_bool,
    _safe_resolve_within,
    clear_gpu_cache,
    limiter,
)
from .api_libraries import _fetch_libraries_via_http  # noqa: E402, F401
from .job_runner import _start_job_async  # noqa: E402, F401
from .socketio_handlers import register_socketio_handlers  # noqa: E402, F401
