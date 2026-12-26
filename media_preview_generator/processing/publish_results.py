"""What processing one file reports: each server's outcome, the overall status and the result message."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from ..markers.job_log import clock

if TYPE_CHECKING:
    pass


class PublisherStatus(str, Enum):
    """Per-publisher outcome categories."""

    PUBLISHED = "published"
    PUBLISHED_PENDING_REGISTRATION = "published_pending_registration"
    PUBLISHED_PENDING_CHAPTERS = "published_pending_chapters"
    PUBLISHED_CHAPTERS_FAILED = "published_chapters_failed"
    SKIPPED_NOT_IN_LIBRARY = "skipped_not_in_library"
    SKIPPED_OUTPUT_EXISTS = "skipped_output_exists"
    FAILED = "failed"


class MultiServerStatus(str, Enum):
    """Aggregate outcome for a single canonical-path processing call."""

    PUBLISHED = "published"  # at least one publisher actually wrote new output
    SKIPPED = "skipped"  # owners exist but every one was skipped (output already on disk)
    SKIPPED_NOT_INDEXED = "skipped_not_indexed"  # owners exist but every one was waiting on the server's index
    SKIPPED_FILE_NOT_FOUND = "skipped_file_not_found"  # source file missing on disk (retryable — usually mid-copy)
    # Replaced by a newer file in its folder, or in the same folder under another folder of the file's library
    # (terminal, no retry).
    SKIPPED_SOURCE_GONE = "skipped_source_gone"
    NO_OWNERS = "no_owners"  # no enabled library covers the path
    FAILED = "failed"  # generation or every publisher failed
    NO_FRAMES = "no_frames"  # FFmpeg produced 0 frames (unrecoverable)
    # Returned ONLY by check_only=True calls: every pre-FFmpeg step ran and
    # the item genuinely needs frame extraction. Lets the orchestrator's
    # high-concurrency scan phase decide whether to spend a generation permit
    # without ever crossing the FFmpeg boundary itself. A real (check_only=
    # False) call never returns this — it would just generate.
    NEEDS_GENERATION = "needs_generation"


@dataclass
class PublisherResult:
    """Outcome of a single (server, adapter) publish attempt.

    ``frame_source`` records where the frames used by this publisher came
    from — independent of the publish ``status``. The Job UI surfaces this
    so users can tell whether one webhook was reused across multiple
    servers ("cache_hit") or whether the publisher's own output was
    already on disk ("output_existed") or whether FFmpeg actually ran
    just for this dispatch ("extracted").
    """

    server_id: str
    server_name: str
    adapter_name: str
    status: PublisherStatus
    output_paths: list[Path] = field(default_factory=list)
    message: str = ""
    frame_source: str = "extracted"  # one of: "extracted", "cache_hit", "output_existed"
    artifacts: dict = field(default_factory=dict)
    plex_refresh_requested: bool = False
    # The server's preview folder can't be used; ``message`` says why.
    folder_unusable: bool = False


@dataclass
class MultiServerResult:
    """Aggregate outcome of :func:`process_canonical_path`."""

    canonical_path: str
    status: MultiServerStatus
    publishers: list[PublisherResult] = field(default_factory=list)
    frame_count: int = 0
    message: str = ""
    # The thumbnail interval (seconds) when this file's snapshot frames were too far apart for the fast path and it was
    # fully decoded (slower); None when it took the fast path or no frames were extracted.
    slow_path_interval: int | None = None
    # Seconds into the file where its video really ends, when it stops well before the runtime it states; None
    # otherwise.
    cut_short_s: float | None = None


PUBLISHED_LIKE_STATUSES: frozenset[PublisherStatus] = frozenset(
    {
        PublisherStatus.PUBLISHED,
        # PENDING_REGISTRATION means tiles/sidecar landed on disk; only
        # the server-side "register this trickplay row" step is deferred
        # to a retry. From the user's "did the file generate?" angle it
        # counts as published.
        PublisherStatus.PUBLISHED_PENDING_REGISTRATION,
        PublisherStatus.PUBLISHED_PENDING_CHAPTERS,
        PublisherStatus.PUBLISHED_CHAPTERS_FAILED,
    }
)


SOURCE_CHANGED_MESSAGE = "Source file changed during processing; publishing stopped. Retry after the file is stable."


def with_cut_short_note(message: str, status: MultiServerStatus, cut_short_s: float | None) -> str:
    """Add where a cut-short file ends to a published result's message; any other result is returned as it is."""
    if cut_short_s is None or status is not MultiServerStatus.PUBLISHED:
        return message
    note = f"The file looks cut short at {clock(int(cut_short_s * 1000))}; the preview covers only that part."
    return f"{message}. {note}" if message else note


def aggregate_status(results: list[PublisherResult]) -> MultiServerStatus:
    """What the file came to across its servers' results."""
    if any(r.status in PUBLISHED_LIKE_STATUSES for r in results):
        return MultiServerStatus.PUBLISHED
    if any(r.status is PublisherStatus.FAILED for r in results):
        # Nothing was written and a server still has no preview, whatever the others already had.
        return MultiServerStatus.FAILED
    if results and all(r.status is PublisherStatus.SKIPPED_NOT_IN_LIBRARY for r in results):
        # Distinct from SKIPPED so the file outcome and the per-server chip render the same thing. Otherwise the row
        # shows "Already Existed" while the chip says "Not indexed", confusing users into thinking the BIF is on disk
        # when in fact the server just hasn't scanned the file yet.
        return MultiServerStatus.SKIPPED_NOT_INDEXED
    # Every publisher was skipped (output exists / mixed not-indexed + output-exists). PUBLISHED is kept for
    # "at least one wrote" so callers don't conflate the two.
    return MultiServerStatus.SKIPPED


def with_folder_reasons(message: str, results: list[PublisherResult]) -> str:
    """Put why a server's folder can't be used on the file's own row, which shows no per-server messages."""
    unusable = [r for r in results if r.folder_unusable]
    if not unusable:
        return message
    return " ".join([f"{message}.", *(f"{r.server_name}: {r.message}" for r in unusable)])


def summarise_results(results: list[PublisherResult], status: MultiServerStatus) -> str:
    """Build a user-facing one-liner describing what happened across servers.

    Replaces the old "N of M publisher(s) succeeded" wording, which (a)
    leaked the internal "publisher" term into UIs that talk about
    "servers" everywhere else, and (b) read as failure for skipped
    outcomes (a file already on disk would render as "0 of 1 succeeded"
    in the file's Details column, which users mistook for an error).
    """
    if not results:
        return ""
    n = len(results)
    word = "server" if n == 1 else "servers"
    if status is MultiServerStatus.PUBLISHED:
        published = sum(1 for r in results if r.status in PUBLISHED_LIKE_STATUSES)
        if published == n:
            return f"Published to {n} {word}"
        return f"Published to {published} of {n} {word}"
    current = sum(1 for r in results if r.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS)
    failed = sum(1 for r in results if r.status is PublisherStatus.FAILED)
    waiting = sum(1 for r in results if r.status is PublisherStatus.SKIPPED_NOT_IN_LIBRARY)
    counts = [
        (count, label) for count, label in ((current, "up to date"), (failed, "failed"), (waiting, "waiting")) if count
    ]
    if len(counts) > 1:
        (first, label), *rest = counts
        parts = [f"{label} on {first} {'server' if first == 1 else 'servers'}"]
        parts += [f"{label} {'for' if label == 'waiting' else 'on'} {count}" for count, label in rest]
        return ", ".join(parts).capitalize()
    if status is MultiServerStatus.SKIPPED:
        return f"Already up to date on {n} {word}"
    if status is MultiServerStatus.SKIPPED_NOT_INDEXED:
        # The server may list the file without having scanned it yet, so "indexing" would mislead.
        return f"Waiting for {n} {word} to scan and analyse the file"
    if status is MultiServerStatus.FAILED:
        return f"Failed on {n} {word}"
    return ""
