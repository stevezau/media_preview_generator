"""Make one file's preview thumbnails: FFmpeg runs, HDR handling and the retry ladder.

:func:`generate_images` is the entry point. It extracts frames with hardware decoding where it can and retries through
a 4-tier ladder (skip-frame → libplacebo (software decode, or NVIDIA after tonemap_cuda) → DV-safe filter → CPU).
:mod:`media_preview_generator.jobs.orchestrator` scans libraries and hands the files to the workers that call it.
"""

import glob
import os
import re
from collections.abc import Callable
from typing import Any

from loguru import logger

from .. import utils
from ..config import Config
from ..ffmpeg_text import extract_ffmpeg_error_summary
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
    io_error_places,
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
    detect_dolby_vision_rpu_error,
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
    is_avi_container,
    is_greyscale_h264,
    is_mpeg4_part2,
    read_media_info,
    thumbnails_lost_their_colour,
)
from .retry_cascade import (
    classify_dv_safe_retry_reason,
)


def _refuse_profile_5_on_a_mac(
    video_file: str, reason: str, worker_type: str
) -> tuple[bool, int, bool, float, str, str]:
    """Log and record why a Mac worker can't make a Profile 5 file's previews, and return the failed result."""
    logger.error("Couldn't make previews for {}: {}. The file is skipped. " + JOB_CONTINUES, video_file, reason)
    record_failure(video_file, 0, reason, worker_type=worker_type)
    return False, 0, False, 0.0, "", reason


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
    # keeps VideoToolbox frames on the GPU and probes the turn itself, below.
    shown_turn = display_turn(video_file, ffmpeg_path=config.ffmpeg_path) if gpu in ("NVIDIA", "INTEL", "AMD") else None
    fps_value = round(1 / config.thumbnail_interval, 6)

    # Filter primitives.  The final vf chain is assembled inside
    # _run_ffmpeg so it can adapt to the effective GPU on each attempt
    # (GPU→CPU retry, NVIDIA↔VAAPI overrides, etc.).
    fps_filter = build_fps_filter(fps_value)
    base_scale = "scale=w=320:h=240:force_original_aspect_ratio=decrease"

    # vf assembly classification.  Set by HDR detection below; consumed
    # by _run_ffmpeg.  Possible values:
    #   "sdr"               — fps + scale (or GPU-scale segment)
    #   "hdr10_zscale"      — HDR10 / PQ / HLG / DV P7+8: zscale tonemap chain
    #   "libplacebo_dv5"    — DV Profile 5 with libplacebo (CPU input, or
    #                         NVIDIA when FFmpeg lacks tonemap_cuda)
    #   "cuda_dv5_nvidia"   — DV Profile 5 on NVIDIA: NVDEC + tonemap_cuda
    #                         apply_dovi, frames stay on the GPU, no Vulkan
    #   "videotoolbox_dv5_apple" — DV Profile 5 on Apple: VideoToolbox +
    #                         tonemap_videotoolbox, the same way
    #   "libplacebo_vaapi"  — DV Profile 5 on AMD: VAAPI→Vulkan DMA-BUF
    #   "opencl_dv5_intel"  — DV Profile 5 on Intel: VAAPI→OpenCL tonemap
    #                         (Intel VAAPI + Vulkan libplacebo has an upstream
    #                         interop bug that returns VK_ERROR_OUT_OF_DEVICE_MEMORY
    #                         in containers on both iGPU and DG2 Arc; jellyfin-
    #                         ffmpeg's patched tonemap_opencl handles DV5 RPU
    #                         correctly and runs on the Intel media engine
    #                         entirely.  See issue #212.)
    path_kind = "sdr"
    # Pre-assembled filter chain for the libplacebo / OpenCL paths (they
    # already contain hwupload/hwmap/hwdownload and do not need GPU-scale
    # rewriting).
    libplacebo_vf: str | None = None

    # True for every DV5 GPU tone-map chain (libplacebo, OpenCL, CUDA or VideoToolbox):
    # the runs pass it as ``init_vulkan``, which also turns off keyframe skip.
    use_libplacebo = False
    # True when DV5 on NVIDIA uses tonemap_cuda (FFmpeg has it with apply_dovi).
    use_cuda_dv5_path = False
    # Whether a hardware Vulkan device exists: the libplacebo retry after a
    # failed tonemap_cuda run needs one.
    dv5_vulkan_is_hardware = False
    # True when DV5 uses AMD's VAAPI→Vulkan DMA-BUF libplacebo path.
    use_vaapi_dv5_path = False
    # True when DV5 uses Intel's VAAPI→OpenCL tonemap_opencl path (Jellyfin
    # pattern), which opens no Vulkan device.  Intel's VAAPI→Vulkan libplacebo path is broken upstream on
    # Mesa ANV — see path_kind doc above.
    use_intel_opencl_dv5_path = False
    # DV5 content + software/missing Vulkan: skip both libplacebo AND
    # the zscale fallback, because zscale on a DV5 stream produces a
    # green overlay (no HDR10 base layer to read).  The SDR path_kind
    # (fps + scale, no tonemap) is the same DV-safe chain used by the
    # downstream DV-safe retry; its thumbnails keep normal brightness but
    # get a green and purple tint.
    dv5_software_fallback = False

    # HDR10 / DV P7+8 zscale chain (sans fps and base_scale).  See
    # ffmpeg_runner._assemble_vf for how it's composed with the GPU-scale
    # segment when hardware decode is active.
    hdr10_zscale_chain = build_hdr10_zscale_chain(config.tonemap_algorithm)

    # Check if we have HDR Format. Note: Sometimes it can be returned as "None" (string) hence the check for None type
    # or "None" (String)
    if media_info.video_tracks:
        hdr_fmt = media_info.video_tracks[0].hdr_format
        transfer = media_info.video_tracks[0].transfer_characteristics
        range_kind = track_dynamic_range(media_info.video_tracks[0])
        if range_kind == "dv_profile5":
            # Dolby Vision Profile 5 (no HDR10 base layer).
            # Only an RPU-aware tone mapper can handle these — there
            # is no backward-compat HDR10 stream for zscale/tonemap
            # to read.  libplacebo's apply_dolbyvision (enabled by
            # default) applies DV RPU reshaping, outputs BT.2020+PQ,
            # then tonemapping converts to SDR; jellyfin-ffmpeg's
            # tonemap_opencl (Intel) and tonemap_cuda apply_dovi
            # (NVIDIA) read the RPU themselves.
            #
            # Constraints for correct output:
            #  - No expensive pixel-touching filters before hwupload.
            #    The fps dropper IS OK (timestamp-only, preserves RPU
            #    side-data) and is required on NVIDIA Turing — placing
            #    fps inside libplacebo makes FFmpeg hwupload every
            #    decoded frame (24 fps × 4K p010) before libplacebo
            #    drops them, which exhausts the Vulkan allocator with
            #    VK_ERROR_OUT_OF_DEVICE_MEMORY.  Every DV5 path
            #    (Intel OpenCL, AMD VAAPI→Vulkan, NVIDIA CUDA,
            #    NVIDIA/software libplacebo) puts the fps filter first.
            #  - No forced colorspace (apply_dolbyvision sets it)
            #  - No -skip_frame (RPU has inter-frame dependencies)
            #  - HW decode: NVDEC, VAAPI (Intel, AMD) and VideoToolbox are
            #    used; QSV stays on software decode.  See
            #    the vendor gate below and _run_ffmpeg in ffmpeg_runner.
            #  - libplacebo's Vulkan MUST be hardware: on a software
            #    rasterizer (llvmpipe/lavapipe) it produces a green
            #    overlay on DV5 output.  Probe the Vulkan state
            #    first and drop to the DV-safe filter when software,
            #    unless the path opens no Vulkan device: NVIDIA's
            #    tonemap_cuda (Docker Desktop's WSL2 has only Mesa Dozen,
            #    whose hwupload can't take p010 frames), Intel's OpenCL
            #    and Apple's VideoToolbox.
            #  - Apple uses tonemap_videotoolbox only: the jellyfin-ffmpeg
            #    install-worker.sh brings has no libplacebo, so an FFmpeg
            #    without the filter fails the file and says how to fix it.
            from ..gpu.ffmpeg_capabilities import dv5_uses_cuda, ffmpeg_has_tonemap_videotoolbox_dovi
            from ..gpu.vulkan_probe import dv5_no_vulkan_fix, dv5_uses_intel_opencl, get_vulkan_device_info

            if gpu is None and utils.is_macos():
                return _refuse_profile_5_on_a_mac(
                    video_file,
                    "Dolby Vision Profile 5 on a Mac is tone-mapped on the GPU with VideoToolbox, which the CPU can't "
                    "do. Add this node's GPU to a worker group in Settings → Workers",
                    "CPU",
                )
            if gpu == "APPLE" and not ffmpeg_has_tonemap_videotoolbox_dovi():
                return _refuse_profile_5_on_a_mac(
                    video_file,
                    f"Dolby Vision Profile 5 on a Mac needs FFmpeg's tonemap_videotoolbox filter, which this FFmpeg "
                    f"({config.ffmpeg_path}) doesn't have or couldn't be checked for. Download install-worker.sh and "
                    "its files again, then run install-worker.sh --version X.Y.Z to replace FFmpeg",
                    "GPU",
                )
            use_videotoolbox_dv5_path = gpu == "APPLE"
            vk_device = None
            if not use_videotoolbox_dv5_path:
                vulkan_info = get_vulkan_device_info()
                vk_device = vulkan_info.device
                dv5_vulkan_is_hardware = not vulkan_info.is_software and vk_device is not None
            use_cuda_dv5_path = dv5_uses_cuda(gpu)
            use_intel_opencl_dv5_path = dv5_uses_intel_opencl(gpu, gpu_device_path)
            needs_vulkan = not (use_cuda_dv5_path or use_videotoolbox_dv5_path or use_intel_opencl_dv5_path)
            if needs_vulkan and not dv5_vulkan_is_hardware:
                # A node has no dashboard: the fix is for its own container, so it is said here.
                how_to_fix = (
                    (dv5_no_vulkan_fix() or "The dashboard's Nodes page says why this node's GPU can't use Vulkan.")
                    if is_node_mode()
                    else "See Notifications (the bell) for steps to enable Vulkan."
                )
                if vulkan_info.failure:
                    how_to_fix = (
                        f"The Vulkan check didn't finish: FFmpeg {vulkan_info.failure}. This app tries again by "
                        "itself. Regenerate this file's preview once the check finds the GPU."
                    )
                logger.warning(
                    "{} is Dolby Vision profile 5 (HDR format: {}, transfer: {}), which needs a GPU with working Vulkan. "
                    "No working Vulkan device was found (detected device: {!r}), so its thumbnails will "
                    "come out green and purple. It is still processed. {}",
                    video_file,
                    hdr_fmt,
                    transfer,
                    vk_device,
                    how_to_fix,
                )
                dv5_software_fallback = True
            else:
                use_libplacebo = True
                # Pick the DV5 filter chain based on GPU vendor.
                #
                # Intel (iGPU + Arc DG2): use VAAPI decode + OpenCL tonemap.
                #   Intel's VAAPI→Vulkan DMA-BUF interop path is broken
                #   upstream (libplacebo's vkCreateImage returns
                #   VK_ERROR_OUT_OF_DEVICE_MEMORY on Mesa ANV for the
                #   format+modifier combinations used for DV5 hwmap —
                #   reproduces on an Intel iGPU in-container and on
                #   the reporter's Arc A380).  Jellyfin-ffmpeg's
                #   patched tonemap_opencl reads DV RPU side-data and
                #   produces correct colours — benchmarked 17x/0 CPU
                #   on that iGPU.  See issue #212.
                #
                # AMD Radeon: use VAAPI→Vulkan DMA-BUF libplacebo.
                #   Jellyfin ships this pattern in production for
                #   discrete AMD cards; untested locally but FFmpeg
                #   flags are vendor-agnostic.
                #
                # NVIDIA with tonemap_cuda apply_dovi in FFmpeg: CUDA
                #   decode with frames kept on the GPU (set in
                #   _run_ffmpeg) + tonemap_cuda, no Vulkan.  A failed
                #   run retries on libplacebo below when Vulkan is
                #   hardware.
                #
                # NVIDIA without it: CUDA decode (set in _run_ffmpeg)
                #   + Vulkan libplacebo via hwupload of CPU frames.
                #
                # Apple: VideoToolbox decode + tonemap_videotoolbox, frames
                #   stay on the GPU until hwdownload, no Vulkan.
                #
                # Other / no device path: software decode + libplacebo
                #   via plain vulkan=vk + hwupload.
                # Filter-chain assembly for each vendor's DV5 path lives
                # in :func:`filter_chain.build_dv5_vf`.  The reasoning
                # about fps-first placement, contrast/saturation, and
                # per-vendor hwmap/hwupload choices is documented there.
                if use_cuda_dv5_path:
                    path_kind = DV5_PATH_NVIDIA_CUDA
                elif use_videotoolbox_dv5_path:
                    path_kind = DV5_PATH_APPLE_VIDEOTOOLBOX
                elif use_intel_opencl_dv5_path:
                    path_kind = DV5_PATH_INTEL_OPENCL
                else:
                    use_vaapi_dv5_path = bool(
                        gpu is not None
                        and gpu != "NVIDIA"
                        and gpu_device_path is not None
                        and gpu_device_path.startswith("/dev/dri/")
                    )
                    path_kind = DV5_PATH_VAAPI_VULKAN if use_vaapi_dv5_path else DV5_PATH_LIBPLACEBO
                logger.info(
                    "Dolby Vision profile 5 detected for {} (HDR format: {}, transfer: {}). Using {} tone mapping.",
                    video_file,
                    hdr_fmt,
                    transfer,
                    {
                        DV5_PATH_NVIDIA_CUDA: "CUDA",
                        DV5_PATH_INTEL_OPENCL: "OpenCL",
                        DV5_PATH_APPLE_VIDEOTOOLBOX: "VideoToolbox",
                    }.get(path_kind, "libplacebo"),
                )
                # The VAAPI, CUDA and VideoToolbox paths' frames stay on the GPU until their download, which FFmpeg
                # doesn't turn upright; the libplacebo path uploads frames FFmpeg has already turned. Apple's other
                # paths decode to memory, so only this one probes the turn.
                if use_videotoolbox_dv5_path:
                    turn = display_turn(video_file, ffmpeg_path=config.ffmpeg_path)
                else:
                    turn = shown_turn if path_kind != DV5_PATH_LIBPLACEBO else None
                libplacebo_vf = build_dv5_vf(
                    path_kind=path_kind,
                    tonemap_algorithm=config.tonemap_algorithm,
                    fps_value=fps_value,
                    base_scale=f"{turn},{base_scale}" if turn else base_scale,
                )
        elif range_kind == "hdr":
            if is_dolby_vision(hdr_fmt):
                # Dolby Vision Profile 7/8/10 with an HDR10 or HLG
                # backward-compat base layer.  FFmpeg reads the base layer
                # by default, so the standard zscale/tonemap chain works
                # correctly.  This avoids all libplacebo/RPU complexity.
                logger.info(
                    "Dolby Vision with an HDR10/HLG base layer detected for {} (HDR format: {}, transfer: {}). "
                    "Tone mapping the base layer.",
                    video_file,
                    hdr_fmt,
                    transfer,
                )
            elif hdr_fmt in (None, "None"):
                # PQ or HLG with no HDR metadata, so MediaInfo leaves
                # HDR_Format empty.  Without tone mapping the thumbnails come
                # out washed out.  The tonemap filter falls back to a default
                # peak when there is no mastering-display / MaxCLL data.
                logger.info(
                    "HDR transfer detected for {} without HDR metadata; using zscale tone mapping (transfer={!r})",
                    video_file,
                    transfer,
                )
            # HDR10, HLG or DV with an HDR10/HLG base layer.  zscale
            # tonemap chain.  npl=100 (SDR reference white) is the
            # standard value for PQ-to-linear conversion.  Using
            # MaxCLL here would normalise all luminance to the
            # content peak, making typical scene content
            # (50-200 nits) map to tiny linear values that barely
            # get tone mapped → dark output.
            path_kind = "hdr10_zscale"
        elif is_dolby_vision(hdr_fmt):
            # A Dolby Vision record on a video that declares an SDR curve: the picture is ordinary SDR, so
            # the normal SDR chain (path_kind "sdr") gives correct colours and tone mapping would ruin them.
            logger.info(
                "{} has a Dolby Vision tag, but its video declares {}, which is SDR. "
                "It is processed as SDR without tone mapping.",
                video_file,
                transfer,
            )

    # The factory captures the per-file state and returns the callable the retry cascade below runs.
    from .ffmpeg_runner import create_ffmpeg_runner

    # AVI keyframes of MPEG-4 Part 2 have no PTS. The probe then reads their DTS, which is their display time, and
    # the keyframe pass needs low_delay for FFmpeg to give them that time too. Matroska and MP4 keep a real PTS, so
    # neither is needed there. The container is known before FFmpeg runs, unlike whether the probe fell back.
    keyframes_without_pts = is_mpeg4_part2(media_info) and is_avi_container(media_info)
    last_command: list[str] = []
    run_ffmpeg_once = create_ffmpeg_runner(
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
        last_command=last_command,
        turn=shown_turn,
        keyframes_low_delay=keyframes_without_pts,
    )

    def _run_ffmpeg(*args: Any, **kwargs: Any) -> tuple[int, float, str, list[str]]:
        """One FFmpeg run, on any tier. A run the folder refused to write ends the file at once, frames deleted.

        Whatever it wrote stops wherever the folder filled up, its last frame cut short. Another tier or the CPU
        writes to the same folder, and a short preview would be marked fresh, so later scans would skip it.

        Raises:
            WorkingFolderError: The folder is full, over its quota, read-only, or not writable by this user.
        """
        rc, seconds, speed, run_stderr = run_ffmpeg_once(*args, **kwargs)
        refused = folder_write_errno(rc, run_stderr, output_folder)
        if refused is not None:
            clean_output_images(output_folder)
            raise WorkingFolderError(refused, FOLDER_WRITE_TEXT[refused][0], output_folder)
        return rc, seconds, speed, run_stderr

    def _report_slow_path() -> None:
        if slow_path_callback is not None:
            slow_path_callback()

    # DV Profile 5 paths cannot use -skip_frame (RPU side-data has
    # inter-frame dependencies). Everything else attempts skip_frame
    # first and falls back via the retry below if the decoder rejects it.
    use_skip_initial = not (use_libplacebo or dv5_software_fallback)

    # Issue #238 — pre-flight keyframe probe.
    #
    # ``-skip_frame:v nokey`` tells the decoder to drop every non-keyframe
    # packet, so the fps filter only sees frames at keyframe positions.
    # When the gap between consecutive keyframes is larger than the user's
    # thumbnail interval, the fps filter has no fresh input frame for some
    # output slots and emits the previous keyframe again — producing runs
    # of byte-identical thumbnails (the BIF then claims interval=2 s but
    # the content only changes every 4–10 s).
    #
    # The probe samples keyframe spacing at windows spread across the runtime
    # (discussion #283: a scan of the whole file costs a full
    # extra read of every file and timed out on large ones).  When the max
    # gap exceeds the interval (plus a small tolerance, see below) we disable
    # the fast path up front, and log a user-friendly INFO line explaining
    # what happened in plain language (no jargon, no FFmpeg flags).
    #
    # Sampling trades a little coverage for a lot of I/O: a sparse stretch
    # between two windows can slip through.  That residual lands in the
    # post-extract duplicate check below, which re-runs the file without
    # ``-skip_frame`` — so a miss costs one wasted fast pass, never a wrong BIF.
    #
    # Issue #256 — the comparison is not a strict ``> interval``. Keyframe
    # spacing is rarely an exact multiple of the interval, so a file with
    # 10.4 s keyframes at a 10 s interval would otherwise slow-decode in full
    # to avoid ~4% duplicate frames. We allow the gap to run up to
    # ``interval / (1 - KEYFRAME_DUPLICATE_TOLERANCE)`` — the point at which
    # the duplicate fraction ``(1 - interval / gap)`` reaches the tolerance —
    # matching the post-extract duplicate check's threshold.
    if use_skip_initial:
        # No upfront cancel-check before the probe: ffprobe has its own
        # 120-second timeout and the existing cancel-checks inside the
        # FFmpeg invocations downstream already cover "user cancelled
        # mid-job".  Adding one here would bypass the FFmpeg-terminate
        # path that callers (and tests) rely on.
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
                "Decoding every frame instead of reusing snapshot frames (slower).",
                os.path.basename(video_file),
            )
            use_skip_initial = False
        elif max_gap > gap_limit:
            logger.info(
                "Slow path for '{}': this video stores a fresh snapshot frame every ~{:.1f}s, "
                "while thumbnails are set to every {}s. Decoding every frame so each thumbnail is "
                "unique (slower).",
                os.path.basename(video_file),
                max_gap,
                interval,
            )
            use_skip_initial = False
            _report_slow_path()
        else:
            logger.debug(
                "keyframe-probe: file='{}' max_gap={:.2f}s interval={}s gap_limit={:.2f}s → keep -skip_frame nokey",
                video_file,
                max_gap,
                interval,
                gap_limit,
            )

    # Ensure output folder exists and holds no frames from an earlier run.
    #
    # The frame-cache slot for a file is deterministic (``frames-<hash>``), so
    # a re-extraction lands in the same directory.  The rename below maps
    # FFmpeg's ``img-%06d.jpg`` onto ``{frame_no * interval}.jpg``, so a run at
    # a *different* thumbnail interval writes a different set of filenames
    # (2 s → 0, 2, 4 …; 5 s → 0, 5, 10 …).  Only the colliding names would be
    # overwritten — the rest would survive and be counted as if this run had
    # produced them, yielding a BIF longer than the movie and a Plex scrubber
    # that drifts (a 1 h 55 m film re-generated 2 s → 5 s left 4141 frames
    # instead of 1381, a 5 h 45 m BIF).
    os.makedirs(output_folder, exist_ok=True)
    clean_output_images(output_folder)

    # Set once a run's frames were discarded, or a run was interrupted (stopped from outside: a SIGTERM, SIGINT, SIGHUP
    # or SIGKILL, FFmpeg's 255, the stall watchdog, or an I/O error with no GPU error; see ``was_interrupted``)
    # whatever it wrote. The libplacebo tiers (NVIDIA's after tonemap_cuda, and software decode) and the DV-safe tier
    # are for runs that ended on the file having written nothing (a filter chain the GPU or file can't take, or a
    # crash), so they're skipped: a DV-safe rerun would turn a stalled disk into a full-length wrong-colour preview. A
    # GPU run goes to the CPU fallback instead; a CPU run fails and is retried later.
    partial_discarded = False
    expected_frames = expected_frame_count(media_info, config.thumbnail_interval)

    def _count_usable_frames(rc: int, run_stderr: list[str]) -> int:
        """Frames the last FFmpeg run wrote that may be published; a discarded set is deleted and counts as none.

        An interrupted run (``was_interrupted``) stopped wherever that landed, so its frames are discarded on every
        tier: published, they'd be a preview that ends early which ``.meta`` then marks fresh. A run that ended on the
        file (a non-zero exit of its own, a crash, or exit 251 from a GPU error) is kept once it wrote
        ``PUBLISH_MIN_FRAME_RATIO`` of the expected frames. Short of that a GPU run's frames are discarded, since the
        CPU still gets a turn, and a CPU run's are kept: a truncated or damaged file fails (or crashes) the same way on
        every scan, and a short preview beats decoding it again each time. With no known runtime a run can't show it
        came close, so it counts as short.

        Args:
            rc: Exit code of the run that wrote the frames.
            run_stderr: That run's stderr.

        Returns:
            How many frames to publish.
        """
        nonlocal partial_discarded
        count = len(glob.glob(os.path.join(glob.escape(output_folder), "img*.jpg")))
        interrupted = was_interrupted(rc, run_stderr)
        if interrupted:
            partial_discarded = True  # stopped wherever it was: no filter-chain tier helps, frames or not
        if rc == 0 or count == 0:
            return count
        share = f", {count / expected_frames:.0%} of the {expected_frames:.0f} expected," if expected_frames else ""
        if interrupted:
            logger.warning(
                "FFmpeg {} (exit code {}) after writing {} thumbnails for {}, discarding them rather than "
                "publishing a preview that ends where it stopped.",
                "hit an I/O error" if rc == FFMPEG_IO_ERROR_EXIT else "was stopped",
                rc,
                count,
                video_file,
            )
        elif expected_frames and count / expected_frames >= PUBLISH_MIN_FRAME_RATIO:
            logger.warning(
                "FFmpeg exited with code {} after writing {} thumbnails{} for {}, publishing them. Some decoders "
                "report an error right at the end of a file. If this preview stops early, try playing the file.",
                rc,
                count,
                share,
                video_file,
            )
            return count
        elif gpu is None:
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
        clean_output_images(output_folder)
        partial_discarded = True
        return 0

    # First attempt
    rc, seconds, speed, stderr_lines = _run_ffmpeg(use_skip_initial, init_vulkan=use_libplacebo)
    stderr_lines_all: list[str] = list(stderr_lines) if stderr_lines else []

    # Retry once without skip_frame only if FFmpeg returned non-zero and we tried with skip
    # (If we didn't use skip initially, retrying without skip would just repeat the same command)
    did_retry = False
    retry_rc = rc
    retry_stderr_lines = stderr_lines

    # Not after the decoder said it can't decode the file (on this GPU, or at all), nor after the GPU turned out to have
    # no decoder for it: full-frame decode asks the same one.
    cant_decode = (
        GPU_CANT_DECODE_LINE in stderr_lines
        or video_has_no_decoder(stderr_lines)
        or video_input_unreadable(rc, stderr_lines, frames_written=False)
        or gpu_lacks_the_decoder(rc, stderr_lines, hwaccel_in(last_command), stderr_lines)
    )
    # Nor after the stall watchdog: the mount is stuck and a rerun would wait out another full timeout.
    stalled = STALL_WATCHDOG_LINE in stderr_lines
    if rc != 0 and use_skip_initial and not cant_decode and not stalled and not is_shutting_down():
        if cancel_check and cancel_check():
            raise CancellationError(f"Processing cancelled for {video_file}")
        did_retry = True
        logger.warning(
            "The fast keyframe-only decode of {} stopped with exit code {} after {} thumbnail(s). Retrying with a "
            "full decode (slower). This is automatic. No action needed.",
            video_file,
            rc,
            len(glob.glob(os.path.join(glob.escape(output_folder), "img*.jpg"))),
        )
        # Clean up any partial files from first attempt (no need to rename if we're retrying)
        clean_output_images(output_folder)
        retry_rc, seconds, speed, retry_stderr_lines = _run_ffmpeg(use_skip=False, init_vulkan=use_libplacebo)
        # Update rc and stderr_lines to retry results for codec error detection
        rc = retry_rc
        stderr_lines = retry_stderr_lines
        if retry_stderr_lines:
            stderr_lines_all.extend(retry_stderr_lines)

    # Issue #238 — post-extract validation (belt-and-braces with the
    # pre-flight probe above).  When the fast path produced output that
    # looks healthy at the rc level but is full of duplicate thumbnails
    # — which happens on the rare file whose keyframe spacing the probe
    # cleared but whose mid-file GOP is actually too sparse — re-run
    # without ``-skip_frame nokey``.  The check itself is cheap
    # (~150 ms hashing 7K JPGs on warm cache) so it runs unconditionally
    # whenever we just took the fast path.
    #
    # Issue #445 — and when it wrote far fewer thumbnails than the runtime asks for. An H.264 encode with intra refresh
    # (or any stream whose flagged keyframes are P-frames carrying a recovery point) passes the probe, yet a
    # keyframe-only decode can't rebuild those frames, so the fast pass exits 0 with one thumbnail for a whole film.
    if rc == 0 and use_skip_initial and not did_retry:
        written = len(glob.glob(os.path.join(glob.escape(output_folder), "img*.jpg")))
        came_up_short = fast_pass_came_up_short(written, expected_frames)
        if came_up_short or has_duplicate_thumbnails(output_folder):
            if cancel_check and cancel_check():
                raise CancellationError(f"Processing cancelled for {video_file}")
            did_retry = True
            if came_up_short:
                logger.warning(
                    "Re-running '{}' with a full decode: the quick pass made only {} thumbnail(s){}.",
                    os.path.basename(video_file),
                    written,
                    f" of the ~{expected_frames:.0f} this video needs" if expected_frames else "",
                )
            else:
                logger.warning(
                    "Re-running '{}' without snapshot reuse: the first pass produced duplicate "
                    "thumbnails even though the upfront check looked safe. This file has unusual "
                    "snapshot spacing, so it is decoded in full.",
                    os.path.basename(video_file),
                )
                # Only here: the job's slow-path note says a longer interval helps, which no interval does for a
                # file whose snapshot frames can't be decoded alone.
                _report_slow_path()
            clean_output_images(output_folder)
            retry_rc, seconds, speed, retry_stderr_lines = _run_ffmpeg(use_skip=False, init_vulkan=use_libplacebo)
            rc = retry_rc
            stderr_lines = retry_stderr_lines
            if retry_stderr_lines:
                stderr_lines_all.extend(retry_stderr_lines)

    # A discarded partial run counts as no frames (see _count_usable_frames).
    image_count = _count_usable_frames(rc, stderr_lines)
    # No other filter chain or device decodes a video FFmpeg has no decoder for: the first run that says so is the last.
    no_decoder = rc != 0 and video_has_no_decoder(stderr_lines)
    # Likewise a file FFmpeg couldn't open or parse: another device reads the same bytes.
    input_unreadable = video_input_unreadable(rc, stderr_lines, frames_written=image_count > 0 or partial_discarded)

    # NVIDIA's tonemap_cuda DV5 run failed: retry with the NVIDIA libplacebo
    # chain (CUDA decode to system memory + hwupload to Vulkan), the path
    # NVIDIA takes when FFmpeg lacks tonemap_cuda.  Needs a hardware Vulkan
    # device; without one the DV-safe retry below takes the file.
    did_cuda_libplacebo_retry = False
    # Like the tiers below, only for a run that wrote nothing: a stalled or stopped run (partial_discarded) points at
    # the disk or a signal, which another filter chain doesn't fix and would wait out again.
    if (
        rc != 0
        and image_count == 0
        and not partial_discarded
        and not no_decoder
        and not input_unreadable
        and use_cuda_dv5_path
        and dv5_vulkan_is_hardware
        and not is_shutting_down()
    ):
        if cancel_check and cancel_check():
            raise CancellationError(f"Processing cancelled for {video_file}")
        did_cuda_libplacebo_retry = True
        logger.warning(
            "CUDA tone mapping failed for Dolby Vision file {} (exit code {}). Retrying with libplacebo tone mapping "
            "on Vulkan, which is slower. If this happens for every Dolby Vision file, check the NVIDIA driver.",
            video_file,
            rc,
        )
        stderr_excerpt = "\n".join(stderr_lines_all[-5:]) if stderr_lines_all else "No stderr output"
        logger.debug("FFmpeg stderr excerpt (last 5 lines): {}", stderr_excerpt)
        clean_output_images(output_folder)
        # FFmpeg turns these frames itself before hwupload, so no turn filters.
        nvidia_libplacebo_vf = build_dv5_vf(
            path_kind=DV5_PATH_LIBPLACEBO,
            tonemap_algorithm=config.tonemap_algorithm,
            fps_value=fps_value,
            base_scale=base_scale,
        )
        rc, seconds, speed, stderr_lines = _run_ffmpeg(
            use_skip=False,
            init_vulkan=True,
            vf_override=nvidia_libplacebo_vf,
            path_kind_override=DV5_PATH_LIBPLACEBO,
        )
        if stderr_lines:
            stderr_lines_all.extend(stderr_lines)
        image_count = _count_usable_frames(rc, stderr_lines)

    # The Intel OpenCL or AMD VAAPI→Vulkan run failed: retry with software decode + libplacebo, which tone-maps
    # Dolby Vision correctly at CPU decode speed, where the DV-safe chain below gives a green and purple tint. Under the
    # NVIDIA Container Runtime an Intel GPU can be invisible to OpenCL ("No matching devices found"): NEO enumerates
    # GPUs through /dev/dri/by-path/, which that runtime fills for NVIDIA cards only.
    did_sw_libplacebo_retry = False
    if (
        rc != 0
        and image_count == 0
        and not partial_discarded
        and not no_decoder
        and not input_unreadable
        and (use_vaapi_dv5_path or use_intel_opencl_dv5_path)
        and dv5_vulkan_is_hardware
        and not is_shutting_down()
    ):
        if cancel_check and cancel_check():
            raise CancellationError(f"Processing cancelled for {video_file}")
        did_sw_libplacebo_retry = True
        cause = extract_ffmpeg_error_summary(stderr_lines) or f"exit code {rc}"
        if any("No matching devices found" in line for line in stderr_lines):
            cause += " (OpenCL found no GPU, usually a conflict between the container runtime and the GPU driver)"
        logger.warning(
            "Dolby Vision tone mapping on the GPU ({}) failed for {}: {}. Using the CPU with software tone mapping, "
            "which is slower. If this happens for every Dolby Vision file, check the GPU drivers.",
            "OpenCL" if use_intel_opencl_dv5_path else "VAAPI and Vulkan",
            video_file,
            cause,
        )
        stderr_excerpt = "\n".join(stderr_lines_all[-5:]) if stderr_lines_all else "No stderr output"
        logger.debug("FFmpeg stderr excerpt (last 5 lines): {}", stderr_excerpt)
        clean_output_images(output_folder)
        # Same filter shape as the NVIDIA libplacebo / software DV5 path; run
        # here without hardware decode so it works on any host with a
        # hardware Vulkan device.
        sw_libplacebo_vf = build_dv5_vf(
            path_kind=DV5_PATH_LIBPLACEBO,
            tonemap_algorithm=config.tonemap_algorithm,
            fps_value=fps_value,
            base_scale=base_scale,
        )
        rc, seconds, speed, stderr_lines = _run_ffmpeg(
            use_skip=False,
            init_vulkan=True,
            dv5_software_decode=True,
            vf_override=sw_libplacebo_vf,
        )
        if stderr_lines:
            stderr_lines_all.extend(stderr_lines)
        image_count = _count_usable_frames(rc, stderr_lines)

    did_dv_safe_retry = False
    # What the CPU's last tier failed on, for the one line that reports a failed file.
    failed_tier_reason = None
    failed_on_disk = None

    # Dolby Vision / HDR colorspace errors can abort FFmpeg when the
    # zscale/tonemap or libplacebo filter chain encounters unsupported
    # transfer characteristics or RPU parsing failures.
    # On both CPU and GPU, retry once with a DV-safe filter chain that
    # avoids zscale/tonemap/libplacebo entirely.
    retryable = rc != 0 and image_count == 0 and not partial_discarded and not no_decoder and not input_unreadable
    if retryable and not is_shutting_down():
        if cancel_check and cancel_check():
            raise CancellationError(f"Processing cancelled for {video_file}")
        diag_label = classify_dv_safe_retry_reason(
            stderr_lines_all,
            use_libplacebo=use_libplacebo,
            tone_mapper=(
                "CUDA"
                if use_cuda_dv5_path and not did_cuda_libplacebo_retry
                else "VideoToolbox"
                if path_kind == DV5_PATH_APPLE_VIDEOTOOLBOX
                else "OpenCL"
                if use_intel_opencl_dv5_path and not did_sw_libplacebo_retry
                else "libplacebo"
            ),
        )
        if diag_label is not None:
            did_dv_safe_retry = True
            stderr_excerpt_source = stderr_lines_all if stderr_lines_all else stderr_lines
            stderr_excerpt = (
                "\n".join(stderr_excerpt_source[-5:]) if len(stderr_excerpt_source) > 0 else "No stderr output"
            )
            logger.warning(
                "{} for {}. Retrying with simpler filters that skip tone mapping. "
                "This is automatic. No action needed. Thumbnails may come out with the wrong colors.",
                diag_label,
                video_file,
            )
            logger.debug("FFmpeg stderr excerpt (last 5 lines): {}", stderr_excerpt)

            # Clean up any partial files before retrying
            clean_output_images(output_folder)

            # DV-safe filter: avoid zscale/tonemap; mirror the known-working
            # workaround in issue #130.  path_kind_override="sdr" lets
            # _assemble_vf build the vendor-correct SDR chain — including
            # scale_cuda / scale_vaapi + hwdownload when GPU decode is
            # still active — so the retry doesn't choke on -hwaccel_output_format
            # surfaces feeding a CPU-only scale filter.
            rc, seconds, speed, stderr_lines = _run_ffmpeg(use_skip=False, path_kind_override="sdr")
            if stderr_lines:
                stderr_lines_all.extend(stderr_lines)
            image_count = _count_usable_frames(rc, stderr_lines)

            if rc != 0 and image_count == 0:
                cut_off = gpu_hand_off(
                    rc, stderr_lines, stderr_lines_all, stopped_part_way=False, hwaccel=hwaccel_in(last_command)
                )
                disk = cut_off if cut_off and cut_off[0] in (FALLBACK_STALL, FALLBACK_IO_ERROR) else None
                if gpu is not None:
                    # Still failing on GPU even with DV-safe filter -> another GPU or the CPU takes it.
                    clean_output_images(output_folder)
                    if disk is not None:
                        raise CodecNotSupportedError(
                            f"GPU processing failed ({disk[1]}) for {video_file} (exit code {rc})", kind=disk[0]
                        )
                    lacks_format = gpu_lacks_the_format(stderr_lines, stderr_lines_all)
                    if cut_off and cut_off[0] == FALLBACK_CODEC and lacks_format:
                        raise CodecNotSupportedError(
                            f"GPU processing failed ({GPU_LACKS_FORMAT} this video's format) for {video_file} "
                            f"(exit code {rc})",
                            kind=FALLBACK_CODEC,
                        )
                    # With no other cause named, the simpler chain failed on the GPU too: its decoder or filters.
                    raise CodecNotSupportedError(
                        f"{diag_label} in GPU context for {video_file}",
                        kind=cut_off[0] if cut_off else FALLBACK_HWACCEL,
                    )
                else:
                    # Already on CPU: nothing further to try. The closing line below says so.
                    failed_on_disk = disk
                    failed_tier_reason = diag_label

    # Check for codec errors or crash signals after every prior retry tier
    # has had a chance: skip-frame retry, libplacebo retry (NVIDIA's after
    # tonemap_cuda, or software decode), and DV-safe fps+scale retry. If this is still a GPU context, raise
    # CodecNotSupportedError so the worker hands the file to another GPU or retries it on the CPU itself
    # (jobs/worker.py), unless that would fail the same way.

    if rc != 0 and image_count == 0 and gpu is not None:
        if cancel_check and cancel_check():
            raise CancellationError(f"Processing cancelled for {video_file}")
        hand_off = gpu_hand_off(
            rc, stderr_lines, stderr_lines_all, stopped_part_way=partial_discarded, hwaccel=hwaccel_in(last_command)
        )
        if (
            hand_off is None
            and not is_shutting_down()
            and not fails_on_every_device(rc, stderr_lines, stopped_part_way=partial_discarded)
        ):
            hand_off = FALLBACK_HWACCEL, "FFmpeg failed without writing a thumbnail"
        if hand_off is not None:
            fallback_kind, fallback_reason = hand_off
            if fallback_kind == FALLBACK_CODEC and gpu_lacks_the_format(stderr_lines, stderr_lines_all):
                fallback_reason = f"{GPU_LACKS_FORMAT} this video's format"
            # Log relevant stderr excerpt for debugging
            stderr_excerpt = "\n".join(stderr_lines[-5:]) if len(stderr_lines) > 0 else "No stderr output"
            logger.warning(
                "GPU processing failed for {} (reason: {}, exit code {}). Another GPU or the CPU takes it. {}",
                video_file,
                fallback_reason,
                rc,
                gpu_fallback_advice(fallback_kind),
            )
            logger.debug("FFmpeg stderr excerpt (last 5 lines): {}", stderr_excerpt)
            # Clean up any partial files from GPU attempts
            clean_output_images(output_folder)
            # The worker catches this and reruns the file with gpu=None.
            raise CodecNotSupportedError(
                f"GPU processing failed ({fallback_reason}) for {video_file} (exit code {rc})", kind=fallback_kind
            )

    if image_count > 0 and gpu is not None and thumbnails_lost_their_colour(output_folder):
        logger.info(
            "The GPU decoded {} without its colors (every thumbnail came out green), so its decoder can't handle this "
            "video; another GPU or the CPU makes its thumbnails instead.",
            video_file,
        )
        clean_output_images(output_folder)
        raise CodecNotSupportedError(
            f"GPU processing failed ({GPU_LOST_COLORS}) for {video_file}",
            kind=FALLBACK_CODEC,
        )

    # Rename images only after all retries and error checks are complete
    if image_count > 0:
        for image in glob.glob(os.path.join(glob.escape(output_folder), "img*.jpg")):
            match = re.search(r"(\d+)", os.path.basename(image))
            if match is None:
                # Foreign / out-of-band file in the output dir — skip rather
                # than crash the whole frame-renaming loop.
                logger.debug("Skipping rename for non-numeric image filename: {}", image)
                continue
            frame_no = int(match.group(1)) - 1
            frame_second = frame_no * config.thumbnail_interval
            os.rename(image, os.path.join(output_folder, f"{frame_second:010d}.jpg"))
        image_count = len(glob.glob(os.path.join(glob.escape(output_folder), "*.jpg")))
        # A short set kept from a non-zero exit was already warned about; the drift backstop would call it a bug.
        if rc == 0:
            warn_if_frame_count_disagrees_with_duration(
                video_file, output_folder, image_count, media_info, config, cut_short_callback
            )

    hw = gpu is not None
    success = image_count > 0
    error_summary = ""

    if success:
        if did_dv_safe_retry:
            fallback_suffix = " (DV-safe retry)"
        elif did_sw_libplacebo_retry:
            fallback_suffix = " (sw libplacebo retry)"
        elif did_cuda_libplacebo_retry:
            fallback_suffix = " (libplacebo retry)"
        else:
            fallback_suffix = " (retry no-skip)" if did_retry else ""
        logger.info(
            "{}{}: made {} thumbnails in {}s on the {}, speed {}{}",
            server_log_prefix(getattr(config, "server_display_name", None)),
            video_file,
            image_count,
            seconds,
            "GPU" if hw else "CPU",
            speed,
            fallback_suffix,
        )
    else:
        if did_dv_safe_retry:
            fallback_suffix = " after DV-safe retry"
        elif did_sw_libplacebo_retry:
            fallback_suffix = " after sw libplacebo retry"
        elif did_cuda_libplacebo_retry:
            fallback_suffix = " after libplacebo retry"
        else:
            fallback_suffix = " after retry" if did_retry else ""
        # The FFmpeg run already logged the one line for a video no device can decode; any other file gets its one here.
        error_summary = NO_DECODER_SUMMARY if no_decoder else extract_ffmpeg_error_summary(stderr_lines_all)
        # A file that went away under FFmpeg isn't a failed file: the caller ends it as replaced or not found. A node
        # can't tell (its disk may differ from the app's), so it reports the failure and the app decides.
        source_gone = (
            input_unreadable
            and not is_node_mode()
            and not os.path.isfile(video_file)
            and any("No such file or directory" in line for line in stderr_lines)
        )
        if not source_gone:
            worker_ctx = "GPU" if gpu is not None else "CPU"
            reason = (
                f"FFmpeg exit {rc} ({diagnose_ffmpeg_exit_code(rc, stderr_lines, output_folder)}){fallback_suffix}"
                if rc != 0
                else f"0 images{fallback_suffix}"
            )
            if error_summary:
                reason = f"{reason}: {error_summary}"
            if not no_decoder:
                if failed_on_disk is not None:
                    # The simpler chain's run was stopped by the disk, not the file.
                    places = (
                        io_error_places()
                        if failed_on_disk[0] == FALLBACK_IO_ERROR
                        else "the disk or network share it is on"
                    )
                    advice = (
                        f"The last run was stopped by the disk ({failed_on_disk[1]}). If this keeps happening, check "
                        f"{places}. The file is tried again in a later job."
                    )
                else:
                    advice = (
                        "The file may be damaged or use a codec this FFmpeg can't read. Try playing it in a media "
                        f"player (if it plays, FFmpeg may need an upgrade), then {debug_logging_hint()} to see "
                        "FFmpeg's own output. The file is skipped."
                    )
                    # A file with an HDR10 or HLG base layer keeps its colors without the Dolby Vision data (HEVC
                    # NAL types 62 and 63). A Profile 5 file has no other color information, so it gets no such advice.
                    if (
                        path_kind == "hdr10_zscale"
                        and is_dolby_vision(hdr_fmt)
                        and detect_dolby_vision_rpu_error(stderr_lines_all)
                    ):
                        advice += (
                            " Removing the Dolby Vision data may help an HEVC file: `ffmpeg -i input -map 0 -c copy "
                            "-bsf:v filter_units=remove_types=62-63 output`."
                        )
                logger.error(
                    "FFmpeg produced no preview frames for {}: {}{}. {} " + JOB_CONTINUES,
                    video_file,
                    reason,
                    f" ({failed_tier_reason})" if failed_tier_reason else "",
                    advice,
                )
            record_failure(video_file, rc, reason, worker_type=worker_ctx)

    return success, image_count, hw, seconds, speed, error_summary
