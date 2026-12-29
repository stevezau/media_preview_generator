"""SocketIO event handlers for real-time job and log updates."""

from typing import Any, cast

from flask import request, session
from flask_socketio import disconnect, join_room, leave_room
from loguru import logger

from ..auth import (
    is_authenticated,
    is_cross_site_request,
    set_sign_out_listener,
    set_token_change_listener,
    signed_in_by_proxy,
)
from ..browser_sessions import SESSION_ID_KEY

# Ordered list of log levels from most to least verbose
_LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
_VALID_LEVELS = set(_LOG_LEVELS)


def _join_rooms_for_level(min_level: str) -> None:
    """Join SocketIO rooms for *min_level* (one of ``_LOG_LEVELS``) and every level above it."""
    idx = _LOG_LEVELS.index(min_level)
    for lvl in _LOG_LEVELS[idx:]:
        join_room(lvl)


def _leave_all_level_rooms() -> None:
    """Leave every log-level room."""
    for lvl in _LOG_LEVELS:
        leave_room(lvl)


def _may_connect() -> bool:
    """A socket may open only for a signed-in client on one of this app's own pages.

    Socket.IO answers before Flask's CSRF check runs, and with the default ``CORS_ORIGINS=*`` it lets any origin
    connect with credentials. A proxy's login (AUTH_METHOD=proxy/external) can ride along on a cross-site request, so
    without this another site could read the live job and log streams.
    """
    return not is_cross_site_request() and is_authenticated()


def _client_sid() -> str:
    """The Socket.IO id of the client whose event is being handled."""
    # Flask-SocketIO adds ``sid`` to Flask's request while it runs an event handler; Flask's types don't know it.
    return cast(Any, request).sid


def register_socketio_handlers(socketio):
    """Register SocketIO event handlers."""
    # The session id of each open client that signed in with the access token, by (namespace, sid). A socket is checked
    # only when it connects and subscribes, so a token change has to close them all, and a sign-out its own browser's.
    # A proxy's sign-in depends on neither.
    token_clients: dict[tuple[str, str], str] = {}

    def let_in(namespace: str) -> bool:
        """Whether the client that is connecting may stay.

        It is on the list before it is checked: a sign-out or a token change that comes in between then finds it there,
        and one that came earlier fails the check.
        """
        client = (namespace, _client_sid())
        if not signed_in_by_proxy():
            token_clients[client] = session.get(SESSION_ID_KEY, "")
        if _may_connect():
            return True
        token_clients.pop(client, None)
        disconnect()
        return False

    def disconnect_token_clients(session_id: str | None = None) -> None:
        """Close the clients of one session, or of every session."""
        for (namespace, sid), its_session in list(token_clients.items()):
            if session_id in (None, its_session):
                token_clients.pop((namespace, sid), None)
                socketio.server.disconnect(sid, namespace=namespace)

    set_token_change_listener(disconnect_token_clients)
    set_sign_out_listener(disconnect_token_clients)

    # ----- /jobs namespace -----

    @socketio.on("connect", namespace="/jobs")
    def handle_connect():
        """Handle client connection."""
        if not let_in("/jobs"):
            return False
        logger.debug("Client connected to jobs namespace")

    @socketio.on("disconnect", namespace="/jobs")
    def handle_disconnect():
        """Handle client disconnection."""
        token_clients.pop(("/jobs", _client_sid()), None)
        logger.debug("Client disconnected from jobs namespace")

    # ----- /logs namespace -----

    @socketio.on("connect", namespace="/logs")
    def handle_logs_connect():
        """Authenticate and subscribe to the server's configured log level by default."""
        if not let_in("/logs"):
            return False
        from ..settings_manager import get_settings_manager

        default_level = str(get_settings_manager().get("log_level") or "INFO").upper()
        if default_level not in _VALID_LEVELS:
            default_level = "INFO"
        try:
            _join_rooms_for_level(default_level)
        except ValueError:  # signed out since the check, so its connection is closed already
            return False

    @socketio.on("disconnect", namespace="/logs")
    def handle_logs_disconnect():
        """Forget a client that left."""
        token_clients.pop(("/logs", _client_sid()), None)

    @socketio.on("set_level", namespace="/logs")
    def handle_set_level(data):
        """Change the minimum log level the client receives."""
        if not is_authenticated():
            disconnect()
            return
        level = str((data.get("level") if isinstance(data, dict) else None) or "INFO").upper()
        if level not in _VALID_LEVELS:
            level = "INFO"
        _leave_all_level_rooms()
        _join_rooms_for_level(level)
