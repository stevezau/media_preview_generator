"""The words on screen during a short opening: a title sequence shows the show's name, a studio or network logo doesn't.

Read with the credits reader's text detection, on the worker's device, at two frames a second: a title card is often up
for a second or less.
"""

from __future__ import annotations

import functools
import os
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any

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
MISREAD_MIN_CHARS = 8
# Text up this long while the name isn't is a channel's mark ("BBC THREE"). A promo's words come and go with the name.
MARK_MIN_S = 3.0


def read_opening(
    path: str,
    end_s: float,
    *,
    ffmpeg: str,
    gpu: str | None,
    gpu_device_path: str | None,
    gpu_worker: bool,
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
        gpu_worker: Whether a GPU worker asks, whichever device the decode ends up on (``TextDetectorPool.read_text``).
        cancel_check: True once the job is cancelled.
        pause_check: As :func:`frames.run_decode`.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads``.
        fallback_callback: Told why, when the GPU decode or the text detection fell back to the CPU.
        progress_callback: The worker row's progress callback.

    Returns:
        One frame's text per frame, one entry per line found on it.

    Raises:
        Everything :func:`frames.decode_rows` and ``TextDetectorPool.read_text`` raise, but a GPU's own decode failure.
    """
    from ..credits.textdet_helper import get_textdet_pool

    read_text = functools.partial(
        get_textdet_pool().read_text,
        gpu=gpu,
        gpu_device_path=gpu_device_path,
        gpu_worker=gpu_worker,
        on_cpu=fallback_callback,
        cancel_check=cancel_check,
    )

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
        reason = f"Couldn't read the opening of {os.path.basename(path)} on the GPU, so reading it on the CPU: {exc}"
        logger.info(reason)
        if fallback_callback is not None:
            fallback_callback(reason)
    return decoded(None, None, None)


def name_shown_at(words: Sequence[Sequence[str]], path: str, original_title: str | None = None) -> list[float]:
    """When the show's name is on screen and nothing else is. A frame with other words beside it doesn't count: a
    channel's promo or a "previously on" card names the show too. A channel's own mark in the corner
    (:data:`MARK_MIN_S`) is left out, and one letter may be misread.

    Args:
        words: :func:`read_opening`'s.
        path: The episode, whose folder and file name give the show's name.
        original_title: Its original-language title, when known.

    Returns:
        Those frames' times, in seconds into the file.
    """
    names = credit_words.title_keys(path) | credit_words.title_keys_of(original_title)
    frames_read = [[credit_words.title_key(line) for line in lines] for lines in words]
    nameless = [lines for lines in frames_read if not any(_reads_as(line, name) for line in lines for name in names)]
    seen_on = Counter(line for lines in nameless for line in set(lines))
    marks = {
        line for line, count in seen_on.items() if count >= MARK_MIN_S * FPS and not any(line in name for name in names)
    }
    cards = ["".join(line for line in lines if line not in marks) for lines in frames_read]
    return [frame / FPS for frame, card in enumerate(cards) if any(_reads_as(card, name) for name in names)]


def _reads_as(card: str, name: str) -> bool:
    """Whether a card's letters are a name's, but for one in a name long enough to know by the rest ("JEDPARDY")."""
    if card == name:
        return True
    misread = sum(a != b for a, b in zip(card, name, strict=False))
    return len(card) == len(name) >= MISREAD_MIN_CHARS and misread == 1


def look_for_name(
    path: str, end_s: float, *, ffmpeg: str, original_title: str | None, **how: Any
) -> list[float] | None:
    """When an opening shows the show's name (:func:`name_shown_at`), read on the worker's device or its node.

    Args:
        path: The episode (read only).
        end_s: Where the opening ends, in seconds from the file's start.
        ffmpeg: ffmpeg binary.
        original_title: The show's original-language title, when known.
        **how: The rest of :func:`read_opening`'s arguments.

    Returns:
        The times, none when it doesn't; None when the frames can't be read now.

    Raises:
        frames.DecodeCancelledError: Cancelled, or the app is shutting down.
    """
    from ...nodes import remote_ops
    from ...nodes.executor import current_placement
    from ..credits.textdet_helper import TextDetCancelledError, TextDetShuttingDownError, TextDetUnavailableError

    try:
        if current_placement() is not None:
            words = remote_ops.read_opening(path, end_s, **how)
        else:
            words = read_opening(path, end_s, ffmpeg=ffmpeg, **how)
    except (TextDetCancelledError, TextDetShuttingDownError) as exc:
        raise frames.DecodeCancelledError(str(exc)) from exc
    except (frames.FrameDecodeError, TextDetUnavailableError) as exc:
        cancel_check = how.get("cancel_check")
        if cancel_check and cancel_check():
            raise frames.DecodeCancelledError("cancelled") from exc
        logger.info("Couldn't look for the show's name in {}: {}", os.path.basename(path), exc)
        return None
    return name_shown_at(words, path, original_title)
