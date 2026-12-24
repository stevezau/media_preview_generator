"""Emby implementation of the :class:`MediaServer` interface.

Most of the API surface is shared with Jellyfin (Jellyfin forked from
Emby) and lives in :mod:`._embyish`. This module specialises that base
with the Emby-only bits: the :class:`ServerType` enum value, the
path-based ``/Library/Media/Updated`` refresh endpoint, and the
Plex-format-compatible webhook plugin payload shape.
"""

from __future__ import annotations

import json
import time
import urllib.parse
from typing import Any

import requests
from loguru import logger

from ..config.paths import _normalize_prefix
from ._answer_cache import AnswerCache
from ._embyish_health import EmbyishHealthClient, LibraryRead, RecommendedSetting, library_options
from .base import ServerType, WebhookEvent

# Emby's /Packages answer is its whole public plugin catalog (about 1.4 MB), so whether it lists the Bridge plugin is
# kept per server URL: reused for an hour, and for up to a day while the catalog can't be read.
CATALOG_TTL_S = 3_600.0
CATALOG_KEEP_ON_ERROR_S = 86_400.0
# Whether a server's Emby Premiere key lets viewers skip intros is kept per server URL the same way, for an hour; a
# failed or timed-out read for 5 minutes, so an Emby that hangs doesn't hold up every load of the tab.
REGISTRATION_TTL_S = 3_600.0
REGISTRATION_ERROR_TTL_S = 300.0
REGISTRATION_TIMEOUT_S = 10
# The library option for making trickplay during scans. Libraries of an Emby older than 4.8 don't have it.
_SCAN_TRICKPLAY_FLAG = "ExtractTrickplayImagesDuringLibraryScan"
# A Bridge marker store with nothing in it (see EmbyServer.get_emby_marker_state).
NOTHING_STORED: dict[str, Any] = {
    "intro_start_ticks": None,
    "intro_end_ticks": None,
    "credits_start_ticks": None,
    "file_size": None,
    "stale": False,
    "replacing_intro_start_ticks": None,
    "replacing_intro_end_ticks": None,
    "replacing_credits_start_ticks": None,
}
# Every marker write asks which credits format the Bridge takes, and the markers reader asks for the Bridge when an
# item's store can't be read: one ping per item, so the answer is kept per server URL for a few minutes. A write stops
# while the Bridge doesn't answer, so a failed ping is kept only as long as a ping can take (get_bridge_info's timeout):
# a hung server then holds a job up at most half the time, and one that comes back takes markers again within seconds.
BRIDGE_PING_TTL_S = 300.0
BRIDGE_PING_ERROR_TTL_S = 10.0
_monotonic = time.monotonic


def _now() -> float:
    """``_monotonic`` looked up on every call, so a test that replaces it moves the caches' clock."""
    return _monotonic()


_catalog_answers: AnswerCache[bool] = AnswerCache(CATALOG_TTL_S, keep_on_failure_s=CATALOG_KEEP_ON_ERROR_S, clock=_now)
_registration_answers: AnswerCache[bool] = AnswerCache(
    REGISTRATION_TTL_S, failure_ttl_s=REGISTRATION_ERROR_TTL_S, clock=_now
)
_bridge_answers: AnswerCache[dict[str, Any]] = AnswerCache(
    BRIDGE_PING_TTL_S, failure_ttl_s=BRIDGE_PING_ERROR_TTL_S, clock=_now
)


def clear_catalog_cache() -> None:
    """Forget every cached catalog, Emby Premiere and Bridge ping answer (tests)."""
    for answers in (_catalog_answers, _registration_answers, _bridge_answers):
        answers.clear()


class EmbyServer(EmbyishHealthClient):
    """Wrap a single Emby Server in the :class:`MediaServer` interface."""

    vendor_name = "Emby"

    def __init__(self, config) -> None:
        super().__init__(config, default_name="Emby")

    @property
    def type(self) -> ServerType:
        return ServerType.EMBY

    def _uncached_resolve_remote_path_to_item_id(self, remote_path: str) -> str | None:
        """Path → item id via Emby's exact-path filter on ``/Items``.

        Per the Emby team
        (https://emby.media/community/index.php?/topic/70680-search-item-by-file-path/),
        ``GET /Items?Path=<exact>&Recursive=true`` filters by the item's
        stored Path column — same indexed equality lookup the
        Jellyfin plugin uses internally, but exposed natively by Emby.
        Sub-millisecond on libraries of any size, immune to the
        searchTerm full-text index dropping tokens.

        This was confirmed working on Emby; it does NOT work on Jellyfin
        (the Jellyfin .NET-Core rewrite of ItemsController dropped the
        ``[FromQuery] string Path`` binding), which is why the Jellyfin
        client uses the Media Preview Bridge plugin instead.

        Falls back to the base class's library-scoped search when the
        exact-path query returns no hit, or an item at another path: an
        Emby too old to know the ``Path`` filter ignores it and answers
        with the first item of the whole library.
        """
        if not remote_path:
            return None
        try:
            response = self._request(
                "GET",
                "/Items",
                params={
                    "Path": remote_path,
                    "Recursive": "true",
                    # Restrict to Movie/Episode so a non-video
                    # item indexed at the same Path (e.g. an audiobook
                    # mistakenly classified as Audio with overlapping
                    # path layout) can't return a non-preview-worthy
                    # item id. The legacy ``_search_by_file_path`` in
                    # plex_client.py applies the same filter for the
                    # exact same reason.
                    "IncludeItemTypes": "Movie,Episode",
                    "Fields": "Path",
                    "Limit": 1,
                },
            )
            response.raise_for_status()
            items = response.json().get("Items") or []
            if items and isinstance(items[0], dict):
                item_id = str(items[0].get("Id") or "")
                found_path = str(items[0].get("Path") or "")
                if item_id and _normalize_prefix(found_path) == _normalize_prefix(remote_path):
                    return item_id
        except Exception as exc:
            logger.debug(
                "Emby exact-Path lookup failed for {!r}: {}: falling back to public API",
                remote_path,
                exc,
            )
        return super()._uncached_resolve_remote_path_to_item_id(remote_path)

    def _trigger_path_refresh(self, server_view_path: str) -> None:
        """Nudge Emby to scan a single server-view path.

        Calls ``POST /Library/Media/Updated`` which is Emby's
        path-based scan-nudge — same shape Sonarr/Radarr's own
        path-update notifier uses. Best-effort; failures are logged at
        warning level by the base wrapper.

        The base class (see
        :meth:`MediaServer.trigger_refresh`) calls this once per
        mapped candidate so multi-disk installs nudge every mount.
        """
        response = self._request(
            "POST",
            "/Library/Media/Updated",
            json_body={"Updates": [{"Path": server_view_path, "UpdateType": "Modified"}]},
        )
        response.raise_for_status()
        logger.info(
            "[{}] Triggered partial scan: {}",
            self.name,
            server_view_path,
        )

    def _trigger_item_refresh(self, item_id: str) -> None:
        """Refresh metadata for a single Emby item id."""
        # Quoted: the id arrives from webhook payloads, and "../" or "?" mustn't reach another route.
        response = self._request("POST", f"/Items/{urllib.parse.quote(str(item_id), safe='')}/Refresh")
        response.raise_for_status()
        logger.info(
            "[{}] Triggered item refresh: {}",
            self.name,
            item_id,
        )

    # ------------------------------------------------------------------
    # Media Preview Bridge for Emby plugin (emby-plugin/): Intro & Credits markers
    # ------------------------------------------------------------------

    PLUGIN_NAME = "Media Preview Bridge for Emby"
    # Emby item ids are numeric; no library reaches this one.
    _BRIDGE_ACCESS_PROBE_ID = "999999999999"

    def _markers_path(self, item_id: str) -> str:
        return f"/MediaPreviewBridge/Markers/{urllib.parse.quote(str(item_id), safe='')}"

    @property
    def _url_key(self) -> str:
        """This server's key in the per-server answer caches."""
        return self._config.url.rstrip("/")

    def get_bridge_info(self) -> dict[str, Any] | None:
        """``EmbyApiClient.get_bridge_info``, whose answer also replaces the one kept for ``get_bridge_info_cached``.

        The pages ask here, so a write right after the plugin was installed or updated uses what the page showed.
        """
        info = super().get_bridge_info()
        if info is not None:
            _bridge_answers.put(self._url_key, info)
        return info

    def get_bridge_info_cached(self) -> dict[str, Any] | None:
        """``get_bridge_info`` for callers that ask it per item.

        Returns:
            The same answer as ``get_bridge_info``, reused per server URL for ``BRIDGE_PING_TTL_S``. None when the
            server couldn't be reached, for ``BRIDGE_PING_ERROR_TTL_S`` before it is asked again.
        """
        return _bridge_answers.get(self._url_key, super().get_bridge_info)

    def get_emby_marker_state(self, item_id: str, *, missing_route_is_empty: bool = False) -> dict[str, Any] | None:
        """What the Bridge plugin stores for an item, shown or not.

        Args:
            item_id: Emby item id.
            missing_route_is_empty: Read a 404 as nothing stored: the plugin answers every id with 200 (or 500 when
                its store fails), so a 404 means Emby has no markers route, and no plugin there stored anything.

        Returns:
            ``{"intro_start_ticks", "intro_end_ticks", "credits_start_ticks", "file_size", "stale"}``, plus
            ``"replacing_intro_start_ticks"``, ``"replacing_intro_end_ticks"`` and ``"replacing_credits_start_ticks"``:
            the markers of ours the item's rows showed before a write still under way, which the item can still show
            (None when nothing is stored, and always on a plugin build older than the one that answers them; Emby
            leaves null fields out). None when unknown (unknown item, no plugin route unless
            ``missing_route_is_empty``, the plugin's error answer, a transport error).
        """
        try:
            resp = self._request("GET", self._markers_path(item_id))
            if resp.status_code == 404 and missing_route_is_empty:
                return dict(NOTHING_STORED)
            body = resp.json() if resp.status_code == 200 else None
        except (requests.RequestException, ValueError) as exc:
            logger.debug("Emby Bridge markers read failed on {} for {}: {}", self.name, item_id, type(exc).__name__)
            return None
        if not isinstance(body, dict) or body.get("Found") is not True or body.get("Error"):
            return None

        def ticks(key: str) -> int | None:
            value = body.get(key)
            return value if isinstance(value, int) and not isinstance(value, bool) else None

        state = {
            "intro_start_ticks": ticks("IntroStartTicks"),
            "intro_end_ticks": ticks("IntroEndTicks"),
            "credits_start_ticks": ticks("CreditsStartTicks"),
            "file_size": ticks("FileSize"),
            "stale": body.get("Stale") is True,
            "replacing_intro_start_ticks": ticks("ReplacingIntroStartTicks"),
            "replacing_intro_end_ticks": ticks("ReplacingIntroEndTicks"),
            "replacing_credits_start_ticks": ticks("ReplacingCreditsStartTicks"),
        }
        if "CreditsEndTicks" in body:
            state["credits_end_ticks"] = ticks("CreditsEndTicks")
        if "ReplacingCreditsEndTicks" in body:
            state["replacing_credits_end_ticks"] = ticks("ReplacingCreditsEndTicks")
        return state

    def put_emby_markers(
        self,
        item_id: str,
        *,
        intro_start_ticks: int | None,
        intro_end_ticks: int | None,
        credits_start_ticks: int | None,
        file_size: int | None,
        replace_own: bool,
        credits_end_ticks: int | None = None,
    ) -> requests.Response:
        """Replace the plugin's markers for an item; it writes them into Emby's chapter rows straight away.

        Args:
            item_id: Emby item id.
            intro_start_ticks: Intro start (with ``intro_end_ticks``), or None for no intro.
            intro_end_ticks: Intro end, or None for no intro.
            credits_start_ticks: Credits start, or None for no credits.
            credits_end_ticks: Native credits end, or None for legacy start-only credits.
            file_size: Bytes of the file the markers were detected on; the plugin doesn't show them on a file of
                another size.
            replace_own: Whether ours replace marker rows of a type the plugin didn't write (Emby's own detection,
                other plugins); False keeps those rows and adds none of ours for that type.

        Returns:
            The raw response (the caller reads the ``MarkersResponse``).

        Raises:
            requests.RequestException: Transport failure.
        """
        body = {
            "IntroStartTicks": intro_start_ticks,
            "IntroEndTicks": intro_end_ticks,
            "CreditsStartTicks": credits_start_ticks,
            "FileSize": file_size,
            "ReplaceOwn": replace_own,
        }
        if credits_end_ticks is not None:
            body["CreditsEndTicks"] = credits_end_ticks
        return self._request("POST", self._markers_path(item_id), json_body=body)

    def delete_emby_markers(self, item_id: str) -> requests.Response:
        """Remove the rows the plugin wrote for an item and its stored markers (every other chapter row stays).

        Args:
            item_id: Emby item id.

        Returns:
            The raw response (the caller reads the ``MarkersResponse``).

        Raises:
            requests.RequestException: Transport failure.
        """
        return self._request("DELETE", self._markers_path(item_id))

    def bridge_catalog_listed(self) -> bool | None:
        """Whether Emby's plugin catalog offers the plugin.

        The answer is reused for ``CATALOG_TTL_S`` per server URL; while the catalog can't be read, the last answer
        read is used for up to ``CATALOG_KEEP_ON_ERROR_S``.

        Returns:
            True or False; None when the catalog couldn't be read and no recent answer is known.
        """
        return _catalog_answers.get(self._url_key, self._read_catalog)

    def _read_catalog(self) -> bool | None:
        try:
            resp = self._request("GET", "/Packages", timeout=20)
            body = resp.json() if resp.status_code == 200 else None
        except (requests.RequestException, ValueError) as exc:
            logger.debug("Emby plugin catalog read failed on {}: {}", self.name, type(exc).__name__)
            return None
        if not isinstance(body, list):
            return None
        return any(isinstance(p, dict) and (p.get("Name") or p.get("name")) == self.PLUGIN_NAME for p in body)

    def intro_skip_registered(self) -> bool | None:
        """Whether this server's Emby Premiere key lets viewers skip intros (``GET /Registrations/dvr``).

        Emby's players check the Premiere feature ``dvr`` against the server's registration before they skip an intro.
        Credits' "Up Next" has no such check. An answer is reused per server URL for ``REGISTRATION_TTL_S``, a failed
        read for ``REGISTRATION_ERROR_TTL_S``.

        Returns:
            ``IsRegistered``; None when it couldn't be read (a transport error or timeout, an error status, an Emby
            without the route, an unexpected answer).
        """
        return _registration_answers.get(self._url_key, self._read_registration)

    def _read_registration(self) -> bool | None:
        try:
            resp = self._request("GET", "/Registrations/dvr", timeout=REGISTRATION_TIMEOUT_S)
            body = resp.json() if resp.status_code == 200 else None
        except (requests.RequestException, ValueError) as exc:
            logger.debug("Emby Premiere registration read failed on {}: {}", self.name, type(exc).__name__)
            return None
        registered = body.get("IsRegistered") if isinstance(body, dict) else None
        return registered if isinstance(registered, bool) else None

    def install_plugin(self) -> dict[str, Any]:
        """Install the plugin from Emby's catalog and restart Emby; say so when it has to be installed by hand.

        Returns:
            ``{"steps": [{"step", "ok", "detail"}], "ok", "error", "manual"}``: the same shape as Jellyfin's, plus
            ``manual`` (True when the catalog doesn't list the plugin, so the user copies the DLL in).
        """
        result: dict[str, Any] = {"steps": [], "ok": False, "error": "", "manual": False}
        listed = self.bridge_catalog_listed()
        if not listed:
            result["manual"] = listed is False
            result["error"] = (
                "Media Preview Bridge for Emby isn't in the Emby plugin catalog yet; install it by hand (see the Intro "
                "& Credits guide)"
                if listed is False
                else "Couldn't read Emby's plugin catalog"
            )
            result["steps"].append({"step": "catalog", "ok": False, "detail": result["error"]})
            return result
        result["steps"].append({"step": "catalog", "ok": True, "detail": "listed"})
        try:
            for step, path in (
                ("queue_install", f"/Packages/Installed/{urllib.parse.quote(self.PLUGIN_NAME)}"),
                ("restart", "/System/Restart"),
            ):
                try:
                    self._request("POST", path).raise_for_status()
                except requests.RequestException as exc:
                    result["error"] = f"{step} failed: {type(exc).__name__}"
                    result["steps"].append({"step": step, "ok": False, "detail": result["error"]})
                    return result
                result["steps"].append({"step": step, "ok": True, "detail": ""})
        finally:
            # Emby loads the new plugin as it restarts, also when it went down before answering the restart request.
            _bridge_answers.forget(self._url_key)
        result["ok"] = True
        return result

    def set_vendor_extraction(
        self,
        *,
        scan_extraction: bool,
        library_ids: list[str] | None = None,
    ) -> dict[str, str]:
        """Toggle Emby's chapter-image / trickplay scan-time extraction.

        Mirrors the Jellyfin path-mapped equivalent. Emby uses the
        ``ExtractChapterImagesDuringLibraryScan`` flag (chapter images
        are Emby's preview-thumbnail mechanism prior to its modern
        Trickplay support; ``EnableTrickplayImageExtraction`` controls
        the newer pipeline on Emby 4.8+ — we set both to be safe so
        the disable works on older + newer Emby installs).

        ``library_ids=None`` means "every library".
        """

        def edit(_lib_id: str, options: dict) -> list[str]:
            options["ExtractChapterImagesDuringLibraryScan"] = bool(scan_extraction)
            if self._flag_applies(_SCAN_TRICKPLAY_FLAG, options):
                options[_SCAN_TRICKPLAY_FLAG] = bool(scan_extraction)
            return ["extraction"]

        return self._update_video_library_options(
            edit, library_ids=set(library_ids) if library_ids else None, key_per_flag=False
        )

    def _vendor_extraction_flags(self) -> tuple[tuple[str, bool], ...]:
        """The flags ``set_vendor_extraction`` turns off: chapter images, and trickplay where the library has it."""
        return (
            ("ExtractChapterImagesDuringLibraryScan", False),
            (_SCAN_TRICKPLAY_FLAG, False),
        )

    # ------------------------------------------------------------------
    # Per-library settings health check
    # ------------------------------------------------------------------

    _RECOMMENDED_SETTINGS: tuple[RecommendedSetting, ...] = (
        RecommendedSetting(
            _SCAN_TRICKPLAY_FLAG,
            "Skip Emby's own trickplay generation",
            False,
            "recommended",
            "This app makes the previews, so Emby making its own during scans is duplicate work and extra CPU.",
        ),
        RecommendedSetting(
            "ExtractChapterImagesDuringLibraryScan",
            "Skip Emby's chapter-image extraction",
            False,
            "recommended",
            "This app doesn't use chapter images, so leaving this on makes Emby spend CPU on them every scan.",
        ),
        RecommendedSetting(
            "EnableRealtimeMonitor",
            "Auto-detect new files (real-time monitoring)",
            True,
            "recommended",
            "Without this, new files from Sonarr or Radarr are only noticed at Emby's next scan, so they stay "
            '"not in library yet" longer.',
        ),
    )

    def _recommended_settings(self) -> tuple[RecommendedSetting, ...]:
        return self._RECOMMENDED_SETTINGS

    def _flag_applies(self, flag: str, options: dict[str, Any]) -> bool:
        """False for the trickplay flag where the library has no such option: a missing one can't be set wrong, and
        writing it would add a stray setting."""
        return flag != _SCAN_TRICKPLAY_FLAG or flag in options

    # Turning these on or off deletes nothing, so every confirm is a plain button.
    _FLAG_METADATA: dict[str, dict[str, Any]] = {
        _SCAN_TRICKPLAY_FLAG: {
            "check_id": "scan_extraction",
            "docs_anchor": "scan-extraction",
            "tooltip": "Emby's own preview generation during library scans",
            "explanation": (
                "<p>On Emby 4.8 and newer, this decides whether Emby makes its own trickplay previews while "
                "it scans a library.</p>"
                "<p>Turn it off. This app makes the previews, so Emby's copy is duplicate work that roughly "
                "doubles CPU use during scans.</p>"
            ),
            "enable_body": (
                "Emby will make its own previews on every library scan, in addition to this app's. Nothing "
                "is deleted. Only turn this on if you plan to stop using this app for Emby previews."
            ),
            "disable_body": (
                "Emby will stop making its own previews during library scans. This app keeps saving previews as before."
            ),
        },
        "ExtractChapterImagesDuringLibraryScan": {
            "check_id": "chapter_extraction",
            "docs_anchor": "chapter-extraction",
            "tooltip": "Emby's chapter images during library scans",
            "explanation": (
                "<p>Emby makes chapter images while it scans a library. This is the older way Emby made "
                "previews, before trickplay in 4.8.</p>"
                "<p>Turn it off. This app doesn't use chapter images, so the scan spends CPU on images "
                "nothing displays.</p>"
            ),
            "enable_body": (
                "Emby will make chapter images during library scans again. This doesn't affect this app's "
                "previews and costs CPU during scans."
            ),
            "disable_body": (
                "Emby will stop making chapter images during scans. This app's previews are not affected."
            ),
        },
        "EnableRealtimeMonitor": {
            "check_id": "realtime_monitor",
            "docs_anchor": "realtime-monitor",
            "tooltip": "Emby watches library folders for new files",
            "explanation": (
                "<p>Emby watches the library's folders and picks up new, moved and renamed files right "
                "away instead of waiting for the next scheduled scan.</p>"
                "<p>Turn it on. With it on, a file imported by Sonarr or Radarr shows up in Emby within "
                "seconds and this app can make its preview right after. With it off, both wait for the next "
                "scan.</p>"
            ),
            "enable_body": (
                "Emby will watch the library folders and detect new files right away, so previews start "
                "sooner after a Sonarr or Radarr import."
            ),
            "disable_body": (
                "Emby will stop watching for new files. Files imported by Sonarr or Radarr won't show up in "
                "Emby, or get previews, until a manual scan runs. You can turn it back on."
            ),
        },
    }

    def previews_readiness(self) -> dict[str, Any]:
        """Unified readiness payload for the Previews readiness card.

        Returns the envelope documented on
        :meth:`MediaServer.previews_readiness`. Emby sections:
        ``connection``, ``version``, ``library_settings``,
        ``vendor_extraction``. Emby previews need no plugin and Emby has
        no server-wide trickplay geometry knob, so those sections are
        absent — except that a server set to receive intro and credits
        markers gains a ``plugin`` section for the Media Preview Bridge
        the markers go through, and a server with the feature off gains
        the one ``markers`` row that says so.

        Emby's sidecar auto-discovery works purely by filename
        convention — every library-flag issue is advisory (wasted-CPU
        warning) and nothing blocks preview playback, so
        ``overall_ok`` is always True.
        """
        sections, connection_ok = self._connection_version_sections()
        libraries = self._read_libraries()

        marker_sections, markers_section_ok = self._markers_sections()
        sections.extend(marker_sections)

        sections.append(self._library_settings_section(libraries))
        sections.append(self._vendor_extraction_section(libraries))

        scheduled_section = self._scheduled_trickplay_section()
        if scheduled_section is not None:
            sections.append(scheduled_section)
        sched_section_ok = scheduled_section is None or bool(scheduled_section["ok"])

        return {
            "vendor": "emby",
            # Emby library-flag issues are advisory, but settings that
            # couldn't be read aren't known to be fine. A scheduled task that
            # can't run breaks registration entirely, so it counts too, as
            # does a missing markers plugin on a server set to receive markers.
            "overall_ok": connection_ok and libraries.error is None and sched_section_ok and markers_section_ok,
            "sections": sections,
        }

    def _connection_version_sections(self) -> tuple[list[dict[str, Any]], bool]:
        """Build the ``connection`` and ``version`` sections.

        Returns:
            ``(sections, connection_ok)``.
        """
        version_value, connection_reason = self._probe_system_version()
        sections = [self._connection_section(connection_reason)]
        sections.append(
            {
                "id": "version",
                "title": "Server version",
                "docs_anchor": "version",
                "ok": True,
                "severity": "info",
                "checks": [
                    {
                        "id": "server_version",
                        "label": f"Emby {version_value}" if version_value else "Emby version",
                        "docs_anchor": "version",
                        "tooltip": "Any recent Emby release works",
                        "explanation": (
                            "<p>The version Emby reports. Any recent release works with this app, so there is "
                            "nothing to set.</p>"
                        ),
                        "ok": True,
                        "severity": "info",
                        "current": version_value or "unknown",
                        "recommended": None,
                        "actions": {},
                        "reason": None,
                        "meta": {},
                    }
                ],
            }
        )
        return sections, not connection_reason

    def _markers_sections(self) -> tuple[list[dict[str, Any]], bool]:
        """Build the Intro & Credits ``plugin`` / ``markers`` section, if any applies.

        Returns:
            ``(sections, markers_section_ok)``; the flag is False only on a critical plugin failure.
        """
        sections: list[dict[str, Any]] = []
        # --- Intro & Credits -----------------------
        # Built from the facts the Intro & Credits tab already asked for, never a second probe; a server with
        # the feature off gets the one row that says so and nothing else. The section id is
        # ``plugin`` and its first check's ``current`` is "not installed" or a version: the Setup Health
        # install controls read exactly that.
        from ..markers import readiness as markers_readiness

        marker_facts = markers_readiness.marker_facts(self, self._config)
        markers_section_ok = True
        if marker_facts.enabled is False:
            sections.append(markers_readiness.off_section())
        elif marker_facts.on:
            # The capability report carries the catalogue answer only while the plugin is missing; the "too
            # old" row needs the same fact to offer an update, and that read is cached per server URL.
            listed = None if marker_facts.plugin_takes_markers is not False else self.bridge_catalog_listed()
            plugin_section = markers_readiness.emby_plugin_section(marker_facts, catalog_listed=listed)
            if plugin_section is not None:
                sections.append(plugin_section)
                # Only a critical failure gates the header's red banner — the "too old" row is a
                # recommendation and belongs in the amber bucket, same rule as Plex's overall_ok.
                markers_section_ok = not any(
                    check["ok"] is False and check["severity"] == "critical" for check in plugin_section["checks"]
                )
        return sections, markers_section_ok

    def _library_settings_section(self, libraries: LibraryRead) -> dict[str, Any]:
        """The shared section, plus a note on an Emby whose libraries have no trickplay option."""
        section = super()._library_settings_section(libraries)
        # Emby <4.8 doesn't expose ExtractTrickplayImagesDuringLibraryScan
        # at all. Silently skipping the check (line above) made libraries
        # show fewer rows on older Embys with no explanation — users
        # wondered if a config change had eaten the row. Surface a single
        # info note so the gap is intentional and visible.
        if libraries.folders and not any(
            _SCAN_TRICKPLAY_FLAG in library_options(raw) for _id, raw in libraries.folders
        ):
            section["checks"].append(
                {
                    "id": "trickplay_flag_unavailable",
                    "label": "Emby's trickplay setting is not available",
                    "docs_anchor": "library-settings",
                    "tooltip": "This Emby version is older than 4.8",
                    "explanation": (
                        "<p>Emby added the per-library setting for making trickplay previews during scans in "
                        "4.8. This Emby is older, so this app can't change that setting.</p>"
                        "<p>Previews this app saves still work on any Emby version. Update to Emby 4.8 or newer "
                        "to manage the setting here.</p>"
                    ),
                    "ok": True,
                    "severity": "info",
                    "current": "unavailable on this Emby version",
                    "recommended": None,
                    "actions": {},
                    "reason": None,
                    "meta": {"flag": _SCAN_TRICKPLAY_FLAG},
                }
            )
        return section

    def _vendor_extraction_section(self, libraries: LibraryRead) -> dict[str, Any]:
        """Build the ``vendor_extraction`` section.

        Args:
            libraries: The libraries, read once for the whole card.

        Returns:
            The section dict.
        """
        actions = {
            "disable": {
                "action": "set_vendor_extraction",
                "args": {"scan_extraction": False},
                "confirm": {
                    "kind": "button",
                    "phrase": "",
                    "body": (
                        "Stops Emby making its own trickplay previews and chapter images during "
                        "library scans, in all libraries. Existing previews are kept."
                    ),
                },
            },
            "enable": {
                "action": "set_vendor_extraction",
                "args": {"scan_extraction": True},
                "confirm": {
                    "kind": "button",
                    "phrase": "",
                    "body": (
                        "Lets Emby make its own previews during library scans again, in all "
                        "libraries. That is duplicate CPU work and loses no data. Only turn it on "
                        "if you plan to stop using this app for Emby previews."
                    ),
                },
            },
        }
        state = self._vendor_extraction_state(libraries)
        return {
            "id": "vendor_extraction",
            "title": "Emby's own preview generation",
            "docs_anchor": "vendor-extraction",
            "ok": state["ok"],
            "severity": "info",
            "checks": [
                {
                    "id": "vendor_extraction_state",
                    "label": "Emby scan-time extraction",
                    "docs_anchor": "vendor-extraction",
                    "tooltip": "Stop Emby running its own preview extraction",
                    "explanation": (
                        "<p>Stops Emby from making its own previews (trickplay and chapter images) while it "
                        "scans, in every library at once.</p>"
                        "<p>Turn it off. This app makes the previews, so Emby's copy is duplicate CPU work.</p>"
                    ),
                    **state,
                    "severity": "info",
                    "recommended": "stopped",
                    "actions": actions if state["ok"] else {},
                }
            ],
        }

    def _scheduled_trickplay_section(self) -> dict[str, Any] | None:
        """Build the ``scheduled_trickplay`` section for Emby's daily trickplay task.

        Returns:
            The section dict, or ``None`` when the task isn't present.
        """
        # --- Scheduled "Generate Trickplay Images" task --------------
        # Emby has no Bridge-plugin equivalent — this app publishes
        # sidecar tile files and relies on Emby's filename-based
        # auto-discovery (the daily scheduled task is what wires that
        # discovery up). Disabling the task breaks the registration
        # path entirely, so the recommendation here is always "keep
        # enabled" — purely informational on Emby.
        sched_state = self.get_scheduled_trickplay_state()
        if not sched_state.get("found"):
            return None
        triggers_count = int(sched_state.get("triggers_count") or 0)
        task_running = (sched_state.get("state") or "").lower() == "running"
        sched_explanation = (
            "<p>Emby's <code>Generate Trickplay Images</code> scheduled task finds the preview files this "
            "app saves next to your videos and adds them to Emby, so the player can show them.</p>"
            "<p>Keep it enabled. It is the only way Emby learns about this app's previews. If it is "
            "disabled, the files stay on disk and no previews appear in the player.</p>"
        )
        if triggers_count > 0:
            running_note = " (currently running)" if task_running else ""
            sched_check = {
                "id": "scheduled_trickplay_task",
                "label": "Emby's daily 'Generate Trickplay Images' task",
                "docs_anchor": "scheduled-trickplay",
                "tooltip": "Keep enabled: Emby finds this app's previews through it",
                "explanation": sched_explanation,
                "ok": True,
                "severity": "info",
                "current": f"enabled ({triggers_count} trigger{'s' if triggers_count != 1 else ''}){running_note}",
                "recommended": "keep enabled",
                "actions": {},
                "reason": None,
                "meta": sched_state,
            }
            sched_section_ok = True
            sched_section_severity = "info"
        else:
            sched_check = {
                "id": "scheduled_trickplay_task",
                "label": "Emby's daily 'Generate Trickplay Images' task",
                "docs_anchor": "scheduled-trickplay",
                "tooltip": "Keep this on. Without it Emby never shows this app's previews.",
                "explanation": (
                    sched_explanation + "<p>The task has no triggers, so Emby never finds this app's previews. "
                    "Turn it back on here, or in Emby under Dashboard, Scheduled Tasks.</p>"
                ),
                "ok": False,
                "severity": "critical",
                "current": "disabled (no triggers)",
                "recommended": "enabled",
                # Recommended fix on Emby = re-enable. Without the
                # explicit hint, the JS direction-picker would treat
                # the string ``recommended`` as truthy and pick the
                # ``enable`` action by accident — same outcome in
                # this case but lucky, not principled. Pin it.
                "fix_action": "enable",
                "actions": {
                    "enable": {
                        "action": "set_scheduled_trickplay",
                        "args": {"enabled": True},
                        "confirm": {
                            "kind": "button",
                            "phrase": "",
                            "body": (
                                "Restores the daily 3 AM trigger. Without it Emby never finds this "
                                "app's previews, and none appear in the player."
                            ),
                        },
                    },
                },
                "reason": None,
                "meta": sched_state,
            }
            sched_section_ok = False
            sched_section_severity = "critical"

        return {
            "id": "scheduled_trickplay",
            "title": "Scheduled trickplay task",
            "docs_anchor": "scheduled-trickplay",
            "ok": sched_section_ok,
            "severity": sched_section_severity,
            "checks": [sched_check],
        }

    def parse_webhook(
        self,
        payload: dict[str, Any] | bytes,
        headers: dict[str, str],
    ) -> WebhookEvent | None:
        """Normalise an Emby Webhooks plugin payload to a :class:`WebhookEvent`.

        The plugin emits a Plex-format-compatible JSON envelope:
        ``{"Event": "library.new", "Item": {"Id": "..."}, "Server": {...}}``.
        We only act on ``library.new`` (or the equivalent ``ItemAdded``
        event some plugin builds emit); playback events are ignored.
        """
        if isinstance(payload, bytes | bytearray):
            try:
                data = json.loads(payload.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, ValueError):
                return None
        elif isinstance(payload, dict):
            data = payload
        else:
            return None

        if not isinstance(data, dict):
            return None

        event_type = str(data.get("Event") or data.get("event") or data.get("NotificationType") or "")
        if event_type.lower() not in {"library.new", "itemadded"}:
            return None

        item = data.get("Item") or data.get("Metadata") or {}
        item_id = str(item.get("Id") or item.get("guid") or "") if isinstance(item, dict) else ""
        # Emby's library.new payload includes the local file path in
        # ``Item.Path``. Capturing it lets the dispatcher skip an extra
        # reverse-lookup roundtrip per webhook.
        item_path = str(item.get("Path") or item.get("path") or "").strip() or None if isinstance(item, dict) else None

        return WebhookEvent(
            event_type=event_type,
            item_id=item_id or None,
            remote_path=item_path,
            raw=data,
        )
