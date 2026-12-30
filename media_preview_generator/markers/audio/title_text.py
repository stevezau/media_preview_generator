"""The words on screen during a short opening: a title sequence shows the show's name, a studio or network logo doesn't.

Read with the credits reader's text detection, on the worker's device, at two frames a second: a title card is often up
for a second or less.
"""

from __future__ import annotations

import functools
import os
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Sequence
from pathlib import PurePath
from typing import Any, NamedTuple

import numpy as np
from loguru import logger

from ...media.ffprobe import ProbeError, StreamStarts, ffprobe_path_for, stream_starts
from ...subprocesses.freeze import Freeze
from ..credits import credit_words, frames
from ..progress import WorkerProgress
from . import gpu_decode

FPS = 2
# 640x360: the smallest frame title cards read well at.
SCALE = 2
# The card can come right after the music ends (Here We Go S01E01's by half a second, Citadel S02E03's by a second).
PAST_END_S = 2.0
# The fewest letters a name needs to be told from part of it, or with one letter misread. A convention.
MISREAD_MIN_CHARS = 8
# How much of the show's name, or of the episode's, a card must read: a logo's small or slanted words are missed ("bug's
# life" of "A Real Bug's Life"), and an episode's card can leave some out ("GHOULS" of "The Ghouls").
NAME_SHARE = 0.6
# Text up this long while the name isn't is a channel's mark ("BBC THREE"). A promo's words come and go with the name.
MARK_MIN_S = 3.0
# The name an episode's file gives it: what follows its number, up to a bracket or the release's resolution, source or
# codec, with the words that come just before those ("S02E03 - The Waldo Moment Bluray-1080p",
# "S02E01.Be.Right.Back.INTERNAL.HDTV.x264").
_RELEASE = (
    r"(?:[ ._-]+(?:proper|repack|internal|extended|uncut))*"
    r"[ ._-]+(?:\d{3,4}[ip]|web-?(?:dl|rip)|blu-?ray|(?:bd|br|dvd|hd)-?rip|[hsp]dtv|remux|[hx][ .]?26[45]|hevc|xvid)"
    r"(?![a-z0-9])"
)
_EPISODE_NAME = re.compile(rf"S\d+E\d+(?:[ ._-]*E\d+|-\d+)*[ ._-]+(.*?)(?={_RELEASE}|[\[({{]|$)", re.IGNORECASE)
_NUMBERED = re.compile(r"(?:episode|part|chapter)\d+")
# How a recap's card starts, as :func:`..credits.credit_words.title_key` leaves it, and how long around it the show's
# name is that card's too: its smaller words fade in later (The Night Agent).
RECAP_CARD_S = 2.0
_RECAP = re.compile("previously|wasbisher|bisherbei|precedemment|anteriormente|neiprecedenti")
# A channel's promo in front of the episode names more of its shows (FOX: "THE RESIDENT", then "9-1-1 LONE STAR" and
# "THE CLEANING LADY"): how many others it takes, how long before the first of them the show's own name is still the
# promo's, and the fewest letters of a name that is no everyday word.
PROMO_MIN_SHOWS = 2
PROMO_NAMED_BEFORE_S = 10.0
PROMO_NAME_MIN_CHARS = 6
EPISODE_NAME_MIN_CHARS = 5


class NameShown(NamedTuple):
    """The times of the frames with the show's name on them, in seconds into the file, with the episode's, and with a
    "Previously on" card."""

    alone: list[float]
    beside_others: list[float]
    episode: Sequence[float] = ()
    recap: Sequence[float] = ()

    def between(self, start_s: float, end_s: float) -> NameShown:
        """Those of these seconds only: a read can hold more of the file than was asked for."""
        return NameShown(*([time for time in times if start_s <= time <= end_s] for times in self))


class FramesRead(NamedTuple):
    """An opening's frames as read: the words on each, and each frame's time, seconds into the file (None when the
    times can't be told, from a node too old to send them for one: each is then counted from where the read starts)."""

    words: list[list[str]]
    times: list[float] | None = None


def read_opening(
    path: str,
    end_s: float,
    *,
    ffmpeg: str,
    start_s: float = 0.0,
    gpu: str | None,
    gpu_device_path: str | None,
    gpu_worker: bool,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | Freeze | None = None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    progress_callback: WorkerProgress | None = None,
) -> FramesRead:
    """The words on each frame from ``start_s`` to ``PAST_END_S`` past an opening's end.

    A video track can start later than the file does, so a frame's time is its own timestamp, not its number.

    Args:
        path: The media file (read only).
        end_s: Where the opening ends, in seconds from the file's start.
        ffmpeg: ffmpeg binary.
        start_s: Where to start reading: past the scene, for titles that follow one.
        gpu: The worker's GPU type, None on a CPU worker. A decode that fails there is run again on the CPU.
        gpu_device_path: The worker's device.
        gpu_worker: Whether a GPU worker asks, whichever device the decode ends up on (``TextDetectorPool.read_text``).
        cancel_check: True once the job is cancelled.
        pause_check: As :func:`frames.run_decode`.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads``.
        fallback_callback: Told why, when the GPU decode or the text detection fell back to the CPU.
        progress_callback: The worker row's progress callback.

    Returns:
        One frame's text per frame, one entry per line found on it, and when each frame is.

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

    starts = _starts(path, ffmpeg)
    # Copied off the GPU only after two frames a second are picked: every frame of a 4K file is a lot to copy.
    download_format = frames.surface_format(starts.pix_fmt, turned=starts.turned) if starts else None

    def decoded(device: str | None, device_path: str | None, threads: int | None) -> FramesRead:
        words: list[list[str]] = []

        def read(planes: np.ndarray) -> list[tuple]:
            words.extend(read_text(planes))
            return [()] * len(planes)

        rows = frames.decode_rows(
            path, ffmpeg=ffmpeg, start_s=start_s, length_s=end_s + PAST_END_S - start_s, keyframes_only=False, fps=FPS, gpu=device,
            gpu_device_path=device_path, detect_boxes=read, cancel_check=cancel_check,
            start_time_s=starts.container_s if starts else 0.0, scale=SCALE, download_format=download_format,
            pause_check=pause_check, ffmpeg_threads=threads, progress_callback=progress_callback,
        )  # fmt: skip
        times = [row[0] for row in rows]
        return FramesRead(words, times if starts is not None and len(times) == len(words) else None)

    return gpu_decode.decode_or_on_cpu(
        decoded,
        read="intro title read",
        path=path,
        gpu=gpu,
        gpu_device_path=gpu_device_path,
        ffmpeg_threads=ffmpeg_threads,
        row_message=f"Couldn't read the opening of {os.path.basename(path)} on the GPU, so reading it on the CPU",
        fallback_callback=fallback_callback,
    )


def _starts(path: str, ffmpeg: str) -> StreamStarts | None:
    """The container's first timestamp, which the decode's row times count from, and the picture's format; None when
    they can't be read, which doesn't stop the read."""
    try:
        return stream_starts(path, ffprobe=ffprobe_path_for(ffmpeg), timeout_s=frames.PROBE_TIMEOUT_S)
    except ProbeError as exc:
        logger.debug("No start time for {}, so its frames are timed by number: {}", os.path.basename(path), exc)
        return None


def name_shown_at(
    words: Sequence[Sequence[str]],
    path: str,
    original_title: str | None = None,
    *,
    start_s: float = 0.0,
    times: Sequence[float] | None = None,
    other_shows: Callable[[], Collection[str]] = tuple,
) -> NameShown:
    """When the show's name is on screen, by whether anything else is: a channel's promo names the show beside other
    words, and so does a "Previously on" card, which doesn't count at all (:data:`_RECAP`), nor does a promo that names
    other shows too (:data:`PROMO_MIN_SHOWS`). A channel's own mark in the corner (:data:`MARK_MIN_S`) doesn't count as
    one, and one letter may be misread.

    Args:
        words: :func:`read_opening`'s.
        path: The episode, whose folder and file name give the show's name.
        original_title: Its original-language title, when known.
        start_s: Where the first frame is, without ``times``.
        times: Each frame's own time (:class:`FramesRead`).
        other_shows: The names of shows a channel could announce, as ``credit_words.title_key`` gives them; only asked
            for when the show's own name is found.

    Returns:
        The frames that show it alone, those that show it on lines of its own beside other words, those that show the
        episode's name, and those with a "Previously on" card.
    """
    at = times if times is not None else [start_s + frame / FPS for frame in range(len(words))]
    names = credit_words.title_keys(path, either_and=True) | credit_words.title_keys_of(original_title)
    frames_read = [[credit_words.title_key(line) for line in lines] for lines in words]
    recap = [frame for frame, lines in enumerate(frames_read) if any(map(_RECAP.match, lines))]
    counts = [not any(abs(frame - other) <= RECAP_CARD_S * FPS for other in recap) for frame in range(len(frames_read))]
    named = [
        shown and any(_reads_as(part, name) for part in _in_one_piece(lines) for name in names)
        for lines, shown in zip(frames_read, counts, strict=True)
    ]
    seen_on = Counter(line for lines, shown in zip(frames_read, named, strict=True) if not shown for line in set(lines))
    marks = {
        line for line, count in seen_on.items() if count >= MARK_MIN_S * FPS and not any(line in name for name in names)
    }
    cards = ["".join(line for line in lines if line not in marks) for lines in frames_read]
    alone = [
        shown and any(_reads_as(card, name) or _reads_most_of(card, name) for name in names)
        for card, shown in zip(cards, counts, strict=True)
    ]
    promo = _promo(frames_read, names, other_shows()) if any(alone) or any(named) else range(0)
    return NameShown(
        [at[frame] for frame, shown in enumerate(alone) if shown and frame not in promo],
        [at[frame] for frame, shown in enumerate(named) if shown and not alone[frame] and frame not in promo],
        [at[frame] for frame, lines in enumerate(frames_read) if _names_episode(lines, path)],
        [at[frame] for frame in recap],
    )


def _promo(frames_read: Sequence[Sequence[str]], names: Collection[str], other_shows: Collection[str]) -> range:
    """The frames of a promo: from ``PROMO_NAMED_BEFORE_S`` before the first that names another show to the last. None
    when they name fewer than ``PROMO_MIN_SHOWS``."""
    others = {
        show
        for show in other_shows
        if len(show) >= PROMO_NAME_MIN_CHARS and not any(show in name or name in show for name in names)
    }
    announced = [others.intersection(_in_one_piece(lines)) for lines in frames_read]
    if len(set().union(*announced)) < PROMO_MIN_SHOWS:
        return range(0)
    naming = [frame for frame, shows in enumerate(announced) if shows]
    return range(naming[0] - round(PROMO_NAMED_BEFORE_S * FPS), naming[-1] + 1)


def _in_one_piece(lines: Sequence[str]) -> Iterator[str]:
    """A frame's lines, and those that follow each other read as one: a long name can take two beside a credit
    (Resident Alien)."""
    yield from lines
    for first in range(len(lines)):
        for last in range(first + 1, len(lines)):
            if len(joined := "".join(lines[first : last + 1])) >= MISREAD_MIN_CHARS:
                yield joined


def _names_episode(lines: Sequence[str], path: str) -> bool:
    """Whether one of a frame's lines, or all of them together, is the episode's name as its file gives it, or most of
    it. A number ("Episode 3") is no name."""
    found = _EPISODE_NAME.search(PurePath(path).stem)
    name = credit_words.title_key(found[1]) if found else ""
    least = max(EPISODE_NAME_MIN_CHARS, NAME_SHARE * len(name))
    return not _NUMBERED.fullmatch(name) and any(
        len(line) >= least and line in name for line in (*lines, "".join(lines))
    )


def _reads_as(card: str, name: str) -> bool:
    """Whether a card's letters are a name's, but for one in a name long enough to know by the rest ("JEDPARDY")."""
    if card == name:
        return True
    misread = sum(a != b for a, b in zip(card, name, strict=False))
    return len(card) == len(name) >= MISREAD_MIN_CHARS and misread == 1


def _reads_most_of(card: str, name: str) -> bool:
    """Whether a card's letters are most of a name's, in one piece, and enough of them to know it by."""
    return len(card) >= max(MISREAD_MIN_CHARS, NAME_SHARE * len(name)) and card in name


def look_for_name(
    path: str,
    end_s: float,
    *,
    ffmpeg: str,
    original_title: str | None,
    other_shows: Callable[[], Collection[str]],
    start_s: float = 0.0,
    **how: Any,
) -> NameShown | None:
    """When an opening shows the show's name (:func:`name_shown_at`), read on the worker's device or its node.

    Args:
        path: The episode (read only).
        end_s: Where the opening ends, in seconds from the file's start.
        ffmpeg: ffmpeg binary.
        original_title: The show's original-language title, when known.
        other_shows: The names of shows a promo could announce (:func:`name_shown_at`).
        start_s: Where to start reading.
        **how: The rest of :func:`read_opening`'s arguments.

    Returns:
        When; None when the frames can't be read now.

    Raises:
        frames.DecodeCancelledError: Cancelled, or the app is shutting down.
    """
    from ...nodes import remote_ops
    from ...nodes.executor import current_placement
    from ..credits.textdet_helper import TextDetCancelledError, TextDetShuttingDownError, TextDetUnavailableError

    try:
        read = remote_ops.read_opening if current_placement() is not None else read_opening
        frames_read = read(path, end_s, ffmpeg=ffmpeg, start_s=start_s, **how)
    except (TextDetCancelledError, TextDetShuttingDownError) as exc:
        raise frames.DecodeCancelledError(str(exc)) from exc
    except (frames.FrameDecodeError, TextDetUnavailableError) as exc:
        cancel_check = how.get("cancel_check")
        if cancel_check and cancel_check():
            raise frames.DecodeCancelledError("cancelled") from exc
        logger.info("Couldn't look for the show's name in {}: {}", os.path.basename(path), exc)
        return None
    return name_shown_at(
        frames_read.words, path, original_title, start_s=start_s, times=frames_read.times, other_shows=other_shows
    )
