"""Plex's Setup Health: the settings this app checks and changes, and the previews readiness card."""

from __future__ import annotations

import html
import os
from functools import partial
from typing import Any, NamedTuple

from loguru import logger

from ..utils import redact_secrets
from . import plex_client
from ._flag_targets import flag_refusal
from ._readiness import has_no_critical_failure
from .base import (
    ConnectionResult,
    FlagTarget,
    HealthCheckIssue,
    chapter_thumbnails_on,
)
from .ownership import left_alone
from .plex_connection import PlexConnection, pref_bool
from .plex_scheduled_jobs import MOVIE_TV_SECTION_TYPES


class _PrefRow(NamedTuple):
    """What a preference's Setup Health row shows, besides its label and value."""

    check_id: str
    tooltip: str
    explanation: str
    enable_body: str
    disable_body: str


class _PlexPref(NamedTuple):
    """One server-wide Plex preference this app recommends a value for."""

    flag: str
    label: str
    recommended: bool
    rationale: str
    row: _PrefRow


class PlexHealth(PlexConnection):
    """Setup Health for a Plex server."""

    def set_vendor_extraction(
        self,
        *,
        scan_extraction: bool,
        library_ids: list[str] | None = None,
    ) -> dict[str, str]:
        """Toggle Plex's "Generate video preview thumbnails" per library.

        Used by the "Vendor-side preview generation" panel on the Edit
        Server modal. When THIS app handles preview generation, Plex's
        own scanner-thumbnail step is wasted CPU — Plex always loads
        our published BIF when it's present, so disabling Plex's own
        generation has no display impact.

        Plex's per-section preference is ``enableBIFGeneration`` —
        ``0`` or ``1``. (NOT ``scannerThumbnailVideoFiles``, which modern
        Plex sections don't have.)

        ``library_ids=None`` means every library on this server but the ones this app makes no previews in.
        """

        try:
            sections = plex_client.retry_plex_call(self.connect().library.sections)
        except Exception as exc:
            return {"_global": f"failed to list sections: {redact_secrets(str(exc))}"}

        target = None if library_ids is None else set(library_ids)
        skipped = self._left_alone(sections) if target is None else set()
        results: dict[str, str] = {}
        # Setting value goes to Plex as 0/1 in the query string.
        value = 1 if scan_extraction else 0
        for section in sections:
            # The setting is video-only, and the API accepts library_ids=None, so refuse music and photo libraries
            # here.
            section_type = str(getattr(section, "type", "") or "")
            if section_type not in MOVIE_TV_SECTION_TYPES:
                continue
            section_key = str(getattr(section, "key", "") or "")
            if not section_key:
                continue
            if section_key in skipped or (target is not None and section_key not in target):
                continue
            error = self._put_library_prefs(
                section_key,
                {"enableBIFGeneration": value},
                f"change preview generation in Plex library {section_key}",
            )
            results[section_key] = "ok" if error is None else f"error: {error}"
        return results

    def _left_alone(self, sections: list[Any]) -> set[str]:
        """The keys of the libraries whose previews are off in this app (``ownership.left_alone``).

        Once libraries are saved, one that isn't among them is off, as in ``PlexLibrary.list_libraries``.
        """
        saved = self._server_config.libraries
        if not saved:
            return set()
        folders = {
            str(getattr(section, "key", "") or ""): [str(path) for path in getattr(section, "locations", None) or []]
            for section in sections
        }
        off = folders.keys() - {str(lib.id) for lib in saved if lib.enabled}
        return left_alone(folders, off, self._server_config.path_mappings)

    def get_vendor_extraction_status(self) -> dict[str, Any]:
        """Audit ``enableBIFGeneration``, the setting ``set_vendor_extraction`` writes, in each movie and TV library
        this app makes previews in.

        Returns:
            Aggregate counts plus ``libraries``, one ``{key, name, state}`` per library. ``state`` is ``"extracting"``,
            ``"stopped"`` or ``"unreadable"`` (counted in ``skipped_count``; ``reason`` then says why).

        Raises:
            Exception: Plex's library list couldn't be read.
        """

        sections = plex_client.retry_plex_call(self.connect().library.sections)

        extracting = stopped = unreadable = 0
        libraries: list[dict[str, Any]] = []
        skipped = self._left_alone(sections)
        for section in sections:
            # ``section.type``, not ``METADATA_TYPE``, which is "episode" for a TV library. Music and photo libraries
            # have no preview setting.
            if str(getattr(section, "type", "") or "") not in MOVIE_TV_SECTION_TYPES:
                continue
            section_key = str(getattr(section, "key", "") or "")
            if section_key in skipped:
                continue
            section_title = str(getattr(section, "title", "") or section_key or "Unknown library")
            library: dict[str, Any] = {"key": section_key, "name": section_title}
            libraries.append(library)
            try:
                # ``settings()`` is the library's Advanced tab; reading it works whatever the library's agent.
                settings = plex_client.retry_plex_call(section.settings)
                bif_setting = next(
                    (s for s in settings if str(getattr(s, "id", "")) == "enableBIFGeneration"),
                    None,
                )
                if bif_setting is None:
                    raise ValueError("Plex didn't list this library's setting")
            except Exception as exc:
                unreadable += 1
                library["state"] = "unreadable"
                library["reason"] = redact_secrets(str(exc))
                logger.debug(
                    "Could not audit Plex section {} BIF-generation on {!r}: {}",
                    section_key or "?",
                    self.name,
                    library["reason"],
                )
                continue
            if bool(getattr(bif_setting, "value", False)):
                extracting += 1
                library["state"] = "extracting"
            else:
                stopped += 1
                library["state"] = "stopped"

        return {
            "extracting_count": extracting,
            "stopped_count": stopped,
            "skipped_count": unreadable,
            "total": extracting + stopped + unreadable,
            "libraries": libraries,
        }

    # ------------------------------------------------------------------
    # Server-wide settings health check
    # ------------------------------------------------------------------
    #
    # Plex's relevant settings live in `Settings → Library` in the web UI
    # and are SERVER-WIDE (not per-section). They control whether new files
    # added by Sonarr/Radarr/etc. get auto-detected at all — without
    # FSEventLibraryUpdatesEnabled, our SKIPPED_NOT_IN_LIBRARY scan-nudge
    # is the *only* mechanism by which Plex notices a new file. Most users
    # don't know these flags exist or which way they should point;
    # surfacing them here removes the "why didn't it pick up the file?"
    # head-scratch.

    # Every one is "recommended": scans driven from outside (autopulse, Tdarr) work without them. Turning them on
    # or off deletes nothing, so every confirm is a plain button.
    _PLEX_RECOMMENDED_PREFS: tuple[_PlexPref, ...] = (
        _PlexPref(
            flag="FSEventLibraryUpdatesEnabled",
            label="Scan my library automatically",
            recommended=True,
            rationale=(
                "With this off, Plex doesn't notice new files by itself. It only learns about them when this app "
                "asks it to scan or the periodic scan runs."
            ),
            row=_PrefRow(
                check_id="fsevent_updates",
                tooltip="Plex watches your library folders for changes",
                explanation=(
                    "<p>Plex watches your library folders and notices added, removed and renamed files as they "
                    "happen.</p>"
                    "<p>Turn this on. With it off, Plex only learns about new files when this app asks it to scan "
                    "or the periodic scan runs, so new Sonarr and Radarr imports can stay invisible for a long "
                    "time.</p>"
                ),
                enable_body=(
                    "Plex will watch library folders and pick up new files as they arrive. This fixes most "
                    "cases of Plex not noticing a file."
                ),
                disable_body=(
                    "Plex will stop watching library folders. Files added by Sonarr, Radarr or rsync won't show "
                    "up in Plex until the periodic scan runs or this app asks Plex to scan. You can turn it back "
                    "on."
                ),
            ),
        ),
        _PlexPref(
            flag="FSEventLibraryPartialScanEnabled",
            label="Run a partial scan when changes are detected",
            recommended=True,
            rationale=(
                "With this off, every new file triggers a scan of the whole library, which can take many minutes "
                "for one new episode."
            ),
            row=_PrefRow(
                check_id="fsevent_partial",
                tooltip="Scan only the folder that changed",
                explanation=(
                    "<p>When Plex sees a change, it scans only the folder that changed instead of the whole "
                    "library.</p>"
                    "<p>Turn this on. A full scan of a large library takes many minutes, and with it off every "
                    "new file triggers one.</p>"
                ),
                enable_body=(
                    "Plex will scan only the folder that changed. This saves minutes per file on large libraries."
                ),
                disable_body=(
                    "Every change will trigger a full library scan. On large libraries this takes many minutes "
                    "per added file, and scans can pile up. You can turn it back on."
                ),
            ),
        ),
        _PlexPref(
            flag="ScheduledLibraryUpdatesEnabled",
            label="Scan my library periodically (safety net)",
            recommended=True,
            rationale=(
                "Catches files that Plex missed on network mounts or after a container restart. Plex's default "
                "interval is fine."
            ),
            row=_PrefRow(
                check_id="scheduled_scan",
                tooltip="Periodic library scan as a safety net",
                explanation=(
                    "<p>Plex scans your libraries at a fixed interval, whether or not it saw any changes.</p>"
                    "<p>Turn this on. Network mounts (SMB, NFS) don't always report file changes, and a "
                    "container restart can lose events. The periodic scan catches whatever was missed.</p>"
                ),
                enable_body=(
                    "Plex will scan your libraries at its usual interval and catch anything the folder watcher "
                    "missed. Most useful on network mounts."
                ),
                disable_body=(
                    "Plex will stop scanning on a schedule. New files are found only through the folder watcher "
                    "or a manual scan. On network mounts, files can stay invisible for hours. You can turn it "
                    "back on."
                ),
            ),
        ),
    )

    def check_settings_health(self) -> list[HealthCheckIssue]:
        """Audit Plex's server-wide library-scan preferences.

        Reads ``GET /:/prefs`` once and emits one :class:`HealthCheckIssue`
        per mis-set preference. Server-wide flags get
        ``library_id=None`` / ``library_name=""`` — the UI groups
        these as "Server settings" rather than under any one library.

        Raises:
            requests.RequestException: The preferences couldn't be read (an empty list means all is well).
            ValueError: Plex's answer wasn't JSON.
        """
        if not self._has_credentials():
            return []

        current_by_id = self.server_prefs()

        issues: list[HealthCheckIssue] = []
        for pref in self._PLEX_RECOMMENDED_PREFS:
            current = current_by_id.get(pref.flag)
            if pref_bool(current) is pref.recommended:
                continue
            issues.append(
                HealthCheckIssue(
                    library_id=None,
                    library_name="",
                    flag=pref.flag,
                    label=pref.label,
                    rationale=pref.rationale,
                    current=current,
                    recommended=pref.recommended,
                    severity="recommended",
                    fixable=True,
                )
            )
        return issues

    def apply_recommended_settings(self, flags: list[str] | None = None) -> dict[str, str]:
        """Flip mis-set Plex preferences to their recommended values.

        Plex's preference update endpoint accepts a single PUT
        ``/:/prefs?<id>=<value>`` per change — there's no batch form.
        We issue one PUT per flag and aggregate per-flag outcomes
        keyed ``":<flag>"`` (empty library_id segment for server-wide
        prefs) so the UI's per-row display matches the
        :class:`HealthCheckIssue` row keys.
        """
        if not self._has_credentials():
            return {"_global": "Enter the Plex URL and token."}

        # Re-read current values so the apply path doesn't blindly POST
        # to flags that were already correct (Plex returns 200 either
        # way; this saves the user a confusing "applied 3" message when
        # in reality only 1 actually changed).
        try:
            current_by_id = self.server_prefs()
        except Exception as exc:
            return {"_global": f"failed to fetch preferences: {redact_secrets(str(exc))}"}

        target_flags = set(flags) if flags is not None else None
        results: dict[str, str] = {}

        for pref in self._PLEX_RECOMMENDED_PREFS:
            if target_flags is not None and pref.flag not in target_flags:
                continue
            if pref_bool(current_by_id.get(pref.flag)) is pref.recommended:
                continue
            results[f":{pref.flag}"] = self._set_server_flag(pref.flag, "true" if pref.recommended else "false")

        return results

    def _set_server_flag(self, pref_id: str, value: str) -> str:
        """Write one server-wide preference; an ``apply_flag_values`` result string."""
        send = partial(self._plex_http, "put", "/:/prefs", params={pref_id: value})
        error = self._write_prefs(send, f"update Plex preference {pref_id}")
        return "ok" if error is None else f"error: {error}"

    @staticmethod
    def _plex_flag_actions(pref: _PlexPref, current: Any) -> dict[str, Any]:
        """The ``actions`` blob for a preference row: turn it on, or off when it already is, each confirmed first."""
        name, value, body = (
            ("disable", False, pref.row.disable_body)
            if pref_bool(current) is True
            else ("enable", True, pref.row.enable_body)
        )
        return {
            name: {
                "action": "apply_flag",
                "args": {"flag": pref.flag, "value": value},
                "confirm": {"kind": "button", "phrase": "", "body": body},
            }
        }

    def settable_flags(self) -> frozenset[str]:
        return frozenset(pref.flag for pref in self._PLEX_RECOMMENDED_PREFS)

    def apply_flag_values(self, targets: list[FlagTarget]) -> dict[str, str]:
        """Set each ``(flag, value)`` pair explicitly on Plex's server-wide prefs.

        Plex's preference update endpoint accepts a single PUT
        ``/:/prefs?<id>=<value>`` per change — there's no batch form. We
        issue one PUT per ``FlagTarget`` (``library_ids`` is ignored for
        Plex prefs since they're server-wide) and aggregate outcomes
        keyed ``":<flag>"``.
        """
        if not targets:
            return {}

        if not self._has_credentials():
            return {"_global": "Enter the Plex URL and token."}

        offered = self.settable_flags()
        results: dict[str, str] = {}
        for target in targets:
            pref_id = str(target.get("flag") or "")
            if not pref_id:
                continue
            want = target.get("value")
            refusal = flag_refusal(pref_id, want, offered)
            if refusal:
                results[f":{pref_id}"] = refusal
                continue
            results[f":{pref_id}"] = self._set_server_flag(pref_id, "true" if want else "false")
        return results

    def _hold_previews_check(self, prefs: dict[str, Any]) -> dict[str, Any] | None:
        """The Setup Health row for scheduled Plex jobs that delay new previews; None when there is nothing to say."""
        config = self._server_config
        from . import plex_scheduled_jobs

        if not prefs or chapter_thumbnails_on(config):
            return None

        try:
            return plex_scheduled_jobs.readiness_check(
                prefs,
                plex_scheduled_jobs.read_library_prefs(self),
                [lib.id for lib in config.libraries if lib.enabled],
                plex_scheduled_jobs.app_jobs(config),
                can_write=config.enabled,
            )
        except Exception as exc:
            logger.debug("Plex job settings probe failed for {!r}: {}", self.name, exc)
            return None

    @staticmethod
    def _unread_settings_check(reason: str) -> dict[str, Any]:
        """The one Library settings row when Plex's server-wide settings couldn't be read."""
        return {
            "id": "library_settings_read",
            "label": "Couldn't read this server's settings",
            "tooltip": "This app couldn't read Plex's server-wide settings",
            "explanation": (
                "<p>This app reads Plex's library scan settings to check that new files are picked up. Check the "
                "reason below, then click Check again.</p>"
            ),
            "ok": False,
            "severity": "recommended",
            "current": "unknown",
            "recommended": None,
            "actions": {},
            "reason": f"Couldn't read this server's settings: {reason}",
            "meta": {},
        }

    @staticmethod
    def _connection_section(connection_result: ConnectionResult) -> dict[str, Any]:
        """Whether Plex answered and accepted the token."""
        return {
            "id": "connection",
            "title": "Connection",
            "ok": connection_result.ok,
            "severity": "critical",
            "checks": [
                {
                    "id": "reachable",
                    "label": "Plex reachable",
                    "tooltip": "This app can reach Plex and Plex accepted the token",
                    "explanation": (
                        "<p>This app asked Plex for its identity and got an answer. Every other check on "
                        "this card depends on it.</p>"
                        "<p>If it fails, check the URL (<code>localhost</code> inside this container is "
                        "the container itself, so use the host's IP), that the Plex token is still "
                        "valid, that Plex is running, and that Verify SSL is off for a self-signed "
                        "certificate. Fix them in Edit server, Connection tab.</p>"
                    ),
                    "ok": connection_result.ok,
                    "severity": "critical",
                    "current": "reachable" if connection_result.ok else "unreachable",
                    "recommended": "reachable",
                    "actions": {},
                    "reason": "" if connection_result.ok else connection_result.message,
                    "meta": {},
                }
            ],
        }

    @staticmethod
    def _version_section(version: str | None) -> dict[str, Any]:
        """The version Plex reports; nothing to set."""
        return {
            "id": "version",
            "title": "Server version",
            "ok": True,
            "severity": "info",
            "checks": [
                {
                    "id": "server_version",
                    "label": f"Plex {version}" if version else "Plex version",
                    "tooltip": "Any recent Plex release works",
                    "explanation": (
                        "<p>The version Plex reports. Any recent release works with this app, so there "
                        "is nothing to set.</p>"
                    ),
                    "ok": True,
                    "severity": "info",
                    "current": version or "unknown",
                    "recommended": None,
                    "actions": {},
                    "reason": None,
                    "meta": {},
                }
            ],
        }

    def _library_settings_section(self, prefs: dict[str, Any], prefs_error: str | None) -> dict[str, Any]:
        """Plex's server-wide library scan settings, after any scheduled job that delays new previews.

        ``prefs_error`` says why ``prefs`` couldn't be read; no setting is then called right or wrong.
        """
        checks: list[dict[str, Any]] = []
        hold_check = self._hold_previews_check(prefs)
        if hold_check is not None:
            checks.append(hold_check)
        if prefs_error is not None:
            checks.append(self._unread_settings_check(prefs_error))
        else:
            for pref in self._PLEX_RECOMMENDED_PREFS:
                current = prefs.get(pref.flag)
                row_ok = pref_bool(current) is pref.recommended
                checks.append(
                    {
                        "id": pref.row.check_id,
                        "label": pref.label,
                        "tooltip": pref.row.tooltip,
                        "explanation": pref.row.explanation,
                        "ok": row_ok,
                        "severity": "recommended",
                        "current": current,
                        "recommended": pref.recommended,
                        "actions": self._plex_flag_actions(pref, current),
                        "reason": None if row_ok else pref.rationale,
                        "meta": {"flag": pref.flag},
                    }
                )
        ok = all(check["ok"] for check in checks)
        return {
            "id": "library_settings",
            "title": "Library settings",
            "ok": ok,
            "severity": "info" if ok else "recommended",
            "checks": checks,
        }

    def _config_folder_section(self) -> dict[str, Any]:
        """Whether the Plex config folder is there and writable. Read-only: ``os.access``, never a test write."""
        plex_config_folder = str((self._server_config.output or {}).get("plex_config_folder") or "").strip()
        folder_ok = True
        folder_current = "unset"
        folder_reason: str | None = None
        if plex_config_folder:
            exists = os.path.isdir(plex_config_folder)
            writable = exists and os.access(plex_config_folder, os.W_OK)
            if not exists:
                folder_ok = False
                folder_current = "missing"
                folder_reason = f"{plex_config_folder!r} does not exist on this container. Verify the mount is correct."
            elif not writable:
                folder_ok = False
                folder_current = "read-only"
                folder_reason = (
                    f"{plex_config_folder!r} is not writable by this process. "
                    "Check Docker mount (not :ro) and PUID/PGID permissions."
                )
            else:
                folder_current = "writable"
        else:
            folder_ok = False
            folder_reason = "Plex config folder is not configured."
        return {
            "id": "plex_config_folder",
            "title": "Plex config folder",
            "ok": folder_ok,
            "severity": "critical" if not folder_ok else "info",
            "checks": [
                {
                    "id": "config_folder_writable",
                    "label": "Plex config folder is writable",
                    "tooltip": "The folder where this app saves previews for Plex",
                    "explanation": (
                        "<p>This app saves previews under <code>&lt;config&gt;/Media/localhost/...</code> "
                        "in the Plex config folder. The check tests that the folder exists in this "
                        "container and that this app can write to it. It changes nothing in the "
                        "folder.</p>"
                        "<p>If it fails, previews are made but can't be saved. Check that the folder is "
                        "mounted read-write (not <code>:ro</code>), that the host path is right, and "
                        "that PUID and PGID match the user that owns the folder. Fix the path in Edit "
                        "server, Connection tab, and the mount in your Docker compose file.</p>"
                    ),
                    "ok": folder_ok,
                    "severity": "critical" if not folder_ok else "info",
                    "current": folder_current,
                    "recommended": "writable",
                    "actions": {},
                    "reason": folder_reason,
                    "meta": {"path": plex_config_folder},
                }
            ],
        }

    def _vendor_extraction_section(self) -> dict[str, Any]:
        """One row per library on whether Plex makes its own previews there."""
        vendor_probe_ok = True
        vendor_probe_reason = ""
        try:
            extraction_status = self.get_vendor_extraction_status()
        except Exception as exc:
            logger.debug("Plex preview-generation status probe failed for {!r}: {}", self.name, exc)
            extraction_status = {
                "extracting_count": 0,
                "stopped_count": 0,
                "skipped_count": 0,
                "total": 0,
                "libraries": [],
            }
            vendor_probe_ok = False
            vendor_probe_reason = f"Could not read library extraction state: {redact_secrets(str(exc))}"

        vendor_explanation = (
            "<p>When this is on, Plex makes its own previews while it analyses a library. This app makes the "
            "same previews.</p>"
            "<p>Turn it off. If both write previews, Plex's pass can overwrite this app's with a "
            "lower-quality or differently-spaced version.</p>"
        )

        vendor_checks: list[dict[str, Any]] = []
        if not vendor_probe_ok:
            # "recommended", not "info": the page hides info rows. Not critical: playback doesn't depend on it.
            vendor_checks.append(
                {
                    "id": "vendor_extraction_state",
                    "label": "Plex's own previews",
                    "tooltip": "Stop Plex making its own previews",
                    "explanation": vendor_explanation,
                    "ok": False,
                    "severity": "recommended",
                    "current": "unknown (probe failed)",
                    "recommended": "stopped",
                    "actions": {},
                    "reason": vendor_probe_reason or None,
                    "meta": extraction_status,
                }
            )
        else:
            libs = extraction_status.get("libraries") or []
            auditable = [lib for lib in libs if lib.get("state") in ("extracting", "stopped")]
            unreadable = [lib for lib in libs if lib.get("state") == "unreadable"]

            for lib in auditable:
                section_key = str(lib.get("key") or "")
                section_name = str(lib.get("name") or section_key or "library")
                escaped_name = html.escape(section_name)
                extracting = lib.get("state") == "extracting"
                vendor_checks.append(
                    {
                        "id": f"vendor_extraction:{section_key}" if section_key else "vendor_extraction_state",
                        "label": f"{section_name}: Plex's own previews",
                        "tooltip": "Stop Plex making its own previews on this library",
                        "explanation": vendor_explanation,
                        "ok": not extracting,
                        "severity": "recommended",
                        "current": bool(extracting),
                        "recommended": False,
                        "actions": {
                            "disable": {
                                "action": "set_vendor_extraction",
                                "args": {"scan_extraction": False, "library_ids": [section_key]}
                                if section_key
                                else {"scan_extraction": False},
                                "confirm": {
                                    "kind": "button",
                                    "phrase": "",
                                    # The frontend renders this body with innerHTML,
                                    # so server-supplied names must be escaped.
                                    "body": (
                                        f"Stops Plex making its own previews on {escaped_name}. "
                                        "Existing previews are kept."
                                    ),
                                },
                            },
                            "enable": {
                                "action": "set_vendor_extraction",
                                "args": {"scan_extraction": True, "library_ids": [section_key]}
                                if section_key
                                else {"scan_extraction": True},
                                "confirm": {
                                    "kind": "button",
                                    "phrase": "",
                                    "body": (
                                        f"Lets Plex make its own previews on {escaped_name} again. "
                                        "Whichever writes last wins, so this app's previews can be "
                                        "overwritten."
                                    ),
                                },
                            },
                        },
                        "reason": None,
                        "meta": {"library_id": section_key, "library_name": section_name},
                    }
                )

            for lib in unreadable:
                section_key = str(lib.get("key") or "")
                section_name = str(lib.get("name") or section_key or "library")
                vendor_checks.append(
                    {
                        "id": f"vendor_extraction_unreadable:{section_key}",
                        "label": f"{section_name}: Plex's own previews",
                        "tooltip": "This app couldn't read this library's setting",
                        "explanation": vendor_explanation,
                        "ok": False,
                        "severity": "recommended",
                        "current": "unknown",
                        "recommended": "stopped",
                        "actions": {},
                        "reason": f"Couldn't read this library's setting: {lib.get('reason')}. Click Check again.",
                        "meta": {"library_id": section_key, "library_name": section_name},
                    }
                )

            if not vendor_checks:
                # No libraries at all (fresh install). Keep the section
                # visible so users know what it's for, but mark it clean.
                vendor_checks.append(
                    {
                        "id": "vendor_extraction_state",
                        "label": "Plex's own previews",
                        "tooltip": "No libraries to audit yet",
                        "explanation": vendor_explanation,
                        "ok": True,
                        "severity": "info",
                        "current": "no libraries",
                        "recommended": None,
                        "actions": {},
                        "reason": None,
                        "meta": extraction_status,
                    }
                )

        vendor_section_ok = vendor_probe_ok and all(c.get("ok") for c in vendor_checks)
        vendor_section_severity = "info" if vendor_section_ok else "recommended"

        return {
            "id": "vendor_extraction",
            "title": "Plex's own preview generation",
            "ok": vendor_section_ok,
            "severity": vendor_section_severity,
            "checks": vendor_checks,
        }

    def _path_mappings_section(self) -> dict[str, Any]:
        """Whether each path mapping's local folder exists here."""
        mapping_rows = list(self._server_config.path_mappings or [])
        broken: list[str] = []
        for row in mapping_rows:
            if not isinstance(row, dict):
                continue
            local_prefix = str(row.get("local_prefix") or "").strip()
            if local_prefix and not os.path.isdir(local_prefix):
                broken.append(local_prefix)
        mappings_ok = not broken
        return {
            "id": "path_mappings",
            "title": "Path mappings",
            "ok": mappings_ok,
            "severity": "recommended" if not mappings_ok else "info",
            "checks": [
                {
                    "id": "path_mappings_valid",
                    "label": f"{len(mapping_rows)} path mapping{'s' if len(mapping_rows) != 1 else ''} configured",
                    "tooltip": "Each mapping must point at a folder that exists in this container",
                    "explanation": (
                        "<p>A path mapping turns the paths Plex reports (for example "
                        "<code>/data/Movies</code>) into the paths this app can read (for example "
                        "<code>/mnt/media/Movies</code>). The check tests that the local folder of each "
                        "mapping exists in this container.</p>"
                        "<p>If it fails, this app can't find the file Plex names and makes no preview "
                        "for it. Check for a removed or renamed Docker volume, a typo in the mapping, or "
                        "an unmounted disk. Fix the mapping in Edit server, Path mappings tab.</p>"
                    ),
                    "ok": mappings_ok,
                    "severity": "recommended" if not mappings_ok else "info",
                    "current": len(mapping_rows) - len(broken),
                    "recommended": len(mapping_rows),
                    "actions": {},
                    "reason": (f"{len(broken)} mapping folder(s) missing in this container: " + ", ".join(broken))
                    if broken
                    else None,
                    "meta": {"broken": broken},
                }
            ],
        }

    def previews_readiness(self) -> dict[str, Any]:
        """Unified readiness payload for the Previews readiness card.

        Returns the envelope documented on :meth:`MediaServer.previews_readiness`. Plex sections, in order:
        ``connection``, ``version``, ``markers`` (Intro & Credits: its rows, or one row saying it is off),
        ``chapter_thumbnails``, ``plex_loudness`` and ``plex_voice`` (each only while that feature is on),
        ``library_settings`` (server-wide scan preferences), ``plex_config_folder``, ``vendor_extraction`` and
        ``path_mappings``.
        """
        from ..markers import readiness as markers_readiness
        from .chapter_readiness import chapter_readiness_section
        from .loudness_readiness import loudness_readiness_section
        from .voice_readiness import voice_readiness_section

        connection_result = self.test_connection()
        sections = [
            self._connection_section(connection_result),
            self._version_section(connection_result.version),
        ]

        # Built from the facts the Intro & Credits tab already asked for, never a second probe, except Plex's
        # per-library "Intro markers" / "Credits markers" settings, read fresh (see markers_readiness.marker_facts).
        marker_facts = markers_readiness.marker_facts(self, self._server_config)
        if marker_facts.enabled is False:
            sections.append(markers_readiness.off_section())
        elif marker_facts.on or marker_facts.check_failed:
            marker_section = markers_readiness.plex_section(marker_facts)
            if marker_section is not None:
                sections.append(marker_section)

        prefs: dict[str, Any] = {}
        prefs_error: str | None = None
        if not self._has_credentials():
            prefs_error = "Enter the Plex URL and token."
        else:
            try:
                prefs = self.server_prefs()
            except Exception as exc:
                prefs_error = redact_secrets(str(exc))
                logger.debug("Plex prefs probe failed for {!r}: {}", self.name, prefs_error)

        for builder in (chapter_readiness_section, loudness_readiness_section, voice_readiness_section):
            section = builder(self, self._server_config, prefs)
            if section is not None:
                sections.append(section)

        sections += [
            self._library_settings_section(prefs, prefs_error),
            self._config_folder_section(),
            self._vendor_extraction_section(),
            self._path_mappings_section(),
        ]
        return {
            "vendor": "plex",
            "overall_ok": has_no_critical_failure(sections),
            "sections": sections,
        }
