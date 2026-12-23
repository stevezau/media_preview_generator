"""Season audio's end-picture check: whether a repeated stretch near the start of an episode ends on the
same picture in the episodes it repeats in.

A theme tune ends on the show's title card, the same picture in every episode. A network ident, or music under a cold
open, repeats in the audio too, but it ends over whatever each episode shows at that point. The last 3 s of a
candidate are decoded as 64×36 grey in this episode and in its three partners with the longest matching runs, and
compared every half second at their aligned times. The sound lines two files up to within a few frames only, so the
partner's pictures are also tried up to 0.375 s earlier and later, all moved alike, and the best counts: a title that
moves fast looks like another picture 0.2 s on (Mayday S03E01). Two frames match when their correlation is above 0.6 (two flat frames: when their mean
brightness is within 12); the candidate passes when, in the median partner, at least 75% of the frame pairs match, or
the last 1.5 s all match on pictures whose inside isn't flat (the same end card after shots that differ: an opening
re-cut in later episodes). A partner with certainly no frames to compare (no video, or none at the instants) doesn't count, and a candidate with
none passes; a file ffprobe or ffmpeg couldn't read is never a pass (``ReadFailedError``).

Decoded with the worker's GPU through the credit text decode (``credits.frames``: its hwaccel arguments, its one
nearest-pixel software scaler, time limit, cancel, pause and stall handling, and the worker's ``ffmpeg_threads``),
320×180 luma averaged down 5×5. That scaler gives the same frames on every vendor (measured byte for byte on NVIDIA
and the CPU for this check, on Intel for credit text; AMD untested), so partners decoded by different workers' GPUs can't change the answer. A stretch the
GPU can't decode is decoded again on the CPU on the spot, shown on the worker's row as previews' CPU fallback is.
"""

from __future__ import annotations

import os
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any

import numpy as np
from loguru import logger

from ..credits import frames
from ..freeze import Freeze
from ..probe import ProbeError, ProbeStalledError, StreamStarts, ffprobe_path_for, stream_starts
from ..progress import WorkerProgress
from .matcher import Hit

# Stored with every cached share: a change to how pictures are compared makes them compared again. Season audio's
# answers carry it too (``season.SEASON_AUDIO_ANSWER_VERSION``), so the answers resting on the shares are due again.
# 2: one nearest-pixel scaler on every vendor (was scale_cuda, scale_vaapi, or swscale's bicubic on the CPU).
# 3: the end card (the last 1.5 s matching on pictures that aren't flat passes the stretch).
# 4: a flat frame beside one that isn't is compared by correlation (was: never alike).
# 5: the partner's pictures are tried a little earlier and later too (was: at the sound's alignment only).
CHECK_VERSION = 5
# Idents and music beds under a cold open start near the file's start; a candidate starting at or before this is
# checked, a later one is taken as it is (the window the rule was measured with).
EARLY_START_S = 30.0
TAIL_S = 3.0
FPS = 2
DECODE_FPS = 8
# How far the partner's pictures are moved from where the sound puts them, nearest first. Within the decoded pad.
ALIGNMENTS_S = (0.0, -0.125, 0.125, -0.25, 0.25, -0.375, 0.375)
PARTNERS = 3
MIN_SHARE = 0.75
# How far before a stretch's end its last shared card is looked for: music often runs on past the title card into the
# show (Top Gear S32's by 2-5 s, Big Love's by 7 s).
WALK_BACK_S = 8.0
MIN_CORRELATION = 0.6
# 64×36 frames whose grey levels vary by less than this are flat (a black or white card): compared by brightness.
FLAT_STD = 4.0
FLAT_MEAN_DIFF = 12.0
# The end card: when the last 1.5 s (3 instants) all match on pictures whose inside isn't flat, the stretch ends on the
# same picture whatever led into it (share 1.0). An anime opening re-cut in later episodes keeps its music and its last
# card while the shots before it change (Tomb Raider King S01E12 against E02-E05: 3 of the 6 instants, all on the
# card). The inside is the frame without a border of 4 rows and 7 columns (about 11 %): a shared fade to black is no
# card, nor is black with a channel's logo in its corner.
END_CARD_INSTANTS = 3
_CARD_BORDER_ROWS = 4
_CARD_BORDER_COLUMNS = 7
FRAME_W = 64
FRAME_H = 36
DECODE_TIMEOUT_S = 120.0
PROBE_TIMEOUT_S = 30.0
# Frames are decoded from half a second before the first sample to half a second after the last, so the frame nearest
# each sample is always there, moved or not.
_PAD_S = 1.0 / FPS
# Not tightened to DECODE_FPS: a file can have gaps between its frames.
_NEAREST_S = 0.5 / FPS + 0.05
_BLOCK_W = frames.FRAME_W // FRAME_W
_BLOCK_H = frames.FRAME_H // FRAME_H
# The GPUs (type, device) whose CPU fallback in this check has been warned about: one warning per GPU for the process,
# since the check decodes a few seconds of many files and a format the GPU can't decode would warn for each one.
_WARNED_DEVICES: set[tuple[str, str | None]] = set()
_WARNED_LOCK = threading.Lock()

Frames = list[tuple[float, np.ndarray]]


class CheckUnavailableError(Exception):
    """No verdict this time: cancelled, a stalled mount, or a file that couldn't be read (lately)."""


class GpuAttemptFailedError(frames.FrameDecodeError):
    """The worker's GPU decode failed in a way that isn't decoded again on the CPU on the spot (a timeout), so
    the CPU hasn't tried the file."""


class ReadFailedError(Exception):
    """ffprobe or ffmpeg couldn't read one file for the check: an error, a non-zero exit or a timeout. Not proof that it
    has nothing to compare, so never a pass: the caller remembers the file for a while and reads it again later, unless
    only the GPU's attempt failed (the worker's CPU rerun of the file must not be refused for it) or only the worker's
    node can't see it (another worker may).

    Attributes:
        path: The file.
        gpu_attempt: Only the worker's GPU decode failed (:class:`GpuAttemptFailedError`); the CPU hasn't tried.
        not_visible: The worker's node can't see the partner (``nodes.executor.FileNotVisibleError``).
    """

    def __init__(self, path: str, message: str, *, gpu_attempt: bool = False, not_visible: bool = False) -> None:
        super().__init__(message)
        self.path = path
        self.gpu_attempt = gpu_attempt
        self.not_visible = not_visible


def is_early(start_s: float) -> bool:
    """Whether a candidate starting here needs the end-picture check."""
    return start_s <= EARLY_START_S


def sample_times(start_s: float, end_s: float) -> list[float]:
    """The instants compared, in fingerprint time: every half second of the last 3 s (all of a shorter candidate)."""
    return [float(t) for t in np.arange(max(start_s, end_s - TAIL_S), end_s, 1.0 / FPS)]


def partners(members: Sequence[Hit]) -> list[Hit]:
    """The partners compared: the three whose longest hit in the cluster is longest, each with that hit.

    Args:
        members: The cluster's hits.

    Returns:
        Up to three hits, one per partner, longest first (ties in hit order).
    """
    longest: dict[str, Hit] = {}
    for hit in members:
        held = longest.get(hit.partner)
        if held is None or hit.end_s - hit.start_s > held.end_s - held.start_s:
            longest[hit.partner] = hit
    return sorted(longest.values(), key=lambda hit: -(hit.end_s - hit.start_s))[:PARTNERS]


def frames_alike(x: np.ndarray, y: np.ndarray) -> bool:
    """Whether two 64×36 grey frames show the same picture: by brightness when both are flat, otherwise by
    correlation. A flat frame beside one that isn't is compared by correlation too: a dark card fading in or out sits
    on either side of ``FLAT_STD`` in two episodes (Game of Thrones S08E06's "Directed by" on black, σ 4.4-4.8 against
    another release's 2.6-3.3 with a correlation of 1.00), while black with noise doesn't correlate with a picture. A
    frame of one grey level has nothing to correlate and matches no picture."""
    sx, sy = float(x.std()), float(y.std())
    if sx < FLAT_STD and sy < FLAT_STD:
        return abs(float(x.mean()) - float(y.mean())) < FLAT_MEAN_DIFF
    zx, zy = (x - x.mean()).ravel(), (y - y.mean()).ravel()
    norms = float(np.linalg.norm(zx)) * float(np.linalg.norm(zy))
    return norms > 0.0 and float(zx @ zy) / norms > MIN_CORRELATION


def _card_picture(frame: np.ndarray) -> bool:
    """Whether a frame's inside (``END_CARD_INSTANTS``' border cropped) isn't flat: a card, not black with a logo."""
    inside = frame[_CARD_BORDER_ROWS:-_CARD_BORDER_ROWS, _CARD_BORDER_COLUMNS:-_CARD_BORDER_COLUMNS]
    return float(inside.std()) >= FLAT_STD


def _nearest(decoded: Frames, t: float) -> np.ndarray | None:
    best = min(decoded, key=lambda row: abs(row[0] - t), default=None)
    return best[1] if best is not None and abs(best[0] - t) <= _NEAREST_S else None


def share_alike(times: Sequence[float], target: Frames, target_shift_s: float, partner: Frames,
                partner_shift_s: float) -> float | None:  # fmt: skip
    """The share of instants whose two frames match, at the best of ``ALIGNMENTS_S``.

    Args:
        times: :func:`sample_times`.
        target: This episode's frames (seconds from the start of the file, frame).
        target_shift_s: Added to an instant for this episode's file time (its audio offset).
        partner: The partner's frames.
        partner_shift_s: Added to an instant for the partner's file time (the alignment plus its audio offset).

    Returns:
        The share, or None when no instant has a frame in both; 1.0 when the last ``END_CARD_INSTANTS`` instants all
        have a frame in both that match, on a picture whose inside isn't flat (the same end card, whatever led into
        it).
    """
    shares = [_share_at(times, target, target_shift_s, partner, partner_shift_s + moved) for moved in ALIGNMENTS_S]
    return max((share for share in shares if share is not None), default=None)


def _compared(times: Sequence[float], target: Frames, target_shift_s: float, partner: Frames,
              partner_shift_s: float) -> tuple[list[bool | None], list[bool]]:  # fmt: skip
    """Per instant, whether the two frames match (None without a frame in both), and whether they match on a card."""
    alike: list[bool | None] = []
    card: list[bool] = []  # alike, on a picture that isn't flat
    for t in times:
        x, y = _nearest(target, t + target_shift_s), _nearest(partner, t + partner_shift_s)
        if x is None or y is None:
            alike.append(None)
            card.append(False)
        else:
            same = frames_alike(x, y)
            alike.append(same)
            card.append(same and _card_picture(x))
    return alike, card


def _share_at(times: Sequence[float], target: Frames, target_shift_s: float, partner: Frames,
              partner_shift_s: float) -> float | None:  # fmt: skip
    alike, card = _compared(times, target, target_shift_s, partner, partner_shift_s)
    known = [verdict for verdict in alike if verdict is not None]
    if not known:
        return None
    if len(card) >= END_CARD_INSTANTS and all(card[-END_CARD_INSTANTS:]):
        return 1.0
    return sum(known) / len(known)


def passes(shares: Sequence[float | None]) -> bool:
    """A candidate's verdict from its partners' shares: the median of those with frames to compare is at least 75%
    (True when none has any: the check couldn't be made)."""
    known = [share for share in shares if share is not None]
    return not known or float(np.median(known)) >= MIN_SHARE


def card_times(start_s: float, end_s: float) -> list[float]:
    """The instants a stretch's cards are looked for at, in fingerprint time: every half second of its last
    ``WALK_BACK_S``, with the ``TAIL_S`` before them."""
    return [float(t) for t in np.arange(max(start_s, end_s - WALK_BACK_S - TAIL_S), end_s, 1.0 / FPS)]


def card_ends(times: Sequence[float], target: Frames, target_shift_s: float, partner: Frames,
              partner_shift_s: float) -> tuple[float, ...]:  # fmt: skip
    """Where a card both files show for ``END_CARD_INSTANTS`` instants could end, at any one of ``ALIGNMENTS_S``.

    Args:
        times: :func:`card_times`.
        target: As :func:`share_alike`.
        target_shift_s: As :func:`share_alike`.
        partner: As :func:`share_alike`.
        partner_shift_s: As :func:`share_alike`.

    Returns:
        The end of each instant that closes such a card, in fingerprint time, in order.
    """
    found: set[float] = set()
    for moved in ALIGNMENTS_S:
        _alike, card = _compared(times, target, target_shift_s, partner, partner_shift_s + moved)
        for i in range(END_CARD_INSTANTS, len(card) + 1):
            if all(card[i - END_CARD_INSTANTS : i]):
                found.add(times[i - 1] + 1.0 / FPS)
    return tuple(sorted(found))


def last_shared_card(ends: Sequence[Sequence[float]]) -> float | None:
    """The latest end of a card that more than half the partners show (:func:`card_ends` of each), or None."""
    votes = Counter(end for partner in ends for end in partner)
    return max((end for end, count in votes.items() if 2 * count > len(ends)), default=None)


def _shrink(planes: np.ndarray) -> np.ndarray:
    """320×180 luma planes to 64×36 by averaging 5×5 blocks."""
    n = len(planes)
    return planes.reshape(n, FRAME_H, _BLOCK_H, FRAME_W, _BLOCK_W).mean(axis=(2, 4), dtype=np.float32)


def decode_frames(
    path: str,
    start_s: float,
    length_s: float,
    *,
    ffmpeg: str,
    gpu: str | None,
    gpu_device_path: str | None,
    container_start_s: float,
    cancel_check: Callable[[], bool] | None = None,
    download_format: str | None,
    pause_check: Callable[[], bool] | Freeze | None = None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    progress_callback: WorkerProgress | None = None,
) -> Frames:
    """Decode a stretch at ``DECODE_FPS``, on the GPU when the worker has one and on the CPU when that fails.

    A CPU fallback calls ``fallback_callback`` every time (the worker's row shows it, as it does previews' fallback)
    and logs a warning once per GPU for the process (later ones at DEBUG). Only the stretch is decoded again, not the
    whole file: the season step before it would otherwise run again.

    Args:
        path: The media file (read only).
        start_s: Seconds from the start of the file.
        length_s: How long.
        ffmpeg: ffmpeg binary.
        gpu: The worker's GPU type, None on the CPU.
        gpu_device_path: The worker's device.
        container_start_s: The container's first timestamp (``StreamStarts.container_s``).
        cancel_check: True once the job is cancelled.
        download_format: The format the stream's decoded GPU surfaces are downloaded in (``frames.DOWNLOAD_FORMATS``
            of its pixel format), or None: ffmpeg downloads each frame itself.
        pause_check: True while everything is paused (``frames.run_decode``).
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads`` for the GPU decode (``frames.decode_command``); the
            CPU fallback runs with ffmpeg's own thread count, as previews' does.
        fallback_callback: Told why, when the GPU decode fell back to the CPU.
        progress_callback: The worker row's progress callback (``frames.run_decode``); a CPU fallback starts it over.

    Returns:
        (seconds from the start of the file, 64×36 grey frame) per decoded frame.

    Raises:
        frames.DecodeCancelledError: Cancelled.
        GpuAttemptFailedError: The GPU decode ran past ``DECODE_TIMEOUT_S`` or gave a frame no timestamp.
        frames.NoDecoderError: ffmpeg has no decoder for the file's video (the CPU isn't tried).
        frames.DecodeTimeoutError: The CPU decode ran past ``DECODE_TIMEOUT_S``.
        frames.FrameDecodeError: ffmpeg couldn't decode the stretch on the CPU either, or gave a frame no timestamp.
    """
    name = os.path.basename(path)
    try:
        return _decode(path, start_s, length_s, ffmpeg, gpu, gpu_device_path, container_start_s, cancel_check,
                       download_format, pause_check, ffmpeg_threads, progress_callback)  # fmt: skip
    except frames.GpuDecodeError as exc:
        if gpu is None:
            raise
        _note_cpu_fallback(gpu, gpu_device_path, name, exc, fallback_callback)
    except frames.FrameDecodeError as exc:
        # No decoder at all is the file's failure, not the GPU attempt's: the CPU would fail the same way.
        if gpu is None or isinstance(exc, frames.NoDecoderError):
            raise
        raise GpuAttemptFailedError(str(exc)) from exc
    return _decode(path, start_s, length_s, ffmpeg, None, None, container_start_s, cancel_check, download_format,
                   pause_check, None, progress_callback)  # fmt: skip


def _note_cpu_fallback(
    gpu: str,
    gpu_device_path: str | None,
    name: str,
    exc: Exception,
    fallback_callback: Callable[[str], None] | None,
) -> None:
    """Show a GPU decode's fallback to the CPU: on the worker's row every time, as a warning once per GPU."""
    reason = f"The end-picture check couldn't decode {name} on the GPU and decoded it on the CPU: {exc}"
    device = (gpu, gpu_device_path)
    with _WARNED_LOCK:
        first = device not in _WARNED_DEVICES
        _WARNED_DEVICES.add(device)
    if first:
        logger.warning(
            "The intro end-picture check couldn't decode {} on {} {} and decoded it on the CPU instead: {}. Later CPU "
            "fallbacks of this check on this GPU are logged at DEBUG.",
            name, gpu, gpu_device_path or "", exc,
        )  # fmt: skip
    else:
        logger.debug("The end-picture check decodes {} on the CPU: {}", name, exc)
    if fallback_callback is not None:
        fallback_callback(reason)


def _decode(
    path: str,
    start_s: float,
    length_s: float,
    ffmpeg: str,
    gpu: str | None,
    gpu_device_path: str | None,
    container_start_s: float,
    cancel_check: Callable[[], bool] | None,
    download_format: str | None,
    pause_check: Callable[[], bool] | Freeze | None,
    ffmpeg_threads: int | None,
    progress_callback: WorkerProgress | None = None,
) -> Frames:
    command, hw_active = frames.decode_command(
        ffmpeg, path, start_s=start_s, length_s=length_s, keyframes_only=False, fps=DECODE_FPS, gpu=gpu,
        gpu_device_path=gpu_device_path, download_format=download_format, ffmpeg_threads=ffmpeg_threads,
    )  # fmt: skip
    planes: list[np.ndarray] = []

    def keep(chunk: np.ndarray) -> list[tuple]:
        planes.append(_shrink(chunk))
        return [()] * len(chunk)

    rows = frames.run_decode(command, hw_active=hw_active, detect_boxes=keep, pts_offset_s=container_start_s,
                             cancel_check=cancel_check, pause_check=pause_check, timeout_s=DECODE_TIMEOUT_S,
                             name=os.path.basename(path),
                             progress_callback=progress_callback, window_start_s=start_s,
                             window_length_s=length_s)  # fmt: skip
    decoded = np.concatenate(planes) if planes else np.zeros((0, FRAME_H, FRAME_W), dtype=np.float32)
    if len(rows) != len(decoded):
        raise frames.FrameDecodeError(f"ffmpeg gave {len(decoded) - len(rows)} frames of {path} no timestamp")
    return [(row[0], frame) for row, frame in zip(rows, decoded, strict=True)]


def window(times: Sequence[float], shift_s: float) -> tuple[float, float]:
    """The stretch of a file to decode for these instants: (start, length) in seconds from the start of the file."""
    start = max(0.0, times[0] + shift_s - _PAD_S)
    return start, times[-1] + shift_s + _PAD_S - start


class Reader:
    """Measures end-picture shares and shared cards, reading each file's start times and each decoded stretch once.

    Only a file that ffprobe and ffmpeg read cleanly gives an answer: a share, or None when there is certainly nothing
    to compare (no video stream, or ffmpeg exited cleanly without frames at the instants). A file that couldn't be read
    raises :class:`ReadFailedError` naming it, once per run; a cancel, and ffprobes stalled on earlier files, raise
    :class:`CheckUnavailableError`.
    """

    def __init__(
        self,
        *,
        ffmpeg: str,
        gpu: str | None = None,
        gpu_device_path: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        pause_check: Callable[[], bool] | Freeze | None = None,
        ffmpeg_threads: int | None = None,
        fallback_callback: Callable[[str], None] | None = None,
        progress_callback: WorkerProgress | None = None,
    ) -> None:
        """Set up the reader.

        Args:
            ffmpeg: ffmpeg binary (ffprobe is taken from beside it).
            gpu: The worker's GPU type, None on the CPU.
            gpu_device_path: The worker's device.
            cancel_check: True once the job is cancelled.
            pause_check: True while everything is paused (:func:`decode_frames`).
            ffmpeg_threads: The GPU worker's own ``ffmpeg_threads`` (:func:`decode_frames`).
            fallback_callback: Told why when a GPU decode fell back to the CPU (:func:`decode_frames`).
            progress_callback: The worker row's progress callback for each decoded stretch (:func:`decode_frames`).
        """
        self._ffmpeg, self._gpu, self._gpu_device_path = ffmpeg, gpu, gpu_device_path
        self._cancel_check = cancel_check
        self._worker: dict[str, Any] = {"pause_check": pause_check, "ffmpeg_threads": ffmpeg_threads,
                        "fallback_callback": fallback_callback, "progress_callback": progress_callback}  # fmt: skip
        self._starts: dict[str, StreamStarts] = {}
        self._frames: dict[tuple[str, float, float], Frames] = {}
        self._failed: dict[str, ReadFailedError] = {}

    def share(self, target: str, partner: str, start_s: float, end_s: float, offset_s: float) -> float | None:
        """The share of matching frames at the end of a candidate and the same stretch of a partner.

        Args:
            target: The episode's path.
            partner: The partner's path.
            start_s: The candidate's start, fingerprint time on the episode's side.
            end_s: Its end.
            offset_s: The partner's time minus the episode's (``Hit.partner_start_s - Hit.start_s``).

        Returns:
            The share, or None when there are certainly no frames to compare.

        Raises:
            ReadFailedError: ffprobe or ffmpeg couldn't read one of the files (an error, a non-zero exit, a timeout).
            CheckUnavailableError: Cancelled, or earlier ffprobes are still stuck on their files.
        """
        found = self._both(target, partner, sample_times(start_s, end_s), offset_s)
        return None if found is None else share_alike(*found)

    def card_ends(self, target: str, partner: str, start_s: float, end_s: float, offset_s: float) -> tuple[float, ...]:
        """Where a card both files show in the last ``WALK_BACK_S`` of a candidate could end (:func:`card_ends`).

        Args and errors are :meth:`share`'s.
        """
        found = self._both(target, partner, card_times(start_s, end_s), offset_s)
        return () if found is None else card_ends(*found)

    def stretch(self, path: str, start_s: float, length_s: float, *, partner: bool = False) -> Frames:
        """The frames of any stretch of a file, not kept: none when it has no video. Errors are :meth:`share`'s.

        Args:
            path: The file.
            start_s: Seconds from the start of the file.
            length_s: How long.
            partner: Whether it is another file than the worker's own.
        """
        starts = self._read_starts(path)
        return self._decode(path, starts, start_s, length_s, partner=partner) if starts.has_video else []

    def _both(
        self, target: str, partner: str, times: list[float], offset_s: float
    ) -> tuple[list[float], Frames, float, Frames, float] | None:
        """Both files' frames at the instants, with each one's shift; None when either has no video."""
        own_starts, partner_starts = self._read_starts(target), self._read_starts(partner)
        if not times or not own_starts.has_video or not partner_starts.has_video:
            return None
        own_shift = own_starts.audio_offset_s
        partner_shift = offset_s + partner_starts.audio_offset_s
        own = self._decoded(target, own_starts, times, own_shift)
        theirs = self._decoded(partner, partner_starts, times, partner_shift, partner=True)
        return times, own, own_shift, theirs, partner_shift

    def _read_starts(self, path: str) -> StreamStarts:
        if path in self._failed:
            raise self._failed[path]
        if path not in self._starts:
            if self._cancel_check and self._cancel_check():
                raise CheckUnavailableError("cancelled")
            try:
                self._starts[path] = stream_starts(
                    path, ffprobe=ffprobe_path_for(self._ffmpeg), timeout_s=PROBE_TIMEOUT_S
                )
            except ProbeStalledError as exc:
                raise CheckUnavailableError(str(exc)) from exc
            except ProbeError as exc:  # a timeout included
                raise self._fail(path, exc) from exc
        return self._starts[path]

    def _decoded(
        self, path: str, starts: StreamStarts, times: Sequence[float], shift_s: float, *, partner: bool = False
    ) -> Frames:
        start_s, length_s = window(times, shift_s)
        key = (path, start_s, length_s)
        if path in self._failed or key not in self._frames:
            self._frames[key] = self._decode(path, starts, start_s, length_s, partner=partner)
        return self._frames[key]

    def _decode(self, path: str, starts: StreamStarts, start_s: float, length_s: float, *, partner: bool) -> Frames:
        if path in self._failed:
            raise self._failed[path]
        from ...nodes import remote_ops
        from ...nodes.executor import FileNotVisibleError, current_placement, reading_other_file

        decode = remote_ops.decode_frames if current_placement() else decode_frames
        try:
            with reading_other_file(partner):
                return decode(
                    path,
                    start_s,
                    length_s,
                    ffmpeg=self._ffmpeg,
                    gpu=self._gpu,
                    gpu_device_path=self._gpu_device_path,
                    container_start_s=starts.container_s,
                    cancel_check=self._cancel_check,
                    download_format=frames.surface_format(starts.pix_fmt, turned=starts.turned),
                    **self._worker,
                )
        except frames.DecodeCancelledError as exc:
            raise CheckUnavailableError("cancelled") from exc
        except frames.FrameDecodeError as exc:  # a timeout or a non-zero exit on the CPU included
            raise self._fail(path, exc) from exc
        except FileNotVisibleError as exc:
            if not partner:
                raise  # the worker hands the episode back for a worker that can see it
            raise self._fail(path, exc, not_visible=True) from exc

    def _fail(self, path: str, exc: Exception, *, not_visible: bool = False) -> ReadFailedError:
        gpu_attempt = isinstance(exc, GpuAttemptFailedError)
        where = " on the GPU" if gpu_attempt else ""
        logger.info("The end-picture check couldn't read {}{}: {}", os.path.basename(path), where, exc)
        self._failed[path] = ReadFailedError(path, str(exc), gpu_attempt=gpu_attempt, not_visible=not_visible)
        return self._failed[path]
