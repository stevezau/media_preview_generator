"""Which browser sessions were signed out, so that no copy of their cookie signs in again.

A session lives in the browser's cookie and every answer sends it again. Deleting the cookie at sign-out isn't enough:
an answer still on its way puts it back, and a copy kept elsewhere would go on working.
"""

import json
import threading
import time
from typing import Any

from flask import Flask
from flask.sessions import SecureCookieSessionInterface
from flask.wrappers import Request, Response
from loguru import logger

from ..utils import atomic_json_save

ENDED_SESSIONS_FILE = "signed_out_sessions.json"

# What a signed-in session holds its id under.
SESSION_ID_KEY = "id"

# An answer sent just after the sign-out can carry a cookie that is a little younger than the sign-out itself.
_MARGIN_S = 24 * 60 * 60


class EndedSessions:
    """The ids of the sessions that were signed out, kept in a file until every cookie that holds one has expired."""

    def __init__(self, path: str, lifetime: float) -> None:
        """Read what earlier runs of the app saved.

        Args:
            path: The file, in the config folder. It needn't exist.
            lifetime: How long a session cookie stays valid after the app sent it, in seconds.
        """
        self._path = path
        self._keep_s = lifetime + _MARGIN_S
        self._lock = threading.Lock()
        self._ended_at = self._still_needed(self._read())

    def __contains__(self, session_id: object) -> bool:
        return session_id in self._ended_at

    def add(self, session_id: str) -> None:
        """End a session. When it can't be saved it still counts, until the app stops."""
        with self._lock:
            self._ended_at = self._still_needed({**self._ended_at, session_id: time.time()})
            try:
                atomic_json_save(self._path, self._ended_at, permissions=0o600)
            except OSError as e:
                logger.warning(
                    "Couldn't save the sign-out to {}: {}. After a restart, a copy of that browser's old cookie could "
                    "sign in again. Check that the app can write to that folder, or change the access token, which "
                    "signs out every browser.",
                    self._path,
                    e.strerror or e,
                )

    def _still_needed(self, ended_at: dict[str, float]) -> dict[str, float]:
        oldest = time.time() - self._keep_s
        return {session_id: at for session_id, at in ended_at.items() if at > oldest}

    def _read(self) -> dict[str, float]:
        try:
            with open(self._path, encoding="utf-8") as f:
                saved = json.load(f)
            return {str(session_id): float(at) for session_id, at in saved.items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, AttributeError) as e:
            logger.warning(
                "Couldn't read which browsers have signed out from {}: {}. A copy of an old cookie could sign in again. "
                "Changing the access token signs out every browser.",
                self._path,
                e,
            )
            return {}


class BrowserSessions(SecureCookieSessionInterface):
    """Flask's cookie sessions, without the ones that were signed out."""

    def __init__(self, ended: EndedSessions) -> None:
        self.ended = ended

    def open_session(self, app: Flask, request: Request) -> Any:
        """The request's session, or a new empty one when its own was signed out."""
        session = super().open_session(app, request)
        if session and session.get(SESSION_ID_KEY) in self.ended:
            return self.session_class()
        return session

    def save_session(self, app: Flask, session: Any, response: Response) -> None:
        """Send the session's cookie, unless it was signed out while this request was being answered.

        Then the answer leaves the cookie alone: the browser may already hold the sign-in page's.
        """
        if session.get(SESSION_ID_KEY) not in self.ended:
            super().save_session(app, session, response)
