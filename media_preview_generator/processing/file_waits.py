"""A file that can't go on yet, handed back to its job so no worker is held meanwhile."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .publish_results import MultiServerResult

# How long a file is kept aside for another job that is working on it, before a worker looks again. The job's lock
# coming free ends the wait, so this is only a fallback: long enough that a running job is rarely asked again.
OTHER_JOB_LIMIT_S = 600.0


class FileMustWait(Exception):
    """The file waits for something no worker can speed up; its job keeps it aside and the worker takes another.

    Raised by ``process_canonical_path(may_wait=True)``, by an audio job's process stage
    (``audio_jobs.runner.audio_handlers``) and by ``markers.pipeline.process_item``.

    Attributes:
        waits_for: What the file waits for, as the job says it: "1 file waiting for Plex".
        ready: Whether the file can go on. The dispatch loop asks on every pass, so it only looks.
        limit_s: Seconds after which the file goes on although ``ready`` never said so.
        resume: Runs what is left of the file with the next worker's callbacks; None runs the file from the start.
        result: What the file came to so far; set with ``resume``.
        worker_name: The worker that gave the file back, which the file's row credits when ``resume`` ends it.
    """

    def __init__(
        self,
        waits_for: str,
        ready: Callable[[], bool],
        limit_s: float,
        *,
        resume: Callable[..., MultiServerResult] | None = None,
        result: MultiServerResult | None = None,
    ) -> None:
        super().__init__(f"waiting for {waits_for}")
        self.waits_for = waits_for
        self.ready = ready
        self.limit_s = limit_s
        self.resume = resume
        self.result = result
        self.worker_name = ""


def another_job_wait(is_held: Callable[[], bool]) -> FileMustWait:
    """The wait of a file another job of the same kind is working on.

    Args:
        is_held: Whether that job still has the file. It only looks.
    """
    return FileMustWait("another job", lambda: not is_held(), OTHER_JOB_LIMIT_S)


def waiting_line(activity: str) -> str:
    """The job log's words for that wait.

    Args:
        activity: What the other job is doing, as "analysing this file".
    """
    return (
        f"another job is {activity}. This job checks it again when that one is done; "
        "the worker takes other files meanwhile"
    )
