"""Publisher contract."""

from __future__ import annotations

import contextlib
import threading
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING

from loguru import logger

from ...utils import log_swallowed
from ..models import Marker, MarkerType

if TYPE_CHECKING:
    from ..decide import FileLimits

# Why nothing is read or sent while the server's switch is off: the job row, the readiness card, the Inspector and the
# publishers' capability all say this.
SERVER_MARKERS_OFF = "Intro & Credits is off for this server"
# Versions of one item that decided a type within this of each other show one marker set.
VERSION_AGREEMENT_MS = 2_000


class Capability(str, Enum):
    """Whether a server can receive markers right now, and if not, why."""

    READY = "ready"
    DISABLED = "disabled"
    NEEDS_CONFIRMATION = "needs_confirmation"
    NEEDS_PLUGIN = "needs_plugin"
    PLUGIN_OUTDATED = "plugin_outdated"
    NEEDS_PASS = "needs_pass"
    NEEDS_LOCAL_DB = "needs_local_db"
    # A Plex server whose database is on another machine and whose Plex database node can't be used right now: it
    # doesn't answer, it refuses this app's key, or it speaks another version of the protocol. The database itself
    # is fine — ``details["agent"]`` says which of the three it is (``plex_remote``).
    AGENT_UNAVAILABLE = "agent_unavailable"
    NEEDS_PLEX_DETECTION_ONCE = "needs_plex_detection_once"
    UNSUPPORTED_SCHEMA = "unsupported_schema"
    UNREACHABLE = "unreachable"
    MISCONFIGURED = "misconfigured"


@dataclass(frozen=True)
class CapabilityReport:
    """Capability plus a user-facing message and details for the Edit dialog status block."""

    state: Capability
    message: str
    details: dict = field(default_factory=dict)

    @property
    def ready(self) -> bool:
        """Whether writes may be attempted."""
        return self.state is Capability.READY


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


def versions_agree(mine: list[Marker], theirs: list[Marker]) -> bool:
    """Whether two marker lists of one type match pairwise (in start order) within ``VERSION_AGREEMENT_MS``."""
    if len(mine) != len(theirs):
        return False
    pairs = zip(sorted(mine, key=lambda m: m.start_ms), sorted(theirs, key=lambda m: m.start_ms), strict=True)
    return all(
        abs(a.start_ms - b.start_ms) <= VERSION_AGREEMENT_MS and abs(a.end_ms - b.end_ms) <= VERSION_AGREEMENT_MS
        for a, b in pairs
    )


def same_times(mine: list[Marker], theirs: list[Marker]) -> bool:
    """Whether two marker lists of one type hold exactly the same times (in start order).

    :func:`versions_agree` asks whether two versions mean the same answer; this asks whether a list *is* another
    list. It is what decides whether what the item already shows belongs to a version the user locked.
    """
    if len(mine) != len(theirs):
        return False
    key = lambda m: (m.start_ms, m.end_ms)  # noqa: E731 -- a two-line sort key, not worth a def
    return all(
        a.start_ms == b.start_ms and a.end_ms == b.end_ms
        for a, b in zip(sorted(mine, key=key), sorted(theirs, key=key), strict=True)
    )


# Plex's order for the versions of one item: ``(media_items.id, media_parts.id)``.
VersionKey = tuple[int, int]


def agreed_across_versions(
    markers: Iterable[Marker],
    key: VersionKey,
    others: Iterable[tuple[VersionKey, Mapping[MarkerType, tuple[Marker, ...]] | None]],
    prior: Iterable[Marker],
    types: Iterable[MarkerType],
) -> list[Marker]:
    """The markers one Plex item shows for all its versions: per type, the first version holding it decides.

    Each type is judged on its own over the versions that have a decided marker of it: a version never decided, or
    decided without the type, takes no part, so nothing waits on it (its own run publishes the item again under this
    same rule). The item shows the times of the first of those versions in Plex's order (``key``), except that a
    version whose marker of the type the user locked comes first whatever its order: the user's own times beat a
    detector's. Every version computes the same winner from the same decisions, so runs settle instead of rewriting
    each other. With no version holding the type, the type is off the item.

    What this app already left on the item (``prior``) stays when it agrees with the winner within
    ``VERSION_AGREEMENT_MS`` and another version holds the type too: versions whose readings differ slightly don't
    rewrite each other's markers on every run. A lone holder shows exactly what it decided (observed: one-version
    items kept intros ending at 113.0 s after the decision moved to 110.5-112.4 s). **A locked winner is the
    exception** -- its own times are written however close they are to what the item shows, because the whole
    difference an editor nudge makes is smaller than ``VERSION_AGREEMENT_MS``, so keeping ``prior`` would silently
    discard the edit; once the item shows exactly those times, they stay.

    Whichever times win, each returned marker carries the calling file's ``locked`` flag for its type -- only that
    file's, never a sibling version's: a lock belongs to the file the user edited, and whether the type is the user's
    own decides whether the server may keep its own markers of it.

    Args:
        markers: The calling file's decided markers.
        key: The calling file's place in Plex's order.
        others: Each other version's place and decided markers (every span) by type; None for a version never
            decided.
        prior: What this app last left on the item.
        types: The types the server shows.

    Returns:
        The item's markers (unsorted).
    """
    markers, prior = list(markers), list(prior)
    decided = [(key, markers)] + [(k, [m for spans in d.values() for m in spans]) for k, d in others if d is not None]
    shown: list[Marker] = []
    for mtype in types:
        holders = [(k, [m for m in ms if m.type is mtype]) for k, ms in decided]
        holders = [(k, ms) for k, ms in holders if ms]
        if not holders:
            continue
        holders.sort(key=lambda h: (not any(m.locked for m in h[1]), h[0]))
        chosen = holders[0][1]
        kept = [m for m in prior if m.type is mtype]
        caller_locked = any(m.locked for m in markers if m.type is mtype)
        # Not ``versions_agree`` for a locked winner: the question is whether the item already shows the user's own
        # times, not something close enough -- the detector's times from before the lock is exactly where it must win.
        settled = same_times(kept, chosen) if any(m.locked for m in chosen) else versions_agree(kept, chosen)
        if len(holders) > 1 and kept and settled:
            shown.extend(replace(m, locked=caller_locked) for m in kept)
        else:
            shown.extend(replace(m, locked=caller_locked) for m in chosen)
    return shown


# One item for ``MarkerPublisher.shows_many``: item id, what this app last left there, the types kept as the server's
# own, and the item's version files recorded at the last write (None: not recorded).
ReadBackItem = tuple[str, list[Marker], frozenset[MarkerType], tuple[str, ...] | None]
# Failed reads in a row after which ``MarkerPublisher.shows_many`` stops reading a server for the call.
UNREADABLE_IN_A_ROW = 20


def stopped_unreadable(items: list[ReadBackItem], answers: dict[str, Shown | None]) -> bool:
    """Whether a ``shows_many`` call stopped early because the server's reads kept failing (not for a cancel).

    Args:
        items: The items asked about.
        answers: What the call returned, in the order the items were read.

    Returns:
        True when items were left unread right after ``UNREADABLE_IN_A_ROW`` failed reads.
    """
    if len(answers) >= len({item_id for item_id, *_ in items}) or len(answers) < UNREADABLE_IN_A_ROW:
        return False
    return all(shown is None for shown in list(answers.values())[-UNREADABLE_IN_A_ROW:])


@dataclass(frozen=True)
class PublishResult:
    """What one successful ``MarkerPublisher.write`` did. A server that lacks a field leaves its default."""

    # The markers that are ours on the server item now, sorted by start (empty when none are). A server with one marker
    # set per item (Plex) can return fewer types than it was sent: those its other versions haven't decided the same
    # way, or kept as its own.
    ours: list[Marker] = field(default_factory=list)
    # Whether the write changed what the server shows.
    changed: bool = False
    # The types whose markers on the item are the server's own and stay there untouched ("Keep Plex's", "Keep Emby's").
    # The caller records them and passes them back as ``kept_types``.
    kept_types: frozenset[MarkerType] = frozenset()
    # The types whose markers on the item were the server's own and were replaced anyway because the user locked them,
    # although the server is set to keep its own. The caller says so in the server's row.
    replaced_own: frozenset[MarkerType] = frozenset()
    # The types whose server's own markers were made for an earlier file at the item's path and were replaced by ours
    # although the server keeps its own (Plex). The caller says so in the row.
    replaced_stale: frozenset[MarkerType] = frozenset()
    # The item's version files the marker set was computed for, recorded and passed back to ``shows``. None when the
    # item wasn't read, or where items have no shared versions (Jellyfin, Emby).
    item_files: tuple[str, ...] | None = None
    # Per other item holding the written item's files (Plex: the other episodes of a multi-episode file), the markers of
    # ours it shows and the types kept as the server's own. The caller records each as that item's own record.
    siblings: Mapping[str, tuple[list[Marker], frozenset[MarkerType]]] = field(default_factory=dict)


class StaleAnswer(Enum):
    """``MarkerPublisher.types_not_made_for_file``'s answer for a setup that can never tell (a Plex database node older
    than the answer: its item read works but carries no ``stale_types``), unlike a passing problem such as a busy
    database. The node reports only its version and protocols, and its version didn't change with that field, so only a
    read can tell; the pipeline stops asking such a server for the rest of the job.
    """

    NEVER_KNOWN = "never_known"


class PublishError(Exception):
    """A publisher call failed; ``state`` says which capability problem caused it (if any).

    From ``write``: with ``atomic_writes`` nothing changed on the server; otherwise it may hold a partial write.
    """

    def __init__(self, message: str, *, state: Capability | None = None) -> None:
        super().__init__(message)
        self.state = state


class ItemNotFoundError(PublishError):
    """The server doesn't know the item (yet)."""


class DatabaseBusyError(PublishError):
    """The server's database stayed locked past the write's wait, by another program or another task of this app.

    Nothing was written. Such a lock is usually let go within minutes, so a job tries the file again a few minutes
    later (``outcomes.PLEX_DB_BUSY``) instead of leaving it failed until Check servers' next day. Its message ends its
    first clause with ``NEXT_RUN``, which a job that does retry the file words as ``RETRY_SOON``.
    """


# What a write that couldn't happen this time promises when nothing retries the file sooner: a busy database (the
# Inspector's publish, a check), or an item whose files changed under the write. ``RETRY_SOON`` is what a job that
# queues a busy file's retry says instead.
NEXT_RUN = "trying again on the next job"
RETRY_SOON = "this job tries again in a few minutes"
# Plex database nodes released before this wording still send it.
LEGACY_NEXT_RUN = "trying again on the next run"

_waits = threading.local()
_cancel_check_failure_logged = False


@contextlib.contextmanager
def cancellable_waits(cancel_check: Callable[[], bool] | None) -> Iterator[None]:
    """Let a publisher's lock waits on this thread stop early once ``cancel_check`` says the job was cancelled.

    Plex's publisher waits minutes for a busy database, in short slices (``plex_db.WAIT_SLICE_S``) that ask
    ``wait_cancelled`` in between; a cancelled job's threads are then free again within a slice.

    Args:
        cancel_check: True once the job is cancelled; None: waits run to their deadline.
    """
    before = getattr(_waits, "cancel_check", None)
    _waits.cancel_check = cancel_check
    try:
        yield
    finally:
        _waits.cancel_check = before


def wait_cancelled() -> bool:
    """Whether the job this thread's lock wait is for was cancelled (``cancellable_waits``). Never raises."""
    check = getattr(_waits, "cancel_check", None)
    global _cancel_check_failure_logged
    try:
        return bool(check and check())
    except Exception as exc:
        if not _cancel_check_failure_logged:  # polled, so once per process is enough
            _cancel_check_failure_logged = True
            logger.debug("Couldn't check whether the job was cancelled, so waiting goes on: {!r}", exc)
        return False


class MarkerPublisher(ABC):
    """Writes markers to one server and reads back what it shows of them (``shows``).

    A server's own markers, read as evidence for a decision, come through ``sources.server_markers`` instead.
    """

    supported_types: frozenset[MarkerType] = frozenset()
    name: str = ""
    # True when a PublishError guarantees nothing changed on the server (one transaction). A caller may then keep
    # its record of what is ours; otherwise what is ours after a failed write is unknown.
    atomic_writes: bool = False

    @abstractmethod
    def capability(self) -> CapabilityReport:
        """Check whether this server can receive markers."""

    @abstractmethod
    def shows(
        self,
        item_id: str,
        ours: list[Marker],
        *,
        kept_types: frozenset[MarkerType] = frozenset(),
        item_files: tuple[str, ...] | None = None,
    ) -> Shown | None:
        """Read what the server item shows for the types of ``ours`` (what this app last left there).

        Read-only and cheap: asked before a file is reported up to date, so a server that re-detected or rescanned
        the item gets our markers again.

        Args:
            item_id: Server item id.
            ours: What this app last left on the item.
            kept_types: Types whose server markers were kept last time (``PublishResult.kept_types``); one the server no
                longer shows at all is reported MISSING, so ours can go back.
            item_files: The item's version files recorded at the last write (``PublishResult.item_files``); a server
            with one
                marker set per item reports ``VERSIONS_CHANGED`` when its versions differ now. None: not recorded, not
                compared.

        Returns:
            How the server's markers compare with ``ours``; GONE when the server says it has no such item; None when
            they couldn't be read (a timeout, an error answer).
        """

    def item_missing(self, item_id: str) -> bool | None:
        """Whether the server confirms it has no item with this id (deleted, or its file moved to a new item).

        Args:
            item_id: The server's item id.

        Returns:
            True only when the server answers that the item doesn't exist; False when it has it; None when that
            couldn't be asked (this default: a publisher that can't tell).
        """
        return None

    def live_files(self, item_id: str) -> tuple[str, ...]:
        """The local paths of the files the server item held when ``shows_many`` last read it.

        Check servers runs them too when the item drifted: a version replaced by a file this app never ran would
        otherwise keep the markers decided for the old file.

        Args:
            item_id: The server's item id.

        Returns:
            Each file's local candidates through the server's path mappings, sorted; empty when not read or where a
            server item holds one file (this default: Jellyfin and Emby keep each version as its own item).
        """
        return ()

    def sibling_kept_types(self, item_id: str) -> frozenset[MarkerType]:
        """The types kept as the server's own on the other items holding this item's files, at the last read.

        The caller releases them as it does the item's own kept types (the server set to use ours, the type locked):
        only this item's file runs, and its write rewrites every item holding the file.

        Args:
            item_id: The server's item id.

        Returns:
            The union of those items' recorded kept types; empty when not read or where a file has one item (this
            default: Jellyfin and Emby).
        """
        return frozenset()

    def items_sharing_files(self, item_id: str) -> tuple[str, ...]:
        """The other server items a ``write`` to ``item_id`` also writes (Plex: the other episodes of a multi-episode
        file), so the caller can hold their item locks with this one's.

        Args:
            item_id: The server's item id.

        Returns:
            Their item ids; empty when they couldn't be read or where a write covers one item (this default: Jellyfin
            and Emby).
        """
        return ()

    def shows_many(
        self, items: list[ReadBackItem], *, cancel_check: Callable[[], bool] | None = None
    ) -> dict[str, Shown | None]:
        """``shows`` for many items (Check servers). A server with a cheaper bulk read overrides it.

        Stops after ``UNREADABLE_IN_A_ROW`` failed reads in a row: a server that went down would otherwise cost every
        item left its request timeouts (``stopped_unreadable`` tells the caller).

        Args:
            items: ``(item_id, ours, kept_types, item_files)`` per item.
            cancel_check: True once the job is cancelled; items not read by then are left out.

        Returns:
            What ``shows`` answers, per item id read; None for an item whose read failed.
        """
        out: dict[str, Shown | None] = {}
        failed_in_a_row = 0
        for item_id, ours, kept_types, item_files in items:
            if failed_in_a_row >= UNREADABLE_IN_A_ROW or (cancel_check and cancel_check()):
                break
            try:
                out[item_id] = self.shows(item_id, ours, kept_types=kept_types, item_files=item_files)
            except Exception as exc:
                # Counted as unreadable by the caller: a transport error mustn't stop the other items' reads.
                log_swallowed("DEBUG", "Couldn't read back item {}: {!r}", item_id, exc, exc=exc)
                out[item_id] = None
            failed_in_a_row = failed_in_a_row + 1 if out[item_id] is None else 0
        return out

    def types_not_made_for_file(self, item_id: str) -> frozenset[MarkerType] | StaleAnswer | None:
        """The types whose own markers the server shows for this item were made for an earlier file at its path.

        Plex keeps an item's markers when its file is replaced, so they can describe the old file. Only Plex's
        database can tell (``plex_db``); every other server answers None.

        Args:
            item_id: Server item id.

        Returns:
            Those types (empty when none are); None when this server can't tell; ``StaleAnswer.NEVER_KNOWN`` when it
            never will.
        """
        return None

    @abstractmethod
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
    ) -> PublishResult:
        """Make the server item show the calling file's decided ``markers``, as far as the server allows.

        Args:
            item_id: Server item id.
            markers: The calling file's decided markers.
            previous: What this app last left on THAT SERVER ITEM, whichever file published it. Markers of ours
                that are no longer wanted are removed only where the server still shows exactly these. None when
                unknown (a failed write on a non-atomic publisher): each publisher then removes only what it can
                prove is ours.
            duration_ms: File duration, for "runs to the end" semantics; None when unknown.
            canonical_path: Local path of the calling file.
            own_previous: What the calling file last published when that was to a different item (the server merged
                or split items since). Publishers whose files carry their own copy of the markers (Plex's part
                ``extra_data``) remove that copy where it still serves exactly these; others ignore it.
            kept_types: The types the last write kept as the server's own (recorded ``PublishResult.kept_types``).
            Servers that
                can't tell our markers from their own (Plex) never touch those while the server is set to keep them;
                others ignore it.
            limits: The calling file's limits (``decide.FileLimits``). Plex never keeps its own markers of a type when
                every one of them can't be right for the file (``decide.unusable_server_marker``); others ignore it.

        Returns:
            What the write did; ``PublishResult.ours`` are the markers that are ours on the item now.

        Raises:
            PublishError: The write failed. With ``atomic_writes`` nothing changed; otherwise the server may hold a
                partial write. ``state`` is set when the UI can explain the problem. Any other exception is a bug.
        """

    def remove_server_markers(
        self, item_id: str, types: Iterable[MarkerType], *, previous: list[Marker] | None = None
    ) -> frozenset[MarkerType]:
        """Delete the server's own markers of ``types`` from one item, never this app's. Plex only.

        Raises:
            PublishError: This server's own markers can't be removed (Emby's, which only this app's plugin removes) or
                the removal failed.
        """
        raise PublishError(f"{self.name or 'This server'}'s own markers can't be removed from here.")

    def project(self, markers: Iterable[Marker]) -> list[Marker]:
        """Keep supported types, ordered by start."""
        return sorted((m for m in markers if m.type in self.supported_types), key=lambda m: (m.start_ms, m.type.value))

    def projection_note(self, markers: Iterable[Marker], *, duration_ms: int | None) -> str:
        """How this server shows some of the markers it is sent differently from how they were decided.

        Args:
            markers: The markers this server shows as ours.
            duration_ms: File duration; None when unknown.

        Returns:
            Row and Inspector wording (Emby: credits that end before the file does); "" when every marker shows as
            decided.
        """
        return ""
