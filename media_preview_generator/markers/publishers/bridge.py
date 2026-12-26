"""What the Emby and Jellyfin publishers share: both write through a Media Preview Bridge plugin.

Each vendor keeps its own request body, the reading of the plugin's answer and the confirmation of what the server
shows.
"""

from __future__ import annotations

import os
from abc import abstractmethod
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import requests
from loguru import logger

from ...marker_types import Marker, MarkerType
from ...plex_db.errors import Capability, CapabilityReport, PublishError
from .base import SERVER_MARKERS_OFF, MarkerPublisher

if TYPE_CHECKING:
    from ...servers.base import ServerConfig
    from ..settings import ServerMarkersSettings

TICKS_PER_MS = 10_000
MARKERS_FEATURE = "markers"


def credentials_rejected(vendor: str) -> str:
    """The capability message of a server that answers the plugin's markers route with 401."""
    return f"{vendor} rejected this server's credentials; reconnect it"


def marker_times(markers: Iterable[Marker]) -> list[tuple[MarkerType, int, int]]:
    """``(type, start_ms, end_ms)`` per marker: what two marker sets are compared by."""
    return [(m.type, m.start_ms, m.end_ms) for m in markers]


def file_size(path: str) -> int | None:
    """The file's size in bytes, which the plugin compares with the item's file; None when it can't be read."""
    try:
        return os.stat(path).st_size
    except OSError:
        return None


def answer_body(resp: requests.Response) -> dict[str, Any] | None:
    """The answer's JSON object; None when the body isn't one."""
    try:
        body: Any = resp.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


class BridgeMarkerPublisher(MarkerPublisher):
    """Writes markers through the Media Preview Bridge plugin of an Emby or Jellyfin server."""

    # The plugin stores before the server shows, so a PublishError can follow a POST that already changed its store.
    atomic_writes = False
    vendor: str
    plugin_name: str
    _server: Any
    _config: ServerConfig
    _settings: ServerMarkersSettings

    def capability(self) -> CapabilityReport:
        """Check the switch, the plugin (with the markers feature) and administrator access."""
        if not self._settings.enabled:
            return CapabilityReport(Capability.DISABLED, SERVER_MARKERS_OFF)
        info = self._server.get_bridge_info()
        if info is None:
            return CapabilityReport(Capability.UNREACHABLE, f"Can't reach this {self.vendor} server")
        if not info.get("installed"):
            return CapabilityReport(
                Capability.NEEDS_PLUGIN, f"Install the {self.plugin_name} plugin", self._not_installed_details()
            )
        version = info.get("version")
        if MARKERS_FEATURE not in (info.get("features") or []):
            return CapabilityReport(
                Capability.PLUGIN_OUTDATED,
                f"Update {self.plugin_name} (installed {version or 'unknown'}) to get markers support",
                {"plugin_version": version},
            )
        # No version check: a 10.11 build on Jellyfin 12.0 doesn't load (Ping 404 -> NEEDS_PLUGIN above).
        access = self._server.get_bridge_markers_access()
        if access == "unauthorized":
            return CapabilityReport(
                Capability.MISCONFIGURED, credentials_rejected(self.vendor), {"credentials_rejected": True}
            )
        if access == "forbidden":
            return CapabilityReport(
                Capability.MISCONFIGURED,
                f"{self.vendor} refused the Media Preview Bridge markers endpoint; this server's API key or user needs "
                "administrator rights",
            )
        if access != "ok":
            return CapabilityReport(
                Capability.UNREACHABLE,
                f"Can't reach the Media Preview Bridge markers endpoint on this {self.vendor} server",
            )
        return CapabilityReport(
            Capability.READY,
            f"{self.plugin_name} plugin",
            {"plugin_version": version, **self._ready_details(info)},
        )

    def _not_installed_details(self) -> dict[str, Any]:
        """What the Edit dialog needs to offer the install."""
        return {}

    @abstractmethod
    def _ready_details(self, info: dict[str, Any]) -> dict[str, Any]:
        """What this server can show, from the plugin's ping answer ``info``."""

    def item_missing(self, item_id: str) -> bool | None:
        """Whether the server answers that it has no such item (``MediaServer.item_missing``: 404 or no match).

        Args:
            item_id: The server's item id.

        Returns:
            True when it doesn't exist, False when it does, None when the server couldn't be asked.
        """
        return self._server.item_missing(item_id)

    @abstractmethod
    def _delete_markers(self, item_id: str) -> requests.Response:
        """Ask the plugin to delete what it stores for the item."""

    def _remove_unconfirmed(self, item_id: str) -> None:
        """Delete markers the server was sent but isn't confirmed to show (best effort)."""
        try:
            resp = self._delete_markers(item_id)
        except requests.RequestException as exc:
            logger.warning(
                "{} {}: couldn't remove unconfirmed markers for item {} ({})",
                self.vendor,
                self._config.name,
                item_id,
                type(exc).__name__,
            )
            return
        if resp.status_code not in (200, 204):
            logger.warning(
                "{} {}: couldn't remove unconfirmed markers for item {} (HTTP {})",
                self.vendor,
                self._config.name,
                item_id,
                resp.status_code,
            )

    def _cant_reach(self, exc: requests.RequestException) -> PublishError:
        return PublishError(
            f"Can't reach {self.vendor} ({type(exc).__name__}); markers not written", state=Capability.UNREACHABLE
        )

    @classmethod
    def _status_error(cls, status_code: int, error: object) -> PublishError:
        """The failure an error status means on both vendors; each handles its own 200 and 404 answers first."""
        # A refused key is the whole server's problem: the state has it checked again instead of each file failing.
        if status_code == 401:
            return PublishError(
                f"{cls.vendor} rejected this server's credentials (HTTP 401); reconnect it",
                state=Capability.MISCONFIGURED,
            )
        if status_code == 403:
            return PublishError(
                f"{cls.vendor} refused the markers write (HTTP 403); the server's API key or user needs administrator "
                "rights",
                state=Capability.MISCONFIGURED,
            )
        if status_code in (502, 503, 504):
            return PublishError(
                f"{cls.vendor} is unavailable (HTTP {status_code}); markers not written", state=Capability.UNREACHABLE
            )
        detail = f": {error}" if isinstance(error, str) and error else ""
        return PublishError(f"{cls.plugin_name} returned HTTP {status_code}{detail}")
