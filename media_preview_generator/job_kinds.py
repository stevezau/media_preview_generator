"""Job kinds and the per-item outcome contract for non-preview kinds.

Previews keep their original ``process_canonical_path`` flow. Other kinds (Intro & Credits) plug into the same
dispatcher and worker pool through :class:`KindHandlers`, so they share workers, priorities, pause and cancel.
This module imports nothing from the package so both ``web.jobs`` and ``jobs.*`` can use it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

JOB_KIND_PREVIEWS = "previews"
JOB_KIND_INTRO_CREDITS = "intro_credits"
JOB_KIND_LOUDNESS = "loudness"
JOB_KIND_VOICE = "voice"
JOB_KINDS: tuple[str, ...] = (JOB_KIND_PREVIEWS, JOB_KIND_INTRO_CREDITS, JOB_KIND_LOUDNESS, JOB_KIND_VOICE)
# What each kind is called wherever its name stands alone: a job's title, badge, filter or warning.
JOB_KIND_LABELS: dict[str, str] = {
    JOB_KIND_PREVIEWS: "Previews",
    JOB_KIND_INTRO_CREDITS: "Intro & Credits",
    JOB_KIND_LOUDNESS: "Plex loudness",
    JOB_KIND_VOICE: "Plex voice activity",
}
# What each kind is called inside a sentence ("waiting for preview worker capacity").
JOB_KIND_SENTENCE_NAMES: dict[str, str] = {
    JOB_KIND_PREVIEWS: "preview",
    JOB_KIND_INTRO_CREDITS: "Intro & Credits",
    JOB_KIND_LOUDNESS: "loudness analysis",
    JOB_KIND_VOICE: "voice activity",
}
# A file's outcome, in every kind of job, when one server got its result and another server failed.
PARTLY_FAILED = "partly_failed"
# How each kind's outcome key ends for a file this job left to a paused job that holds it. Nothing was done for it, so
# it is neither done nor checked.
LEFT_TO_JOB_SUFFIX = "_left_to_job"
# A job's priority: lower runs first.
PRIORITY_HIGH = 1
PRIORITY_NORMAL = 2
PRIORITY_LOW = 3
# Kinds with their own runner and their own pause (a job pause of theirs is the user's, kept across Pause all and a
# restart); preview jobs pause through the global flag.
SELF_PAUSED_KINDS: frozenset[str] = frozenset({JOB_KIND_INTRO_CREDITS, JOB_KIND_LOUDNESS, JOB_KIND_VOICE})
# Kinds that analyse audio on the CPU only: a GPU worker never takes them.
CPU_ONLY_KINDS: frozenset[str] = frozenset({JOB_KIND_LOUDNESS, JOB_KIND_VOICE})
# Kinds that keep a durable resume ledger and a saved file selection.
LEDGER_KINDS: frozenset[str] = frozenset({JOB_KIND_LOUDNESS, JOB_KIND_VOICE})


def parse_job_kind(value: object) -> str:
    """Return a known job kind, defaulting to previews.

    Args:
        value: Raw kind (from storage, an API payload, or a caller).

    Returns:
        ``value`` when it names a known kind, else :data:`JOB_KIND_PREVIEWS`.
    """
    return value if isinstance(value, str) and value in JOB_KINDS else JOB_KIND_PREVIEWS


def is_left_to_job(outcome_key: str) -> bool:
    """Whether a file's outcome says it was left to a paused job (``LEFT_TO_JOB_SUFFIX``)."""
    return outcome_key.endswith(LEFT_TO_JOB_SUFFIX)


@dataclass
class ItemOutcome:
    """Result of one item for a non-preview job kind.

    Attributes:
        outcome_key: Per-file outcome counted on the job (must be in the kind's ``outcome_keys``).
        message: Human-readable detail for the Files panel.
        publisher_rows: Per-server rows in the shape ``fold_publisher_rows_into_aggregate`` expects.
        retry_in_s: Seconds after which the running job tries the file again. Nothing of this run is counted: only
            the file's last run is.
    """

    outcome_key: str
    message: str = ""
    publisher_rows: list[dict] = field(default_factory=list)
    retry_in_s: float | None = None

    @property
    def failed(self) -> bool:
        """Whether the item counts as a failure, to be tried again like any other."""
        return self.outcome_key in ("failed", PARTLY_FAILED)


def normalize_outcome(value: object, outcome_keys: tuple[str, ...]) -> ItemOutcome:
    """Return ``value`` if it is a valid outcome for the kind, else a ``failed`` outcome.

    A handler bug must still count the item exactly once; an unknown key would otherwise be dropped by the
    counters and leave "X processed" and the outcome breakdown disagreeing.

    Args:
        value: Whatever a kind's ``check_fn`` / ``process_fn`` returned.
        outcome_keys: The kind's valid outcome keys.

    Returns:
        ``value`` itself when valid, otherwise a new ``failed`` :class:`ItemOutcome`.
    """
    if isinstance(value, ItemOutcome) and value.outcome_key in outcome_keys:
        return value
    shown = value.outcome_key if isinstance(value, ItemOutcome) else type(value).__name__
    return ItemOutcome("failed", f"internal error: invalid item outcome {shown!r}")


@dataclass(frozen=True)
class KindHandlers:
    """Per-kind item functions used by the dispatcher (check stage) and workers (process stage)."""

    check_fn: Callable[..., ItemOutcome | None]
    process_fn: Callable[..., ItemOutcome]
    outcome_keys: tuple[str, ...]
    check_label: str = "Checking…"
    check_worker_label: str = "Lookup"
    # Largest fraction of the dispatcher's checking threads this kind may hold at once (floor 1). A kind whose
    # check_fn can block (rate-limited online lookups) sets < 1 so it can't starve preview checks.
    check_share: float = 1.0
    # ``pickup_fn(item, worker_display_name)`` logs the kind's own line when a worker starts an item; None: the worker
    # logs its generic "picked up" line.
    pickup_fn: Callable[[Any, str], None] | None = None
