"""What an Intro & Credits job's file outcomes add up to: how the job ended, and the counts of a whole retry chain.

A job's first run counts every file it lists. Its retries are hidden jobs that each run only the files still waiting,
while the job itself stays the one row a user sees. So a retry carries what the chain's other files came to
(:data:`CHAIN_BASELINE`), and the chain's totals are that plus the retry's own counts. They come from the counts, not
from the Files panel's rows: the panel lists at most so many rows per outcome, and a file found on another disk by its
retry has a row under each path.
"""

from __future__ import annotations

import dataclasses
import operator
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import NamedTuple

from ..job_kinds import is_left_to_job
from ..marker_types import MarkerType
from .outcomes import FileOutcome
from .source_counts import DecidedByTally

# A retry's config key: ``ChainResults.without`` its files. ``web.job_models.RETRY_STATE_CONFIG_KEYS`` lists it, so
# running the job again never inherits it.
CHAIN_BASELINE = "retry_baseline"

# File outcomes whose markers a run doesn't count in "Decided by" (``pipeline`` counts a file unless it failed; no
# owner or no file means nothing was decided, and a file left to a paused job wasn't run).
NOT_DECIDED_OUTCOMES = frozenset(
    {
        FileOutcome.FAILED.value,
        FileOutcome.NO_OWNERS.value,
        FileOutcome.FILE_NOT_FOUND.value,
        FileOutcome.SOURCE_GONE.value,
        FileOutcome.LEFT_TO_JOB.value,
    }
)


class Verdict(NamedTuple):
    """How a job, or a whole retry chain, ended.

    Attributes:
        successes: Files that ended well.
        failed: Whether none did, while at least one failed or wasn't on disk.
        text: What to show with the status; None when there is nothing to say.
    """

    successes: int
    failed: bool
    text: str | None


def job_verdict(
    outcome: Mapping[str, int],
    warnings: Iterable[str],
    *,
    retried: bool = False,
    left: Mapping[str, int] | None = None,
    left_text: str = "",
) -> Verdict:
    """The one rule for what outcome counts mean, for a job and for the end of its retry chain.

    Args:
        outcome: Files per outcome; for a chain, each file's latest.
        warnings: What the job warned about besides its files.
        retried: Whether a retry was queued: files missing from disk then wait for it instead of counting as failures.
        left: At the end of a chain, the outcomes of the files still waiting after its last retry. None of them ended
            well, whatever its outcome.
        left_text: What is said about those files, in place of their failed or missing count.

    Returns:
        The verdict.
    """
    left = left or {}
    failed = outcome.get(FileOutcome.FAILED.value, 0)
    partly = outcome.get(FileOutcome.PARTLY_FAILED.value, 0)
    partly_text = [f"{partly} file(s) partly failed"] if partly else []
    missing = 0 if retried else outcome.get(FileOutcome.FILE_NOT_FOUND.value, 0)
    waiting = sum(
        count
        for name, count in left.items()
        if name not in (FileOutcome.FAILED.value, FileOutcome.PARTLY_FAILED.value, FileOutcome.FILE_NOT_FOUND.value)
    )
    not_run = sum(count for name, count in outcome.items() if is_left_to_job(name))
    successes = max(0, sum(outcome.values()) - failed - missing - waiting - not_run)
    details = [*partly_text, *dict.fromkeys(warnings)]
    if left_text:
        other_failures = failed - left.get(FileOutcome.FAILED.value, 0)
        parts = [left_text, *([f"{other_failures} file(s) failed"] if other_failures > 0 else []), *details]
        return Verdict(successes, not successes, " | ".join(parts))
    if (failed or missing) and not successes:
        # "All" only when the job had no file besides these.
        every = "" if not_run else "All "
        if not missing:
            message = f"{every}{failed} file(s) failed. See the Files panel."
        elif not failed:
            message = f"{every}{missing} file(s) weren't found on disk. See each file's reason in the Files panel."
        else:
            message = f"{every}{failed + missing} file(s) failed or weren't found on disk. See the Files panel."
        return Verdict(0, True, " | ".join([message, *details]))
    parts = ([f"{failed} file(s) failed"] if failed else []) + details
    return Verdict(successes, False, " | ".join(parts) or None)


@dataclasses.dataclass(frozen=True)
class CountedFile:
    """How one file was counted by the run that leaves it to a retry.

    Attributes:
        outcome: Its outcome.
        groups: The source group it counted under per decided type (``source_counts``); empty when it wasn't.
    """

    outcome: str
    groups: Mapping[MarkerType, str] = dataclasses.field(default_factory=dict)


def _combine(
    first: Mapping[str, Mapping[str, int]],
    second: Mapping[str, Mapping[str, int]],
    operation: Callable[[Counter, Counter], Counter],
) -> dict[str, dict[str, int]]:
    """Two "Decided by" counts added up or taken apart per marker type; types and groups left without a file go."""
    combined = {
        mtype.value: dict(operation(Counter(first.get(mtype.value)), Counter(second.get(mtype.value))))
        for mtype in MarkerType
    }
    return {kind: groups for kind, groups in combined.items() if groups}


@dataclasses.dataclass(frozen=True)
class ChainResults:
    """What a job and its retries came to so far, each file counted once.

    Attributes:
        outcome: Files per outcome.
        sources: Files per marker type and source group ("Decided by", ``DecidedByTally.snapshot``).
        warnings: What the runs warned about besides their files.
    """

    outcome: dict[str, int]
    sources: dict[str, dict[str, int]]
    warnings: list[str] = dataclasses.field(default_factory=list)

    @classmethod
    def from_baseline(cls, baseline: Mapping) -> ChainResults:
        """The results a retry carries in its config (:meth:`to_baseline`)."""
        return cls(
            dict(baseline.get("outcome") or {}),
            {kind: dict(groups) for kind, groups in (baseline.get("sources") or {}).items()},
            list(baseline.get("warnings") or []),
        )

    def to_baseline(self) -> dict:
        """These results as a retry's config carries them."""
        return dataclasses.asdict(self)

    def without(self, files: Collection[CountedFile]) -> ChainResults:
        """These results less the files a retry runs again, whose new results are added when it has run.

        Args:
            files: Those files, as they are counted here.

        Returns:
            The results of the chain's other files, with every warning so far.
        """
        counted = DecidedByTally()
        for file in files:
            counted.add(file.groups)
        return ChainResults(
            dict(Counter(self.outcome) - Counter(file.outcome for file in files)),
            _combine(self.sources, counted.snapshot(), operator.sub),
            list(self.warnings),
        )

    def plus(self, other: ChainResults) -> ChainResults:
        """These results and a retry's own."""
        return ChainResults(
            dict(Counter(self.outcome) + Counter(other.outcome)),
            _combine(self.sources, other.sources, operator.add),
            list(dict.fromkeys([*self.warnings, *other.warnings])),
        )
