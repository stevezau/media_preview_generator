"""SocketIO event handlers for real-time job and log updates."""

from typing import Any, cast

from flask import Flask, Response, request
from flask_socketio import disconnect, join_room, leave_room
from loguru import logger

from ..auth import is_authenticated, is_cross_site_request, set_token_change_listener, signed_in_by_proxy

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


def require_sign_in_for_live_updates(app: Flask) -> None:
    """Refuse each Socket.IO request of a client that may not connect, before Socket.IO sees it.

    Socket.IO takes anybody's connection and asks who it is only when it joins a namespace. Every open one keeps a
    server thread waiting, so a few dozen from a stranger would leave none for the pages.
    """
    answer = app.wsgi_app

    def guarded(environ, start_response):
        if environ.get("PATH_INFO", "").startswith("/socket.io/"):
            with app.request_context(environ):
                allowed = _may_connect()
            if not allowed:
                return Response(status=401)(environ, start_response)
        return answer(environ, start_response)

    app.wsgi_app = guarded  # type: ignore[method-assign]  # Flask-documented WSGI wrapping idiom


def register_socketio_handlers(socketio):
    """Register SocketIO event handlers."""
    # (namespace, sid) of each open client that signed in with the access token. A socket is checked only when it
    # connects and subscribes, so a token change has to close these. A proxy's sign-in doesn't depend on the token.
    token_clients: set[tuple[str, str]] = set()

    def remember_client(namespace: str) -> None:
        if not signed_in_by_proxy():
            token_clients.add((namespace, _client_sid()))

    def disconnect_token_clients() -> None:
        for namespace, sid in list(token_clients):
            token_clients.discard((namespace, sid))
            socketio.server.disconnect(sid, namespace=namespace)

    set_token_change_listener(disconnect_token_clients)

    # ----- /jobs namespace -----

    @socketio.on("connect", namespace="/jobs")
    def handle_connect():
        """Handle client connection."""
        if not _may_connect():
            disconnect()
            return False
        remember_client("/jobs")
        logger.debug("Client connected to jobs namespace")

    @socketio.on("disconnect", namespace="/jobs")
    def handle_disconnect():
        """Handle client disconnection."""
        token_clients.discard(("/jobs", _client_sid()))
        logger.debug("Client disconnected from jobs namespace")

    # ----- /logs namespace -----

    @socketio.on("connect", namespace="/logs")
    def handle_logs_connect():
        """Authenticate and subscribe to the server's configured log level by default."""
        if not _may_connect():
            disconnect()
            return False
        remember_client("/logs")
        from ..settings_manager import get_settings_manager

        default_level = str(get_settings_manager().get("log_level") or "INFO").upper()
        if default_level not in _VALID_LEVELS:
            default_level = "INFO"
        _join_rooms_for_level(default_level)

    @socketio.on("disconnect", namespace="/logs")
    def handle_logs_disconnect():
        """Forget a client that left."""
        token_clients.discard(("/logs", _client_sid()))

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
