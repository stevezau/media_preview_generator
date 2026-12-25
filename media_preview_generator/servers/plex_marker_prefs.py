"""Plex's own detection settings (markers, loudness, voice activity) and the markers an item has."""

from __future__ import annotations

import threading
from collections.abc import Collection
from typing import Any
from urllib.parse import quote

from loguru import logger

from ..plex_versions import is_optimized_copy
from ..rating_key import bare_rating_key
from ..utils import redact_secrets
from .plex_connection import PlexConnection, pref_bool
from .plex_library import section_by_key
from .plex_scheduled_jobs import MOVIE_TV_SECTION_TYPES, PLEX_JOBS_BY_KEY

# Each library's own "Intro markers" / "Credits markers" setting (Edit library → Advanced). Plex detects in a library
# only when this is on AND the server-wide ``Generate…MarkerBehavior`` pref isn't ``never``. While it is off, Plex also
# serves no marker of that type in the library, its own or anyone else's, so no skip button shows there. Only TV
# libraries have the intro one; both default to on.
LIBRARY_MARKER_DETECTION_PREFS: dict[str, str] = {
    key: PLEX_JOBS_BY_KEY[key].library_pref for key in ("intro", "credits")
}
# Plex's server-wide detection prefs (Settings → Library → Generate intro / credits video markers). ``never`` stops its
# own detection everywhere and leaves every marker served.
SERVER_MARKER_DETECTION_PREFS: dict[str, str] = {key: PLEX_JOBS_BY_KEY[key].server_pref for key in ("intro", "credits")}


class PlexMarkerPrefs(PlexConnection):
    """Plex's own analysis jobs and markers."""

    def get_marker_detection_prefs(self) -> dict[str, str | None]:
        """Plex's own intro/credits detection prefs, read fresh (Plex hides them on servers without Plex Pass)."""
        try:
            prefs = self.server_prefs()
        except Exception as exc:
            logger.debug("Plex marker prefs unavailable for {}: {}", self.name, exc)
            prefs = {}
        return {key: str(prefs[pref]) if pref in prefs else None for key, pref in SERVER_MARKER_DETECTION_PREFS.items()}

    def get_library_marker_detection(self, library_ids: Collection[str]) -> dict[str, dict[str, Any]] | None:
        """Each library's own intro/credits detection switch (Edit library → Advanced), read fresh.

        Read the same way as ``enableBIFGeneration`` (:meth:`get_vendor_extraction_status`): the section list, then
        each wanted section's ``/prefs``.

        Args:
            library_ids: Section keys to read. Sections not listed, and anything but movie and TV libraries, are
                left out.

        Returns:
            ``{section_key: {"type": "movie" | "show", "intro": bool | None, "credits": bool | None}}``. A pref this
            section doesn't list (a movie library's intro, or an older Plex) or whose prefs couldn't be read is
            None. None when the section list itself couldn't be read.
        """
        from ..plex_client import retry_plex_call

        wanted = {str(library_id) for library_id in library_ids}
        if not wanted:
            return {}
        try:
            # Readiness-only reads: no retries. A hung Plex would otherwise stall the whole Setup Health
            # probe by ~4x per library (retry_plex_call's default max_retries=3, one call per section).
            sections = retry_plex_call(self.connect().library.sections, max_retries=0)
        except Exception as exc:
            logger.debug("Plex library detection prefs unavailable for {}: {}", self.name, exc)
            return None
        out: dict[str, dict[str, Any]] = {}
        for section in sections:
            section_type = str(getattr(section, "type", "") or "")
            section_key = str(getattr(section, "key", "") or "")
            if section_type not in MOVIE_TV_SECTION_TYPES or section_key not in wanted:
                continue
            entry: dict[str, Any] = {"type": section_type, "intro": None, "credits": None}
            out[section_key] = entry
            try:
                settings = retry_plex_call(section.settings, max_retries=0)
            except Exception as exc:
                logger.debug("Plex library {} detection prefs unavailable on {}: {}", section_key, self.name, exc)
                continue
            by_id = {str(getattr(setting, "id", "")): setting for setting in settings}
            for kind, pref in LIBRARY_MARKER_DETECTION_PREFS.items():
                if pref in by_id:
                    entry[kind] = pref_bool(getattr(by_id[pref], "value", None))
        return out

    def turn_on_library_marker_detection(self, library_id: str, prefs: Collection[str]) -> str | None:
        """Switch one library's own "Intro markers" and/or "Credits markers" setting back on.

        While one is off, Plex serves no marker of that type in the library, ours included.

        Args:
            library_id: The section key.
            prefs: Names from :data:`LIBRARY_MARKER_DETECTION_PREFS`, each set to on.

        Returns:
            None on success, otherwise why not.

        Raises:
            ValueError: ``prefs`` is empty or names anything else.
        """
        from ..plex_client import retry_plex_call

        allowed = set(LIBRARY_MARKER_DETECTION_PREFS.values())
        names = list(dict.fromkeys(prefs))
        if not names or any(name not in allowed for name in names):
            raise ValueError(f"prefs must be one or both of {sorted(allowed)}")
        try:
            plex = self.connect()
            sections = retry_plex_call(plex.library.sections)
        except Exception as exc:
            return f"couldn't list Plex's libraries: {redact_secrets(str(exc))}"
        section = section_by_key(sections, library_id)
        if section is None:
            return f"library {library_id} not found on this Plex"
        section_type = str(getattr(section, "type", "") or "")
        if section_type not in MOVIE_TV_SECTION_TYPES:
            return f"library {library_id} is not a movie or TV library"
        if LIBRARY_MARKER_DETECTION_PREFS["intro"] in names and section_type != "show":
            return f"library {library_id} has no intro detection: only TV libraries do"
        error = self._put_library_prefs(
            library_id, {name: 1 for name in names}, f"turn on the marker settings of Plex library {library_id}"
        )
        if error is None:
            logger.info("Turned on {} for Plex library {} on {!r}", ", ".join(names), library_id, self.name)
        return error

    def set_marker_detection_never(self, types: Collection[str]) -> str | None:
        """Set Plex's server-wide intro and/or credits detection to Never, in one ``PUT /:/prefs``.

        That stops Plex's own detection in every library while every library keeps serving its markers, unlike a
        library's own setting turned off.

        Args:
            types: ``"intro"`` and/or ``"credits"``.

        Returns:
            None on success, otherwise why not.

        Raises:
            ValueError: ``types`` is empty or names anything else.
        """
        wanted = set(types)
        if not wanted or not wanted <= set(SERVER_MARKER_DETECTION_PREFS):
            raise ValueError(f"types must be one or both of {sorted(SERVER_MARKER_DETECTION_PREFS)}")
        prefs = {pref: "never" for kind, pref in SERVER_MARKER_DETECTION_PREFS.items() if kind in wanted}
        error = self._put_server_prefs(prefs, "set Plex's own marker detection to Never")
        if error is None:
            logger.info("Set {} to never on {!r}", ", ".join(prefs), self.name)
        return error

    def set_loudness_analysis_never(self) -> str | None:
        """Set Plex's server-wide loudness analysis to Never (``PUT /:/prefs``); None on success, else why not."""
        from .loudness_readiness import PLEX_LOUDNESS_PREF

        return self._set_pref_never(PLEX_LOUDNESS_PREF, "loudness analysis")

    def set_voice_activity_never(self) -> str | None:
        """Set Plex's server-wide voice activity detection to Never (``PUT /:/prefs``); None on success, else why
        not."""
        from .voice_readiness import PLEX_VOICE_PREF

        return self._set_pref_never(PLEX_VOICE_PREF, "voice activity detection")

    def _set_pref_never(self, pref: str, label: str) -> str | None:
        error = self._put_server_prefs({pref: "never"}, f"set Plex's own {label} to Never")
        if error is None:
            logger.info("Set {} to never on {!r}", pref, self.name)
        return error

    def set_library_loudness_analysis_off(self, library_ids: Collection[str]) -> str | None:
        """Turn Plex's per-library "Enable Loudness Analysis" off for the given movie and TV libraries.

        Leaves the server-wide schedule alone, so music and every other library keep Plex's analysis.
        ``PUT /library/sections/{id}/prefs?enableLoudnessAnalysis=0`` per library.

        Args:
            library_ids: Section keys.

        Returns:
            None on success, otherwise a plain reason naming the library that failed.
        """
        return self._turn_library_job_off("loudness", "loudness analysis", library_ids)

    def set_library_voice_activity_off(self, library_ids: Collection[str]) -> str | None:
        """Turn Plex's per-library voice activity switch off for the given movie and TV libraries.

        ``PUT /library/sections/{id}/prefs?enableVoiceActivityGeneration=0`` per library; the server-wide
        setting stays as it is.

        Args:
            library_ids: Section keys.

        Returns:
            None on success, otherwise a plain reason naming the library that failed.
        """
        return self._turn_library_job_off("voice", "voice activity", library_ids)

    def _turn_library_job_off(self, job_key: str, label: str, library_ids: Collection[str]) -> str | None:
        """Write one Plex job's per-library switch to 0 in each given movie or TV library."""
        from ..plex_client import retry_plex_call

        try:
            plex = self.connect()
            sections = retry_plex_call(plex.library.sections)
        except Exception as exc:
            return f"couldn't list Plex's libraries: {redact_secrets(str(exc))}"
        pref = PLEX_JOBS_BY_KEY[job_key].library_pref
        for library_id in dict.fromkeys(str(i) for i in library_ids):
            section = section_by_key(sections, library_id)
            if section is None:
                return f"library {library_id} not found on this Plex"
            title = str(getattr(section, "title", "") or library_id)
            if str(getattr(section, "type", "") or "") not in MOVIE_TV_SECTION_TYPES:
                return f"{title} is not a movie or TV library"
            error = self._put_library_prefs(
                library_id, {pref: 0}, f"turn off Plex's {label} in library {library_id} ({title})"
            )
            if error is not None:
                return f"{title}: {error}"
            logger.info("Turned off Plex's {} in library {} ({}) on {!r}", label, library_id, title, self.name)
        return None

    def set_jobs_for_previews(self, prefs: dict[str, str]) -> str | None:
        """Set Plex's server-wide job settings (``{pref id: value}``) in one ``PUT /:/prefs``.

        Returns:
            None on success, otherwise why not.
        """
        error = self._put_server_prefs(prefs, "set Plex's scheduled jobs")
        if error is None:
            logger.info("Set {} on {!r}", ", ".join(f"{pref}={value}" for pref, value in prefs.items()), self.name)
        return error

    def hidden_marker_types(self, library_id: str) -> frozenset[str] | None:
        """The marker types Plex hides in one library: those whose own setting (Edit library → Advanced) is off.

        Plex leaves every ``<Marker>`` of such a type out of what it serves for the library's items, the markers this
        app writes included, and clients show no skip button for it. An answer is kept for this client's lifetime and
        concurrent callers share one read; a read that failed is tried again by the next caller.

        Args:
            library_id: The section key.

        Returns:
            ``"intro"`` / ``"credits"`` for each setting that is off (empty when none is, or when the library doesn't
            list it, like a movie library's intro), or None when the library's settings couldn't be read.
        """
        key = str(library_id)
        with self._hidden_guard:
            lock = self._hidden_locks.setdefault(key, threading.Lock())
        with lock:
            if key not in self._hidden_types:
                hidden = self._read_hidden_marker_types(key)
                if hidden is None:
                    return None
                self._hidden_types[key] = hidden
            return self._hidden_types[key]

    def _read_hidden_marker_types(self, library_id: str) -> frozenset[str] | None:
        from ..plex_client import retry_plex_call

        try:
            root = retry_plex_call(self.connect().query, f"/library/sections/{quote(library_id, safe='')}/prefs")
        except Exception as exc:
            logger.debug("Plex library {} settings unavailable on {}: {}", library_id, self.name, exc)
            return None
        if root is None:
            return None
        values = {setting.get("id"): setting.get("value") for setting in root.iter("Setting")}
        return frozenset(
            kind for kind, pref in LIBRARY_MARKER_DETECTION_PREFS.items() if pref_bool(values.get(pref)) is False
        )

    def get_markers(
        self,
        item_id: str,
        *,
        unknown_if_hidden: bool = False,
        part_durations: dict[str, list[int | None]] | None = None,
    ) -> list[dict] | None:
        """Intro/credits markers Plex serves for an item (``includeMarkers=1``).

        Args:
            item_id: Rating key or metadata key.
            unknown_if_hidden: Answer None while the item's library hides a marker type (:meth:`hidden_marker_types`):
                Plex then serves no marker of that type there, its own or ours, so what it serves says nothing about
                what the item has. False: what clients see.
            part_durations: When given, ``part_durations[item_id]`` is set to what :meth:`get_part_durations` would
                answer, read from the same response, so a caller needing both asks Plex once.

        Returns:
            ``{"type", "start_ms", "end_ms", "final"}`` per intro or credits marker; None on error, or (with
            ``unknown_if_hidden``) when the library hides a type or its settings couldn't be read.
        """
        from ..plex_client import retry_plex_call

        bare_id = bare_rating_key(item_id)
        if bare_id is None:
            return None
        try:
            root = retry_plex_call(self.connect().query, f"/library/metadata/{bare_id}?includeMarkers=1")
        except Exception as exc:
            logger.debug("Plex marker read failed for {}: {}", bare_id, exc)
            return None
        node = next(iter(root), None) if root is not None else None
        if node is None:
            return None
        if part_durations is not None:
            part_durations[item_id] = self._part_durations(node)
        if unknown_if_hidden:
            library_id = node.get("librarySectionID") or root.get("librarySectionID")
            hidden = self.hidden_marker_types(library_id) if library_id else None
            if hidden is None or hidden:
                logger.debug(
                    "Plex item {}: its library {} hides {}; its markers are unknown",
                    bare_id,
                    library_id or "(unknown)",
                    " and ".join(sorted(hidden)) if hidden else "markers it couldn't check",
                )
                return None
        out = []
        for m in node.findall("Marker"):
            if m.get("type") not in ("intro", "credits"):
                continue
            out.append(
                {
                    "type": m.get("type"),
                    "start_ms": int(m.get("startTimeOffset") or 0),
                    "end_ms": int(m.get("endTimeOffset") or 0),
                    "final": m.get("final") in ("1", "true"),
                }
            )
        return out

    def get_part_durations(self, item_id: str) -> list[int | None] | None:
        """Duration of every part of every version of an item (Plex serves one marker set per item).

        Args:
            item_id: Rating key or metadata key.

        Returns:
            Milliseconds per ``Media/Part`` in Plex's order (None for a part without a duration), or None on error.
        """
        from ..plex_client import retry_plex_call

        bare_id = bare_rating_key(item_id)
        if bare_id is None:
            return None
        try:
            root = retry_plex_call(self.connect().query, f"/library/metadata/{bare_id}")
        except Exception as exc:
            logger.debug("Plex part read failed for {}: {}", bare_id, exc)
            return None
        node = next(iter(root), None) if root is not None else None
        if node is None:
            return None
        return self._part_durations(node)

    @staticmethod
    def _part_durations(node: Any) -> list[int | None]:
        durations: list[int | None] = []
        for part in node.findall("Media/Part"):
            raw = part.get("duration")
            durations.append(int(raw) if raw and raw.isdigit() else None)
        return durations

    def get_version_count(self, item_id: str) -> int | None:
        """How many versions an item has: its ``Media`` nodes, leaving out Plex's optimized copies.

        A stacked version has several parts but is one version.

        Args:
            item_id: Rating key or metadata key.

        Returns:
            The number of versions, or None on error or when Plex has no such item.
        """
        from ..plex_client import retry_plex_call

        bare_id = bare_rating_key(item_id)
        if bare_id is None:
            return None
        try:
            root = retry_plex_call(self.connect().query, f"/library/metadata/{bare_id}")
        except Exception as exc:
            logger.debug("Plex version read failed for {}: {}", bare_id, exc)
            return None
        node = next(iter(root), None) if root is not None else None
        if node is None:
            return None
        return sum(
            1
            for media in node.findall("Media")
            if not any(is_optimized_copy(media.get("proxyType"), part.get("file")) for part in media.findall("Part"))
        )
