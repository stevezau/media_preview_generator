"""The parts of Setup Health that Emby and Jellyfin share: each library's options, checked against what this app needs.

Both servers keep the options that matter as ``LibraryOptions`` on every ``/Library/VirtualFolders`` entry. Which options
those are, and what the card says about each, is the vendor's: the hooks at the top of :class:`EmbyishHealthClient`.
"""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import requests
from loguru import logger

from ..utils import redact_secrets
from ._embyish import EmbyApiClient
from ._flag_targets import flag_refusal
from .base import FlagTarget, HealthCheckIssue


class RecommendedSetting(NamedTuple):
    """One library option this app has a recommendation for."""

    flag: str
    label: str
    recommended: bool
    severity: str
    rationale: str


class LibrarySettingsError(Exception):
    """The server's library settings couldn't be read; the message says why."""


@dataclass(frozen=True)
class LibraryRead:
    """The server's video libraries, read once for everything on the card that needs them.

    Attributes:
        folders: ``(library_id, raw)`` per video library.
        error: Why they couldn't be read; None when they were. A server without libraries has neither.
    """

    folders: list[tuple[str, dict]] = field(default_factory=list)
    error: LibrarySettingsError | None = None


def library_options(raw: dict) -> dict[str, Any]:
    """The ``LibraryOptions`` of one ``/Library/VirtualFolders`` entry."""
    return raw.get("LibraryOptions") or {}


class EmbyishHealthClient(EmbyApiClient):
    """The settings audit, its fixes and its Setup Health sections, driven by what the vendor recommends."""

    # Per option: ``check_id`` and ``docs_anchor`` (stable ids for the API and the docs), ``tooltip`` (one line),
    # ``explanation`` (HTML for the info popover; only our own literals land there), ``enable_body`` and
    # ``disable_body`` (plain text for the confirm dialog). ``disable_kind`` is "type" where turning the option off
    # deletes data and the user has to type ``disable_phrase`` first; "button" when left out.
    _FLAG_METADATA: dict[str, dict[str, Any]] = {}

    @abstractmethod
    def _recommended_settings(self) -> tuple[RecommendedSetting, ...]:
        """The options to check, in the order the card shows them."""

    @abstractmethod
    def _vendor_extraction_flags(self) -> tuple[tuple[str, bool], ...]:
        """The ``(flag, value)`` pairs a library has when the server isn't making its own previews."""

    def _flag_texts(self, flag: str) -> dict[str, Any]:
        """``_FLAG_METADATA`` for one option; a vendor whose texts depend on the server's state resolves them here."""
        return self._FLAG_METADATA.get(flag, {})

    def _flag_applies(self, flag: str, options: dict[str, Any]) -> bool:
        """Whether a library with these options has ``flag`` at all."""
        del flag, options
        return True

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def _read_libraries(self) -> LibraryRead:
        """Every video library with its options, or why they couldn't be read."""
        try:
            return LibraryRead(self._video_library_folders())
        except Exception as exc:
            logger.debug("Library settings read failed for {!r}: {}", self.name, redact_secrets(str(exc)))
            reason = redact_secrets(str(exc)) or type(exc).__name__
            status = exc.response.status_code if isinstance(exc, requests.HTTPError) and exc.response is not None else 0
            if status in (401, 403):
                reason = (
                    f"{self.vendor_name} refused the request (HTTP {status}). "
                    "The account this app connects with needs administrator rights."
                )
            return LibraryRead(error=LibrarySettingsError(f"Couldn't read library settings: {reason}"))

    def check_settings_health(self) -> list[HealthCheckIssue]:
        """One issue per video library and option that isn't set as recommended.

        Returns:
            The issues, in library order. Empty when every library is set as recommended.

        Raises:
            LibrarySettingsError: The settings couldn't be read.
        """
        libraries = self._read_libraries()
        if libraries.error is not None:
            raise libraries.error

        issues: list[HealthCheckIssue] = []
        recommended = self._recommended_settings()
        for lib_id, raw in libraries.folders:
            options = library_options(raw)
            for setting in recommended:
                current = bool(options.get(setting.flag, False))
                if current == setting.recommended or not self._flag_applies(setting.flag, options):
                    continue
                issues.append(
                    HealthCheckIssue(
                        library_id=lib_id,
                        library_name=str(raw.get("Name") or ""),
                        flag=setting.flag,
                        label=setting.label,
                        rationale=setting.rationale,
                        current=current,
                        recommended=setting.recommended,
                        severity=setting.severity,
                        fixable=True,
                    )
                )
        return issues

    def get_vendor_extraction_status(self, libraries: LibraryRead | None = None) -> dict[str, int]:
        """How many video libraries the server makes its own previews for.

        A library counts as stopped only when every option in :meth:`_vendor_extraction_flags` has its value there.

        Args:
            libraries: An earlier read to count; None reads the server now.

        Returns:
            ``{"extracting_count", "stopped_count", "skipped_count", "total"}`` (no library is ever skipped here).

        Raises:
            LibrarySettingsError: The libraries couldn't be read.
        """
        if libraries is None:
            libraries = self._read_libraries()
        if libraries.error is not None:
            raise libraries.error

        flags = self._vendor_extraction_flags()
        stopped = 0
        for _lib_id, raw in libraries.folders:
            options = library_options(raw)
            stopped += all(
                bool(options.get(flag, False)) == want for flag, want in flags if self._flag_applies(flag, options)
            )
        total = len(libraries.folders)
        return {
            "extracting_count": total - stopped,
            "stopped_count": stopped,
            "skipped_count": 0,
            "total": total,
        }

    # ------------------------------------------------------------------
    # Changing
    # ------------------------------------------------------------------

    def apply_recommended_settings(self, flags: list[str] | None = None) -> dict[str, str]:
        """Set every option that isn't as recommended, in every video library.

        Args:
            flags: Only these options; None for all of them.

        Returns:
            ``"ok"`` or an error per ``"<library_id>:<flag>"``; a failure to list the libraries is one ``"_global"``
            entry.
        """
        recommended = [s for s in self._recommended_settings() if flags is None or s.flag in flags]

        def edit(_lib_id: str, options: dict) -> list[str]:
            changed: list[str] = []
            for setting in recommended:
                if not self._flag_applies(setting.flag, options):
                    continue
                if bool(options.get(setting.flag, False)) == setting.recommended:
                    continue
                options[setting.flag] = setting.recommended
                changed.append(setting.flag)
            return changed

        return self._update_video_library_options(edit)

    def apply_flag_values(self, targets: list[FlagTarget]) -> dict[str, str]:
        """Set each option to the value asked for, which can be the opposite of the recommended one.

        Args:
            targets: ``{flag, value, library_ids}`` rows. A row without ``library_ids`` is for every video library; one
                that names a library wins over it there.

        Returns:
            ``"ok"`` or an error per ``"<library_id>:<flag>"``, as in :meth:`apply_recommended_settings`. A row that
            names a setting this server type doesn't offer, or a value that isn't a boolean, is an error keyed
            ``":<flag>"`` and writes nothing.
        """
        refused: dict[str, str] = {}
        rows_by_flag: dict[str, list[FlagTarget]] = {}
        for target in targets:
            flag = str(target.get("flag") or "")
            if not flag:
                continue
            refusal = flag_refusal(flag, target.get("value"), self._FLAG_METADATA)
            if refusal:
                refused[f":{flag}"] = refusal
            else:
                rows_by_flag.setdefault(flag, []).append(target)
        if not rows_by_flag:
            return refused

        def edit(lib_id: str, options: dict) -> list[str]:
            changed: list[str] = []
            for flag, rows in rows_by_flag.items():
                if not self._flag_applies(flag, options):
                    continue
                for_this = next((r for r in rows if lib_id in (r.get("library_ids") or ())), None)
                row = for_this or next((r for r in rows if r.get("library_ids") is None), None)
                if row is None:
                    continue
                want = row["value"]
                if bool(options.get(flag, False)) == want:
                    continue
                options[flag] = want
                changed.append(flag)
            return changed

        return {**refused, **self._update_video_library_options(edit)}

    # ------------------------------------------------------------------
    # Setup Health sections
    # ------------------------------------------------------------------

    def _connection_section(self, reason: str) -> dict[str, Any]:
        """Build the ``connection`` section.

        Args:
            reason: Why the server couldn't be reached; empty when it answered.
        """
        ok = not reason
        vendor = self.vendor_name
        return {
            "id": "connection",
            "title": "Connection",
            "docs_anchor": "connection",
            "ok": ok,
            "severity": "critical",
            "checks": [
                {
                    "id": "reachable",
                    "label": f"{vendor} reachable",
                    "docs_anchor": "connection",
                    "tooltip": f"This app can reach {vendor} and {vendor} accepted the credentials",
                    "explanation": (
                        f"<p>This app asked {vendor} for its system information and got an answer. Every other "
                        "check on this card depends on it.</p>"
                        "<p>If it fails, check the URL (<code>localhost</code> inside this container is "
                        "the container itself, so use the host's IP), that the API key is still valid, "
                        f"and that {vendor} is running. Fix them in Edit server, Connection tab.</p>"
                    ),
                    "ok": ok,
                    "severity": "critical",
                    "current": "reachable" if ok else "unreachable",
                    "recommended": "reachable",
                    "actions": {},
                    "reason": reason,
                    "meta": {},
                }
            ],
        }

    def _library_settings_section(self, libraries: LibraryRead) -> dict[str, Any]:
        """Build the ``library_settings`` section: one row per video library and option.

        Args:
            libraries: The libraries, read once for the whole card.

        Returns:
            The section. When the libraries couldn't be read it has one failing row that says why.
        """
        recommended = self._recommended_settings()
        if libraries.error is not None:
            checks = [self._unread_settings_check(libraries.error, recommended)]
        else:
            checks = [
                self._library_setting_check(lib_id, raw, setting)
                for lib_id, raw in libraries.folders
                for setting in recommended
                if self._flag_applies(setting.flag, library_options(raw))
            ]
        return {
            "id": "library_settings",
            "title": "Library settings",
            "docs_anchor": "library-settings",
            "ok": all(check["ok"] for check in checks),
            "severity": _worst_severity(check["severity"] for check in checks if not check["ok"]),
            "checks": checks,
        }

    def _library_setting_check(self, lib_id: str, raw: dict, setting: RecommendedSetting) -> dict[str, Any]:
        """The row for one option of one library."""
        lib_name = str(raw.get("Name") or "")
        current = bool(library_options(raw).get(setting.flag, False))
        ok = current == setting.recommended
        texts = self._flag_texts(setting.flag)
        return {
            "id": f"{texts.get('check_id', setting.flag)}:{lib_id}",
            "label": f"{lib_name or 'library'}: {setting.label}",
            "docs_anchor": texts.get("docs_anchor", "library-settings"),
            "tooltip": texts.get("tooltip", setting.rationale),
            "explanation": texts.get("explanation") or f"<p>{setting.rationale}</p>",
            "ok": ok,
            "severity": setting.severity,
            "current": current,
            "recommended": setting.recommended,
            "actions": self._flag_actions(setting.flag, current, lib_id),
            "reason": None if ok else setting.rationale,
            "meta": {"flag": setting.flag, "library_id": lib_id, "library_name": lib_name},
        }

    def _flag_actions(self, flag: str, current: bool, lib_id: str) -> dict[str, Any]:
        """The one change a row offers: the option's other value, in this library only.

        Each carries its own confirm dialog, so the page never decides which changes are safe.
        """
        texts = self._flag_texts(flag)
        if current:
            key = "disable"
            confirm = {
                "kind": texts.get("disable_kind", "button"),
                "phrase": texts.get("disable_phrase", ""),
                "body": texts.get("disable_body", ""),
            }
        else:
            key = "enable"
            confirm = {"kind": "button", "phrase": "", "body": texts.get("enable_body", "")}
        return {
            key: {
                "action": "apply_flag",
                "args": {"flag": flag, "value": not current, "library_ids": [lib_id] if lib_id else None},
                "confirm": confirm,
            }
        }

    def _unread_settings_check(
        self, error: LibrarySettingsError, recommended: tuple[RecommendedSetting, ...]
    ) -> dict[str, Any]:
        """The row shown instead of every library's: nothing is known about their options.

        As serious as the most serious option it stands for, because that one may be wrong.
        """
        vendor = self.vendor_name
        return {
            "id": "library_settings_read",
            "label": f"{vendor}'s library settings",
            "docs_anchor": "library-settings",
            "tooltip": f"This app couldn't read {vendor}'s library settings",
            "explanation": (
                f"<p>This app reads every library's settings from {vendor} to check the ones that affect "
                "previews. The read failed, so it can't tell whether they are right.</p>"
                f"<p>{vendor} shows them only to an administrator. If the reason above says so, connect with an "
                "API key or an administrator account in Edit server, Connection tab. For any other reason, check "
                f"that {vendor} is running, then click Check again.</p>"
            ),
            "ok": False,
            "severity": _worst_severity(setting.severity for setting in recommended),
            "current": "unknown",
            "recommended": None,
            "actions": {},
            "reason": str(error),
            "meta": {},
        }

    def _vendor_extraction_state(self, libraries: LibraryRead) -> dict[str, Any]:
        """The ``ok``, ``current``, ``reason`` and ``meta`` of the ``vendor_extraction_state`` row.

        Args:
            libraries: The libraries, read once for the whole card.
        """
        try:
            status = self.get_vendor_extraction_status(libraries)
        except Exception as exc:
            logger.debug(
                "{} preview-generation status failed for {!r}: {}",
                self.vendor_name,
                self.name,
                redact_secrets(str(exc)),
            )
            return {
                "ok": False,
                "current": "unknown (probe failed)",
                "reason": redact_secrets(str(exc)),
                "meta": {"extracting_count": 0, "stopped_count": 0, "skipped_count": 0, "total": 0},
            }
        total = status["stopped_count"] + status["extracting_count"]
        return {
            "ok": True,
            "current": f"stopped on {status['stopped_count']}/{total}" if total else "unknown",
            "reason": None,
            "meta": status,
        }


def _worst_severity(severities: Iterable[str]) -> str:
    """The most serious of ``severities``; ``"info"`` when there are none."""
    found = set(severities)
    return next((severity for severity in ("critical", "recommended") if severity in found), "info")
