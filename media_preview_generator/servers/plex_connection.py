"""The connection to one Plex server that the Plex classes share: its config, requests and preference writes."""

from __future__ import annotations

import threading
from abc import abstractmethod
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import requests
import urllib3
from loguru import logger

from ..utils import redact_secrets
from .base import (
    MediaServer,
    ServerConfig,
    ServerType,
)

if TYPE_CHECKING:
    from plexapi.server import PlexServer as PlexApiServer


def pref_bool(value: Any) -> bool | None:
    """A bool pref's value as plexapi casts it, or as Plex's raw ``1``/``0``/``true``/``false``; None otherwise."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true"):
        return True
    if text in ("0", "false"):
        return False
    return None


class PlexConnection(MediaServer):
    """What every part of :class:`PlexServer` needs to talk to its server."""

    def __init__(self, config: ServerConfig) -> None:
        super().__init__(server_id=config.id, name=config.name)
        self._server_config = config
        self._plex: Any = None
        # Double-checked-locking guard for ``connect``. Without this,
        # N parallel workers cold-hitting the same PlexServer instance
        # all see ``self._plex is None`` simultaneously, all open a
        # fresh ``plexapi.PlexServer`` (each with its own TLS
        # handshake), and N-1 immediately leak to GC. Visible on
        # multi-file webhook jobs as N "Connecting to Plex…" log lines
        # firing within milliseconds (e.g. 24-file The Dry batch with
        # 4 workers → 4 connections in 4ms).
        self._plex_lock = threading.Lock()
        # Per library: the marker types Plex hides there (``hidden_marker_types``), kept once read for this client. A
        # job builds its own clients, so that is once per library per run, however many workers ask at the same moment.
        self._hidden_types: dict[str, frozenset[str]] = {}
        self._hidden_locks: dict[str, threading.Lock] = {}
        self._hidden_guard = threading.Lock()
        # The read of every part from Plex's database (``_database_read``; part hashes for bulk scans, preview flags for
        # any job): None until read, or after a read that failed (then /tree and the API answer until the next is due).
        self._db_parts: dict[str, list[tuple[str, str, int]]] | None = None
        # The same read's preview flag per file path (NFC, forward slashes), then per ratingKey holding that file.
        self._db_preview_flags: dict[str, dict[str, bool]] | None = None
        self._db_parts_read_at: float | None = None
        self._db_parts_reading = False
        self._db_parts_lock = threading.Lock()
        # A library's default episode order (``_section_show_ordering``), read once per library for this client.
        self._show_ordering_defaults: dict[str, str | None] = {}
        self._show_ordering_lock = threading.Lock()

    @property
    def type(self) -> ServerType:
        return ServerType.PLEX

    def connect(self) -> PlexApiServer:
        """The ``plexapi`` server connection, made on first use.

        Thread-safe via double-checked locking: the fast path (cache
        hit) skips the lock entirely, the slow path (cache miss)
        acquires the lock and re-checks before constructing — so under
        N parallel cold-hits exactly ONE connection is established.
        """
        plex = self._plex
        if plex is not None:
            return plex
        from ..plex_client import plex_server as _build_plex

        with self._plex_lock:
            if self._plex is None:
                self._plex = _build_plex(
                    self._url,
                    self._token,
                    verify_ssl=self._server_config.verify_ssl,
                    timeout=self._timeout,
                    server_display_name=self.name,
                )
        return self._plex

    @property
    def server_config(self) -> ServerConfig:
        """The saved server config."""
        return self._server_config

    @property
    def path_mappings(self) -> list[dict[str, Any]]:
        return self._server_config.path_mappings or []

    @property
    def _url(self) -> str:
        return self._server_config.url or ""

    @property
    def _token(self) -> str:
        return str((self._server_config.auth or {}).get("token") or "")

    @property
    def _timeout(self) -> int:
        return int(self._server_config.timeout or 10)

    def query(self, path: str, *, method: str | None = None) -> Any:
        """Send one plexapi request to Plex, once: a caller that wants it tried again does that itself.

        Args:
            path: Path under the server URL, e.g. ``"/identity"``.
            method: The session method to send it with (``"put"``); None for a GET.

        Returns:
            plexapi's answer: the parsed XML, or None for an empty body.

        Raises:
            ConnectionError: Plex couldn't be reached.
            Exception: plexapi or requests refused the request or couldn't read the reply.
        """
        plex = self.connect()
        if method is None:
            return plex.query(path)
        return plex.query(path, method=getattr(plex._session, method))

    def analyze_item(self, item_id: str) -> None:
        """Ask Plex to analyze an item, which makes it read the item's files again.

        Sent once: Plex answers only when the analyze is done, so sending it again would run it again.

        Args:
            item_id: The item's numeric ratingKey.

        Raises:
            Exception: Plex couldn't be reached, or refused.
        """
        self.query(f"/library/metadata/{item_id}/analyze", method="put")

    def _has_credentials(self) -> bool:
        return bool(self._url.strip() and self._token)

    def _plex_http(self, method: str, path: str, *, params: dict[str, Any] | None = None) -> requests.Response:
        """Send one authenticated request to Plex's HTTP API and raise on an error status.

        Args:
            method: ``"get"`` (asks for JSON) or ``"put"``.
            path: Path under the server URL, e.g. ``"/:/prefs"``.
            params: Query parameters.

        Raises:
            requests.RequestException: Transport failure or an error status.
        """
        url = self._url.rstrip("/")
        verify_ssl = self._server_config.verify_ssl
        timeout = self._timeout
        headers = {"X-Plex-Token": self._token}
        if method == "get":
            headers["Accept"] = "application/json"
        if not verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout, "verify": verify_ssl}
        if params:
            kwargs["params"] = params
        response = (requests.get if method == "get" else requests.put)(f"{url}{path}", **kwargs)
        response.raise_for_status()
        return response

    @abstractmethod
    def server_prefs(self) -> dict[str, Any]:
        """Plex's server-wide preferences by id, read fresh."""

    def _fetch_prefs(self) -> list[dict[str, Any]]:
        """Return the server-wide preference entries from ``GET /:/prefs``."""
        return self._plex_http("get", "/:/prefs").json().get("MediaContainer", {}).get("Setting", [])

    def _write_prefs(self, send: Callable[[], object], action: str) -> str | None:
        """Send one preference write: every change to Plex's server or library settings goes through here.

        Args:
            send: Makes the request.
            action: What is being done, for the log ("set ... to Never").

        Returns:
            None on success, otherwise why not, with secrets masked.
        """
        from . import plex_scheduled_jobs

        try:
            send()
        except Exception as exc:
            error = redact_secrets(str(exc))
            logger.warning("Couldn't {} on server {!r}: {}", action, self.name, error)
            return error
        finally:
            # Also after a failure: Plex may have applied part of it.
            plex_scheduled_jobs.invalidate(self.id)
        return None

    def _put_server_prefs(self, prefs: dict[str, Any], action: str) -> str | None:
        """Set server-wide preferences in one ``PUT /:/prefs``; None on success, else why not."""
        return self._write_prefs(partial(self._plex_http, "put", "/:/prefs", params=prefs), action)

    def _put_library_prefs(self, library_id: str, prefs: dict[str, Any], action: str) -> str | None:
        """Set one library's own settings (``PUT /library/sections/{id}/prefs``); None on success, else why not.

        The ``/prefs`` path doesn't validate the library's agent, so it also works for custom-agent libraries,
        which Plex's library edit request refuses.
        """
        path = f"/library/sections/{quote(str(library_id), safe='')}/prefs"
        return self._write_prefs(partial(self._plex_http, "put", path, params=prefs), action)
