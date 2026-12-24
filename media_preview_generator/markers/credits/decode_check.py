"""Whether a GPU decodes credits frames exactly as the CPU does: a diagnostic, run once per device per process.

A credits answer depends on what the device hands over before the scaler: every path downloads the whole decoded frame
and shrinks it with the same software scaler (``frames._scale_filter``). On a GPU that is the decoder's frame, on VAAPI
after a same-size GPU copy (``frames._VAAPI_COPY``, measured to download the same bytes). NVIDIA and Intel VAAPI decode
H.264 and HEVC bit-exactly against the CPU (no pixel differed on 8 real files), but no other hardware was measured. So
each GPU gets a check: two packaged reference clips go through the credits decode's own command
(``frames.decode_rows``, VAAPI's copy included) on that device and on the CPU, at every size credits are read at, and
every frame's Y plane is compared. It runs in the background when an Intro & Credits job builds the worker pool
(:func:`start_checks`), never on a worker, and nothing waits for it. The result is only logged: a match as an info
line, a GPU that decodes otherwise or not at all as one warning, a check that couldn't compare them (the CPU failed, or
time ran out) as another. The work never moves: a GPU worker decodes credits on its GPU, every codec included (users
choose GPU or CPU workers, often to take the work off the CPU). A GPU that can't decode a file at all is another matter:
its ``frames.GpuDecodeError`` still sends that file to the worker's CPU rerun.
Text detection has its own per-device self-test (``textdet_helper``).
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

import numpy as np
from loguru import logger

from ...processing.hwaccel import hwaccel_decode_args
from ..locks import KeyedLocks
from . import frames
from .cards import READ_SCALE, RETRY_SCALE
from .rule_j import Box
from .textdet_helper import device_key

CLIPS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reference_clips")
# 320x180, the 640x360 a tail without an answer is read again at, and the 1280x720 a card's words are read at. Each is
# checked: the nearest-pixel scaler keeps other pixels of the decoded frame at each size.
SCALES = (1, RETRY_SCALE, READ_SCALE)
# The whole check on one device, CPU side included. On one NVIDIA GPU it took about 6 s: 4.4 s for the six GPU decodes,
# most of it CUDA starting up once per decode, and 1.6 s for the CPU's, which every later device reuses. The limit
# leaves room for a GPU busy with preview work.
CHECK_TIMEOUT_S = 60.0

Frames = tuple[tuple[float, str], ...]


@dataclass(frozen=True)
class ReferenceClip:
    """One packaged clip (made by ``reference_clips/make_reference_clips.sh``).

    Attributes:
        name: Its file name in ``CLIPS_DIR``.
        download_format: The format its decoded GPU surfaces are downloaded in, as ``frames.keyframe_thinning`` probes
            it for a file of this pixel format.
    """

    name: str
    download_format: str

    @property
    def path(self) -> str:
        return os.path.join(CLIPS_DIR, self.name)


# 8-bit H.264 and 10-bit HEVC.
REFERENCE_CLIPS = (ReferenceClip("h264-8bit.mkv", "nv12"), ReferenceClip("hevc-10bit.mkv", "p010le"))


class ClipDecoder(Protocol):
    def __call__(
        self,
        ffmpeg: str,
        clip: ReferenceClip,
        *,
        scale: int,
        gpu: str | None,
        gpu_device_path: str | None,
        timeout_s: float,
    ) -> Frames: ...


def decode_clip(
    ffmpeg: str,
    clip: ReferenceClip,
    *,
    scale: int,
    gpu: str | None,
    gpu_device_path: str | None,
    timeout_s: float,
) -> Frames:
    """Decode a reference clip the way a credits refine window is decoded, every frame kept.

    The command is ``frames.decode_command``'s own, as a 1 fps refine decode builds it: the device's hwaccel arguments,
    the surfaces downloaded whole (on VAAPI after its same-size GPU copy, ``frames._VAAPI_COPY``) and the shared
    scaler. The clips are 1 fps, so every frame is decoded and kept,
    keyframes and the frames between them alike; the tail's keyframe pass decodes those same keyframes, only skipping
    the rest (``-skip_frame nokey``).

    Args:
        ffmpeg: The ffmpeg binary the job decodes with.
        clip: The clip.
        scale: Frames this many times 320x180.
        gpu: The GPU type, None for the CPU.
        gpu_device_path: The GPU's device.
        timeout_s: Time limit for the decode.

    Returns:
        Each frame's timestamp and its Y plane's SHA-256, in decode order.

    Raises:
        frames.FrameDecodeError: The decode failed, gave no frames on a GPU, or ran past ``timeout_s``
            (``frames.DecodeTimeoutError``).
    """
    digests: list[str] = []

    def digest(planes: np.ndarray) -> list[tuple[Box, ...]]:
        digests.extend(hashlib.sha256(plane.tobytes()).hexdigest() for plane in planes)
        return [()] * len(planes)

    rows = frames.decode_rows(
        clip.path, ffmpeg=ffmpeg, start_s=0.0, length_s=None, keyframes_only=False, fps=1, gpu=gpu,
        gpu_device_path=gpu_device_path, detect_boxes=digest, timeout_s=timeout_s, start_time_s=0.0, scale=scale,
        download_format=clip.download_format,
    )  # fmt: skip
    if len(rows) != len(digests):
        raise frames.FrameDecodeError(f"{len(digests) - len(rows)} frames of {clip.name} had no timestamp")
    return tuple((row[0], found) for row, found in zip(rows, digests, strict=True))


class _NotComparedError(Exception):
    """A clip's GPU frames were never compared with the CPU's: the CPU couldn't decode it, or the check ran out of
    time. Nothing then shows that the GPU decodes it wrongly."""


class DecodeChecks:
    """Each GPU device's check, run once per process in the background (:meth:`start`)."""

    def __init__(
        self,
        *,
        decode: ClipDecoder = decode_clip,
        clips: tuple[ReferenceClip, ...] = REFERENCE_CLIPS,
        timeout_s: float = CHECK_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the checks (none run until one is started).

        Args:
            decode: Decodes one clip at one scale on one device (tests pass a fake).
            clips: The reference clips.
            timeout_s: Time limit for one device's whole check.
            clock: Monotonic seconds.
        """
        self._decode, self._clips, self._timeout_s, self._clock = decode, clips, timeout_s, clock
        # (ffmpeg, device key) → its frames matched the CPU's; None when they couldn't be compared
        self._verdicts: dict[tuple[str, str], bool | None] = {}
        self._cpu_frames: dict[tuple[str, str, int], Frames] = {}  # (ffmpeg, clip, scale) → the CPU's frames
        self._guard = threading.Lock()
        self._device_locks = KeyedLocks()
        self._cpu_locks = KeyedLocks()
        self._running: set[tuple[str, str]] = set()  # (ffmpeg, device key) checks started and not finished

    def start(self, gpu: str | None, gpu_device_path: str | None, *, ffmpeg: str) -> threading.Thread | None:
        """Start a device's check on a daemon thread, unless it has answered or is running. Never waits for it.

        Args:
            gpu: The GPU type, None for the CPU (no check).
            gpu_device_path: The GPU's device.
            ffmpeg: The ffmpeg binary jobs decode with.

        Returns:
            The thread, or None when no check was started.
        """
        if gpu is None or not hwaccel_decode_args(gpu, gpu_device_path, keep_on_gpu=False).active:
            return None
        key = (ffmpeg, device_key(gpu, gpu_device_path))
        with self._guard:
            if key in self._verdicts or key in self._running:
                return None
            self._running.add(key)
        thread = threading.Thread(target=self._check_in_background, args=(key, gpu, gpu_device_path, ffmpeg),
                                  name="credits-decode-check", daemon=True)  # fmt: skip
        try:
            thread.start()
        except RuntimeError as exc:
            with self._guard:
                self._running.discard(key)
            logger.warning("Couldn't start the credits decoding check on {}: {}", key[1], exc)
            return None
        return thread

    def _check_in_background(self, key: tuple[str, str], gpu: str, gpu_device_path: str | None, ffmpeg: str) -> None:
        try:
            self.check_device(gpu, gpu_device_path, ffmpeg=ffmpeg)
        except Exception as exc:  # a diagnostic: nothing it meets may reach anything else
            logger.warning("Couldn't check credits decoding on {}: {}", key[1], exc)
        finally:
            with self._guard:
                self._running.discard(key)

    def check_device(self, gpu: str | None, gpu_device_path: str | None, *, ffmpeg: str) -> bool | None:
        """Check a GPU once per process, and log what it found. Never changes where anything decodes.

        The first caller for a device runs its check; one arriving meanwhile doesn't wait for a diagnostic. A device
        whose decodes never reach a GPU (the CPU, a GPU without a usable device) gets none.

        Args:
            gpu: The GPU type, None for the CPU.
            gpu_device_path: The GPU's device.
            ffmpeg: The ffmpeg binary jobs decode with.

        Returns:
            True when the device's frames matched the CPU's, False when they didn't or it couldn't decode the clips,
            None when nothing was compared (not a GPU decode, a check of the device already running, no CPU frames to
            compare with, or out of time).
        """
        if gpu is None or not hwaccel_decode_args(gpu, gpu_device_path, keep_on_gpu=False).active:
            return None
        device = device_key(gpu, gpu_device_path)
        key = (ffmpeg, device)
        with self._guard:
            if key in self._verdicts:
                return self._verdicts[key]
        with self._device_locks.try_hold(key, 0) as held:
            if not held:
                return None
            with self._guard:
                if key in self._verdicts:
                    return self._verdicts[key]
            verdict = self._check(device, gpu, gpu_device_path, ffmpeg)
            with self._guard:
                self._verdicts[key] = verdict
        return verdict

    def _check(self, device: str, gpu: str, gpu_device_path: str | None, ffmpeg: str) -> bool | None:
        started = self._clock()
        deadline = started + self._timeout_s
        for clip in self._clips:
            for scale in SCALES:
                try:
                    problem = self._compare(clip, scale, gpu, gpu_device_path, ffmpeg, deadline)
                except _NotComparedError as exc:
                    logger.warning(
                        "Couldn't compare credits decoding on {} with the CPU: {} at {}: {}. Credits detection keeps "
                        "decoding on this GPU.",
                        device, clip.name, _size(scale), exc,
                    )  # fmt: skip
                    return None
                if problem is not None:
                    logger.warning(
                        "Credits decoding on {} doesn't match the reference decode: {} at {}: {}. Credits detection "
                        "keeps decoding on this GPU.",
                        device, clip.name, _size(scale), problem,
                    )  # fmt: skip
                    return False
        logger.info(
            "Credits decoding on {} matches the reference decode ({} at {}; checked in {} ms)",
            device,
            " and ".join(clip.name for clip in self._clips),
            ", ".join(_size(scale) for scale in SCALES),
            round((self._clock() - started) * 1000),
        )
        return True

    def _compare(
        self,
        clip: ReferenceClip,
        scale: int,
        gpu: str,
        gpu_device_path: str | None,
        ffmpeg: str,
        deadline: float,
    ) -> str | None:
        """Why the GPU's frames of one clip at one scale aren't the CPU's, or None when they are.

        Raises:
            _NotComparedError: The CPU couldn't decode the clip, or the check ran out of time.
        """
        try:
            expected = self._cpu_reference(clip, scale, ffmpeg, deadline)
        except frames.DecodeTimeoutError as exc:
            raise _NotComparedError(f"the check timed out: {exc}") from exc
        except Exception as exc:  # any failure leaves the device unverified
            raise _NotComparedError(f"the CPU couldn't decode it: {exc}") from exc
        try:
            found = self._decode(ffmpeg, clip, scale=scale, gpu=gpu, gpu_device_path=gpu_device_path,
                                 timeout_s=self._remaining(deadline))  # fmt: skip
        except frames.DecodeTimeoutError as exc:
            raise _NotComparedError(f"the check timed out: {exc}") from exc
        except Exception as exc:  # any failure to decode the clip is the GPU's answer
            return f"the GPU couldn't decode it: {exc}"
        return _difference(expected, found)

    def _cpu_reference(self, clip: ReferenceClip, scale: int, ffmpeg: str, deadline: float) -> Frames:
        """The CPU's frames of a clip, decoded once per process and shared by every device's check.

        Waiting for another device's check to decode them counts against this check's own time limit.
        """
        key = (ffmpeg, clip.name, scale)
        with self._cpu_locks.hold(key):
            with self._guard:
                found = self._cpu_frames.get(key)
            if found is None:
                found = self._decode(ffmpeg, clip, scale=scale, gpu=None, gpu_device_path=None,
                                     timeout_s=self._remaining(deadline))  # fmt: skip
                with self._guard:
                    self._cpu_frames[key] = found
        return found

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise frames.DecodeTimeoutError(f"it ran past {self._timeout_s:g} s")
        return remaining


def _size(scale: int) -> str:
    return f"{frames.FRAME_W * scale}x{frames.FRAME_H * scale}"


def _difference(expected: Frames, found: Frames) -> str | None:
    """How the GPU's frames differ from the CPU's: their number, a timestamp, or pixels; None when they don't."""
    if len(found) != len(expected):
        return f"the GPU gave {len(found)} frames, the CPU {len(expected)}"
    for i, ((gpu_pts, _), (cpu_pts, _)) in enumerate(zip(found, expected, strict=True)):
        if gpu_pts != cpu_pts:
            return f"frame {i + 1} of {len(expected)} is at {gpu_pts} s on the GPU, {cpu_pts} s on the CPU"
    differing = [cpu_pts for (_, gpu_y), (cpu_pts, cpu_y) in zip(found, expected, strict=True) if gpu_y != cpu_y]
    if differing:
        return f"{len(differing)} of {len(expected)} frames differ from the CPU's (the first at {differing[0]} s)"
    return None


_checks = DecodeChecks()


def start_checks(gpus: Iterable[tuple[str | None, str | None]], *, ffmpeg: str) -> list[threading.Thread]:
    """Start the process's check of each GPU in the background (:meth:`DecodeChecks.start`), when a job builds the
    worker pool. Never waits for one: no worker and no job does.

    Args:
        gpus: ``(gpu type, device)`` per GPU the pool has workers for.
        ffmpeg: The ffmpeg binary jobs decode with.

    Returns:
        The threads started (none for a GPU checked or being checked already).
    """
    started = []
    for gpu, gpu_device_path in gpus:
        thread = _checks.start(gpu, gpu_device_path, ffmpeg=ffmpeg)
        if thread is not None:
            started.append(thread)
    return started
