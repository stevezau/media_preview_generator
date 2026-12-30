"""Make one file's preview thumbnails: FFmpeg runs, HDR handling and the retry ladder.

:func:`generate_images` is the entry point. It extracts frames with hardware decoding where it can and retries through
a 4-tier ladder (skip-frame → libplacebo (software decode, or NVIDIA after tonemap_cuda) → DV-safe filter → CPU).
:mod:`media_preview_generator.jobs.orchestrator` scans libraries and hands the files to the workers that call it.
"""

import glob
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from loguru import logger

from .. import utils
from ..config import Config
from ..media.ffmpeg_text import extract_ffmpeg_error_summary
from ..shutdown import is_shutting_down
from ..utils import (
    JOB_CONTINUES,
    debug_logging_hint,
    is_node_mode,
    server_log_prefix,
)
from .failures import record_failure
from .ffmpeg_exits import (
    FALLBACK_CODEC,
    FALLBACK_HWACCEL,
    FALLBACK_IO_ERROR,
    FALLBACK_STALL,
    FFMPEG_IO_ERROR_EXIT,
    FFMPEG_STALL_TIMEOUT_SEC,
    FOLDER_WRITE_TEXT,
    GPU_CANT_DECODE_LINE,
    GPU_LACKS_FORMAT,
    GPU_LOST_COLORS,
    GPU_MISDECODES_GRAYSCALE,
    NO_DECODER_SUMMARY,
    STALL_WATCHDOG_LINE,
    CancellationError,
    CodecNotSupportedError,
    WorkingFolderError,
    diagnose_ffmpeg_exit_code,
    fails_on_every_device,
    folder_write_errno,
    gpu_fallback_advice,
    gpu_hand_off,
    gpu_lacks_the_decoder,
    gpu_lacks_the_format,
    hwaccel_in,
    io_cut_off,
    io_error_places,
    missed_references,
    video_has_no_decoder,
    video_input_unreadable,
    was_interrupted,
)
from .ffmpeg_output import clean_output_images
from .filter_chain import (
    DV5_PATH_APPLE_VIDEOTOOLBOX,
    DV5_PATH_INTEL_OPENCL,
    DV5_PATH_LIBPLACEBO,
    DV5_PATH_NVIDIA_CUDA,
    DV5_PATH_VAAPI_VULKAN,
    build_dv5_vf,
    build_fps_filter,
    build_hdr10_zscale_chain,
)
from .hdr_detection import (
    is_dolby_vision,
    track_dynamic_range,
)
from .keyframes import (
    KEYFRAME_DUPLICATE_TOLERANCE,
    PUBLISH_MIN_FRAME_RATIO,
    container_format,
    expected_frame_count,
    fast_pass_came_up_short,
    has_duplicate_thumbnails,
    probe_max_keyframe_gap,
    video_duration_seconds,
    warn_if_frame_count_disagrees_with_duration,
)
from .media_details import (
    display_turn,
    has_steady_frame_rate,
    is_avi_container,
    is_greyscale_h264,
    is_mpeg4_part2,
    read_media_info,
    thumbnails_lost_their_colour,
)
from .retry_cascade import (
    classify_dv_safe_retry_reason,
)
from .thumbnail_packets import plan_packets


def _refuse_profile_5_on_a_mac(
    video_file: str, reason: str, worker_type: str
) -> tuple[bool, int, bool, float, str, str]:
    """Log and record why a Mac worker can't make a Profile 5 file's previews, and return the failed result."""
    logger.error("Couldn't make previews for {}: {}. The file is skipped. " + JOB_CONTINUES, video_file, reason)
    record_failure(video_file, 0, reason, worker_type=worker_type)
    return False, 0, False, 0.0, "", reason


@dataclass(frozen=True)
class _ToneMapping:
    """How one file is filtered on its way to SDR thumbnails.

    Attributes:
        path_kind: The filter chain family ``ffmpeg_runner`` assembles: ``"sdr"`` (fps and scale),
            ``"hdr10_zscale"`` (HDR10, HLG and Dolby Vision over such a base layer) or a Dolby Vision Profile 5 one
            (the ``DV5_PATH_*`` constants of ``filter_chain``).
        dv5_vf: The ready made Profile 5 chain; None for the other families.
        dv5_on_gpu: A Profile 5 GPU tone mapper runs: the runs pass it as ``init_vulkan``, which also turns off
            keyframe skip.
        dv5_on_cuda: NVIDIA's ``tonemap_cuda``.
        dv5_on_vaapi_vulkan: AMD's VAAPI→Vulkan DMA-BUF libplacebo.
        dv5_on_intel_opencl: Intel's VAAPI→OpenCL ``tonemap_opencl``, which opens no Vulkan device.
        vulkan_is_hardware: A hardware Vulkan device exists, which the libplacebo retries need.
        dv5_without_vulkan: Profile 5 with no working Vulkan where the path needs it: the plain SDR chain, without
            keyframe skip. zscale on a Profile 5 stream gives a green overlay (no HDR10 base layer to read), so its
            thumbnails keep normal brightness with a green and purple tint.
    """

    path_kind: str = "sdr"
    dv5_vf: str | None = None
    dv5_on_gpu: bool = False
    dv5_on_cuda: bool = False
    dv5_on_vaapi_vulkan: bool = False
    dv5_on_intel_opencl: bool = False
    vulkan_is_hardware: bool = False
    dv5_without_vulkan: bool = False


def _mac_profile_5_refusal(gpu: str | None, ffmpeg_path: str) -> tuple[str, str] | None:
    """Why a Mac worker can't tone-map Dolby Vision Profile 5, as ``(reason, worker type)``; None if it can."""
    from ..gpu.ffmpeg_capabilities import ffmpeg_has_tonemap_videotoolbox_dovi

    if gpu is None and utils.is_macos():
        return (
            "Dolby Vision Profile 5 on a Mac is tone-mapped on the GPU with VideoToolbox, which the CPU can't "
            "do. Add this node's GPU to a worker group in Settings → Workers",
            "CPU",
        )
    if gpu == "APPLE" and not ffmpeg_has_tonemap_videotoolbox_dovi():
        return (
            f"Dolby Vision Profile 5 on a Mac needs FFmpeg's tonemap_videotoolbox filter, which this FFmpeg "
            f"({ffmpeg_path}) doesn't have or couldn't be checked for. Download install-worker.sh and "
            "its files again, then run install-worker.sh --version X.Y.Z to replace FFmpeg",
            "GPU",
        )
    return None


def _warn_no_vulkan_for_profile_5(video_file: str, track: Any, device: str | None, probe_failure: str | None) -> None:
    from ..gpu.vulkan_probe import dv5_no_vulkan_fix

    # A node has no dashboard: the fix is for its own container, so it is said here.
    how_to_fix = (
        (dv5_no_vulkan_fix() or "The dashboard's Nodes page says why this node's GPU can't use Vulkan.")
        if is_node_mode()
        else "See Notifications (the bell) for steps to enable Vulkan."
    )
    if probe_failure:
        how_to_fix = (
            f"The Vulkan check didn't finish: FFmpeg {probe_failure}. This app tries again by "
            "itself. Regenerate this file's preview once the check finds the GPU."
        )
    logger.warning(
        "{} is Dolby Vision profile 5 (HDR format: {}, transfer: {}), which needs a GPU with working Vulkan. "
        "No working Vulkan device was found (detected device: {!r}), so its thumbnails will "
        "come out green and purple. It is still processed. {}",
        video_file,
        track.hdr_format,
        track.transfer_characteristics,
        device,
        how_to_fix,
    )


def _plan_profile_5(
    video_file: str,
    track: Any,
    *,
    gpu: str | None,
    gpu_device_path: str | None,
    config: Config,
    fps_value: float,
    base_scale: str,
    shown_turn: str | None,
) -> _ToneMapping:
    """Pick the tone mapper of a Dolby Vision Profile 5 file (no HDR10 base layer) and build its filter chain.

    Only an RPU-aware tone mapper can read these: there is no backward compatible HDR10 stream for zscale.
    libplacebo applies the RPU reshaping itself (``apply_dolbyvision``), as do jellyfin-ffmpeg's ``tonemap_opencl``
    (Intel) and ``tonemap_cuda apply_dovi`` (NVIDIA). libplacebo's Vulkan must be hardware: on a software rasterizer
    (llvmpipe, lavapipe) the output has a green overlay. NVIDIA's ``tonemap_cuda`` (Docker Desktop's WSL2 has only
    Mesa Dozen, whose hwupload can't take p010 frames), Intel's OpenCL and Apple's VideoToolbox open no Vulkan
    device. Apple uses ``tonemap_videotoolbox`` only: the jellyfin-ffmpeg install-worker.sh brings has no libplacebo.
    """
    from ..gpu.ffmpeg_capabilities import dv5_uses_cuda
    from ..gpu.vulkan_probe import dv5_uses_intel_opencl, get_vulkan_device_info

    on_videotoolbox = gpu == "APPLE"
    vulkan_info = None
    vulkan_is_hardware = False
    if not on_videotoolbox:
        vulkan_info = get_vulkan_device_info()
        vulkan_is_hardware = not vulkan_info.is_software and vulkan_info.device is not None
    on_cuda = dv5_uses_cuda(gpu)
    on_intel_opencl = dv5_uses_intel_opencl(gpu, gpu_device_path)
    if vulkan_info is not None and not (on_cuda or on_intel_opencl) and not vulkan_is_hardware:
        _warn_no_vulkan_for_profile_5(video_file, track, vulkan_info.device, vulkan_info.failure)
        return _ToneMapping(
            dv5_on_cuda=on_cuda,
            dv5_on_intel_opencl=on_intel_opencl,
            dv5_without_vulkan=True,
        )

    on_vaapi_vulkan = False
    if on_cuda:
        path_kind = DV5_PATH_NVIDIA_CUDA
    elif on_videotoolbox:
        path_kind = DV5_PATH_APPLE_VIDEOTOOLBOX
    elif on_intel_opencl:
        path_kind = DV5_PATH_INTEL_OPENCL
    else:
        # AMD's VAAPI→Vulkan DMA-BUF libplacebo where there is a render node; otherwise software decode and
        # libplacebo, which is also NVIDIA's chain without tonemap_cuda.
        on_vaapi_vulkan = bool(
            gpu is not None
            and gpu != "NVIDIA"
            and gpu_device_path is not None
            and gpu_device_path.startswith("/dev/dri/")
        )
        path_kind = DV5_PATH_VAAPI_VULKAN if on_vaapi_vulkan else DV5_PATH_LIBPLACEBO
    logger.info(
        "Dolby Vision profile 5 detected for {} (HDR format: {}, transfer: {}). Using {} tone mapping.",
        video_file,
        track.hdr_format,
        track.transfer_characteristics,
        {
            DV5_PATH_NVIDIA_CUDA: "CUDA",
            DV5_PATH_INTEL_OPENCL: "OpenCL",
            DV5_PATH_APPLE_VIDEOTOOLBOX: "VideoToolbox",
        }.get(path_kind, "libplacebo"),
    )
    # The VAAPI, CUDA and VideoToolbox paths' frames stay on the GPU until their download, which FFmpeg doesn't turn
    # upright; the libplacebo path uploads frames FFmpeg has already turned. Apple's other paths decode to memory, so
    # only this one probes the turn.
    if on_videotoolbox:
        turn = display_turn(video_file, ffmpeg_path=config.ffmpeg_path)
    else:
        turn = shown_turn if path_kind != DV5_PATH_LIBPLACEBO else None
    return _ToneMapping(
        path_kind=path_kind,
        dv5_vf=build_dv5_vf(
            path_kind=path_kind,
            tonemap_algorithm=config.tonemap_algorithm,
            fps_value=fps_value,
            base_scale=f"{turn},{base_scale}" if turn else base_scale,
        ),
        dv5_on_gpu=True,
        dv5_on_cuda=on_cuda,
        dv5_on_vaapi_vulkan=on_vaapi_vulkan,
        dv5_on_intel_opencl=on_intel_opencl,
        vulkan_is_hardware=vulkan_is_hardware,
    )


def _plan_base_layer(video_file: str, track: Any, range_kind: str) -> _ToneMapping:
    """The chain of a file that isn't Dolby Vision Profile 5: zscale tone mapping for HDR, plain SDR otherwise."""
    hdr_format = track.hdr_format
    transfer = track.transfer_characteristics
    if range_kind == "hdr":
        if is_dolby_vision(hdr_format):
            # Dolby Vision 7, 8 or 10 over an HDR10 or HLG base layer, which FFmpeg reads by default, so the zscale
            # chain is right and the RPU is never needed.
            logger.info(
                "Dolby Vision with an HDR10/HLG base layer detected for {} (HDR format: {}, transfer: {}). "
                "Tone mapping the base layer.",
                video_file,
                hdr_format,
                transfer,
            )
        elif hdr_format in (None, "None"):
            # PQ or HLG with no HDR metadata. Without tone mapping the thumbnails come out washed out; the tonemap
            # filter falls back to a default peak when there is no mastering display or MaxCLL data.
            logger.info(
                "HDR transfer detected for {} without HDR metadata; using zscale tone mapping (transfer={!r})",
                video_file,
                transfer,
            )
        return _ToneMapping(path_kind="hdr10_zscale")
    if is_dolby_vision(hdr_format):
        # A Dolby Vision record on a video that declares an SDR curve: the picture is ordinary SDR, so tone mapping
        # would ruin it.
        logger.info(
            "{} has a Dolby Vision tag, but its video declares {}, which is SDR. "
            "It is processed as SDR without tone mapping.",
            video_file,
            transfer,
        )
    return _ToneMapping()


@dataclass(frozen=True)
class _DecodePlan:
    """How much of a video the first run decodes: the whole of it, unless a field says otherwise.

    Attributes:
        keyframes_only: Only the keyframes (``-skip_frame:v nokey``).
        packet_filter: Only the packets the thumbnails need (``thumbnail_packets``).
    """

    keyframes_only: bool = False
    packet_filter: str | None = None


def _plan_decode(
    video_file: str,
    media_info: Any,
    config: Config,
    *,
    fps_value: float,
    keyframes_without_pts: bool,
    report_slow_path: Callable[[], None],
) -> _DecodePlan:
    """Pick the least decoding that gives every thumbnail its own picture: the keyframes alone where they are enough.

    With keyframes further apart than the thumbnail interval, the fps filter has no new frame for some thumbnails and
    repeats the previous keyframe (#238). The probe samples keyframe spacing at windows across the runtime (#283: a
    scan of the whole file costs a full extra read and timed out on large ones). A sparse stretch between two windows
    can slip through; the duplicate check after extraction catches it, at the cost of one wasted fast pass.

    A gap slightly over the interval is allowed, up to ``interval / (1 - KEYFRAME_DUPLICATE_TOLERANCE)``: there the
    share of duplicates reaches the tolerance, and 10.4 s keyframes at a 10 s interval aren't worth a full decode
    (#256).
    """
    # No cancel check before the probe: ffprobe has its own timeout, and an early one would bypass the path that
    # terminates FFmpeg.
    interval = config.thumbnail_interval
    gap_limit = interval / (1 - KEYFRAME_DUPLICATE_TOLERANCE)
    max_gap = probe_max_keyframe_gap(
        video_file,
        duration_s=video_duration_seconds(media_info),
        gap_limit=gap_limit,
        container=container_format(media_info),
        dts_keyframes=keyframes_without_pts,
        ffmpeg_path=config.ffmpeg_path,
    )
    if max_gap is None:
        logger.info(
            "Slow path for '{}': couldn't read this file's snapshot frame layout. "
            "Decoding the whole video instead of reusing snapshot frames (slower).",
            os.path.basename(video_file),
        )
        return _DecodePlan()
    if max_gap > gap_limit:
        packets = plan_packets(video_file, media_info, fps_value=fps_value, ffmpeg_path=config.ffmpeg_path)
        logger.info(
            "Slow path for '{}': this video stores a fresh snapshot frame every ~{:.1f}s, "
            "while thumbnails are set to every {}s. Decoding {} so each thumbnail is "
            "unique (slower).",
            os.path.basename(video_file),
            max_gap,
            interval,
            f"about {packets.share:.0%} of the video, the part the thumbnails need," if packets else "the whole video",
        )
        report_slow_path()
        return _DecodePlan(packet_filter=packets.packet_filter if packets else None)
    logger.debug(
        "keyframe-probe: file='{}' max_gap={:.2f}s interval={}s gap_limit={:.2f}s → keep -skip_frame nokey",
        video_file,
        max_gap,
        interval,
        gap_limit,
    )
    return _DecodePlan(keyframes_only=True)


@dataclass(frozen=True)
class _Run:
    """What one FFmpeg run returned."""

    rc: int
    seconds: float
    speed: str
    stderr_lines: list[str]


@dataclass(frozen=True)
class _Outcome:
    """The latest run and how many of its frames may be published."""

    run: _Run
    image_count: int

    @property
    def failed(self) -> bool:
        return self.run.rc != 0 and self.image_count == 0


@dataclass(frozen=True)
class _FileVerdict:
    """What the keyframe and full decode runs showed about the file itself; no later tier changes it."""

    # No other filter chain or device decodes a video FFmpeg has no decoder for.
    no_decoder: bool
    # FFmpeg couldn't open or parse the file: another device reads the same bytes.
    input_unreadable: bool


class _FileRuns:
    """The FFmpeg runs made for one file: where their frames go and what they leave behind.

    Attributes:
        stderr_lines_all: The stderr of every run so far.
        partial_discarded: A run's frames were discarded, or a run was interrupted (stopped from outside: a SIGTERM,
            SIGINT, SIGHUP or SIGKILL, FFmpeg's 255, the stall watchdog, or an I/O error with no GPU error; see
            ``was_interrupted``). The libplacebo and DV-safe tiers are for runs that ended on the file having written
            nothing (a filter chain the GPU or file can't take, or a crash), so they're then skipped: a DV-safe rerun
            would turn a stalled disk into a full-length wrong-colour preview. A GPU run goes to the CPU fallback
            instead; a CPU run fails and is retried later.
        retried: The last retry tier that ran: ``full_decode``, ``libplacebo``, ``sw_libplacebo``, ``dv_safe`` or None.
    """

    def __init__(
        self,
        video_file: str,
        output_folder: str,
        gpu: str | None,
        *,
        run_ffmpeg: Callable[..., tuple[int, float, str, list[str]]],
        last_command: list[str],
        cancel_check: Callable[[], bool] | None,
        expected_frames: float | None,
    ) -> None:
        self.video_file = video_file
        self.output_folder = output_folder
        self.gpu = gpu
        self.expected_frames = expected_frames
        self._run_ffmpeg = run_ffmpeg
        self._last_command = last_command
        self._cancel_check = cancel_check
        self.stderr_lines_all: list[str] = []
        self.partial_discarded = False
        self.retried: str | None = None

    def run(self, *args: Any, **kwargs: Any) -> _Run:
        """One FFmpeg run, on any tier. A run the folder refused to write ends the file at once, frames deleted.

        Whatever it wrote stops wherever the folder filled up, its last frame cut short. Another tier or the CPU
        writes to the same folder, and a short preview would be marked fresh, so later scans would skip it.

        Raises:
            WorkingFolderError: The folder is full, over its quota, read-only, or not writable by this user.
        """
        rc, seconds, speed, stderr_lines = self._run_ffmpeg(*args, **kwargs)
        refused = folder_write_errno(rc, stderr_lines, self.output_folder)
        if refused is not None:
            clean_output_images(self.output_folder)
            raise WorkingFolderError(refused, FOLDER_WRITE_TEXT[refused][0], self.output_folder)
        if stderr_lines:
            self.stderr_lines_all.extend(stderr_lines)
        return _Run(rc, seconds, speed, stderr_lines)

    def raise_if_cancelled(self) -> None:
        if self._cancel_check and self._cancel_check():
            raise CancellationError(f"Processing cancelled for {self.video_file}")

    def asked_for(self, argument: str) -> bool:
        """Whether the latest run's command holds ``argument``."""
        return argument in self._last_command

    def decode_in_full(self, *, init_vulkan: bool) -> _Run:
        """Decode the whole video after a run that left some of it out, whose frames are deleted."""
        self.retried = "full_decode"
        clean_output_images(self.output_folder)
        return self.run(use_skip=False, init_vulkan=init_vulkan)

    def hwaccel(self) -> str | None:
        """The decoder the latest run asked for."""
        return hwaccel_in(self._last_command)

    def frames_written(self) -> int:
        return len(glob.glob(os.path.join(glob.escape(self.output_folder), "img*.jpg")))

    def usable_frames(self, run: _Run) -> int:
        """Frames the last FFmpeg run wrote that may be published; a discarded set is deleted and counts as none.

        An interrupted run (``was_interrupted``) stopped wherever that landed, so its frames are discarded on every
        tier: published, they'd be a preview that ends early which ``.meta`` then marks fresh. A run that ended on the
        file (a non-zero exit of its own, a crash, or exit 251 from a GPU error) is kept once it wrote
        ``PUBLISH_MIN_FRAME_RATIO`` of the expected frames. Short of that a GPU run's frames are discarded, since the
        CPU still gets a turn, and a CPU run's are kept: a truncated or damaged file fails (or crashes) the same way on
        every scan, and a short preview beats decoding it again each time. With no known runtime a run can't show it
        came close, so it counts as short.
        """
        rc, expected, video_file = run.rc, self.expected_frames, self.video_file
        count = self.frames_written()
        interrupted = was_interrupted(rc, run.stderr_lines)
        if interrupted:
            self.partial_discarded = True  # stopped wherever it was: no filter-chain tier helps, frames or not
        if rc == 0 or count == 0:
            return count
        share = f", {count / expected:.0%} of the {expected:.0f} expected," if expected else ""
        if interrupted:
            logger.warning(
                "FFmpeg {} (exit code {}) after writing {} thumbnails for {}, discarding them rather than "
                "publishing a preview that ends where it stopped.",
                "hit an I/O error" if rc == FFMPEG_IO_ERROR_EXIT else "was stopped",
                rc,
                count,
                video_file,
            )
        elif expected and count / expected >= PUBLISH_MIN_FRAME_RATIO:
            logger.warning(
                "FFmpeg exited with code {} after writing {} thumbnails{} for {}, publishing them. Some decoders "
                "report an error right at the end of a file. If this preview stops early, try playing the file.",
                rc,
                count,
                share,
                video_file,
            )
            return count
        elif self.gpu is None:
            logger.warning(
                "FFmpeg exited with code {} on CPU after writing {} thumbnails{} for {}, publishing them. The "
                "preview may be short. The file is likely truncated or damaged. Try playing it to check.",
                rc,
                count,
                share,
                video_file,
            )
            return count
        else:
            logger.warning(
                "FFmpeg exited with code {} on the GPU after writing {} thumbnails{} for {}, discarding them so "
                "the CPU can try the whole file.",
                rc,
                count,
                share,
                video_file,
            )
        clean_output_images(self.output_folder)
        self.partial_discarded = True
        return 0

    def another_chain_can_help(self, outcome: _Outcome, verdict: _FileVerdict) -> bool:
        """Whether a run failed in a way another filter chain may get past.

        Not after a stalled or stopped run (``partial_discarded``): that points at the disk or a signal, which another
        filter chain doesn't fix and would wait out again.
        """
        return outcome.failed and not self.partial_discarded and not verdict.no_decoder and not verdict.input_unreadable


def _log_stderr_excerpt(lines: list[str]) -> None:
    logger.debug("FFmpeg stderr excerpt (last 5 lines): {}", "\n".join(lines[-5:]) if lines else "No stderr output")


def _decode_frames(
    runs: _FileRuns, plan: _DecodePlan, *, init_vulkan: bool, report_slow_path: Callable[[], None]
) -> _Run:
    """The first run, followed by one full decode when a run that left something out wasn't good enough."""
    if plan.packet_filter is not None:
        first = runs.run(use_skip=False, init_vulkan=init_vulkan, packet_filter=plan.packet_filter)
        if not runs.asked_for(plan.packet_filter):
            return first  # the runner read the file without its SEI, and then it decodes the whole video
        if first.rc != 0:
            return _full_decode_after_failure(runs, first, init_vulkan=init_vulkan)
        return _full_decode_after_missed_packets(runs, first, init_vulkan=init_vulkan)
    first = runs.run(plan.keyframes_only, init_vulkan=init_vulkan)
    if not plan.keyframes_only:
        return first
    if first.rc != 0:
        return _full_decode_after_failure(runs, first, init_vulkan=init_vulkan)
    return _full_decode_after_thin_fast_pass(runs, first, init_vulkan=init_vulkan, report_slow_path=report_slow_path)


def _full_decode_after_failure(runs: _FileRuns, first: _Run, *, init_vulkan: bool) -> _Run:
    """Decode the whole video after a failed run that left frames out, unless that would end the same way."""
    stderr_lines = first.stderr_lines
    # Not after the decoder said it can't decode the file (on this GPU, or at all), nor after the GPU turned out to
    # have no decoder for it: full-frame decode asks the same one.
    cant_decode = (
        GPU_CANT_DECODE_LINE in stderr_lines
        or video_has_no_decoder(stderr_lines)
        or video_input_unreadable(first.rc, stderr_lines, frames_written=False)
        or gpu_lacks_the_decoder(first.rc, stderr_lines, runs.hwaccel(), stderr_lines)
    )
    # Nor after the stall watchdog: the mount is stuck and a rerun would wait out another full timeout.
    stalled = STALL_WATCHDOG_LINE in stderr_lines
    if cant_decode or stalled or is_shutting_down():
        return first
    runs.raise_if_cancelled()
    logger.warning(
        "The quick decode of {} stopped with exit code {} after {} thumbnail(s). Retrying with a "
        "full decode (slower). This is automatic. No action needed.",
        runs.video_file,
        first.rc,
        runs.frames_written(),
    )
    return runs.decode_in_full(init_vulkan=init_vulkan)


def _full_decode_after_missed_packets(runs: _FileRuns, first: _Run, *, init_vulkan: bool) -> _Run:
    """Decode the whole video when a successful run with packets left out turned out to need some of them.

    The file was checked first (``plan_packets``), so this is for one that differs where it wasn't looked at.
    """
    written = runs.frames_written()
    came_up_short = fast_pass_came_up_short(written, runs.expected_frames)
    if not (came_up_short or missed_references(first.stderr_lines)):
        return first
    runs.raise_if_cancelled()
    logger.info(
        "Re-running '{}' with a full decode: {}.",
        os.path.basename(runs.video_file),
        f"the quick decode made only {written} thumbnail(s)"
        if came_up_short
        else "the quick decode skipped frames some thumbnails need",
    )
    return runs.decode_in_full(init_vulkan=init_vulkan)


def _full_decode_after_thin_fast_pass(
    runs: _FileRuns, first: _Run, *, init_vulkan: bool, report_slow_path: Callable[[], None]
) -> _Run:
    """Decode the whole video when a successful keyframe-only run wrote repeats or far too few frames.

    Repeats happen on the rare file whose keyframe spacing the probe cleared but which is too sparse in the middle
    (#238). Too few frames happen with intra refresh, or any stream whose flagged keyframes are P-frames with a
    recovery point: a keyframe-only decode can't rebuild them and exits 0 with one thumbnail for a whole film (#445).
    """
    written = runs.frames_written()
    came_up_short = fast_pass_came_up_short(written, runs.expected_frames)
    if not (came_up_short or has_duplicate_thumbnails(runs.output_folder)):
        return first
    runs.raise_if_cancelled()
    if came_up_short:
        logger.warning(
            "Re-running '{}' with a full decode: the quick decode made only {} thumbnail(s){}.",
            os.path.basename(runs.video_file),
            written,
            f" of the ~{runs.expected_frames:.0f} this video needs" if runs.expected_frames else "",
        )
    else:
        logger.warning(
            "Re-running '{}' without snapshot reuse: the quick decode produced duplicate "
            "thumbnails even though the upfront check looked safe. This file has unusual "
            "snapshot spacing, so it is decoded in full.",
            os.path.basename(runs.video_file),
        )
        # Only here: the job's slow-path note says a longer interval helps, which no interval does for a file whose
        # snapshot frames can't be decoded alone.
        report_slow_path()
    return runs.decode_in_full(init_vulkan=init_vulkan)


def _retry_libplacebo_after_cuda(
    runs: _FileRuns,
    outcome: _Outcome,
    verdict: _FileVerdict,
    plan: _ToneMapping,
    *,
    tonemap_algorithm: str,
    fps_value: float,
    base_scale: str,
) -> _Outcome:
    """After a failed ``tonemap_cuda`` run, try NVIDIA's libplacebo chain (CUDA decode, hwupload to Vulkan).

    That is the path NVIDIA takes when FFmpeg lacks ``tonemap_cuda``. It needs a hardware Vulkan device; without one
    the DV-safe retry takes the file.
    """
    if not (
        runs.another_chain_can_help(outcome, verdict)
        and plan.dv5_on_cuda
        and plan.vulkan_is_hardware
        and not is_shutting_down()
    ):
        return outcome
    runs.raise_if_cancelled()
    runs.retried = "libplacebo"
    logger.warning(
        "CUDA tone mapping failed for Dolby Vision file {} (exit code {}). Retrying with libplacebo tone mapping "
        "on Vulkan, which is slower. If this happens for every Dolby Vision file, check the NVIDIA driver.",
        runs.video_file,
        outcome.run.rc,
    )
    _log_stderr_excerpt(runs.stderr_lines_all)
    clean_output_images(runs.output_folder)
    # FFmpeg turns these frames itself before hwupload, so no turn filters.
    vf = build_dv5_vf(
        path_kind=DV5_PATH_LIBPLACEBO, tonemap_algorithm=tonemap_algorithm, fps_value=fps_value, base_scale=base_scale
    )
    run = runs.run(use_skip=False, init_vulkan=True, vf_override=vf, path_kind_override=DV5_PATH_LIBPLACEBO)
    return _Outcome(run, runs.usable_frames(run))


def _retry_software_libplacebo(
    runs: _FileRuns,
    outcome: _Outcome,
    verdict: _FileVerdict,
    plan: _ToneMapping,
    *,
    tonemap_algorithm: str,
    fps_value: float,
    base_scale: str,
) -> _Outcome:
    """After a failed Intel OpenCL or AMD VAAPI→Vulkan run, try software decode and libplacebo.

    That tone-maps Dolby Vision correctly at CPU decode speed, where the DV-safe chain gives a green and purple tint.
    Under the NVIDIA Container Runtime an Intel GPU can be invisible to OpenCL ("No matching devices found"): NEO
    enumerates GPUs through /dev/dri/by-path/, which that runtime fills for NVIDIA cards only.
    """
    if not (
        runs.another_chain_can_help(outcome, verdict)
        and (plan.dv5_on_vaapi_vulkan or plan.dv5_on_intel_opencl)
        and plan.vulkan_is_hardware
        and not is_shutting_down()
    ):
        return outcome
    runs.raise_if_cancelled()
    runs.retried = "sw_libplacebo"
    stderr_lines = outcome.run.stderr_lines
    cause = extract_ffmpeg_error_summary(stderr_lines) or f"exit code {outcome.run.rc}"
    if any("No matching devices found" in line for line in stderr_lines):
        cause += " (OpenCL found no GPU, usually a conflict between the container runtime and the GPU driver)"
    logger.warning(
        "Dolby Vision tone mapping on the GPU ({}) failed for {}: {}. Using the CPU with software tone mapping, "
        "which is slower. If this happens for every Dolby Vision file, check the GPU drivers.",
        "OpenCL" if plan.dv5_on_intel_opencl else "VAAPI and Vulkan",
        runs.video_file,
        cause,
    )
    _log_stderr_excerpt(runs.stderr_lines_all)
    clean_output_images(runs.output_folder)
    # The same chain as NVIDIA's libplacebo one, run without hardware decode so it works on any host with a hardware
    # Vulkan device.
    vf = build_dv5_vf(
        path_kind=DV5_PATH_LIBPLACEBO, tonemap_algorithm=tonemap_algorithm, fps_value=fps_value, base_scale=base_scale
    )
    run = runs.run(use_skip=False, init_vulkan=True, dv5_software_decode=True, vf_override=vf)
    return _Outcome(run, runs.usable_frames(run))


def _last_tone_mapper(plan: _ToneMapping, retried: str | None) -> str:
    """The name of the Profile 5 tone mapper the latest run used."""
    if plan.dv5_on_cuda and retried != "libplacebo":
        return "CUDA"
    if plan.path_kind == DV5_PATH_APPLE_VIDEOTOOLBOX:
        return "VideoToolbox"
    if plan.dv5_on_intel_opencl and retried != "sw_libplacebo":
        return "OpenCL"
    return "libplacebo"


def _retry_without_tone_mapping(
    runs: _FileRuns, outcome: _Outcome, verdict: _FileVerdict, plan: _ToneMapping
) -> tuple[_Outcome, str | None]:
    """After a Dolby Vision or tone mapping error, try once with plain fps and scale (issue #130).

    ``path_kind_override="sdr"`` still gives the vendor's GPU scale and hwdownload while the GPU decodes, so the
    frames left on the GPU never reach a CPU-only scale filter.

    Returns:
        The latest outcome, and what failed when the CPU has nothing left to try.

    Raises:
        CodecNotSupportedError: A GPU run failed even so.
    """
    if not runs.another_chain_can_help(outcome, verdict) or is_shutting_down():
        return outcome, None
    runs.raise_if_cancelled()
    error = classify_dv_safe_retry_reason(
        runs.stderr_lines_all,
        use_libplacebo=plan.dv5_on_gpu,
        tone_mapper=_last_tone_mapper(plan, runs.retried),
    )
    if error is None:
        return outcome, None
    runs.retried = "dv_safe"
    logger.warning(
        "{} for {}. Retrying with simpler filters that skip tone mapping. "
        "This is automatic. No action needed. Thumbnails may come out with the wrong colors.",
        error,
        runs.video_file,
    )
    _log_stderr_excerpt(runs.stderr_lines_all)
    clean_output_images(runs.output_folder)
    run = runs.run(use_skip=False, path_kind_override="sdr")
    outcome = _Outcome(run, runs.usable_frames(run))
    if not outcome.failed:
        return outcome, None
    if runs.gpu is None:
        return outcome, error
    cut_off = gpu_hand_off(
        run.rc, run.stderr_lines, runs.stderr_lines_all, stopped_part_way=False, hwaccel=runs.hwaccel()
    )
    disk = cut_off if cut_off and cut_off[0] in (FALLBACK_STALL, FALLBACK_IO_ERROR) else None
    clean_output_images(runs.output_folder)
    if disk is not None:
        raise CodecNotSupportedError(
            f"GPU processing failed ({disk[1]}) for {runs.video_file} (exit code {run.rc})", kind=disk[0]
        )
    lacks_format = gpu_lacks_the_format(run.stderr_lines, runs.stderr_lines_all)
    if cut_off and cut_off[0] == FALLBACK_CODEC and lacks_format:
        raise CodecNotSupportedError(
            f"GPU processing failed ({GPU_LACKS_FORMAT} this video's format) for {runs.video_file} "
            f"(exit code {run.rc})",
            kind=FALLBACK_CODEC,
        )
    # With no other cause named, the simpler chain failed on the GPU too: its decoder or filters.
    raise CodecNotSupportedError(
        f"{error} in GPU context for {runs.video_file}", kind=cut_off[0] if cut_off else FALLBACK_HWACCEL
    )


def _hand_off_failed_gpu_run(runs: _FileRuns, outcome: _Outcome) -> None:
    """Give a file the GPU couldn't preview to another GPU or the CPU, unless that would fail the same way.

    A failed CPU run goes on to be reported, unless the job was cancelled: a container's stop reaches FFmpeg as soon as
    the app, so FFmpeg may have ended before the cancel stopped it.

    Raises:
        CodecNotSupportedError: The worker reruns the file (``jobs/worker.py``).
        CancellationError: The job was cancelled.
    """
    if not outcome.failed:
        return
    runs.raise_if_cancelled()
    if runs.gpu is None:
        return
    rc, stderr_lines = outcome.run.rc, outcome.run.stderr_lines
    hand_off = gpu_hand_off(
        rc, stderr_lines, runs.stderr_lines_all, stopped_part_way=runs.partial_discarded, hwaccel=runs.hwaccel()
    )
    if (
        hand_off is None
        and not is_shutting_down()
        and not fails_on_every_device(rc, stderr_lines, stopped_part_way=runs.partial_discarded)
    ):
        hand_off = FALLBACK_HWACCEL, "FFmpeg failed without writing a thumbnail"
    if hand_off is None:
        return
    kind, reason = hand_off
    if kind == FALLBACK_CODEC and gpu_lacks_the_format(stderr_lines, runs.stderr_lines_all):
        reason = f"{GPU_LACKS_FORMAT} this video's format"
    logger.warning(
        "GPU processing failed for {} (reason: {}, exit code {}). Another GPU or the CPU takes it. {}",
        runs.video_file,
        reason,
        rc,
        gpu_fallback_advice(kind),
    )
    _log_stderr_excerpt(stderr_lines)
    clean_output_images(runs.output_folder)
    raise CodecNotSupportedError(f"GPU processing failed ({reason}) for {runs.video_file} (exit code {rc})", kind=kind)


def _refuse_colorless_gpu_frames(video_file: str, output_folder: str) -> None:
    """Discard thumbnails the GPU decoded without colors.

    Raises:
        CodecNotSupportedError: Every thumbnail came out green.
    """
    if not thumbnails_lost_their_colour(output_folder):
        return
    logger.info(
        "The GPU decoded {} without its colors (every thumbnail came out green), so its decoder can't handle this "
        "video; another GPU or the CPU makes its thumbnails instead.",
        video_file,
    )
    clean_output_images(output_folder)
    raise CodecNotSupportedError(f"GPU processing failed ({GPU_LOST_COLORS}) for {video_file}", kind=FALLBACK_CODEC)


def _name_thumbnails_by_time(output_folder: str, interval: int) -> int:
    """Rename FFmpeg's ``img-000001.jpg`` sequence to each frame's second, and count the JPEGs."""
    for image in glob.glob(os.path.join(glob.escape(output_folder), "img*.jpg")):
        match = re.search(r"(\d+)", os.path.basename(image))
        if match is None:
            # A file someone else put in the folder: leave it rather than fail the renaming.
            logger.debug("Skipping rename for non-numeric image filename: {}", image)
            continue
        frame_second = (int(match.group(1)) - 1) * interval
        os.rename(image, os.path.join(output_folder, f"{frame_second:010d}.jpg"))
    return len(glob.glob(os.path.join(glob.escape(output_folder), "*.jpg")))


# How the log line of a finished file names its last retry tier: after success, and after failure.
_RETRY_SUFFIXES = {
    None: ("", ""),
    "full_decode": (" (retry full decode)", " after retry"),
    "libplacebo": (" (libplacebo retry)", " after libplacebo retry"),
    "sw_libplacebo": (" (sw libplacebo retry)", " after sw libplacebo retry"),
    "dv_safe": (" (DV-safe retry)", " after DV-safe retry"),
}


def _report_failed_file(
    runs: _FileRuns, outcome: _Outcome, verdict: _FileVerdict, plan: _ToneMapping, dead_end: str | None
) -> str:
    """Log and record a file that got no thumbnails, and return its error summary."""
    video_file = runs.video_file
    rc, stderr_lines = outcome.run.rc, outcome.run.stderr_lines
    # The FFmpeg run already logged the one line for a video no device can decode; any other file gets its one here.
    error_summary = NO_DECODER_SUMMARY if verdict.no_decoder else extract_ffmpeg_error_summary(runs.stderr_lines_all)
    # A file that went away under FFmpeg isn't a failed file: the caller ends it as replaced or not found. A node
    # can't tell (its disk may differ from the app's), so it reports the failure and the app decides.
    source_gone = (
        verdict.input_unreadable
        and not is_node_mode()
        and not os.path.isfile(video_file)
        and any("No such file or directory" in line for line in stderr_lines)
    )
    if source_gone:
        return error_summary
    suffix = _RETRY_SUFFIXES[runs.retried][1]
    reason = (
        f"FFmpeg exit {rc} ({diagnose_ffmpeg_exit_code(rc, stderr_lines, runs.output_folder)}){suffix}"
        if rc != 0
        else f"0 images{suffix}"
    )
    if error_summary:
        reason = f"{reason}: {error_summary}"
    if not verdict.no_decoder:
        logger.error(
            "FFmpeg produced no preview frames for {}: {}{}. {} " + JOB_CONTINUES,
            video_file,
            reason,
            f" ({dead_end})" if dead_end else "",
            _failed_file_advice(outcome.run),
        )
    record_failure(video_file, rc, reason, worker_type="GPU" if runs.gpu is not None else "CPU")
    return error_summary


def _failed_file_advice(run: _Run) -> str:
    """What the reader of a failed file's error line can do about it."""
    stalled = STALL_WATCHDOG_LINE in run.stderr_lines
    if stalled or io_cut_off(run.rc, run.stderr_lines):
        why = f"FFmpeg stopped making progress for {FFMPEG_STALL_TIMEOUT_SEC} s" if stalled else "I/O error"
        places = "the disk or network share it is on" if stalled else io_error_places()
        return (
            f"The last run was stopped by the disk ({why}). If this keeps happening, check {places}. "
            "The file is tried again in a later job."
        )
    if was_interrupted(run.rc, run.stderr_lines):
        return (
            "Something outside this file stopped FFmpeg, such as the container stopping. The file is tried again in a "
            "later job."
        )
    return (
        "The file may be damaged or use a codec this FFmpeg can't read. Try playing it in a media "
        f"player (if it plays, FFmpeg may need an upgrade), then {debug_logging_hint()} to see "
        "FFmpeg's own output. The file is skipped."
    )


def generate_images(
    video_file: str,
    output_folder: str,
    gpu: str | None,
    gpu_device_path: str | None,
    config: Config,
    progress_callback=None,
    ffmpeg_threads_override: int | None = None,
    cancel_check=None,
    pause_check=None,
    slow_path_callback: Callable[[], None] | None = None,
    cut_short_callback: Callable[[float], None] | None = None,
) -> tuple[bool, int, bool, float, str, str | None]:
    """Generate thumbnail images from ``video_file`` using FFmpeg.

    Selects hardware acceleration based on ``gpu`` / ``gpu_device_path``
    and runs the 4-tier retry cascade on failure (skip-frame →
    libplacebo → DV-safe filter → CPU fallback). On codec-level GPU
    failure, raises :class:`CodecNotSupportedError`; the worker gives the
    file to another GPU or reruns it on the CPU.

    Args:
        video_file: Path to input video file.
        output_folder: Directory where thumbnail images are written.
        gpu: GPU type (``NVIDIA``/``AMD``/``INTEL``/``APPLE``) or ``None``.
        gpu_device_path: Device path (e.g. ``/dev/dri/renderD128`` for VAAPI).
        config: Processing config.
        progress_callback: Optional progress callback for UI updates.
        ffmpeg_threads_override: FFmpeg's thread count for this run, in place of ``config.ffmpeg_threads``.
        cancel_check: Optional callable returning ``True`` when the job is cancelled.
        pause_check: Optional callable returning ``True`` while FFmpeg should be suspended.
        slow_path_callback: Optional callable invoked when this file's snapshot frames are too far apart for the
            interval, so it is fully decoded (decided up front, or after the fast pass produced duplicate thumbnails).
            Not for a file whose layout couldn't be read: the interval isn't why that one is slow.
        cut_short_callback: Optional callable invoked with the second where the video really ends when the file stops
            well before the runtime it states (an interrupted download or copy).

    Returns:
        Tuple of ``(success, image_count, hw_used, seconds, speed, error_summary)``.

    Raises:
        CodecNotSupportedError: The GPU couldn't produce the preview (the worker reruns the file on the CPU).
        CancellationError: The job was cancelled.
        WorkingFolderError: FFmpeg couldn't write the thumbnails to ``output_folder`` (full, over its quota,
            read-only, or not writable by this user); none of them are kept.
    """
    media_info = read_media_info(video_file, ffmpeg_path=config.ffmpeg_path)
    if gpu == "NVIDIA" and is_greyscale_h264(media_info):
        # NVDEC decodes H.264 greyscale into coloured stripes and FFmpeg reports success (a Quadro P5000 and a TITAN
        # RTX; Intel's VAAPI decodes it right), so it's a codec the GPU lacks, known before any GPU run.
        logger.info(
            "{} is grayscale H.264, which this GPU decodes into the wrong colors; another GPU or the CPU makes its "
            "thumbnails instead.",
            video_file,
        )
        raise CodecNotSupportedError(
            f"GPU processing skipped ({GPU_MISDECODES_GRAYSCALE}) for {video_file}",
            kind=FALLBACK_CODEC,
        )
    # Only frames kept as CUDA or VAAPI surfaces need turning by the app: FFmpeg turns frames in memory itself (the
    # CPU's and VideoToolbox's), so no other worker pays for the probe. Apple's Dolby Vision Profile 5 run
    # keeps VideoToolbox frames on the GPU and probes the turn itself, in ``_plan_profile_5``.
    shown_turn = display_turn(video_file, ffmpeg_path=config.ffmpeg_path) if gpu in ("NVIDIA", "INTEL", "AMD") else None
    fps_value = round(1 / config.thumbnail_interval, 6)
    base_scale = "scale=w=320:h=240:force_original_aspect_ratio=decrease"

    plan = _ToneMapping()
    if media_info.video_tracks:
        track = media_info.video_tracks[0]
        range_kind = track_dynamic_range(track)
        if range_kind == "dv_profile5":
            refusal = _mac_profile_5_refusal(gpu, config.ffmpeg_path)
            if refusal is not None:
                return _refuse_profile_5_on_a_mac(video_file, *refusal)
            plan = _plan_profile_5(
                video_file,
                track,
                gpu=gpu,
                gpu_device_path=gpu_device_path,
                config=config,
                fps_value=fps_value,
                base_scale=base_scale,
                shown_turn=shown_turn,
            )
        else:
            plan = _plan_base_layer(video_file, track, range_kind)

    # The factory captures the per-file state and returns the callable the retry tiers below run.
    from .ffmpeg_runner import create_ffmpeg_runner

    # AVI keyframes of MPEG-4 Part 2 have no PTS. The probe then reads their DTS, which is their display time, and
    # the keyframe pass needs low_delay for FFmpeg to give them that time too. Matroska and MP4 keep a real PTS, so
    # neither is needed there. The container is known before FFmpeg runs, unlike whether the probe fell back.
    keyframes_without_pts = is_mpeg4_part2(media_info) and is_avi_container(media_info)
    last_command: list[str] = []
    run_ffmpeg = create_ffmpeg_runner(
        video_file=video_file,
        output_folder=output_folder,
        gpu=gpu,
        gpu_device_path=gpu_device_path,
        config=config,
        progress_callback=progress_callback,
        ffmpeg_threads_override=ffmpeg_threads_override,
        cancel_check=cancel_check,
        pause_check=pause_check,
        path_kind=plan.path_kind,
        libplacebo_vf=plan.dv5_vf,
        base_scale=base_scale,
        fps_filter=build_fps_filter(fps_value),
        hdr10_zscale_chain=build_hdr10_zscale_chain(config.tonemap_algorithm),
        last_command=last_command,
        turn=shown_turn,
        keyframes_low_delay=keyframes_without_pts,
        every_frame=not has_steady_frame_rate(media_info),
    )
    report_slow_path = slow_path_callback or (lambda: None)

    # Profile 5 is always decoded whole: its RPU data depends on the frames between keyframes.
    profile_5 = plan.dv5_on_gpu or plan.dv5_without_vulkan
    decode_plan = (
        _DecodePlan()
        if profile_5
        else _plan_decode(
            video_file,
            media_info,
            config,
            fps_value=fps_value,
            keyframes_without_pts=keyframes_without_pts,
            report_slow_path=report_slow_path,
        )
    )

    # The frame-cache folder of a file is always the same one, and the renaming maps frame numbers onto seconds, so a
    # run at another interval writes other names. Frames left from an earlier run would be counted as this run's and
    # make a BIF longer than the movie.
    os.makedirs(output_folder, exist_ok=True)
    clean_output_images(output_folder)

    runs = _FileRuns(
        video_file,
        output_folder,
        gpu,
        run_ffmpeg=run_ffmpeg,
        last_command=last_command,
        cancel_check=cancel_check,
        expected_frames=expected_frame_count(media_info, config.thumbnail_interval),
    )
    # The retry tiers, in order. The last one is the worker's: a GPU failure raises CodecNotSupportedError.
    run = _decode_frames(runs, decode_plan, init_vulkan=plan.dv5_on_gpu, report_slow_path=report_slow_path)
    outcome = _Outcome(run, runs.usable_frames(run))
    verdict = _FileVerdict(
        no_decoder=run.rc != 0 and video_has_no_decoder(run.stderr_lines),
        input_unreadable=video_input_unreadable(
            run.rc, run.stderr_lines, frames_written=outcome.image_count > 0 or runs.partial_discarded
        ),
    )
    for retry_libplacebo in (_retry_libplacebo_after_cuda, _retry_software_libplacebo):
        outcome = retry_libplacebo(
            runs,
            outcome,
            verdict,
            plan,
            tonemap_algorithm=config.tonemap_algorithm,
            fps_value=fps_value,
            base_scale=base_scale,
        )
    outcome, dead_end = _retry_without_tone_mapping(runs, outcome, verdict, plan)
    _hand_off_failed_gpu_run(runs, outcome)

    image_count = outcome.image_count
    if image_count > 0 and gpu is not None:
        _refuse_colorless_gpu_frames(video_file, output_folder)
    if image_count > 0:
        image_count = _name_thumbnails_by_time(output_folder, config.thumbnail_interval)
        # A short set kept from a non-zero exit was already warned about; the drift backstop would call it a bug.
        if outcome.run.rc == 0:
            warn_if_frame_count_disagrees_with_duration(
                video_file, output_folder, image_count, media_info, config, cut_short_callback
            )

    success = image_count > 0
    error_summary = ""
    if success:
        logger.info(
            "{}{}: made {} thumbnails in {}s on the {}, speed {}{}",
            server_log_prefix(getattr(config, "server_display_name", None)),
            video_file,
            image_count,
            outcome.run.seconds,
            "GPU" if gpu is not None else "CPU",
            outcome.run.speed,
            _RETRY_SUFFIXES[runs.retried][0],
        )
    else:
        error_summary = _report_failed_file(runs, outcome, verdict, plan, dead_end)
    return success, image_count, gpu is not None, outcome.run.seconds, outcome.run.speed, error_summary
