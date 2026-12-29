"""SocketIO event handlers for real-time job and log updates."""

from typing import Any, cast
from urllib.parse import parse_qs

from flask import Flask, Response, request, session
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

    Socket.IO answers before Flask's CSRF check runs, and unless ``CORS_ORIGINS`` names sites it checks no origin
    itself. A proxy's login (AUTH_METHOD=proxy/external) can ride along on a cross-site request, so this has to refuse
    another site's.
    """
    return not is_cross_site_request() and is_authenticated()


def _client_sid() -> str:
    """The Socket.IO id of the client whose event is being handled."""
    # Flask-SocketIO adds ``sid`` to Flask's request while it runs an event handler; Flask's types don't know it.
    return cast(Any, request).sid


def guard_live_updates(app: Flask) -> None:
    """Decide which Socket.IO requests reach Socket.IO: a signed-in client's ordinary polls.

    Socket.IO takes anybody's connection and asks who it is only when it joins a namespace. Every open one keeps a
    server thread waiting, so a few dozen from a stranger would leave none for the pages. A WebSocket holds its thread
    for as long as it is open, and Socket.IO opens one for any poll with an ``Upgrade`` header, whatever ``transports``
    says.

    It also answers a poll with ``j`` in its address as a script (JSONP). Any site can load a script from here, and over
    plain http the browser doesn't say that another site asked, so that one would read the live jobs and logs.
    """
    answer = app.wsgi_app

    def guarded(environ, start_response):
        if environ.get("PATH_INFO", "").startswith("/socket.io/"):
            with app.request_context(environ):
                allowed = _may_connect()
            if not allowed:
                return Response(status=401)(environ, start_response)
            if "j" in parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True):
                return Response(status=400)(environ, start_response)
            environ.pop("HTTP_UPGRADE", None)
        return answer(environ, start_response)

    app.wsgi_app = guarded  # type: ignore[method-assign]  # Flask-documented WSGI wrapping idiom


def register_socketio_handlers(socketio):
    """Register SocketIO event handlers."""
    # The session id of each open client that signed in with the access token, by (namespace, sid). A socket is checked
    # only when it connects and subscribes, so a token change has to close them all, and a sign-out its own browser's.
    # A proxy's sign-in depends on neither.
    token_clients: dict[tuple[str, str], str] = {}

    def let_in(namespace: str) -> bool:
        """Whether the client that is connecting may stay.

        It is on the list before it is checked. A sign-out or a token change that came earlier fails the check, and one
        that comes meanwhile takes it off the list: Socket.IO closes no client that is still connecting.
        """
        client = (namespace, _client_sid())
        by_proxy = signed_in_by_proxy()
        if not by_proxy:
            token_clients[client] = session.get(SESSION_ID_KEY, "")
        if _may_connect() and (by_proxy or client in token_clients):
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
        _join_rooms_for_level(default_level)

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
