"""Check one file: read it whole and play it through at the same time, in one visit."""

from __future__ import annotations

import contextlib
import math
import os
import threading
import time
from collections.abc import Callable

from ..markers.freeze import Freeze
from ..markers.probe import ProbeError, ffprobe_path_for, probe_media
from .decode import DecodeCancelled, decode_file
from .scan import DAMAGED, OK, READ_ERROR, SUSPECT, TRUNCATED, ZeroRuns, read_structure, scan_file

NOT_PLAYED, PLAYS, FEW_ERRORS, ERRORS = "", "ok", "few_errors", "errors"
# Not decoded: the read already found the file damaged, cut or unreadable.
SKIPPED = "skipped"
FILE_LABEL = {
    OK: "Complete",
    SUSPECT: "Possible gaps",
    DAMAGED: "Missing data",
    TRUNCATED: "Cut short",
    READ_ERROR: "Unreadable",
}
VIDEO_LABEL = {
    NOT_PLAYED: "Not checked yet",
    PLAYS: "Plays",
    FEW_ERRORS: "A few errors",
    ERRORS: "Errors",
    SKIPPED: "Not needed",
}
DATA_BAD = (DAMAGED, TRUNCATED, READ_ERROR)
# From this many decoder messages on, the damage is taken for real; fewer can be a quirk of how the file was made.
MANY_ERRORS = 20
# A file whose playback ends this much before its declared length is cut inside its container.
SHORT_SHARE = 0.9
SHORT_MIN_S = 60.0

PHASE_READ = "Reading the file"
PHASE_PLAY = "Checking the video"


def clock(seconds: float) -> str:
    """Seconds as ``h:mm:ss`` or ``m:ss``."""
    minutes, rest = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{rest:02d}" if hours else f"{minutes}:{rest:02d}"


def _falls_short(seconds: float, duration: float) -> bool:
    return duration - seconds > SHORT_MIN_S and seconds < duration * SHORT_SHARE


def _length(ffmpeg: str, path: str, declared: float, played: float) -> float:
    """The length to judge playback against, 0 when unknown.

    A subtitle track can stretch what the container declares far past the picture and the sound, so a file that seems
    to end early is measured by those.
    """
    if not math.isfinite(declared):
        return 0.0
    if _falls_short(played, declared):
        try:
            measured = probe_media(path, ffprobe=ffprobe_path_for(ffmpeg)).duration_ms
        except ProbeError:
            return declared
        return min(declared, measured / 1000) if measured else declared
    return declared


_GPU_NAMES = {"nvidia": "NVIDIA", "intel": "Intel", "apple": "Apple"}


def _where(first_s: float | None, last_s: float | None) -> str:
    first, last = clock(first_s or 0), clock(last_s or 0)
    return f"near {first}" if first == last else f"between {first} and {last}"


def classify_video(decoded: dict, duration: float) -> tuple[str, str]:
    """Return ``(state, reason)`` from what decoding the file reported.

    Args:
        decoded: ``decode_file``'s evidence.
        duration: The length the container declares, 0 when unknown.
    """
    errors, seconds = decoded["errors"], decoded["seconds"]
    if seconds <= 0:
        return ERRORS, "nothing in it could be played"
    if errors:
        where = _where(decoded["first_error_s"], decoded["last_error_s"])
        text = f"{errors:,} decoding {'error' if errors == 1 else 'errors'} {where}"
        return (ERRORS if errors >= MANY_ERRORS else FEW_ERRORS), text
    if decoded["returncode"]:
        return ERRORS, f"playback stops at {clock(seconds)}"
    if _falls_short(seconds, duration):
        return ERRORS, f"a picture or sound track ends at {clock(seconds)} of {clock(duration)}"
    if wrong := decoded.get("gpu_only"):
        # However many frames a GPU decodes wrong, the file's data is intact, so it is never more than a notice.
        frames = wrong["frames"]
        one = frames == 1
        gpu = f"the {_GPU_NAMES[wrong['gpu']]} GPU" if wrong.get("gpu") in _GPU_NAMES else "a GPU"
        return FEW_ERRORS, (
            f"{gpu} decodes {frames:,} {'frame' if one else 'frames'} wrong {_where(wrong['first_s'], wrong['last_s'])}"
            f" that the CPU decodes without errors: the file's data is intact, and a transcode or player that uses that"
            " GPU may show a glitch there"
        )
    return PLAYS, ""


def _skipped(detail: dict) -> dict:
    """The video result of a file whose read already found it damaged: decoding it would tell nothing new."""
    if detail["state"] == READ_ERROR:
        return {"state": ERRORS, "reason": "the disk couldn't read all of it"}
    return {"state": SKIPPED, "reason": ""}


def _declared(path: str) -> dict:
    """The container's own size and length, from a few small reads."""
    try:
        with open(path, "rb") as handle:
            return read_structure(handle, os.fstat(handle.fileno()).st_size, path)
    except OSError:
        return {"cut": False, "broken": "", "duration": 0.0}


def _forget(path: str) -> None:
    """Drop the file from the page cache once checked: a library's worth of films would fill the memory."""
    if not hasattr(os, "posix_fadvise"):
        return
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)


def decode_position(session: int, path: str) -> int | None:
    """How far into ``path`` the processes of a decode's session have read; None where there is no ``/proc``.

    The decode is told nothing about bytes, and its seconds map to bytes only roughly, so the kernel's own file
    offset is asked.
    """
    if not os.path.isdir("/proc"):
        return None
    target, furthest = os.path.realpath(path), None
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="ascii", errors="replace") as handle:
                fields = handle.read().rpartition(")")[2].split()
            if int(fields[3]) != session:
                continue
            for fd in os.listdir(f"/proc/{entry}/fd"):
                if os.readlink(f"/proc/{entry}/fd/{fd}") != target:
                    continue
                with open(f"/proc/{entry}/fdinfo/{fd}", encoding="ascii") as handle:
                    pos = int(handle.readline().split()[1])
                furthest = pos if furthest is None else max(furthest, pos)
        except (OSError, ValueError, IndexError):
            continue
    return furthest


class _Lockstep:
    """Keeps the read a little ahead of the decode, so the decode finds the file's bytes in memory.

    The file comes off the disk once and at most ``WINDOW`` of it is held in memory. The decode is held back where it
    would pass the read, or reach a run of zeros the read hasn't seen the end of: an Intel GPU hangs on a gap it
    reaches before the read has judged it.
    """

    WINDOW = 512 << 20
    # Kept behind the decode before it is dropped: a demuxer steps back a little now and then.
    BEHIND = 64 << 20
    # A decode this close to the end, well past the read, is reading an index there and comes back.
    INDEX_TAIL = 256 << 20
    MARGIN = 2 << 20
    WAIT_S = 0.05
    # ``/proc`` is walked at most this often.
    SAMPLE_S = 0.1

    def __init__(self, path: str, position: Callable[[int, str], int | None] | None = None) -> None:
        self.path = path
        self.read_at = 0
        self.size = 0
        self.zeros: ZeroRuns | None = None
        self.reading = True
        self.decoding = True
        self.stop = False
        self.damaged = threading.Event()
        self._position = position or decode_position
        self._session: int | None = None
        self._dropped = 0
        self._sampled: tuple[float, int | None] = (0.0, None)

    def started(self, pid: int) -> None:
        """A decode process started (the CPU after a GPU starts from the beginning again)."""
        self._session = pid
        self._sampled = (0.0, None)

    def decode_at(self) -> int | None:
        """How far the decode has read, None when unknown."""
        if self._session is None:
            return None
        now = time.monotonic()
        if now - self._sampled[0] >= self.SAMPLE_S:
            self._sampled = (now, self._position(self._session, self.path))
        return self._sampled[1]

    def _safe_until(self) -> int:
        """Where the bytes the read has judged end: an open run of zeros may yet turn out to be a gap."""
        open_at = self.zeros.open_at if self.zeros is not None else None
        return self.read_at if open_at is None else min(self.read_at, open_at)

    def _reading_index(self, pos: int) -> bool:
        return pos > self.read_at + self.MARGIN and pos >= self.size - self.INDEX_TAIL

    def decode_caught_up(self) -> bool:
        """Whether the decode must wait for the read."""
        if not (self.reading and self.decoding):
            return False
        pos = self.decode_at()
        return pos is not None and pos > self._safe_until() - self.MARGIN and not self._reading_index(pos)

    def read_too_far(self, done: int) -> bool:
        """Whether the read must wait for the decode."""
        if not self.decoding or self.damaged.is_set() or self.stop:
            return False
        pos = self.decode_at()
        # A decode held back at a run of zeros waits for the read, so the read can't wait for it.
        return pos is not None and done - pos > self.WINDOW and not self.decode_caught_up()

    def drop_behind(self, fd: int | None) -> None:
        """Let go of what both have passed."""
        if fd is None:
            return
        if self.decoding:
            pos = self.decode_at()
            if pos is None or self._reading_index(pos):
                return
            upto = min(pos, self.read_at) - self.BEHIND
        else:
            upto = self.read_at
        if upto - self._dropped >= self.BEHIND or (not self.decoding and upto > self._dropped):
            with contextlib.suppress(OSError):
                os.posix_fadvise(fd, self._dropped, upto - self._dropped, os.POSIX_FADV_DONTNEED)
            self._dropped = upto


def check_file(
    ffmpeg: str,
    path: str,
    *,
    detail: dict | None = None,
    gpu: str | None = None,
    gpu_device_path: str | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | Freeze | None = None,
    phase_callback: Callable[[str], None] | None = None,
    on_progress: Callable[[float, float, float], None] | None = None,
    nice_level: int = 10,
) -> dict:
    """Read ``path`` and decode it at the same time, unless ``detail`` already holds the read's result.

    The decode follows the read and stops once the read finds the file damaged, cut or unreadable; the read goes on
    to the end to find every place.

    Args:
        ffmpeg: The FFmpeg to decode with.
        path: The video.
        detail: An earlier ``scan_file`` result of the file as it is now.
        gpu: The worker's GPU type, None on a CPU worker.
        gpu_device_path: ``cuda:<index>`` or a ``/dev/dri`` render node.
        cancel_check: True once the job is cancelled.
        pause_check: True while the work must stop where it is.
        phase_callback: Told each step's name.
        on_progress: ``(percent, done, total)`` of the current step.
        nice_level: FFmpeg's nice increment.

    Returns:
        ``{"detail": scan result, "video": decode result with "state" and "reason"}``.

    Raises:
        DecodeCancelled: The job was cancelled.
        DecodeError: FFmpeg couldn't run; it says nothing about the file.
        FileChanged: The file changed while it was being read.
        OSError: The file couldn't be opened.
    """
    freeze = Freeze.of(pause_check)
    name = os.path.basename(path)

    def cancelled() -> bool:
        return bool(cancel_check and cancel_check())

    def report(done: float, total: float) -> None:
        if on_progress and total > 0:
            on_progress(min(100.0, done / total * 100), done, total)

    def phase(step: str) -> None:
        if phase_callback:
            phase_callback(step)

    def decode(**kwargs) -> dict:
        return decode_file(ffmpeg, path, gpu=gpu, gpu_device_path=gpu_device_path, nice_level=nice_level, **kwargs)

    def finish(detail: dict, decoded: dict | None) -> dict:
        if decoded is None:
            return {"detail": detail, "video": _skipped(detail)}
        state, reason = classify_video(decoded, _length(ffmpeg, path, detail["duration"], decoded["seconds"]))
        return {"detail": detail, "video": {**decoded, "state": state, "reason": reason}}

    if cancelled():
        raise DecodeCancelled(f"Check of {name} cancelled")
    try:
        if detail is not None:
            if detail["state"] in DATA_BAD:
                return {"detail": detail, "video": _skipped(detail)}
            phase(PHASE_PLAY)
            decoded = decode(
                cancel_check=cancel_check,
                pause_check=freeze,
                on_progress=lambda seconds: report(seconds, detail["duration"]),
            )
            return finish(detail, decoded)

        declared = _declared(path)
        if declared["cut"] or declared["broken"]:
            phase(PHASE_READ)
            read = scan_file(path, tick=lambda done, total: _tick(done, total, freeze, cancelled, name, report))
            return finish(read, None)
        read, played = _together(path, name, freeze, cancelled, decode, phase, report, declared["duration"])
        if played is None and read["state"] not in DATA_BAD:
            # The read's early word and its verdict disagree, so the file is decoded on its own.
            phase(PHASE_PLAY)
            played = decode(
                cancel_check=cancel_check,
                pause_check=freeze,
                on_progress=lambda seconds: report(seconds, read["duration"]),
            )
        return finish(read, played)
    finally:
        _forget(path)


def _tick(
    done: int,
    total: int,
    freeze: Freeze,
    cancelled: Callable[[], bool],
    name: str,
    report: Callable[[float, float], None],
) -> None:
    freeze.hold(cancel_check=cancelled, name=name)
    if cancelled():
        raise DecodeCancelled(f"Check of {name} cancelled")
    report(done, total)


def _together(
    path: str,
    name: str,
    freeze: Freeze,
    cancelled: Callable[[], bool],
    decode: Callable[..., dict],
    phase: Callable[[str], None],
    report: Callable[[float, float], None],
    duration: float,
) -> tuple[dict, dict | None]:
    """Read the file in a thread of its own, a little ahead of the decode; ``(detail, decoded or None)``."""
    lock = _Lockstep(path)
    outcome: dict = {}
    fd = None
    if hasattr(os, "posix_fadvise"):
        with contextlib.suppress(OSError):
            fd = os.open(path, os.O_RDONLY)

    def alone(done: float, total: float) -> None:
        if not lock.decoding:
            report(done, total)

    def stopped() -> bool:
        return lock.stop or cancelled()

    def tick(done: int, total: int) -> None:
        _tick(done, total, freeze, stopped, name, alone)
        lock.read_at, lock.size = done, total
        lock.drop_behind(fd)
        while lock.read_too_far(done):
            _tick(done, total, freeze, stopped, name, lambda *_: None)
            time.sleep(lock.WAIT_S)

    def read() -> None:
        try:
            lock.zeros = ZeroRuns()
            outcome["detail"] = scan_file(
                path, keep_cached=True, tick=tick, on_damage=lock.damaged.set, zeros=lock.zeros
            )
        except BaseException as exc:  # handed to the caller's thread
            outcome["error"] = exc
        finally:
            lock.reading = False

    reader = threading.Thread(target=read, daemon=True, name="integrity-read")
    decoded = None
    try:
        phase(PHASE_PLAY)
        reader.start()
        try:
            decoded = decode(
                cancel_check=lambda: cancelled() or lock.damaged.is_set() or "error" in outcome,
                pause_check=Freeze(lambda: freeze() or lock.decode_caught_up(), log=freeze),
                on_progress=lambda seconds: report(seconds, duration),
                on_start=lock.started,
            )
        except DecodeCancelled:
            if cancelled():
                raise
        finally:
            if reader.is_alive() and not lock.stop:
                phase(PHASE_READ)
            lock.decoding = False
        reader.join()
    except BaseException:
        lock.stop = True
        reader.join()
        raise
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["detail"], decoded
