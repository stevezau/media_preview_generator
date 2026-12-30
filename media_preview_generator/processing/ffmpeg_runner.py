"""FFmpeg subprocess runner for the per-file thumbnail pipeline and the chapter grabs.

:func:`create_ffmpeg_runner` captures the settings for one media file and returns a callable that runs FFmpeg
once: it builds the command and filter chain, follows the progress lines, stops a stalled or cancelled run and
reports why a run failed::

    run = create_ffmpeg_runner(video_file=..., output_folder=..., ...)
    rc, seconds, speed, stderr_lines = run(use_skip=True, init_vulkan=use_libplacebo)

``generator.generate_images`` calls it once per tier of its retry cascade. The ``-hwaccel`` decode arguments come
from ``processing/hwaccel.py``.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from loguru import logger

from ..logging_config import per_file_logger
from ..nodes.temp_problem import blames_temp_folder
from ..utils import (
    FFMPEG_LOG_PREFIX,
    JOB_CONTINUES,
    dies_with_caller,
    gpu_settings_hint,
    is_node_mode,
    node_temp_root,
    scratch_dir,
    setpriv_could_not_start,
    working_folder_hint,
)
from .exit_signals import signal_name
from .ffmpeg_exits import (
    FFMPEG_SIGNALLED_EXIT,
    FFMPEG_STALL_TIMEOUT_SEC,
    FOLDER_WRITE_TEXT,
    GPU_CANT_DECODE_LINE,
    GPU_CANT_DECODE_VERDICT,
    NO_DECODER_PHRASE,
    STALL_WATCHDOG_LINE,
    CancellationError,
    FfmpegStartError,
    crash_signal,
    diagnose_ffmpeg_exit_code,
    folder_write_errno,
    folder_write_fix,
    gpu_lacks_the_decoder,
    hwaccel_in,
    io_cut_off,
    is_signal_killed,
    side_data_twice_fix,
    without_metadata_tags,
    without_sei_args,
)
from .ffmpeg_output import clean_output_images, parse_ffmpeg_progress_line, save_ffmpeg_failure_log
from .filter_chain import (
    DROP_REPEATED_PICTURES,
    DV5_PATH_APPLE_VIDEOTOOLBOX,
    DV5_PATH_INTEL_OPENCL,
    DV5_PATH_LIBPLACEBO,
    DV5_PATH_NVIDIA_CUDA,
    DV5_PATH_VAAPI_VULKAN,
    FRAMES_IN_ORDER_FILTER,
    SDR_TRANSFER_FILTER,
)
from .hwaccel import hwaccel_decode_args

if TYPE_CHECKING:
    from ..config import Config
ACTIVE_TIMEOUT_LINE = "[media_preview_generator] FFmpeg exceeded its active attempt time limit"
PROCESS_EXIT_PENDING_LINE = "[media_preview_generator] FFmpeg did not exit after termination; cleanup is pending"
DIAGNOSTIC_LIMIT_LINE = "[media_preview_generator] FFmpeg exceeded the chapter diagnostic output limit"
# For a run with a stderr cap: how much is read at a time, how many of the last lines are kept, and how many lines that
# decide the run's verdict are kept besides them (this module's own marker lines are always kept).
_CAPPED_READ_BYTES = 64 * 1024
_CAPPED_KEPT_LINES = 256
_CAPPED_STICKY_LINES = 12
# Most characters of one FFmpeg argument in the log.
_LOGGED_ARG_CHARS = 1000
# How long a stopped FFmpeg may take to exit before it is left to a reaper thread. One blocked in the kernel on a dead
# mount can't die until the read returns.
_EXIT_WAIT_S = 5
# FFmpeg keeps printing status lines while a read hangs, so only an advance of these counts as progress.
_STATUS_LINE_RE = re.compile(r"^frame=\s*(\d+).*?\btime=\s*(\S+)")
# Bytes FFmpeg has to read before they count as progress on their own (a slow disk, minutes between two thumbnails).
# More than the trickle a GPU driver's threads read, far less than decoding one thumbnail's worth of video takes.
_PROGRESS_READ_BYTES = 1024 * 1024
_MATROSKA_CONTEXT = re.compile(r"^\[(?:in#\d+/)?matroska(?:,webm)?(?:\s+@[^\]]*)?\]\s*(.*)$", re.IGNORECASE)
_EBML_CORRUPTION = re.compile(
    r"^(?:0x[0-9a-f]+ at pos \d+(?: \(0x[0-9a-f]+\))? invalid as first byte of an EBML number"
    r"|Length \d+ indicated by an EBML number's first byte .* exceeds max length \d+)",
    re.IGNORECASE,
)
_HEVC_PARAMETER_ERROR = re.compile(
    r"^\[hevc(?:\s+@\s*(?:0x)?[0-9a-f]+)?\]\s*"
    r"(?:(?P<missing>(?:VPS|SPS) \d+ does not exist\.?)"
    r"|(?P<pps>PPS id out of range: \d+)"
    r"|(?P<nalu>Skipping invalid undecodable NALU: \d+))$",
    re.IGNORECASE,
)


def is_matroska_corruption_line(line: str) -> bool:
    """Identify explicit structural errors, not optional unknown EBML elements."""
    context = _MATROSKA_CONTEXT.match(line.strip())
    return bool(context and _EBML_CORRUPTION.match(context.group(1)))


def hevc_parameter_error_kind(line: str) -> str | None:
    """Recognize decoder-owned parameter errors without matching metadata text."""
    match = _HEVC_PARAMETER_ERROR.fullmatch(line.strip())
    return match.lastgroup if match else None


def has_hevc_parameter_failure(lines: list[str]) -> bool:
    """Require failed parameter initialization and undecodable packets together.

    A single damaged packet or warning does not establish this failure. The
    full signature also occurs with intact hvcC arrays in an order FFmpeg
    cannot initialize, so it must not be described as a corrupt media file.
    """
    return {"missing", "pps", "nalu"}.issubset({hevc_parameter_error_kind(line) for line in lines})


_PROGRESS_FRAME_RE = re.compile(r"^frame=\s*(\d+)")


@dataclass(frozen=True)
class OutputFolder:
    """How the failure message names the folder a run writes its images to.

    Attributes:
        name: The folder, e.g. ``the working folder``.
        other_fix: What to do besides fixing the folder itself, worded to follow "or "; empty for nothing else.
        lost: What happens to the images of a run the folder refused, as a sentence.
    """

    name: str
    other_fix: str = ""
    lost: str = "None of them are kept."


def _bytes_read(pid: int) -> int | None:
    """Bytes the process has read so far (``rchar``); None where the system doesn't say.

    Only Linux has ``/proc``. On a macOS node the stall watchdog goes by FFmpeg's ``frame=`` and ``time=`` alone.
    """
    try:
        fields = Path(f"/proc/{pid}/io").read_bytes().split()
        return int(fields[fields.index(b"rchar:") + 1])
    except (OSError, ValueError, IndexError):
        return None


class _ManagedFfmpeg:
    """One FFmpeg process: start it, follow its stderr, pause it, and stop and collect it.

    Every run is stopped when it is cancelled or makes no progress for the stall limit, and no stop waits more than
    ``_EXIT_WAIT_S`` for the process to exit. The other limits are off unless the caller sets them.

    Attributes:
        lines: The stderr lines kept so far.
        stopped_by: Why this class stopped the process: ``stall``, ``time_limit``, ``output_limit``, ``caller``
            (``run``'s ``on_line`` asked) or None.
    """

    def __init__(
        self,
        video_file: str,
        *,
        cancel_check: Callable[[], bool] | None,
        pause_check: Callable[[], bool] | None,
        stall_limit_s: float,
        stall_advice: str,
        active_timeout_s: float | None,
        stderr_limit_bytes: int | None,
        line_limit_chars: int | None,
    ) -> None:
        self._video_file = video_file
        self._cancel_check = cancel_check
        self._pause_check = pause_check
        self._stall_limit_s = stall_limit_s
        self._stall_advice = stall_advice
        self._active_timeout_s = active_timeout_s
        self._stderr_limit_bytes = stderr_limit_bytes
        self._line_limit_chars = line_limit_chars
        self.lines: Any = deque(maxlen=_CAPPED_KEPT_LINES) if stderr_limit_bytes is not None else []
        self._sticky: list[str] = []
        self.stopped_by: str | None = None
        self._proc: subprocess.Popen | None = None
        self._log_path = ""
        self._reader: Any = None
        self._unfinished_line = ""
        self._last_progress = 0.0
        self._last_status: tuple[str, ...] | None = None
        self._read_bytes: int | None = None
        self._paused = False

    @property
    def returncode(self) -> int:
        """The exit code of a finished ``run``; SIGKILL's for a killed process that hasn't exited yet."""
        assert self._proc is not None
        # ``run`` returns with no exit code only for a process it killed and left to the reaper.
        return -signal.SIGKILL if self._proc.returncode is None else self._proc.returncode

    @property
    def exit_code_seen(self) -> int | None:
        """The exit code the process has actually reported; None while it hasn't exited."""
        assert self._proc is not None
        return self._proc.returncode

    def kept_lines(self) -> list[str]:
        """The kept stderr lines, the ones that decide the verdict first when the run's stderr was capped."""
        if self._stderr_limit_bytes is None:
            return self.lines
        return self._sticky + [line for line in self.lines if line not in self._sticky]

    def run(
        self,
        args: list[str],
        env: dict | None,
        *,
        on_start: Callable[[], None],
        on_line: Callable[[str], str | None],
    ) -> None:
        """Run the command to its end, or until something here stops it.

        Args:
            args: The FFmpeg command.
            env: Its environment; None to inherit this process's.
            on_start: Called once the process exists.
            on_line: Called with each stderr line. A returned string stops the run and is kept as its last line.

        Raises:
            CancellationError: ``cancel_check`` returned True; the process has been stopped.
        """
        # A node's temp folder can be swept away under a running task; FFmpeg's log must not fail the file for it.
        os.makedirs(scratch_dir(), exist_ok=True)
        self._log_path = os.path.join(
            scratch_dir(),
            f"{FFMPEG_LOG_PREFIX}{os.getpid()}_{threading.get_ident()}_{time.time_ns()}.log",
        )
        stderr_fh = open(self._log_path, "w", encoding="utf-8")
        try:
            run_args, preexec = dies_with_caller(args)
            # No stdin: FFmpeg reads keys from a terminal, where a stray "q" ends the run.
            self._proc = subprocess.Popen(
                run_args,
                stdin=subprocess.DEVNULL,
                stderr=stderr_fh,
                stdout=subprocess.DEVNULL,
                env=env,
                preexec_fn=preexec,
            )
            on_start()
            self._follow(on_line)
            # Process any remaining data
            try:
                for line in self._read_new(process_exited=True):
                    self._remember(line)
                    on_line(line)
            except OSError:
                pass
        except BaseException as exc:
            # A raising callback must not leave FFmpeg running (or SIGSTOPped by a pause).
            # CancellationError is raised only after the process has already been stopped.
            if not isinstance(exc, CancellationError) and self._proc is not None and self._proc.poll() is None:
                self._kill()
            raise
        finally:
            # Ensure stderr file handle is always closed
            stderr_fh.close()
            if self._reader is not None:
                self._reader.close()
            try:
                os.remove(self._log_path)
            except OSError:
                pass

    def _follow(self, on_line: Callable[[str], str | None]) -> None:
        """Poll the running process until it exits or is stopped."""
        proc = self._proc
        assert proc is not None
        self._last_progress = time.monotonic()
        self._read_bytes = _bytes_read(proc.pid)
        time.sleep(0.02)
        active_elapsed = 0.0
        active_tick = time.monotonic() if self._active_timeout_s is not None else 0.0
        while proc.poll() is None:
            if self._active_timeout_s is not None:
                now_tick = time.monotonic()
                if not self._paused:
                    active_elapsed += max(0.0, now_tick - active_tick)
                active_tick = now_tick
            if self._cancel_check and self._cancel_check():
                logger.info("Cancellation requested, terminating FFmpeg for {}", self._video_file)
                # If we were paused, resume first so SIGTERM can be delivered.
                if self._paused:
                    self._resume()
                self._terminate()
                raise CancellationError(f"Processing cancelled for {self._video_file}")

            # Hard-pause via SIGSTOP/SIGCONT: freezes the FFmpeg process in place without losing work, so Pause all
            # halts in-flight FFmpeg at once. No stall is looked for while paused, and the stall clock restarts on
            # resume.
            if self._pause_check and self._pause_check():
                if not self._paused:
                    try:
                        proc.send_signal(signal.SIGSTOP)
                        self._paused = True
                        self._last_progress = time.monotonic()
                        logger.info(
                            "FFmpeg paused for {} (PID {}) because Pause all is active",
                            self._video_file,
                            proc.pid,
                        )
                    except (ProcessLookupError, OSError):
                        pass
                time.sleep(0.2)
                continue
            if self._paused and self._resume():
                self._last_progress = time.monotonic()  # restart stall clock
                logger.info("FFmpeg resumed for {} (PID {})", self._video_file, proc.pid)
            if self._active_timeout_s is not None and active_elapsed >= self._active_timeout_s:
                logger.warning(
                    "FFmpeg exceeded its {}s active attempt limit for {}", self._active_timeout_s, self._video_file
                )
                self._stop_for("time_limit", ACTIVE_TIMEOUT_LINE)
                return
            try:
                new_lines = self._read_new()
            except OSError:
                new_lines = []
            verdict = None
            progressed = False
            for line in new_lines:
                self._remember(line)
                verdict = on_line(line) or verdict
                progressed = self._is_progress(line) or progressed
            if self._has_read_on():
                progressed = True
            if progressed:
                self._last_progress = time.monotonic()
            if self._stderr_limit_bytes is not None and os.path.getsize(self._log_path) > self._stderr_limit_bytes:
                logger.warning("FFmpeg exceeded its chapter diagnostic output limit for {}", self._video_file)
                self._stop_for("output_limit", DIAGNOSTIC_LIMIT_LINE)
                return
            if verdict is not None:
                self.stopped_by = "caller"
                self._terminate()
                self.lines.append(verdict)
                return
            if time.monotonic() - self._last_progress > self._stall_limit_s:
                logger.warning(
                    "FFmpeg stopped making progress for {}s on {} and was stopped. " + JOB_CONTINUES + " {}",
                    self._stall_limit_s,
                    self._video_file,
                    self._stall_advice,
                )
                self._stop_for("stall", STALL_WATCHDOG_LINE)
                return
            time.sleep(0.05)

    def _is_progress(self, line: str) -> bool:
        """Whether the line shows FFmpeg getting on: any line but a status line whose frame and time stand still."""
        status = _STATUS_LINE_RE.match(line)
        if status is None:
            return True
        if status.groups() == self._last_status:
            return False
        self._last_status = status.groups()
        return True

    def _has_read_on(self) -> bool:
        """Whether FFmpeg has read enough since this last said so to count as progress."""
        assert self._proc is not None
        total = _bytes_read(self._proc.pid)
        if total is None:
            return False
        if self._read_bytes is None:
            self._read_bytes = total
        if total - self._read_bytes < _PROGRESS_READ_BYTES:
            return False
        self._read_bytes = total
        return True

    def _remember(self, line: str) -> None:
        self.lines.append(line)
        if self._stderr_limit_bytes is None:
            return
        own_line = line in {
            STALL_WATCHDOG_LINE,
            ACTIVE_TIMEOUT_LINE,
            PROCESS_EXIT_PENDING_LINE,
            DIAGNOSTIC_LIMIT_LINE,
        }
        if not (own_line or is_matroska_corruption_line(line) or hevc_parameter_error_kind(line) is not None):
            return
        if line not in self._sticky and (own_line or len(self._sticky) < _CAPPED_STICKY_LINES):
            self._sticky.append(line)

    def _read_new(self, *, process_exited: bool = False) -> list[str]:
        """The lines FFmpeg has added to its stderr file since the last call, stripped, blank ones dropped.

        Reads on from where the last call stopped (the file can reach tens of MB). A line FFmpeg is still writing is
        held back until its newline arrives, or the process has exited.
        """
        if self._reader is None:
            if not os.path.exists(self._log_path):
                return []
            # errors="replace": FFmpeg can emit non-UTF-8 bytes in stderr (e.g. file paths or stream metadata in
            # Latin-1).
            self._reader = open(self._log_path, encoding="utf-8", errors="replace")
        if self._stderr_limit_bytes is not None:
            if process_exited:
                size = os.path.getsize(self._log_path)
                if size - self._reader.tell() > _CAPPED_READ_BYTES:
                    self._remember(DIAGNOSTIC_LIMIT_LINE)
                    self._reader.seek(size - _CAPPED_READ_BYTES)
                    self._unfinished_line = ""
            raw_lines = self._reader.read(_CAPPED_READ_BYTES).splitlines(keepends=True)
        else:
            raw_lines = self._reader.readlines()
        if self._unfinished_line:
            raw_lines = [self._unfinished_line + (raw_lines[0] if raw_lines else ""), *raw_lines[1:]]
            self._unfinished_line = ""
        if raw_lines and not process_exited and not raw_lines[-1].endswith("\n"):
            *raw_lines, self._unfinished_line = raw_lines
            self._unfinished_line = self._unfinished_line[: self._line_limit_chars]
        raw_lines = [line[: self._line_limit_chars] for line in raw_lines]
        return [line for line in (raw.strip() for raw in raw_lines) if line]

    def _resume(self) -> bool:
        assert self._proc is not None
        try:
            self._proc.send_signal(signal.SIGCONT)
        except (ProcessLookupError, OSError):
            return False
        self._paused = False
        return True

    def _stop_for(self, reason: str, marker: str) -> None:
        self.stopped_by = reason
        self._kill()
        self._remember(marker)

    def _terminate(self) -> None:
        """Ask FFmpeg to exit, and kill it if it doesn't."""
        assert self._proc is not None
        self._proc.terminate()
        try:
            self._proc.wait(timeout=_EXIT_WAIT_S)
        except subprocess.TimeoutExpired:
            self._kill()

    def _kill(self) -> None:
        """Kill FFmpeg and collect it, leaving one that can't exit yet to a reaper thread."""
        proc = self._proc
        assert proc is not None
        proc.kill()
        try:
            proc.wait(timeout=_EXIT_WAIT_S)
        except subprocess.TimeoutExpired:
            logger.warning("FFmpeg did not exit after termination for {}; cleanup is pending", self._video_file)
            self._remember(PROCESS_EXIT_PENDING_LINE)
            threading.Thread(target=proc.wait, name=f"ffmpeg-reap-{proc.pid}", daemon=True).start()


class FrameArgs(Protocol):
    """The arguments of a run that writes one frame from one point of the video, in place of the thumbnail sequence."""

    @property
    def start_ms(self) -> int:
        """Where the frame is read."""

    def seek_args(self) -> list[str]:
        """The arguments before ``-i``."""

    def output_args(self, threads: int) -> list[str]:
        """The arguments after the filter chain, the output file last. ``threads`` is the run's thread cap."""


@dataclass(frozen=True)
class _RunSettings:
    """What every run for one file shares; see :func:`create_ffmpeg_runner`."""

    video_file: str
    output_folder: str
    gpu: str | None
    gpu_device_path: str | None
    config: Config
    progress_callback: Callable[..., None] | None
    ffmpeg_threads_override: int | None
    cancel_check: Callable[[], bool] | None
    pause_check: Callable[[], bool] | None
    path_kind: str
    libplacebo_vf: str | None
    base_scale: str
    fps_filter: str
    hdr10_zscale_chain: str
    frame_args: FrameArgs | None
    active_timeout_s: float | None
    stderr_limit_bytes: int | None
    line_limit_chars: int | None
    save_stopped_run_log: bool
    output_folder_info: OutputFolder | None
    last_command: list[str] | None
    turn: str | None
    keyframes_low_delay: bool
    every_frame: bool

    @property
    def threads(self) -> int:
        """FFmpeg's thread cap."""
        if self.ffmpeg_threads_override is not None:
            return self.ffmpeg_threads_override
        return self.config.ffmpeg_threads


@dataclass
class _RunnerState:
    """What one run of a file leaves for its later runs."""

    # Set once FFmpeg refused the video for carrying its 3D layout or rotation twice (``side_data_twice_fix``).
    drop_sei_bsf: str | None = None


@dataclass(frozen=True)
class _Tier:
    """What one run changes; the fields are the arguments of the runner :func:`create_ffmpeg_runner` returns."""

    use_skip: bool
    vf_override: str | None
    init_vulkan: bool
    dv5_software_decode: bool
    path_kind_override: str | None
    packet_filter: str | None


@dataclass(frozen=True)
class _Dv5Route:
    """How a run tone-maps Dolby Vision Profile 5; every flag is False for any other run.

    Attributes:
        kind: The filter chain kind this run uses, Dolby Vision or not.
        intel_opencl: VAAPI decode and OpenCL tone mapping on Intel.
        vaapi_vulkan: VAAPI decode and libplacebo on Vulkan.
        nvidia_cuda: ``tonemap_cuda`` on the decoder's own CUDA frames.
        apple_videotoolbox: ``tonemap_videotoolbox``, the same way.
    """

    kind: str
    intel_opencl: bool
    vaapi_vulkan: bool
    nvidia_cuda: bool
    apple_videotoolbox: bool

    @property
    def filters_decoder_frames(self) -> bool:
        """Whether the filter works on the decoder's own frames, so no Vulkan device is opened."""
        return self.nvidia_cuda or self.apple_videotoolbox


@dataclass(frozen=True)
class _Command:
    """One run's FFmpeg command line and what its arguments decided."""

    args: list[str]
    hw_decode_active: bool
    # Whether the run opens a Vulkan device.
    uses_vulkan: bool


@dataclass(frozen=True)
class _FinishedRun:
    """How one FFmpeg process ended."""

    returncode: int
    exit_code_seen: int | None
    lines: list[str]
    # Stopped here at a limit or by the stall watchdog.
    stalled: bool
    # Stopped here because the GPU said it can't decode the video.
    gpu_cant_decode: bool
    total_duration: float | None
    speed: str


@dataclass(frozen=True)
class _KnownEndings:
    """Endings that are said in a line of their own and are no failure of this run."""

    frame_missing: bool
    gpu_lacks_decoder: bool
    drop_sei_bsf: str | None


class _ProgressReader:
    """Follows one run's stderr lines: progress for the UI, and a GPU that gives up before writing a frame."""

    def __init__(self, video_file: str, progress_callback: Callable[..., None] | None, hw_decode_active: bool) -> None:
        self._video_file = video_file
        self._progress_callback = progress_callback
        self._hw_decode_active = hw_decode_active
        self._wrote_frame = False
        self.total_duration: float | None = None
        self.speed = "0.0x"

    def on_start(self) -> None:
        if self._progress_callback:
            self._progress_callback(0, 0, 0, "0.0x", media_file=self._video_file)

    def on_line(self, line: str) -> str | None:
        """Take one stderr line; a returned line stops the run."""
        self.total_duration = parse_ffmpeg_progress_line(line, self.total_duration, self._report)
        progress = _PROGRESS_FRAME_RE.match(line)
        if progress and int(progress.group(1)) > 0:
            self._wrote_frame = True
        elif self._hw_decode_active and not self._wrote_frame and GPU_CANT_DECODE_VERDICT in line:
            # One verdict before any frame is enough: all 68 failed production runs that printed it wrote no
            # frame, and FFmpeg itself ends a run at the first such failure for a decoder with a software path.
            logger.info("The GPU can't decode the video of {}. Stopping the GPU run here.", self._video_file)
            return GPU_CANT_DECODE_LINE
        return None

    def _report(
        self,
        progress_percent: float,
        current_duration: float,
        total_duration: float | None,
        speed: str | None,
        remaining_time: float | None = None,
    ) -> None:
        if speed and speed != "0.0x":
            self.speed = speed
        if self._progress_callback:
            self._progress_callback(
                progress_percent,
                current_duration,
                total_duration,
                speed,
                remaining_time,
                media_file=self._video_file,
            )


def _dv5_route(settings: _RunSettings, tier: _Tier) -> _Dv5Route:
    """Which Dolby Vision Profile 5 pipeline a run takes.

    ``init_vulkan`` marks a Dolby Vision run. Intel and other VAAPI GPUs take different paths because Intel's
    VAAPI→Vulkan DMA-BUF interop is broken upstream (libplacebo's vkCreateImage returns
    VK_ERROR_OUT_OF_DEVICE_MEMORY on Mesa ANV for the format+modifier combinations used for DV5). A retry that
    overrides the kind (DV-safe "sdr", or libplacebo after tonemap_cuda failed) is judged by the override.
    """
    gpu = settings.gpu
    render_node = settings.gpu_device_path is not None and settings.gpu_device_path.startswith("/dev/dri/")
    on_render_node = tier.init_vulkan and gpu is not None and render_node and not tier.dv5_software_decode
    kind = tier.path_kind_override or settings.path_kind
    return _Dv5Route(
        kind=kind,
        intel_opencl=on_render_node and gpu == "INTEL",
        vaapi_vulkan=on_render_node and gpu not in ("NVIDIA", "INTEL"),
        nvidia_cuda=tier.init_vulkan and gpu == "NVIDIA" and kind == DV5_PATH_NVIDIA_CUDA,
        apple_videotoolbox=tier.init_vulkan and gpu == "APPLE" and kind == DV5_PATH_APPLE_VIDEOTOOLBOX,
    )


def _tone_map_device_args(route: _Dv5Route, gpu_device_path: str | None) -> list[str]:
    """The device init of a Dolby Vision run that tone-maps through Vulkan or OpenCL.

    Intel gets VAAPI→OpenCL (jellyfin-ffmpeg's DV RPU-aware ``tonemap_opencl`` patch). AMD gets VAAPI→Vulkan
    derived from a common DRM device (drm=dr → vaapi=va@dr → vulkan=vk@dr), Jellyfin's pattern for discrete AMD.
    NVIDIA's libplacebo path and the software fallback use plain vulkan=vk.
    """
    if route.intel_opencl:
        return [
            "-init_hw_device",
            f"vaapi=va:{gpu_device_path}",
            "-init_hw_device",
            "opencl=ocl@va",
            "-filter_hw_device",
            "ocl",
        ]
    if route.vaapi_vulkan:
        return [
            "-init_hw_device",
            f"drm=dr:{gpu_device_path}",
            "-init_hw_device",
            "vaapi=va@dr",
            "-init_hw_device",
            "vulkan=vk@dr",
            "-filter_hw_device",
            "vk",
        ]
    return ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"]


def _decode_args(settings: _RunSettings, tier: _Tier, route: _Dv5Route) -> tuple[list[str], bool]:
    """The ``-hwaccel`` arguments of a run, and whether they decode on the GPU.

    NVIDIA keeps CUDA decode on both its Dolby Vision Profile 5 paths: libplacebo downloads the frames and uploads
    them to Vulkan, ``tonemap_cuda`` keeps them as CUDA surfaces. Apple keeps VideoToolbox frames on the GPU for
    ``tonemap_videotoolbox``. VAAPI GPUs (Intel and AMD) decode Profile 5 on the GPU too: on an Intel iGPU that
    measured faster than software decode at a fraction of the CPU, with identical output.
    """
    gpu = settings.gpu
    if tier.init_vulkan and tier.dv5_software_decode:
        if gpu is not None:
            logger.debug(
                "Skipping HW decode for DV Profile 5 ({}) on {}: software decode + Vulkan/libplacebo retry",
                settings.video_file,
                gpu,
            )
        return [], False
    if route.apple_videotoolbox:
        return ["-hwaccel", "videotoolbox", "-hwaccel_output_format", "videotoolbox_vld"], True
    if route.intel_opencl or route.vaapi_vulkan:
        return ["-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi"], True
    if gpu == "NVIDIA" or (gpu is not None and not tier.init_vulkan):
        # -hwaccel_output_format only where the chain takes GPU frames: it breaks libplacebo's hwupload.
        keep_on_gpu = route.kind in {"sdr", "hdr10_zscale"} or route.nvidia_cuda
        decode = hwaccel_decode_args(gpu, settings.gpu_device_path, keep_on_gpu=keep_on_gpu)
        return list(decode.args), decode.active
    if gpu is not None:
        logger.debug(
            "Skipping HW decode for DV Profile 5 ({}) on {}: using software decode + Vulkan/libplacebo tone mapping",
            settings.video_file,
            gpu,
        )
    return [], False


def _gpu_scale_segment(gpu: str | None, turn: str | None, fmt: str) -> str | None:
    """GPU-side scale and hwdownload for the vendor, or None where the CPU scales.

    ``fmt`` is ``nv12`` for 8-bit paths, ``p010le`` for the HDR10 zscale chain. scale_cuda supports
    ``force_divisible_by=2``. scale_vaapi does not, so a tiny CPU ``scale=trunc(iw/2)*2:trunc(ih/2)*2`` runs after
    hwdownload (a no-op on already even sizes): letterboxed 2.4:1 content would otherwise come out with odd heights
    (e.g. 320x133), which zscale's 4:2:0 subsampling refuses.
    """
    # A turned or mirrored stream's frames are turned after download (``_assemble_vf``) and then sized by the CPU
    # path's own scale (``base_scale``), so its thumbnails match the CPU's; the GPU first shrinks them to twice
    # that box, as stored (portrait boxes for a quarter turn).
    if turn is None:
        box = "w=320:h=240"
    elif turn.startswith("transpose"):
        box = "w=480:h=640"
    else:
        box = "w=640:h=480"
    if gpu == "NVIDIA":
        return (
            f"scale_cuda={box}:force_original_aspect_ratio=decrease:"
            f"force_divisible_by=2:format={fmt},hwdownload,format={fmt}"
        )
    if gpu in {"INTEL", "AMD"}:
        return (
            f"scale_vaapi={box}:force_original_aspect_ratio=decrease:"
            f"format={fmt},hwdownload,format={fmt},"
            f"scale=trunc(iw/2)*2:trunc(ih/2)*2"
        )
    return None


def _assemble_vf(settings: _RunSettings, hw_decode_active: bool, kind: str) -> str:
    """The filter chain of one run.

    On SDR and HDR10 / DV P7+8 the chain follows the vendor: with NVIDIA or VAAPI decode the downscale runs on the
    GPU and only the small frame is downloaded; otherwise the CPU scales. Either way HDR10's zscale tone mapping and
    the mjpeg encode work on a small frame instead of a 4K one. The Dolby Vision Profile 5 chains come ready made:
    they already hold fps, their hwupload/hwmap/hwdownload and, where frames stay on the GPU, the turn.

    ``kind`` can differ from the file's own, so the DV-safe retry turns the HDR10 zscale chain into plain fps and
    scale and keeps the GPU scale.
    """
    if kind in {
        DV5_PATH_LIBPLACEBO,
        DV5_PATH_VAAPI_VULKAN,
        DV5_PATH_INTEL_OPENCL,
        DV5_PATH_NVIDIA_CUDA,
        DV5_PATH_APPLE_VIDEOTOOLBOX,
    }:
        assert settings.libplacebo_vf is not None
        return settings.libplacebo_vf
    fmt = "p010le" if kind == "hdr10_zscale" else "nv12"
    gpu_scale = _gpu_scale_segment(settings.gpu, settings.turn, fmt) if hw_decode_active else None
    head = settings.fps_filter if kind == "hdr10_zscale" else f"{settings.fps_filter},{SDR_TRANSFER_FILTER}"
    if gpu_scale is None:
        if kind == "hdr10_zscale":
            # Shrink first: tone mapping a 4K frame costs far more than a small one. zscale refuses an odd width or
            # height on 4:2:0 frames, and a letterboxed video can fit the box as 320x133.
            return f"{head},{settings.base_scale}:force_divisible_by=2,{settings.hdr10_zscale_chain}"
        # SDR (also covers the software Dolby Vision fallback: DV-safe fps+scale).
        return f"{head},{settings.base_scale}"
    vf = f"{head},{gpu_scale}"
    if kind == "hdr10_zscale":
        vf += f",{settings.hdr10_zscale_chain}"
    if settings.turn is not None:
        vf += f",{settings.turn},{settings.base_scale}"
    return vf


def _build_command(settings: _RunSettings, tier: _Tier, *, drop_sei_bsf: str | None) -> _Command:
    """The FFmpeg command line of one run."""
    config = settings.config
    # At DEBUG, FFmpeg prints the VAAPI, Vulkan, Mesa and libplacebo internals too.
    args = [config.ffmpeg_path, "-loglevel", "debug" if config.log_level == "DEBUG" else "info"]

    # GPU workers decode on the hardware, so their CPU thread pools are capped against oversubscription with several
    # workers. A CPU preview is left uncapped so software decode can use every core.
    threads = settings.threads
    if (settings.gpu is not None or settings.frame_args is not None) and threads > 0:
        args += ["-threads", str(threads), "-filter_threads", str(threads)]

    route = _dv5_route(settings, tier)
    uses_vulkan = tier.init_vulkan and not route.filters_decoder_frames
    if uses_vulkan:
        args += _tone_map_device_args(route, settings.gpu_device_path)
    decode_args, hw_decode_active = _decode_args(settings, tier, route)
    args += decode_args

    # With hardware decode the decoder's CPU thread only orchestrates, so it is capped at 1. A Dolby Vision decoder
    # that may run in software (the software retry, or Quick Sync) must not inherit the "-threads N" above, which
    # FFmpeg applies to the video decoder too: "-threads:v 0" lets it pick its own count while filter threads stay
    # capped. Otherwise a 4K 10-bit HEVC decodes on 2 threads at under 1x.
    if hw_decode_active:
        args += ["-threads:v", "1"]
    elif tier.init_vulkan and settings.gpu is not None:
        args += ["-threads:v", "0"]

    # Not for the runs that tone map Dolby Vision Profile 5: the RPU data they read depends on the frames that would be
    # skipped.
    if not tier.init_vulkan:
        if tier.use_skip:
            args += ["-skip_frame:v", "nokey"]
            if settings.keyframes_low_delay:
                args += ["-flags:v", "+low_delay"]
        elif settings.frame_args is None and not settings.every_frame:
            # The frames no other frame is predicted from (about half of an HEVC film) aren't decoded: the ones kept
            # come out the same, and a thumbnail is at most a few frames earlier. A chapter's image is one exact frame.
            args += ["-skip_frame:v", "noref"]

    vf = tier.vf_override
    if vf is None:
        vf = _assemble_vf(settings, hw_decode_active, route.kind)

    if tier.packet_filter is not None:
        args += ["-bsf:V:0", tier.packet_filter]
        vf = f"{FRAMES_IN_ORDER_FILTER},{vf}"
    if drop_sei_bsf is not None:
        # The first video stream, the one ``side_data_twice_fix`` read the codec of. FFmpeg maps the largest one,
        # so a file with two real video streams of different codecs could be left as it was and fail again.
        args += without_sei_args(drop_sei_bsf)
    if settings.frame_args is not None:
        args += settings.frame_args.seek_args()
    args += ["-i", settings.video_file, "-an", "-sn", "-dn", "-q:v", str(config.thumbnail_quality), "-vf", vf]
    if settings.frame_args is not None:
        args += settings.frame_args.output_args(threads)
    else:
        args += [*DROP_REPEATED_PICTURES, f"{settings.output_folder}/img-%06d.jpg"]
    return _Command(args, hw_decode_active, uses_vulkan)


def _vulkan_environment() -> dict | None:
    """The environment of a run that opens a Vulkan device; None to inherit this process's.

    Set only when the Vulkan probe (``gpu/vulkan_probe.py``) worked with ``VK_DRIVER_FILES`` set.
    """
    from ..gpu.vulkan_probe import get_vulkan_env_overrides

    overrides = get_vulkan_env_overrides()
    if not overrides:
        return None
    logger.debug("FFmpeg libplacebo path: injecting Vulkan env overrides {} into subprocess", overrides)
    return {**os.environ, **overrides}


def _execute(settings: _RunSettings, command: _Command, env: dict | None) -> _FinishedRun:
    """Run one command to its end.

    Raises:
        CancellationError: The job was cancelled.
        FfmpegStartError: FFmpeg couldn't be started.
    """
    progress = _ProgressReader(settings.video_file, settings.progress_callback, command.hw_decode_active)
    stall_advice = (
        "Likely causes are a slow disk or network share, a stuck hardware decoder or a damaged file. If it keeps "
        f"happening on the same file, turn hardware acceleration off in {gpu_settings_hint()}."
        if settings.gpu
        else "Likely causes are a slow disk or network share, or a damaged file."
    )
    ffmpeg = _ManagedFfmpeg(
        settings.video_file,
        cancel_check=settings.cancel_check,
        pause_check=settings.pause_check,
        stall_limit_s=FFMPEG_STALL_TIMEOUT_SEC,
        stall_advice=stall_advice,
        active_timeout_s=settings.active_timeout_s,
        stderr_limit_bytes=settings.stderr_limit_bytes,
        line_limit_chars=settings.line_limit_chars,
    )
    ffmpeg.run(command.args, env, on_start=progress.on_start, on_line=progress.on_line)
    lines = ffmpeg.kept_lines()
    returncode = ffmpeg.returncode
    unstarted = setpriv_could_not_start(returncode, lines)
    if unstarted is not None:
        raise FfmpegStartError(f"Couldn't start FFmpeg: {unstarted}")
    return _FinishedRun(
        returncode=returncode,
        exit_code_seen=ffmpeg.exit_code_seen,
        lines=lines,
        stalled=ffmpeg.stopped_by in {"stall", "time_limit", "output_limit"},
        gpu_cant_decode=ffmpeg.stopped_by == "caller",
        total_duration=progress.total_duration,
        speed=progress.speed,
    )


def _save_stopped_run_log(video_file: str, run: _FinishedRun) -> None:
    """Keep the decoder evidence of a run stopped here, or of one that exited 0 on a damaged file."""
    damaged = run.returncode == 0 and (DIAGNOSTIC_LIMIT_LINE in run.lines or has_hevc_parameter_failure(run.lines))
    if run.stalled or damaged:
        # The stop marker stays in the lines, so SIGKILL is not mistaken for an OOM.
        save_ffmpeg_failure_log(video_file, run.exit_code_seen, without_metadata_tags(run.lines))


def _say_known_endings(
    settings: _RunSettings, args: list[str], run: _FinishedRun, *, read_without_sei: bool
) -> _KnownEndings:
    """Recognise the endings that are no failure of this run, and log each."""
    video_file, returncode, lines = settings.video_file, run.returncode, run.lines
    # A chapter seek past the last video frame fails to open the encoder ("No filtered frames"). That is
    # not a crash: the chapter caller retries just before the end or reports the chapter itself.
    frame_missing = (
        settings.frame_args is not None
        and returncode != 0
        and any("No filtered frames" in line for line in lines)
        and not any("File ended prematurely" in line for line in lines)
    )
    if settings.frame_args is not None and frame_missing and not run.stalled:
        logger.info(
            "No video frame at {:.3f}s in {} (exit code {}); the chapter step handles it.",
            settings.frame_args.start_ms / 1000,
            video_file,
            returncode,
        )
    # A normal hand-off to the CPU, the same on every try: no error lines, stderr dump or failure log.
    gpu_lacks_decoder = not run.stalled and gpu_lacks_the_decoder(returncode, lines, hwaccel_in(args), lines)
    if gpu_lacks_decoder:
        logger.info(
            "The GPU can't decode the video of {} (FFmpeg exit code {}). Another GPU or the CPU makes its "
            "thumbnails instead.",
            video_file,
            returncode,
        )
    # A normal rerun too: the caller reads the video again without its SEI, so this run is no failure yet.
    drop_sei_bsf = None if run.stalled or read_without_sei else side_data_twice_fix(returncode, lines)
    if drop_sei_bsf is not None:
        logger.info(
            "FFmpeg can't read {} as it is: its 3D layout or rotation is stored twice (FFmpeg exit code {}). "
            "Reading it again without the video stream's copy, which is slower.",
            video_file,
            returncode,
        )
    return _KnownEndings(frame_missing, gpu_lacks_decoder, drop_sei_bsf)


def _report_failed_run(settings: _RunSettings, run: _FinishedRun) -> None:
    """Log why a run failed and save its stderr."""
    video_file, returncode, lines = settings.video_file, run.returncode, run.lines
    folder = settings.output_folder_info
    if folder is None:
        folder = OutputFolder(*working_folder_hint(getattr(settings.config, "tmp_folder", None)))
    exit_diagnosis = diagnose_ffmpeg_exit_code(returncode, lines, settings.output_folder)
    no_decoder = exit_diagnosis == "no_decoder"
    refused = folder_write_errno(returncode, lines, settings.output_folder)
    # A node hands such a file back to the queue: its temp folder is the node's state, which its card and bell
    # say, not a failed file, so one warning and no stderr lines. Its own rule, so the two can't disagree.
    handed_back = False
    if refused is not None and is_node_mode():
        handed_back = blames_temp_folder(node_temp_root(), refused, settings.output_folder)
    if refused is not None:
        # The folder's, not the file's or the GPU's: no hardware or codec advice.
        fix = folder_write_fix(refused)
        if folder.other_fix:
            fix = f"{fix}, or {folder.other_fix}"
        (logger.warning if handed_back else logger.error)(
            "FFmpeg couldn't write thumbnails for {} to {} {}: {} (exit code {}). {} {}. " + JOB_CONTINUES,
            video_file,
            folder.name,
            settings.output_folder,
            FOLDER_WRITE_TEXT[refused][0],
            returncode,
            folder.lost,
            fix,
        )
    elif no_decoder:
        # The file's only failure line: the caller neither reruns it nor logs it again.
        logger.error(
            "This file's video can't be decoded by any device (an unknown or protected codec, such as an "
            "encrypted track), so it is skipped and not retried on the CPU: {}. " + JOB_CONTINUES,
            video_file,
        )
    else:
        per_file_logger.info(
            "FFmpeg failed while extracting frames from {} (exit code {}: {}). " + JOB_CONTINUES + " "
            "The FFmpeg lines below usually show the cause (unsupported codec, broken hardware "
            "acceleration, damaged file, full disk). "
            "If this keeps happening on the same file, turn hardware acceleration off in {}.",
            video_file,
            returncode,
            exit_diagnosis,
            gpu_settings_hint(),
        )

    # How this run ended and its last stderr lines go to the job log step by step (the app log shows them at
    # DEBUG only): the app log's one ERROR for a failed file comes from the caller that knows the final outcome.
    _log_how_it_ended(settings, returncode, lines, folder=folder, refused=refused, exit_diagnosis=exit_diagnosis)
    if no_decoder:
        # Such a run ends on option warnings and "Error opening …"; the lines naming the video say what it is.
        about_video = [line for line in without_metadata_tags(lines) if "Video: " in line or NO_DECODER_PHRASE in line]
        tail = about_video[-5:]
        per_file_logger.info("FFmpeg's last {} stderr lines about the video in {}:", len(tail), video_file)
        for line in tail:
            per_file_logger.info("  {}", line)
    elif lines and not handed_back:
        tail = without_metadata_tags(lines)[-5:]
        per_file_logger.info(
            "FFmpeg's last {} stderr lines for {} (these usually identify the cause):", len(tail), video_file
        )
        for line in tail:
            per_file_logger.info("  {}", line)

    # With the app at DEBUG, FFmpeg ran at -loglevel debug, so these lines hold what hwaccel and filter-graph
    # failures need.
    logger.debug("FFmpeg output ({} lines):", len(lines))
    for i, line in enumerate(lines):
        logger.debug("  {:3d}: {}", i + 1, line)

    save_ffmpeg_failure_log(video_file, run.exit_code_seen, lines)


def _log_how_it_ended(
    settings: _RunSettings,
    returncode: int,
    lines: list[str],
    *,
    folder: OutputFolder,
    refused: int | None,
    exit_diagnosis: str,
) -> None:
    """Say in the job log what a failed run's exit code means, where it means something."""
    video_file = settings.video_file
    # A full quota's exit code (134) is also a wrapper shell's SIGABRT: the write failure was said already.
    crash = crash_signal(returncode) if refused is None else None
    if crash is not None:
        per_file_logger.info(
            "FFmpeg crashed on {} ({}, exit code {}). A crash like this comes from the file itself (damaged "
            "data) or a bug in FFmpeg or the GPU driver, and happens at the same place on every try. The "
            "lines below usually show where.",
            video_file,
            crash.name,
            returncode,
        )
    elif is_signal_killed(returncode) and signal_name(returncode) == "SIGKILL":
        per_file_logger.info(
            "FFmpeg was killed with SIGKILL (exit code {}) while processing {}. This is usually the "
            "out-of-memory killer: the system or the container ran out of memory. Check container memory "
            "limits and free RAM. If memory was fine, someone force-stopped the process.",
            returncode,
            video_file,
        )
    elif is_signal_killed(returncode) or (returncode == FFMPEG_SIGNALLED_EXIT and refused is None):
        per_file_logger.info(
            "FFmpeg was stopped by {} (exit code {}) while processing {}: something outside this file "
            "stopped it, such as the container stopping or restarting, or someone ending the process.",
            signal_name(returncode) if is_signal_killed(returncode) else "a signal",
            returncode,
            video_file,
        )
    elif refused is None and io_cut_off(returncode, lines):
        # Exit 251 with a GPU error in the stderr is the GPU's, not a disk's: the stderr lines say so.
        # One the folder refused (it couldn't create a frame file) was said already.
        per_file_logger.info(
            "FFmpeg hit an I/O error on {}: reading the video from its disk or network share, or writing "
            "thumbnails to {} ({}, exists: {}), failed. Check that disk or share, and that "
            "{} isn't full and is writable.",
            video_file,
            folder.name,
            settings.output_folder,
            os.path.isdir(settings.output_folder),
            folder.name,
        )
    elif exit_diagnosis == "high_exit_non_signal":
        per_file_logger.info(
            "FFmpeg crashed with an unusual exit code ({}) while processing {}. "
            "Likely causes are an FFmpeg bug, a broken hardware acceleration "
            "driver or a malformed video file. The lines below should explain.",
            returncode,
            video_file,
        )


def _shortened(arg: str) -> str:
    """An argument as the log shows it: a long film's packet filter runs to 100,000 characters."""
    return arg if len(arg) <= _LOGGED_ARG_CHARS else f"{arg[:_LOGGED_ARG_CHARS]}… ({len(arg)} characters)"


def _run_ffmpeg(
    settings: _RunSettings,
    state: _RunnerState,
    use_skip: bool,
    vf_override: str | None = None,
    init_vulkan: bool = False,
    dv5_software_decode: bool = False,
    path_kind_override: str | None = None,
    packet_filter: str | None = None,
) -> tuple[int, float, str, list[str]]:
    """Run FFmpeg once and return (returncode, seconds, speed, stderr_lines).

    A video FFmpeg refuses for its side data (``side_data_twice_fix``) is run again at once without its SEI, and so is
    every later run of this runner, never keyframe-only: H.264's SEI also carries the recovery points that let
    ``-skip_frame nokey`` decode an open-GOP encode's keyframes, so keyframe-only decode would keep only the first. Such
    a run drops no packets either (``packet_filter``), which relies on those keyframes too.
    """
    drop_sei_bsf = state.drop_sei_bsf
    tier = _Tier(
        use_skip=use_skip and drop_sei_bsf is None,
        vf_override=vf_override,
        init_vulkan=init_vulkan,
        dv5_software_decode=dv5_software_decode,
        path_kind_override=path_kind_override,
        packet_filter=packet_filter if drop_sei_bsf is None else None,
    )
    command = _build_command(settings, tier, drop_sei_bsf=drop_sei_bsf)
    if settings.last_command is not None:
        settings.last_command[:] = command.args

    started = time.monotonic()
    logger.info("Encoding thumbnails for {} ({})", settings.video_file, "GPU" if settings.gpu else "CPU")
    # Full argv at DEBUG only: at INFO, with retries on a large library, it would be hundreds of thousands of lines,
    # and the -i path may carry credentials in some setups.
    logger.debug("FFmpeg command: {}", " ".join(_shortened(arg) for arg in command.args))

    run = _execute(settings, command, _vulkan_environment() if command.uses_vulkan else None)
    if settings.save_stopped_run_log:
        _save_stopped_run_log(settings.video_file, run)
    known = _say_known_endings(settings, command.args, run, read_without_sei=drop_sei_bsf is not None)
    # A run stopped here already logged why.
    if (
        run.returncode != 0
        and not run.stalled
        and not run.gpu_cant_decode
        and not known.gpu_lacks_decoder
        and known.drop_sei_bsf is None
        and not known.frame_missing
    ):
        _report_failed_run(settings, run)

    seconds = round(time.monotonic() - started, 1)
    speed = run.speed
    if speed == "0.0x" and run.total_duration and run.total_duration > 0 and seconds > 0:
        speed = f"{run.total_duration / seconds:.0f}x"

    if known.drop_sei_bsf is not None:
        state.drop_sei_bsf = known.drop_sei_bsf
        if settings.frame_args is None:
            clean_output_images(settings.output_folder)
        return _run_ffmpeg(
            settings,
            state,
            use_skip,
            vf_override=vf_override,
            init_vulkan=init_vulkan,
            dv5_software_decode=dv5_software_decode,
            path_kind_override=path_kind_override,
            packet_filter=packet_filter,
        )
    return run.returncode, seconds, speed, run.lines


def create_ffmpeg_runner(
    *,
    video_file: str,
    output_folder: str,
    gpu: str | None,
    gpu_device_path: str | None,
    config: Config,
    progress_callback: Callable[..., None] | None,
    ffmpeg_threads_override: int | None,
    cancel_check: Callable[[], bool] | None,
    pause_check: Callable[[], bool] | None = None,
    path_kind: str,
    libplacebo_vf: str | None,
    base_scale: str,
    fps_filter: str,
    hdr10_zscale_chain: str,
    frame_args: FrameArgs | None = None,
    active_timeout_s: float | None = None,
    stderr_limit_bytes: int | None = None,
    line_limit_chars: int | None = None,
    save_stopped_run_log: bool = False,
    output_folder_info: OutputFolder | None = None,
    last_command: list[str] | None = None,
    turn: str | None = None,
    keyframes_low_delay: bool = False,
    every_frame: bool = False,
) -> Callable[..., tuple[int, float, str, list[str]]]:
    """Return a callable that runs FFmpeg for one media item.

    It holds the per-file state (video file, filter-chain choice, retry flags), so each retry tier passes only what
    it changes.

    ``last_command``, when given, holds each run's FFmpeg command from the moment it starts: a tier can decode with
    another ``-hwaccel`` than the worker's GPU (the software Dolby Vision tier has none), and the CPU hand-off judges
    a run by the decoder it asked for.

    ``turn`` is the filters that show the stream as FFmpeg shows it (:func:`media_details.display_turn`). FFmpeg turns
    and mirrors frames in memory by itself but not frames that stay on the GPU, so the GPU scale paths turn them after
    download.

    ``keyframes_low_delay`` adds ``-flags:v +low_delay`` to keyframe-only runs. The MPEG-4 Part 2 decoder holds each
    picture back one frame in case a B-frame comes first; with ``-skip_frame nokey`` the next frame it sees is the
    next keyframe, and in an AVI without PTS the held picture takes that keyframe's timestamp, so every thumbnail is
    one keyframe late. Keyframe-only decode has no B-frames to reorder, so releasing each picture at once is safe; a
    full decode with this flag would output B-frames out of order.

    ``every_frame`` makes a run that isn't keyframe-only decode every frame, also the ones no other frame is predicted
    from.

    ``active_timeout_s`` limits the time a run may take, pauses left out. ``stderr_limit_bytes`` stops a run that
    prints more than that and keeps only the end of its stderr, plus the lines that decide its verdict.
    ``line_limit_chars`` cuts longer lines. ``save_stopped_run_log`` writes the failure log for a run stopped at a
    limit or by the stall watchdog too. All are off for previews, whose stderr the retry cascade reads whole.
    ``frame_args`` makes each run grab that one frame; its thread cap holds on the CPU too.
    ``output_folder_info`` names the folder in the message for a refused write; the working folder when None.
    """
    settings = _RunSettings(
        video_file=video_file,
        output_folder=output_folder,
        gpu=gpu,
        gpu_device_path=gpu_device_path,
        config=config,
        progress_callback=progress_callback,
        ffmpeg_threads_override=ffmpeg_threads_override,
        cancel_check=cancel_check,
        pause_check=pause_check,
        path_kind=path_kind,
        libplacebo_vf=libplacebo_vf,
        base_scale=base_scale,
        fps_filter=fps_filter,
        hdr10_zscale_chain=hdr10_zscale_chain,
        frame_args=frame_args,
        active_timeout_s=active_timeout_s,
        stderr_limit_bytes=stderr_limit_bytes,
        line_limit_chars=line_limit_chars,
        save_stopped_run_log=save_stopped_run_log,
        output_folder_info=output_folder_info,
        last_command=last_command,
        turn=turn,
        keyframes_low_delay=keyframes_low_delay,
        every_frame=every_frame,
    )
    return partial(_run_ffmpeg, settings, _RunnerState())
