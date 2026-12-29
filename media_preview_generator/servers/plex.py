"""Plex implementation of the :class:`MediaServer` interface, on top of the :mod:`..plex_client` helpers."""

from __future__ import annotations

from typing import Any

import requests
from loguru import logger

from ..utils import redact_secrets
from .base import ConnectionResult, chosen_name
from .connection_messages import (
    NOT_PLEX_DATA,
    NotPlexDataError,
    plex_media_container,
    ssl_failed_message,
    timed_out_message,
    unreachable_message,
)
from .plex_health import PlexHealth
from .plex_item_data import PlexItemData
from .plex_marker_prefs import PlexMarkerPrefs


class PlexServer(PlexHealth, PlexItemData, PlexMarkerPrefs):
    """Wrap a single Plex Media Server in the :class:`MediaServer` interface.

    The underlying ``plexapi`` connection is created lazily on first use; the
    class is therefore cheap to instantiate from configuration without paying
    a round-trip cost.
    """

    def server_prefs(self) -> dict[str, Any]:
        """Plex's server-wide preferences by id, read fresh.

        Raises:
            requests.RequestException: Plex couldn't be reached, or refused.
            ValueError: Plex's answer wasn't JSON.
        """
        from .plex_scheduled_jobs import prefs_by_id

        return prefs_by_id(self._fetch_prefs())

    def test_connection(self) -> ConnectionResult:
        """Probe the Plex server identity via ``GET /``.

        Never raises on transport errors or an answer that isn't Plex's: those are reported via ``ok=False``, with
        any password in the saved URL masked.
        """
        if not self._has_credentials():
            return ConnectionResult(ok=False, message="The Plex URL and token are required.")
        try:
            container = plex_media_container(self._plex_http("get", "/"))
        except (ValueError, requests.RequestException) as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            return ConnectionResult(
                ok=False,
                message=redact_secrets(self._connection_failure(exc)),
                auth_rejected=status in (401, 403),
            )
        return ConnectionResult(
            ok=True,
            server_id=container.get("machineIdentifier") or None,
            server_name=chosen_name(container.get("friendlyName")),
            version=container.get("version") or None,
            message="Connected",
        )

    def _connection_failure(self, exc: Exception) -> str:
        """What a failed :meth:`test_connection` tells the user to do."""
        url = self._url.rstrip("/")
        # The order matters: SSLError is a ConnectionError, and MissingSchema, InvalidURL and requests' own
        # JSONDecodeError are all ValueErrors and RequestExceptions.
        if isinstance(exc, requests.exceptions.SSLError):
            return ssl_failed_message(exc)
        if isinstance(exc, requests.exceptions.Timeout):
            return timed_out_message("Plex", url, self._timeout)
        if isinstance(exc, requests.exceptions.ConnectionError):
            return unreachable_message("Plex", url, exc)
        if isinstance(exc, requests.exceptions.HTTPError):
            status = exc.response.status_code if exc.response is not None else None
            if status == 401:
                return "Plex rejected the authentication token (401). Re-authenticate with Plex or check your token."
            if status == 403:
                return "Access denied by Plex server (403). Ensure your account has access."
            if status == 404:
                return (
                    f"URL reachable but did not return Plex server identity (404). Check '{url}' is your Plex base URL."
                )
            return f"Plex returned HTTP {status}."
        if isinstance(exc, requests.exceptions.MissingSchema):
            return f"Invalid URL '{url}'. Include the scheme, e.g. http://plex:32400."
        if isinstance(exc, NotPlexDataError):
            return NOT_PLEX_DATA
        if isinstance(exc, requests.RequestException) and not isinstance(exc, requests.exceptions.InvalidURL):
            return f"Couldn't test the connection: {exc}"
        # InvalidURL, or urllib3's own ValueError for some mistyped hosts (nas..lan) that requests doesn't wrap.
        return f"Invalid URL '{url}': {exc}"

    def get_server_status(self) -> dict[str, Any] | None:
        """Plex Pass and version, read fresh from ``GET /``; None when unreachable.

        plexapi only reads ``myPlexSubscription`` and ``version`` when it connects, so its attributes would miss a
        claim, a lapsed Pass or an upgrade until the app restarts.

        Returns:
            ``{"plex_pass": bool, "version": str | None}``, or None when Plex can't be reached.
        """
        try:
            root = self.connect().query("/")
        except Exception as exc:
            logger.debug("Plex status check failed for {}: {}", self.name, exc)
            return None
        if root is None:
            return None
        return {"plex_pass": root.get("myPlexSubscription") in ("1", "true"), "version": root.get("version")}
