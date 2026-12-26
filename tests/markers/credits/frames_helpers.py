"""A scripted ffmpeg's arguments, process checks and fixtures shared by the frame tests."""

from __future__ import annotations

import threading

import numpy as np

from tests.helpers.waiting import wait_for
from tests.markers.fakes import process_state as _state

FF = "/usr/lib/jellyfin-ffmpeg/ffmpeg"


MOVIE = "/media/Movie (2020)/Movie.mkv"


# What _detector answers for a bright frame: three boxes, each at its own place in the 320x180 frame.
BRIGHT_BOXES = ((40, 24, 128, 44), (41, 55, 130, 75), (44, 85, 133, 105))


def _detector(calls: list[np.ndarray]):
    def detect(planes: np.ndarray) -> list[tuple[tuple[int, int, int, int], ...]]:
        calls.append(planes.copy())
        return [BRIGHT_BOXES if p[0, 0] > 200 else () for p in planes]

    return detect


def _gone(pid: int) -> bool:
    """The process is dead: no ``/proc`` entry, or a zombie nobody has reaped yet (a pid can be reused, a state
    can't)."""
    try:
        return _state(pid) == "Z"
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return True


def _assert_gone(pid_file, *, within_s: float = 0.0) -> None:
    """The process was killed by the time ``run_decode`` returned (a group kill reaches a grandchild a moment later)."""
    pid = int(pid_file.read_text())
    wait_for(lambda: _gone(pid), timeout=within_s, what=f"pid {pid} to be gone")


def _reapers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "credits-frames-reaper"]
