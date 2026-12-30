"""Credit text detection in helper processes: one per GPU worker reading at the same time, and one per request on the
CPU up to the CPU worker count.

A GPU worker's text detection runs on its GPU, as its previews do, whenever the GPU's session is on a hardware
adapter and finds exactly the CPU's boxes; how fast it is doesn't matter. A failure costs that request only (it is read
on the CPU), and the GPU is tried again after a short back-off that doubles with failures in a row, up to a cap: it is
never given up on, as previews keep trying the GPU on later files.

An Intel GPU that runs its work through its GuC firmware is read with OpenVINO, which takes about half the time WebGPU
does there. One failure of OpenVINO (it isn't there, it fails the self-test, it crashes) moves that GPU to WebGPU for
the rest of the process, and the request that met it is asked again there. One exception: a helper that can't start
beside others that work may only be short of memory, so the workers share those, as with WebGPU. Every other GPU is read
with WebGPU. An Intel GPU without Vulkan is read on the CPU, because WebGPU has to be there to fall back on.

Why processes: the Vulkan loader reads its environment once per process and NVIDIA needs overrides that hide other
GPUs (a host can have an NVIDIA and an Intel GPU); a driver crash or hang can't take the web app down; the WebGPU plugin
can hang at shutdown (ORT PR #29591).

Protocol, one request at a time per helper:
- helper → parent, once: ``{"ready": true, "backend": "openvino"|"webgpu"|"cpu", "selftest": {...}|null,
  "reason": str}``, plus ``"failed": true`` when a GPU helper is on the CPU because its GPU session failed this time,
  and ``"scripts": [str]`` when a Chinese/Japanese or Korean model is left out or reads on the CPU
- parent → helper: ``{"id": n, "frames": N, "height": H, "width": W}`` and a newline, then N×H×W bytes of luma; with
  ``"read": true`` the frames' words are asked for instead of their boxes (a card at a credits start)
- helper → parent: ``{"id": n, "boxes": [N lists of [left, top, right, bottom]]}`` (one list per frame, in frame
  order), ``{"id": n, "text": [N lists of strings]}`` for a read, or ``{"id": n, "error": str}``
- stdin closed → the helper exits 0; no request for ``--idle-exit-s`` → it exits 75.

Both models, detection and recognition, run in the same helper on the same device, and the self-test compares both.

The web app imports this module; it loads no ONNX Runtime or OpenCV (only :func:`main`, in the helper, imports
``textdet``).
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import importlib.metadata
import importlib.util
import itertools
import json
import math
import os
import platform
import queue
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from enum import Enum
from statistics import median
from typing import Any, BinaryIO

import numpy as np
from loguru import logger

from ...gpu.enumeration import METAL_WEBGPU_VENDORS, VULKAN_WEBGPU_VENDORS
from ...gpu.pci import drm_pci_bus_id
from ...shutdown import is_shutting_down, on_shutdown
from ...subprocesses.bounded_process import reap_in_background
from ...utils import redact_secrets, scratch_dir
from .cards import READ_SCALE, RETRY_SCALE
from .devices import (
    choose_ep_device,
    i915_guc_submission,
    intel_uses_guc,
    no_room_reason,
    pin_env_to_gpu,
    sync_intel_submissions,
    worker_pci_bus_id,
)
from .roll_rule import Box

MODULE = "media_preview_generator.markers.credits.textdet_helper"
MODEL_ENV = "MEDIA_PREVIEW_TEXTDET_MODEL"
DEFAULT_MODEL_PATH = "/app/models/ch_PP-OCRv4_det_infer.onnx"
REC_MODEL_ENV = "MEDIA_PREVIEW_TEXTREC_MODEL"
DEFAULT_REC_MODEL_PATH = "/app/models/latin_PP-OCRv5_rec_mobile.onnx"
SCRIPT_DIR_ENV = "MEDIA_PREVIEW_TEXTREC_SCRIPT_DIR"
DEFAULT_SCRIPT_DIR = "/app/models"
CPU_KEY = "cpu"
# What a helper's models run on when they run on the GPU.
GPU_BACKENDS = ("openvino", "webgpu")
_ENGINE_NAMES = {"openvino": "OpenVINO", "webgpu": "WebGPU"}
OPENVINO_PACKAGE = "onnxruntime-ep-openvino"
CREDITS_ON_CPU_PREFIX = "Credits read on the CPU"
# For a device whose credits stay on the CPU for the process (software Vulkan, failed self-test). The worker leaves such
# files out of the "GPU keeps failing" streak by this prefix, which reaches it from a node's run too.
CREDITS_KEPT_ON_CPU_PREFIX = "Credits read on the CPU until restart"
# For a GPU type with no WebGPU path in this app, which a restart doesn't change. Left out of that streak too.
GPU_UNSUPPORTED = "this app can't read credits on this type of GPU. Previews still use the GPU."
CREDITS_GPU_UNSUPPORTED = f"{CREDITS_ON_CPU_PREFIX}: {GPU_UNSUPPORTED}"
# For a request made before the app knows whether the GPU has Vulkan. Says nothing about the GPU either.
VULKAN_CHECK_UNFINISHED = "the Vulkan check didn't finish. It's tried again shortly."
CREDITS_VULKAN_UNKNOWN = f"{CREDITS_ON_CPU_PREFIX}: {VULKAN_CHECK_UNFINISHED}"
# ONNX Runtime threads per helper. Each CPU worker's request gets a helper of its own, so a small number keeps the
# total in line with the worker count the user chose.
THREADS = 2
SELFTEST_FRAMES = 20
# The detector reads a tail with no answer at 320x180 again at a larger size (``cards.RETRY_SCALE``), so the self-test
# also compares the boxes on this many frames of that size.
SELFTEST_LARGE_FRAMES = 8
# ... and reads this many frames of the size a card at a credits start is read at (``cards.READ_SCALE``), whose words
# must match too: the recognition model runs on the same device.
SELFTEST_READ_FRAMES = 3
# GPU/CPU pairs, each run back to back. Every round's boxes must match, so a backend whose answers vary from run to
# run fails; the median of the rounds' own GPU/CPU time ratios goes in the log as information and decides nothing.
SELFTEST_ROUNDS = 7
# Wrong frames the self-test keeps, each side's answer, for the bug-report details line.
SELFTEST_EXAMPLES = 3
# After a GPU helper fails, the requests of the next GPU_RETRY_BASE_S are read on the CPU before the GPU is tried
# again, the wait doubling with each failure in a row up to GPU_RETRY_MAX_S; a success resets it. Every failure costs
# the request that tries the GPU: a failing start seconds of driver setup (up to START_TIMEOUT_S when it hangs), a
# crashed or hung request its own wait (up to REQUEST_TIMEOUT_S) plus a helper restart and self-test. A GPU that keeps
# failing would pay that before every 64-frame request of every file, each about a second of CPU work; the cap keeps
# a GPU that recovers in use within minutes. There is deliberately no "CPU for the rest of the process" switch.
GPU_RETRY_BASE_S = 5.0
GPU_RETRY_MAX_S = 600.0
# After a helper fails while its GPU has others, the GPU keeps one fewer for this long: its workers share the rest. The
# usual reason is a GPU too small for one each, which would fail again on every file.
EXTRA_HELPER_RETRY_S = 600.0
# How often a request waiting for a helper asks whether its job was cancelled and, for a CPU helper, reads the saved CPU
# worker count again, when nothing wakes it sooner.
HELPER_WAIT_POLL_S = 1.0
START_TIMEOUT_S = 120.0
REQUEST_TIMEOUT_S = 60.0
IDLE_EXIT_S = 600.0
IDLE_EXIT_CODE = 75
CHECK_ABSENT_CODE = 3
CHECK_TIMEOUT_S = 30.0
CHECK_RETRY_S = 600.0
CLOSE_GRACE_S = 5.0
KILL_WAIT_S = 5.0
EXIT_CODE_WAIT_S = 2.0
# How much of a failed helper's stderr goes into its error (the debug log and the bug-report details line).
STDERR_TAIL_BYTES = 1000
# After a stuck write is killed, how long the writer thread may take to unwind its EPIPE before close() gives up
# on it and hands the process to the reaper.
WRITER_UNWIND_S = 1.0
# A helper this close to its idle exit is replaced before a request instead of racing its exit timer.
IDLE_RESTART_MARGIN_S = 5.0
# How often a helper checks that the app that started it is still there.
PARENT_CHECK_S = 5.0
# The kernel log the driver hints point to: a Mac has none that names a GPU hang.
_HAS_LINUX_KERNEL_LOG = sys.platform != "darwin"
# VkPhysicalDeviceType values.
VK_OTHER, VK_INTEGRATED_GPU, VK_DISCRETE_GPU, VK_VIRTUAL_GPU, VK_CPU = range(5)
# Vulkan device names of software renderers, whatever device type their driver reports.
_SOFTWARE_RENDERERS = ("llvmpipe", "lavapipe", "swiftshader", "software")
NOT_INSTALLED = "Needs ONNX Runtime and OpenCV, which the Docker image includes; they aren't installed here"
NO_ANSWER = f"The text detection check didn't answer; it is checked again in {CHECK_RETRY_S / 60:g} minutes"
_monotonic = time.monotonic
_perf_counter = time.perf_counter


class TextDetState(str, Enum):
    """Whether credit text detection can run in this process's container."""

    AVAILABLE = "available"
    # Packages or model missing, or the check said so: kept for the process.
    ABSENT = "absent"
    # The check timed out, couldn't start or crashed: asked again after CHECK_RETRY_S.
    UNKNOWN = "unknown"


class HelperError(Exception):
    """A helper process didn't start, answer or read a request.

    ``str(exc)`` is the technical message (for the debug log); ``plain`` finishes the sentence "the GPU ..." for people.
    """

    def __init__(
        self,
        message: str,
        *,
        plain: str | None = None,
        waited_for_exit: bool = False,
        selftest: dict[str, Any] | None = None,
    ) -> None:
        """Keep the technical message and, when there is one, its plain-English form.

        Args:
            message: What went wrong, with the details a developer wants.
            plain: The same in a few plain words that follow "the GPU", or None when there is nothing better than
                "failed".
            waited_for_exit: The raiser already waited ``EXIT_CODE_WAIT_S`` for the helper to exit, so the caller
                needn't wait again (its request holds the helper meanwhile).
            selftest: The accuracy check's counts, when that is what the helper failed.
        """
        super().__init__(message)
        self.plain = plain
        self.waited_for_exit = waited_for_exit
        self.selftest = selftest


class HelperStartError(HelperError):
    """A helper process couldn't start, or a GPU helper came up without its GPU this time."""


class HelperNoRoomError(HelperStartError):
    """A GPU with helpers running has no room for one more (``no_room_reason``): nothing is wrong with the GPU."""


class TextDetUnavailableError(Exception):
    """Text detection can't answer this time (the CPU helper failed)."""


class TextDetCancelledError(Exception):
    """The job was cancelled while its request waited for a helper.

    Not a ``TextDetUnavailableError``: a caller that keeps an earlier answer when text detection fails (the credits
    detector's 640x360 reading) must never keep one for a cancelled job.
    """


class TextDetShuttingDownError(TextDetUnavailableError):
    """The pool is closed: the app is stopping, so nothing read now may be stored as an answer."""


def model_path() -> str:
    """The model file: ``MEDIA_PREVIEW_TEXTDET_MODEL`` (development runs), else the image's copy."""
    return os.environ.get(MODEL_ENV) or DEFAULT_MODEL_PATH


def rec_model_path() -> str:
    """The recognition model file: ``MEDIA_PREVIEW_TEXTREC_MODEL`` (development runs), else the image's copy."""
    return os.environ.get(REC_MODEL_ENV) or DEFAULT_REC_MODEL_PATH


def script_model_dir() -> str:
    """Where the script models are (``textrec.SCRIPT_MODELS``): ``MEDIA_PREVIEW_TEXTREC_SCRIPT_DIR``, else the
    image's."""
    return os.environ.get(SCRIPT_DIR_ENV) or DEFAULT_SCRIPT_DIR


def script_model_paths(directory: str) -> list[str]:
    """The script models present in a directory. Optional: a reader without them reads Latin text only."""
    from . import textrec

    return [path for name in textrec.SCRIPT_MODELS if os.path.isfile(path := os.path.join(directory, name))]


def usable_script_models(textdet: Any, textrec: Any, directory: str) -> tuple[list[str], list[str]]:
    """The script models present in a directory that are their pinned files, and why each other present one is left
    out. A wrong file costs only its own script: the Latin model still reads.
    """
    usable: list[str] = []
    problems: list[str] = []
    for path in script_model_paths(directory):
        try:
            textrec.verify_script_model(path)
        except textdet.ModelError as exc:
            problems.append(f"{exc}, so it is left out")
        else:
            usable.append(path)
    return usable, problems


_state_lock = threading.Lock()
_state: tuple[TextDetState, str, float | None] | None = None


def _find_spec(name: str) -> Any:
    """``importlib.util.find_spec`` (tests replace this one name, never the process-wide function)."""
    return importlib.util.find_spec(name)


def _run_state_check() -> tuple[TextDetState, str]:
    if any(_find_spec(name) is None for name in ("onnxruntime", "cv2", "pyclipper")):
        return TextDetState.ABSENT, NOT_INSTALLED
    path, rec_path = model_path(), rec_model_path()
    for what, where in (("detection", path), ("recognition", rec_path)):
        if not os.path.isfile(where):
            return (
                TextDetState.ABSENT,
                f"Needs the text {what} model, which the Docker image includes; it isn't at {where}",
            )
    try:
        proc = subprocess.run(
            [sys.executable, "-m", MODULE, "--check", "--model", path, "--rec-model", rec_path],
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("Text detection check didn't answer: {}", exc)
        return TextDetState.UNKNOWN, NO_ANSWER
    if proc.returncode == 0:
        return TextDetState.AVAILABLE, ""
    if proc.returncode == CHECK_ABSENT_CODE:
        lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
        return TextDetState.ABSENT, lines[-1] if lines else NOT_INSTALLED
    logger.debug("Text detection check exited {}: {}", proc.returncode, (proc.stderr or "")[-300:])
    return TextDetState.UNKNOWN, NO_ANSWER


def _cached_state() -> tuple[TextDetState, str]:
    global _state
    with _state_lock:
        if _state is not None and (_state[2] is None or _monotonic() < _state[2]):
            return _state[0], _state[1]
        state, reason = _run_state_check()
        _state = (state, reason, _monotonic() + CHECK_RETRY_S if state is TextDetState.UNKNOWN else None)
        return state, reason


def text_detection_state() -> TextDetState:
    """Whether credit text detection can run in this container (checked once per process; UNKNOWN is asked again
    after 10 min)."""
    return _cached_state()[0]


def text_detection_status() -> tuple[bool, str]:
    """``(available, reason)`` for Settings; the reason is "" when available."""
    state, reason = _cached_state()
    return state is TextDetState.AVAILABLE, reason


def forget_text_detection_state() -> None:
    """Forget the cached check (tests)."""
    global _state
    with _state_lock:
        _state = None


@dataclass(frozen=True)
class SelfTest:
    """A GPU session against the CPU on the same frames, over several back-to-back rounds.

    Attributes:
        gpu_ms: The GPU's median milliseconds per frame (logged, not used to decide).
        cpu_ms: The CPU's median milliseconds per frame (logged, not used to decide).
        ratio: The median of each round's own GPU/CPU time ratio (logged, not used to decide).
        same_boxes: Every frame's boxes matched, corner for corner, in every round.
        same_boxes_large: Every larger frame's boxes matched too (``cards.RETRY_SCALE``), or none were compared.
        same_text: Every card-sized frame read the same words (``SELFTEST_READ_FRAMES``), or none were compared.
        pictures: How many frames were compared (small, larger and card-sized).
        wrong: How many of them the GPU answered differently from the CPU, in at least one round.
        blank: Of the wrong ones, how many the GPU found nothing in while the CPU found text.
        examples: The first few wrong frames, each side's answer as short text, for a bug report.
    """

    gpu_ms: float
    cpu_ms: float
    ratio: float
    same_boxes: bool
    same_boxes_large: bool = True
    same_text: bool = True
    pictures: int = 0
    wrong: int = 0
    blank: int = 0
    examples: tuple[dict[str, Any], ...] = ()

    @property
    def use_gpu(self) -> bool:
        """The GPU is used when it finds exactly the CPU's boxes, in the same places and at both sizes, and reads the
        same words, however fast it is: a GPU worker's work runs on its GPU, and the credits answer mustn't depend on
        which one read it."""
        return self.same_boxes and self.same_boxes_large and self.same_text

    @property
    def driver_suspect(self) -> bool:
        """Every wrong frame was empty on the GPU while the CPU found text: that points to a driver problem or a hang,
        not to a small numeric difference."""
        return _driver_suspect(asdict(self))

    def cpu_reason(self) -> str:
        """Why this result keeps the CPU, in plain words (for the helper's ready line and the log)."""
        if self.wrong == 0:
            return "the GPU got the test pictures wrong"
        wrong_of = f"the GPU got {self.wrong} of {self.pictures} test pictures wrong"
        if self.blank == self.wrong:
            return f"{wrong_of} (it found no text in {_all_of(self.wrong)})"
        if self.blank:
            return f"{wrong_of} ({self.blank} with no text at all)"
        return wrong_of


def _all_of(count: int) -> str:
    return {1: "it", 2: "both"}.get(count, f"all {count}")


def _driver_suspect(selftest: dict[str, Any] | None) -> bool:
    """Whether a self-test's counts (``asdict(SelfTest)``) show the GPU answering nothing where the CPU found text."""
    if not selftest:
        return False
    wrong = selftest.get("wrong") or 0
    return wrong > 0 and selftest.get("blank") == wrong


def _compare_frames(
    gpu_frames: Any, cpu_frames: Any, *, size: str = "", examples: list[dict[str, Any]] | None = None
) -> tuple[set[int], set[int]]:
    """The indexes of the frames whose answers differ, and of those the GPU left empty where the CPU found something.

    A frame one side has no answer for counts as empty on that side. Wrong frames not yet in ``examples`` are added to
    it, up to ``SELFTEST_EXAMPLES``, labelled with ``size``.
    """
    gpu_frames, cpu_frames = list(gpu_frames), list(cpu_frames)
    wrong: set[int] = set()
    blank: set[int] = set()
    for index in range(max(len(gpu_frames), len(cpu_frames))):
        gpu_frame = gpu_frames[index] if index < len(gpu_frames) else ()
        cpu_frame = cpu_frames[index] if index < len(cpu_frames) else ()
        if index >= min(len(gpu_frames), len(cpu_frames)) or gpu_frame != cpu_frame:
            wrong.add(index)
            if not any(gpu_frame) and any(cpu_frame):
                blank.add(index)
            noted = examples is not None and any(e["size"] == size and e["frame"] == index for e in examples)
            if examples is not None and not noted and len(examples) < SELFTEST_EXAMPLES:
                examples.append({"size": size, "frame": index, "gpu": str(gpu_frame)[:160],
                                 "cpu": str(cpu_frame)[:160]})  # fmt: skip
    return wrong, blank


def _frame_size(planes: np.ndarray) -> str:
    """The size of (n, H, W) frames as an example's label ("320x180")."""
    _, height, width = planes.shape
    return f"{width}x{height}"


def self_test(
    gpu: Any,
    cpu: Any,
    frames: np.ndarray,
    *,
    clock: Callable[[], float] | None = None,
    warmup: int = 3,
    rounds: int = SELFTEST_ROUNDS,
    large_frames: np.ndarray | None = None,
    read_frames: np.ndarray | None = None,
) -> SelfTest:
    """Run both detectors on the same frames after a warm-up, compare the boxes they find, and time them.

    **The boxes, not their count.** ``count`` is ``len(detect(...))``, so comparing counts costs the same and says
    less: a backend that finds the same *number* of boxes in different *places* passes a count test and then answers
    differently from the CPU everywhere the roll rule reads a position (``roll_rule.overlay_boxes``,
    ``roll_rule.same_roll``, ``roll_rule.reach_back``). This self-test is the only runtime check there is. Its verdict
    is kept for the process.

    The pair is run ``rounds`` times, the GPU and then the CPU back to back, and the boxes must match in every round.
    The timing is reported for the log only: the median of the rounds' own GPU/CPU ratios, which load lasting across a
    round (another job's decode) leaves alone, since it slows both halves alike.

    Args:
        gpu: A detector with ``detect(frames) -> list[tuple[Box, ...]]`` on the GPU.
        cpu: The same on the CPU.
        frames: (n, H, W) uint8 luma.
        clock: Seconds (tests pass a fake); ``time.perf_counter`` by default.
        warmup: Frames each detector runs before timing (session start-up and shader compilation: the first WebGPU
            calls take several times as long as later ones).
        rounds: How many GPU/CPU pairs to run.
        large_frames: (n, H, W) uint8 luma at the detector's larger reading's size, each side's boxes compared once
            after the timed rounds (not timed); None compares none.
        read_frames: (n, H, W) uint8 luma at the size a card is read at, each side's words (``read``) and each
            script model's (``read_scripts``) compared once (not timed); None compares none.

    Returns:
        Each side's median milliseconds per frame, the median per-round ratio, and whether every frame's
        boxes matched, corner for corner, in every round and on the larger frames, and the words read matched.
    """
    now = clock or _perf_counter
    for detector in (gpu, cpu):
        detector.detect(frames[:warmup])

    def timed(detector: Any) -> tuple[list[tuple], float]:
        started = now()
        boxes = detector.detect(frames)
        return boxes, (now() - started) * 1000.0 / len(frames)

    gpu_times: list[float] = []
    cpu_times: list[float] = []
    wrong_small: set[int] = set()
    blank_small: set[int] = set()
    examples: list[dict[str, Any]] = []
    for _ in range(rounds):
        gpu_boxes, gpu_ms = timed(gpu)
        cpu_boxes, cpu_ms = timed(cpu)
        gpu_times.append(gpu_ms)
        cpu_times.append(cpu_ms)
        wrong, blank = _compare_frames(gpu_boxes, cpu_boxes, size=_frame_size(frames), examples=examples)
        wrong_small |= wrong
        blank_small |= blank
    ratios = [g / c if c > 0 else math.inf for g, c in zip(gpu_times, cpu_times, strict=True)]
    wrong_large: set[int] = set()
    blank_large: set[int] = set()
    if large_frames is not None:
        wrong_large, blank_large = _compare_frames(
            gpu.detect(large_frames), cpu.detect(large_frames), size=_frame_size(large_frames), examples=examples
        )
    wrong_read: set[int] = set()
    blank_read: set[int] = set()
    if read_frames is not None:
        wrong_read, blank_read = _compare_frames(
            gpu.read(read_frames), cpu.read(read_frames), size="card words", examples=examples
        )
        wrong_scripts, _ = _compare_frames(
            gpu.read_scripts(read_frames), cpu.read_scripts(read_frames), size="card words, other scripts",
            examples=examples,
        )  # fmt: skip
        wrong_read |= wrong_scripts
    compared = (
        len(frames)
        + len(large_frames if large_frames is not None else ())
        + len(read_frames if read_frames is not None else ())
    )
    return SelfTest(
        round(median(gpu_times), 2),
        round(median(cpu_times), 2),
        round(median(ratios), 4),
        not wrong_small,
        not wrong_large,
        not wrong_read,
        compared,
        len(wrong_small) + len(wrong_large) + len(wrong_read),
        len(blank_small) + len(blank_large) + len(blank_read),
        tuple(examples),
    )


@dataclass(frozen=True)
class HelperSpec:
    """How to start one helper.

    Attributes:
        key: The device key (``device_key``), or a CPU helper's own key (``cpu``, ``cpu#2``, ...).
        backend: ``openvino``, ``webgpu`` or ``cpu``.
        pci_bus_id: The worker GPU's PCI address, for picking the EP device.
        selftest: Run the 20-frame self-test (the first start for a device).
        env: The helper's environment: the GPU pin (``pin_env_to_gpu``) and, on NVIDIA, the app's Vulkan
            overrides. Nothing else selects the GPU, so this field is what makes the helper per-device.
    """

    key: str
    backend: str
    pci_bus_id: str | None
    selftest: bool
    env: dict[str, str]


UNREADABLE = "gave an unreadable answer"
NOT_SPAWNED = "couldn't be started"
STOPPED_READING = "stopped reading requests"


def _exit_plain(code: int | None) -> str:
    """A helper's exit code as the words that follow "the GPU" (negative: killed by that signal)."""
    if code is None:
        return "stopped answering"
    if code < 0:
        try:
            name = signal.Signals(-code).name
        except ValueError:
            name = str(-code)
        return f"crashed (killed by {name})"
    if code > 0:
        return f"crashed (exit code {code})"
    return "exited"


def _report_cpu_fallback(on_cpu: Callable[[str], None] | None, reason: str | None, *, kept: bool = False) -> None:
    """Tell the worker a GPU worker's request is read on the CPU (its row's fallback flag). ``kept``: the device's
    credits stay on the CPU for the process. Never raises: the row is only a display, and the request still has to be
    read."""
    if on_cpu is None or not reason:
        return
    prefix = CREDITS_KEPT_ON_CPU_PREFIX if kept else CREDITS_ON_CPU_PREFIX
    try:
        on_cpu(f"{prefix}: {reason}")
    except Exception as exc:  # see docstring
        logger.debug("Couldn't show the text detection CPU fallback on the worker row: {}", exc)


def device_key(gpu: str | None, gpu_device_path: str | None) -> str:
    """The device a worker's requests go to: its device path (or GPU type), ``cpu`` for a CPU worker.

    A GPU whose device path or type is itself spelt like a CPU helper's key is prefixed so it can never share one.
    """
    if gpu is None:
        return CPU_KEY
    key = gpu_device_path or gpu
    return f"gpu:{key}" if _is_cpu_helper_key(key) else key


def _is_cpu_helper_key(key: str) -> bool:
    return key == CPU_KEY or key.startswith(f"{CPU_KEY}#")


def helper_command(spec: HelperSpec) -> list[str]:
    """``python -m …textdet_helper`` with the spec's arguments."""
    command = [sys.executable, "-m", MODULE, "--backend", spec.backend, "--model", model_path(),
               "--rec-model", rec_model_path(), "--script-dir", script_model_dir(), "--threads", str(THREADS),
               "--idle-exit-s", f"{IDLE_EXIT_S:g}"]  # fmt: skip
    if spec.pci_bus_id:
        command += ["--pci-bus-id", spec.pci_bus_id]
    if not spec.selftest:
        command.append("--no-selftest")
    return command


class _Helper:
    """One running helper process and its answer queue."""

    def __init__(self, proc: subprocess.Popen, stderr_file: BinaryIO, request_timeout_s: float) -> None:
        """Wrap a started helper and start reading its output.

        Args:
            proc: The helper, started with pipes for stdin and stdout.
            stderr_file: The temporary file its stderr goes to (read for the tail of a failure).
            request_timeout_s: Longest wait for one request's answer.

        Raises:
            HelperStartError: No thread to read its output could be started; the process is killed.
        """
        self.proc = proc
        self.ready: dict[str, Any] = {}
        self._stderr = stderr_file
        self._timeout = request_timeout_s
        self._lines: queue.Queue[bytes] = queue.Queue()
        self._next_id = 0
        self._writer: threading.Thread | None = None
        self.last_used = _monotonic()
        try:
            threading.Thread(target=self._pump, daemon=True, name="textdet-helper-out").start()
        except RuntimeError as exc:  # no thread to be had (a process limit): nothing would ever read its answers
            self.kill()
            self._close_pipes()
            raise HelperStartError(f"couldn't start a thread to read it: {exc}", plain=NOT_SPAWNED) from exc

    def _pump(self) -> None:
        try:
            # A closed pipe (the helper is gone, or close() got there first) simply ends the stream.
            with contextlib.suppress(OSError, ValueError):
                assert self.proc.stdout is not None
                for line in iter(self.proc.stdout.readline, b""):
                    self._lines.put(line)
        finally:
            self._lines.put(b"")
        # A helper that left on its idle timer is otherwise reaped only by its device's next request, which may be
        # hours away; until then it shows as <defunct>. A timed wait holds the waitpid lock only for each non-blocking
        # poll, never while it sleeps, so it blocks no other waiter; a poll() landing on one of those instants reads
        # "still running", which every caller already survives (a dead helper fails its request and is replaced).
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(timeout=EXIT_CODE_WAIT_S)

    def read_message(self, timeout_s: float) -> dict[str, Any]:
        """The helper's next JSON line.

        Args:
            timeout_s: Longest wait.

        Returns:
            The decoded message.

        Raises:
            HelperError: Nothing arrived in time, the helper exited, or the line wasn't a JSON object.
        """
        try:
            line = self._lines.get(timeout=timeout_s)
        except queue.Empty:
            raise HelperError(
                f"no answer within {timeout_s:g} s", plain=f"didn't answer within {timeout_s:g} s"
            ) from None
        if not line:
            # The reader thread ends the stream before the process is reaped, so poll() alone would say None.
            code = self.wait_exit(EXIT_CODE_WAIT_S)
            raise HelperError(
                f"the helper exited ({code}){self._stderr_tail()}", plain=_exit_plain(code), waited_for_exit=True
            )
        try:
            message = json.loads(line)
        except ValueError:
            raise HelperError(f"unreadable answer {line[:80]!r}", plain=UNREADABLE) from None
        if not isinstance(message, dict):
            raise HelperError(f"unreadable answer {line[:80]!r}", plain=UNREADABLE)
        return message

    def request(self, planes: np.ndarray, *, read: bool = False) -> list[tuple[Box, ...]] | list[list[str]]:
        """Each plane's text boxes for (n, H, W) uint8 luma planes, or with ``read`` each plane's words.

        Raises:
            HelperError: The helper didn't read the frames, didn't answer, or answered something else.
        """
        frames = np.ascontiguousarray(planes, dtype=np.uint8)
        count, height, width = frames.shape
        self._next_id += 1
        asked = {"id": self._next_id, "frames": count, "height": height, "width": width}
        if read:
            asked["read"] = True
        header = json.dumps(asked).encode()
        # One budget covers sending and answering, so the worst case is the timeout this pool was given, not twice it.
        deadline = _monotonic() + self._timeout
        self._write(header + b"\n" + frames.tobytes(), deadline)
        reply = self.read_message(max(0.0, deadline - _monotonic()))
        self.last_used = _monotonic()
        answer = reply.get("text" if read else "boxes")
        if reply.get("id") != self._next_id or "error" in reply or not isinstance(answer, list) or len(answer) != count:
            raise HelperError(f"bad answer: {str(reply.get('error') or reply)[:200]}", plain=UNREADABLE)
        if read:
            if not all(isinstance(frame, list) and all(isinstance(line, str) for line in frame) for frame in answer):
                raise HelperError("bad answer: a frame's text isn't a list of strings", plain=UNREADABLE)
            return answer
        try:
            return [tuple((int(a), int(b), int(c), int(d)) for a, b, c, d in frame) for frame in answer]
        except (TypeError, ValueError) as exc:
            # A frame's entry that isn't four numbers per box would otherwise reach the roll rule as a row it can't
            # read.
            raise HelperError(f"bad answer: boxes aren't four numbers each ({exc})", plain=UNREADABLE) from exc

    def _write(self, data: bytes, deadline: float) -> None:
        failed: list[BaseException] = []

        def write() -> None:
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (OSError, ValueError) as exc:
                failed.append(exc)

        writer = threading.Thread(target=write, daemon=True, name="textdet-helper-in")
        try:
            writer.start()
        except RuntimeError as exc:  # no thread to be had (a process limit)
            raise HelperError(f"couldn't start a thread to send the frames: {exc}", plain=STOPPED_READING) from exc
        self._writer = writer  # only once started: close() and _reap join it
        budget = max(0.0, deadline - _monotonic())
        writer.join(budget)
        if writer.is_alive():
            self.kill()  # a helper that stopped reading would hold this write forever
            # The kill closes the read end, so the write is about to fail with EPIPE. Waiting for that here keeps
            # close() from finding a writer that is merely unwinding and warning about a process that is already dead.
            writer.join(WRITER_UNWIND_S)
            raise HelperError(f"the helper didn't read a request within {budget:g} s", plain=STOPPED_READING)
        if failed:
            raise HelperError(f"couldn't send the frames: {failed[0]}", plain=STOPPED_READING)

    def exit_code(self) -> int | None:
        """The helper's exit code, or None while it runs."""
        return self.proc.poll()

    def wait_exit(self, timeout_s: float) -> int | None:
        """The exit code once the helper has exited, waiting up to ``timeout_s`` (None: still running).

        Right after its output ends, a helper leaving on its idle timer may not have been reaped yet; reading ``poll()``
        at once would take that for a crash.
        """
        with contextlib.suppress(subprocess.TimeoutExpired):
            return self.proc.wait(timeout=timeout_s)
        return None

    def _stderr_tail(self) -> str:
        with contextlib.suppress(OSError, ValueError):
            self._stderr.seek(0, os.SEEK_END)
            size = self._stderr.tell()
            self._stderr.seek(max(0, size - STDERR_TAIL_BYTES))
            tail = self._stderr.read().decode("utf-8", "replace").strip()
            return f": {tail}" if tail else ""
        return ""

    def kill(self) -> None:
        """Kill the helper's process group (it runs in its own session) and wait a bounded time for it."""
        if self.proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(timeout=KILL_WAIT_S)

    def close(self, grace_s: float) -> None:
        """Stop the helper without ever blocking on its pipes.

        A write stuck in ``stdin.write`` (a helper that stopped reading, a driver hang) holds the pipe's buffer lock, so
        closing stdin then would block this thread; and a process that doesn't die when killed keeps its pipes. Both
        go to a daemon reaper that closes them once they let go.

        Args:
            grace_s: How long the helper may take to leave on its own after stdin closes.
        """
        writer = self._writer
        if writer is not None and writer.is_alive():
            self.kill()
        else:
            with contextlib.suppress(OSError, ValueError):
                assert self.proc.stdin is not None
                self.proc.stdin.close()
            try:
                self.proc.wait(timeout=grace_s)
            except subprocess.TimeoutExpired:
                self.kill()  # the WebGPU plugin can hang at exit
        if self.proc.poll() is None or (writer is not None and writer.is_alive()):
            reap_in_background(
                self.proc,
                what="a text detection helper",
                reaper_name="textdet-helper-reaper",
                collect=self._reap,
                warning="A text detection helper didn't stop when killed",
            )
            return
        self._close_pipes()

    def _reap(self) -> None:
        if self._writer is not None:
            self._writer.join()
        with contextlib.suppress(OSError):
            self.proc.wait()
        self._close_pipes()

    def _close_pipes(self) -> None:
        for stream in (self.proc.stdin, self.proc.stdout, self._stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()


def _start(spec: HelperSpec, *, command: Callable[[HelperSpec], list[str]], popen: Any, start_timeout_s: float,
           request_timeout_s: float) -> _Helper:  # fmt: skip
    """Start one helper and read its ready line.

    Raises:
        HelperError: It couldn't be started, or its first line wasn't a ready line.
    """
    try:
        stderr_file = tempfile.TemporaryFile(dir=scratch_dir())
    except OSError as exc:
        raise HelperStartError(f"couldn't make its temporary file: {exc}", plain=NOT_SPAWNED) from exc
    try:
        proc = popen(command(spec), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr_file, env=spec.env,
                     start_new_session=True)  # fmt: skip
    except OSError as exc:
        stderr_file.close()
        raise HelperStartError(f"couldn't start: {exc}", plain=NOT_SPAWNED) from exc
    helper = _Helper(proc, stderr_file, request_timeout_s)
    try:
        ready = helper.read_message(start_timeout_s)
        if ready.get("ready") is not True or ready.get("backend") not in (*GPU_BACKENDS, "cpu"):
            raise HelperStartError(f"unexpected start line: {str(ready)[:200]}")
    except HelperError as exc:
        helper.kill()
        helper.close(0)
        if isinstance(exc, HelperStartError):
            raise
        raise HelperStartError(str(exc), plain=exc.plain) from exc
    helper.ready = ready
    for problem in ready.get("scripts") or ():
        logger.warning("Credit text on {}: {}", spec.key, problem)
    return helper


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _intel_guc_field(key: str) -> dict[str, bool]:
    """``{"intel_guc": ...}`` for an i915 render node whose GuC submission state sysfs shows, else nothing."""
    try:
        guc = i915_guc_submission(drm_pci_bus_id(key)) if key.startswith("/dev/dri/") else None
    except OSError:
        guc = None
    return {} if guc is None else {"intel_guc": guc}


def _vulkan_device_info() -> Any:
    from ...gpu.vulkan_probe import get_vulkan_device_info

    return get_vulkan_device_info()


def _vulkan_env_overrides() -> dict[str, str]:
    from ...gpu.vulkan_probe import get_vulkan_env_overrides

    return get_vulkan_env_overrides()


class _HelperSlots:
    """The keys of one device's helpers: the ones handed out, and those of them no request holds.

    Used only while the pool's ``_guard`` is held.
    """

    def __init__(self, device: str) -> None:
        self._device = device
        self.keys: list[str] = []
        self.idle: list[str] = []  # the most recently used last

    def take(self) -> str | None:
        """An idle one, the most recently used: the rest stay idle long enough to leave on their own idle timer."""
        return self.idle.pop() if self.idle else None

    def add(self) -> str:
        """A new one, held: the first of ``cpu``, ``cpu#2``, ... or ``cuda:0``, ``cuda:0#2``, ... not handed out."""
        numbered = (f"{self._device}#{number}" for number in itertools.count(2))
        key = next(key for key in itertools.chain([self._device], numbered) if key not in self.keys)
        self.keys.append(key)
        return key

    def give_back(self, key: str) -> None:
        self.idle.append(key)

    def drop(self, key: str) -> None:
        """Take one out, held or idle."""
        self.keys.remove(key)
        if key in self.idle:
            self.idle.remove(key)


@dataclass
class _GpuState:
    """What one GPU device's text detection runs on, and how its last attempts on the GPU went.

    Attributes:
        verdict: ``openvino`` or ``webgpu`` once a helper came up on the GPU with it; ``cpu`` once the GPU proved it
            can't run text detection (no WebGPU path, a software renderer, other boxes than the CPU's), kept for the
            process; None before either, and when OpenVINO failed until WebGPU has been tried.
        failures: Failed attempts on the GPU in a row (a crash, a hang, a start that failed).
        retry_at: ``_monotonic`` time before which the GPU isn't tried again after a start failed.
        cpu_reason: Why its requests are read on the CPU now: the verdict's reason, or the start failure's.
        selftest: The self-test's counts when a mismatch gave the CPU verdict (``asdict(SelfTest)``), else None.
        selftest_reason: The helper's plain sentence for that mismatch (``SelfTest.cpu_reason``).
        sync_logged: The line saying its helpers wait for each batch (``sync_intel_submissions``) was logged.
        slots: Its helpers' keys.
        starting: The newest helper's key until its first request ends. Its memory use shows only then, so no other
            starts before.
        outdated: Helpers that ran while another failed a request. A GPU that hung can keep giving the ones left wrong
            results without an error (issue #403), so what they answer isn't used and they are started again.
        most_helpers: How many it may have until ``share_until``, after one failed beside others.
        share_until: See ``most_helpers`` (``_monotonic``).
        sharing_logged: The line saying its workers take turns was logged.
        on_openvino: Its helpers that run OpenVINO.
        openvino_off: One of them failed, so the ones started from now on run WebGPU.
    """

    slots: _HelperSlots
    verdict: str | None = None
    failures: int = 0
    retry_at: float = 0.0
    cpu_reason: str = ""
    selftest: dict[str, Any] | None = None
    selftest_reason: str = ""
    sync_logged: bool = False
    starting: str | None = None
    outdated: set[str] = field(default_factory=set)
    most_helpers: int = 0
    share_until: float = 0.0
    sharing_logged: bool = False
    on_openvino: set[str] = field(default_factory=set)
    openvino_off: bool = False

    def may_start_another(self) -> bool:
        """Whether a request that finds every helper busy starts one more. The first always does; the others once the
        GPU has passed its accuracy check and its last request worked, one at a time."""
        running = len(self.slots.keys)
        if not running:
            return True
        if self.verdict not in GPU_BACKENDS or self.failures or self.starting is not None:
            return False
        return running < self.most_helpers or _monotonic() >= self.share_until

    def on_cpu_now(self) -> bool:
        """Whether its requests are read on the CPU: a CPU verdict, or waiting out a failure."""
        return self.verdict == "cpu" or _monotonic() < self.retry_at


class TextDetectorPool:
    """Text boxes for luma planes on a worker's device.

    A GPU worker's request goes to a helper on its device that no other request holds, started when they are all busy,
    so workers reading at the same time have one each. Where another can't start or has no room, they take turns with
    the ones there are. A CPU worker's request, or a GPU worker's that can't be on its GPU this time, goes to a CPU
    helper of its own: CPU workers' requests hold at most the saved CPU worker count of them at once (at least one),
    and a GPU worker's request always gets one, as a preview's CPU rerun runs on its own worker. A request with no GPU
    counts as a CPU worker's unless it says ``gpu_worker=True``, as a GPU worker's rerun after a failed GPU decode does
    (the worker's type reaches the detector through ``process_fn``). A helper is held by one request at a time, so it
    is started and used by one thread at a time.
    """

    def __init__(
        self,
        *,
        command: Callable[[HelperSpec], list[str]] = helper_command,
        popen: Any = subprocess.Popen,
        start_timeout_s: float = START_TIMEOUT_S,
        request_timeout_s: float = REQUEST_TIMEOUT_S,
        vulkan_info: Callable[[], Any] | None = None,
        vulkan_env: Callable[[], dict[str, str]] | None = None,
        cpu_limit: Callable[[], int] | None = None,
    ) -> None:
        """Create an empty pool (helpers start on first use).

        Args:
            command: Builds a helper's argv (tests start a fake).
            popen: Starts a process.
            start_timeout_s: Longest wait for a helper's ready line (a GPU start with the self-test included).
            request_timeout_s: Longest wait for one request's answer.
            vulkan_info: The app's Vulkan probe result.
            vulkan_env: The app's Vulkan env overrides (applied to NVIDIA helpers only).
            cpu_limit: The saved CPU worker count, read on every CPU request (the app's pool reads the settings); one
                CPU helper when None.
        """
        self._command, self._popen = command, popen
        self._start_timeout_s, self._request_timeout_s = start_timeout_s, request_timeout_s
        self._vulkan_info = vulkan_info or _vulkan_device_info
        self._vulkan_env = vulkan_env or _vulkan_env_overrides
        self._cpu_limit = cpu_limit or (lambda: 1)
        self._helpers: dict[str, _Helper] = {}
        self._gpus: dict[str, _GpuState] = {}  # device key → its state, for the process lifetime
        self._guard = threading.Lock()
        # Everything below is read and changed only while _guard is held (the conditions share it).
        self._gpu_free = threading.Condition(self._guard)
        self._cpu_free = threading.Condition(self._guard)
        self._cpu_slots = _HelperSlots(CPU_KEY)
        self._cpu_worker_holds = 0  # CPU helpers CPU workers' requests hold now: at most the saved count
        self._gpu_worker_holds = 0  # CPU helpers GPU workers' requests hold now: no limit but the GPU workers
        self._cpu_limit_seen: int | None = None  # the saved count the helpers follow
        # Each read of the saved count takes a ticket; only the latest-started read's value is applied, so a read that
        # began before a save can't undo the resize that save made.
        self._cpu_limit_reads = 0
        self._cpu_limit_applied = 0
        self._closed = False

    def detect_boxes(
        self,
        planes: np.ndarray,
        *,
        gpu: str | None,
        gpu_device_path: str | None,
        gpu_worker: bool | None = None,
        on_cpu: Callable[[str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> list[tuple[Box, ...]]:
        """Text boxes per luma plane on the worker's device.

        Args:
            planes: (n, H, W) uint8.
            gpu: The worker's GPU type, None on a CPU worker.
            gpu_device_path: The worker's device.
            gpu_worker: Whether a GPU worker asks. None means ``gpu is not None``; a GPU worker rereading a file with
                no GPU after its GPU decode failed passes True, so its CPU helper isn't one of the CPU workers'.
            on_cpu: Told why when a request with a GPU is read on the CPU (the worker row's fallback flag).
            cancel_check: True once the job is cancelled; ends a wait for a helper.

        Returns:
            One plane's boxes per plane, each ``(left, top, right, bottom)`` in the plane's own pixels.

        Raises:
            TextDetUnavailableError: The CPU helper failed (the next call starts a new one).
            TextDetCancelledError: The job was cancelled while the request waited for a helper.
            TextDetShuttingDownError: The pool is closed.
        """
        return self._ask(planes, False, gpu, gpu_device_path, gpu_worker, on_cpu, cancel_check)

    def read_text(
        self,
        planes: np.ndarray,
        *,
        gpu: str | None,
        gpu_device_path: str | None,
        gpu_worker: bool | None = None,
        on_cpu: Callable[[str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> list[list[str]]:
        """The words on each luma plane (a card at a credits start, read at full size), on the worker's device exactly
        as :meth:`detect_boxes` routes a request: the same helper, the same GPU fallback.

        Args:
            planes: (n, H, W) uint8.
            gpu: The worker's GPU type, None on a CPU worker.
            gpu_device_path: The worker's device.
            gpu_worker: As :meth:`detect_boxes`.
            on_cpu: As :meth:`detect_boxes`.
            cancel_check: As :meth:`detect_boxes`.

        Returns:
            One plane's text per plane: one entry per box the detection model finds there, top to bottom.

        Raises:
            TextDetUnavailableError: The CPU helper failed (the next call starts a new one).
            TextDetCancelledError: The job was cancelled while the request waited for a helper.
            TextDetShuttingDownError: The pool is closed.
        """
        return self._ask(planes, True, gpu, gpu_device_path, gpu_worker, on_cpu, cancel_check)

    def _ask(
        self,
        planes: np.ndarray,
        read: bool,
        gpu: str | None,
        gpu_device_path: str | None,
        gpu_worker: bool | None,
        on_cpu: Callable[[str], None] | None,
        cancel_check: Callable[[], bool] | None,
    ) -> Any:
        key = device_key(gpu, gpu_device_path)
        self._raise_if_closed()
        if key != CPU_KEY:
            answer = self._on_gpu(key, planes, read, gpu, gpu_device_path, on_cpu, cancel_check)
            if answer is not None:
                return answer
        return self._on_cpu(
            planes,
            for_gpu_worker=key != CPU_KEY if gpu_worker is None else gpu_worker,
            cancel_check=cancel_check,
            read=read,
        )

    def backend_of(self, gpu: str | None, gpu_device_path: str | None) -> str | None:
        """What a worker's text detection runs on now: ``openvino``, ``webgpu``, ``cpu``, or None while its device has
        no verdict and isn't waiting out a failure (its next request tries the GPU).

        Only the tests read it; the app reads :meth:`device_status`.
        """
        key = device_key(gpu, gpu_device_path)
        if key == CPU_KEY:
            return "cpu"
        with self._guard:
            state = self._gpus.get(key)
            if state is None:
                return None
            if state.on_cpu_now():
                return "cpu"
            return state.verdict

    def device_status(self) -> list[dict[str, str]]:
        """Where each GPU device's credits text detection runs now, in key order, for the diagnostic bundle.

        Returns:
            One dict per device that has had a request: ``key``, ``backend`` (``openvino``, ``webgpu``, ``cpu``, or
            ``untested``) and ``reason`` (why it is on the CPU, empty otherwise).
        """
        with self._guard:
            rows = []
            for key, state in sorted(self._gpus.items()):
                on_cpu = state.on_cpu_now()
                backend = "cpu" if on_cpu else state.verdict or "untested"
                rows.append({"key": key, "backend": backend, "reason": state.cpu_reason if on_cpu else ""})
            return rows

    def credits_on_cpu(self) -> list[dict[str, Any]]:
        """The GPU devices whose credits are read on the CPU because their self-test found other results than the
        CPU's, in key order.

        Returns:
            One dict per device: ``key``, ``reason`` (the helper's plain sentence), ``driver_suspect`` and ``selftest``.
        """
        with self._guard:
            return [
                {
                    "key": key,
                    "reason": state.selftest_reason,
                    "driver_suspect": _driver_suspect(state.selftest),
                    "selftest": dict(state.selftest),
                }
                for key, state in sorted(self._gpus.items())
                if state.verdict == "cpu" and state.selftest is not None
            ]

    def reconcile_cpu_helpers(self) -> None:
        """Bring the CPU helpers to the saved CPU worker count now: idle ones beyond it stop at once, busy ones when
        their request ends, and a higher count lets waiting requests start helpers (a settings save calls this; every
        CPU request also reads the count)."""
        self._stop_helpers(self._follow_cpu_limit())

    def close_all(self) -> None:
        """Stop every helper (killed after ``CLOSE_GRACE_S``); the pool serves nothing afterwards.

        A request still in flight is killed with its helper. It must not be read as that GPU failing — the device
        would be sent to the CPU on the way out — and a request that arrives afterwards (a worker thread still
        running at ``atexit``) must not start a fresh process during interpreter shutdown. A request waiting for a
        helper is woken and told the pool is shutting down.
        """
        with self._cpu_free:
            self._closed = True
            helpers, self._helpers = list(self._helpers.values()), {}
            self._cpu_free.notify_all()
            self._gpu_free.notify_all()
        for helper in helpers:
            helper.close(CLOSE_GRACE_S)

    def _raise_if_closed(self) -> None:
        with self._guard:
            closed = self._closed
        if closed or is_shutting_down():
            # A stop kills the helpers with the app, before close_all runs: not a GPU failing.
            raise TextDetShuttingDownError("Text detection is shutting down")

    # ---------------------------------------------------------------------------------------------------- GPU helpers

    def _on_gpu(
        self,
        device: str,
        planes: np.ndarray,
        read: bool,
        gpu: str | None,
        gpu_device_path: str | None,
        on_cpu: Callable[[str], None] | None,
        cancel_check: Callable[[], bool] | None,
    ) -> Any:
        """One request on one of the device's GPU helpers; None when it is to be read on the CPU (``on_cpu`` was told
        why)."""
        # Before a helper is held: a probe due again takes seconds, which the device's other workers needn't wait for.
        vulkan = self._vulkan_info() if gpu in VULKAN_WEBGPU_VENDORS else None
        refused = self._gpu_refused(device, vulkan, gpu)
        while refused is None:
            key = self._take_gpu_helper(device, cancel_check)
            if key is None:
                refused = self._why_on_cpu(device)
                break
            failed = False
            try:
                answer = self._on_helper(
                    key,
                    planes,
                    lambda: self._gpu_spec(device, key, gpu, gpu_device_path),  # noqa: B023 - called in this turn
                    accept=lambda ready, spec: self._accept_gpu_helper(device, ready, gpu, spec),
                    read=read,
                )
                if answer is None:
                    refused = self._why_on_cpu(device)  # the helper just gave the device its CPU verdict
                elif self._gpu_worked(device, key):
                    return answer
            except HelperError as exc:
                self._raise_if_closed()  # close_all killed it: the pool ending, not the GPU failing
                failed = True
                starting = isinstance(exc, HelperStartError)
                # Before the others are counted: how OpenVINO's fared says nothing about how many WebGPU may have.
                if not starting and self._leave_openvino(device, key, exc):
                    continue
                stop = self._keep_one_fewer(device, key, outdate=not starting)
                if isinstance(exc, HelperStartError) and self._shares_instead(device, exc):
                    continue
                if starting and self._leave_openvino(device, key, exc):
                    continue
                refused = self._gpu_failed(device, exc), False
                self._stop_helpers(stop)  # last: a hung driver can hold each up for seconds
            finally:
                self._return_gpu_helper(device, key, failed=failed)
        reason, kept = refused
        _report_cpu_fallback(on_cpu, reason, kept=kept)
        return None

    def _state(self, device: str) -> _GpuState:
        """The device's state, made on its first use (_guard held)."""
        return self._gpus.setdefault(device, _GpuState(_HelperSlots(device)))

    def _take_gpu_helper(self, device: str, cancel_check: Callable[[], bool] | None) -> str | None:
        """The key of a helper on this GPU for one request: an idle one, else a new one when it may have another, else
        the next one freed. None once the GPU's requests are read on the CPU.

        Raises:
            TextDetShuttingDownError: The pool closed (also while waiting).
            TextDetCancelledError: The job was cancelled while waiting (asked outside the pool's lock).
        """
        while True:
            if cancel_check is not None and cancel_check():
                raise TextDetCancelledError("cancelled")
            with self._gpu_free:
                if self._closed:
                    raise TextDetShuttingDownError("Text detection is shutting down")
                state = self._state(device)
                if state.on_cpu_now():
                    return None
                # Only helpers that run count as the GPU's others: one may have left on its idle timer.
                for gone in [key for key in state.slots.idle if not self._runs(key)]:
                    state.slots.drop(gone)
                    state.on_openvino.discard(gone)
                key = state.slots.take()
                if key is None and state.may_start_another():
                    key = state.starting = state.slots.add()
                if key is not None:
                    return key
                self._gpu_free.wait(HELPER_WAIT_POLL_S)

    def _runs(self, key: str) -> bool:
        """Whether the key's helper is running (_guard held)."""
        helper = self._helpers.get(key)
        return helper is not None and helper.exit_code() is None

    def _return_gpu_helper(self, device: str, key: str, *, failed: bool) -> None:
        """Give a helper back. One that failed or is outdated leaves the pool, with its process."""
        stop: list[_Helper] = []
        with self._gpu_free:
            state = self._state(device)
            if state.starting == key:
                state.starting = None
            if failed or key in state.outdated:
                stop = self._retire_gpu_helper(state, key)
            else:
                state.slots.give_back(key)
            self._gpu_free.notify_all()
        self._stop_helpers(stop)

    def _retire_gpu_helper(self, state: _GpuState, key: str) -> list[_Helper]:
        """Take a GPU helper out of the pool (_guard held).

        Returns:
            Its process, if it has one, to stop once _guard is released.
        """
        state.slots.drop(key)
        state.outdated.discard(key)
        state.on_openvino.discard(key)
        helper = self._helpers.pop(key, None)
        return [helper] if helper is not None else []

    def _keep_one_fewer(self, device: str, key: str, *, outdate: bool) -> list[_Helper]:
        """Leave the GPU with one helper fewer for ``EXTRA_HELPER_RETRY_S`` after ``key``'s failed beside others.

        Args:
            device: The device key.
            key: The helper that failed.
            outdate: It failed a request: the busy ones are outdated and the idle ones leave the pool.

        Returns:
            The idle ones' processes, for the caller to stop.
        """
        stop: list[_Helper] = []
        with self._guard:
            state = self._state(device)
            others = [other for other in state.slots.keys if other != key]
            if others:
                state.most_helpers = len(others)
                state.share_until = _monotonic() + EXTRA_HELPER_RETRY_S
            if outdate:
                stop = self._outdate(state, others)
        return stop

    def _outdate(self, state: _GpuState, keys: list[str]) -> list[_Helper]:
        """Use no more answers of these helpers (_guard held): the busy ones are outdated, the idle ones leave the pool.

        Returns:
            The idle ones' processes, to stop once _guard is released.
        """
        stop: list[_Helper] = []
        for key in keys:
            if key in state.slots.idle:
                stop += self._retire_gpu_helper(state, key)
            else:
                state.outdated.add(key)
        return stop

    def _leave_openvino(self, device: str, key: str, exc: HelperError) -> bool:
        """Read this GPU with WebGPU for the rest of the process if the helper that just failed ran OpenVINO.

        Returns:
            Whether it did: the request is asked again, on a WebGPU helper. False too for one this machine couldn't
            start (a full disk, say): OpenVINO wasn't tried, and is again once the GPU's wait is over.
        """
        if exc.plain == NOT_SPAWNED:
            return False
        stop: list[_Helper] = []
        with self._guard:
            state = self._state(device)
            if key not in state.on_openvino:
                return False
            first = not state.openvino_off
            if first:
                state.openvino_off = True
                state.verdict = None  # WebGPU has its own accuracy check to pass
                # One another worker started since this one failed must not go on serving.
                stop = self._outdate(state, [k for k in state.slots.keys if k != key and k in state.on_openvino])
        self._stop_helpers(stop)
        if first:
            error = redact_secrets(str(exc))
            logger.info("Credits on {}: OpenVINO can't be used on this GPU, so WebGPU reads them: {}", device, error)
            self._log_bug_report_details(device, engine="openvino", error=error, selftest=exc.selftest)
        return True

    def _gpu_others(self, device: str) -> int:
        """How many helpers this GPU has besides the one the caller holds."""
        with self._guard:
            return len(self._state(device).slots.keys) - 1

    def _shares_instead(self, device: str, exc: HelperStartError) -> bool:
        """Whether a request whose helper didn't start takes turns with the GPU's others. With none, it is the GPU that
        failed, unless the only thing missing was room beside others that have left since."""
        others = self._gpu_others(device)
        if not others:
            return isinstance(exc, HelperNoRoomError)
        with self._guard:
            state = self._state(device)
            log = logger.debug if state.sharing_logged else logger.info
            state.sharing_logged = True
        why = str(exc) if isinstance(exc, HelperNoRoomError) else f"another couldn't start: {redact_secrets(str(exc))}"
        log("Credits on {}: its workers take turns with {} text reader{}: {}", device, others, "s" * (others > 1), why)
        return True

    def _gpu_refused(self, device: str, vulkan: Any, gpu: str | None) -> tuple[str, bool] | None:
        """Why this request can't try the device's GPU, before any helper: no Vulkan, or no answer yet on whether it has
        it; None: try it.

        Returns:
            As :meth:`_why_on_cpu`.
        """
        with self._guard:
            untested = self._state(device).verdict is None
        if untested and gpu not in METAL_WEBGPU_VENDORS:
            if vulkan is None:
                self._use_cpu(device, GPU_UNSUPPORTED)
                return self._why_on_cpu(device)
            if vulkan.failure:
                return VULKAN_CHECK_UNFINISHED, False
            if vulkan.device is None or vulkan.is_software:
                self._use_cpu(device, "Vulkan reports no hardware GPU")
                return self._why_on_cpu(device)
        return None

    def _why_on_cpu(self, device: str) -> tuple[str, bool]:
        """Why the device's requests are read on the CPU, and whether they stay there because of what its GPU did."""
        with self._guard:
            state = self._state(device)
            reason = state.cpu_reason or "its GPU can't run text detection"
            return reason, state.verdict == "cpu" and reason != GPU_UNSUPPORTED

    def _accept_gpu_helper(self, device: str, ready: dict[str, Any], gpu: str | None, spec: HelperSpec) -> bool:
        """Whether a GPU helper that just came up serves this device; logs and keeps the device's verdict.

        Args:
            device: The device key.
            ready: The helper's ready line.
            gpu: The worker's GPU type.
            spec: How it was started. Nothing can confirm from here that Dawn honoured its PCI address, so that goes
                in the log: two devices reporting the same address is the symptom of a wrong-card landing, and one
                grep finds it.

        Returns:
            True when it came up on the GPU; False when the GPU can't run text detection or finds other boxes than
            the CPU (the device's text detection stays on the CPU for the process).

        Raises:
            HelperError: It came up on the CPU for a reason that isn't a verdict on the GPU: its GPU session failed,
                OpenVINO can't be used on it (WebGPU is tried next), a device that has served from the GPU came back
                without it (a driver reset), or an NVIDIA card's address wasn't known (nvidia-smi gave none), so the
                helper may have had nothing to choose it by. That is a failure of this attempt, and the GPU is tried
                again later.
        """
        backend = ready["backend"]
        reason = ready.get("reason") or "no reason given"
        pci_bus_id = spec.pci_bus_id
        with self._guard:
            state = self._state(device)
            before = state.verdict
            if backend in GPU_BACKENDS and before == "cpu":
                return False  # another failed the accuracy check while this one was starting
            # An OpenVINO helper that was still starting when another failed says nothing about WebGPU.
            settles = before is None and not (backend == "openvino" and state.openvino_off)
            if backend in GPU_BACKENDS and settles:
                state.verdict = backend
        if backend in GPU_BACKENDS:
            if settles:
                test = ready.get("selftest") or {}
                logger.info(
                    "Credit text detection on {}: GPU with {} (median {} ms per frame, CPU {} ms; GPU/CPU {} per round), "
                    "pinned to {}",
                    device,
                    _ENGINE_NAMES[backend],
                    test.get("gpu_ms"),
                    test.get("cpu_ms"),
                    test.get("ratio"),
                    pci_bus_id or "no address (unpinned)",
                )
            return True
        if spec.backend == "openvino" or ready.get("failed") or before in GPU_BACKENDS:
            raise HelperStartError(
                f"it came up on the CPU: {reason}",
                plain="couldn't start its GPU session",
                selftest=ready.get("selftest"),
            )
        # Only a self-test that found other boxes than the CPU's comes back with its results and the CPU.
        selftest = ready.get("selftest")
        if gpu == "NVIDIA" and pci_bus_id is None and selftest is None:
            raise HelperStartError(
                f"it came up on the CPU without an address from nvidia-smi: {reason}",
                plain="couldn't be identified by nvidia-smi",
            )
        self._use_cpu(device, reason, boxes_differ=selftest is not None, selftest=selftest)
        if selftest is not None:
            self._log_bug_report_details(device, pci=pci_bus_id, selftest=selftest)
        return False

    def _use_cpu(
        self, device: str, reason: str, *, boxes_differ: bool = False, selftest: dict[str, Any] | None = None
    ) -> None:
        """Keep the device's text detection on the CPU for the process: its GPU can't run it, or answers differently.

        Args:
            device: The device key.
            reason: Why, as the helper or the checks above put it.
            boxes_differ: The self-test found other results than the CPU's.
            selftest: The self-test's counts (``asdict(SelfTest)``) when ``boxes_differ``.
        """
        with self._guard:
            state = self._state(device)
            already = state.verdict == "cpu"
            state.verdict = "cpu"
            if not already:
                state.cpu_reason = (
                    "this GPU failed its accuracy check. Previews still use the GPU." if boxes_differ else reason
                )
                state.selftest = (selftest or {}) if boxes_differ else None
                state.selftest_reason = reason if boxes_differ else ""
        if already:
            return
        if boxes_differ:
            hint = (
                'That usually points to a GPU driver problem: check the host\'s kernel log for "GPU HANG".'
                if _HAS_LINUX_KERNEL_LOG and _driver_suspect(selftest)
                else "A GPU that reads text differently could put credits markers in the wrong place, so it isn't "
                "used for credits."
            )
            logger.warning(
                "Credits on {}: read on the CPU until the app restarts. In its accuracy check, {}. {} "
                "Previews still use the GPU.",
                device,
                reason,
                hint,
            )
        else:
            logger.info("Credit text detection on {}: CPU ({})", device, reason)

    def _gpu_failed(self, device: str, exc: HelperError) -> str:
        """Count a failed attempt on the GPU (a start, a request, a timeout): this request goes to the CPU, and the GPU
        is tried again after ``GPU_RETRY_BASE_S``, doubling with each failure in a row up to ``GPU_RETRY_MAX_S``. The
        first failure of a run of them is a WARNING; the rest are DEBUG, and :meth:`_gpu_worked` says when the GPU
        answers again. Requests running together fail together when the GPU hangs: one that ends while an earlier
        failure is still waited out doesn't count again.

        Returns:
            Why this request is read on the CPU.
        """
        plain = exc.plain or "failed"
        when = "while starting up" if isinstance(exc, HelperStartError) else "while reading credits"
        reason = f"the GPU {plain} {when}. It's tried again shortly."
        with self._guard:
            state = self._state(device)
            if _monotonic() < state.retry_at:
                logger.debug("Credit text GPU error on {}: {}", device, redact_secrets(str(exc)))
                return state.cpu_reason
            state.failures += 1
            failures = state.failures
            back_off = min(GPU_RETRY_BASE_S * 2 ** min(failures - 1, 32), GPU_RETRY_MAX_S)
            state.retry_at = _monotonic() + back_off
            state.cpu_reason = reason
        # A helper that couldn't even be spawned is this machine, not the GPU driver.
        hint = (
            ""
            if plain == NOT_SPAWNED or not _HAS_LINUX_KERNEL_LOG
            else " If this keeps happening, it's usually the GPU driver: check the host's kernel log for \"GPU HANG\"."
        )
        log = logger.warning if failures == 1 else logger.debug
        log(
            "Credits on {}: the GPU {} {}. This file is read on the CPU and the GPU is tried again in {:g} s.{}",
            device,
            plain,
            when,
            back_off,
            hint,
        )
        error = redact_secrets(str(exc))
        if failures == 1:
            self._log_bug_report_details(device, failed=f"{plain} {when}", error=error)
        else:
            logger.debug("Credit text GPU error on {}: {}", device, error)
        return reason

    def _log_bug_report_details(self, device: str, **details: Any) -> None:
        """One INFO line with what a bug report about this device's credit text needs: the event's own details plus
        the host's kernel, the Vulkan device the app found, and the ONNX Runtime versions. INFO, so it is in the log a
        user attaches without turning on debug logging. Never raises: it is only a log line."""
        try:
            vulkan = getattr(self._vulkan_info(), "device", None)
        except Exception as exc:  # see docstring
            vulkan = f"unknown ({type(exc).__name__})"
        fields = {
            "device": device,
            **details,
            "vulkan": vulkan,
            "kernel": platform.release(),
            **_intel_guc_field(device),
            "onnxruntime": _package_version("onnxruntime"),
            "webgpu_ep": _package_version("onnxruntime-ep-webgpu"),
            "openvino_ep": _package_version(OPENVINO_PACKAGE),
        }
        logger.info("Credit text details for a bug report: {}", json.dumps(fields, default=str))

    def _gpu_worked(self, device: str, key: str) -> bool:
        """Note that a helper answered. False when its answer isn't to be used: another failed meanwhile (see
        ``_GpuState.outdated``)."""
        with self._guard:
            state = self._state(device)
            if key in state.outdated:
                return False
            failed = state.failures
            state.failures, state.retry_at = 0, 0.0
        if failed:
            logger.info(
                "Credit text detection on {}: back on the GPU after {} failed request{}",
                device,
                failed,
                "s" * (failed > 1),
            )
        return True

    def _gpu_spec(self, device: str, key: str, gpu: str | None, gpu_device_path: str | None) -> HelperSpec:
        """How to start the helper ``key`` on this GPU.

        Raises:
            HelperNoRoomError: The GPU has others and no room for one more.
        """
        pci_bus_id = worker_pci_bus_id(gpu, gpu_device_path)
        others = self._gpu_others(device)
        no_room = no_room_reason(gpu, pci_bus_id, others) if others else None
        if no_room is not None:
            raise HelperNoRoomError(no_room)
        env = dict(os.environ)
        if gpu == "NVIDIA":
            # NVIDIA's ICD only loads with these; they hide other vendors' GPUs, so only NVIDIA helpers
            # get them.
            env.update(self._vulkan_env())
        # The EP device object picks the provider, not the GPU. This is what puts the helper on the
        # worker's own card, so two GPU workers don't both land on GPU 0.
        env = pin_env_to_gpu(env, pci_bus_id)
        # Every start, not only the self-tested first one: a later helper serves without a self-test.
        sync = i915_guc_submission(pci_bus_id) is False
        if sync:
            env = sync_intel_submissions(env)
        # Without GuC, Mesa's driver needed a workaround before its answers were right; Intel's OpenCL driver, which
        # OpenVINO runs on, is untested there.
        openvino = gpu == "INTEL" and intel_uses_guc(pci_bus_id) and _package_version(OPENVINO_PACKAGE) is not None
        with self._guard:
            state = self._state(device)
            log_sync = sync and not state.sync_logged
            state.sync_logged |= sync
            if openvino and not state.openvino_off:
                engine = "openvino"
                state.on_openvino.add(key)
            else:
                engine = "webgpu"
                state.on_openvino.discard(key)
            passed = state.verdict == engine  # its accuracy check on this GPU
        if log_sync:
            logger.info(
                "Credits on {}: this Intel GPU runs without GuC, so its credit work waits for each step to finish."
                " A little slower; without it, Intel GPUs like this one read text wrong.",
                device,
            )
        return HelperSpec(device, engine, pci_bus_id, not passed, env)

    # ---------------------------------------------------------------------------------------------------- CPU helpers

    def _on_cpu(
        self,
        planes: np.ndarray,
        *,
        for_gpu_worker: bool,
        cancel_check: Callable[[], bool] | None = None,
        read: bool = False,
    ) -> Any:
        key = self._take_cpu_helper(for_gpu_worker, cancel_check)
        try:
            answer = self._on_helper(key, planes, lambda: self._cpu_spec(key), read=read)
        except HelperError as exc:
            self._raise_if_closed()  # close_all killed it: the pool ending, not text detection failing
            raise TextDetUnavailableError(f"Text detection failed: {exc}") from exc
        finally:
            self._return_cpu_helper(key, for_gpu_worker)
        if answer is None:  # pragma: no cover - a CPU helper either serves or raises
            raise TextDetUnavailableError("Text detection failed: the CPU helper didn't answer")
        return answer

    def _read_cpu_limit(self) -> int:
        """The saved CPU worker count. Never read while _guard is held: the settings have a lock of their own."""
        return max(0, int(self._cpu_limit()))

    def _follow_cpu_limit(self) -> list[_Helper]:
        """Read the saved CPU worker count and follow it if it changed.

        Returns:
            The processes of idle helpers the lower count leaves no room for, to stop once _guard is released (already
            out of the pool).
        """
        with self._cpu_free:
            self._cpu_limit_reads += 1
            ticket = self._cpu_limit_reads
        limit = self._read_cpu_limit()
        with self._cpu_free:
            # A read that began before one already applied may hold a value from before the last save.
            if self._closed or ticket < self._cpu_limit_applied:
                return []
            self._cpu_limit_applied = ticket
            if limit == self._cpu_limit_seen:
                return []
            self._cpu_limit_seen = limit
            return self._resize_cpu_helpers()

    def _cpu_worker_cap(self) -> int:
        """How many CPU helpers CPU workers' requests may hold at once (_guard held)."""
        return max(1, self._cpu_limit_seen or 0)

    def _take_cpu_helper(self, for_gpu_worker: bool, cancel_check: Callable[[], bool] | None = None) -> str:
        """A CPU helper's key for one request: an idle one, else a new one, when this kind of request has room; else
        the next one freed. A GPU worker's request always has room.

        Raises:
            TextDetShuttingDownError: The pool closed (also while waiting).
            TextDetCancelledError: The job was cancelled while waiting (asked outside the pool's lock).
        """
        while True:
            if cancel_check is not None and cancel_check():
                raise TextDetCancelledError("cancelled")
            # Old helpers are stopped before a key is taken, so nothing can fail between taking one and using it.
            self._stop_helpers(self._follow_cpu_limit())
            with self._cpu_free:
                if self._closed:
                    raise TextDetShuttingDownError("Text detection is shutting down")
                if for_gpu_worker or self._cpu_worker_holds < self._cpu_worker_cap():
                    key = self._cpu_slots.take() or self._cpu_slots.add()
                    if for_gpu_worker:
                        self._gpu_worker_holds += 1
                    else:
                        self._cpu_worker_holds += 1
                    return key
                # Woken by a returned helper, a resize or close_all; the timeout reads the saved count again.
                self._cpu_free.wait(HELPER_WAIT_POLL_S)

    def _resize_cpu_helpers(self) -> list[_Helper]:
        """Follow a changed saved count (_guard held): idle helpers beyond what CPU workers may hold now, plus the
        ones GPU workers hold, leave the pool. Busy CPU workers' helpers beyond the count go when they are returned.
        An unchanged count changes nothing, so helpers GPU workers use between two of their requests aren't stopped
        and started again.

        Returns:
            The processes to stop once _guard is released (already out of the pool).
        """
        target = self._cpu_worker_cap() + self._gpu_worker_holds
        stop: list[_Helper] = []
        while len(self._cpu_slots.keys) > target and self._cpu_slots.idle:
            stop += self._retire_cpu_helper(self._cpu_slots.idle[0])  # the least recently used first
        self._cpu_free.notify_all()  # a higher count lets waiting requests take helpers
        return stop

    def _retire_cpu_helper(self, key: str) -> list[_Helper]:
        """Take a CPU helper out of the pool (_guard held), its process with it: a helper started later under the same
        key is a new one, which stopping this one's process can't touch."""
        self._cpu_slots.drop(key)
        helper = self._helpers.pop(key, None)
        return [helper] if helper is not None else []

    def _return_cpu_helper(self, key: str, for_gpu_worker: bool) -> None:
        stop: list[_Helper] = []
        with self._cpu_free:
            if for_gpu_worker:
                self._gpu_worker_holds -= 1
                beyond_the_count = False
            else:
                self._cpu_worker_holds -= 1
                # The others still hold as many as the count allows: this one is beyond a count that went down.
                beyond_the_count = self._cpu_worker_holds >= self._cpu_worker_cap()
            if beyond_the_count or self._closed:
                stop = self._retire_cpu_helper(key)
            else:
                self._cpu_slots.give_back(key)
            self._cpu_free.notify()
        self._stop_helpers(stop)

    def _cpu_spec(self, key: str) -> HelperSpec:
        return HelperSpec(key, "cpu", None, False, pin_env_to_gpu(os.environ, None))

    @staticmethod
    def _stop_helpers(helpers: list[_Helper]) -> None:
        for helper in helpers:
            helper.kill()
            helper.close(0)

    # ------------------------------------------------------------------------------------------------- every helper

    def _on_helper(
        self,
        key: str,
        planes: np.ndarray,
        spec_for: Callable[[], HelperSpec],
        *,
        accept: Callable[[dict[str, Any], HelperSpec], bool] | None = None,
        read: bool = False,
    ) -> Any:
        for attempt in (1, 2):
            helper = self._helper(key, spec_for, accept)
            if helper is None:
                return None  # a GPU helper that came up on the CPU for good: the request goes to a CPU helper
            try:
                return helper.request(planes, read=read)
            except HelperError as exc:
                code = helper.exit_code() if exc.waited_for_exit else helper.wait_exit(EXIT_CODE_WAIT_S)
                self._drop(key)
                if code != IDLE_EXIT_CODE:
                    raise
                if attempt == 2:
                    # Two idle exits in a row is not the idle timer: something ends the helper on every request.
                    raise HelperError("the helper went idle twice in a row", plain="kept stopping") from None
        return None  # pragma: no cover - the loop always returns or raises

    def _helper(
        self,
        key: str,
        spec_for: Callable[[], HelperSpec],
        accept: Callable[[dict[str, Any], HelperSpec], bool] | None,
    ) -> _Helper | None:
        """The key's running helper, started (again) when there is none, it has exited, or it is about to leave on its
        idle timer.

        Args:
            key: A helper's key, taken for this request: no other holds it.
            spec_for: How to start it.
            accept: For a GPU helper: whether one that just came up serves (``_accept_gpu_helper``).

        Returns:
            The helper, or None when a GPU helper came up on the CPU for good.

        Raises:
            HelperError: It couldn't be started, it came up on the CPU this time only, or a GPU helper exited between
                requests (it crashed).
        """
        with self._guard:
            helper = self._helpers.get(key)
        if helper is not None:
            code = helper.exit_code()
            if code is not None:
                self._drop(key)
                helper = None
                # A CPU helper is started again whatever it exited with, so both of its codes take this same path.
                if not _is_cpu_helper_key(key) and code != IDLE_EXIT_CODE:
                    raise HelperError(f"it exited {code} between requests", plain=_exit_plain(code))
            elif _monotonic() - helper.last_used > IDLE_EXIT_S - IDLE_RESTART_MARGIN_S:
                self._drop(key)  # about to leave on its idle timer: start a new one rather than race it
                helper = None
        if helper is not None:
            return helper
        self._raise_if_closed()
        spec = spec_for()
        helper = _start(
            spec,
            command=self._command,
            popen=self._popen,
            start_timeout_s=self._start_timeout_s,
            request_timeout_s=self._request_timeout_s,
        )
        with self._guard:
            closed = self._closed
            if not closed:
                self._helpers[key] = helper
        if closed:
            # close_all ran while this one started and won't see it: nothing else would ever stop it.
            helper.kill()
            helper.close(0)
            self._raise_if_closed()
        if accept is not None:
            try:
                accepted = accept(helper.ready, spec)
            except HelperError:
                self._drop(key)
                raise
            if not accepted:
                self._drop(key)
                return None
            if spec.backend == "openvino" and spec.selftest:
                # Compiling the models left about 1.7 GB in this helper that it can't hand back. Intel's driver has them
                # in its cache on disk now, so the next one is up in seconds and stays near 0.5 GB.
                self._drop(key)
                return self._helper(key, spec_for, accept)
        return helper

    def _drop(self, key: str) -> None:
        with self._guard:
            helper = self._helpers.pop(key, None)
        if helper is not None:
            helper.kill()
            helper.close(0)


_pool: TextDetectorPool | None = None
_pool_lock = threading.Lock()
# Where the process pool's CPU helper count comes from when not the saved settings: a remote node has none.
_cpu_limit_source: Callable[[], int] | None = None


def set_cpu_limit_source(source: Callable[[], int] | None) -> None:
    """Size the process pool's CPU helpers by ``source()`` instead of the saved CPU worker count (None: the settings).

    Args:
        source: Read on every CPU request, like the saved count.
    """
    global _cpu_limit_source
    _cpu_limit_source = source


def _cpu_limit() -> int:
    source = _cpu_limit_source
    return source() if source is not None else _configured_cpu_workers()


def get_textdet_pool() -> TextDetectorPool:
    """The process's helper pool: its CPU helpers follow the saved CPU worker count (or what
    :func:`set_cpu_limit_source` set), and its helpers stop at exit."""
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = TextDetectorPool(cpu_limit=_cpu_limit)
            atexit.register(_pool.close_all)
            on_shutdown(_pool.close_all, name="text detection helpers")
        return _pool


def reconcile_textdet_cpu_helpers() -> None:
    """Bring the process pool's CPU helpers to the saved CPU worker count (a settings save calls this).

    Starts no pool: before any text detection there are no helpers to resize.
    """
    with _pool_lock:
        pool = _pool
    if pool is not None:
        pool.reconcile_cpu_helpers()


def credits_on_cpu_devices() -> list[dict[str, Any]]:
    """The process pool's GPU devices whose credits are read on the CPU after a self-test mismatch.

    Starts no pool: before any text detection there is nothing to report.
    """
    with _pool_lock:
        pool = _pool
    return pool.credits_on_cpu() if pool is not None else []


def credits_text_devices() -> list[dict[str, str]]:
    """Where each GPU device's credits text detection runs (see :meth:`TextDetectorPool.device_status`).

    Starts no pool: before any text detection there is nothing to report.
    """
    with _pool_lock:
        pool = _pool
    return pool.device_status() if pool is not None else []


def _configured_cpu_workers() -> int:
    """The saved CPU worker count (Settings → Workers), or 1 when it can't be read.

    Only the app's settings, never loaded here: a process that hasn't loaded them gets 1.
    """
    try:
        from ...web.settings_manager import peek_settings_manager

        settings = peek_settings_manager()
        if settings is not None:
            from ...worker_groups import configured_cpu_workers_for

            # Each CPU worker's peak over the week, on this machine: a group's hours ending leaves its workers
            # finishing their files, and a node's members run their own helpers.
            return configured_cpu_workers_for(settings.worker_groups, "intro_credits")
        return 1
    except Exception as exc:  # a helper count must never fail a request
        logger.debug("Couldn't read the CPU worker count for text detection, so one CPU helper: {}", exc)
        return 1


# ----------------------------------------------------------------------------------------------- the helper process


def _send(protocol: BinaryIO, message: dict[str, Any]) -> None:
    protocol.write(json.dumps(message).encode() + b"\n")


def _send_text(protocol: BinaryIO, text: str) -> None:
    protocol.write(text.encode() + b"\n")


def _vulkan_adapters() -> list[tuple[str, int]] | None:
    """Each Vulkan device this process's environment exposes, as ``(name, VkPhysicalDeviceType)``.

    The helper's environment is what pins it to its GPU (``pin_env_to_gpu``: the device-select layer then reports only
    that device), and Dawn takes an adapter from this same list, so this is what WebGPU can run on. Asked through the
    Vulkan loader itself (the image has no Vulkan tools); a separate instance, gone before Dawn starts its own.

    Returns:
        The devices in the loader's order, or None when Vulkan can't be asked (no loader, no instance, or anything
        else going wrong: the check is then skipped and the WebGPU session itself says whether there's an adapter).
    """
    try:
        return _ask_vulkan_loader()
    except Exception as exc:  # a broken check must never count as a GPU failure
        logger.debug("Couldn't list the Vulkan devices: {}: {}", type(exc).__name__, exc)
        return None


def _ask_vulkan_loader() -> list[tuple[str, int]] | None:
    import ctypes

    class AppInfo(ctypes.Structure):
        _fields_ = [("sType", ctypes.c_int), ("pNext", ctypes.c_void_p), ("pApplicationName", ctypes.c_char_p),
                    ("applicationVersion", ctypes.c_uint32), ("pEngineName", ctypes.c_char_p),
                    ("engineVersion", ctypes.c_uint32), ("apiVersion", ctypes.c_uint32)]  # fmt: skip

    class InstanceInfo(ctypes.Structure):
        _fields_ = [("sType", ctypes.c_int), ("pNext", ctypes.c_void_p), ("flags", ctypes.c_uint32),
                    ("pApplicationInfo", ctypes.POINTER(AppInfo)), ("enabledLayerCount", ctypes.c_uint32),
                    ("ppEnabledLayerNames", ctypes.c_void_p), ("enabledExtensionCount", ctypes.c_uint32),
                    ("ppEnabledExtensionNames", ctypes.c_void_p)]  # fmt: skip

    try:
        vk = ctypes.CDLL("libvulkan.so.1")
        vk.vkCreateInstance.argtypes = [ctypes.POINTER(InstanceInfo), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        vk.vkCreateInstance.restype = ctypes.c_int
        vk.vkEnumeratePhysicalDevices.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        vk.vkEnumeratePhysicalDevices.restype = ctypes.c_int
        vk.vkGetPhysicalDeviceProperties.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        vk.vkGetPhysicalDeviceProperties.restype = None
        vk.vkDestroyInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        vk.vkDestroyInstance.restype = None
        # sType 0 and 1: VK_STRUCTURE_TYPE_APPLICATION_INFO and _INSTANCE_CREATE_INFO; Vulkan 1.1.
        app = AppInfo(0, None, b"textdet", 0, None, 0, (1 << 22) | (1 << 12))
        info = InstanceInfo(1, None, 0, ctypes.pointer(app), 0, None, 0, None)
        instance = ctypes.c_void_p()
        if vk.vkCreateInstance(ctypes.byref(info), None, ctypes.byref(instance)) != 0:
            return None
    except (OSError, AttributeError):
        return None
    try:
        count = ctypes.c_uint32(0)
        if vk.vkEnumeratePhysicalDevices(instance, ctypes.byref(count), None) != 0:
            return None
        handles = (ctypes.c_void_p * count.value)()
        if vk.vkEnumeratePhysicalDevices(instance, ctypes.byref(count), handles) not in (0, 5):  # 5: VK_INCOMPLETE
            return None
        adapters = []
        for handle in handles[: count.value]:
            # VkPhysicalDeviceProperties: apiVersion, driverVersion, vendorID, deviceID (uint32 each), deviceType
            # (a 4-byte enum) at byte 16, then deviceName[256]; the limits after it make the whole under 1 KB.
            properties = ctypes.create_string_buffer(4096)
            vk.vkGetPhysicalDeviceProperties(handle, properties)
            raw = properties.raw
            name = raw[20:276].split(b"\0", 1)[0].decode("utf-8", "replace")
            adapters.append((name, int.from_bytes(raw[16:20], sys.byteorder)))
        return adapters
    finally:
        vk.vkDestroyInstance(instance, None)


def _software_adapter(adapters: list[tuple[str, int]] | None) -> str | None:
    """The software renderer WebGPU would run on, or None when there is a GPU to run on (or nothing is known).

    Dawn prefers any GPU adapter to a CPU one, so it lands on a software renderer only when that is all the helper's
    environment leaves it: when a GPU's own Vulkan driver doesn't load in the container, say.

    Args:
        adapters: From :func:`_vulkan_adapters`.

    Returns:
        The software renderer's name, e.g. ``llvmpipe (LLVM 19.1.1, 256 bits)``.
    """
    if not adapters:
        return None
    for name, kind in adapters:
        if kind != VK_CPU and not any(renderer in name.lower() for renderer in _SOFTWARE_RENDERERS):
            return None
    return adapters[0][0]


class _Engine:
    """A helper's two models on one device: each frame's text boxes and, for a card at a credits start, its words."""

    def __init__(self, detector: Any, reader: Any) -> None:
        self._detector, self._reader = detector, reader

    @property
    def backend(self) -> str:
        """``openvino``, ``webgpu`` or ``cpu``: where both models run."""
        return self._detector.backend

    def detect(self, planes: np.ndarray) -> list[tuple[Box, ...]]:
        return self._detector.detect(planes)

    def read(self, planes: np.ndarray) -> list[list[str]]:
        return self._reader.read(planes)

    def read_scripts(self, planes: np.ndarray) -> list[list[str]]:
        return self._reader.read_scripts(planes)


def _start_detector(textdet: Any, textrec: Any, args: argparse.Namespace) -> tuple[_Engine, dict[str, Any]]:
    """The models this helper serves with, and the ready line saying which backend won and why.

    A GPU helper serves from the GPU when its sessions are on a hardware adapter and, on a device's first start,
    the self-test finds the CPU's boxes and reads its words. Otherwise the ready line says ``cpu`` with the reason, and
    ``failed`` when that reason is a failure this time (a session or self-test that raised) rather than a verdict on the
    GPU.

    Raises:
        ModelError: A model file is missing or isn't the pinned one.
    """
    built: list[_Engine] = []

    def engine(detection: Any, recognition: Any, scripts: list[Any], backend: str) -> _Engine:
        detector = textdet.TextDetector(detection, backend=backend)
        return _Engine(detector, textrec.TextReader(detector, recognition, scripts))

    script_paths, script_problems = usable_script_models(textdet, textrec, args.script_dir)

    def cpu() -> _Engine:
        # Built only when it is going to be used: on the --no-selftest path a CPU session would otherwise keep its
        # ONNX Runtime arena and intra-op threads for the helper's whole life without ever running a frame.
        if not built:
            built.append(
                engine(
                    textdet.cpu_session(args.model, args.threads),
                    textrec.cpu_session(args.rec_model, args.threads),
                    [textrec.script_cpu_session(path, args.threads) for path in script_paths],
                    "cpu",
                )
            )
        return built[0]

    def ready(backend: str, selftest: dict[str, Any] | None, reason: str, **more: Any) -> dict[str, Any]:
        line = {"backend": backend, "selftest": selftest, "reason": reason, **more}
        return {**line, "scripts": script_problems} if script_problems else line

    if args.backend == "cpu":
        return cpu(), ready("cpu", None, "")
    name = _ENGINE_NAMES[args.backend]
    try:
        if args.backend == "openvino":
            found = textdet.openvino_devices()
            index = choose_ep_device([dict(d.ep_metadata) for d in found], args.pci_bus_id)
        else:
            found = textdet.webgpu_devices()
            index = choose_ep_device([dict(d.device.metadata) for d in found], args.pci_bus_id)
        if index is None:
            return cpu(), ready("cpu", None, f"no {name} device is this GPU ({len(found)} found)")
        software = _software_adapter(_vulkan_adapters()) if args.backend == "webgpu" else None
        if software is not None:
            # Not a GPU: it finds the CPU's boxes, so the self-test alone would keep it.
            return cpu(), ready("cpu", None, f"WebGPU would run on {software}, a software renderer, not on this GPU")
        detection = textdet.gpu_session(args.model, found[index], args.threads)
        recognition = textrec.gpu_session(args.rec_model, found[index], args.threads)
        try:
            scripts = [textrec.script_gpu_session(path, found[index], args.threads) for path in script_paths]
        except Exception as exc:  # optional models: they read on the CPU, the GPU keeps the rest
            scripts = [textrec.script_cpu_session(path, args.threads) for path in script_paths]
            script_problems.append(f"the other scripts' models read on the CPU: {type(exc).__name__}: {exc}")
        gpu = engine(detection, recognition, scripts, args.backend)
        if not args.selftest:
            return gpu, ready(args.backend, None, "")
        result = self_test(
            gpu,
            cpu(),
            textdet.synthetic_frames(SELFTEST_FRAMES),
            large_frames=textdet.synthetic_frames(SELFTEST_LARGE_FRAMES, scale=RETRY_SCALE),
            read_frames=textdet.synthetic_frames(SELFTEST_READ_FRAMES, scale=READ_SCALE),
        )
    except textdet.ModelError:
        raise
    except textdet.GpuSessionError as exc:
        # Expected on a host whose Vulkan environment leaves Dawn no adapter, or a GPU Dawn rejects, for the
        # detection or Latin model (the error names which): both run on the worker's one device, so the GPU can't run
        # credit text here.
        # ONNX Runtime has already printed its own "falling back to CPUExecutionProvider" block to stderr above this.
        return cpu(), ready("cpu", None, f"this GPU has no usable {name} adapter: {exc}")
    except Exception as exc:  # any EP or driver failure means the CPU, this time
        return cpu(), ready("cpu", None, f"the {name} session failed: {type(exc).__name__}: {exc}", failed=True)
    if result.use_gpu:
        return gpu, ready(args.backend, asdict(result), "")
    return cpu(), ready("cpu", asdict(result), result.cpu_reason())


def _exit_with_parent() -> None:
    """Stop this helper soon after the app that started it is gone. An idle helper sees its stdin close; one stuck in
    the GPU driver doesn't, and on a Mac node no container's end stops it."""
    parent = os.getppid()

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(PARENT_CHECK_S)
        os._exit(0)

    threading.Thread(target=watch, name="parent-check", daemon=True).start()


def _serve(engine: Any, protocol: BinaryIO, idle_exit_s: float) -> int:
    stdin = sys.stdin.buffer
    # poll, not select: select() raises ValueError for any descriptor at or above FD_SETSIZE (1024).
    requests = select.poll()
    requests.register(stdin, select.POLLIN)
    while True:
        # The parent waits for each answer before it sends again, so nothing sits in stdin's buffer between requests.
        # A closed stdin wakes the poll too (POLLHUP), and readline() below then sees the end of the stream.
        if not requests.poll(idle_exit_s * 1000):
            return IDLE_EXIT_CODE
        header = stdin.readline()
        if not header:
            return 0
        request = json.loads(header)
        shape = (int(request["frames"]), int(request["height"]), int(request["width"]))
        data = stdin.read(shape[0] * shape[1] * shape[2])
        if len(data) != shape[0] * shape[1] * shape[2]:
            return 0
        planes = np.frombuffer(data, np.uint8).reshape(shape)
        try:
            if request.get("read"):
                _send(protocol, {"id": request["id"], "text": engine.read(planes)})
            else:
                _send(protocol, {"id": request["id"], "boxes": engine.detect(planes)})
        except Exception as exc:  # the parent decides what a failed request means
            _send(protocol, {"id": request["id"], "error": f"{type(exc).__name__}: {exc}"})


def main(argv: list[str] | None = None) -> int:
    """The helper process: ``--check`` once, or serve each frame's text boxes (or words) until stdin closes or it has
    been idle.

    Args:
        argv: Command-line arguments (``sys.argv[1:]`` when None).

    Returns:
        0, IDLE_EXIT_CODE, or CHECK_ABSENT_CODE when the packages or the model aren't usable.
    """
    parser = argparse.ArgumentParser(prog=f"python -m {MODULE}")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--backend", choices=(*GPU_BACKENDS, "cpu"), default="cpu")
    parser.add_argument("--model", default=model_path())
    parser.add_argument("--rec-model", default=rec_model_path())
    parser.add_argument("--script-dir", default=script_model_dir())
    parser.add_argument("--threads", type=int, default=THREADS)
    parser.add_argument("--pci-bus-id", default=None)
    parser.add_argument("--no-selftest", dest="selftest", action="store_false")
    parser.add_argument("--idle-exit-s", type=float, default=IDLE_EXIT_S)
    args = parser.parse_args(argv)
    _exit_with_parent()
    protocol = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)  # a native library printing to stdout must not corrupt the protocol
    try:
        from . import textdet, textrec
    except ImportError as exc:
        _send_text(protocol, f"{NOT_INSTALLED} ({exc})")
        return CHECK_ABSENT_CODE
    try:
        if args.check:
            detector = textdet.TextDetector(textdet.cpu_session(args.model, args.threads), backend="cpu")
            detector.detect(textdet.synthetic_frames(1))
            paths, _ = usable_script_models(textdet, textrec, args.script_dir)
            reader = textrec.TextReader(
                detector,
                textrec.cpu_session(args.rec_model, args.threads),
                [textrec.script_cpu_session(path, args.threads) for path in paths],
            )
            card = textdet.synthetic_frames(1, scale=RETRY_SCALE)
            reader.read(card)
            reader.read_scripts(card)
            return 0
        engine, ready = _start_detector(textdet, textrec, args)
    except textdet.ModelError as exc:
        _send_text(protocol, str(exc))
        return CHECK_ABSENT_CODE
    _send(protocol, {"ready": True, **ready})
    return _serve(engine, protocol, args.idle_exit_s)


if __name__ == "__main__":
    sys.exit(main())
