"""What one Plex item's read or write carries, and the rules that decide which markers it should end with."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from enum import Enum
from typing import NamedTuple

from ..marker_types import Candidate, FileLimits, Marker, MarkerType, Source, fit_markers_to_end, unusable_server_marker
from ..media.media_length import is_cut_short
from ..plex_versions import is_optimized_copy
from .codec import PART_KEY, TYPE_TEXT, TaggingRow, decode_extra_data, rows_served, served_of
from .errors import PublishError


class Shown(str, Enum):
    """What a server item shows of the markers this app last left there (``MarkerPublisher.shows``)."""

    OURS = "ours"
    MISSING = "missing"  # some of ours are gone and nothing else of that type took their place
    REPLACED = "replaced"  # the server shows another marker of one of our types instead (its own detection)
    # The item's versions aren't the ones our last write computed the marker set for (Plex: one marker set for every
    # version, and a version added or removed since may change which version's decision the item shows).
    VERSIONS_CHANGED = "versions_changed"
    GONE = "gone"  # the server no longer has the item (deleted, or its file moved to a new item)


def compare_shown(
    ours: Iterable[Marker], served: Mapping[MarkerType, list[tuple[int, int]]], *, others_alongside: bool
) -> Shown:
    """Classify what a server shows for the types of ``ours``.

    Args:
        ours: What this app last left on the item.
        served: Per type, ``(start_ms, end_ms)`` of every marker the server shows, in the form ``write`` returns.
        others_alongside: Whether another provider's marker of a type is shown next to ours without replacing them
            (Jellyfin serves every provider's segments); on Plex any other row of the type is one ours gave way to.

    Returns:
        OURS when every type shows ours; REPLACED when another marker of a type stands where ours was missing (or, on
        Plex, next to ours); otherwise MISSING.
    """
    mine_by_type: dict[MarkerType, Counter] = {}
    for marker in ours:
        mine_by_type.setdefault(marker.type, Counter())[(marker.start_ms, marker.end_ms)] += 1
    missing = False
    for mtype, mine in mine_by_type.items():
        shown = Counter(served.get(mtype, []))
        lacking, extra = mine - shown, shown - mine
        if not lacking and (others_alongside or not extra):
            continue
        if extra:
            return Shown.REPLACED
        missing = True
    return Shown.MISSING if missing else Shown.OURS


class Part(NamedTuple):
    id: int
    media_item_id: int
    file: str
    extra_data: str | None
    proxy_type: int | None
    # When the part last changed, in seconds since the epoch: the file's mtime (Plex leaves ``created_at`` empty).
    updated_at: int | None = None
    # How long Plex measured the part's file to be, in ms (``media_items.duration``); None or 0 when it has no length.
    duration_ms: int | None = None
    # The size of the file Plex measured, in bytes (``media_parts.size``); None or 0 when unknown.
    size: int | None = None


def fit_to_server_length(
    wanted: list[Marker],
    parts: list[Part],
    calling_part_ids: frozenset[int],
    file_duration_ms: int | None,
    file_size: int | None,
) -> list[Marker]:
    """The markers Plex can show for an item whose file it measured much shorter than the length the file states (a
    cut-short download): credits past Plex's end are left out, and those running past it end there. Plex's end is the
    longest length among the parts being published, and only where that part's size is the file's size now (Plex's
    length of a file since replaced is stale). Nothing changes when Plex has no length, can't say which file it
    measured, or agrees.
    """
    if not file_size:
        return wanted
    server_ms = max((p.duration_ms or 0 for p in parts if p.id in calling_part_ids and p.size == file_size), default=0)
    if not server_ms or not is_cut_short(server_ms / 1000.0, (file_duration_ms or 0) / 1000.0):
        return wanted
    fitted = fit_markers_to_end([m for m in wanted if m.type is MarkerType.CREDITS], server_ms)
    return [m for m in wanted if m.type is not MarkerType.CREDITS] + fitted


def same_extra_data(a: str | None, b: str | None) -> bool:
    """Same keys and values, ignoring the derived ``url`` field (no rewrite for a byte difference)."""
    if a == b:
        return True
    try:
        da, db = decode_extra_data(a)[0], decode_extra_data(b)[0]
    except PublishError:
        return False
    return {k: v for k, v in da.items() if k != "url"} == {k: v for k, v in db.items() if k != "url"}


def files_of_versions(parts: list[Part]) -> tuple[str, ...]:
    """The item's versions as sorted part files, without Plex's optimized copies (they take no part in agreement)."""
    return tuple(sorted(p.file for p in parts if not is_optimized_copy(p.proxy_type, p.file)))


def same_files_listed(a: list[Part], b: list[Part]) -> bool:
    """The same parts, files and versions (extra_data, the time a part changed, and the length and size Plex measured
    aside: an app older than this code sends none of them)."""

    def blanked(parts: list[Part]) -> list[Part]:
        return [p._replace(extra_data=None, updated_at=None, duration_ms=None, size=None) for p in parts]

    return blanked(a) == blanked(b)


class Plan(NamedTuple):
    """What one write changes; empty lists mean nothing to do."""

    replaced_texts: list[str]
    inserts: list[tuple[int, str, int, int, str]]  # (index, text, time_offset, end_time_offset, extra_data)
    reindex: list[tuple[int, int]]  # (index, taggings id)
    part_updates: list[tuple[str, int]]  # (extra_data, media_parts id)
    ours: list[Marker]  # the desired markers the item shows as ours after the write (kept types left out)
    kept_types: frozenset[MarkerType]  # types whose rows are Plex's own and stay untouched
    replaced_own: frozenset[MarkerType]  # locked types whose Plex rows this write replaces under "Keep Plex's"
    # Types "Keep Plex's" would have kept but whose Plex rows were made for an earlier file, so ours replace them
    replaced_stale: frozenset[MarkerType] = frozenset()
    deleted_ids: tuple[
        int, ...
    ] = ()  # taggings rows removed one by one (``remove_own_rows``), the rest of their text stays

    @property
    def is_noop(self) -> bool:
        return not (self.replaced_texts or self.deleted_ids or self.reindex or self.part_updates)


def nothing_to_write(plan: Plan) -> bool:
    # With nothing of ours to show, other rows (Plex's own) are only renumbered around rows we actually remove.
    return plan.is_noop or not (plan.ours or plan.replaced_texts or plan.part_updates)


def refresh_final_types(
    parts: list[Part], wanted: list[Marker], duration_ms: int | None, keep_plex: bool
) -> frozenset[MarkerType]:
    """The types whose rows and ``pv:`` key are rewritten when they serve the wanted times with a stale ``final`` flag.

    The flag says whether credits run to the end of the file, and Plex's docs say some apps open their post-play screen
    at the final credits, so a flag left from a version since deleted is put right. Only on an item with one version:
    with several, each version's runtime can give another flag for the same times, and rewriting would flip it back
    on the other version's next run. Only with the file's duration known. Under "Keep Plex's" only for a type the user
    locked: rows serving the wanted times can be Plex's own even when our record lists those times (a write that
    changed nothing still records them), and those rows are never touched — but a locked type's rows are ours whatever
    the setting says. Under "Use ours", Plex's rows with identical times get our flag.
    """
    if not duration_ms or duration_ms <= 0 or len(files_of_versions(parts)) != 1:
        return frozenset()
    return frozenset(m.type for m in wanted if m.locked or not keep_plex)


def types_to_keep(
    rows: list[TaggingRow],
    wanted: list[Marker],
    prior: list[Marker],
    own_prior: list[Marker],
    kept_before: frozenset[MarkerType],
    keep_plex: bool,
    *,
    limits: FileLimits | None = None,
    stale: frozenset[MarkerType] = frozenset(),
) -> frozenset[MarkerType]:
    """The types whose rows on the item are Plex's own and must stay ("Keep Plex's", ``on_plex_redetect``).

    A type this write would show becomes kept when Plex has rows of it that aren't provably ours: not what we'd write,
    not what we left there (``prior``), not what the calling file left on its item before a merge (``own_prior``).
    That covers Plex's own detection replacing ours, filling a type we removed, and markers already on an item we have
    no record of (a first publish, a reset markers.db, a re-added server): those can't be told from Plex's. Rows that
    already show what we'd write are treated as ours. A kept type stays kept, whatever gets written for the item,
    until Plex has no rows of it left or the server is set to restore ours.

    Never kept: a type whose every row besides ours can't be right for this file (``unusable_server_marker`` against
    ``limits``, e.g. credits that start after the file ends). Plex hasn't really processed this file for it, so ours
    is written. One of Plex's rows that can be right keeps the type, rows and all. Without ``limits`` (an older app
    talking to this node) nothing is checked.

    Not kept either: a type ``stale`` names (its rows were made for an earlier file at this path,
    ``types_not_made_for_file``) when this write has an answer of ours for it. Without one, Plex's rows stay: close
    is better than nothing.

    Locks are not read here: this answers only what the **setting** would keep. ``_plan`` takes the types the user
    locked back out of the answer, since a locked marker wins over "Keep Plex's", and reports them
    as replaced instead.
    """
    if not keep_plex:
        return frozenset()
    kept = set()
    for mtype in TYPE_TEXT:
        current = rows_served(rows, mtype)
        if not current:
            continue
        would_show = served_of(wanted, mtype)
        provably_ours = (would_show, served_of(prior, mtype), served_of(own_prior, mtype))
        if limits is not None and _plex_rows_cant_be_right(mtype, current, provably_ours, limits):
            continue
        if mtype in stale and would_show:
            continue
        if mtype in kept_before or (would_show and current not in provably_ours):
            kept.add(mtype)
    return frozenset(kept)


def borrowed_markers(
    plex_markers: list[Marker], rows: list[TaggingRow], prior: list[Marker], kept: frozenset[MarkerType]
) -> list[Marker]:
    """The Plex markers (of items keeping them) an item should show: its type has no rows, or only ones we left.

    An item keeping the type itself (``kept``), or with a row of its own (Plex's), is left alone; rows we left are
    included so the next run rewrites nothing, follows a changed Plex marker, and removes the copy once the item's Plex
    marker is gone.
    """
    borrowed: list[Marker] = []
    for mtype in {m.type for m in plex_markers} - kept:
        current = rows_served(rows, mtype)
        if not current or current == served_of(prior, mtype):
            borrowed.extend(m for m in plex_markers if m.type is mtype)
    return borrowed


def _plex_rows_cant_be_right(
    mtype: MarkerType,
    current: list[tuple[int, int]],
    provably_ours: tuple[list[tuple[int, int]], ...],
    limits: FileLimits,
) -> bool:
    """Whether the item has rows of a type besides ours, and every one of them can't be right for the file."""
    ours = {times for served in provably_ours for times in served}
    plex_rows = [times for times in current if times not in ours]
    return bool(plex_rows) and all(
        unusable_server_marker(Candidate(mtype, start, end, Source.SERVER_MARKERS), limits) for start, end in plex_rows
    )


# A row tagged within this long before its file last changed can't be told from one tagged for the file: the rule was
# validated with a clear minute between the two.
STALE_MARGIN_S = 60


def _epoch(value: object) -> int | None:
    """A Plex timestamp column (seconds since the epoch); None when empty, not a number, or not after 1970."""
    try:
        seconds = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def types_not_made_for_file(rows: list[TaggingRow], parts: list[Part]) -> frozenset[MarkerType]:
    """The types whose marker rows were made for an earlier file at this path (stale).

    Plex's markers belong to the metadata item, so they outlive a file replacement (a show's markers detected against
    old Blu-ray files stayed after Sonarr replaced them with 25 fps files, leaving intros 9-17 s late and credits past
    the end). A type counts only when both hold — the rule validated against Sonarr's imports, with no false positive
    among 5,493 re-detected files:

    * no live part carries Plex's own detection record of the rows (its ``pv:intros`` / ``pv:credits`` holding
      those times), which Plex writes with them when it analyses the file it has now;
    * every row was tagged more than :data:`STALE_MARGIN_S` before every live part last changed
      (``media_parts.updated_at``, the file's mtime).

    Anything that can't be read counts as made for the file.
    """
    changed = [_epoch(p.updated_at) for p in parts]
    if not changed or any(t is None for t in changed):
        return frozenset()
    file_changed = min(t for t in changed if t is not None)
    stale = set()
    for mtype, text in TYPE_TEXT.items():
        of_type = [r for r in rows if r.text == text]
        tagged = [_epoch(r.created_at) for r in of_type]
        if not of_type or any(t is None for t in tagged):
            continue
        if max(t for t in tagged if t is not None) + STALE_MARGIN_S >= file_changed:
            continue
        if _a_part_records(mtype, of_type, parts) is False:
            stale.add(mtype)
    return frozenset(stale)


def _a_part_records(mtype: MarkerType, rows: list[TaggingRow], parts: list[Part]) -> bool | None:
    """Whether a live part's ``pv:`` key holds these rows' times; None when a part's key can't be read.

    Compared as stored (``time_offset``/``end_time_offset`` against ``startTimeOffset``/``endTimeOffset``), which Plex
    writes alike, so a ``final`` flag that differs between the row and the entry doesn't hide the record.
    """
    times = {(r.time_offset, r.end_time_offset) for r in rows}
    for part in parts:
        try:
            value = decode_extra_data(part.extra_data)[0].get(PART_KEY[mtype])
        except PublishError:
            return None
        if value is None:
            continue
        try:
            entries = json.loads(value)["MediaPartMarkersArray"]["MediaPartMarker"]
            recorded = {(int(e["startTimeOffset"]), int(e["endTimeOffset"])) for e in entries}
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        if times <= recorded:
            return True
    return False


class ItemRead(NamedTuple):
    """One item as Plex's database has it right now."""

    exists: bool  # the database knows this rating key at all
    parts: list[Part]  # its live files (deleted parts and items in Plex's trash left out)
    stale_types: frozenset[MarkerType]  # made for an earlier file at this path (``types_not_made_for_file``)
    siblings: tuple[int, ...]  # the other items holding exactly its files (``LocalPlexDb._sibling_items``)


class SiblingState(NamedTuple):
    """What this app last left on an item sharing the written item's files (its own markers.db item record)."""

    rating_key: int
    prior: list[Marker]
    kept_types: frozenset[MarkerType]


class SiblingResult(NamedTuple):
    """What one write left on an item sharing the written item's files."""

    rating_key: int
    changed: bool
    ours: list[Marker]
    kept_types: frozenset[MarkerType]


class ItemRecord(NamedTuple):
    """markers.db's record of a Plex item this app last wrote (``item_publish_state``), as a publisher reads it."""

    markers: list[Marker]
    kept_types: frozenset[MarkerType]
    item_files: tuple[str, ...] | None


class WriteRequest(NamedTuple):
    """One item's write: everything the decision half worked out, and the parts it worked it out for."""

    rating_key: int
    parts: list[Part]  # the item's parts when ``wanted`` was decided; a different set now stops the write
    wanted: list[Marker]  # the markers the item should show, this server's types only
    prior: list[Marker]  # what this app last left on the item
    duration_ms: int | None
    own_prior: list[Marker]  # what the calling file left on the item it belonged to before a merge or split
    calling_part_ids: tuple[int, ...]  # the parts that are the calling file
    kept_types: frozenset[MarkerType]  # types the last write kept as Plex's own
    keep_plex: bool  # "Keep Plex's" is on for this server
    limits: FileLimits | None = None  # the file's limits a kept Plex marker must fit (None: not checked)
    # The records of the items sharing its files this app has (``LocalPlexDb._plans`` says how one without is written)
    siblings: tuple[SiblingState, ...] = ()


class PlannedItem(NamedTuple):
    """One item a write plans: the written item, or another one holding its files."""

    rating_key: int
    parts: list[Part]
    prior: list[Marker]  # what this app last left on it
    calling_part_ids: frozenset[int]  # its parts that are the calling file
    kept_before: frozenset[MarkerType]  # types the last write kept as Plex's own on it


class RemoveOwnRequest(NamedTuple):
    """Remove Plex's own rows of some types from one item (``PlexDatabase.remove_own_rows``)."""

    rating_key: int
    parts: list[Part]  # the item's parts when the caller read it; a different set now stops the removal
    types: frozenset[MarkerType]  # the types to remove Plex's own rows of
    prior: list[Marker] | None  # what this app last left: rows serving these times are ours and stay; None = no record


class WriteResult(NamedTuple):
    """What one write did (see ``MarkerPublisher.write`` for the fields' meaning)."""

    changed: bool
    ours: list[Marker]
    kept_types: frozenset[MarkerType]
    replaced_own: frozenset[MarkerType]
    replaced_stale: frozenset[MarkerType] = frozenset()
    siblings: tuple[SiblingResult, ...] = ()  # every item sharing its files that was planned


class ShownAsk(NamedTuple):
    """One item of a read-back: ``ours`` is already projected to the types this publisher writes."""

    rating_key: int
    ours: list[Marker]
    kept_types: frozenset[MarkerType]
    item_files: tuple[str, ...] | None


class ShownAnswer(NamedTuple):
    """What one item shows, and its version files as Plex stores them (optimized copies left out)."""

    shown: Shown | None
    version_files: tuple[str, ...]
    siblings: tuple[int, ...] = ()  # the items holding exactly its files


class ShownBatch(NamedTuple):
    """A read-back's answers in the order they were asked.

    Fewer answers than items and ``unreadable`` means the database itself stopped being readable and every item left
    is unread; fewer without it means the call was cancelled.
    """

    answers: list[ShownAnswer]
    unreadable: bool
