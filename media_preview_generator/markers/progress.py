"""Progress of a file on the worker's row, for Intro & Credits, loudness analysis and voice activity: one bar for the
file, and the running FFmpeg step's own speed and ETA. Also the reader of ffmpeg's ``-progress`` output."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from typing import IO

from loguru import logger

# Media seconds per wall second are not trusted before this much wall time has passed: the first reading is noise.
_MIN_ELAPSED_S = 0.5
# Nor for a step this short (a single frame is read from one second of video): most of its time is FFmpeg starting, so
# its speed says "0.5x" however fast the file goes.
_MIN_SPEED_WINDOW_S = 5.0

WorkerProgress = Callable[[float, float, float, "str | None", "float | None"], None]
# ``make(total_s, clock)``: a step's StepProgress once the caller knows the window and the clock that leaves paused
# time out; None when nothing is to be reported.
StepFactory = Callable[[float, Callable[[], float]], "StepProgress | None"]


class FileProgress:
    """A ``WorkerProgress`` that puts a file's steps end to end on one bar, which only moves forward.

    What a file needs is only known once it is done. So each source that reads the file (for loudness analysis, each
    server it is read for) gets an even share of the bar that is left when its turn comes, and each of its steps fills
    ``step_fills`` of what is left of that share.
    """

    def __init__(self, callback: WorkerProgress, *, step_fills: float = 0.5) -> None:
        """
        Args:
            callback: The worker's progress callback, given the file's percent and the step's own other values.
            step_fills: Half, as more steps may follow. 1.0 for percents that already cover the whole share: only a
                part read once more follows, and the bar goes on from where it was.
        """
        self._callback = callback
        self._step_fills = step_fills
        self._at = 0.0
        self._share_end = 100.0
        self._step_start = 0.0
        self._step_percent = 0.0

    def next_source(self, later: int) -> None:
        """Start the share of a source about to read the file, ``later`` others perhaps reading it after this one."""
        self._share_end = self._at + (100.0 - self._at) / (later + 1)
        self._step_start, self._step_percent = self._at, 0.0

    def __call__(
        self, percent: float, done_s: float, total_s: float, speed: str | None, remaining_s: float | None
    ) -> None:
        percent = min(max(percent, 0.0), 100.0)
        if percent < self._step_percent:  # the next step, or this one once more
            self._step_start = self._at
        self._step_percent = percent
        self._at = self._step_start + (self._share_end - self._step_start) * self._step_fills * percent / 100.0
        self._callback(self._at, done_s, total_s, speed, remaining_s)

    def finish(self) -> None:
        """Fill the bar once nothing is left to read. A file that needed no step never had one."""
        if 0 < self._at < 100:
            StepProgress(self._callback, total_s=1.0).update(1.0)


def one_of(callback: WorkerProgress | None, n: int, total: int) -> WorkerProgress | None:
    """``callback`` for run ``n`` (1-based) of ``total`` that together are one step."""
    if callback is None:
        return None
    return lambda percent, *step: callback((n - 1 + percent / 100.0) / total * 100.0, *step)


class StepProgress:
    """Turns "this many seconds of the step's window are done" into the step's percent, speed and ETA. One per FFmpeg
    run."""

    def __init__(
        self, callback: WorkerProgress, *, total_s: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """
        Args:
            callback: Told the step's ``(percent, done_s, total_s, speed, remaining_s)``.
            total_s: Seconds of media the step covers.
            clock: Wall clock for the computed speed; a paused job's ``Freeze.clock`` keeps paused time out of it.
        """
        self._callback = callback
        self._total_s = total_s
        self._clock = clock
        self._started = clock()
        self._warned = False

    @classmethod
    def maybe(
        cls, callback: WorkerProgress | None, total_s: float | None, *, clock: Callable[[], float] = time.monotonic
    ) -> StepProgress | None:
        """A ``StepProgress``, or None when there is no callback or the step's length is unknown, so callers pass
        ``progress=StepProgress.maybe(...)`` on without a branch."""
        if callback is None or total_s is None or not math.isfinite(total_s) or total_s <= 0:
            return None
        return cls(callback, total_s=total_s, clock=clock)

    def update(self, done_s: float) -> None:
        """Report ``done_s`` seconds done.

        The speed is always this step's own, from its clock: ffmpeg's ``speed=`` counts the time a pause stopped it.

        A failing callback is logged once and swallowed: progress must never fail a file.
        """
        done_s = min(max(done_s, 0.0), self._total_s)
        elapsed = self._clock() - self._started
        measurable = self._total_s >= _MIN_SPEED_WINDOW_S and elapsed >= _MIN_ELAPSED_S
        speed = done_s / elapsed if measurable and done_s > 0 else None
        remaining = (self._total_s - done_s) / speed if speed else None
        try:
            self._callback(
                done_s / self._total_s * 100.0,
                done_s,
                self._total_s,
                f"{speed:.1f}x" if speed else None,
                remaining,
            )
        except Exception as exc:
            if not self._warned:
                self._warned = True
                logger.warning(
                    "Intro & Credits progress callback failed (further failures this step not logged): {}", exc
                )


def _parse_progress_seconds(value: str) -> float | None:
    """ffmpeg's ``out_time_us``/``out_time_ms`` (both microseconds) as seconds; None for ``N/A`` or junk."""
    try:
        seconds = int(value) / 1_000_000
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def _parse_progress_speed(value: str) -> float | None:
    """ffmpeg's ``speed=1.4x`` as 1.4; None for ``N/A`` or junk."""
    try:
        speed = float(value.strip().removesuffix("x"))
    except ValueError:
        return None
    return speed if math.isfinite(speed) and speed > 0 else None


def read_progress(stream: IO[bytes], on_progress: Callable[[float, float | None], None] | None) -> None:
    """Drain ffmpeg's ``-progress`` output to its end, reporting each block (``progress=`` line) once.

    Reading to the end matters even with no callback: an undrained pipe would block ffmpeg.

    Args:
        stream: ffmpeg's stdout (binary).
        on_progress: Called with (seconds of audio processed, speed as a multiple of real time or None).
    """
    seconds: float | None = None
    speed: float | None = None
    warned = False
    for raw in stream:
        key, _, value = raw.decode("utf-8", errors="replace").strip().partition("=")
        if key in ("out_time_us", "out_time_ms"):
            seconds = _parse_progress_seconds(value)
        elif key == "speed":
            speed = _parse_progress_speed(value)
        elif key == "progress" and on_progress is not None and seconds is not None:
            try:
                on_progress(seconds, speed)
            except Exception as exc:
                if not warned:
                    warned = True
                    logger.warning("ffmpeg progress callback failed (further failures this run not logged): {}", exc)
