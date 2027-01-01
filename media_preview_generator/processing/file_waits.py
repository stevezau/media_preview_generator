"""A file that can't go on yet, handed back to its job so no worker is held meanwhile, and which job working on a
file is paused, so another job doesn't wait hours for it."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..utils import log_swallowed

if TYPE_CHECKING:
    from .publish_results import MultiServerResult

# How long a file is kept aside for another job that is working on it, before a worker looks again. The job's lock
# coming free ends the wait, so this is only a fallback: long enough that a running job is rarely asked again.
OTHER_JOB_LIMIT_S = 600.0

# How long the holder alone has to stay paused before a file put aside for it is left to it. Schedules that stop or
# start together pause and resume their jobs a moment apart, which mustn't give the file up.
LEAVE_AFTER_S = 30.0


class FileMustWait(Exception):
    """The file waits for something no worker can speed up; its job keeps it aside and the worker takes another.

    Raised by ``process_canonical_path(may_wait=True)``, by an audio job's process stage
    (``audio_jobs.runner.audio_handlers``) and by Intro & Credits' worker stage (``markers.pipeline.process_item``).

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


@dataclass
class _Holder:
    paused: Callable[[], bool]
    # ``holder_paused`` is asked on every pass of the dispatch loop, so a check that raises is logged once.
    logged: bool = False
    # The same for the check of a job that asks about this holder.
    own_logged: bool = False


# Kept apart from the files' locks: a lock says a file is taken, and only its holder can say it has stopped.
_HOLDERS: dict[Hashable, _Holder] = {}
_HOLDERS_GUARD = threading.Lock()


@contextmanager
def holding(key: Hashable, paused: Callable[[], bool] | None) -> Iterator[None]:
    """Record for the block how to tell whether the job working on ``key`` is paused.

    Enter it after taking the file's lock and leave it before releasing that lock, so one holder's record never
    outlives its turn or drops the next one's.

    Args:
        key: The file, as the caller's lock names it. Features that lock a file separately use distinct keys.
        paused: True while the job is stopped where it is with the file in hand; None records nothing.
    """
    if paused is None:
        yield
        return
    with _HOLDERS_GUARD:
        _HOLDERS[key] = _Holder(paused)
    try:
        yield
    finally:
        with _HOLDERS_GUARD:
            _HOLDERS.pop(key, None)


def holder_paused(key: Hashable) -> bool:
    """Whether the job recorded as working on ``key`` is paused; False when none is recorded."""
    with _HOLDERS_GUARD:
        holder = _HOLDERS.get(key)
    if holder is None:
        return False
    try:
        # Outside the guard: a job's check reads its settings and its row.
        return bool(holder.paused())
    except Exception as exc:  # another job's check failing must not end this job's run
        if not holder.logged:
            holder.logged = True
            log_swallowed("DEBUG", "Couldn't tell whether the job working on {} is paused: {!r}", key, exc, exc=exc)
        return False


def left_to_paused_job(key: Hashable, own_paused: Callable[[], bool] | None) -> bool:
    """Whether a job that finds another on ``key`` leaves the file to it: that job is paused and this one isn't.

    Pause all and a schedule's stop time can pause both, and they then resume together.

    Args:
        key: The file, as ``holding`` was given it.
        own_paused: True while the asking job is paused; None when it can't be. A failing check counts as not paused.
    """
    if not holder_paused(key):
        return False
    if own_paused is None:
        return True
    try:
        return not own_paused()
    except Exception as exc:  # the dispatch loop asks through a wait's ``ready``, which must not raise
        with _HOLDERS_GUARD:
            holder = _HOLDERS.get(key)
        if holder is not None and not holder.own_logged:
            holder.own_logged = True
            log_swallowed("DEBUG", "Couldn't tell whether the job waiting for {} is paused: {!r}", key, exc, exc=exc)
        return True


def another_job_wait(
    key: Hashable,
    is_held: Callable[[], bool],
    own_paused: Callable[[], bool] | None,
    clock: Callable[[], float] = time.monotonic,
) -> FileMustWait:
    """The wait of a file another job is working on: over when that job lets go of it, or when this job is to leave
    the file to it: ``left_to_paused_job`` on every look for ``LEAVE_AFTER_S``.

    Args:
        key: The file, as ``holding`` was given it.
        is_held: Whether the file's lock is still taken. It only looks.
        own_paused: As for ``left_to_paused_job``.
        clock: Seconds, for the time between looks.
    """
    leaving_since: float | None = None

    def ready() -> bool:
        nonlocal leaving_since
        if not is_held():
            return True
        if not left_to_paused_job(key, own_paused):
            leaving_since = None
            return False
        now = clock()
        if leaving_since is None:
            leaving_since = now
        return now - leaving_since >= LEAVE_AFTER_S

    return FileMustWait("another job", ready, OTHER_JOB_LIMIT_S)


def waiting_line(activity: str) -> str:
    """The job log line of a file put aside for another job; ``activity`` is what that job is doing with it."""
    return (
        f"another job is {activity}. This job checks it again when that one is done; "
        "the worker takes other files meanwhile"
    )


def left_line(activity: str) -> str:
    """The job log line of a file left to a paused job (``waiting_line`` for ``activity``)."""
    return (
        f"another job is {activity} and is paused. This job leaves the file to it. "
        "Run this job again later if the file still needs it"
    )


def left_reason(activity: str) -> str:
    """The reason the Files panel shows for a file left to a paused job."""
    return f"Another job is {activity} and is paused"
