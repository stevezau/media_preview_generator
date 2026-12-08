"""Emby publisher via the Media Preview Bridge for Emby plugin.

Emby has no marker write API. The plugin stores what we POST and writes it into the item's chapter rows as IntroStart /
IntroEnd / CreditsStart, next to the file's own chapters and any marker rows it didn't write, and writes it back after a
refresh deletes it. Native CreditsEnd is sent when the Bridge advertises support; legacy servers skip to EOF. Every POST is
confirmed by reading the item's chapters back.

Emby keeps each version of a video as its own item with its own chapters, and its player shows the chapters of the
version playing. Each version is published on its own, like a Jellyfin item, once the item the job
found is confirmed to be this file's version.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Sequence
from enum import Enum
from typing import TYPE_CHECKING, Any, cast

import requests
from loguru import logger

from ...servers.ownership import apply_path_mappings
from ..decide import EOF_CLAMP_MS
from ..models import Marker, MarkerType
from .base import (
    Capability,
    CapabilityReport,
    ItemNotFoundError,
    MarkerPublisher,
    PublishError,
    Shown,
    compare_shown,
)

if TYPE_CHECKING:
    from ...servers.base import ServerConfig
    from ...servers.emby import EmbyServer
    from ..decide import FileLimits
    from ..settings import ServerMarkersSettings

TICKS_PER_MS = 10_000
MARKERS_FEATURE = "markers"
CREDITS_BEFORE_END_NOTE = "Emby skips to the end of the file"
ONE_CREDITS_START_NOTE = "Emby shows one credits start: the first."
ONE_CREDITS_SPAN_NOTE = "Emby shows one credits span: the first."
CREDENTIALS_REJECTED = "Emby rejected this server's credentials; reconnect it"
# Emby's chapter MarkerType values for each type we write (intro start and end come as a pair).
_ROW_TYPES: dict[MarkerType, tuple[str, ...]] = {
    MarkerType.INTRO: ("IntroStart", "IntroEnd"),
    MarkerType.CREDITS: ("CreditsStart", "CreditsEnd"),
}


def _first_credits(markers: Iterable[Marker]) -> Marker | None:
    """The credits span by start: Emby keeps one credits start per item, so only this one is written."""
    return min((m for m in markers if m.type is MarkerType.CREDITS), key=lambda m: m.start_ms, default=None)


def _as_shown(markers: Iterable[Marker]) -> list[Marker]:
    """``markers`` as Emby can show them: every span of another type, and the first credits span only."""
    markers = list(markers)
    first = _first_credits(markers)
    return [m for m in markers if m.type is not MarkerType.CREDITS or m is first]


def native_credits_supported(server: Any) -> bool:
    getter = getattr(server, "get_bridge_info_cached", None)
    info = getter() if callable(getter) else None
    return isinstance(info, dict) and "credits_end" in (info.get("features") or [])


def credits_note(markers: Iterable[Marker], duration_ms: int | None, *, native: bool = False) -> str:
    """Row and Inspector wording for credits Emby shows differently from how they were decided.

    Args:
        markers: Markers Emby shows (or will show) as ours.
        duration_ms: File duration; None when unknown (then nothing can be said).
        native: The server keeps a credits end, so credits ending early are shown as decided.

    Returns:
        ``ONE_CREDITS_START_NOTE`` (``ONE_CREDITS_SPAN_NOTE`` when native) when there is more than one credits span,
        ``CREDITS_BEFORE_END_NOTE`` when a legacy server's credits end more than 2 s before the file does, or "".
    """
    markers = list(markers)
    if sum(m.type is MarkerType.CREDITS for m in markers) > 1:
        return ONE_CREDITS_SPAN_NOTE if native else ONE_CREDITS_START_NOTE
    if native:
        return ""
    if duration_ms is None:
        return ""
    early = any(m.type is MarkerType.CREDITS and m.end_ms < duration_ms - EOF_CLAMP_MS for m in markers)
    return CREDITS_BEFORE_END_NOTE if early else ""


def _times(markers: Iterable[Marker]) -> list[tuple[MarkerType, int, int]]:
    return [(m.type, m.start_ms, m.end_ms) for m in markers]


def _file_size(path: str) -> int | None:
    try:
        return os.stat(path).st_size
    except OSError:
        return None


def _has_rows(rows: list[dict[str, Any]], mtype: MarkerType) -> bool:
    return any(row["marker_type"] in _ROW_TYPES[mtype] for row in rows)


def _served(
    rows: list[dict[str, Any]], ours: Iterable[Marker], *, native: bool = False
) -> dict[MarkerType, list[tuple[int, int]]]:
    """Emby's chapter markers in ``compare_shown`` form.

    Native credits must contain a real start/end pair. Legacy credits are compared by start only.
    """
    starts: dict[str, list[int]] = {}
    for row in rows:
        starts.setdefault(row["marker_type"], []).append(row["start_ms"])
    served: dict[MarkerType, list[tuple[int, int]]] = {}
    if len(starts.get("IntroStart", [])) == 1 and len(starts.get("IntroEnd", [])) == 1:
        served[MarkerType.INTRO] = [(starts["IntroStart"][0], starts["IntroEnd"][0])]
    first = _first_credits(ours)
    credits_end = first.end_ms if first else None
    # credits_end is None only when ours holds no credits, and then compare_shown never reads this entry.
    credit_starts = starts.get("CreditsStart", [])
    credit_ends = starts.get("CreditsEnd", [])
    if credit_ends or native:
        if len(credit_starts) == len(credit_ends) == 1 and credit_ends[0] > credit_starts[0]:
            served[MarkerType.CREDITS] = [(credit_starts[0], credit_ends[0])]
        else:
            served[MarkerType.CREDITS] = []
    else:
        served[MarkerType.CREDITS] = [(start, cast(int, credits_end)) for start in credit_starts]
    return served


def _shows(rows: list[dict[str, Any]], markers: Sequence[Marker], mtype: MarkerType, *, native: bool = False) -> bool:
    """Whether the item's rows of ``mtype`` are exactly ``markers`` of that type (credits by start, or by both
    boundaries on a native server)."""
    mine = _as_shown(m for m in markers if m.type is mtype)
    return bool(mine) and compare_shown(mine, _served(rows, mine, native=native), others_alongside=False) is Shown.OURS


def _stale_ours(
    rows: list[dict[str, Any]], wanted: list[Marker], prior: Sequence[Marker], *, native: bool = False
) -> frozenset[MarkerType]:
    """The wanted types whose rows are still what this app left before (``prior``) instead of ``wanted``."""
    return frozenset(
        mtype
        for mtype in {m.type for m in wanted}
        if not _shows(rows, wanted, mtype, native=native) and _shows(rows, prior, mtype)
    )


def _kept_types(
    rows: list[dict[str, Any]],
    wanted: list[Marker],
    keep: bool,
    prior: Sequence[Marker] = (),
    *,
    native: bool = False,
) -> frozenset[MarkerType] | None:
    """The wanted types Emby shows its own rows of instead of ours, as the plugin leaves them without ``ReplaceOwn``.

    Rows that are what this app left before (``prior``) are ours, never Emby's. A type the user locked is never kept:
    a marker the user adjusted or locked wins over "Keep Emby's", so a locked type that still shows
    neither ours nor what we left is a write that didn't land.

    Returns:
        Those types (empty when every type shows ours); None when a type shows neither ours nor, under "Keep Emby's",
        rows of Emby's own.
    """
    locked = {m.type for m in wanted if m.locked}
    kept = set()
    for mtype in dict.fromkeys(m.type for m in wanted):
        if _shows(rows, wanted, mtype, native=native):
            continue
        if not keep or mtype in locked or not _has_rows(rows, mtype) or _shows(rows, list(prior), mtype):
            return None
        kept.add(mtype)
    return frozenset(kept)


def _embys_own_types(
    rows: list[dict[str, Any]], wanted: list[Marker], prior: list[Marker], *, native: bool = False
) -> frozenset[MarkerType]:
    """The wanted types whose rows on the item are Emby's own, which "Keep Emby's" would leave there.

    Rows that are what a write would show, or what this app left before (``prior``), are ours and take nothing off
    Emby. Intersected with the locked types this is what a lock overrides; the rest is what stays
    Emby's, and a ``ReplaceOwn`` POST must leave exactly those out.
    """
    return frozenset(
        m.type
        for m in wanted
        if _has_rows(rows, m.type)
        and not _shows(rows, wanted, m.type, native=native)
        and not _shows(rows, list(prior), m.type)
    )


def _stored_markers(state: dict[str, Any]) -> list[Marker]:
    """The markers the plugin stores; a legacy credits marker gets its start as end."""
    stored = []
    if state["intro_start_ticks"] is not None and state["intro_end_ticks"] is not None:
        stored.append(
            Marker(
                MarkerType.INTRO,
                state["intro_start_ticks"] // TICKS_PER_MS,
                state["intro_end_ticks"] // TICKS_PER_MS,
                (),
            )
        )
    if state["credits_start_ticks"] is not None:
        start = state["credits_start_ticks"] // TICKS_PER_MS
        end_ticks = state.get("credits_end_ticks")
        end = end_ticks // TICKS_PER_MS if end_ticks is not None else start
        stored.append(Marker(MarkerType.CREDITS, start, end, ()))
    return stored


def _replacing(state: dict[str, Any]) -> dict[str, Any]:
    """The set a write under way is replacing, in ``_stored_markers``'s shape (all None on a plugin without them)."""
    return {
        key: state.get(f"replacing_{key}")
        for key in ("intro_start_ticks", "intro_end_ticks", "credits_start_ticks", "credits_end_ticks")
    }


def without_plugin_rows(rows: list[dict[str, Any]], state: dict[str, Any]) -> list[dict[str, Any]]:
    """An item's chapter rows without the marker rows the Bridge plugin wrote (ours).

    The plugin writes a type's rows from what it stores, all of them or none (without ``ReplaceOwn`` it leaves a type
    that has Emby's own rows alone), so a type's rows are ours only when every row it writes for that type is there.
    The set a write still under way is replacing counts too: the plugin saves its store before the rows, so after an
    Emby crash in between the item can still show the earlier set (its ``Replacing*Ticks``, answered by plugin builds
    that have them).

    Args:
        rows: ``get_chapter_markers`` rows (``marker_type``, ``start_ms``).
        state: ``EmbyServer.get_emby_marker_state``'s answer for the item.

    Returns:
        ``rows`` in order, less the intro pair and the credits start equal to either set the plugin stores.
    """
    present = {(row["marker_type"], row["start_ms"]) for row in rows}
    ours: set[tuple[str, int]] = set()
    for marker in _stored_markers(state) + _stored_markers(_replacing(state)):
        if marker.type is MarkerType.INTRO:
            written = {("IntroStart", marker.start_ms), ("IntroEnd", marker.end_ms)}
        else:
            written = {("CreditsStart", marker.start_ms)}
            if marker.end_ms > marker.start_ms:
                written.add(("CreditsEnd", marker.end_ms))
        if written <= present:
            ours |= written
    return [row for row in rows if (row["marker_type"], row["start_ms"]) not in ours]


def _post_body(wanted: list[Marker], file_size: int | None, *, native: bool = False) -> dict[str, int | None]:
    intro = next((m for m in wanted if m.type is MarkerType.INTRO), None)
    credits = _first_credits(wanted)
    return {
        "intro_start_ticks": intro.start_ms * TICKS_PER_MS if intro else None,
        "intro_end_ticks": intro.end_ms * TICKS_PER_MS if intro else None,
        "credits_start_ticks": credits.start_ms * TICKS_PER_MS if credits else None,
        "file_size": file_size,
        **({"credits_end_ticks": credits.end_ms * TICKS_PER_MS if credits else None} if native else {}),
    }


class OwnVersion(Enum):
    """Whether an Emby item is a file's own version (``own_version``)."""

    YES = "yes"
    ANOTHER = "another"  # Emby lists the file as another version's item
    UNKNOWN = "unknown"  # the item has several versions and none of them is the file


def own_version(
    item_id: str, versions: list[tuple[str, str | None]], canonical_path: str, path_mappings: list[dict[str, Any]]
) -> tuple[OwnVersion, str | None]:
    """Whether ``item_id`` is this file's own version of an Emby item.

    Emby keeps each version of a video as its own item with its own chapters, and its path lookup can fall back to a
    search that returns another version's item. An item with one file is the item found for this path, even when the
    server's path mappings don't map its path back to it.

    Args:
        item_id: The item the file's path resolved to.
        versions: ``EmbyServer.get_chapters_and_versions``'s ``[(server-side path, version item id or None)]``.
        canonical_path: This file's local path.
        path_mappings: The server's path mappings (server-side path to local path).

    Returns:
        ``(OwnVersion.YES, None)``; ``(OwnVersion.ANOTHER, the version item Emby lists this file as)``; or
        ``(OwnVersion.UNKNOWN, None)`` when the item has several versions and none of them is this file.
    """
    this_file = [
        version for path, version in versions if canonical_path in (apply_path_mappings(path, path_mappings) or [path])
    ]
    if item_id in this_file:
        return OwnVersion.YES, None
    elsewhere = next((version for version in this_file if version), None)
    if elsewhere is not None:
        return OwnVersion.ANOTHER, elsewhere
    if len(versions) > 1:
        return OwnVersion.UNKNOWN, None
    return OwnVersion.YES, None


class EmbyMarkerPublisher(MarkerPublisher):
    """Pushes markers to the Emby Bridge plugin, which keeps them in Emby's chapter rows."""

    supported_types = frozenset(_ROW_TYPES)
    name = "emby_bridge"
    # The plugin stores before its chapters are read back, so a PublishError can follow a POST that changed its store.
    atomic_writes = False

    def __init__(
        self,
        server: EmbyServer,
        config: ServerConfig,
        settings: ServerMarkersSettings,
        *,
        settings_provider: Callable[[], ServerMarkersSettings] | None = None,
    ) -> None:
        """Create the publisher.

        Args:
            server: Live ``EmbyServer`` client.
            config: That server's ``ServerConfig``.
            settings: That server's ``ServerMarkersSettings``.
            settings_provider: The saved settings right now, read before each write for "When Emby has its own
                markers" (the pipeline compares the saved setting too); None uses ``settings``.
        """
        self._server = server
        self._config = config
        self._settings = settings
        self._settings_provider = settings_provider

    def _keeps_emby(self) -> bool:
        settings = self._settings_provider() if self._settings_provider is not None else self._settings
        return settings.on_emby_redetect == "keep_emby"

    def _native_credits(self, *, require_answer: bool = False) -> bool:
        info = self._server.get_bridge_info_cached()
        if require_answer and info is None:
            raise PublishError("Could not confirm the Emby Bridge marker format", state=Capability.UNREACHABLE)
        return isinstance(info, dict) and "credits_end" in (info.get("features") or [])

    def projection_note(self, markers: Iterable[Marker], *, duration_ms: int | None) -> str:
        """Say when Emby's credits skip goes past the end of our credits (see ``credits_note``)."""
        return credits_note(markers, duration_ms, native=self._native_credits())

    def capability(self) -> CapabilityReport:
        """Check the switch, the plugin (with the markers feature) and administrator access."""
        if not self._settings.enabled:
            return CapabilityReport(Capability.DISABLED, "Intro & Credits is off for this server")
        info = self._server.get_bridge_info()
        if info is None:
            return CapabilityReport(Capability.UNREACHABLE, "Can't reach this Emby server")
        if not info.get("installed"):
            return CapabilityReport(
                Capability.NEEDS_PLUGIN,
                "Install the Media Preview Bridge for Emby plugin",
                {"catalog_listed": self._server.bridge_catalog_listed()},
            )
        version = info.get("version")
        if MARKERS_FEATURE not in (info.get("features") or []):
            return CapabilityReport(
                Capability.PLUGIN_OUTDATED,
                f"Update Media Preview Bridge for Emby (installed {version or 'unknown'}) to get markers support",
                {"plugin_version": version},
            )
        access = self._server.get_bridge_markers_access()
        if access == "unauthorized":
            return CapabilityReport(Capability.MISCONFIGURED, CREDENTIALS_REJECTED)
        if access == "forbidden":
            return CapabilityReport(
                Capability.MISCONFIGURED,
                "Emby refused the Media Preview Bridge markers endpoint; this server's API key or user needs "
                "administrator rights",
            )
        if access != "ok":
            return CapabilityReport(
                Capability.UNREACHABLE, "Can't reach the Media Preview Bridge markers endpoint on this Emby server"
            )
        return CapabilityReport(
            Capability.READY,
            "Media Preview Bridge for Emby plugin",
            {
                "plugin_version": version,
                "can_show": ["intro", "credits"],
                "credits_end": "credits_end" in (info.get("features") or []),
            },
        )

    def write(
        self,
        item_id: str,
        markers: list[Marker],
        *,
        previous: list[Marker] | None,
        duration_ms: int | None,
        canonical_path: str,
        own_previous: list[Marker] | None = None,
        kept_types: frozenset[MarkerType] = frozenset(),
        limits: FileLimits | None = None,
    ) -> list[Marker]:
        """Replace the plugin's markers for the item and confirm Emby's chapters show them.

        The item must be this file's own version: Emby lists an item's other versions with it, each as its own item.
        The POST carries this file's size, which the plugin compares with the item's file. "Use ours" sends
        ``ReplaceOwn``, so ours replace Emby's own rows of a type. "Keep Emby's" doesn't: the plugin leaves a type that
        has Emby's rows alone (it still stores ours and shows them once Emby's rows are gone), and that type is reported
        in ``last_kept_types``. A type the user **locked** is sent with ``ReplaceOwn`` even under "Keep Emby's" and reported in ``last_replaced_own_types``. An empty set deletes the plugin's markers when
        something of ours may be there
        (``previous`` None or not empty, or a kept type). Nothing is sent when ``previous`` already is this set, the
        plugin holds exactly it for this very file, and Emby's chapters already show what a POST would leave there.

        ``own_previous`` is ignored: every Emby version is an item with its own chapters.
        ``limits`` is ignored: the plugin decides which of Emby's own rows stay ("Keep Emby's").

        Returns:
            The markers that are ours on the item now: ``project(markers)`` without kept types, or ``[]``.

        Raises:
            ItemNotFoundError: Emby doesn't know the item (yet), or it has several versions and none of them is this
                file.
            PublishError: The item is another version than this file, not written, or stored but not shown (then
                removed again, best effort).
        """
        self.last_write_changed = False
        self.last_replaced_own_types = frozenset()
        keep = self._keeps_emby()
        native = self._native_credits(require_answer=True)
        wanted = self.project(markers)
        # A marker the user adjusted or locked wins over "Keep Emby's", so a locked
        # type is never kept — not even one kept by an earlier run.
        locked = frozenset(m.type for m in wanted if m.locked)
        kept_before = (frozenset(kept_types) - locked) if keep else frozenset()
        self.last_kept_types = kept_before
        prior = self.project(previous) if previous is not None else []
        try:
            if not wanted:
                self.last_kept_types = frozenset()
                if previous is None or previous or kept_types:
                    self._check(self._server.delete_emby_markers(item_id), item_id)
                    self.last_write_changed = True
                return []
            item = self._server.get_chapters_and_versions(item_id)
            if item is None:
                raise PublishError("Couldn't read this Emby item; markers not written")
            rows, versions = item
            self._confirm_version(item_id, versions, canonical_path)
            replaced_own = (_embys_own_types(rows, wanted, prior, native=native) & locked) if keep else frozenset()
            body = _post_body(wanted, _file_size(canonical_path), native=native)
            ours_before = [m for m in wanted if m.type not in kept_before]
            if previous is not None and _times(prior) == _times(ours_before):
                kept = self._kept_if_nothing_to_send(item_id, rows, wanted, body, keep)
                if kept is not None:
                    self.last_kept_types = kept
                    return [m for m in wanted if m.type not in kept]
        except requests.RequestException as exc:
            raise PublishError(
                f"Can't reach Emby ({type(exc).__name__}); markers not written", state=Capability.UNREACHABLE
            ) from exc
        # ReplaceOwn is per POST, not per type, so the whole set carries it only when every type in it is the user's
        # own; otherwise the locked types are replaced by the second POST below and the kept ones stay Emby's.
        replace_all = not keep or locked == {m.type for m in wanted}
        answer = self._post(item_id, body, replace_own=replace_all)
        # Only a POST that put rows of ours on the item, or took earlier ones off, changed what Emby shows.
        self.last_write_changed = (answer.get("Stored") or 0) > 0 or bool(previous)
        rows = self._chapters_after_post(item_id)
        stale = _stale_ours(rows, wanted, prior, native=native) if keep else frozenset()
        if stale:
            # The plugin no longer knows those rows are ours (its store was lost), so without ReplaceOwn it kept them as
            # Emby's.
            logger.info("Emby {}: item {} still shows markers this app wrote earlier; replacing them",
                        self._config.name, item_id)  # fmt: skip
        force = stale | (frozenset() if replace_all else replaced_own)
        if force:
            # ReplaceOwn is per POST, so this one carries every wanted type EXCEPT the ones that stay Emby's own. A
            # POST carrying only ``force`` would take our other types' rows off the item (the plugin removes the rows
            # of the set it stored) until the POST after it put them back — and a failure in between would leave the
            # item short a marker it already showed. This way the item is complete after it, and the POST below only
            # puts the whole set back in the plugin's store.
            stays_embys = _embys_own_types(rows, wanted, prior, native=native) - locked
            self._post(
                item_id,
                _post_body([m for m in wanted if m.type not in stays_embys], body["file_size"], native=native),
                replace_own=True,
            )
            self._post(item_id, body, replace_own=False)
            self.last_write_changed = True
            rows = self._chapters_after_post(item_id)
        if replaced_own:
            logger.info(
                "Emby {}: item {} showed Emby's own {}; this server keeps Emby's, but they were locked or this file "
                "is set to use this app's markers, so they were replaced",
                self._config.name,
                item_id,
                " and ".join(t.value for t in MarkerType if t in replaced_own),
            )
        self.last_replaced_own_types = replaced_own
        kept = _kept_types(rows, wanted, keep, prior, native=native)
        if kept is None:
            self._remove_unconfirmed(item_id)
            raise PublishError("Emby stored the markers but its chapters don't show them; check the Emby log")
        newly_kept = kept - kept_before
        if newly_kept:
            # The file's "Sent to" job log line says so.
            logger.debug(
                "Emby {}: item {} shows Emby's own {} instead of this app's; keeping them (Keep Emby's)",
                self._config.name,
                item_id,
                " and ".join(t.value for t in MarkerType if t in newly_kept),
            )
        self.last_kept_types = kept
        ours = [m for m in wanted if m.type not in kept]
        # The file's "Sent to" job log line says so.
        logger.debug("Emby {}: item {} now shows {} marker(s) of ours", self._config.name, item_id, len(ours))
        return ours

    def item_missing(self, item_id: str) -> bool | None:
        """Whether the server answers that it has no such item (``MediaServer.item_missing``: 404 or no match).

        Args:
            item_id: The server's item id.

        Returns:
            True when it doesn't exist, False when it does, None when the server couldn't be asked.
        """
        return self._server.item_missing(item_id)

    def shows(
        self,
        item_id: str,
        ours: list[Marker],
        *,
        kept_types: frozenset[MarkerType] = frozenset(),
        item_files: tuple[str, ...] | None = None,
    ) -> Shown | None:
        """Read the item's chapter markers.

        Args:
            item_id: Emby item id.
            ours: What this app last left on the item.
            kept_types: Types kept as Emby's own; one with no rows left, or whose rows are the markers the plugin
                stores for it (ours, written back after a refresh deleted Emby's), is MISSING: the job records it again.
            item_files: Ignored: each version is published on its own (see ``write``).

        Returns:
            How Emby's markers compare with ``ours`` (both boundaries when supported); GONE when Emby has no such item; None
            when they couldn't be read.
        """
        try:
            rows = self._server.get_chapter_markers(item_id, raise_no_answer=True)
        except (requests.ConnectionError, requests.Timeout) as exc:
            # No answer at all: asking whether the item exists would wait just as long (a hung Emby, 20 items in a row).
            logger.debug("Emby {}: couldn't read item {} back: {}", self._config.name, item_id, type(exc).__name__)
            return None
        if rows is None:
            # One more request only when the read got an error answer: a deleted item is drift to fix, not a read to
            # warn about.
            return Shown.GONE if self.item_missing(item_id) is True else None
        if any(not _has_rows(rows, mtype) for mtype in kept_types):
            return Shown.MISSING
        if kept_types:
            # A refresh that deleted Emby's own rows lets the plugin write back ours for a kept type (it stores them).
            state = self._server.get_emby_marker_state(item_id)
            if state is None:
                return None
            if any(_shows(rows, _stored_markers(state), mtype) for mtype in kept_types):
                return Shown.MISSING
        return compare_shown(
            _as_shown(self.project(ours)), _served(rows, ours, native=self._native_credits()), others_alongside=False
        )

    def _post(self, item_id: str, body: dict[str, int | None], *, replace_own: bool) -> dict[str, Any]:
        """POST ``body``; raises on an error answer, and (after removing it again) on a Stale one."""
        try:
            answer = self._check(self._server.put_emby_markers(item_id, **body, replace_own=replace_own), item_id)
        except requests.RequestException as exc:
            raise PublishError(
                f"Can't reach Emby ({type(exc).__name__}); markers not written", state=Capability.UNREACHABLE
            ) from exc
        if answer.get("Stale"):
            self._remove_unconfirmed(item_id)
            raise PublishError(
                "Emby sees a different file size for this item than the analyzed file; markers not shown"
            )
        return answer

    def _chapters_after_post(self, item_id: str) -> list[dict[str, Any]]:
        rows = self._server.get_chapter_markers(item_id)
        if rows is None:
            self._remove_unconfirmed(item_id)
            raise PublishError("Stored on Emby but couldn't confirm it is shown", state=Capability.UNREACHABLE)
        return rows

    def _kept_if_nothing_to_send(
        self, item_id: str, rows: list[dict[str, Any]], wanted: list[Marker], body: dict[str, int | None], keep: bool
    ) -> frozenset[MarkerType] | None:
        """The kept types when a POST of ``body`` would change nothing; None when it would (or that can't be told).

        Nothing changes when the plugin stores exactly ``body`` for the file on disk now and every type of the item's
        chapter ``rows`` already shows ours or, under "Keep Emby's", Emby's own rows.
        """
        if body["file_size"] is None:
            return None
        state = self._server.get_emby_marker_state(item_id)
        if state is None or state["stale"] or any(state.get(key) != value for key, value in body.items()):
            return None
        return _kept_types(rows, wanted, keep, native="credits_end_ticks" in body)

    def _confirm_version(self, item_id: str, versions: list[tuple[str, str | None]], canonical_path: str) -> None:
        """Make sure ``item_id`` is this file's own version of the Emby item (``own_version``).

        Raises:
            PublishError: Emby lists this file as another version's item.
            ItemNotFoundError: The item has several versions and none of them is this file.
        """
        state, elsewhere = own_version(item_id, versions, canonical_path, list(self._config.path_mappings or []))
        if state is OwnVersion.ANOTHER:
            raise PublishError(
                f"This file is Emby item {elsewhere}, another version of item {item_id}; markers not written"
            )
        if state is OwnVersion.UNKNOWN:
            raise ItemNotFoundError(
                "Emby doesn't show which of this item's versions is this file yet; if the file is already in Emby's "
                "library, check this server's path mappings"
            )

    def _remove_unconfirmed(self, item_id: str) -> None:
        try:
            resp = self._server.delete_emby_markers(item_id)
        except requests.RequestException as exc:
            logger.warning(
                "Emby {}: couldn't remove unconfirmed markers for item {} ({})",
                self._config.name,
                item_id,
                type(exc).__name__,
            )
            return
        if resp.status_code != 200:
            logger.warning(
                "Emby {}: couldn't remove unconfirmed markers for item {} (HTTP {})",
                self._config.name,
                item_id,
                resp.status_code,
            )

    @staticmethod
    def _check(resp: requests.Response, item_id: str) -> dict[str, Any]:
        """The plugin's ``MarkersResponse``; raises for anything but a 200 that stored or removed the markers."""
        try:
            body: Any = resp.json()
        except ValueError:
            body = None
        body = body if isinstance(body, dict) else None
        error = body.get("Error") if body is not None else None
        if resp.status_code == 200:
            if body is None:
                raise PublishError("Media Preview Bridge for Emby returned an unreadable answer")
            if body.get("Found") is False:
                raise ItemNotFoundError(f"Emby doesn't know item {item_id} (yet)")
            if error:
                raise PublishError(f"Media Preview Bridge for Emby refused the markers: {error}")
            return body
        if resp.status_code == 404:
            raise PublishError(
                "Media Preview Bridge for Emby isn't installed or has no markers endpoint",
                state=Capability.NEEDS_PLUGIN,
            )
        if resp.status_code == 401:
            raise PublishError("Emby rejected this server's credentials (HTTP 401); reconnect it")
        if resp.status_code == 403:
            raise PublishError(
                "Emby refused the markers write (HTTP 403); the server's API key or user needs administrator rights"
            )
        if resp.status_code in (502, 503, 504):
            raise PublishError(
                f"Emby is unavailable (HTTP {resp.status_code}); markers not written", state=Capability.UNREACHABLE
            )
        detail = f": {error}" if isinstance(error, str) and error else ""
        raise PublishError(f"Media Preview Bridge for Emby returned HTTP {resp.status_code}{detail}")
