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

import os
import threading
import time
import urllib.parse
from typing import Any

import requests
from loguru import logger

from ..config import resolve_frame_interval, resolve_preview_width
from ..utils import redact_secrets
from ._embyish_health import EmbyishHealthClient, LibraryRead, RecommendedSetting, library_options
from ._readiness import has_no_critical_failure, unread_scheduled_task_section
from .base import (
    NO_ANSWER_ERRORS,
    ServerConfig,
    ServerNoAnswerError,
    ServerType,
    WebhookEvent,
)

# Floor on how often a single Jellyfin server may receive a full
# /Library/Refresh nudge. Without it, a webhook burst (e.g. Sonarr
# importing a season pack) would trigger one full library scan per
# file — pinning the Jellyfin process for minutes. 60s comfortably
# covers the typical Jellyfin scan cadence and keeps the publisher
# retry-loop responsive. Process-wide: server objects are rebuilt per
# job, and a season pack is one job per file. Keyed by server URL; the
# value is when the request that started the window was sent.
_JELLYFIN_FULL_REFRESH_COOLDOWN_S = 60.0
_full_refresh_lock = threading.Lock()
_full_refresh_sent_at: dict[str, float] = {}
_monotonic = time.monotonic
# Jellyfin re-reads the file (ffprobe, metadata providers) inside this call before answering.
_REFRESH_IF_CHANGED_TIMEOUT_S = 120
# No answer is remembered only as long as a ping can take: a hung server then holds a job up at most half the time,
# and one that comes back is seen within seconds.
_UNANSWERED_TTL_S = 10.0
# A server that accepts connections and never answers costs a full timeout per request, on threads all jobs share. After
# this many timed out in a row it isn't asked about files for this long, which is no longer than the shortest wait
# before a retry. Process-wide, as above. Keyed by server URL: (timed out in a row, when the last one did, why).
_HUNG_AFTER_TIMEOUTS = 2
_HUNG_PAUSE_S = 30.0
_timeouts_lock = threading.Lock()
_timeouts: dict[str, tuple[int, float, str]] = {}
_SCAN_EXTRACTION_FLAG = "ExtractTrickplayImagesDuringLibraryScan"
# How Jellyfin finds previews without the Bridge plugin; every Setup Health text about it follows this. Seen on
# Jellyfin 10.11: a scan adopts them only for a new video and only with scan-time extraction on (TrickplayProvider),
# while the daily task runs for every video (TrickplayImagesTask). For a video replaced under the same name, the scan
# first deletes the previews beside it ("File changed, pruning extracted data"), then makes Jellyfin's own.
_NO_PLUGIN_PICKUP = (
    "Without the plugin, a library scan picks up a new video's previews if scan-time extraction is on. "
    "All other previews wait for Jellyfin's daily Generate Trickplay Images task (3 AM by default), and never "
    "appear if that task has no schedule."
)


def _plugin_error(response: requests.Response) -> str | None:
    """The error text the Bridge plugin put in an answer; None when the body isn't the plugin's.

    Its own 404 carries ``{"error": ...}``; a bare 404 means the route doesn't exist (no plugin, or an older one).
    """
    try:
        body = response.json()
    except ValueError:
        return None
    return str(body["error"]) if isinstance(body, dict) and "error" in body else None


def _record_step(result: dict[str, Any], step: str, ok: bool, detail: str = "") -> None:
    """Add one row to the step list the UI shows while a fix runs."""
    result["steps"].append({"step": step, "ok": ok, "detail": detail})


def _claim_full_refresh(key: str) -> float | None:
    """Take the one full refresh ``key`` gets per cooldown window.

    Returns:
        When the claim was taken (what :func:`_release_full_refresh` gives back); None when a refresh was sent (or is
        being sent) in the window.
    """
    now = _monotonic()
    with _full_refresh_lock:
        sent = _full_refresh_sent_at.get(key)
        if sent is not None and now - sent < _JELLYFIN_FULL_REFRESH_COOLDOWN_S:
            return None
        _full_refresh_sent_at[key] = now
        return now


def _release_full_refresh(key: str, claimed_at: float) -> None:
    """Give back a claim whose request failed, so the next caller sends one.

    Only the caller's own: a request that fails after its window has passed must not take a newer request's claim.
    """
    with _full_refresh_lock:
        if _full_refresh_sent_at.get(key) == claimed_at:
            del _full_refresh_sent_at[key]


class JellyfinServer(EmbyishHealthClient):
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

    def __init__(self, config: ServerConfig) -> None:
        super().__init__(config, default_name="Jellyfin")
        # The last definite answer about the Media Preview Bridge plugin; None until the server has given one. Read
        # it through ``plugin_installed``.
        self._media_preview_bridge_installed: bool | None = None
        # When a ping, lookup or refresh last got no usable answer, and why.
        self._no_answer: tuple[float, str] | None = None
        # Jellyfin's off-media trickplay folder relative to the config root
        # (e.g. ``data/trickplay``), reported by the plugin's ``Ping``.
        # ``None`` until probed; the off-media adapter falls back to its
        # built-in default. See :meth:`check_plugin_installed`.
        self._offmedia_trickplay_root: str | None = None

    @property
    def type(self) -> ServerType:
        return ServerType.JELLYFIN

    @property
    def offmedia_trickplay_root(self) -> str | None:
        """Plugin-reported off-media trickplay root, as the plugin sent it.

        Read by :class:`JellyfinTrickplayAdapter` in off-media mode so the
        on-disk location tracks the running server even if a future Jellyfin
        version moves it. Off-media, reading it asks the plugin first, so a
        publish that already knows its item id uses the same folder as any
        other. ``None`` when the plugin gave no answer or named no folder —
        the adapter then uses its built-in ``data/trickplay`` default. It is
        another machine's text: :func:`normalize_trickplay_root` checks it
        before anything is written.
        """
        if self._off_media():
            self.plugin_installed()
        return self._offmedia_trickplay_root

    def _off_media(self) -> bool:
        """Whether this server is configured to publish off the media drive.

        Driven by ``output.save_with_media`` (default ``True`` = today's
        media-adjacent layout). When ``False``, trickplay tiles land in
        Jellyfin's data folder and the recommended library options, plugin
        requirement and readiness checks all flip accordingly.
        """
        return not bool((self._config.output or {}).get("save_with_media", True))

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        key = (self._config.url or "").rstrip("/")
        try:
            response = super()._request(method, path, **kwargs)
        except requests.Timeout as exc:
            with _timeouts_lock:
                count = _timeouts[key][0] if key in _timeouts else 0
                _timeouts[key] = (count + 1, _monotonic(), redact_secrets(f"{type(exc).__name__}: {exc}")[:200])
            raise
        with _timeouts_lock:
            _timeouts.pop(key, None)
        return response

    def _hung(self) -> str | None:
        """Why the server isn't being asked about files just now: its last requests all timed out; else None."""
        last = _timeouts.get((self._config.url or "").rstrip("/"))
        if last is not None and last[0] >= _HUNG_AFTER_TIMEOUTS and _monotonic() - last[1] < _HUNG_PAUSE_S:
            return last[2]
        return None

    def _silent_lately(self) -> str | None:
        """Why no request is worth sending: the server is hung, or the last request got no answer a moment ago."""
        if hung := self._hung():
            return hung
        # Read once: every worker shares this object, and another one may forget the silence at any moment.
        last = self._no_answer
        if last is not None and _monotonic() - last[0] < _UNANSWERED_TTL_S:
            return last[1]
        return None

    def forget_silence(self) -> None:
        self._no_answer = None

    def _request_unless_silent(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """``_request`` for the calls made once per file, so a silent server isn't waited out for each of them.

        Raises:
            ServerNoAnswerError: No HTTP answer, now or a moment ago. In the latter case nothing was sent.
        """
        if silent := self._silent_lately():
            raise ServerNoAnswerError(silent)
        try:
            return self._request(method, path, **kwargs)
        except NO_ANSWER_ERRORS as exc:
            error = redact_secrets(f"{type(exc).__name__}: {exc}")
            self._remember_no_answer(error[:200])
            raise ServerNoAnswerError(error) from exc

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
            elif resp.status_code == 404 and _plugin_error(resp) is None:
                logger.debug(
                    "Media Preview Bridge plugin not installed on Jellyfin {!r}: "
                    "trickplay will be picked up by the next library scan instead.",
                    self.name,
                )
            else:
                logger.warning(
                    "[{}] Media Preview Bridge didn't register trickplay for item {} (HTTP {}): {}",
                    self.name,
                    item_id,
                    resp.status_code,
                    _plugin_error(resp) or (resp.text or "")[:200],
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

    def _maybe_trigger_full_refresh(self, reason: str) -> bool:
        """Last-resort rate-limited full ``/Library/Refresh``.

        Without rate-limiting, a webhook burst (Sonarr season-pack
        import) would trigger one full library scan per file — pins
        Jellyfin for minutes and outpaces what a real scan can cover.
        At most one is sent per server per ``_JELLYFIN_FULL_REFRESH_COOLDOWN_S``,
        across every caller in the process; a request that fails doesn't count.

        Args:
            reason: What failed, for the log.

        Returns:
            True when a full refresh was requested, now or inside the cooldown.
        """
        throttle_key = (self._config.url or "").rstrip("/")
        claimed_at = _claim_full_refresh(throttle_key)
        if claimed_at is None:
            logger.debug(
                "Jellyfin /Library/Refresh suppressed for {!r}: requested less than {:.0f}s ago",
                self.name,
                _JELLYFIN_FULL_REFRESH_COOLDOWN_S,
            )
            return True
        try:
            response = self._request("POST", "/Library/Refresh")
            response.raise_for_status()
            logger.info("[{}] Triggered full library refresh ({})", self.name, reason)
        except Exception as exc:
            _release_full_refresh(throttle_key, claimed_at)
            logger.debug("[{}] Jellyfin /Library/Refresh failed: {}", self.name, exc)
            return False
        return True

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
            if _plugin_error(response) is not None and self._find_owning_library_id(remote_path) is not None:
                return None
        else:
            logger.debug(
                "[{}] Media Preview Bridge ResolvePath returned HTTP {} for {!r}: falling back",
                self.name,
                response.status_code,
                remote_path,
            )
        return super()._uncached_resolve_remote_path_to_item_id(remote_path)

    # ------------------------------------------------------------------
    # Media Preview Bridge plugin — install + status helpers
    # ------------------------------------------------------------------
    #
    # The plugin (jellyfin-plugin/) lets us register externally-published
    # trickplay with Jellyfin's TrickplayInfos store via a single internal
    # API call. With it installed we get instant scrubbing previews + zero
    # ffmpeg burn for items we cover. Without it, our trickplay still
    # works eventually via Jellyfin's daily 3 AM scheduled task — but
    # with the plugin the user-visible delay drops from 24h to 0s.

    PLUGIN_NAME = "Media Preview Bridge"
    # A valid GUID no library item has; the admin-only Markers route answers it with the plugin's own 404.
    _BRIDGE_ACCESS_PROBE_ID = "ffffffffffffffffffffffffffffffff"
    PLUGIN_GUID = "c2cb9bf9-7c5d-4f1a-9a07-2d6f5e5b0001"
    PLUGIN_REPO_URL = "https://mediapreviewgenerator.dev/jellyfin-plugin/manifest.json"
    # The docs site moved here from GitHub Pages' default address, which now 301s to
    # PLUGIN_REPO_URL. Jellyfin follows the redirect, so a repository registered under
    # the old address keeps working; treat it as ours rather than adding a duplicate.
    LEGACY_PLUGIN_REPO_URLS = ("https://stevezau.github.io/media_preview_generator/jellyfin-plugin/manifest.json",)

    def plugin_installed(self) -> bool | None:
        """Whether the Media Preview Bridge plugin is installed; asks once and keeps a definite answer.

        Returns:
            True or False, or None when the server gave no answer to tell by.
        """
        if self._media_preview_bridge_installed is not None:
            return self._media_preview_bridge_installed
        probe = self.check_plugin_installed()
        return None if probe.get("unknown") else bool(probe.get("installed"))

    def looks_up_item_id(self, *, if_unanswered: bool = True) -> bool:
        """Unless the Media Preview Bridge plugin is known to be missing: without it the lookup is slow and registers
        nothing. By default no answer counts as installed, so a preview just written waits to be registered. With
        ``if_unanswered=False`` a server silent a moment ago counts as not to be asked.
        """
        installed = self.plugin_installed()
        if not if_unanswered and self._silent_lately() is not None:
            return False
        return if_unanswered if installed is None else installed

    def check_plugin_installed(self) -> dict[str, Any]:
        """Probe the plugin's anonymous Ping endpoint.

        Returns a dict with:

          * ``installed`` — bool, True when the plugin returns 200 OK.
          * ``version`` — plugin version string when installed, else empty.
          * ``error`` — short description of the failure mode for the UI
            (e.g. ``"timeout"``, ``"404"``, ``"connection refused"``).
          * ``unknown`` — only present, and True, when the server gave no answer to tell by: no HTTP answer, or a
            5xx, which Jellyfin sends on every route while it starts up.

        Tolerant to all transport failures — connection-test code paths
        call this and the user shouldn't see a stack trace just because
        the plugin isn't installed yet.
        """
        if silent := self._silent_lately():
            return self._unknown_plugin(silent)
        body, error = self._ping_bridge()
        if body is None:
            return self._remember_no_answer(error)
        installed = bool(body.get("ok"))
        self._media_preview_bridge_installed = installed
        if not error:
            # The off-media trickplay root the plugin reports (10.11.0.3+). Older plugins omit it → stays None and
            # the adapter uses its built-in default.
            # Kept as sent: the publisher checks it before writing, and refuses a folder outside the config folder
            # instead of writing somewhere Jellyfin never looks.
            self._offmedia_trickplay_root = str(body.get("trickplayRoot") or "").strip() or None
        return {"installed": installed, "version": str(body.get("version") or ""), "error": error}

    def _remember_no_answer(self, error: str) -> dict[str, Any]:
        self._no_answer = (_monotonic(), error)
        return self._unknown_plugin(error)

    @staticmethod
    def _unknown_plugin(error: str) -> dict[str, Any]:
        return {"installed": False, "version": "", "error": error, "unknown": True}

    # Ids reach these routes from webhook hints and API callers: quoted, so "../" or "?" can't reach another route.
    @staticmethod
    def _bridge_markers_path(item_id: str) -> str:
        return f"/MediaPreviewBridge/Markers/{urllib.parse.quote(str(item_id), safe='')}"

    @staticmethod
    def _media_segments_path(item_id: str) -> str:
        return f"/MediaSegments/{urllib.parse.quote(str(item_id), safe='')}"

    def get_bridge_marker_state(self, item_id: str) -> dict[str, Any] | None:
        """What the Bridge plugin stores for an item, served or not.

        Args:
            item_id: Jellyfin item id.

        Returns:
            ``{"segments": [{"type", "startTicks", "endTicks"}], "fileSize": int | None, "stale": bool}``.
            ``stale`` means the stored size differs from the file on disk, so the plugin serves nothing. A plugin
            without a markers endpoint (or no plugin) gives an empty state, since it can't have stored anything.
            None when the answer is unknown (item not found, error, unreadable body).
        """
        empty: dict[str, Any] = {"segments": [], "fileSize": None, "stale": False}
        try:
            resp = self._request("GET", self._bridge_markers_path(item_id))
            if resp.status_code == 404:
                return empty if _plugin_error(resp) is None else None
            if resp.status_code != 200:
                return None
            body = resp.json()
        except (requests.RequestException, ValueError) as exc:
            logger.debug("Bridge markers read failed on {} for {}: {}", self.name, item_id, type(exc).__name__)
            return None
        segments = body.get("segments") if isinstance(body, dict) else None
        if not isinstance(segments, list):
            return None
        file_size = body.get("fileSize")
        return {
            "segments": [s for s in segments if isinstance(s, dict)],
            "fileSize": file_size if isinstance(file_size, int) and not isinstance(file_size, bool) else None,
            "stale": body.get("stale") is True,
        }

    def get_bridge_markers(self, item_id: str) -> list[dict[str, Any]] | None:
        """Segments the Bridge plugin stores for an item (served or not); see :meth:`get_bridge_marker_state`.

        Args:
            item_id: Jellyfin item id.

        Returns:
            ``[{"type", "startTicks", "endTicks"}]``, or None when unknown.
        """
        state = self.get_bridge_marker_state(item_id)
        return None if state is None else state["segments"]

    def put_bridge_markers(
        self, item_id: str, segments: list[dict[str, Any]], file_size: int | None = None
    ) -> requests.Response:
        """Replace the Bridge plugin's markers for an item; it publishes them as media segments straight away.

        Args:
            item_id: Jellyfin item id.
            segments: ``[{"type", "startTicks", "endTicks"}]``.
            file_size: Bytes of the file the markers were detected on; the plugin stops serving them when the
                file on disk has a different size (replaced). Omitted from the body when None.

        Returns:
            The raw response (the caller maps status codes).

        Raises:
            requests.RequestException: Transport failure.
        """
        body: dict[str, Any] = {"segments": segments}
        if file_size is not None:
            body["fileSize"] = file_size
        return self._request("POST", self._bridge_markers_path(item_id), json_body=body)

    def delete_bridge_markers(self, item_id: str) -> requests.Response:
        """Remove the Bridge plugin's markers for an item (other providers' segments stay).

        Args:
            item_id: Jellyfin item id.

        Returns:
            The raw response (the caller maps status codes).

        Raises:
            requests.RequestException: Transport failure.
        """
        return self._request("DELETE", self._bridge_markers_path(item_id))

    def item_missing(self, item_id: str) -> bool | None:
        """Whether Jellyfin says it has no item with this id (see :meth:`EmbyApiClient.item_missing`).

        With an API key the lookup is ``/Items?Ids=``, and Jellyfin 12 leaves alternate versions out of every item
        query (another item owns them), so an empty answer is asked again by id: ``/MediaSegments/{id}`` finds any
        item and answers 404 only when there is none.

        Args:
            item_id: Jellyfin item id.

        Returns:
            True when Jellyfin answers that the item doesn't exist, False when it has it, None when it couldn't be
            asked (a timeout, an error answer).
        """
        missing = super().item_missing(item_id)
        if missing is not True or self._user_id():
            return missing
        try:
            resp = self._request("GET", self._media_segments_path(item_id))
        except requests.RequestException as exc:
            logger.debug("Jellyfin item lookup by id failed on {} for {}: {}", self.name, item_id, type(exc).__name__)
            return None
        if resp.status_code == 404:
            return True
        return False if resp.status_code == 200 else None

    def get_media_segments(self, item_id: str, *, raise_no_answer: bool = False) -> list[dict[str, Any]] | None:
        """Segments Jellyfin serves for an item, from every registered provider.

        Args:
            item_id: Jellyfin item id.
            raise_no_answer: Raise instead of returning None when Jellyfin gave no HTTP answer.

        Returns:
            Core ``/MediaSegments`` ``Items`` (``Type``, ``StartTicks``, ``EndTicks``, ...), or None on any error.

        Raises:
            requests.RequestException: With ``raise_no_answer``: one of ``NO_ANSWER_ERRORS``.
        """
        try:
            resp = self._request("GET", self._media_segments_path(item_id))
            if resp.status_code != 200:
                return None
            body = resp.json()
        except (requests.RequestException, ValueError) as exc:
            if raise_no_answer and isinstance(exc, NO_ANSWER_ERRORS):
                raise
            logger.debug("Media segments read failed on {} for {}: {}", self.name, item_id, type(exc).__name__)
            return None
        items = body.get("Items") if isinstance(body, dict) else None
        if not isinstance(items, list):
            return None
        return [i for i in items if isinstance(i, dict)]

    def install_plugin(self) -> dict[str, Any]:
        """One-click install: register repo, install package, restart Jellyfin.

        Steps, all best-effort with structured errors so the UI can
        surface progress:

        1. ``GET /Repositories`` — read existing repo list.
        2. ``POST /Repositories`` — append our plugin's manifest URL if
           it's not already there.
        3. ``POST /Packages/Installed/{name}?assemblyGuid=…&repositoryUrl=…``
           — queue the install (Jellyfin downloads the DLL on the next
           sweep, typically <30s).
        4. ``POST /System/Restart`` — Jellyfin loads new plugins on
           startup, so a restart is required for the install to take
           effect.

        Caller is responsible for polling :meth:`check_plugin_installed`
        after this returns to know when the restart finished + the
        plugin is live (Jellyfin restarts asynchronously; takes ~10–30s
        on a typical install).
        """
        result: dict[str, Any] = {"steps": [], "ok": False, "error": ""}

        # 1. Read existing repos.
        try:
            response = self._request("GET", "/Repositories")
            response.raise_for_status()
            repos = response.json() or []
        except Exception as exc:
            result["error"] = f"could not read repositories: {redact_secrets(str(exc))}"
            _record_step(result, "read_repositories", False, redact_secrets(str(exc)))
            return result
        if not isinstance(repos, list):
            result["error"] = f"unexpected /Repositories shape: {type(repos).__name__}"
            _record_step(result, "read_repositories", False, result["error"])
            return result
        _record_step(result, "read_repositories", True, f"{len(repos)} existing")

        # 2. Append our repo if missing, under the current address. The install below
        # must name the repository that's actually registered.
        # Prefer the current URL when a server somehow has both, so the result never depends on list order.
        registered = {r.get("Url") for r in repos if isinstance(r, dict)}
        registered_url = next(
            (url for url in (self.PLUGIN_REPO_URL, *self.LEGACY_PLUGIN_REPO_URLS) if url in registered),
            None,
        )
        if registered_url is None:
            registered_url = self.PLUGIN_REPO_URL
            new_repos = list(repos)
            new_repos.append(
                {
                    "Name": self.PLUGIN_NAME,
                    "Url": self.PLUGIN_REPO_URL,
                    "Enabled": True,
                }
            )
            try:
                self._request("POST", "/Repositories", json_body=new_repos).raise_for_status()
                _record_step(result, "add_repository", True, "appended")
            except Exception as exc:
                result["error"] = f"could not add repository: {redact_secrets(str(exc))}"
                _record_step(result, "add_repository", False, redact_secrets(str(exc)))
                return result
        else:
            _record_step(result, "add_repository", True, f"already present ({registered_url})")

        # 3. Trigger install. Jellyfin downloads asynchronously — POST
        # only queues the job. The package name in the URL must match
        # the manifest's ``name`` field exactly.
        try:
            self._request(
                "POST",
                f"/Packages/Installed/{urllib.parse.quote(self.PLUGIN_NAME)}",
                params={
                    "assemblyGuid": self.PLUGIN_GUID,
                    "repositoryUrl": registered_url,
                },
            ).raise_for_status()
            _record_step(result, "queue_install", True, "queued")
        except Exception as exc:
            result["error"] = f"could not queue install: {redact_secrets(str(exc))}"
            _record_step(result, "queue_install", False, redact_secrets(str(exc)))
            return result

        # 4. Restart so the new plugin loads. Jellyfin's restart endpoint
        # responds 204 immediately and starts the shutdown asynchronously.
        try:
            self._request("POST", "/System/Restart").raise_for_status()
            _record_step(result, "restart", True, "restart requested: wait ~30s then poll plugin status")
        except Exception as exc:
            # Restart is the only step that fails benignly — plugin is
            # downloaded, just won't load until next manual restart.
            _record_step(result, "restart", False, redact_secrets(str(exc)))
            result["error"] = f"plugin queued but restart failed: {redact_secrets(str(exc))}"
            result["ok"] = True  # install succeeded even if restart didn't
            # Cache is intentionally NOT flipped here — the plugin isn't
            # live until the restart completes. The caller polls
            # check_plugin_installed() post-restart which will refresh it.
            return result

        result["ok"] = True
        # Same reasoning: caller polls check_plugin_installed() after the
        # restart finishes. Leaving the cache at its prior value avoids a
        # window where the dispatcher thinks the plugin is live but the
        # server is mid-restart and returning 503.
        return result

    def uninstall_plugin(self) -> dict[str, Any]:
        """Reverse of :meth:`install_plugin`: delete the plugin, restart Jellyfin.

        Used by the "Uninstall plugin" row on the Previews readiness
        card. Published tiles stay on disk; later ones are picked up by a
        library scan or the daily task, so no data is lost.

        Steps, all best-effort with structured errors so the UI can
        surface progress:

        1. ``DELETE /Plugins/{PLUGIN_GUID}`` — remove the installed
           plugin by its assembly GUID. **404 is treated as success** —
           "already not installed" is the desired end state.
           (``/Packages/{guid}`` is the wrong endpoint — Jellyfin
           returns 405 Method Not Allowed; ``/Packages`` is the
           install-catalogue API.)
        2. ``POST /System/Restart`` — Jellyfin unloads plugins on
           startup, so a restart is required for the uninstall to take
           effect visibly.

        Repo URL is deliberately LEFT in place. Users may want to
        re-install later without re-adding the manifest, and leaving
        the repo entry does nothing harmful on its own (Jellyfin only
        downloads plugins when explicitly asked).

        Caller should poll :meth:`check_plugin_installed` after this
        returns to know when the restart finished (Jellyfin restarts
        asynchronously; takes ~10–30s on a typical install).
        """
        result: dict[str, Any] = {"steps": [], "ok": False, "error": ""}

        try:
            response = self._request("DELETE", f"/Plugins/{self.PLUGIN_GUID}")
        except Exception as exc:
            result["error"] = f"could not send uninstall request: {redact_secrets(str(exc))}"
            _record_step(result, "uninstall_package", False, redact_secrets(str(exc)))
            return result

        if response.status_code in (200, 204):
            _record_step(result, "uninstall_package", True, "removed")
        elif response.status_code == 404:
            # Already gone — this is the desired end state, treat as success.
            _record_step(result, "uninstall_package", True, "already not installed")
        else:
            detail = f"HTTP {response.status_code}"
            body = redact_secrets(response.text or "")[:200]
            if body:
                detail = f"{detail}: {body}"
            result["error"] = f"uninstall failed: {detail}"
            _record_step(result, "uninstall_package", False, detail)
            return result

        try:
            self._request("POST", "/System/Restart").raise_for_status()
            _record_step(result, "restart", True, "restart requested: wait ~30s then poll plugin status")
        except Exception as exc:
            # Restart is the only step that fails benignly — plugin is
            # removed, just won't unload until next manual restart.
            _record_step(result, "restart", False, redact_secrets(str(exc)))
            result["error"] = f"plugin removed but restart failed: {redact_secrets(str(exc))}"
            result["ok"] = True  # uninstall succeeded even if restart didn't
            return result

        result["ok"] = True
        # Caller polls check_plugin_installed() after the restart
        # finishes — same pattern as install_plugin.
        return result

    # ------------------------------------------------------------------
    # Per-library settings health check
    # ------------------------------------------------------------------
    #
    # Surface every Jellyfin library option that affects whether our
    # published trickplay actually shows up + whether new files get
    # auto-discovered. The Edit-Server modal renders these as a
    # checklist with a single "Fix all" button — users shouldn't need
    # to memorise four flag names spread across two Jellyfin admin
    # pages, especially when getting any one wrong silently breaks
    # the pipeline.

    def _recommended_settings(self) -> tuple[RecommendedSetting, ...]:
        """Settings + rationale, parameterised by plugin presence.

        ``ExtractTrickplayImagesDuringLibraryScan`` is the only flag
        whose recommendation depends on plugin state:

        * Plugin installed (Mode A) — recommend ``False``. The plugin
          activates our tiles instantly via ``SaveTrickplayInfo``;
          Jellyfin's scan-time extraction is wasted CPU.
        * Plugin absent (Mode B) — recommend ``True``. Without the
          plugin we rely on ``/Library/Media/Updated`` triggering
          ``TrickplayProvider`` for adoption, and that path is gated
          by this flag (``TrickplayProvider.cs`` L94-108).

        All other flags are identical in both modes. Order matters —
        the UI renders them top-to-bottom and critical issues should
        land first.
        """
        plugin = self.plugin_installed()
        plugin_installed = bool(plugin)
        scan_ext_recommended = not plugin_installed
        scan_ext_severity = "recommended" if plugin_installed else "critical"
        scan_ext_rationale = (
            "With the Media Preview Bridge plugin installed, this app registers "
            "previews right away and Jellyfin making its own during scans is wasted "
            "CPU. Turn it off."
            if plugin_installed
            else "Without the plugin, Jellyfin needs this on for a library scan to pick up "
            "a new video's previews. With it off, they wait for Jellyfin's daily "
            "3 AM task. Turn it on."
        )

        # Off-media flips SaveTrickplayWithMedia: the app writes into
        # Jellyfin's data folder (<config>/data/trickplay/...) instead of
        # beside the media, so Jellyfin must be told to read from there.
        off_media = self._off_media()
        if off_media:
            save_with_media_label = "Store trickplay in Jellyfin's data folder (off the media drive)"
            save_with_media_rationale = (
                "This server saves previews in Jellyfin's data folder "
                "('<config>/data/trickplay/'). Jellyfin has to be set to read from there instead "
                "of next to the media file, so this setting must be off."
            )
        else:
            save_with_media_label = "Look for trickplay next to the media file"
            save_with_media_rationale = (
                "Makes Jellyfin look in '<media>.trickplay/', where this app saves previews, "
                "instead of '<config>/data/trickplay/'."
            )

        settings = (
            RecommendedSetting(
                "EnableTrickplayImageExtraction",
                "Trickplay enabled in Jellyfin",
                True,
                "critical",
                "Without this, Jellyfin ignores this app's previews and deletes them on the next "
                "library refresh. Keep it on.",
            ),
            RecommendedSetting(
                "SaveTrickplayWithMedia",
                save_with_media_label,
                not off_media,
                "critical",
                save_with_media_rationale,
            ),
            RecommendedSetting(
                _SCAN_EXTRACTION_FLAG,
                "Jellyfin scan-time extraction",
                scan_ext_recommended,
                scan_ext_severity,
                scan_ext_rationale,
            ),
            RecommendedSetting(
                "EnableRealtimeMonitor",
                "Auto-detect new files (real-time monitoring)",
                True,
                "recommended",
                "Without this, new files from Sonarr or Radarr are only noticed at Jellyfin's next scan, "
                'so they stay "not in library yet" longer.',
            ),
        )
        # Which value is right depends on the plugin, so there is no advice while nobody can say whether it is there.
        return tuple(s for s in settings if plugin is not None or s.flag != _SCAN_EXTRACTION_FLAG)

    def apply_recommended_settings(self, flags: list[str] | None = None) -> dict[str, str]:
        """``EmbyishHealthClient.apply_recommended_settings``, refused while the plugin's state is unknown.

        Returns:
            As the base method; a single ``"_global"`` entry and no change when scan-time extraction is asked for and
            the server didn't say whether the plugin is installed.
        """
        if (flags is None or _SCAN_EXTRACTION_FLAG in flags) and self.plugin_installed() is None:
            return {
                "_global": (
                    "Couldn't tell whether the Media Preview Bridge plugin is installed: Jellyfin didn't answer. "
                    "Nothing was changed. Try again when Jellyfin is running."
                )
            }
        return super().apply_recommended_settings(flags)

    # ------------------------------------------------------------------
    # UX metadata for per-check toggles + tooltips
    # ------------------------------------------------------------------
    #
    # The Previews readiness card's per-row ⓘ tooltips + docs anchors
    # + enable/disable confirm dialogs are all driven by this table.
    # Keeping the metadata next to the flag definition means the API
    # payload, the tooltip, the doc anchor and the destructive-confirm
    # blob can never drift apart.

    # Confirm dialogs are rendered by the page verbatim: phrase and body come from the server.
    _CONFIRM_UNINSTALL_PLUGIN: dict[str, str] = {
        "kind": "button",
        "phrase": "",
        "body": (
            "Removes the Media Preview Bridge plugin and restarts Jellyfin (about 30 seconds). "
            "New previews then wait for Jellyfin's next library scan or the 3 AM daily task "
            "before they appear in the player. Existing previews stay on disk, and you can "
            "install the plugin again at any time."
        ),
    }

    # Keys: see ``EmbyishHealthClient._FLAG_METADATA``. A key ending in ``_with_plugin``, ``_no_plugin`` or
    # ``_off_media`` stands in for the plain one where the text depends on the server's state (``_flag_texts``).
    _FLAG_METADATA: dict[str, dict[str, Any]] = {
        "EnableTrickplayImageExtraction": {
            "check_id": "enable_trickplay",
            "tooltip": "Jellyfin's master trickplay switch",
            "explanation": (
                "<p>Jellyfin's main trickplay switch. When it is on, Jellyfin shows the previews this app "
                "saves in <code>&lt;media&gt;.trickplay/</code> in its web and mobile players.</p>"
                "<p>Keep it on. When it is off, Jellyfin ignores those previews and deletes the "
                "<code>.trickplay/</code> folders on the next library refresh or Refresh Metadata. Turning "
                "it back on doesn't restore them, so you have to generate the previews again.</p>"
            ),
            "enable_body": (
                "Turns on Jellyfin's main trickplay switch. Jellyfin shows this app's previews and "
                "no longer deletes them on its next refresh."
            ),
            "disable_body": (
                "Jellyfin will delete the .trickplay/ folders on its next library refresh. All "
                "previews this app made are removed, and you have to generate them again. "
                "Type the phrase below to confirm."
            ),
            "disable_kind": "type",
            "disable_phrase": "disable trickplay",
        },
        "SaveTrickplayWithMedia": {
            "check_id": "save_trickplay_with_media",
            "tooltip": "Look for trickplay next to the media file",
            "explanation": (
                "<p>Where Jellyfin looks for previews. On means next to the video file, in "
                "<code>&lt;media&gt;.trickplay/</code>, which is where this app saves them. Off means in "
                "Jellyfin's config folder, <code>&lt;config&gt;/data/trickplay/</code>.</p>"
                "<p>Keep it on unless this server saves previews in Jellyfin's data folder. When it is "
                "off, Jellyfin can't find the previews this app saved next to your videos. They stay on "
                "disk and show again when you turn it back on.</p>"
            ),
            "enable_body": (
                "Jellyfin will look for previews next to each media file, where this app saves them, so "
                "they show again."
            ),
            "disable_body": (
                "Jellyfin will stop looking for previews next to your media files. The previews stay "
                "on disk but Jellyfin can't see them until you turn this back on."
            ),
            "tooltip_off_media": "Where Jellyfin looks for trickplay",
            "explanation_off_media": (
                "<p>Where Jellyfin looks for previews. Off means in Jellyfin's data folder, "
                "<code>&lt;config&gt;/data/trickplay/</code>, which is where this app saves them for this server. "
                "On means next to the video file.</p>"
                "<p>Keep it off. When it is on, Jellyfin can't find the previews this app saved in its data "
                "folder. They stay on disk and show again when you turn it off.</p>"
            ),
            "enable_body_off_media": (
                "Jellyfin will look for previews next to each media file. This app saves this server's previews "
                "in Jellyfin's data folder, so Jellyfin can't see them until you turn this off again."
            ),
            "disable_body_off_media": (
                "Jellyfin will look for previews in its data folder, where this app saves them for this server, "
                "so they show again."
            ),
        },
        "ExtractTrickplayImagesDuringLibraryScan": {
            "check_id": "scan_extraction",
            "tooltip": "Jellyfin scan-time trickplay generation",
            # The recommendation flips with plugin state — explanation text
            # covers BOTH modes so the popover is informative in either state.
            "explanation": (
                "<p>Whether Jellyfin runs its own trickplay generation during library scans. When it "
                "finds previews next to a video, it adds them to its database without running FFmpeg.</p>"
                "<ul>"
                "<li>With the Media Preview Bridge plugin installed, turn it off. The plugin registers this "
                "app's previews right away, so Jellyfin's own pass is wasted CPU.</li>"
                "<li>Without the plugin, turn it on. Otherwise Jellyfin only picks up new previews when its "
                "3 AM daily task runs.</li>"
                "</ul>"
                "<p>The wrong choice costs CPU during scans or delays previews. It never deletes "
                "anything.</p>"
            ),
            "enable_body": (
                "Jellyfin will run its own trickplay generation during library scans. Without the "
                "Media Preview Bridge plugin this is how Jellyfin picks up this app's previews, so keep "
                "it on. With the plugin installed it duplicates work and wastes CPU."
            ),
            "disable_body_no_plugin": (
                "Without the Media Preview Bridge plugin and without this setting, Jellyfin only picks "
                "up this app's previews at 3 AM, when its daily task runs. New files have no preview "
                "until then. Nothing is deleted."
            ),
            "disable_body_with_plugin": (
                "With the plugin installed, Jellyfin's own pass is wasted CPU. Turning it off stops "
                "that, and the plugin still registers previews right away."
            ),
        },
        "EnableRealtimeMonitor": {
            "check_id": "realtime_monitor",
            "tooltip": "Auto-detect new files (real-time monitoring)",
            "explanation": (
                "<p>Jellyfin watches the library's folders and picks up new, moved and renamed files "
                "right away instead of waiting for the next scheduled scan.</p>"
                "<p>Turn it on. A file imported by Sonarr or Radarr then shows up in Jellyfin within "
                "seconds and this app can make its preview right after. With it off, both wait for the "
                "next scan.</p>"
            ),
            "enable_body": (
                "Jellyfin will watch the library folders and detect new files right away, so previews "
                "start sooner after a Sonarr or Radarr import."
            ),
            "disable_body": (
                "Jellyfin will stop watching for new files. Files imported by Sonarr or Radarr won't "
                "show up in Jellyfin, or get previews, until a manual scan runs. You can turn it back on."
            ),
        },
    }

    @classmethod
    def destructive_confirm_phrase(cls, flag: str, value: Any) -> str | None:
        """Return the typed-phrase required to set ``flag`` to ``value``, or None.

        The ``/health-check/apply`` route asks this to enforce the dialog's guardrail server-side: a request that
        skips the page still has to carry the phrase. ``_FLAG_METADATA`` marks the changes that delete data with
        ``disable_kind`` "type"; the dialog shows the same phrase.
        """
        meta = cls._FLAG_METADATA.get(flag, {})
        if value is False and meta.get("disable_kind") == "type":
            return meta["disable_phrase"]
        return None

    def _flag_texts(self, flag: str) -> dict[str, Any]:
        """The texts that fit this server: scan extraction depends on the plugin, the location on off-media."""
        texts = super()._flag_texts(flag)
        if flag == _SCAN_EXTRACTION_FLAG:
            plugin = "with_plugin" if self.plugin_installed() else "no_plugin"
            return {**texts, "disable_body": texts[f"disable_body_{plugin}"]}
        if flag == "SaveTrickplayWithMedia" and self._off_media():
            return {**texts, **{k.removesuffix("_off_media"): v for k, v in texts.items() if k.endswith("_off_media")}}
        return texts

    # ------------------------------------------------------------------
    # Unified "Previews readiness" probe + auto-fix
    # ------------------------------------------------------------------

    def _adapter_geometry(self) -> dict[str, int]:
        """The trickplay geometry the adapter writes for this server.

        Width and interval come from the server's ``output`` settings, the tile grid from the adapter.
        """
        # Imported here: output.base imports servers.base, and the servers package imports this module.
        from ..output.jellyfin_trickplay import TILE_H, TILE_W

        output = self._config.output or {}
        return {
            "width": resolve_preview_width(output),
            "tile_w": TILE_W,
            "tile_h": TILE_H,
            "interval_ms": resolve_frame_interval() * 1000,
        }

    def fetch_trickplay_options(self) -> dict[str, Any] | None:
        """Return the server-wide ``TrickplayOptions`` sub-dict.

        Jellyfin 10.11 stores trickplay options as a NESTED property
        inside ``/System/Configuration`` (``.TrickplayOptions``) —
        there's no sub-path for it. Probed live against Jellyfin
        10.11.8: ``GET /System/Configuration/trickplay`` returns 404,
        ``GET /System/Configuration`` returns the whole config dict
        with ``TrickplayOptions`` as one field.

        Returns ``None`` when the endpoint fails (older Jellyfin,
        permission denied, server unreachable). Callers should treat
        ``None`` as "can't probe, render the row as unknown" rather
        than as a correctness claim.
        """
        try:
            response = self._request("GET", "/System/Configuration")
            response.raise_for_status()
            data = response.json()
        except Exception as exc:
            logger.debug(
                "Could not fetch /System/Configuration on {!r}: {}",
                self.name,
                exc,
            )
            return None
        if not isinstance(data, dict):
            return None
        tp = data.get("TrickplayOptions")
        return tp if isinstance(tp, dict) else None

    def sync_trickplay_options(self) -> dict[str, Any]:
        """Ensure server-wide TrickplayOptions matches our adapter's geometry.

        Jellyfin's adoption code
        (``TrickplayManager.RefreshTrickplayDataInternal``)
        synthesises the ``TrickplayInfo`` DB row from server-wide
        ``TrickplayOptions`` verbatim — not measured from tiles. A
        mismatch (e.g. server ``TileWidth=8`` vs our adapter's 10)
        silently breaks client rendering: adoption "succeeds" but the
        scrubber pulls the wrong pixel range per tile.

        Fetch-merge-POST pattern. ``/System/Configuration`` is a
        wholesale replace (verified — Jellyfin stores the full config
        dict and replaces it atomically). We:

        1. GET the complete ``/System/Configuration`` dict.
        2. Rewrite ONLY ``TrickplayOptions.TileWidth``, ``TileHeight``, ``Interval``.
        3. Extend ``WidthResolutions`` to include our adapter's width
           (never replace — a user wanting additional widths keeps them).
        4. POST the complete mutated dict back.

        Returns ``{"ok": bool, "error": str, "before": {...}, "after": {...}}``
        so the UI can show what changed. ``before`` / ``after`` are the
        ``TrickplayOptions`` sub-dicts, not the whole config.
        """
        geometry = self._adapter_geometry()
        try:
            response = self._request("GET", "/System/Configuration")
            response.raise_for_status()
            full_config = response.json()
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Could not read /System/Configuration: {redact_secrets(str(exc))}",
                "before": None,
                "after": None,
            }
        if not isinstance(full_config, dict):
            return {
                "ok": False,
                "error": "Unexpected /System/Configuration response shape",
                "before": None,
                "after": None,
            }

        before_tp = full_config.get("TrickplayOptions")
        if not isinstance(before_tp, dict):
            return {
                "ok": False,
                "error": "Server config has no TrickplayOptions block",
                "before": None,
                "after": None,
            }

        after_tp = dict(before_tp)
        after_tp["TileWidth"] = geometry["tile_w"]
        after_tp["TileHeight"] = geometry["tile_h"]
        after_tp["Interval"] = geometry["interval_ms"]

        existing_widths = list(after_tp.get("WidthResolutions") or [])
        if geometry["width"] not in existing_widths:
            # Jellyfin renders resolutions in the order stored — keep
            # ours first so the default player width matches our tiles.
            existing_widths.insert(0, geometry["width"])
        after_tp["WidthResolutions"] = existing_widths

        mutated_config = dict(full_config)
        mutated_config["TrickplayOptions"] = after_tp

        try:
            update = self._request("POST", "/System/Configuration", json_body=mutated_config)
            update.raise_for_status()
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(str(exc)), "before": before_tp, "after": after_tp}
        return {"ok": True, "error": "", "before": before_tp, "after": after_tp}

    def _check_trickplay_options(self) -> dict[str, Any]:
        """Compare server-wide ``TrickplayOptions`` with our adapter geometry."""
        ours = self._adapter_geometry()
        server = self.fetch_trickplay_options()
        if server is None:
            return {
                "ok": False,
                "server": None,
                "ours": ours,
                "reason": "Could not read server TrickplayOptions",
            }
        mismatches: list[str] = []
        if int(server.get("TileWidth") or 0) != ours["tile_w"]:
            mismatches.append(f"TileWidth={server.get('TileWidth')!r} (this app uses {ours['tile_w']})")
        if int(server.get("TileHeight") or 0) != ours["tile_h"]:
            mismatches.append(f"TileHeight={server.get('TileHeight')!r} (this app uses {ours['tile_h']})")
        if int(server.get("Interval") or 0) != ours["interval_ms"]:
            mismatches.append(f"Interval={server.get('Interval')!r}ms (this app uses {ours['interval_ms']}ms)")
        widths = [int(w) for w in (server.get("WidthResolutions") or [])]
        if ours["width"] not in widths:
            mismatches.append(f"WidthResolutions missing {ours['width']} (has {widths})")
        return {
            "ok": not mismatches,
            "server": server,
            "ours": ours,
            "reason": "; ".join(mismatches) if mismatches else "",
        }

    def _parse_version_tuple(self, version: str) -> tuple[int, ...]:
        """Parse ``"10.11.2"`` → ``(10, 11, 2)``; defensive against garbage."""
        parts: list[int] = []
        for raw in str(version).split("."):
            try:
                parts.append(int(raw.split("-")[0].split("+")[0]))
            except (ValueError, TypeError):
                break
            if len(parts) >= 3:
                break
        return tuple(parts)

    def _check_min_version(self, version_value: str) -> tuple[bool, str]:
        """Whether ``version_value`` supports ``SaveTrickplayWithMedia`` (10.10+); ``(ok, reason)``."""
        parsed = self._parse_version_tuple(version_value)
        if parsed and parsed < (10, 10):
            return False, (
                f"Jellyfin {version_value} is older than 10.10 and can't read previews saved next to your "
                "videos. Update Jellyfin to 10.10 or newer."
            )
        return True, ""

    def previews_readiness(self) -> dict[str, Any]:
        """Unified readiness payload for the Previews readiness card.

        Probes the connection, version, plugin, config folder (off-media),
        library flags, server-wide TrickplayOptions and daily task, and
        emits them as ``sections`` the frontend renders in order. Each
        check carries explicit enable/disable ``actions`` blobs so the
        UI toggles are data-driven.

        Returns the envelope documented on
        :meth:`MediaServer.previews_readiness`. Key sections Jellyfin
        emits: ``connection`` (implicit — via version probe), ``version``,
        ``plugin``, ``library_settings``, ``server_options``,
        ``vendor_extraction``. (Path mappings are a Plex-only concept —
        Jellyfin's webhook plugin reports paths the way Jellyfin sees
        them, so no mapping section is emitted here.)

        Intro & Credits adds no second plugin section: with the feature
        on, the plugin is required, so the existing ``plugin_installed``
        row escalates to critical and a ``markers_plugin_outdated`` row
        joins it when the installed build can't take markers. With the
        feature off, one ``markers`` row says so.
        """
        # Probe plugin first — all downstream checks depend on its state.
        plugin = self.check_plugin_installed()
        plugin_installed = bool(plugin.get("installed"))
        # None when the server gave no answer: nothing is then advised about what depends on the plugin.
        plugin_answer = None if plugin.get("unknown") else plugin_installed
        # Fetch library options up-front so the plugin section can decide
        # whether plugin absence is a real break (any library in Mode A —
        # ``ExtractTrickplayImagesDuringLibraryScan = false`` — requires
        # the plugin to adopt our tiles; without it, scrubbing previews
        # never render). The library sections below reuse the same read.
        libraries = self._read_libraries()
        mode_a_library_names = self._mode_a_library_names(libraries)
        # Off-media mode requires the plugin unconditionally: the app writes
        # tiles into Jellyfin's data folder and the plugin is the only thing
        # that registers them there with the correct ThumbnailCount.
        off_media = self._off_media()
        # Intro & Credits needs the plugin too, and unconditionally: it is the only route markers have into
        # Jellyfin. So the switch being on makes this same row required, instead of adding a second plugin row
        # the install controls wouldn't key on Built from the facts the Intro & Credits
        # tab already asked for, never a second probe.
        from ..markers import readiness as markers_readiness

        marker_facts = markers_readiness.marker_facts(self, self._config)
        markers_on = marker_facts.on
        plugin_required = bool(mode_a_library_names) or off_media or markers_on

        sections = self._connection_version_sections()
        sections.extend(
            self._plugin_sections(
                plugin,
                plugin_installed,
                plugin_required,
                mode_a_library_names,
                off_media,
                marker_facts,
                libraries_unread=libraries.error is not None,
            )
        )

        if off_media:
            sections.append(self._config_folder_section())

        sections.append(self._library_settings_section(libraries))
        sections.append(self._server_options_section())
        sections.append(self._vendor_extraction_section(plugin_answer, libraries))

        scheduled_section = self._scheduled_trickplay_section(plugin_installed)
        if scheduled_section is not None:
            sections.append(scheduled_section)

        return {
            "vendor": "jellyfin",
            "overall_ok": has_no_critical_failure(sections),
            "sections": sections,
        }

    def _mode_a_library_names(self, libraries: LibraryRead) -> list[str]:
        """Names of the video libraries with scan-time trickplay extraction off (Mode A), in library order."""
        return [
            str(raw.get("Name") or "").strip() or "library"
            for _lib_id, raw in libraries.folders
            if library_options(raw).get("ExtractTrickplayImagesDuringLibraryScan") is False
        ]

    def _connection_version_sections(self) -> list[dict[str, Any]]:
        """Build the ``connection`` and ``version`` sections."""
        version_value, connection_reason = self._probe_system_version()
        version_ok = True
        version_reason = ""
        if not connection_reason:
            version_ok, version_reason = self._check_min_version(version_value)

        sections = [self._connection_section(connection_reason)]
        sections.append(
            {
                "id": "version",
                "title": "Server version",
                "ok": version_ok,
                "severity": "critical",
                "checks": [
                    {
                        "id": "server_version",
                        "label": f"Jellyfin {version_value}" if version_value else "Jellyfin version",
                        "tooltip": "Jellyfin 10.10+ required",
                        "explanation": (
                            "<p>This app needs Jellyfin 10.10 or newer. Jellyfin 10.10 added the setting that "
                            "lets it read previews saved next to your videos.</p>"
                            "<p>On Jellyfin 10.9 and older, Jellyfin only reads previews from "
                            "<code>&lt;config&gt;/data/trickplay/</code>, so the previews this app saves never "
                            "show. Update Jellyfin through your package manager or container image.</p>"
                        ),
                        "ok": version_ok,
                        "severity": "critical",
                        "current": version_value or "unknown",
                        "recommended": "10.10+",
                        "actions": {},
                        "reason": version_reason,
                        "meta": {},
                    }
                ],
            }
        )
        return sections

    def _plugin_sections(
        self,
        plugin: dict[str, Any],
        plugin_installed: bool,
        plugin_required: bool,
        mode_a_library_names: list[str],
        off_media: bool,
        marker_facts: Any,
        *,
        libraries_unread: bool,
    ) -> list[dict[str, Any]]:
        """Build the ``plugin`` section (plus the Intro & Credits off section when markers are disabled).

        Args:
            plugin: Result of :meth:`check_plugin_installed`.
            plugin_installed: Whether the plugin is installed.
            plugin_required: Whether Mode A libraries, off-media or markers need the plugin.
            mode_a_library_names: Libraries with scan-time extraction disabled.
            off_media: Whether off-media trickplay is on for this server.
            marker_facts: Intro & Credits facts for this server.
            libraries_unread: The libraries couldn't be read, so whether they need the plugin isn't known.

        Returns:
            The sections.
        """
        from ..markers import readiness as markers_readiness

        markers_on = marker_facts.on
        sections: list[dict[str, Any]] = []
        # --- Plugin section ------------------------------------------
        # User-facing labels avoid "Mode A/B" jargon — users don't know
        # what the modes mean and the row label is the first thing they
        # see. "Instant activation" vs. "Activates on next scan" is
        # self-explanatory.
        need_unknown = libraries_unread and not plugin_required
        if plugin_installed:
            plugin_mode = "Instant activation"
        elif need_unknown:
            plugin_mode = "Plugin not installed"
        elif plugin_required:
            # Plugin absent while something needs it (a library with
            # scan-extraction disabled, off-media trickplay, or Intro &
            # Credits) — the "next scan" fallback doesn't apply here, so
            # saying "Activates on next scan" would contradict the red
            # critical row below.
            plugin_mode = "Plugin required: not installed"
        else:
            plugin_mode = "Activates on next scan"
        if plugin_installed:
            plugin_actions = {
                "disable": {
                    "action": "uninstall_plugin",
                    "args": {},
                    "confirm": self._CONFIRM_UNINSTALL_PLUGIN,
                }
            }
        else:
            plugin_actions = {
                "enable": {
                    "action": "install_plugin",
                    "args": {},
                    "confirm": {
                        "kind": "button",
                        "phrase": "",
                        "body": (
                            "Adds the Media Preview Bridge plugin to Jellyfin and restarts the "
                            "server. Previews you generate after install will appear right away "
                            "in Jellyfin clients instead of waiting for the next library scan "
                            "or the 3 AM scheduled task. Takes ~30 seconds for Jellyfin to "
                            "restart and re-index. You can remove it later with Disable (override)."
                        ),
                    },
                }
            }
        # Plugin-absence is only a valid "Mode B choice" when every library
        # has scan-extraction enabled (so Jellyfin itself adopts our tiles
        # on the next scan) AND this server isn't being sent intro and
        # credits markers. If any library is configured for Mode A —
        # ``ExtractTrickplayImagesDuringLibraryScan=false`` — only the
        # daily task registers the tiles; with markers on, nothing carries
        # them either. In those states the row is a real failure, not
        # advisory.
        plugin_ok = plugin_installed or not plugin_required
        if plugin_installed:
            # With Intro & Credits on the plugin is required either way, so the passing row is a passing
            # REQUIRED row rather than an info row servers.js would drop from the card entirely.
            plugin_severity = "critical" if markers_on else "info"
            plugin_reason = plugin.get("error") or ""
            plugin_current = plugin.get("version") or "installed"
        elif plugin_required:
            plugin_severity = "critical"
            probe_error = plugin.get("error") or ""
            why: list[str] = []
            if markers_on:
                why.append(markers_readiness.PLUGIN_MISSING_REASON)
            if off_media:
                # Off-media has no media-adjacent fallback: only the plugin
                # can register tiles in Jellyfin's data folder correctly.
                why.append(
                    "Plugin required because this server stores trickplay off the media "
                    "drive (in Jellyfin's data folder). Only the Media Preview Bridge "
                    "plugin can register those previews with the correct thumbnail count: "
                    "without it, scrubbing previews will not render. Install the plugin, "
                    "or turn off 'Store trickplay off the media drive' for this server."
                )
            elif mode_a_library_names:
                libs = ", ".join(mode_a_library_names)
                why.append(
                    f"The plugin is required because scan-time extraction is off on: {libs}. "
                    "Without the plugin, their new previews wait for Jellyfin's daily 3 AM task, "
                    "and never appear if that task has no schedule. Install the plugin, or turn "
                    "scan-time extraction back on for those libraries."
                )
            plugin_reason = " ".join(why) + (f" Probe: {probe_error}" if probe_error else "")
            plugin_current = "not installed"
        else:
            plugin_severity = "info"
            plugin_reason = plugin.get("error") or ""
            plugin_current = "not installed"
            if need_unknown:
                plugin_reason = "Couldn't read the libraries, so this app can't tell whether they need the plugin."
        plugin_recommended = "installed" if plugin_required or need_unknown else "installed (optional)"
        plugin_tooltip = (
            "Plugin that registers new previews right away"
            if need_unknown
            else "Optional plugin for instant preview activation"
        )
        plugin_checks: list[dict[str, Any]] = [
            {
                "id": "plugin_installed",
                "label": plugin_mode,
                "tooltip": markers_readiness.JELLYFIN_PLUGIN_TOOLTIP if markers_on else plugin_tooltip,
                "explanation": (
                    "<p>The Media Preview Bridge plugin lets this app register each new preview with "
                    "Jellyfin as soon as it is made.</p>"
                    "<ul>"
                    "<li>With the plugin, new previews appear in the player right after they are made.</li>"
                    f"<li>{_NO_PLUGIN_PICKUP}</li>"
                    "</ul>"
                    "<p>The plugin is required when scan-time extraction is off in any library. Install the "
                    "plugin or turn scan-time extraction back on for those libraries.</p>"
                    "<p>Installing or removing the plugin restarts Jellyfin (about 30 seconds). Existing "
                    "previews stay on disk.</p>"
                    + (
                        "<p>This server is set to receive Intro &amp; Credits markers, and the plugin is the "
                        "only way they reach Jellyfin. Without it the markers are saved in this app and wait.</p>"
                        if markers_on
                        else ""
                    )
                ),
                "ok": plugin_ok,
                "severity": plugin_severity,
                "current": plugin_current,
                "recommended": plugin_recommended,
                "actions": plugin_actions,
                "reason": plugin_reason,
                "meta": {
                    "version": plugin.get("version") or "",
                    "mode_a_libraries": list(mode_a_library_names),
                    "plugin_required": plugin_required,
                },
            }
        ]
        # "Too old for markers" is its own row: the installed plugin works for previews, so the row above
        # stays passing (one plugin section, whose first check keeps the ``current``
        # convention the install controls read).
        outdated_check = markers_readiness.outdated_plugin_check(marker_facts, vendor="jellyfin", offer_update=True)
        if outdated_check is not None:
            plugin_checks.append(outdated_check)
        # The section summary follows its own checks: a section that fails only on the recommended "too old"
        # row must not summarise itself as critical (the list-page glyph trusts this line when checks is empty).
        plugin_section_ok = plugin_ok and outdated_check is None
        if any(check["ok"] is False and check["severity"] == "critical" for check in plugin_checks):
            plugin_section_severity = "critical"
        elif not plugin_section_ok:
            plugin_section_severity = "recommended"
        else:
            plugin_section_severity = plugin_severity
        sections.append(
            {
                "id": "plugin",
                "title": "Media Preview Bridge plugin",
                "ok": plugin_section_ok,
                "severity": plugin_section_severity,
                "checks": plugin_checks,
            }
        )
        if marker_facts.enabled is False:
            sections.append(markers_readiness.off_section())
        elif marker_facts.check_failed:
            sections.append(markers_readiness.unchecked_section(marker_facts.check_failed))
        return sections

    def _config_folder_section(self) -> dict[str, Any]:
        """Build the off-media ``jellyfin_config_folder`` section (read-only mount probe).

        Returns:
            The section dict.
        """
        # --- Off-media config-dir mount (off-media only) -------------
        # In off-media mode this app writes tiles into Jellyfin's config dir,
        # so that dir must be mounted into THIS container read-write. Mirror
        # Plex's config-folder probe exactly: a pure read-only check —
        # os.access(W_OK) only, never a test-write/tempfile/chmod.
        config_folder = str((self._config.output or {}).get("jellyfin_config_folder") or "").strip()
        folder_ok = True
        folder_current = "unset"
        folder_reason: str | None = None
        if config_folder:
            exists = os.path.isdir(config_folder)
            writable = exists and os.access(config_folder, os.W_OK)
            # "Right folder" check — mirrors Plex's Media/localhost probe.
            # A real Jellyfin config dir holds the data/ folder off-media
            # trickplay writes into (<config>/<trickplay_root>/…), plus
            # plugins/ and config/. Pointing this at a media folder or an
            # unrelated path is the common mistake — catch it here rather
            # than silently writing tiles Jellyfin will never find. Shared
            # with the inline field validator via looks_like_jellyfin_config_dir
            # so the two can never disagree. (It can't catch pointing one
            # level too deep, e.g. <config>/data, since that still nests
            # data/ + plugins/ — only a wrong/unrelated root is rejected.)
            from ..output.jellyfin_trickplay import (
                jellyfin_config_data_marker,
                looks_like_jellyfin_config_dir,
                normalize_trickplay_root,
            )

            _root = self.offmedia_trickplay_root or "data/trickplay"
            refused_root = ""
            try:
                normalize_trickplay_root(_root)
            except ValueError as exc:
                refused_root = f"{exc}, so this app writes no previews for this server."
            data_marker = jellyfin_config_data_marker(_root)
            looks_like_jellyfin = looks_like_jellyfin_config_dir(config_folder, _root)
            if refused_root:
                folder_ok = False
                folder_current = "wrong trickplay folder"
                folder_reason = refused_root
            elif not exists:
                folder_ok = False
                folder_current = "missing"
                folder_reason = (
                    f"{config_folder!r} does not exist in this container. Verify the "
                    "Jellyfin config dir is bind-mounted here at this path."
                )
            elif not writable:
                folder_ok = False
                folder_current = "read-only"
                folder_reason = (
                    f"{config_folder!r} is not writable by this process. "
                    "Check the Docker mount (not :ro) and PUID/PGID permissions."
                )
            elif not looks_like_jellyfin:
                folder_ok = False
                folder_current = "wrong folder"
                folder_reason = (
                    f"{config_folder!r} exists and is writable, but it doesn't look like "
                    f"Jellyfin's config directory: none of '{data_marker}/', 'plugins/', 'config/' "
                    "(or other standard Jellyfin files) are inside it. Point this at the folder "
                    "Jellyfin uses as its config dir (the one mounted into Jellyfin as /config, "
                    f"containing '{data_marker}/'), not a media folder or unrelated path."
                )
            else:
                folder_current = "writable"
        else:
            folder_ok = False
            folder_reason = (
                "Off-media trickplay needs the Jellyfin config folder set to this "
                "container's read-write mount of Jellyfin's config dir."
            )
        return {
            "id": "jellyfin_config_folder",
            "title": "Jellyfin config folder (off-media)",
            "ok": folder_ok,
            "severity": "critical" if not folder_ok else "info",
            "checks": [
                {
                    "id": "config_folder_writable",
                    "label": "Config folder mounted read-write and valid",
                    "tooltip": "Previews saved off the media drive go into Jellyfin's config folder",
                    "explanation": (
                        "<p>With Store trickplay off the media drive turned on, this app saves previews in "
                        "Jellyfin's data folder (<code>&lt;config&gt;/data/trickplay/</code>) instead of next "
                        "to the media. Jellyfin's config folder must be mounted read-write into this "
                        "container, and the Jellyfin config folder setting must point at that mount.</p>"
                        "<p>The check tests that the path exists, that this app can write to it, and that it "
                        "looks like a Jellyfin config folder (it contains <code>data/</code>, "
                        "<code>plugins/</code> or <code>config/</code>). It writes no test file.</p>"
                    ),
                    "ok": folder_ok,
                    "severity": "critical" if not folder_ok else "info",
                    "current": folder_current,
                    "recommended": "writable",
                    "actions": {},  # read-only / manual — fix the Docker mount + setting
                    "reason": folder_reason,
                    "meta": {"path": config_folder},
                }
            ],
        }

    def _server_options_section(self) -> dict[str, Any]:
        """Build the ``server_options`` section (server-wide TrickplayOptions geometry)."""
        # --- Server-wide TrickplayOptions geometry -------------------
        options_check = self._check_trickplay_options()
        server_ok = bool(options_check.get("ok"))
        server_actions: dict[str, Any] = {}
        if not server_ok:
            server_actions["enable"] = {
                "action": "sync_trickplay_options",
                "args": {},
                "confirm": {
                    "kind": "button",
                    "phrase": "",
                    "body": (
                        "Writes this app's tile geometry (TileWidth, TileHeight, Interval, "
                        "WidthResolutions) back to Jellyfin's server-wide TrickplayOptions so "
                        "previews show the correct part of each tile. "
                        "Existing admin-customised fields (like additional resolutions) are "
                        "kept. No previews are deleted and no restart is "
                        "required. The change takes effect immediately for newly served previews."
                    ),
                },
            }
        server_section = {
            "id": "server_options",
            "title": "Server trickplay options",
            "ok": server_ok,
            "severity": "critical" if not server_ok else "info",
            "checks": [
                {
                    "id": "trickplay_geometry",
                    "label": "Tile settings match this app",
                    "tooltip": "Server tile geometry must match what this app writes",
                    "explanation": (
                        "<p>Jellyfin has server-wide trickplay settings: tile width, tile height, interval "
                        "and the list of widths. They must match the previews this app makes.</p>"
                        "<p>Jellyfin cuts each preview sheet using its own settings, not the sheet itself. "
                        "If they differ from this app's (for example 8 tiles wide against 10), previews look "
                        "stretched or show the wrong frame.</p>"
                        "<p>The Apply recommended button changes only those settings and adds this app's width to the list if "
                        "it is missing. Your other Jellyfin settings are kept, nothing restarts and no "
                        "previews are deleted.</p>"
                    ),
                    "ok": server_ok,
                    "severity": "critical" if not server_ok else "info",
                    "current": options_check.get("server"),
                    "recommended": options_check.get("ours"),
                    "actions": server_actions,
                    "reason": options_check.get("reason") or None,
                    "meta": {},
                }
            ],
        }
        return server_section

    def _vendor_extraction_section(self, plugin_installed: bool | None, libraries: LibraryRead) -> dict[str, Any]:
        """Build the advisory ``vendor_extraction`` section.

        Args:
            plugin_installed: Whether the Bridge plugin is installed; None when the server didn't say.
            libraries: The libraries, read once for the whole card.

        Returns:
            The section dict.
        """
        # Same plugin-aware rule as the per-library row in
        # ``_recommended_settings``: without the plugin, scan-time
        # extraction is how Jellyfin adopts our tiles, so never offer to
        # stop it there.
        if plugin_installed:
            vendor_recommended = "stopped"
            vendor_fix_action = "disable"
            vendor_tooltip = "Stop Jellyfin running its own trickplay generation"
            vendor_why = (
                "<p>Turn it off. The Media Preview Bridge plugin registers this app's previews "
                "right away, so Jellyfin making its own during scans is duplicate CPU work. If you turn "
                "it on again, both sets land in the same <code>.trickplay/</code> folders and whichever "
                "registers first wins.</p>"
            )
            enable_body = (
                "Lets Jellyfin make its own previews during library scans again, in all libraries. "
                "That is duplicate CPU work and loses no data. Only turn it on if you want Jellyfin "
                "to take over previews and plan to stop using this app for those libraries."
            )
        elif plugin_installed is not None:
            vendor_recommended = "running (no Media Preview Bridge plugin)"
            vendor_fix_action = "enable"
            vendor_tooltip = "Keep on: without the plugin, a library scan needs it to pick up previews"
            vendor_why = (
                "<p>Keep it on. The Media Preview Bridge plugin isn't installed, so a library scan picks "
                "up a new video's previews only with this setting on. With it off they wait "
                "for Jellyfin's 3 AM task. To stop Jellyfin's own extraction, install the plugin "
                "first.</p>"
            )
            enable_body = (
                "Turns Jellyfin's scan-time trickplay extraction on for every library. Without the "
                "Media Preview Bridge plugin, this is how a library scan picks up the previews of new "
                "videos."
            )
        else:
            # Which value is right depends on the plugin, so nothing is recommended or offered.
            vendor_recommended = None
            vendor_fix_action = None
            vendor_tooltip = "Jellyfin's own preview generation during library scans"
            vendor_why = (
                "<p>This app couldn't check whether the Media Preview Bridge plugin is installed, so it has no "
                "advice for this setting. Click Check again.</p>"
            )
        vendor_actions: dict[str, Any] = {}
        if plugin_installed is not None:
            vendor_actions["enable"] = {
                "action": "set_vendor_extraction",
                "args": {"scan_extraction": True},
                "confirm": {"kind": "button", "phrase": "", "body": enable_body},
            }
        if plugin_installed:
            vendor_actions["disable"] = {
                "action": "set_vendor_extraction",
                "args": {"scan_extraction": False},
                "confirm": {
                    "kind": "button",
                    "phrase": "",
                    "body": (
                        "Stops Jellyfin making its own trickplay previews during library scans, in all "
                        "libraries. Existing previews are kept."
                    ),
                },
            }

        state = self._vendor_extraction_state(libraries)
        # The page hides "info" rows, so a read that failed has to be more than that.
        severity = "info" if state["ok"] else "recommended"
        return {
            "id": "vendor_extraction",
            "title": "Jellyfin's own preview generation",
            # Advisory only — the per-library rows carry the real
            # severity for this flag. When the probe itself fails we
            # surface that (ok=False, info) so the UI doesn't lie
            # about state we couldn't read.
            "ok": state["ok"],
            "severity": severity,
            "checks": [
                {
                    "id": "vendor_extraction_state",
                    "label": "Jellyfin scan-time extraction",
                    "tooltip": vendor_tooltip,
                    "explanation": (
                        "<p>Whether Jellyfin makes its own trickplay previews during library scans, set for "
                        "every library at once.</p>" + vendor_why
                    ),
                    **state,
                    "severity": severity,
                    "recommended": vendor_recommended,
                    # ``recommended`` is a descriptive string, so the JS
                    # direction-picker needs this hint to pick the right key.
                    "fix_action": vendor_fix_action,
                    "actions": vendor_actions if state["ok"] else {},
                }
            ],
        }

    # ------------------------------------------------ Scheduled tasks
    # Jellyfin's ``RefreshTrickplayImages`` task runs daily by default and makes trickplay, with its own FFmpeg pass,
    # for every video that has none. With the Media Preview Bridge plugin this app registers each preview itself, so
    # the task only repeats work. Without the plugin it registers what a library scan leaves out (_NO_PLUGIN_PICKUP),
    # so disabling it there breaks trickplay silently.
    _TRICKPLAY_TASK_KEY = "RefreshTrickplayImages"

    def get_scheduled_trickplay_state(self) -> dict[str, Any]:
        """Probe the server's scheduled-trickplay task.

        Returns a dict shape consumed by the readiness card:

          * ``found`` — True when the task exists on this server version.
          * ``task_id`` — opaque server-side id (needed to POST the
            triggers update). Empty when ``found=False``.
          * ``triggers_count`` — number of triggers currently attached.
            >0 means the task auto-runs; 0 means it only fires when a
            human clicks "Run" in the dashboard.
          * ``state`` — Idle / Running / Cancelled (server-reported).
          * ``description`` — server-emitted description so the readiness
            row can quote the server's own copy if needed.
          * ``error`` — short reason when the probe failed (transport
            error / 404 / parse error). Empty on success.

        Tolerant of every failure mode — the readiness card has to render
        even when this single probe fails.
        """

        def missing(error: str = "") -> dict[str, Any]:
            return {
                "found": False,
                "task_id": "",
                "triggers_count": 0,
                "state": "",
                "description": "",
                "error": error,
            }

        try:
            response = self._request("GET", "/ScheduledTasks", params={"IsHidden": "false"})
        except Exception as exc:
            return missing(redact_secrets(f"{type(exc).__name__}: {exc}")[:200])
        if response.status_code != 200:
            return missing(f"HTTP {response.status_code}")
        try:
            payload = response.json()
        except (ValueError, TypeError) as exc:
            return missing(redact_secrets(f"bad JSON: {exc}")[:200])
        if not isinstance(payload, list):
            return missing("unexpected /ScheduledTasks shape")
        for task in payload:
            if not isinstance(task, dict):
                continue
            if task.get("Key") != self._TRICKPLAY_TASK_KEY:
                continue
            triggers = task.get("Triggers") or []
            return {
                "found": True,
                "task_id": str(task.get("Id") or ""),
                "triggers_count": len(triggers) if isinstance(triggers, list) else 0,
                "state": str(task.get("State") or ""),
                "description": str(task.get("Description") or ""),
                "error": "",
            }
        # Task not present on this server (older Emby version, or feature
        # disabled by build flag) — not an error, just nothing to flag.
        return missing()

    def set_scheduled_trickplay_triggers(self, *, enabled: bool) -> dict[str, Any]:
        """Toggle the scheduled-trickplay task.

        ``enabled=False`` clears all triggers (the task can still be
        manually invoked but won't auto-run). ``enabled=True`` restores
        the vendor default of one Daily trigger at 03:00 — matches the
        out-of-the-box behaviour so users who flip-flop don't end up
        with a permanently-armed-but-no-trigger task.

        Returns ``{"ok": bool, "error": str}``. Best-effort — the caller
        (the readiness route) surfaces failures via the standard UI.
        """
        state = self.get_scheduled_trickplay_state()
        if not state.get("found"):
            return {
                "ok": False,
                "error": state.get("error") or "scheduled trickplay task not present on this server",
            }
        task_id = state["task_id"]
        if not task_id:
            return {"ok": False, "error": "scheduled task id missing from probe"}
        # 03:00 in .NET DateTime ticks (one tick = 100 ns; 3 hours
        # = 3 × 3600 × 10^7 = 108_000_000_000). Matches the default
        # the server ships with, so a user who hits Disable then Enable
        # gets back to where they started.
        triggers = [] if not enabled else [{"Type": "DailyTrigger", "TimeOfDayTicks": 108_000_000_000}]
        try:
            response = self._request(
                "POST",
                f"/ScheduledTasks/{task_id}/Triggers",
                json_body=triggers,
            )
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(f"{type(exc).__name__}: {exc}")[:200]}
        if response.status_code not in (200, 204):
            return {
                "ok": False,
                "error": f"HTTP {response.status_code}: {redact_secrets(response.text)[:200]}",
            }
        return {"ok": True, "error": ""}

    def _scheduled_trickplay_section(self, plugin_installed: bool) -> dict[str, Any] | None:
        """Build the ``scheduled_trickplay`` section for Jellyfin's daily trickplay task.

        Args:
            plugin_installed: Whether the Bridge plugin is installed.

        Returns:
            The section dict, or ``None`` when the task isn't present.
        """
        # --- Scheduled "Generate Trickplay Images" task --------------
        # Jellyfin's daily 3 AM task walks every video and makes the trickplay it lacks. With the Bridge plugin
        # that only repeats this app's work (amber: disable it). Without the plugin it registers the previews a
        # library scan leaves out (see _NO_PLUGIN_PICKUP), so a task without triggers is red.
        sched_state = self.get_scheduled_trickplay_state()
        if sched_state.get("error"):
            return unread_scheduled_task_section(
                self.vendor_name, sched_state["error"], "recommended" if plugin_installed else "critical"
            )
        if not sched_state.get("found"):
            return None
        sched_check = self._scheduled_trickplay_check(sched_state, plugin_installed)
        return {
            "id": "scheduled_trickplay",
            "title": "Scheduled trickplay task",
            "ok": bool(sched_check.get("ok")),
            "severity": sched_check["severity"],
            "checks": [sched_check],
        }

    def _scheduled_trickplay_check(self, sched_state: dict[str, Any], plugin_installed: bool) -> dict[str, Any]:
        """Build the single check row for the daily trickplay task.

        Args:
            sched_state: Result of :meth:`get_scheduled_trickplay_state` (task found).
            plugin_installed: Whether the Bridge plugin is installed.

        Returns:
            The check dict.
        """
        triggers_count = int(sched_state.get("triggers_count") or 0)
        task_state = (sched_state.get("state") or "").lower()
        task_running_note = " (running now)" if task_state == "running" else ""
        plural = "" if triggers_count == 1 else "s"
        enabled_text = f"enabled ({triggers_count} active trigger{plural}){task_running_note}"
        shared = {
            "id": "scheduled_trickplay_task",
            "label": "Jellyfin's daily 'Generate Trickplay Images' task",
            "reason": None,
            "meta": sched_state,
        }

        sched_explanation_common = (
            "<p>Jellyfin's <code>Generate Trickplay Images</code> scheduled task runs daily at 3 AM by "
            "default. It makes previews for every video that has none, with its own FFmpeg pass.</p>"
            "<p>What this app needs from the task depends on the Media Preview Bridge plugin:</p>"
            "<ul>"
            "<li>With the plugin, this app registers each new preview in Jellyfin as soon as it is made. "
            "The daily task only repeats work and competes with library scans.</li>"
            f"<li>{_NO_PLUGIN_PICKUP}</li>"
            "</ul>"
        )

        if plugin_installed:
            # The plugin handles registration, so the daily task is wasted CPU.
            if triggers_count > 0:
                sched_check = {
                    **shared,
                    "tooltip": (
                        "The Bridge plugin already registers trickplay instantly, so this daily task only "
                        "repeats the work. Recommend disabling it."
                    ),
                    "explanation": (
                        sched_explanation_common + "<p>The Bridge plugin is installed, so you can disable the "
                        "daily task. Previews are still registered right away, you free up CPU, and library "
                        "scans finish faster.</p>"
                        "<p>If you uninstall the plugin, enable the task again.</p>"
                    ),
                    "ok": False,
                    "severity": "recommended",
                    "current": enabled_text,
                    "recommended": "disabled (Bridge plugin handles registration)",
                    # Explicit hint for both the per-row "Apply
                    # recommended" button and the bulk fix-plan:
                    # use the ``disable`` action key. Required
                    # because ``recommended`` is a descriptive
                    # string (truthy) — the JS direction-picker's
                    # boolean fallback would otherwise pick
                    # ``enable`` and do the OPPOSITE of the
                    # recommendation.
                    "fix_action": "disable",
                    "actions": {
                        "disable": {
                            "action": "set_scheduled_trickplay",
                            "args": {"enabled": False},
                            "confirm": {
                                "kind": "button",
                                "phrase": "",
                                "body": (
                                    "Clears all triggers on Jellyfin's daily "
                                    "<code>Generate Trickplay Images</code> task, so it no longer runs at "
                                    "3 AM. You can still run it from Jellyfin's Dashboard, Scheduled Tasks. "
                                    "The Bridge plugin is installed, so Jellyfin already knows about every "
                                    "preview this app made."
                                ),
                            },
                        },
                        "enable": {
                            "action": "set_scheduled_trickplay",
                            "args": {"enabled": True},
                            "confirm": {
                                "kind": "button",
                                "phrase": "",
                                "body": (
                                    "Restores the daily 3 AM trigger on the "
                                    "<code>Generate Trickplay Images</code> task. Use it if you plan to "
                                    "uninstall the Bridge plugin, or to have Jellyfin check for missing "
                                    "previews every night."
                                ),
                            },
                        },
                    },
                }
            else:
                sched_check = {
                    **shared,
                    "tooltip": "Disabled: the Bridge plugin handles registration directly.",
                    "explanation": (
                        sched_explanation_common + "<p>The Bridge plugin registers previews and the daily task "
                        "is disabled. That is the recommended setup: no duplicate work.</p>"
                    ),
                    "ok": True,
                    "severity": "info",
                    "current": "disabled (no triggers)",
                    "recommended": "disabled (Bridge plugin handles registration)",
                    # ok=True row has no "fix" — the row is already
                    # in the recommended state. The enable action is
                    # an opt-out (override the recommendation), not
                    # the fix; no fix_action hint needed.
                    "actions": {
                        "enable": {
                            "action": "set_scheduled_trickplay",
                            "args": {"enabled": True},
                            "confirm": {
                                "kind": "button",
                                "phrase": "",
                                "body": (
                                    "Restores the daily 3 AM trigger. Use it if you plan to uninstall the "
                                    "Bridge plugin and need Jellyfin's task to register previews."
                                ),
                            },
                        },
                    },
                }
        else:
            # No plugin: the daily task registers what library scans leave out.
            if triggers_count > 0:
                sched_check = {
                    **shared,
                    "tooltip": "Keep enabled: without the Bridge plugin, a library scan doesn't pick up every preview",
                    "explanation": (
                        sched_explanation_common + "<p>The Bridge plugin is not installed. Keep this task "
                        "enabled.</p>"
                        "<p>Installing the Media Preview Bridge plugin (see the plugin row) registers previews "
                        "right away.</p>"
                    ),
                    "ok": True,
                    "severity": "info",
                    "current": enabled_text,
                    "recommended": "keep enabled (no Bridge plugin)",
                    "actions": {},
                }
            else:
                sched_check = {
                    **shared,
                    "tooltip": "Without the Bridge plugin and without this task, some previews never appear",
                    "explanation": (
                        sched_explanation_common + "<p>The Bridge plugin is not installed and the daily task has "
                        "no triggers.</p>"
                        "<p>Install the Bridge plugin (previews register right away), or enable this task.</p>"
                    ),
                    "ok": False,
                    "severity": "critical",
                    "current": "disabled (no triggers)",
                    "recommended": "enabled (no Bridge plugin)",
                    "fix_action": "enable",
                    "actions": {
                        "enable": {
                            "action": "set_scheduled_trickplay",
                            "args": {"enabled": True},
                            "confirm": {
                                "kind": "button",
                                "phrase": "",
                                "body": (
                                    "Restores the daily 3 AM trigger, which picks up every preview a "
                                    "library scan leaves out."
                                ),
                            },
                        },
                    },
                }
        return sched_check

    def trickplay_fix_all(self) -> dict[str, Any]:
        """Auto-fix every readiness setting in one call.

        Installing the plugin, which restarts Jellyfin, is :meth:`install_plugin`'s job alone: settings written while
        the server restarts would be the ones for a Jellyfin without the plugin.

        1. ``apply_recommended_settings()``: plugin-aware flag fixes.
        2. ``sync_trickplay_options()``: server-wide geometry sync.

        It never installs the plugin: that restarts Jellyfin, and the library settings to write depend on the plugin
        being live, so ``install_plugin()`` is its own call.

        Mirrors the ``install_plugin`` step-list shape so one progress component can render both.
        """
        result: dict[str, Any] = {"steps": [], "ok": True, "error": ""}

        def _record(step: str, ok: bool, detail: str = "") -> None:
            _record_step(result, step, ok, detail)
            if not ok:
                result["ok"] = False
                if not result["error"]:
                    result["error"] = detail

        plugin_state = self.check_plugin_installed()
        if plugin_state.get("unknown"):
            # The recommended settings depend on the answer.
            _record("check_plugin", False, f"Jellyfin didn't answer: {plugin_state.get('error')}")
            return result

        settings_outcome = self.apply_recommended_settings()
        if "_global" in settings_outcome:
            _record("apply_recommended_settings", False, settings_outcome["_global"])
        else:
            failed = {k: str(v) for k, v in settings_outcome.items() if not str(v).startswith("ok")}
            if failed:
                key, outcome = next(iter(failed.items()))
                flag = key.rsplit(":", 1)[-1]
                count = "1 change" if len(failed) == 1 else f"{len(failed)} changes"
                _record(
                    "apply_recommended_settings",
                    False,
                    f"Couldn't make {count} to library settings. {flag}: {outcome.removeprefix('error: ')}",
                )
            else:
                _record(
                    "apply_recommended_settings",
                    True,
                    f"applied {len(settings_outcome)} library change(s)",
                )

        geometry_outcome = self.sync_trickplay_options()
        if geometry_outcome["ok"]:
            _record("sync_trickplay_options", True, "server tile settings match this app")
        else:
            _record(
                "sync_trickplay_options",
                False,
                geometry_outcome.get("error") or "TrickplayOptions sync failed",
            )

        return result

    def _vendor_extraction_flags(self) -> tuple[tuple[str, bool], ...]:
        """The flags + recommended values defining the "extraction stopped" state.

        Used by :meth:`get_vendor_extraction_status` to count per-library
        state without forcing the apply path. ``EnableTrickplayImageExtraction``
        is intentionally NOT in this list: it MUST stay True regardless
        (Jellyfin deletes our published trickplay when it's False).

        ``SaveTrickplayWithMedia``'s recommended value depends on the
        server's off-media setting: ``True`` for media-adjacent (the app
        writes beside the media), ``False`` for off-media (the app writes
        into Jellyfin's data folder). It's computed per-call rather than
        held as a class constant precisely because of this dependency.
        """
        return (
            ("ExtractTrickplayImagesDuringLibraryScan", False),
            ("SaveTrickplayWithMedia", not self._off_media()),
        )

    def set_vendor_extraction(
        self,
        *,
        scan_extraction: bool,
        library_ids: list[str] | None = None,
    ) -> dict[str, str]:
        """Toggle Jellyfin's scan-time trickplay generation per library.

        Used by the "Vendor-side preview generation" panel on the Edit
        Server modal. When the user lets THIS app handle preview
        generation, Jellyfin's own scan-time extraction is wasted CPU.

        Jellyfin's trickplay is gated by several settings:

        1. ``EnableTrickplayImageExtraction`` — KEEP True. This is the
           detection / serving gate AND a destructive prune flag — when
           False, ``RefreshTrickplayDataAsync`` ``Directory.Delete``s our
           saved-with-media output on the next refresh.
        2. ``ExtractTrickplayImagesDuringLibraryScan`` — set to
           ``scan_extraction``. ``TrickplayProvider.FetchInternal``
           early-returns when this is False, skipping per-item scan
           extraction.
        3. ``SaveTrickplayWithMedia`` — when ``scan_extraction`` is False,
           set to match where the adapter writes: True beside the media,
           False off-media (Jellyfin's data folder).

        The daily "Generate Trickplay Images" task is left alone: without
        the Bridge plugin it is what imports the previews a scan skips.

        ``library_ids=None`` means "every library".
        """

        def edit(_lib_id: str, options: dict) -> list[str]:
            # Detection always on so our published trickplay is actually used.
            options["EnableTrickplayImageExtraction"] = True
            options["ExtractTrickplayImagesDuringLibraryScan"] = bool(scan_extraction)
            # When we own generation, point Jellyfin at the path our adapter
            # writes to: media-adjacent (SaveTrickplayWithMedia=True) by
            # default, or Jellyfin's data folder (False) in off-media mode.
            # When the user wants Jellyfin to own generation again, leave the
            # flag alone — they may have set it intentionally either way.
            if not scan_extraction:
                options["SaveTrickplayWithMedia"] = not self._off_media()
            return ["extraction"]

        return self._update_video_library_options(
            edit, library_ids=None if library_ids is None else set(library_ids), key_per_flag=False
        )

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
