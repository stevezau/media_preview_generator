"""The file check job kind: which files still need a check (check stage), checking them (workers), and the job runner.

It runs on the shared job runner of ``audio_jobs.runner`` (``AudioJobKind``), as voice activity does, but asks no
server's database anything: results live in this app's own ``integrity.db``.
"""

from __future__ import annotations

import os
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import Any

from loguru import logger

from ..audio_jobs.kind import FAILED, FILE_NOT_FOUND, SOURCE_GONE, AudioJobKind
from ..audio_jobs.runner import audio_handlers, create_kind_job, run_kind_job, start_kind_job_async
from ..job_kinds import JOB_KIND_INTEGRITY, ItemOutcome, KindHandlers
from ..loudness.settings import DEFAULT_KINDS
from ..markers.job_log import display_name, titled, write_line
from ..nodes import remote_ops
from ..nodes.executor import current_placement
from ..processing.types import ProcessableItem
from ..servers.base import Library, ServerConfig
from ..web.jobs import get_job_manager
from .check import ERRORS, FEW_ERRORS, FILE_LABEL, PHASE_READ, check_file
from .decode import DecodeError
from .scan import DAMAGED, OK, READ_ERROR, SUSPECT, TRUNCATED, FileChanged
from .store import IntegrityStore

LABEL = "File check"
OK_KEY = "integrity_ok"
UP_TO_DATE = "integrity_up_to_date"
PROBLEMS = "integrity_problems"
SUSPECT_KEY = "integrity_suspect"
CHANGED = "integrity_changed"
# The shared runner asks every kind for these two; a file check never gives them.
_NOT_IN_LIBRARY = "integrity_not_in_library"
_SKIPPED = "integrity_skipped"
OUTCOME_KEYS = (OK_KEY, UP_TO_DATE, PROBLEMS, SUSPECT_KEY, CHANGED, FILE_NOT_FOUND, SOURCE_GONE, FAILED)


def db_path() -> str:
    """Where the results live: ``<CONFIG_DIR>/integrity.db``."""
    return os.path.join(os.environ.get("CONFIG_DIR", "/config"), "integrity.db")


@dataclass
class IntegrityContext:
    """What every item of one file check job shares."""

    ffmpeg: str
    freeze_check: Callable[[], bool] | None = None
    # Results from before this time are checked again: when the job was created, for a job that checks every file again.
    since: float = 0.0


def _make_context(
    *, ffmpeg: str, freeze_check: Any, redo_older: bool, created_at: str | None = None, **_unused: Any
) -> IntegrityContext:
    since = 0.0
    if redo_older:
        since = datetime.fromisoformat(created_at).timestamp() if created_at else time.time()
    return IntegrityContext(ffmpeg=ffmpeg, freeze_check=freeze_check, since=since)


def verdict(detail: dict, video: dict) -> ItemOutcome:
    """The file's outcome on the job from both results."""
    notes = []
    if detail["state"] != OK:
        notes.append(f"{FILE_LABEL[detail['state']]}: {detail['reason']}")
    if video.get("reason"):
        notes.append(f"Playback: {video['reason']}")
    if detail["state"] in (DAMAGED, TRUNCATED, READ_ERROR) or video["state"] == ERRORS:
        key = PROBLEMS
    elif detail["state"] == SUSPECT or video["state"] == FEW_ERRORS:
        key = SUSPECT_KEY
    else:
        key = OK_KEY
    return ItemOutcome(key, "; ".join(notes))


def _saved(path: str, since: float = 0.0) -> tuple[dict | None, dict | None]:
    info = os.stat(path)
    with IntegrityStore(db_path()) as store:
        return store.get(path, info.st_size, info.st_mtime_ns, since)


class _Pace:
    """A step's speed and time left, from how far it got in the last while.

    Measured here because neither the file reader nor the NVIDIA decoder reports a speed, and a node sends only
    how far it is.
    """

    WINDOW_S = 20.0
    MIN_S = 2.0
    # No report for this long is a pause, which says nothing about the speed.
    GAP_S = 15.0

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._step = ""
        self._seen: deque[tuple[float, float]] = deque()

    def step(self, name: str) -> None:
        """A step began: its units and speed are its own."""
        if name != self._step:
            self._step = name
            self._seen.clear()

    def at(self, done: float, total: float) -> tuple[str, float]:
        """``(speed, seconds left)`` once ``done`` of ``total`` is reached; "0.0x" while there is nothing to say."""
        now = self._clock()
        if self._seen and (now - self._seen[-1][0] > self.GAP_S or done < self._seen[-1][1]):
            self._seen.clear()
        self._seen.append((now, done))
        while now - self._seen[0][0] > self.WINDOW_S and len(self._seen) > 2:
            self._seen.popleft()
        elapsed, advanced = now - self._seen[0][0], done - self._seen[0][1]
        if elapsed < self.MIN_S or advanced <= 0:
            return "0.0x", 0.0
        rate = advanced / elapsed
        speed = f"{rate / 1e6:.0f} MB/s" if self._step == PHASE_READ else f"{rate:.1f}x"
        return speed, max(0.0, total - done) / rate


def check_item(item: ProcessableItem, *, ctx: IntegrityContext) -> ItemOutcome | None:
    """Check stage: settle a file checked earlier as it is now; None sends it to a worker."""
    path = item.canonical_path
    try:
        detail, video = _saved(path, ctx.since)
    except OSError:
        with IntegrityStore(db_path()) as store:
            store.forget_missing(path)
        write_line(f"{display_name(path)}: not on disk")
        return ItemOutcome(FILE_NOT_FOUND, "Not on disk")
    # A place the disk couldn't read may have been a share that dropped, so it is read again.
    if detail is None or video is None or detail["state"] == READ_ERROR:
        return None
    outcome = verdict(detail, video)
    return ItemOutcome(UP_TO_DATE, "Already checked") if outcome.outcome_key == OK_KEY else outcome


def process_item(
    item: ProcessableItem,
    *,
    ctx: IntegrityContext,
    gpu: str | None = None,
    gpu_device_path: str | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    phase_callback: Callable[[str], None] | None = None,
    progress_callback: Callable[..., None] | None = None,
    **_ignored: Any,
) -> ItemOutcome:
    """Check the file on this worker (or its node) and keep the result."""
    path = item.canonical_path
    title = display_name(path)

    pace = _Pace()

    def on_phase(name: str) -> None:
        pace.step(name)
        if phase_callback is not None:
            phase_callback(name)

    def on_progress(percent: float, done: float, total: float) -> None:
        if progress_callback is None:
            return
        try:
            progress_callback(percent, done, total, *pace.at(done, total))
        except Exception as exc:  # a display error must not lose a finished check
            logger.warning("File check progress callback failed: {}", exc)

    try:
        before = os.stat(path)
        detail = _saved(path, ctx.since)[0]
        if detail is not None and detail["state"] == READ_ERROR:
            detail = None
        run = remote_ops.integrity_check if current_placement() else check_file
        result = run(
            ctx.ffmpeg,
            path,
            detail=detail,
            gpu=gpu,
            gpu_device_path=gpu_device_path,
            cancel_check=cancel_check,
            pause_check=ctx.freeze_check or pause_check,
            phase_callback=on_phase,
            on_progress=on_progress,
        )
        info = os.stat(path)
        if (info.st_size, info.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise FileChanged(path)
        # A node's mount can round the time differently, and the next job looks the result up by this one.
        result["detail"].update(size=info.st_size, mtime_ns=info.st_mtime_ns)
    except FileChanged:
        write_line(titled(title, "The file changed during the check"))
        return ItemOutcome(CHANGED, "The file changed during the check")
    except DecodeError as exc:
        return ItemOutcome(FAILED, str(exc))
    except OSError as exc:
        return ItemOutcome(FAILED, f"Couldn't read {title}: {exc.strerror or exc}")
    with IntegrityStore(db_path()) as store:
        store.save(path, result["detail"], result["video"])
        store.forget_missing(path)
    outcome = verdict(result["detail"], result["video"])
    write_line(titled(title, outcome.message or "No problems found"))
    return outcome


def kind_handlers(
    ctx: IntegrityContext,
    *,
    active_files_callback: Callable[[str, bool], None] | None = None,
    completion_ledger: Any = None,
) -> KindHandlers:
    """The file check kind's handlers for one job."""
    return audio_handlers(
        ctx,
        check=lambda item, **kwargs: check_item(item, **kwargs),
        process=lambda item, **kwargs: process_item(item, **kwargs),
        outcome_keys=OUTCOME_KEYS,
        check_label="Looking for files to check…",
        check_worker_label="File check",
        active_files_callback=active_files_callback,
        completion_ledger=completion_ledger,
    )


def checked_libraries(server: ServerConfig) -> list[Library]:
    """The movie and TV libraries of a server, whatever its other features are set to."""
    return [library for library in server.libraries if library.kind in DEFAULT_KINDS]


def run_integrity_job(job_id: str) -> None:
    """Run or resume one file check job."""
    queued = get_job_manager().get_job(job_id)
    created_at = queued.created_at if queued is not None else None
    run_kind_job(job_id, replace(INTEGRITY_KIND, make_context=partial(_make_context, created_at=created_at)))


def start_integrity_job_async(job_id: str, config_overrides: dict | None = None) -> None:
    """Start the file check job on a daemon thread."""
    start_kind_job_async(job_id, INTEGRITY_KIND, config_overrides)


def create_integrity_job(**kwargs: Any) -> Any:
    """Create and start a file check job; takes ``create_kind_job``'s arguments (``redo_older`` checks every file
    again)."""
    return create_kind_job(INTEGRITY_KIND, **kwargs)


INTEGRITY_KIND = AudioJobKind(
    kind=JOB_KIND_INTEGRITY,
    label=LABEL,
    noun="file check",
    written=OK_KEY,
    up_to_date=UP_TO_DATE,
    waiting=CHANGED,
    not_in_library=_NOT_IN_LIBRARY,
    skipped=_SKIPPED,
    enabled=lambda server: True,
    libraries=lambda server: checked_libraries(server),
    pick_ffmpeg=lambda configured: configured,
    make_context=_make_context,
    check_item=lambda *args, **kwargs: check_item(*args, **kwargs),
    handlers=lambda *args, **kwargs: kind_handlers(*args, **kwargs),
    create=lambda *args, **kwargs: create_integrity_job(*args, **kwargs),
    start=lambda *args, **kwargs: start_integrity_job_async(*args, **kwargs),
    run=lambda job_id: run_integrity_job(job_id),
    waiting_text="changed during the check",
)
