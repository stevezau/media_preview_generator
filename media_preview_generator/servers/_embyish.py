"""Shared base for Emby + Jellyfin clients.

Jellyfin forked from Emby; for the endpoints this tool touches the
REST surface is nearly identical (``/System/Info``, ``/Library/VirtualFolders``,
``/Items``, ``/Items/{id}``). The two concrete clients share ~90% of
their implementation. This base class hosts the common logic so each
subclass needs to specify only:

* :attr:`type` — the :class:`ServerType` enum value.
* :attr:`vendor_name` — the vendor brand for log strings.
* ``_trigger_path_refresh`` / ``_trigger_item_refresh`` — how each vendor nudges a scan.
* :meth:`parse_webhook` — payload shapes differ.
"""

from __future__ import annotations

import os
import re
import threading
import time
import unicodedata
import urllib.parse
from collections.abc import Callable, Collection, Iterable, Iterator
from typing import Any

import requests
import urllib3
from loguru import logger

from ..markers.external_ids import ORDER_UNKNOWN, is_season_folder
from ..scan_filters import metadata_id, metadata_integer, parse_added_at
from ..search import SearchQuery
from ..search.rank import filter_and_rank
from ._mediabrowser_auth import _AUTH_DEVICE_ID, mediabrowser_authorization_header
from .base import (
    ConnectionResult,
    Library,
    MediaItem,
    MediaServer,
    MediaSuggestion,
    ServerConfig,
    ServerNoAnswerError,
    ServerType,
    different_title,
)
from .connection_messages import ssl_failed_message, timed_out_message, unreachable_message
from .ownership import normalize_path

# How long the per-instance reverse-lookup cache holds a result before
# re-querying the server. 5 min is a generous floor — the only way the
# answer becomes wrong inside the window is the server gaining/losing
# the file, which is exactly what the SKIPPED_NOT_IN_LIBRARY scan-nudge
# + retry queue is built to handle on a follow-up dispatch. Cache
# eats the 30s Pass-2 enumeration cost on repeat lookups within the
# window — matters most for full-library scans where the same server
# is asked about 200+ files in quick succession (one job ran 418
# such calls in 20 minutes, ~5.3s/item average; with this cache the
# repeat calls collapse to ~0ms).
_REVERSE_LOOKUP_TTL_S = 300.0

# Page size for full-library item enumeration. Jellyfin/Emby honour the
# ``Limit`` query param on ``/Items`` and silently truncate above it —
# pre-fix we sent ``Limit=5000`` once with no ``StartIndex`` follow-up
# and capped every >5000-item library to 5000 (one job reported
# ``0/5000`` on a multi-thousand-item movies library). 1000 matches
# the reverse-lookup Pass-2 enumerate cap below and keeps single-page
# round-trips small enough that a transient HTTP failure is cheap to
# retry. Loop terminates on a short page (or ``TotalRecordCount``
# exhausted) so libraries of any size enumerate fully.
_LIST_ITEMS_PAGE_SIZE = 1000

# Retry / backoff for transient ``/Items`` page failures during
# ``list_items``. Seen once: Jellyfin took >30s to
# answer the first /Items query on a 118k-item Shows library
# (transient — the same query ran in 0.2s minutes later), the
# request timed out, and the library was silently skipped. With
# 3 attempts and a 2s base wait between, the next two retries
# almost always catch the server once it's idle again. Tuned
# conservatively because every retry costs a fresh HTTP round-trip
# against a Jellyfin server that's already shown signs of stress.
_LIST_ITEMS_MAX_ATTEMPTS = 3
_LIST_ITEMS_RETRY_BASE_WAIT_S = 2.0

# Per-request timeout for the ``/Items`` page query. The default
# ``_request`` timeout (30s) is fine for small API calls but cold-
# cache queries on huge libraries (118k items on Jellyfin Shows)
# blow past it because Jellyfin walks the entire library before
# returning the first row. Empirically the cold walk completes in
# ~10-30s on a healthy server; 60s gives us margin for a server
# that's also doing its own indexing in the background. Combined
# with the 3-attempt retry budget the ceiling is ``3 × 60s + 2s
# + 4s`` ≈ ~186s before ``list_items`` gives up on a page.
_LIST_ITEMS_TIMEOUT_S = 60

# Jellyfin/Emby fold the movies of a collection into its BoxSet on any
# movies-library ``/Items`` query that doesn't opt out, so a walk lists
# "Die Hard Collection" (whose ``Path`` is in the server's own config
# dir, never on disk) instead of the four Die Hard movies. Every query
# that walks a library or matches by name merges this in.
_NO_BOXSET_COLLAPSE = {"CollapseBoxSetItems": "false"}

# Library types that hold no videos this app makes previews for. Neither server has preview options to change on them,
# so a readiness row for one would name a setting its web page doesn't show (#237). Jellyfin lists its Collections folder
# as "boxsets": the videos in it belong to the libraries they came from. A type not listed here counts as video, so a
# library of a type this app doesn't know keeps its rows.
_NO_PREVIEW_COLLECTION_TYPES: frozenset[str] = frozenset(
    {"music", "musicvideos", "photos", "books", "audiobooks", "boxsets"}
)

# A request that got no HTTP answer at all (refused, reset, timed out): the next request to that server would most
# likely wait just as long.
NO_ANSWER_ERRORS = (requests.ConnectionError, requests.Timeout)


# How often a wait between retries looks for a cancel.
_CANCEL_SLICE_S = 0.5


def _can_pass(exc: Exception) -> bool:
    """Whether asking again could work: not for a 4xx answer (a bad token or id), except 408 and 429."""
    response = getattr(exc, "response", None)
    if not isinstance(exc, requests.HTTPError) or response is None:
        return True
    return not 400 <= response.status_code < 500 or response.status_code in (408, 429)


def _wait_unless_cancelled(seconds: float, cancel_check: Callable[[], bool] | None) -> bool:
    """Sleep ``seconds``; False as soon as ``cancel_check`` says the job was cancelled."""
    if cancel_check is None:
        time.sleep(seconds)
        return True
    remaining = seconds
    while remaining > 0:
        if cancel_check():
            return False
        step = min(_CANCEL_SLICE_S, remaining)
        time.sleep(step)
        remaining -= step
    return not cancel_check()


def _media_sources(item: dict[str, Any]) -> list[dict[str, Any]]:
    """An item's ``MediaSources`` (one per version of the file) that name a path."""
    return [source for source in item.get("MediaSources") or [] if isinstance(source, dict) and source.get("Path")]


def is_video_library_folder(raw: dict) -> bool:
    """Whether a ``/Library/VirtualFolders`` entry can hold videos this app makes previews for.

    True for every type not in :data:`_NO_PREVIEW_COLLECTION_TYPES`, including none at all.
    """
    if not isinstance(raw, dict):
        return False
    collection_type = str(raw.get("CollectionType") or "").lower()
    return collection_type not in _NO_PREVIEW_COLLECTION_TYPES


def library_folder_id(raw: dict) -> str:
    """The id of one ``/Library/VirtualFolders`` entry (``ItemId``, else ``Id``, else the name)."""
    return str(raw.get("ItemId") or raw.get("Id") or raw.get("Name") or "")


class _VirtualFoldersShapeError(ValueError):
    """``/Library/VirtualFolders`` answered with something other than a list."""


def _chapter_rows(item: dict[str, Any]) -> list[dict[str, Any]]:
    """An item's ``Chapters`` as ``{"marker_type", "start_ms", "name"}`` rows (rows without an integer start skipped)."""
    out: list[dict[str, Any]] = []
    for chapter in item.get("Chapters") or []:
        if not isinstance(chapter, dict):
            continue
        ticks = chapter.get("StartPositionTicks")
        if not isinstance(ticks, int) or isinstance(ticks, bool):
            continue
        out.append(
            {
                "marker_type": str(chapter.get("MarkerType") or "Chapter"),
                "start_ms": ticks // 10_000,
                "name": str(chapter.get("Name") or ""),
            }
        )
    return out


class EmbyApiClient(MediaServer):
    """Base class for Emby and Jellyfin clients.

    Concrete subclasses set ``vendor_name`` (used in log strings) and
    override the bits that genuinely differ between the two vendors —
    ``_trigger_path_refresh`` / ``_trigger_item_refresh`` and ``parse_webhook``.
    """

    #: Display brand used in log lines (e.g. "Emby", "Jellyfin").
    vendor_name: str = "Media server"

    def __init__(self, config: ServerConfig, *, default_name: str | None = None) -> None:
        super().__init__(server_id=config.id, name=config.name or (default_name or self.vendor_name))
        self._config = config
        # Persistent requests.Session for HTTP keep-alive across the dozens of
        # /Items + /Library/VirtualFolders + /Items/{id} round-trips a single
        # full-library scan makes. Without a Session, every call paid the TCP
        # handshake + TLS negotiation tax — a 500-item scan amortised that out
        # to seconds of wasted wall time on top of the actual API latency.
        self._session: requests.Session | None = None
        # Double-checked-locking guard for ``_get_session``. Without
        # this, N parallel workers cold-hitting the same client all
        # see ``self._session is None`` and create their own Session
        # objects — N-1 immediately leak to GC. Cheaper to leak than
        # PlexServer's TLS handshakes but still wrong, and the lock
        # is also virtually free on the hot path (single attribute
        # read, no acquire) thanks to double-checked locking.
        self._session_lock = threading.Lock()
        # Reverse-lookup cache: ``{server-side path: (expires_at, item_id)}``.
        # Caches POSITIVE results only: a cached ``None`` would make every early
        # retry short-circuit on a stale miss for the full TTL.
        self._reverse_lookup_cache: dict[str, tuple[float, str]] = {}
        self._reverse_lookup_lock = threading.Lock()

    @property
    def config(self) -> ServerConfig:
        return self._config

    def _get_session(self) -> requests.Session:
        """Return the lazy-init requests.Session for this client.

        Thread-safe via double-checked locking — see comment on
        ``self._session_lock``. Hot path is a single attribute read
        with no lock acquisition; cold path acquires the lock and
        re-checks before constructing.
        """
        session = self._session
        if session is not None:
            return session
        with self._session_lock:
            if self._session is None:
                self._session = requests.Session()
        return self._session

    # ------------------------------------------------------------------ HTTP
    def _token(self) -> str:
        """Extract the access token from the persisted auth dict.

        Both vendors accept either ``access_token`` (from the
        password / Quick Connect flow) or ``api_key`` (paste-in). The
        value is sent on both the modern ``Authorization: MediaBrowser
        Token="..."`` header and the legacy ``X-Emby-Token`` header —
        see :meth:`_request`.
        """
        auth = self._config.auth or {}
        return str(auth.get("access_token") or auth.get("api_key") or auth.get("token") or "")

    def _user_id(self) -> str | None:
        auth = self._config.auth or {}
        user_id = auth.get("user_id")
        return str(user_id) if user_id else None

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: int | float | None = None,
    ) -> requests.Response:
        """Issue an authenticated request against the server's HTTP API.

        ``timeout`` overrides the per-server default (``self._config.timeout``
        or 30s) for endpoints where the default is too short. Used by
        ``list_items`` for ``/Items`` page queries on large libraries
        where Jellyfin's cold-cache walk can take >30s — see
        ``_LIST_ITEMS_TIMEOUT_S``.
        """
        url = f"{self._config.url.rstrip('/')}{path}"
        token = self._token()
        # Send both auth schemes: the modern ``Authorization: MediaBrowser
        # Token="..."`` form (mandatory on Jellyfin 10.11+, the *only*
        # accepted scheme on 12.0 which disables the legacy header) and the
        # legacy ``X-Emby-Token`` header (Emby + older Jellyfin). See #282.
        headers = {
            "Authorization": mediabrowser_authorization_header(device_id=_AUTH_DEVICE_ID, token=token),
            "X-Emby-Token": token,
            "Accept": "application/json",
        }
        verify = bool(self._config.verify_ssl)
        if not verify:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        effective_timeout = int(timeout) if timeout is not None else int(self._config.timeout or 30)
        return self._get_session().request(
            method,
            url,
            headers=headers,
            params=params,
            json=json_body,
            timeout=effective_timeout,
            verify=verify,
        )

    # ------------------------------------------------ Scheduled tasks
    # Jellyfin's ``RefreshTrickplayImages`` task (Emby has an equivalent
    # under the same Key on newer versions) runs daily by default. It
    # scans every video in enabled libraries and generates trickplay
    # tiles via FFmpeg for files that don't have any. For users running
    # the Media Preview Bridge plugin, the registration path is already
    # instant (the plugin writes the trickplay DB row directly when
    # this app publishes), so the scheduled task is mostly redundant
    # CPU and IO. For users WITHOUT the plugin, the scheduled task is
    # how Jellyfin eventually discovers and registers existing tile
    # files — disabling it there breaks trickplay silently.
    #
    # The probe + setter live here because the API surface is identical
    # on both Emby and Jellyfin (both inherit ``EmbyApiClient``).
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
            return missing(f"{type(exc).__name__}: {exc}"[:200])
        if response.status_code != 200:
            return missing(f"HTTP {response.status_code}")
        try:
            payload = response.json()
        except (ValueError, TypeError) as exc:
            return missing(f"bad JSON: {exc}"[:200])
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
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
        if response.status_code not in (200, 204):
            return {
                "ok": False,
                "error": f"HTTP {response.status_code}: {response.text[:200] if response.text else ''}",
            }
        return {"ok": True, "error": ""}

    # ------------------------------------------------ Public query helpers
    def query_items(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Run a parameterised ``GET /Items`` query and return the ``Items`` list.

        Public counterpart to the private :meth:`_request` so callers in the
        :mod:`processing` package don't need to reach across module boundaries
        for the recently-added scan (``SortBy=DateCreated``) or any other
        ad-hoc Items-endpoint query both Emby and Jellyfin share.

        Returns the parsed ``Items`` array (empty list on transport failure;
        the failure is logged so the caller can stay quiet on routine
        outages without losing diagnostic signal).
        """
        try:
            response = self._request("GET", "/Items", params=params)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:  # noqa: BLE001 — protocol contract is "empty list on failure"
            logger.warning(
                "Could not query /Items on {} server {!r} ({}: {}). "
                "Returning empty list: verify the server is reachable and the token is valid.",
                self.vendor_name,
                self._config.name or self._config.id,
                type(exc).__name__,
                exc,
            )
            return []
        items = payload.get("Items") if isinstance(payload, dict) else None
        return items if isinstance(items, list) else []

    # ------------------------------------------------------------ MediaServer
    def test_connection(self) -> ConnectionResult:
        """Probe ``/System/Info`` for identity and credential validation."""
        if not self._config.url:
            return ConnectionResult(ok=False, message=f"{self.vendor_name} URL is required")
        if not self._token():
            return ConnectionResult(ok=False, message=f"{self.vendor_name} access token / API key is required")

        try:
            response = self._request("GET", "/System/Info")
            response.raise_for_status()
            data = response.json()
            return ConnectionResult(
                ok=True,
                server_id=str(data.get("Id") or "") or None,
                server_name=str(data.get("ServerName") or "") or None,
                version=str(data.get("Version") or "") or None,
                message="Connected",
            )
        except requests.exceptions.SSLError as exc:
            return ConnectionResult(ok=False, message=ssl_failed_message(exc))
        except requests.exceptions.Timeout:
            return ConnectionResult(
                ok=False,
                message=timed_out_message(self.vendor_name, self._config.url, int(self._config.timeout or 30)),
            )
        except requests.exceptions.ConnectionError as exc:
            return ConnectionResult(
                ok=False,
                message=unreachable_message(self.vendor_name, self._config.url, exc),
            )
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status == 401:
                msg = f"{self.vendor_name} rejected the access token (401)"
            elif status == 403:
                msg = f"Access denied by {self.vendor_name} server (403)"
            else:
                msg = f"{self.vendor_name} returned HTTP {status}"
            return ConnectionResult(ok=False, message=msg)
        except (ValueError, requests.RequestException) as exc:
            return ConnectionResult(ok=False, message=f"Couldn't test the connection: {exc}")

    def _trigger_path_deleted(self, server_view_path: str) -> None:
        """Tell the server a previously-imported file is gone.

        Same ``/Library/Media/Updated`` endpoint as ``_trigger_path_refresh``
        but with ``UpdateType:"Deleted"``, so the stale library row is dropped
        instead of lingering until the next filesystem-monitor or scheduled
        scan. Used after Radarr/Sonarr upgrade webhooks list the replaced
        release in ``deletedFiles[]``. Best-effort; the base wrapper logs
        a failure as a warning.
        """
        response = self._request(
            "POST",
            "/Library/Media/Updated",
            json_body={"Updates": [{"Path": server_view_path, "UpdateType": "Deleted"}]},
        )
        response.raise_for_status()
        logger.info("[{}] Notified deleted path: {}", self.name, server_view_path)

    def _probe_system_version(self) -> tuple[str, str]:
        """Read the server version from ``/System/Info``.

        Returns:
            ``(version, error)``: ``error`` is empty on success, otherwise the
            reason the probe failed (and ``version`` is empty).
        """
        try:
            response = self._request("GET", "/System/Info")
            response.raise_for_status()
            data = response.json() or {}
            return str(data.get("Version") or ""), ""
        except Exception as exc:
            logger.debug("Version probe failed for {!r}: {}", self.name, exc)
            return "", f"Could not read /System/Info: {exc}"

    def _virtual_folders(self) -> list[dict]:
        """Every library as ``/Library/VirtualFolders`` lists it.

        Raises:
            _VirtualFoldersShapeError: The response wasn't a list.
            Exception: Any request or JSON failure, unchanged.
        """
        response = self._request("GET", "/Library/VirtualFolders")
        response.raise_for_status()
        folders = response.json()
        if not isinstance(folders, list):
            raise _VirtualFoldersShapeError(f"{self.vendor_name} sent its library list in a format this app can't read")
        return [raw for raw in folders if isinstance(raw, dict)]

    def _video_library_folders(self) -> list[tuple[str, dict]]:
        """``(library_id, raw)`` of each video library (:meth:`_virtual_folders`, which says what it raises).

        Music/photo/book libraries are skipped: they carry no preview options
        (issue #237).
        """
        return [(library_folder_id(raw), raw) for raw in self._virtual_folders() if is_video_library_folder(raw)]

    def _update_video_library_options(
        self,
        edit: Callable[[str, dict], list[str]],
        *,
        library_ids: Collection[str] | None = None,
        key_per_flag: bool = True,
    ) -> dict[str, str]:
        """Rewrite ``LibraryOptions`` on video libraries via ``edit`` and POST the changed ones.

        The endpoint is a wholesale replace, so the full existing options dict
        is posted back with only the edited keys changed; omitted fields would
        revert to their defaults.

        Args:
            edit: ``edit(library_id, options)`` mutates ``options`` in place and
                returns the flag names it changed (empty to leave the library alone).
            library_ids: Restrict to these libraries; ``None`` means all.
            key_per_flag: Result keys are ``"<library_id>:<flag>"`` when True,
                else just ``"<library_id>"``.

        Returns:
            Per-key ``"ok"`` / ``"error: ..."``; a failure to list libraries
            collapses to a single ``"_global"`` entry.
        """
        try:
            folders = self._video_library_folders()
        except _VirtualFoldersShapeError as exc:
            return {"_global": str(exc)}
        except Exception as exc:
            return {"_global": f"failed to fetch libraries: {exc}"}

        results: dict[str, str] = {}
        for lib_id, raw in folders:
            if library_ids is not None and lib_id not in library_ids:
                continue
            options = dict(raw.get("LibraryOptions") or {})
            changed = edit(lib_id, options)
            if not changed:
                continue
            keys = [f"{lib_id}:{flag}" for flag in changed] if key_per_flag else [lib_id]
            try:
                update = self._request(
                    "POST",
                    "/Library/VirtualFolders/LibraryOptions",
                    json_body={"Id": lib_id, "LibraryOptions": options},
                )
                update.raise_for_status()
                outcome = "ok"
            except Exception as exc:
                logger.warning(
                    "Could not update {} library {} settings on server {!r}: {}",
                    self.vendor_name,
                    lib_id,
                    self.name,
                    exc,
                )
                outcome = f"error: {exc}"
            for key in keys:
                results[key] = outcome
        return results

    def list_libraries(self) -> list[Library]:
        """List "Virtual Folders" with their folder paths.

        Both vendors expose ``/Library/VirtualFolders`` returning each
        library's name, id, and one or more ``Locations`` (server-side
        paths). Per-library ``enabled`` is sourced from the existing
        snapshot in ``self._config.libraries`` so the user's toggle
        survives a refresh.

        Raises:
            Exception: The server couldn't be reached, refused, or sent something other than a list.
        """
        existing_enabled = {lib.id: lib.enabled for lib in self._config.libraries}
        libraries: list[Library] = []
        for raw in self._virtual_folders():
            lib_id = library_folder_id(raw)
            name = str(raw.get("Name") or "")
            locations = tuple(str(loc) for loc in (raw.get("Locations") or []))
            kind = str(raw.get("CollectionType") or "") or None
            enabled = existing_enabled.get(lib_id, True)
            libraries.append(
                Library(
                    id=lib_id,
                    name=name,
                    remote_paths=locations,
                    enabled=enabled,
                    kind=kind,
                )
            )
        return libraries

    def _fetch_media_sources(self, item_id: str) -> list[tuple[str, str]]:
        """Return ``[(version_item_id, source_path)]`` for every MediaSource of an item.

        Alternate-version (merged) items collapse to a single ``/Items`` row
        whose top-level ``Path`` is only the *primary* version; the other
        versions live in ``MediaSources``. A targeted ``Fields=MediaSources``
        fetch surfaces them all inline (verified on Jellyfin 10.11 and Emby).

        The item of a version is its source's ``ItemId`` on Emby, whose ``Id`` is
        ``mediasource_<item id>``, and the source's ``Id`` on Jellyfin. Jellyfin
        keys trickplay on it (``GetItemById(mediaSourceId ?? itemId)`` since
        10.11.5), so off-media trickplay lands in each version's own directory.

        Returns ``[]`` when the sources can't be read; the caller then keeps the
        primary path only.
        """
        params: dict[str, Any] = {"Ids": item_id, "Fields": "Path,MediaSources"}
        user_id = self._user_id()
        if user_id:
            params["UserId"] = user_id
        try:
            response = self._request("GET", "/Items", params=params)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("the answer isn't an object")
        except Exception as exc:  # noqa: BLE001 — degrade to primary-only on any error
            logger.warning(
                "Could not read the versions of {} item {} on server {!r} ({}: {}). "
                "Only its main version is used this time.",
                self.vendor_name,
                item_id,
                self.name,
                type(exc).__name__,
                exc,
            )
            return []
        items = data.get("Items") or []
        if not items or not isinstance(items[0], dict):
            return []
        return [(str(src.get("ItemId") or src.get("Id") or ""), str(src["Path"])) for src in _media_sources(items[0])]

    def _fetch_item_fields(self, item_id: str, fields: str, *, raise_no_answer: bool = False) -> dict[str, Any] | None:
        """Fetch one item with extra ``Fields`` using the endpoint that works for this auth shape.

        The id is URL-quoted into the per-user path, so an id from an API caller can't reach another endpoint.

        Raises:
            requests.RequestException: With ``raise_no_answer``, when the server gave no HTTP answer
                (``NO_ANSWER_ERRORS``); otherwise every failure returns None.
        """
        user_id = self._user_id()
        try:
            if user_id:
                quoted = urllib.parse.quote(str(item_id), safe="")
                resp = self._request("GET", f"/Users/{user_id}/Items/{quoted}", params={"Fields": fields})
                resp.raise_for_status()
                data = resp.json()
            else:
                resp = self._request("GET", "/Items", params={"Ids": item_id, "Fields": fields})
                resp.raise_for_status()
                items = resp.json().get("Items") or []
                data = items[0] if items else None
        except Exception as exc:
            if raise_no_answer and isinstance(exc, NO_ANSWER_ERRORS):
                raise
            logger.debug("{} item field lookup failed for {}: {}", self.vendor_name, item_id, exc)
            return None
        return data if isinstance(data, dict) else None

    def item_missing(self, item_id: str) -> bool | None:
        """Whether the server says it has no item with this id (deleted, or its file moved to a new item).

        Args:
            item_id: Server item id.

        Returns:
            True when the server answers that the item doesn't exist, False when it lists it, None when it couldn't be
            asked (a timeout, an error answer).
        """
        user_id = self._user_id()
        try:
            if user_id:
                quoted = urllib.parse.quote(str(item_id), safe="")
                resp = self._request("GET", f"/Users/{user_id}/Items/{quoted}")
                if resp.status_code == 404:
                    return True
                return False if resp.status_code == 200 else None
            resp = self._request("GET", "/Items", params={"Ids": item_id})
            if resp.status_code != 200:
                return None
            items = resp.json().get("Items")
        except (requests.RequestException, ValueError, AttributeError) as exc:
            logger.debug("{} item lookup failed for {}: {}", self.vendor_name, item_id, type(exc).__name__)
            return None
        return not items if isinstance(items, list) else None

    def get_chapter_markers(self, item_id: str, *, raise_no_answer: bool = False) -> list[dict[str, Any]] | None:
        """Chapter rows with Emby's marker types (``IntroStart``/``IntroEnd``/``CreditsStart``/``Chapter``).

        Args:
            item_id: Server item id.
            raise_no_answer: Raise instead of returning None when the server gave no HTTP answer.

        Returns:
            ``[{"marker_type", "start_ms", "name"}]`` in the server's order (rows without a usable integer start
            are skipped), or None when the item couldn't be fetched.

        Raises:
            requests.RequestException: With ``raise_no_answer``: one of ``NO_ANSWER_ERRORS``.
        """
        item = self._fetch_item_fields(item_id, "Chapters", raise_no_answer=raise_no_answer)
        return None if item is None else _chapter_rows(item)

    def get_runtime_ms(self, item_id: str) -> int | None:
        """The item's length, from the ``RunTimeTicks`` every item answer carries (100 ns ticks).

        Args:
            item_id: Server item id.

        Returns:
            Milliseconds, or None when the item couldn't be fetched or has no length yet.
        """
        # "Path" only because both servers need a valid field to ask for; the length comes with any item answer.
        item = self._fetch_item_fields(item_id, "Path")
        ticks = item.get("RunTimeTicks") if item else None
        if isinstance(ticks, bool) or not isinstance(ticks, int) or ticks <= 0:
            return None
        return ticks // 10_000

    def get_chapters_and_versions(
        self, item_id: str
    ) -> tuple[list[dict[str, Any]], list[tuple[str, str | None]]] | None:
        """An item's chapter rows and every version of it, in one read.

        Emby keeps each version of a video as its own item with its own chapters, and lists an item's other versions
        as MediaSources next to its own: with an API key only when ``AlternateMediaSources`` is asked for, on the
        per-user route always. Each source names its version's item (``ItemId``). The order is Emby's and needn't put
        the item's own file first.

        Args:
            item_id: Server item id.

        Returns:
            ``(chapter rows as get_chapter_markers returns them, [(server-side path, version item id or None)])``
            (sources without a path left out), or None when the item couldn't be fetched.
        """
        item = self._fetch_item_fields(item_id, "Chapters,MediaSources,AlternateMediaSources")
        if item is None:
            return None
        versions = [
            (str(source["Path"]), str(source["ItemId"]) if source.get("ItemId") else None)
            for source in _media_sources(item)
        ]
        return _chapter_rows(item), versions

    def get_plugin_names(self) -> list[str] | None:
        """Names of the plugins installed on the server (``GET /Plugins``, administrators only on Jellyfin).

        Returns:
            The names in the server's order, or None when the list couldn't be read.
        """
        try:
            resp = self._request("GET", "/Plugins", timeout=10)
        except requests.RequestException as exc:
            logger.debug("{} plugin list failed on {}: {}", self.vendor_name, self.name, type(exc).__name__)
            return None
        if resp.status_code != 200:
            return None
        try:
            body = resp.json()
        except ValueError:
            return None
        if not isinstance(body, list):
            return None
        return [str(p["Name"]) for p in body if isinstance(p, dict) and p.get("Name")]

    # A valid item id no library item has, per vendor: the admin-only Markers route answers it without touching an item.
    _BRIDGE_ACCESS_PROBE_ID = ""

    def get_bridge_info(self) -> dict[str, Any] | None:
        """Bridge plugin presence, version and feature list.

        Returns:
            ``{"installed": bool, "version": str | None, "features": list[str]}``, or None when the server
            can't be reached (transport error or a 5xx, which Jellyfin answers to every route while starting up).
        """
        not_installed: dict[str, Any] = {"installed": False, "version": None, "features": []}
        try:
            resp = self._request("GET", "/MediaPreviewBridge/Ping", timeout=10)
        except requests.RequestException as exc:
            logger.debug("Bridge ping failed on {}: {}", self.name, type(exc).__name__)
            return None
        if resp.status_code >= 500:
            return None
        if resp.status_code != 200:
            return not_installed
        try:
            payload = resp.json()
        except ValueError:
            return not_installed
        if not isinstance(payload, dict):
            return not_installed
        # Jellyfin's plugin answers camelCase, Emby keeps the C# PascalCase names.
        features = payload.get("features", payload.get("Features"))
        return {
            "installed": bool(payload.get("ok", payload.get("Ok"))),
            "version": payload.get("version", payload.get("Version")),
            "features": [str(f) for f in features] if isinstance(features, list) else [],
        }

    def get_bridge_markers_access(self) -> str | None:
        """Whether this server's credentials may use the Bridge markers routes, which need an administrator.

        Probes with an id no item has: an authorised caller gets the plugin's "item not found".

        Returns:
            ``"ok"``; ``"unauthorized"`` (401: credentials rejected); ``"forbidden"`` (403: not an administrator);
            None when it couldn't be told (unreachable, no route, other status).
        """
        try:
            resp = self._request("GET", f"/MediaPreviewBridge/Markers/{self._BRIDGE_ACCESS_PROBE_ID}", timeout=10)
        except requests.RequestException as exc:
            logger.debug("Bridge markers access probe failed on {}: {}", self.name, type(exc).__name__)
            return None
        if resp.status_code == 401:
            return "unauthorized"
        if resp.status_code == 403:
            return "forbidden"
        if resp.status_code == 200:
            return "ok"
        if resp.status_code == 404:
            try:
                body = resp.json()
            except ValueError:
                return None
            return "ok" if isinstance(body, dict) and "error" in body else None
        return None

    def get_external_ids(self, item_id: str) -> dict[str, Any] | None:
        """ProviderIds (series ids for episodes) plus season/episode numbers.

        Episodes take tmdb/imdb/tvdb ONLY from the series' own ProviderIds. If ``SeriesId`` is
        missing, or the series re-fetch fails or returns nothing, the ids stay ``None``
        (season/episode are still reported) — the episode's own (per-episode) ProviderIds are
        never used as a stand-in for the series', since a wrong id would route another show's
        markers to this file. Movies never report a ``tvdb`` id (different id space to
        tmdb/imdb). Unrecognised item types report no ids at all. A movie also reports its ``title``, ``year`` and
        ``original_title``. An episode also reports its own TheTVDB id (``episode_tvdb``), the series' ``DisplayOrder``
        as ``episode_order`` and whether the file holds several episodes (``multi_episode``); a field the server
        doesn't give is None.
        """
        item = self._fetch_item_fields(
            item_id, "ProviderIds,ParentIndexNumber,IndexNumber,IndexNumberEnd,SeriesId,OriginalTitle"
        )
        if item is None:
            return None
        item_type = str(item.get("Type") or "")
        kind = {"Movie": "movie", "Episode": "episode"}.get(item_type, "unknown")
        out: dict[str, Any] = {
            "kind": kind,
            "tmdb": None,
            "imdb": None,
            "tvdb": None,
            "season": None,
            "episode": None,
        }
        if kind == "unknown":
            return out

        allowed_schemes: tuple[str, ...]
        if kind == "episode":
            out["season"] = item.get("ParentIndexNumber")
            out["episode"] = item.get("IndexNumber")
            episode_providers = {str(k).lower(): str(v) for k, v in (item.get("ProviderIds") or {}).items() if v}
            out["episode_tvdb"] = episode_providers.get("tvdb")
            out["episode_order"] = None
            first, last = item.get("IndexNumber"), item.get("IndexNumberEnd")
            out["multi_episode"] = isinstance(first, int) and isinstance(last, int) and last > first
            # A series that can't be read leaves the order unknown, never the default.
            series_id = item.get("SeriesId")
            if not series_id:
                return out
            series = self._fetch_item_fields(str(series_id), "ProviderIds,DisplayOrder")
            if series is None:
                out["episode_order"] = ORDER_UNKNOWN
                return out
            order = series.get("DisplayOrder")
            out["episode_order"] = str(order).strip() or None if order is not None else None
            providers_source = series
            allowed_schemes = ("tmdb", "imdb", "tvdb")
        else:
            providers_source = item
            allowed_schemes = ("tmdb", "imdb")  # movies: tvdb is a different id space
            # A movie's own title, for the Intro & Credits job log (an episode is named by its path there).
            out["title"] = item.get("Name") or None
            out["year"] = item.get("ProductionYear") or None
            out["original_title"] = item.get("OriginalTitle") or None

        providers = {str(k).lower(): str(v) for k, v in (providers_source.get("ProviderIds") or {}).items() if v}
        for scheme in allowed_schemes:
            out[scheme] = providers.get(scheme)
        return out

    def media_item_versions(self, raw: dict[str, Any]) -> list[tuple[str, str]]:
        """Yield ``(item_id, path)`` for every version of a ``/Items`` row.

        Single-version items — the overwhelming majority — return the
        top-level ``(Id, Path)`` with **no** extra network call. Multi-version
        items (``MediaSourceCount > 1``) trigger one targeted MediaSources
        fetch and return one ``(sourceId, sourcePath)`` per version: the
        Emby/Jellyfin analog of the Plex #268 per-MediaPart fan-out.

        The per-version ``sourceId`` becomes the MediaItem id so off-media
        trickplay (GUID-keyed) lands in each version's own directory; the
        ``sourcePath`` drives both the media-adjacent layout and the canonical
        local path. Empty when the row carries no usable path.

        Vendor note — this fan-out only fires on **Jellyfin**, and that's
        correct. Jellyfin hides alternate versions behind a single merged
        ``/Items`` row (``MediaSourceCount > 1``; alternates only via a
        targeted ``Fields=MediaSources`` fetch), so we must fan out. Emby
        (verified live on 4.9.5) instead returns each version as its OWN
        ``/Items`` row in the scan view — ``list_items`` queries without a
        ``UserId``, and only the per-user view merges versions for display —
        so both versions are already enumerated, each row has no
        ``MediaSourceCount`` (``count == 1`` here), and we yield one per row
        with no extra round-trip. Emby was never affected by the bug; this is
        a verified no-op there.
        """
        item_id = str(raw.get("Id") or "")
        top_path = str(raw.get("Path") or "")
        try:
            count = int(raw.get("MediaSourceCount") or 1)
        except (TypeError, ValueError):
            count = 1
        if count <= 1 or not item_id:
            return [(item_id, top_path)] if top_path else []
        versions = [(sid or item_id, spath) for sid, spath in self._fetch_media_sources(item_id)]
        # Fall back to the primary path if the sources fetch failed or was empty.
        return versions or ([(item_id, top_path)] if top_path else [])

    def iter_items(
        self, params: dict[str, Any], *, cancel_check: Callable[[], bool] | None = None
    ) -> Iterator[dict[str, Any]]:
        """Yield every row of a ``GET /Items`` query, page by page.

        Both servers cut a page at ``Limit`` without saying so, so pages are asked for until one comes back short or
        ``TotalRecordCount`` is reached. A failed page is tried again, with growing waits, unless the server's answer
        means asking again can't work.

        Args:
            params: The query. ``Limit`` and ``StartIndex`` are set here.
            cancel_check: Stops the listing when it returns True; the caller must check it too, since the rows
                yielded by then are not the whole result.

        Raises:
            Exception: The last error of a page that couldn't be read.
        """
        start_index = 0
        while True:
            page_params = {**params, "Limit": _LIST_ITEMS_PAGE_SIZE, "StartIndex": start_index}
            for attempt in range(1, _LIST_ITEMS_MAX_ATTEMPTS + 1):
                if cancel_check is not None and cancel_check():
                    return
                try:
                    response = self._request("GET", "/Items", params=page_params, timeout=_LIST_ITEMS_TIMEOUT_S)
                    response.raise_for_status()
                    payload = response.json()
                    if not isinstance(payload, dict):
                        raise ValueError("the answer isn't an object")
                    break
                except Exception as exc:
                    if attempt >= _LIST_ITEMS_MAX_ATTEMPTS or not _can_pass(exc):
                        raise
                    wait = _LIST_ITEMS_RETRY_BASE_WAIT_S * (2 ** (attempt - 1))
                    logger.info(
                        "{} /Items page (library={}, StartIndex={}) attempt {}/{} failed "
                        "({}: {}); retrying in {:.1f}s.",
                        self.vendor_name,
                        params.get("ParentId"),
                        start_index,
                        attempt,
                        _LIST_ITEMS_MAX_ATTEMPTS,
                        type(exc).__name__,
                        exc,
                        wait,
                    )
                    if not _wait_unless_cancelled(wait, cancel_check):
                        return

            rows = payload.get("Items") or []
            # One line per page: listing a very large library takes long enough to look frozen without it.
            total = payload.get("TotalRecordCount")
            page_n = (start_index // _LIST_ITEMS_PAGE_SIZE) + 1
            if isinstance(total, int) and total > 0:
                total_pages = (total + _LIST_ITEMS_PAGE_SIZE - 1) // _LIST_ITEMS_PAGE_SIZE
                logger.info(
                    "{} /Items page {}/{} (library={}, StartIndex={}, items returned={}, library total={})",
                    self.vendor_name,
                    page_n,
                    total_pages,
                    params.get("ParentId"),
                    start_index,
                    len(rows),
                    total,
                )
            else:
                logger.info(
                    "{} /Items page {} (library={}, StartIndex={}, items returned={})",
                    self.vendor_name,
                    page_n,
                    params.get("ParentId"),
                    start_index,
                    len(rows),
                )
            yield from rows

            start_index += len(rows)
            if len(rows) < _LIST_ITEMS_PAGE_SIZE or (isinstance(total, int) and start_index >= total):
                return

    def list_items(
        self, library_id: str, *, sort_by: str | None = None, cancel_check: Callable[[], bool] | None = None
    ) -> Iterator[MediaItem]:
        """Yield every video :class:`MediaItem` inside the given library (paged by :meth:`iter_items`).

        A library whose first page can't be read is skipped with a warning. A later page that can't be read raises:
        returning quietly would pass off part of a library as the whole of it.
        """
        fields = "Path,MediaSourceCount,DateCreated,OriginalTitle"
        if self.type is ServerType.EMBY:
            # Emby omits release years unless requested; Jellyfin includes
            # them in the base DTO and does not define this ItemFields value.
            fields += ",ProductionYear"
        params = {
            "ParentId": library_id,
            "IncludeItemTypes": "Movie,Episode",
            "Recursive": "true",
            # MediaSourceCount is a cheap scalar — it lets us emit one
            # MediaItem per *version* (see media_item_versions) without
            # paying a heavy Fields=MediaSources fetch on every row.
            "Fields": fields,
            **_NO_BOXSET_COLLAPSE,
        }
        if sort_by in ("newest", "oldest"):
            params["SortBy"] = "DateCreated"
            params["SortOrder"] = "Descending" if sort_by == "newest" else "Ascending"
        received = 0
        try:
            for raw in self.iter_items(params, cancel_check=cancel_check):
                received += 1
                if not isinstance(raw, dict):
                    continue
                title = _format_emby_title(raw)
                # #268 (Emby/Jellyfin): a single library item can hold several
                # versions (alternate/merged versions), each a distinct file.
                # Emit one MediaItem per version so every version gets a
                # preview; single-version items pay no extra round-trip.
                media_type = str(raw.get("Type") or "").lower() or None
                original_title = different_title(raw.get("OriginalTitle"), title) if media_type == "movie" else None
                for version_id, version_path in self.media_item_versions(raw):
                    yield MediaItem(
                        id=version_id,
                        library_id=library_id,
                        title=title,
                        remote_path=version_path,
                        added_at=parse_added_at(raw.get("DateCreated"), naive_is_utc=True),
                        media_type=media_type,
                        series_id=metadata_id(raw.get("SeriesId")),
                        season_number=metadata_integer(raw.get("ParentIndexNumber")),
                        year=metadata_integer(raw.get("ProductionYear"), minimum=1),
                        original_title=original_title,
                    )
        except Exception as exc:
            if not received:
                logger.warning(
                    "Could not list items in {} library {} ({}: {}). This library will be skipped for this run: "
                    "verify the server is reachable, the API key / token is still valid, and that the library "
                    "hasn't been deleted on the server side.",
                    self.vendor_name,
                    library_id,
                    type(exc).__name__,
                    exc,
                )
                return
            logger.error(
                "Partial enumeration of {} library {}: the page starting at StartIndex={} couldn't be read "
                "({}: {}). {} item(s) already listed; this library is INCOMPLETE. Re-run the scan once the "
                "server is healthy to pick up the rest.",
                self.vendor_name,
                library_id,
                received,
                type(exc).__name__,
                exc,
                received,
            )
            raise

    def _user_scope(self) -> dict[str, str]:
        """``UserId`` when the sign-in has one: without it Jellyfin lists nothing outside the public catalogue."""
        user_id = self._user_id()
        return {"UserId": user_id} if user_id else {}

    def _search_rows(
        self, sq: SearchQuery, limit: int, *, fields: str, series_fields: str | None
    ) -> Iterator[dict[str, Any]]:
        """``/Items`` rows matching a parsed query, best first and each item once.

        Two passes. Shows by ``NameStartsWith`` first (skipped when ``series_fields`` is None), then ``searchTerm``
        over shows, movies and episodes, ranked here: ``searchTerm`` alone matches substrings without ranking, so
        "the boys" would list every title with "boys" in it first. The second pass also finds the shows the first
        can't: Jellyfin's ``NameStartsWith`` misses titles starting "The".

        The second request is only sent if the caller reads that far. With an ``S##E##`` query, only that episode
        (and whole shows, for the caller to look into) comes back.
        """
        seen: set[str] = set()
        common = {"Recursive": "true", **self._user_scope()}
        if series_fields is not None:
            shows = self.query_items(
                {
                    "NameStartsWith": sq.title,
                    "IncludeItemTypes": "Series",
                    "Fields": series_fields,
                    "Limit": "10",
                    **common,
                }
            )
            for row in shows:
                # The type is checked again in case a server ignores IncludeItemTypes.
                if isinstance(row, dict) and str(row.get("Type") or "") == "Series":
                    seen.add(str(row.get("Id") or ""))
                    yield row

        rows = self.query_items(
            {
                "searchTerm": sq.title,
                "IncludeItemTypes": "Series,Movie,Episode",
                "Fields": fields,
                # More than asked for, so the ranking has something to choose from.
                "Limit": str(min(int(limit) * 4, 200)),
                **common,
            }
        )
        candidates = [
            (_format_emby_title(row), str(row.get("Type") or "").lower(), row) for row in rows if isinstance(row, dict)
        ]
        for row in filter_and_rank(sq, candidates, limit=limit * 2):
            if sq.has_episode and row.get("Type") != "Series":
                wanted = ("Episode", sq.season, sq.episode)
                if (row.get("Type"), row.get("ParentIndexNumber"), row.get("IndexNumber")) != wanted:
                    continue
            item_id = str(row.get("Id") or "")
            if item_id not in seen:
                seen.add(item_id)
                yield row

    def _series_episodes(self, series_id: str, sq: SearchQuery) -> list[dict[str, Any]]:
        """A show's episodes, or the one an ``S##E##`` query asks for. Empty when they can't be read."""
        params = {
            "Fields": "Path,IndexNumber,ParentIndexNumber",
            "Limit": str(self._EPISODE_LIMIT),
            **self._user_scope(),
        }
        if sq.has_episode:
            params["Season"] = str(sq.season)
        try:
            response = self._request("GET", f"/Shows/{series_id}/Episodes", params=params)
            response.raise_for_status()
            rows = response.json().get("Items") or []
        except Exception as exc:
            logger.debug("[{}] Episodes lookup for series {} failed: {}", self.name, series_id, exc)
            return []
        return [
            row
            for row in rows
            if isinstance(row, dict) and (not sq.has_episode or row.get("IndexNumber") == sq.episode)
        ]

    def search_items(self, query: str, limit: int = 50) -> list[MediaItem]:
        """Return up to ``limit`` files whose title matches ``query``, best match first; a show counts as its episodes.

        See :meth:`_search_rows` for how the matches are found. An empty query returns an empty list.
        """
        sq = SearchQuery.parse(query)
        if sq.is_empty:
            return []

        results: list[MediaItem] = []
        listed: set[str] = set()
        matches = self._search_rows(
            sq, limit, fields="Path,IndexNumber,ParentIndexNumber,SeriesId", series_fields="Path"
        )
        for match in matches:
            if match.get("Type") == "Series":
                series_id = str(match.get("Id") or "")
                files = [(row, series_id) for row in self._series_episodes(series_id, sq)] if series_id else []
            else:
                files = [(match, "")]
            for row, series_id in files:
                path = str(row.get("Path") or "")
                item_id = str(row.get("Id") or "")
                if not path or item_id in listed:
                    continue
                listed.add(item_id)
                results.append(
                    MediaItem(
                        id=item_id,
                        library_id=str(row.get("ParentId") or series_id),
                        title=_format_emby_title(row),
                        remote_path=path,
                    )
                )
                if len(results) >= limit:
                    return results

        if not results:
            # At INFO so "why doesn't search work" can be answered without debug logging.
            logger.info(
                "[{}] Search returned no results for {!r} (parsed title={!r}, S{}E{})",
                self.name,
                sq.raw,
                sq.title,
                sq.season,
                sq.episode,
            )
        return results

    def search_suggestions(self, query: str, limit: int = 20) -> list[MediaSuggestion]:
        """Show, movie and episode matches for the Manual Generation picker.

        Unlike :meth:`search_items`, a show stays one ``show`` suggestion carrying its folder ``Path`` (the
        dispatcher expands it into episodes). A query naming an episode leaves shows out.
        """
        sq = SearchQuery.parse(query)
        if sq.is_empty:
            return []

        suggestions: list[MediaSuggestion] = []
        matches = self._search_rows(
            sq,
            limit,
            fields="Path,ProductionYear,RecursiveItemCount,IndexNumber,ParentIndexNumber",
            series_fields=None if sq.has_episode else "Path,ProductionYear,RecursiveItemCount",
        )
        for row in matches:
            is_show = row.get("Type") == "Series"
            path = str(row.get("Path") or "")
            if not path or (is_show and sq.has_episode):
                continue
            child_count = None
            if is_show:
                kind, title = "show", str(row.get("Name") or "")
                counts = (row.get("RecursiveItemCount"), row.get("ChildCount"))
                child_count = next((count for count in counts if isinstance(count, int)), None)
            else:
                kind = "episode" if row.get("Type") == "Episode" else "movie"
                title = _format_emby_title(row)
            year = row.get("ProductionYear")
            suggestions.append(
                MediaSuggestion(
                    kind=kind,
                    title=title,
                    year=year if isinstance(year, int) else None,
                    remote_paths=(path,),
                    library_id=str(row.get("ParentId") or ""),
                    child_count=child_count,
                )
            )
            if len(suggestions) >= limit:
                break
        return suggestions

    def resolve_item_to_remote_paths(self, item_id: str) -> list[tuple[str, str]]:
        """Return ``[(sourceId, path)]`` for EVERY version of ``item_id``.

        Native-webhook analog of :meth:`media_item_versions`: a Jellyfin merged
        item exposes its alternate versions only via ``MediaSources``, so a
        webhook that resolves the parent id must fan out to one dispatch per
        source. Each ``sourceId`` is the per-version GUID Jellyfin keys
        trickplay on, so off-media previews land in the right per-version dir.

        Emby items are already one-per-version (its ``/Items`` lists each
        separately and a webhook carries the specific version's id), so this
        returns that single source — no fan-out, matching the scan behaviour.
        Falls back to :meth:`resolve_item_to_remote_path` if the MediaSources
        fetch is empty.
        """
        versions = [(sid or item_id, path) for sid, path in self._fetch_media_sources(item_id)]
        if versions:
            return versions
        path = self.resolve_item_to_remote_path(item_id)
        return [(item_id, path)] if path else []

    def resolve_item_to_remote_path(self, item_id: str) -> str | None:
        """Return ``MediaSources[0].Path`` (or top-level ``Path``) for ``item_id``.

        Three vendor-specific quirks need accommodating:

        * Emby's bare ``/Items/{id}`` returns 404 when no user context is
          attached → use the per-user endpoint
          ``/Users/{userId}/Items/{id}`` whenever a ``user_id`` was
          captured (password auth flow).
        * Jellyfin's bare ``/Items/{id}`` returns **400** under any auth
          shape (the route signature changed across versions).
        * The plural ``/Items?Ids={id}`` works for both vendors and both
          auth shapes; we use it as the universal fallback.

        Prefers ``MediaSources[0].Path`` over the top-level ``Path``
        because some item types only populate the media source.
        The endpoint choice lives in :meth:`_fetch_item_fields`.
        """
        data = self._fetch_item_fields(item_id, "Path,MediaSources")
        if data is None:
            return None

        sources = _media_sources(data)
        if sources:
            return str(sources[0]["Path"])

        path = str(data.get("Path") or "")
        return path or None

    def _resolve_one_path(self, server_view_path: str, *, library_ids: Collection[str] | None = None) -> str | None:
        """Cached per-server-view-path lookup.

        The base class loops mapped candidates through this hook (see
        :meth:`MediaServer.resolve_remote_path_to_item_id`). This
        wrapper TTL-caches **positive** results — the dominant cost
        is a Pass-2 enumeration (~30s cold on a 200K-item Jellyfin)
        and the same server is typically asked about 200+ files in a
        row during a full-library scan.

        **Negative** results are NOT cached. The retry queue
        (``processing/retry_queue.py``) captures the registry — and
        therefore this server instance — in a closure when it arms a
        chain on ``PUBLISHED_PENDING_REGISTRATION``. The chain's
        first two backoff intervals (60s + 120s) both sit inside the
        300s positive-TTL window, so a cached ``None`` from the
        originating dispatch would force every early retry to
        short-circuit without re-querying — even after the server had
        finished indexing the file seconds later. Seen on a real server:
        Jellyfin finished scanning within ~60s of the chain starting,
        but the cached ``None`` lasted the full 300s TTL and wasted
        attempts #1 and #2 (both returned in 0.0s instead of
        re-hitting the Bridge plugin). The chain only recovered at
        attempt #3 (T+480s) when the TTL expired.

        A match is the file's whole path (:meth:`_match_path`). Subclasses
        replace just the uncached body with their vendor-native
        per-path lookup (Emby's ``Path=<exact>`` filter, Jellyfin's
        ``MediaPreviewBridge/ResolvePath``).

        Both vendors look a file up by its path, so ``library_ids`` (the
        caller's library scope) doesn't change the answer.
        """
        del library_ids
        if not server_view_path:
            return None

        now = time.monotonic()
        with self._reverse_lookup_lock:
            cached = self._reverse_lookup_cache.get(server_view_path)
            if cached is not None:
                if cached[0] > now:
                    return cached[1]
                del self._reverse_lookup_cache[server_view_path]
        result = self._uncached_resolve_remote_path_to_item_id(server_view_path)
        if result is not None:
            with self._reverse_lookup_lock:
                self._reverse_lookup_cache[server_view_path] = (now + _REVERSE_LOOKUP_TTL_S, result)
        return result

    def _find_owning_library_id(self, remote_path: str) -> str | None:
        """Return the ParentId of the library whose location prefix contains ``remote_path``.

        Used to scope the reverse-lookup search to a single library
        (1 sec on Jellyfin) instead of enumerating the whole server
        (~30 s when Pass 1 misses on a 200K-item index). Also acts as
        a short-circuit: when ``self._config.libraries`` is populated
        AND no location matches, the file definitively isn't in any
        library on this server, so we can skip the network call
        entirely and return ``None`` in microseconds.

        Returns ``None`` when the cache is empty (libraries not yet
        loaded) so the caller falls through to the legacy unscoped
        search instead of incorrectly short-circuiting on a cold start.
        """
        libs = self._config.libraries or []
        if not libs:
            return None
        if not remote_path:
            return None
        rp = normalize_path(remote_path)
        for lib in libs:
            for loc in lib.remote_paths or ():
                loc_norm = normalize_path(str(loc))
                if loc_norm and (rp == loc_norm or rp.startswith(loc_norm + "/")):
                    return lib.id
        return None

    def _uncached_resolve_remote_path_to_item_id(self, remote_path: str) -> str | None:
        """Bypass-cache path-to-item-id lookup. See ``resolve_remote_path_to_item_id``."""
        wanted = normalize_path(remote_path or "")
        basename = wanted.rsplit("/", 1)[-1]
        if not basename:
            return None
        stem = os.path.splitext(basename)[0]

        # Library scoping — short-circuits when this server has libraries
        # cached but none of them contain a location prefix matching
        # ``remote_path``. Pre-rebuild this took 28-30 s per file on a
        # 200K-item Jellyfin/Emby; with scoping, the same lookup is
        # ~150 ms when the file isn't in this server's index. When the
        # cache is empty (cold start) parent_id is None and the queries
        # fall back to legacy unscoped behavior.
        parent_id = self._find_owning_library_id(remote_path)
        if parent_id is None and (self._config.libraries or []):
            # Cache populated, no match → definitively not in this server.
            logger.debug(
                "{} reverse-lookup short-circuit for {!r}: no library location prefix matches; skipping API call.",
                self.vendor_name,
                remote_path,
            )
            return None

        # Pass 0 — Name-prefix scoped lookup. The full filename stem the
        # legacy Pass 1 sends to ``searchTerm`` (e.g. "Show (2025) - S01E03 -
        # Title [WEBDL-1080p][EAC3 5.1][h264]-GROUP") tokenises into ~10
        # terms (year, codec tags, brackets, release group) and triggers
        # Emby's full-text scoring loop across every Movie/Episode in scope —
        # 30-76 s and 100% CPU on a 117K-episode library. The fast path
        # extracts just the show/movie title from the path components,
        # uses ``NameStartsWith`` (B-tree on the indexed Name column,
        # ~10 ms), then enumerates only the matching Series/Movies for a
        # local basename check. Empirical: ~10-20 ms per call vs 30-76 s,
        # with 100% Id agreement against Pass 1+2 across 22 real paths.
        #
        # Two miss flavours, distinguished by ``definitive_miss``:
        # * ``definitive_miss=True`` — prefix extracted cleanly AND
        #   ``NameStartsWith`` (scoped by the known ParentId) returned
        #   zero candidates. No item in this library starts with that
        #   prefix; the file isn't here. Short-circuit Pass 1+2 — the
        #   30s scoring loop is the dominant cost of multi-server
        #   webhook setups where one server simply doesn't own the
        #   path. (perf #44)
        # * ``definitive_miss=False`` — every other miss case: prefix
        #   extraction failed, cap busted, network/parse error, or
        #   candidates found but local basename match missed. Fall
        #   through to Pass 1+2 to preserve recall on edge cases
        #   (folder name fundamentally differs from Emby's stored
        #   Name, basename slightly varied, etc.).
        #
        # Jellyfin note: ``JellyfinServer`` extends this base class, so
        # the short-circuit applies to it too. Jellyfin's ``Items?Path=``
        # is indexed and cheap (no 30s scoring pathology), so the perf
        # payoff is much smaller there — but the recall trade-off is
        # the same, and it's strictly an improvement (skipping a fast
        # query is still faster than running it). For users with the
        # MediaPreviewBridge plugin installed, ``JellyfinServer._resolve_one_path``
        # short-circuits earlier on the plugin's authoritative answer
        # and never reaches this base implementation at all.
        if parent_id:
            pass0_id, definitive_miss = self._pass0_name_prefix_lookup(remote_path, wanted, parent_id)
            if pass0_id is not None:
                return pass0_id
            if definitive_miss:
                logger.debug(
                    "{} reverse-lookup short-circuit for {!r}: Pass 0 NameStartsWith "
                    "returned 0 candidates with prefix scoped to ParentId={}; skipping "
                    "Pass 1+2 (perf #44).",
                    self.vendor_name,
                    remote_path,
                    parent_id,
                )
                return None

        # Pass 1 — cheap searchTerm query, scoped to the owning library
        # when we have its id.
        pass1_params = {
            "searchTerm": stem,
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Episode",
            "Fields": "Path",
            "Limit": 50,
        }
        if parent_id:
            pass1_params["ParentId"] = parent_id
        try:
            response = self._request("GET", "/Items", params=pass1_params)
            response.raise_for_status()
            hit = self._match_path(response.json().get("Items") or [], wanted)
            if hit:
                return hit
        except requests.ReadTimeout as exc:
            # The full-text search can outlast the timeout on a large library while the server answers
            # everything else, so this alone doesn't mean the server is gone.
            logger.debug("{} reverse-lookup search timed out for {}: {}", self.vendor_name, remote_path, exc)
        except NO_ANSWER_ERRORS as exc:
            raise ServerNoAnswerError(f"{type(exc).__name__}: {exc}") from exc
        except Exception as exc:
            logger.debug("{} reverse-lookup search failed for {}: {}", self.vendor_name, remote_path, exc)

        # Pass 2 — paged enumeration fallback for titles whose tokens (4K, HDR,
        # DV, etc.) the search index quietly drops. Scoped to the owning
        # library when we have its id.
        pass2_params = {
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Episode",
            "Fields": "Path",
            **_NO_BOXSET_COLLAPSE,
        }
        if parent_id:
            pass2_params["ParentId"] = parent_id
        try:
            return self._match_path(self.iter_items(pass2_params), wanted)
        except NO_ANSWER_ERRORS as exc:
            raise ServerNoAnswerError(f"{type(exc).__name__}: {exc}") from exc
        except Exception as exc:
            logger.debug("{} reverse-lookup enumerate failed for {}: {}", self.vendor_name, remote_path, exc)
            return None

    # NameStartsWith fast path — see Pass 0 comment in
    # ``_uncached_resolve_remote_path_to_item_id`` above.

    # Cap on Series/Movie candidates returned by NameStartsWith. We use
    # only the FIRST WORD of the cleaned title as the prefix; common
    # words ("Black"=58, "One"=53, "American"=95, "Be"=256) return
    # large candidate sets on a big library. Walking 500 series +
    # their episode lists is ~2.5 s vs Pass 1's 30-76 s; well worth
    # the extra round-trips to keep recall above 95% on the live
    # miss-audit. Above the cap the fast path aborts and we fall
    # through to Pass 1+2.
    _PASS0_PARENT_CANDIDATE_CAP = 500
    # Per-series episode enumerate Limit. Long-running shows have
    # huge episode counts (Pokémon 1266, Doctor Who 870+, Simpsons
    # 800+) and a low cap silently truncates the result so the local
    # basename match misses the target episode. 2000 covers every
    # practical case; the JSON payload is tolerable (~1 MB on the
    # extreme) since it's local network and only fires on a Pass-0
    # match.
    _EPISODE_LIMIT = 2000

    # ``(YYYY)`` and ``[bracket-tag]`` patterns the show/movie folder
    # accumulates (year, imdb id, release group). Strip both from the
    # candidate before sending to NameStartsWith — Emby's stored Name
    # is the bare title.
    _PASS0_YEAR_RE = re.compile(r"\s*\([0-9]{4}\)\s*")
    _PASS0_BRACKET_RE = re.compile(r"\s*\[[^]]+\]\s*")
    # Emby/Jellyfin's NameStartsWith filter matches against ``SortName``,
    # not ``Name``. SortName strips leading English articles, so
    # "The Matrix" sorts under "Matrix" and "The 'Burbs" under "'Burbs".
    # Empirically confirmed on a real Emby instance: item Name="The 'Burbs"
    # has SortName="'Burbs"; NameStartsWith="The 'Burbs" returns 0,
    # NameStartsWith="'Burbs" returns 1.
    _PASS0_LEADING_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)
    # SortName ALSO normalises Unicode accents away — Name="Pokémon"
    # has SortName="Pokemon". Without normalisation the prefix
    # "Pokémon" returns 0 results from NameStartsWith. Strip combining
    # marks (NFD decompose + filter category Mn) so the prefix matches.
    # Empirically confirmed: NameStartsWith="Pokémon"→0,
    # NameStartsWith="Pokemon"→2 ("Pokémon", "Pokémon Concierge").
    # Episode pattern in basename — ``S01E03``, ``s1e3``, ``1x03`` etc.
    # Used to override the Season-folder heuristic for flat TV layouts
    # (``/Show/episode.mkv`` instead of ``/Show/Season 01/...``). Without
    # this, flat-layout episodes would query for Movie types and miss.
    _PASS0_EPISODE_PATTERN_RE = re.compile(r"(?:S\d+E\d+|s\d+e\d+|\d+x\d+)", re.IGNORECASE)
    _PASS0_LEADING_LETTERS_RE = re.compile(r"[^\W\d_]*")

    def _extract_title_prefix(self, remote_path: str) -> tuple[str, bool] | None:
        """Extract a NameStartsWith candidate + episode/movie kind hint.

        Returns ``(prefix, is_episode)`` where ``prefix`` is the FIRST
        WORD of the cleaned show/movie title (lowercased article
        stripped, accents normalised, year + brackets dropped) and
        ``is_episode`` indicates whether the path resolves to a TV
        episode.

        Why first word only — empirically validated against a 100-item
        random sample of a real Emby library:
        * Path-derived names often differ from Emby's stored Name on
          internal characters: ``"TRON Legacy"`` (path) vs ``"TRON: Legacy"``
          (Emby), ``"Baki-Dou - The Invincible Samurai"`` vs
          ``"BAKI-DOU: The Invincible Samurai"``,
          ``"Larry The Cable Guy Remain Seated"`` vs
          ``"Larry the Cable Guy: Remain Seated"``. NameStartsWith on the
          full path-derived string misses every one of those (~17%
          miss rate). The first word is the most reliable shared prefix.
        * NameStartsWith is case-insensitive on Emby/Jellyfin so
          ``"BAKI"`` ↔ ``"Baki"`` work either way.
        * Local match by basename + path tail still narrows the
          candidate set to the exact target file, so a broader prefix
          doesn't cause false positives — only extra round-trips, capped
          at ``_PASS0_PARENT_CANDIDATE_CAP`` series.

        Returns ``None`` when no usable first word can be derived, in
        which case the caller falls back to Pass 1+2.
        """
        if not remote_path:
            return None
        parts = normalize_path(remote_path).split("/")
        # The title's folder ends at the first season folder ("Season 01", "Staffel 1", "Specials"), else it is the
        # file's own folder.
        folder_end = next((i for i in range(1, len(parts)) if is_season_folder(parts[i])), None)
        is_episode = folder_end is not None
        if folder_end is None:
            folder_end = len(parts) - 1
        if folder_end < 1:
            return None
        candidate = parts[folder_end - 1]
        locations = {normalize_path(str(loc)) for lib in self._config.libraries or [] for loc in lib.remote_paths or ()}
        if "/".join(parts[:folder_end]) in locations:
            # A file kept directly in the library folder: that folder's name says nothing about the title.
            candidate = os.path.splitext(parts[-1])[0]
        if not candidate:
            return None
        # Flat-TV layout fallback: a path like
        #   /TV/Bewitched (1964)/Bewitched (1964) - S05E17 - Title.mkv
        # has no Season folder, so the loop above didn't set is_episode,
        # but the basename clearly carries an episode token. Promote.
        basename = parts[-1]
        if not is_episode and self._PASS0_EPISODE_PATTERN_RE.search(basename):
            is_episode = True

        cleaned = self._PASS0_YEAR_RE.sub(" ", candidate)
        cleaned = self._PASS0_BRACKET_RE.sub(" ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        cleaned = self._PASS0_LEADING_ARTICLE_RE.sub("", cleaned, count=1).strip()
        # SortName drops accents (Pokémon → Pokemon). NFD decomposes
        # base+combining-mark, then drop everything in category Mn.
        cleaned = "".join(c for c in unicodedata.normalize("NFD", cleaned) if unicodedata.category(c) != "Mn")
        cleaned = cleaned.strip()
        if not cleaned:
            return None
        # First word only — see method docstring for rationale.
        # Only its leading letters: how a server sorts "-", "'", "." and numbers is its own setting.
        first = self._PASS0_LEADING_LETTERS_RE.match(cleaned.split(maxsplit=1)[0]).group()
        if len(first) < 2:
            return None
        return first, is_episode

    def _pass0_name_prefix_lookup(
        self,
        remote_path: str,
        wanted: str,
        parent_id: str,
    ) -> tuple[str | None, bool]:
        """Try NameStartsWith → per-Series enumerate before slow Pass 1+2.

        Returns:
            ``(item_id, definitive_miss)``:

            * ``(str, _)`` — found; ``item_id`` is the resolved Emby Id.
            * ``(None, True)`` — Pass 0 conclusively confirmed the file
              isn't in this library. Specifically: prefix extracted
              cleanly AND ``NameStartsWith`` (scoped by ``ParentId``)
              returned zero candidates. Caller skips Pass 1+2 (perf #44).
            * ``(None, False)`` — Pass 0 was indeterminate. Caller falls
              through to Pass 1+2 for recall safety. Includes:
              prefix-extraction failure, cap-busted candidate set,
              network/parse error, candidates found but local basename
              match missed.
        """
        extracted = self._extract_title_prefix(remote_path)
        if not extracted:
            return (None, False)
        title_prefix, is_episode = extracted

        # Step 1: NameStartsWith → small candidate set scoped to library.
        # Path-derived hint (Season folder present?) is more reliable than
        # the Library kind cache (which can be stale on a fresh start).
        include_types = "Series" if is_episode else "Movie"
        step1_params = {
            "Recursive": "true",
            "IncludeItemTypes": include_types,
            "NameStartsWith": title_prefix,
            "Fields": "Path",
            "Limit": self._PASS0_PARENT_CANDIDATE_CAP,
            "ParentId": parent_id,
            **_NO_BOXSET_COLLAPSE,
        }
        try:
            response = self._request("GET", "/Items", params=step1_params)
            response.raise_for_status()
            body = response.json() or {}
            candidates = body.get("Items") or []
            total = body.get("TotalRecordCount")
        except NO_ANSWER_ERRORS as exc:
            raise ServerNoAnswerError(f"{type(exc).__name__}: {exc}") from exc
        except Exception as exc:
            logger.debug(
                "{} pass-0 NameStartsWith failed for {!r}: {}: falling back",
                self.vendor_name,
                remote_path,
                exc,
            )
            return (None, False)

        if not candidates:
            # ParentId-scoped query with a cleanly-extracted prefix
            # returned zero. No show/movie in this library starts with
            # that prefix → the file genuinely isn't indexed here.
            # Definitive negative — caller can skip Pass 1+2.
            return (None, True)
        # Cap busted: a too-broad prefix returned more than we'd want to
        # walk. Abort so Pass 1's scoring narrows the field instead.
        if isinstance(total, int) and total > self._PASS0_PARENT_CANDIDATE_CAP:
            logger.debug(
                "{} pass-0 NameStartsWith for prefix {!r} returned {} candidates (>{}); falling back to searchTerm.",
                self.vendor_name,
                title_prefix,
                total,
                self._PASS0_PARENT_CANDIDATE_CAP,
            )
            return (None, False)

        # Step 2: movies match directly on the candidate set; episodes
        # need a per-Series enumerate (each Series has 10-300 episodes,
        # tiny vs the 1000-cap library walk Pass 2 does).
        #
        # Definitive-miss reasoning for the "candidates returned but no
        # basename match" case (live perf #44 follow-up): the dominant
        # multi-server scenario is "show/movie isn't on this server but
        # other items share the first word" — e.g. a webhook fires
        # for "Boy Band Confidential" and this server has 23 other ``Boy*`` shows. Without
        # this branch, Pass 0 walked every sibling's episodes (correct,
        # ~1s on TV libraries), found no match, then fell through to
        # Pass 1's 30s scoring loop just to confirm what we already knew.
        # Short-circuit to skip Pass 1+2.
        #
        # Recall trade: an item that IS in Emby/Jellyfin but stored
        # under a series Name whose first word fundamentally differs
        # from the folder name (~1% rate per the live audit in commit
        # f211dd7) misses on this webhook. Recovers via the next
        # webhook fire, scheduled scan, or manual refresh.
        if not is_episode:
            hit = self._match_path(candidates, wanted)
            # Movies: the candidate set already contained Path on every
            # entry, so we did exhaustive matching. ``hit is None`` →
            # definitive miss.
            return (hit, hit is None)

        # Episodes: walk each candidate Series's episodes. Track whether
        # any per-series enumerate ERRORED — if so, we can't be sure
        # the file isn't in a series we couldn't read, so the miss is
        # indeterminate (preserve recall via Pass 1+2).
        incomplete = False
        for series in candidates:
            if not isinstance(series, dict):
                continue
            series_id = str(series.get("Id") or "")
            if not series_id:
                continue
            ep_params = {
                "Recursive": "true",
                "IncludeItemTypes": "Episode",
                "Fields": "Path",
                "Limit": self._EPISODE_LIMIT,
                "ParentId": series_id,
            }
            try:
                ep_response = self._request("GET", "/Items", params=ep_params)
                ep_response.raise_for_status()
                episodes = ep_response.json().get("Items") or []
            except NO_ANSWER_ERRORS as exc:
                raise ServerNoAnswerError(f"{type(exc).__name__}: {exc}") from exc
            except Exception as exc:
                logger.debug(
                    "{} pass-0 episode enumerate for series {} failed: {}: trying next candidate",
                    self.vendor_name,
                    series_id,
                    exc,
                )
                incomplete = True
                continue
            hit = self._match_path(episodes, wanted)
            if hit:
                return (hit, False)
            # A full answer may have left episodes out.
            incomplete = incomplete or len(episodes) >= self._EPISODE_LIMIT
        # All candidate Series enumerated successfully and none contained
        # the target episode → definitive miss. Any error → indeterminate
        # (the missed-enumerate series might have had the file).
        return (None, not incomplete)

    @staticmethod
    def _match_path(items: Iterable, wanted: str) -> str | None:
        """The id of the row whose whole path is ``wanted`` (a :func:`normalize_path` form)."""
        for raw in items:
            if not isinstance(raw, dict) or normalize_path(str(raw.get("Path") or "")) != wanted:
                continue
            item_id = str(raw.get("Id") or "")
            if item_id:
                return item_id
        return None


def _format_emby_title(item: dict[str, Any]) -> str:
    """Build a human-readable title for an Emby/Jellyfin item.

    For episodes, returns ``"<Series> S01E02"``; for movies and other
    item types, returns the raw ``Name``. The two vendors share this
    convention (Jellyfin forked from Emby), so a single helper covers
    both.
    """
    item_type = str(item.get("Type") or "")
    name = str(item.get("Name") or "")
    if item_type == "Episode":
        series = str(item.get("SeriesName") or "")
        season = item.get("ParentIndexNumber")
        episode = item.get("IndexNumber")
        if series and season is not None and episode is not None:
            return f"{series} S{int(season):02d}E{int(episode):02d}"
    return name
