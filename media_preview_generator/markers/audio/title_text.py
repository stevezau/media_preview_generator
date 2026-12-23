"""The words on screen during a short opening: a title sequence shows the show's name, a studio or network logo doesn't.

Read with the credits reader's text detection, on the worker's device, at two frames a second: a title card is often up
for a second or less.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence

import numpy as np
from loguru import logger

from ..credits import credit_words, frames
from ..freeze import Freeze
from ..progress import WorkerProgress

FPS = 2
# 640x360: the smallest frame title cards read well at.
SCALE = 2
# The card can come right after the music ends (Here We Go S01E01's by half a second, Citadel S02E03's by a second).
PAST_END_S = 2.0


def read_opening(
    path: str,
    end_s: float,
    *,
    ffmpeg: str,
    gpu: str | None,
    gpu_device_path: str | None,
    read_text: Callable[[np.ndarray], list[list[str]]],
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | Freeze | None = None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    progress_callback: WorkerProgress | None = None,
) -> list[list[str]]:
    """The words on each frame from the file's start to ``PAST_END_S`` past an opening's end.

    Args:
        path: The media file (read only).
        end_s: Where the opening ends, in seconds from the file's start.
        ffmpeg: ffmpeg binary.
        gpu: The worker's GPU type, None on a CPU worker. A decode that fails there is run again on the CPU.
        gpu_device_path: The worker's device.
        read_text: The words on each of (n, H, W) uint8 luma planes (``TextDetectorPool.read_text``).
        cancel_check: True once the job is cancelled.
        pause_check: As :func:`frames.run_decode`.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads``.
        fallback_callback: Told why, when the GPU decode fell back to the CPU.
        progress_callback: The worker row's progress callback.

    Returns:
        One frame's text per frame, one entry per line found on it.

    Raises:
        Everything :func:`frames.decode_rows` and ``read_text`` raise, but a GPU's own decode failure.
    """

    def decoded(device: str | None, device_path: str | None, threads: int | None) -> list[list[str]]:
        words: list[list[str]] = []

        def read(planes: np.ndarray) -> list[tuple]:
            words.extend(read_text(planes))
            return [()] * len(planes)

        frames.decode_rows(
            path, ffmpeg=ffmpeg, start_s=0.0, length_s=end_s + PAST_END_S, keyframes_only=False, fps=FPS, gpu=device,
            gpu_device_path=device_path, detect_boxes=read, cancel_check=cancel_check, start_time_s=0.0, scale=SCALE,
            pause_check=pause_check, ffmpeg_threads=threads, progress_callback=progress_callback,
        )  # fmt: skip
        return words

    try:
        return decoded(gpu, gpu_device_path, ffmpeg_threads)
    except frames.GpuDecodeError as exc:
        if gpu is None:
            raise
        reason = f"Couldn't read the opening of {os.path.basename(path)} on the GPU and read it on the CPU: {exc}"
        logger.info(reason)
        if fallback_callback is not None:
            fallback_callback(reason)
    return decoded(None, None, None)


def shows_name(words: Sequence[Sequence[str]], path: str, original_title: str | None = None) -> bool:
    """Whether a frame shows the show's name and nothing else. A frame with other words beside it doesn't count: a
    channel's promo or a "previously on" card names the show too.

    Args:
        words: :func:`read_opening`'s.
        path: The episode, whose folder and file name give the show's name.
        original_title: Its original-language title, when known.

    Returns:
        True when one does.
    """
    keys = credit_words.title_keys(path) | credit_words.title_keys_of(original_title)
    return any(credit_words.shows_title(lines, keys) for lines in words)
