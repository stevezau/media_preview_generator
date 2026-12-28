"""Per-file outcomes (job counters, Files panel) and per-server row statuses for Intro & Credits jobs."""

from __future__ import annotations

from collections.abc import Iterable
from enum import Enum

from ..job_kinds import PARTLY_FAILED
from ..marker_types import Marker, MarkerType
from .decide_model import DecisionStatus
from .decision_rules import Rule


class FileOutcome(str, Enum):
    """What happened to one file."""

    PUBLISHED = "markers_published"
    UP_TO_DATE = "markers_up_to_date"
    WAITING = "markers_waiting"
    SKIPPED = "markers_skipped"
    NO_MARKERS = "markers_none"
    NO_OWNERS = "markers_no_owners"
    FILE_NOT_FOUND = "skipped_file_not_found"
    # Previews' outcome for a file a newer one replaced in its folder
    # (``processing.preview_sources.source_replaced_reason``): no retry can find it, so none is queued.
    SOURCE_GONE = "skipped_source_gone"
    FAILED = "failed"
    PARTLY_FAILED = PARTLY_FAILED


OUTCOME_KEYS: tuple[str, ...] = tuple(o.value for o in FileOutcome)


class ServerStatus(str, Enum):
    """What happened on one server for one file."""

    WRITTEN = "markers_written"
    UP_TO_DATE = "markers_up_to_date"
    SKIPPED = "markers_skipped"
    WAITING = "markers_waiting"
    NONE = "markers_none"
    FAILED = "failed"


def file_outcome(statuses: set[str]) -> FileOutcome:
    """Fold one file's per-server statuses into its job outcome.

    The file shows what still needs something, most urgent first, so a finished server never hides an unfinished one.
    First match wins:

    1. Any server failed → partly failed when another server has the markers (written or up to date), else failed.
    2. Any server waiting → waiting, even when a server was written or is up to date.
    3. Any server written → published: the job changed what a server shows.
    4. Any server up to date → up to date.
    5. Any server with nothing to publish, or no rows → no markers.
    6. Every server skipped (no publisher, plugin missing, turned off) → skipped.

    Retry and verify jobs are queued from the per-server rows, not from this outcome.

    Args:
        statuses: ``ServerStatus`` values of the file's rows.

    Returns:
        The file outcome counted on the job.
    """
    if ServerStatus.FAILED.value in statuses:
        if statuses & {ServerStatus.WRITTEN.value, ServerStatus.UP_TO_DATE.value}:
            return FileOutcome.PARTLY_FAILED
        return FileOutcome.FAILED
    for status, outcome in (
        (ServerStatus.WAITING, FileOutcome.WAITING),
        (ServerStatus.WRITTEN, FileOutcome.PUBLISHED),
        (ServerStatus.UP_TO_DATE, FileOutcome.UP_TO_DATE),
    ):
        if status.value in statuses:
            return outcome
    if ServerStatus.NONE.value in statuses or not statuses:
        return FileOutcome.NO_MARKERS
    return FileOutcome.SKIPPED


# ``reason_code`` of the waiting rows the job retries later; other rows carry no code.
# The server hasn't indexed the file yet (no item id, or the item isn't there).
NOT_IN_LIBRARY = "not_in_library"
# The server couldn't be asked whether it has the file (no answer, an error): the row's message says why.
LOOKUP_FAILED = "lookup_failed"
# Plex answered its database checks but not the Plex Pass check (restarting, an HTTP blip).
PLEX_PASS_UNKNOWN = "plex_pass_unknown"
# Another job kept running the file past a worker's wait for it (``pipeline.WORKER_FILE_WAIT_S``): nothing was done.
FILE_BUSY = "file_busy"
# The server's Plex database node didn't answer, is paused or is still to be checked: the row's message says which.
PLEX_DB_NODE_AWAY = "plex_db_node_away"
RETRY_REASON_CODES = frozenset({NOT_IN_LIBRARY, LOOKUP_FAILED, PLEX_PASS_UNKNOWN, FILE_BUSY, PLEX_DB_NODE_AWAY})
# ``reason_code`` of a failed row the job retries: the write gave up waiting for Plex's database (another program, or
# another task of this app, held it past the wait). The row stays failed, and so does the file once the retries run out.
PLEX_DB_BUSY = "plex_db_busy"


def has_busy_row(rows: Iterable[dict]) -> bool:
    """Whether one of a file's per-server rows waits for something that is let go within minutes: Plex's database, or
    another job's run of the file. A job holds such a file and tries it again (``PipelineContext.busy_hold``)."""
    return any(row.get("reason_code") in (PLEX_DB_BUSY, FILE_BUSY) for row in rows)


# Skipped-file message for trailers and other extras (``external_ids.is_extra``).
EXTRAS_NOT_CHECKED = "Extras aren't checked for markers"


def kept_note(
    kept_types: Iterable[MarkerType],
    wanted: Iterable[Marker],
    vendor: str,
    *,
    not_decided: Iterable[MarkerType] = (),
) -> str:
    """Row and Inspector wording for the types a server keeps as its own ("Keep Plex's", "Keep Emby's").

    Args:
        kept_types: The types kept as the server's own.
        wanted: The decided markers.
        vendor: The server's brand as users know it (``Plex``, ``Emby``).
        not_decided: Types left undecided while every server keeps its own and shows one (``kept_own_reason``);
            named whether or not they are in ``wanted``.

    Returns:
        "keeping Plex's credits" (or "intro and credits"); "" when none of ``wanted`` is kept and nothing was left
        undecided that way.
    """
    kept, wanted_types, undecided = set(kept_types), {m.type for m in wanted}, set(not_decided)
    names = [t.value for t in MarkerType if (t in kept and t in wanted_types) or t in undecided]
    return f"keeping {vendor}'s {' and '.join(names)}" if names else ""


def kept_own_reason(vendors: Iterable[str]) -> str:
    """Decision reason for a type left undecided while every server its markers go to keeps its own and shows one.

    Args:
        vendors: The brands of those servers as users know them (``Plex``, ``Emby``), repeats allowed.

    Returns:
        "kept Plex's own marker", or "kept Plex's and Emby's own markers".
    """
    names = list(dict.fromkeys(vendors))
    owners = " and ".join(f"{name}'s" for name in names)
    return Rule.KEPT_OWN.phrase.format(owners=owners, plural="s" if len(names) > 1 else "")


def is_kept_own(status: DecisionStatus, rule: Rule | None) -> bool:
    """Whether a decision is the kept status (``kept_own_reason``), not detection turned off.

    Args:
        status: The decision's status.
        rule: Its rule.

    Returns:
        True for a type a run left to every server's own marker.
    """
    return status is DecisionStatus.DISABLED and rule is Rule.KEPT_OWN


def with_kept_note(message: str, note: str) -> str:
    """``message; note``, or the note alone (capitalised) without a message."""
    if not note:
        return message
    return f"{message}; {note}" if message else note[0].upper() + note[1:]


def with_sentence(message: str, sentence: str) -> str:
    """``message. sentence`` — a whole sentence after a row message — or either one alone."""
    if not sentence:
        return message
    return f"{message}. {sentence}" if message else sentence


def replaced_own_note(replaced_types: Iterable[MarkerType], vendor: str) -> str:
    """Row wording for a locked marker that replaced the server's own although the server keeps its own.

    The Inspector writes the same sentence itself (``web/static/js/inspector.js`` ``savedMessage``)
    because the save route hands it the replaced types, not this message — change both together.

    Args:
        replaced_types: The types whose own markers the server lost (``PublishResult.replaced_own``).
        vendor: The server's brand as users know it (``Plex``, ``Emby``).

    Returns:
        The sentence; "" when the server's own markers were left alone.
    """
    if not frozenset(replaced_types):
        return ""
    return (
        f"Replaced {vendor}'s own marker. This server is set to keep {vendor}'s, but a marker you adjust always wins."
    )


def replaced_stale_note(replaced_types: Iterable[MarkerType], vendor: str) -> str:
    """Row wording for the server's own markers ours replaced because they were made for an earlier file.

    Args:
        replaced_types: Those types (``PublishResult.replaced_stale``).
        vendor: The server's brand as users know it (``Plex``).

    Returns:
        E.g. "Replaced Plex's intro: it was detected for an earlier file"; "" when there were none.
    """
    types = [t for t in MarkerType if t in frozenset(replaced_types)]
    if not types:
        return ""
    verb = "it was" if types == [MarkerType.INTRO] else "they were"
    return f"Replaced {vendor}'s {' and '.join(t.value for t in types)}: {verb} detected for an earlier file"


def lock_overrides_note(replaced_types: Iterable[MarkerType], vendor: str) -> str:
    """Inspector wording **before** a save, for a locked type this server would otherwise keep its own markers of.

    Args:
        replaced_types: The types whose own markers the server is about to lose.
        vendor: The server's brand as users know it (``Plex``, ``Emby``).

    Returns:
        The sentence; "" when nothing of the server's own is in the way.
    """
    if not frozenset(replaced_types):
        return ""
    return f"This server is set to keep {vendor}'s own markers. Your locked marker replaces them anyway."


# Row key listing the types whose server's own markers a locked marker replaced although the server keeps its own;
# absent when nothing of the server's own was taken off it.
REPLACED_OWN = "replaced_own"


# Row key on a written or up-to-date row of a replaced file: servers often rescan a replaced file after the job, so
# the job checks it again later (``job_runner._queue_verify``).
VERIFY_LATER = "verify_later"
# Row key on an up-to-date row whose server couldn't be read back: the job warns how many files it couldn't check.
READ_BACK_FAILED = "read_back_failed"


# publish_state.status persisted per (file, server) for the rows that record an attempt.
STATE_BY_STATUS: dict[ServerStatus, str] = {
    ServerStatus.WRITTEN: "written",
    ServerStatus.SKIPPED: "skipped",
    ServerStatus.WAITING: "waiting",
    ServerStatus.FAILED: "failed",
}
