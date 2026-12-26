"""Jellyfin implementation of the :class:`MediaServer` interface.

Most of the REST surface is shared with Emby (Jellyfin forked from
Emby) and lives in :mod:`._embyish`. This module specialises that base
with the Jellyfin-only bits:

* :class:`ServerType` enum value.
* :meth:`trigger_refresh` — prefers Jellyfin's path-based
  ``/Library/Media/Updated`` (same shape as Emby's),
  falls back to ``/Items/{id}/Refresh`` and finally the rate-limited
  full ``/Library/Refresh``.
* :meth:`parse_webhook` — jellyfin-plugin-webhook payload shape
  (``NotificationType`` / ``ItemId`` / ``ServerId``).

The Quick Connect auth flow lives separately in
:mod:`.jellyfin_auth` because it's only used during setup, not
during normal operation.
"""

from __future__ import annotations

import urllib.parse
from typing import Any

from loguru import logger

from ..utils import redact_secrets
from .base import (
    NO_ANSWER_ERRORS,
    ServerNoAnswerError,
    ServerType,
    WebhookEvent,
)
from .jellyfin_plugin import plugin_error
from .jellyfin_readiness import JellyfinReadiness

# Jellyfin re-reads the file (ffprobe, metadata providers) inside this call before answering.
_REFRESH_IF_CHANGED_TIMEOUT_S = 120


class JellyfinServer(JellyfinReadiness):
    """Wrap a single Jellyfin server in the :class:`MediaServer` interface.

    Args:
        config: Persisted configuration. ``config.auth`` accepts any of:

            - ``{"method": "quick_connect", "access_token": "...", "user_id": "..."}``
            - ``{"method": "password", "access_token": "...", "user_id": "..."}``
            - ``{"method": "api_key", "api_key": "..."}``

            The token (whichever flow produced it) goes out on both the
            modern ``Authorization: MediaBrowser Token="..."`` header
            (required by Jellyfin 10.11+, the only scheme accepted on
            12.0) and the legacy ``X-Emby-Token`` header (Emby + older
            Jellyfin).
    """

    vendor_name = "Jellyfin"

    @property
    def type(self) -> ServerType:
        return ServerType.JELLYFIN

    def _trigger_path_refresh(self, server_view_path: str) -> bool:
        """Nudge Jellyfin to scan a single server-view path.

        Calls ``POST /Library/Media/Updated`` (same shape as Emby's,
        despite Jellyfin's docs claiming otherwise) — feeds the path
        into Jellyfin's library monitor as if real-time-monitor's
        inotify watcher had posted it. Per-file, no global scan, no
        cooldown needed.

        On failure (4xx/5xx), falls back to a rate-limited full
        ``/Library/Refresh`` so we still nudge the server even when
        the path-based endpoint is unavailable. A server that gave no
        answer isn't sent a second request: that error is raised. The
        base wrapper logs any exception this method raises at warning
        level.

        The base class (see :meth:`MediaServer.trigger_refresh`) calls
        this once per mapped candidate so multi-disk installs nudge
        every mount.
        """
        try:
            response = self._request_unless_silent(
                "POST",
                "/Library/Media/Updated",
                json_body={"Updates": [{"Path": server_view_path, "UpdateType": "Created"}]},
            )
            response.raise_for_status()
            logger.info(
                "[{}] Triggered partial scan: {}",
                self.name,
                server_view_path,
            )
            return True
        except ServerNoAnswerError:
            raise
        except Exception as exc:
            logger.warning(
                "[{}] /Library/Media/Updated failed for {}: {}: falling back to /Library/Refresh",
                self.name,
                server_view_path,
                exc,
            )

        return self._maybe_trigger_full_refresh("path-based nudge failed")

    def register_preview(self, item_id: str) -> bool:
        """Register the saved tiles for ``item_id`` through the Media Preview Bridge plugin.

        ``POST /MediaPreviewBridge/Trickplay/{itemId}`` writes the trickplay row with Jellyfin's
        ``ITrickplayManager.SaveTrickplayInfo``, so the player shows the previews at once. A missing route means the
        plugin isn't installed; any other refusal is logged as a warning.

        Sent even to a server that was silent a moment ago: the answer to this request is what says whether the
        preview is registered. Not to one whose requests keep timing out.
        """
        if self._hung():
            return False
        # The plugin looks for the tiles where these say before it registers them, so they must be what
        # JellyfinTrickplayAdapter wrote with: width, interval and whether they sit beside the media.
        geometry = self._adapter_geometry()
        # Quoted: the id arrives from webhook payloads, and "../" or "?" mustn't reach another route.
        quoted_id = urllib.parse.quote(str(item_id), safe="")
        try:
            resp = self._request(
                "POST",
                f"/MediaPreviewBridge/Trickplay/{quoted_id}",
                params={
                    "width": geometry["width"],
                    "intervalMs": geometry["interval_ms"],
                    "saveWithMedia": str(not self._off_media()).lower(),
                },
            )
            if resp.status_code == 204:
                logger.info(
                    "[{}] Registered trickplay via Media Preview Bridge plugin: item {}",
                    self.name,
                    item_id,
                )
            elif resp.status_code == 404 and plugin_error(resp) is None:
                logger.debug(
                    "Media Preview Bridge plugin not installed on Jellyfin {!r}: "
                    "Jellyfin picks the trickplay up at a library scan or its daily task instead.",
                    self.name,
                )
            else:
                logger.warning(
                    "[{}] Media Preview Bridge didn't register trickplay for item {} (HTTP {}): {}",
                    self.name,
                    item_id,
                    resp.status_code,
                    plugin_error(resp) or (resp.text or "")[:200],
                )
            return resp.status_code < 500
        except NO_ANSWER_ERRORS as exc:
            error = redact_secrets(f"{type(exc).__name__}: {exc}")
            self._remember_no_answer(error[:200])
            logger.warning("[{}] No answer when registering trickplay for item {}: {}", self.name, item_id, error)
            return False
        except Exception as exc:
            logger.warning(
                "[{}] Media Preview Bridge plugin call failed for {}: {}",
                self.name,
                item_id,
                exc,
            )
            return True

    def _trigger_item_refresh(self, item_id: str) -> None:
        """Refresh one item's metadata, falling back to a rate-limited full ``/Library/Refresh``.

        Raises:
            ServerNoAnswerError: Jellyfin gave no HTTP answer, so nothing more is to be sent.
        """
        # Quoted: the id arrives from webhook payloads, and "../" or "?" mustn't reach another route.
        quoted_id = urllib.parse.quote(str(item_id), safe="")
        try:
            response = self._request_unless_silent("POST", f"/Items/{quoted_id}/Refresh")
            response.raise_for_status()
            logger.info(
                "[{}] Triggered item refresh: {}",
                self.name,
                item_id,
            )
            return
        except ServerNoAnswerError:
            raise
        except Exception as exc:
            logger.warning("[{}] Jellyfin per-item refresh failed for {}: {}", self.name, item_id, exc)

        self._maybe_trigger_full_refresh("item refresh failed")

    def refresh_if_file_changed(self, item_id: str, canonical_path: str) -> None:
        """Have Jellyfin finish its own refresh of a changed file before new trickplay is written.

        On its first refresh after a file's modified time moves, Jellyfin deletes the item's trickplay ("File
        changed, pruning extracted data"). Without this, the refresh sent after publishing deleted the tiles just
        written, and the next job made them again. The Media Preview Bridge plugin refreshes the item and waits,
        only when the file changed since Jellyfin last read it. Older plugins answer 404; nothing changes then.

        Args:
            item_id: Jellyfin item id.
            canonical_path: The file's path, for the job log.
        """
        if self._hung():
            return
        quoted_id = urllib.parse.quote(str(item_id), safe="")
        try:
            resp = self._request(
                "POST",
                f"/MediaPreviewBridge/RefreshIfChanged/{quoted_id}",
                timeout=_REFRESH_IF_CHANGED_TIMEOUT_S,
            )
            refreshed = resp.status_code == 200 and bool(resp.json().get("refreshed"))
        except Exception as exc:
            logger.debug("Media Preview Bridge refresh-if-changed failed on {} for {}: {}", self.name, item_id, exc)
            return
        if refreshed:
            logger.info(
                "{} hadn't re-read {} since it changed; it did so before the new preview was saved",
                self.name,
                canonical_path,
            )
        elif resp.status_code != 200:
            logger.debug(
                "Media Preview Bridge refresh-if-changed returned HTTP {} on {} for {}",
                resp.status_code,
                self.name,
                item_id,
            )

    def _uncached_resolve_remote_path_to_item_id(self, remote_path: str) -> str | None:
        """Path → item id with the Media Preview Bridge plugin shortcut.

        Tries the plugin's ``GET /MediaPreviewBridge/ResolvePath`` first.
        That endpoint calls ``ILibraryManager.FindByPath`` internally —
        a single equality lookup against the indexed Path column on
        Jellyfin's BaseItems table (sub-millisecond on libraries of any
        size, and immune to the searchTerm full-text index dropping
        tokens like 4K / HDR / DV / release-group brackets).

        Falls back to the library-scoped ``searchTerm`` + enumeration
        path on the base class when the plugin isn't installed or answers
        with an error. The plugin's "no item at this path" is final for a
        path inside a saved library folder, and a server that gave no answer
        isn't asked again. Caller-side cache wraps both paths so repeat
        queries within the TTL are free.

        ``remote_path`` is one server-side candidate: the base class has already applied ``path_mappings``.

        Raises:
            ServerNoAnswerError: Jellyfin gave no HTTP answer.
        """
        if not remote_path:
            return None
        try:
            response = self._request_unless_silent(
                "GET",
                "/MediaPreviewBridge/ResolvePath",
                params={"path": remote_path},
            )
        except ServerNoAnswerError:
            # The public search would hit the same server and wait out a second timeout.
            raise
        except Exception as exc:
            # Any other exception (HTTPError, JSON decode errors, etc.)
            # is plugin-specific and the base resolver may still find
            # the file via Pass 0/1/2. Fall through.
            logger.debug(
                "[{}] Media Preview Bridge ResolvePath failed for {!r}: {}: falling back to public API",
                self.name,
                remote_path,
                exc,
            )
            return super()._uncached_resolve_remote_path_to_item_id(remote_path)
        if response.status_code == 200:
            try:
                payload = response.json()
                item_id = str(payload.get("itemId") or "")
                if item_id:
                    return item_id
                # Plugin returned 200 but with an empty / missing
                # itemId. Two known shapes: (a) a malformed plugin
                # response, (b) plugin installed but unable to resolve.
                # Either way the caller falls through to the base
                # class (Pass 0/1/2) — log it so a buggy plugin
                # silently re-paying the Pass-0 cost on every webhook
                # is visible.
                logger.debug(
                    "[{}] Media Preview Bridge ResolvePath returned 200 with empty itemId for {!r}: "
                    "falling back to base resolver. Plugin may be misconfigured.",
                    self.name,
                    remote_path,
                )
            except (ValueError, AttributeError) as exc:
                logger.debug(
                    "[{}] Media Preview Bridge ResolvePath returned bad JSON for {!r}: {}",
                    self.name,
                    remote_path,
                    exc,
                )
        elif response.status_code == 404:
            # The plugin's own 404 means no item has this exact path. Under a saved library folder the path is
            # written as Jellyfin writes it, so the search behind it could only match a different file. Elsewhere,
            # and without the plugin, the public search still runs.
            if plugin_error(response) is not None and self._find_owning_library_id(remote_path) is not None:
                return None
        else:
            logger.debug(
                "[{}] Media Preview Bridge ResolvePath returned HTTP {} for {!r}: falling back",
                self.name,
                response.status_code,
                remote_path,
            )
        return super()._uncached_resolve_remote_path_to_item_id(remote_path)

    def parse_webhook(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> WebhookEvent | None:
        """Normalise a jellyfin-plugin-webhook payload to a :class:`WebhookEvent`.

        The plugin's stock ``ItemAdded`` template emits:
        ``{"NotificationType": "ItemAdded", "ItemId": "...", "ItemType": "Episode", ...}``.
        We only act on ``ItemAdded``; anything else returns ``None``.
        """
        if not isinstance(payload, dict):
            return None
        data = payload

        event_type = str(data.get("NotificationType") or "")
        if event_type.lower() != "itemadded":
            return None

        item_id = str(data.get("ItemId") or data.get("Id") or "")
        # The Jellyfin webhook plugin's "Generic Destination" template
        # commonly includes ``{{ItemPath}}`` (or ``ItemPath`` / ``Path``
        # via custom templates). When present, capturing it here lets the
        # dispatcher skip an extra reverse-lookup roundtrip per webhook.
        item_path = str(data.get("ItemPath") or data.get("Path") or data.get("path") or "").strip() or None

        return WebhookEvent(
            event_type=event_type,
            item_id=item_id or None,
            remote_path=item_path,
            raw=data,
        )
