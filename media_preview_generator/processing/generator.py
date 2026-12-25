"""Per-item BIF generator: FFmpeg execution and frame-pack pipeline.

Not the workflow orchestrator: :mod:`media_preview_generator.jobs.orchestrator` holds that role (`run_processing`
scans libraries and dispatches items to a worker pool). This module handles the per-item leaf operation: take a single
media file, extract frames via FFmpeg with HDR/HW-decode support, retry through a 4-tier fallback ladder (skip-frame →
libplacebo (software decode, or NVIDIA after tonemap_cuda) → DV-safe filter → CPU), then pack the JPGs into a BIF file.

Public API consumed elsewhere:

- :class:`ProcessingResult` — outcome enum used by counters/UI badges
- :class:`CodecNotSupportedError`, :class:`CancellationError` — sentinel
  exceptions the worker catches to drive its in-place GPU→CPU fallback
- :class:`WorkingFolderError` — FFmpeg couldn't write the thumbnails (a full
  or read-only working folder, or one this user may not write to); nothing of
  that run is published
- :func:`generate_images` — the per-item entry point
- :func:`generate_bif` — pure JPG-folder → BIF packer used by output
  adapters that need a BIF without going through the FFmpeg pipeline
- :func:`failure_scope`, :func:`record_failure`, :func:`get_failures`,
  :func:`clear_failures`, :func:`log_failure_summary` — per-job failure
  registry consumed by the job runner for end-of-job summaries
"""

import array
import contextlib
import contextvars
import errno
import glob
import hashlib
import itertools
import json
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator, Sequence
from enum import Enum
from typing import Any, NamedTuple, Protocol

from loguru import logger

from .. import utils
from ..config import Config
from ..display_rotation import display_matrix, rotation_filter
from ..markers.probe import (
    FFPROBE_REAPER,
    ProbeError,
    ffprobe_path_for,
    kill_and_collect,
    last_video_time_s,
)
from ..media_length import is_cut_short
from ..shutdown import is_shutting_down
from ..utils import (
    JOB_CONTINUES,
    cpu_workers_hint,
    debug_logging_hint,
    gpu_details_hint,
    is_node_mode,
    working_folder_hint,
)
from .ffmpeg_runner import (
    GPU_CANT_DECODE_LINE,
    GPU_CANT_DECODE_VERDICT,
    SAYS_NOTHING_RE,
    STALL_WATCHDOG_LINE,
)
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
from .retry_cascade import (
    classify_cpu_fallback_reason,
    classify_dv_safe_retry_reason,
)

# Issue #238 / #256 — how many byte-identical thumbnails we tolerate before
# the keyframe-only fast path is considered unsafe. Keyframe spacing is rarely
# an exact multiple of the thumbnail interval, so a file whose keyframes sit a
# hair beyond the interval (e.g. 10.4s keyframes at a 10s interval) produces a
# small fraction of repeated frames. The duplicate fraction is ~(1 - interval
# / gap), so tolerating 6% lets the fast path absorb gaps up to interval / 0.94
# (~6.4% over) instead of slow-decoding the whole file over a rounding error.
# The same value drives the post-extract duplicate check so the up-front probe
# and the safety net agree on what "too many duplicates" means.
KEYFRAME_DUPLICATE_TOLERANCE = 0.06

# Discussion #283 — the keyframe probe samples the file instead of scanning it
# end to end.  ``ffprobe -show_entries packet`` has to demux every byte of the
# container to reach the video packets (measured: 18.1 GB read on an 18.2 GB
# MKV), so the old full-file scan cost a complete extra read of every file
# before any work started — 13 s on fast local storage, and past the 120 s
# timeout on a large file over slower storage, at which point the probe
# returned "no verdict" and the caller slow-decoded a file whose keyframes
# were perfectly fine.
#
# Seeking to a handful of windows spread through the runtime answers the same
# question from a fraction of the bytes (measured on the same 18 GB file:
# 0.33 s vs 7.2 s warm / 13 s cold, identical 2.00 s max-gap verdict).
#
# Sampling can miss a sparse stretch that a full scan would have caught; that
# residual is what the post-extract duplicate check exists for (it re-runs the
# file without ``-skip_frame`` when the output is duplicate-heavy), so a miss
# costs one wasted fast pass rather than a wrong BIF.
KEYFRAME_PROBE_WINDOWS = 12

# Each window must be long enough that a *compliant* file (gap <= gap_limit)
# is guaranteed at least two keyframes inside it — otherwise a window holding
# one keyframe would be ambiguous between "sparse file" and "window too short",
# and the sparse rule in _max_gap_within_windows would misfire.  3x the limit
# gives that margin with room to spare; the floor covers very short intervals.
#
# Deliberately uncapped.  A clamp at 60 s would break
# the guarantee for large intervals: the probe can never report a gap above
# ``window_len``, so at interval >= 57 (gap_limit 60.6) the fast path could not
# be denied for *any* file, and from interval >= 29 a compliant file could land
# a single keyframe in a window and be falsely slow-decoded.  A long interval
# means long windows; the runtime guard below is what keeps the read bounded,
# by falling back to a full scan when the windows aren't a small slice of it.
KEYFRAME_PROBE_WINDOW_FACTOR = 3.0
KEYFRAME_PROBE_WINDOW_MIN_S = 15.0

# Containers whose seek lands on the keyframe at or before each window start,
# and whose -read_intervals output includes that keyframe.  In those, every
# window opens on a keyframe, so a window just over one gap_limit long already
# holds a second keyframe for a compliant file and 1.5x keeps the two-keyframes-per-window
# guarantee described above with half the read.  The names are MediaInfo's General ``Format``.
# Others keep the 3x window: MPEG-TS seeks to a timestamp, not a keyframe
# (checked against real files), and the rest are untested.  WebM shares the
# Matroska demuxer and QuickTime files report as MPEG-4.
KEYFRAME_PROBE_ANCHORED_FORMATS = frozenset({"Matroska", "WebM", "MPEG-4", "AVI"})
KEYFRAME_PROBE_ANCHORED_WINDOW_FACTOR = 1.5
# Halved windows sample less of the file, so a sparse stretch is a little more
# likely to slip through; that costs one keyframe pass, because the duplicate
# check then reruns the file with a full decode.

# Sampling requires the *jumps between* windows to be clearly longer than a
# window, so _max_gap_within_windows can tell a boundary from a keyframe gap.
# Windows sit ``duration / (WINDOWS + 1)`` apart, so demanding a runtime of
# ``window_len * (WINDOWS + 1) * MIN_SPACING_FACTOR`` puts the spacing at
# 2.5x a window and the jump at 1.5x — comfortably above the split threshold.
# Below that the windows crowd together, adjacent ones merge into one cluster,
# and their boundary jump gets measured as a keyframe gap (a 13-minute file at
# the default 10 s interval reported a 30 s gap and slow-decoded — precisely
# the #283 symptom this change exists to remove).
KEYFRAME_PROBE_MIN_SPACING_FACTOR = 2.5

# An anchored window starts on the keyframe before its nominal start, up to one
# gap_limit early, so the jump to the previous window's last keyframe shrinks by
# that much.  The split needs ``spacing > 2 * window + gap_limit``, which with
# the 1.5x window (gap_limit = window / 1.5) is 2.67 windows, so 3 keeps a
# margin (_keyframe_probe_min_spacing adds a rounded term for ffprobe's whole-second
# starts and lengths, which matters at a 1 s interval).
KEYFRAME_PROBE_ANCHORED_MIN_SPACING_FACTOR = 3.0


class ProcessingResult(Enum):
    """Outcome of processing a single media item.

    Used to track what actually happened so callers can distinguish
    real work (GENERATED) from various skip/failure reasons.
    """

    GENERATED = "generated"
    SKIPPED_BIF_EXISTS = "skipped_bif_exists"
    # Distinct from SKIPPED_BIF_EXISTS so the per-file outcome
    # matches the per-server chip when the file was deferred (server
    # hasn't indexed it yet) rather than truly already-on-disk. The
    # retry queue eventually re-runs these.
    SKIPPED_NOT_INDEXED = "skipped_not_indexed"
    # Source missing on disk; job_runner retries these rows (a webhook's file may still be copying in).
    SKIPPED_FILE_NOT_FOUND = "skipped_file_not_found"
    # The webhook's file was replaced by a newer file in its folder: a finished skip, never retried.
    SKIPPED_SOURCE_GONE = "skipped_source_gone"
    # Not produced by the unified pipeline (commit b4c3739); kept so legacy serialised job state still parses.
    SKIPPED_EXCLUDED = "skipped_excluded"
    SKIPPED_INVALID_HASH = "skipped_invalid_hash"
    FAILED = "failed"
    NO_MEDIA_PARTS = "no_media_parts"


# If FFmpeg produces no progress output for this many seconds, the process is
# killed to avoid hanging the worker indefinitely (e.g. unresponsive NAS).
FFMPEG_STALL_TIMEOUT_SEC = 300

# A run that ended on the file (exited non-zero on its own, or crashed; not stopped from outside) is published once it
# wrote this share of the frames the file's duration asks for. Two things put a complete run just under 100%: the
# container's duration can run a few seconds past the video stream's (so fewer frames exist than the duration
# implies), and some decoders report an error on damaged or cut packets at the very end of the file after decoding
# everything before them. The trade-off: such a GPU run publishes without falling back to the CPU even when up to 5%
# of the tail is missing.
PUBLISH_MIN_FRAME_RATIO = 0.95
# What FFmpeg itself exits with once it handled a SIGTERM or SIGINT: stopped from outside, wherever it was.
FFMPEG_SIGNALLED_EXIT = 255
# AVERROR(EIO): a read or write failed. A GPU decoder or an OpenCL filter that fails exits with it too; only the stderr
# tells the two apart (``_was_interrupted``).
FFMPEG_IO_ERROR_EXIT = 251
# The errors a thumbnail write fails with when the folder is the problem: full, over its quota, read-only, or not
# writable by the user this runs as (PUID/PGID). FFmpeg exits with AVERROR(errno), which the OS reports in 8 bits
# (Linux, macOS) or 32 (Windows): ENOSPC 228, EROFS 226. Only a write fails with those two (the video is only read), so
# their exit codes are the working folder's, never the file's. EDQUOT's 134 is also a wrapper shell's SIGABRT, so only
# its text in the stderr counts. A video this user may not read exits EACCES's 243 too, so a permission error is the
# folder's only on a line about the output, or when the folder itself refuses a new file.
FOLDER_WRITE_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES, errno.EPERM})
# The ones that say this user may not write there, rather than that the folder can't take a write.
FOLDER_PERMISSION_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
_FOLDER_WRITE_EXITS = {
    exit_code: code for code in (errno.ENOSPC, errno.EROFS) for exit_code in (256 - code, 2**32 - code)
}
# Their text as FFmpeg prints it (glibc's words; macOS spells EDQUOT's "Disc"). Not os.strerror: Windows has no EDQUOT,
# and its stand-in's text there is "Unknown error", which any failed run may print.
_FOLDER_WRITE_TEXT = {
    errno.ENOSPC: ("No space left on device",),
    errno.EROFS: ("Read-only file system",),
    errno.EDQUOT: ("Disk quota exceeded", "Disc quota exceeded"),
    errno.EACCES: ("Permission denied",),
    errno.EPERM: ("Operation not permitted",),
}
# A line about writing the output: FFmpeg 6.1+ prefixes them [out#N/image2] and [vost#N:M/mjpeg], older builds name
# the call that failed.
_OUTPUT_SIDE_RE = re.compile(r"^\[(?:out#|vost#|image2 )|av_interleaved_write_frame\(\)|Error writing trailer")
# FFmpeg's image2 muxer couldn't create a frame file. It reports that as AVERROR(EIO), exit 251, whatever the real error:
# a full btrfs, ZFS or XFS folder refuses the new file itself, and so do a read-only one and one this user may not write
# to (stock FFmpeg 8.0.1 into a chmod 555 folder).
_FRAME_FILE_NOT_CREATED_RE = re.compile(r"^\[image2 @ [^\]]*\] Could not open file")
# What the check that asks the folder why writes: a few thumbnails' worth.
_WRITE_CHECK_BYTES = 1 << 16
# The signals FFmpeg dies of on the file itself. A crash is deterministic: the same file crashes the same way on every
# scan. Any other signal (SIGTERM, SIGINT, SIGHUP, the stall watchdog's or an OOM kill's SIGKILL) stopped it from
# outside, wherever it was. Popen reports a signal as -n; a wrapper shell as 128+n.
# By name: Windows has no SIGBUS, and the Plex database tests import this module there too (windows-node.yml).
_CRASH_SIGNALS = frozenset(
    getattr(signal, name) for name in ("SIGSEGV", "SIGABRT", "SIGBUS", "SIGFPE", "SIGILL") if hasattr(signal, name)
)
# SIGHUP, SIGINT, SIGKILL and SIGTERM, which stop a run from outside. By number: Windows names only two of them.
_STOP_SIGNALS = frozenset({1, 2, 9, 15})

# FFmpeg's statement that it has no decoder at all for the stream it was asked to decode (previews decode only video).
# Not "unknown codec": FFmpeg also prints that for audio and subtitle streams of files whose video decodes fine.
NO_DECODER_PHRASE = "no decoder found for"
# What FFmpeg prints when it can't open or parse the file at all (gone, or a damaged container).
INPUT_OPEN_FAILED_PHRASE = "Error opening input"
_INPUT_FILE_ERRORS = ("No such file or directory", "Invalid data found when processing input", "Permission denied")
# A keyframe-only run stops earlier, at input open: with no decoder for any video stream nothing takes
# ``-skip_frame:v`` (previews) or the bare ``-skip_frame`` (Intro & Credits; only a video decoder takes it, so unknown
# audio next to a video that decodes never leaves it over), and FFmpeg rejects the leftover option before it gets to
# say the phrase above. The wording in the brackets depends on the build.
_KEYFRAME_OPTION_UNUSED_RE = re.compile(r"Codec AVOption skip_frame(?::v)? \(.*\) is not a decoding option")
_VIDEO_STREAM_LISTED_RE = re.compile(r"^\s*Stream #\S+ Video: ")
# The filter graph refusing the frames it was given: the GPU scaler (scale_vaapi, scale_cuda) can't take frames decoded
# in software, nor GPU frames in a format the chain wasn't built for.
_FRAMES_REFUSED_PHRASE = "Impossible to convert between the formats"
# A GPU decoder's own verdict that the GPU lacks the video's codec or profile, after which FFmpeg decodes it in software:
# NVDEC's for a profile it can't decode (VP8 on Pascal, H.264 High 10 / 4:2:2 / 4:4:4, HEVC 4:2:2) and for H.263,
# VAAPI's for a codec or profile the driver lacks (MPEG-4 part 2, H.263, VP8 on a UHD 770; H.264 High 10 only at
# -loglevel debug). Lowercase, as matched.
_GPU_LACKS_CODEC_VERDICTS = (
    "hardware is lacking required capabilities",
    "unsupported codec id",
    "no support for codec",
    "not supported for hardware decode",
)
# FFmpeg's words for a decoder that is missing or can't take the codec, lowercase as matched. The GPU decoder's own
# verdicts are among them: FFmpeg prints the generic "hwaccel initialisation returned error" right after one, so they
# have to win over that driver error.
_CODEC_ERROR_PATTERNS = (
    "no decoder for",
    "unknown decoder",
    "decoder not found",
    "hardware decoder unavailable",
    "hwaccel decoder unavailable",
    *_GPU_LACKS_CODEC_VERDICTS,
)
# AVERROR(EINVAL), raw and as the process exit code, and FFmpeg's "error rate" exit: a decoder that refused the stream
# or failed on most of its packets.
_CODEC_ERROR_EXITS = frozenset({-22, 234, 69})
# FFmpeg's line after any GPU decoder set-up that failed, the decoder's own verdict that it lacks the codec included.
_HWACCEL_INIT_FAILED = "hwaccel initialisation returned error"
# The input's video codec and pixel format as FFmpeg lists them:
# "Stream #0:0(eng): Video: h264 (High 4:4:4 Predictive), yuv444p(tv, progressive), ...".
_INPUT_VIDEO_STREAM_RE = re.compile(r"^\s*Stream #0:\S+ Video: (\w+)(?:[^,]*, (\w+))?")
# Pixel formats other than 4:2:0 (4:2:2, 4:4:4, 4:4:0, RGB, grey). FFmpeg offers most GPU decoders 4:2:0 video only and
# decodes the rest in software without a word: MPEG-2 4:2:2 on NVDEC and VAAPI, VP9 4:4:4 on NVDEC (jellyfin-ffmpeg
# 8.1.3 on a Quadro P5000, a TITAN RTX and a UHD 770). Where a GPU does decode one (HEVC 4:4:4 on the TITAN RTX, HEVC
# 4:2:2 and VP9 4:4:4 on the UHD 770) the GPU scaler takes its frames, so frames of such a video refused by that scaler
# were decoded in software.
_NOT_4_2_0_PIXEL_FORMAT_RE = re.compile(r"yuvj?a?4(?:22|44|40)p|gbra?p|gray")
# The codecs FFmpeg has a GPU decoder for, by ``-hwaccel``: libavcodec's *_nvdec, *_vaapi, *_d3d11va and *_videotoolbox
# hwaccels (jellyfin-ffmpeg 8.1.3 has the same NVDEC and VAAPI ones). It decodes any other codec in software without a
# word at -loglevel info: ProRes on CUDA and VAAPI, H.263 and VVC on CUDA, MPEG-1 on VAAPI, DivX 3 and WMV 7/8 on all.
_GPU_DECODABLE_CODECS = {
    "cuda": frozenset(
        {"av1", "h264", "hevc", "mjpeg", "mpeg1video", "mpeg2video", "mpeg4", "vc1", "vp8", "vp9", "wmv3"}
    ),
    "vaapi": frozenset(
        {"av1", "h263", "h264", "hevc", "mjpeg", "mpeg2video", "mpeg4", "vc1", "vp8", "vp9", "vvc", "wmv3"}
    ),
    "d3d11va": frozenset({"av1", "h264", "hevc", "mpeg2video", "vc1", "vp9", "wmv3"}),
    "videotoolbox": frozenset({"av1", "h263", "h264", "hevc", "mpeg1video", "mpeg2video", "mpeg4", "prores", "vp9"}),
}
# H.264 profiles FFmpeg offers no VAAPI or D3D11VA decoder for. NVDEC tries them and says it lacks the capabilities.
_H264_SOFTWARE_ONLY_CHROMA = ("4:2:2", "4:4:4")
NO_DECODER_SUMMARY = "This file's video can't be decoded by any device (unknown or protected codec)"
# How FFmpeg's filter thread ends when a frame carries one kind of side data twice. A 3D MKV whose H.264 also holds a
# frame-packing SEI does: its StereoMode header and the SEI each add a Stereo3D entry to every frame (FFmpeg 8.0.1 and
# the app's 8.1.2, on the CPU, VAAPI and CUDA alike; exit 239).
_SIDE_DATA_TWICE_LINE = "Task finished with error code: -17 (File exists)"
# Drops H.264's SEI NAL units (type 6) before the decoder, and with them the stream's copy of the 3D layout.
STRIP_H264_SEI_BSF = "filter_units=remove_types=6"

# A failure log keeps this many lines from each end: one file's stderr reached 280,594 lines (21 MB).
_FAILURE_LOG_EDGE_LINES = 200

# A container tag as FFmpeg's stream listing prints it: the key padded to 16 columns (or longer, unpadded) before
# ": ", or the bare ": " that continues a multi-line value.
_METADATA_TAG_RE = re.compile(r"(?:[^:]{15} |[\w.\-]{16,})?:(?: |$)")

# Why a GPU run is handed to the CPU (``CodecNotSupportedError.kind``); the announcements word each one for the user.
FALLBACK_CODEC = "codec"
FALLBACK_HWACCEL = "hwaccel"
FALLBACK_STOPPED_PART_WAY = "stopped_part_way"
FALLBACK_IO_ERROR = "io_error"
FALLBACK_STALL = "stall"
FALLBACK_SIGNAL = "signal"
# A hand-off's reason holds this when the GPU only lacks the video's format (``gpu_lacks_the_format``): no driver fault,
# so the worker doesn't count it towards "GPU keeps failing".
GPU_LACKS_FORMAT = "this GPU has no decoder for"
# The same for the formats a GPU decodes without an error but wrongly (``markers.credits.frames`` words them too).
GPU_MISDECODES_GRAYSCALE = "the GPU decodes grayscale H.264 into the wrong colors"
GPU_LOST_COLORS = "the GPU decoded the video without its colors"
GPU_LACKS_FORMAT_REASONS = (GPU_LACKS_FORMAT, GPU_MISDECODES_GRAYSCALE, GPU_LOST_COLORS)


class InputVideoStream(NamedTuple):
    """The input's video stream as FFmpeg lists it.

    Attributes:
        codec: FFmpeg's name for the codec (``h264``).
        pixel_format: The pixel format (``yuv420p10le``), or None when the line gives none.
        line: The whole line; it also names the profile.
    """

    codec: str
    pixel_format: str | None
    line: str


def input_video_stream(stderr_lines: list[str]) -> InputVideoStream | None:
    """The first video stream in FFmpeg's listing of the input. Cover art (an attached picture) doesn't count.

    Args:
        stderr_lines: One FFmpeg run's stderr lines, stripped or as printed.

    Returns:
        The stream, or None when the listing is missing or names no video.
    """
    for line in stderr_lines:
        found = _INPUT_VIDEO_STREAM_RE.match(line)
        if found is not None and "(attached pic)" not in line:
            return InputVideoStream(found.group(1), found.group(2), line)
    return None


def gpu_lacks_the_format(stderr_lines: list[str], stderr_lines_all: list[str]) -> bool:
    """Whether a codec the GPU couldn't decode is one a working GPU may lack: anything but 8-bit 4:2:0 H.264.

    Every GPU the app supports decodes 8-bit 4:2:0 H.264, so that failing points at the driver. Other formats (MPEG-1,
    DivX, 10-bit, 4:2:2) some GPUs just don't have a decoder for, unless a run also shows a driver error. FFmpeg's
    generic set-up failure line after the decoder's own verdict isn't one, as in ``_gpu_lacks_the_decoder``.

    Args:
        stderr_lines: The GPU run's stderr, with FFmpeg's listing of the input.
        stderr_lines_all: Every run's stderr.

    Returns:
        True for any other video with no driver error; False for 8-bit 4:2:0 H.264, a driver error, and when the
        listing is missing.
    """
    lines_all = stderr_lines_all
    verdicts = (*_GPU_LACKS_CODEC_VERDICTS, GPU_CANT_DECODE_VERDICT.lower())
    if any(verdict in " ".join(lines_all).lower() for verdict in verdicts):
        lines_all = [line for line in lines_all if _HWACCEL_INIT_FAILED not in line.lower()]
    if _detect_hwaccel_runtime_error(lines_all):
        return False
    video = input_video_stream(stderr_lines)
    if video is None:
        return False
    return not (video.codec == "h264" and video.pixel_format in ("yuv420p", "yuvj420p"))


def _io_error_places() -> str:
    """Where an I/O error (exit 251) comes from: reading the video, or writing thumbnails to the working folder."""
    folder, _move = working_folder_hint()
    return f"the disk or network share the video is on, and that {folder} isn't full and is writable"


# ---------------------------------------------------------------------------
# Failure tracker — collects per-file failure info for end-of-run summary
# ---------------------------------------------------------------------------
#
# Failure records are stored in a dict keyed by job id so that concurrent
# jobs do not contaminate each other's summaries.  Every thread that wants
# to record, read, or clear failures must first enter ``failure_scope(job_id)``
# — that sets a ContextVar which all record/get/clear helpers read to know
# *which* job's records to touch.  The job runner enters the scope on its
# dispatcher thread; each worker thread enters the scope on its own thread
# using ``worker.current_job_id`` so calls made deep inside the
# ``process_canonical_path`` / ``generate_images`` / ``_run_ffmpeg`` chain
# land in the right bucket.

_failure_lock = threading.Lock()
_failures_by_job: dict[str, list[dict]] = {}
_failure_job_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("failure_job_id", default=None)


@contextlib.contextmanager
def failure_scope(job_id: str | None) -> Iterator[None]:
    """Bind the current thread's failure-tracking scope to ``job_id``.

    Any ``record_failure``/``get_failures``/``clear_failures``/
    ``log_failure_summary`` calls that run on this thread while the
    context manager is active will operate on the failure list for
    ``job_id`` instead of a shared global, preventing cross-job
    contamination when concurrent jobs run in the same process.

    The same scope can be safely entered from multiple threads (the
    job runner's dispatcher thread plus N worker threads) because
    the underlying storage is a dict keyed by ``job_id``.
    """
    token = _failure_job_id_var.set(job_id)
    try:
        yield
    finally:
        _failure_job_id_var.reset(token)


def record_failure(file_path: str, exit_code: int, reason: str, worker_type: str = "") -> None:
    """Record an FFmpeg / processing failure for the end-of-run summary.

    The failure is attributed to the job whose ``failure_scope`` is
    active on the current thread.  Calls made outside any scope are
    logged and dropped — that's a programming error, not a recoverable
    condition.

    Args:
        file_path: Media file that failed.
        exit_code: FFmpeg return code (0 if not FFmpeg-related).
        reason: Short human-readable reason string.
        worker_type: 'GPU', 'CPU', or '' if unknown.

    """
    job_id = _failure_job_id_var.get()
    if job_id is None:
        logger.warning(
            "A failure for {!r} (exit={}, reason={!r}) couldn't be added to the job summary. Please report it.",
            file_path,
            exit_code,
            reason,
        )
        return
    with _failure_lock:
        _failures_by_job.setdefault(job_id, []).append(
            {
                "file": file_path,
                "exit_code": exit_code,
                "reason": reason,
                "worker_type": worker_type,
            }
        )


def get_failures() -> list[dict]:
    """Return a copy of the current scope's failure list (thread-safe)."""
    job_id = _failure_job_id_var.get()
    if job_id is None:
        return []
    with _failure_lock:
        return list(_failures_by_job.get(job_id, []))


def clear_failures() -> None:
    """Drop the current scope's failure list.

    Call at the start of a job to reset stale state and at the end
    once the summary has been consumed to release memory.  Calls made
    outside any scope are a no-op.
    """
    job_id = _failure_job_id_var.get()
    if job_id is None:
        return
    with _failure_lock:
        _failures_by_job.pop(job_id, None)


# ---------------------------------------------------------------------------
# Per-file result callback — set by the job runner to capture every outcome.
#
# Callbacks are keyed by ``job_id`` so concurrent jobs don't clobber each other: with one shared slot, a short job that
# starts and ends during a long one takes over its callback and then clears it, and the long job's Files panel stops
# growing.
#
# Dispatch reads the active ``job_id`` from ``_failure_job_id_var``, the same ContextVar ``failure_scope`` uses. Every
# call site of ``_notify_file_result`` runs inside ``failure_scope(job_id)`` (worker.py:_process_item for generation,
# dispatcher.py:_run_check for the checking stage). The ``""`` bucket is for unit tests that call it outside a scope.
# ---------------------------------------------------------------------------

_file_result_callback_lock = threading.Lock()
_file_result_callbacks: dict[str, Callable[..., Any]] = {}
# Jobs already warned that a row couldn't be added: a full config disk loses every row of a job, one per file.
_file_result_warned_jobs: set[str] = set()


def set_file_result_callback(callback, *, job_id: str | None = None) -> None:
    """Register / clear the per-file result callback for a job.

    The callback signature is: ``callback(file_path, outcome_str, reason,
    worker, servers)``.

    Args:
        callback: Callable to register, or None to clear.
        job_id: Job identifier the callback belongs to. Defaults to the
            ``failure_scope`` currently active on this thread; when neither
            is set, the callback goes into the ``""`` bucket (used by
            scope-less unit tests of ``_notify_file_result``).
    """
    key = job_id if job_id is not None else (_failure_job_id_var.get() or "")
    with _file_result_callback_lock:
        _file_result_warned_jobs.discard(key)
        if callback is None:
            _file_result_callbacks.pop(key, None)
        else:
            _file_result_callbacks[key] = callback


def _notify_file_result(
    file_path: str,
    outcome: "ProcessingResult | str",
    reason: str = "",
    worker: str = "",
    servers: list[dict] | None = None,
) -> None:
    """Invoke the per-job file-result callback for the active scope.

    ``outcome`` is a preview's :class:`ProcessingResult`, or another job kind's own outcome key.

    Looks up the callback for the thread's current ``failure_scope`` job.
    Scope-less calls (unit tests exercising ``_notify_file_result``
    directly) read from the ``""`` bucket. Runs nothing when no
    callback is registered.

    Scoped callers never fall back to ``""`` — that fallback would
    re-introduce the clobber bug (two concurrent jobs both reading one
    shared slot). Each job must register its own callback with an
    explicit ``job_id``.

    ``servers`` carries per-publisher attribution for this file (one entry
    per (server, adapter) the file fanned out to). The Jobs UI uses it to
    show per-server pills on each file row. Each entry is the flat
    dict shape Worker._capture_publishers builds — keys: server_id,
    server_name, server_type, status, message, adapter_name, frame_source.
    """
    key_of_outcome = outcome.value if isinstance(outcome, ProcessingResult) else outcome
    if key_of_outcome == ProcessingResult.FAILED.value and is_shutting_down():
        # FFmpeg dies with the app on a stop; the file is redone when the job is revived on the next start.
        logger.info("Not recording {} as failed: the app is shutting down", file_path)
        return
    key = _failure_job_id_var.get() or ""
    with _file_result_callback_lock:
        cb = _file_result_callbacks.get(key)
    if cb is not None:
        try:
            cb(file_path, key_of_outcome, reason, worker, servers or [])
        except Exception as exc:
            with _file_result_callback_lock:
                first_of_the_job = key not in _file_result_warned_jobs
                _file_result_warned_jobs.add(key)
            if first_of_the_job:
                logger.warning(
                    "Couldn't add {} to the job's Files panel: {}. The panel may miss other files of this job too. "
                    "Check that the config folder is writable and has free space.",
                    file_path,
                    exc,
                )
            logger.opt(exception=exc).debug("The Files panel row for {} was lost", file_path)


def log_failure_summary() -> None:
    """Log a summary table of all failures recorded during this run."""
    failures = get_failures()
    if not failures:
        return

    logger.warning(
        "Job finished with {} failed file(s). Each is logged above with its reason and file path.",
        len(failures),
    )
    for i, f in enumerate(failures, 1):
        wt = f"[{f['worker_type']}] " if f["worker_type"] else ""
        # The list repeats each file's own ERROR line; the app log shows it only at DEBUG.
        logger.debug(
            "  {:3d}. {}exit={} | {} | {}",
            i,
            wt,
            f["exit_code"],
            f["reason"],
            f["file"],
        )


try:
    from pymediainfo import MediaInfo
except ImportError:
    logger.error(
        "The pymediainfo package is missing, so the app can't read video metadata and will exit. "
        "With the official Docker image this is a broken build; please report it. "
        "For local development, run: pip install pymediainfo"
    )
    sys.exit(1)


def _exit_without_mediainfo() -> None:
    """Stop the app or the node when pymediainfo can't load the MediaInfo library: every file would fail.

    Raises:
        SystemExit: The library is missing or can't be loaded.
    """
    if MediaInfo.can_parse():
        return
    if sys.platform == "darwin":
        install = "run: brew install media-info"
    elif sys.platform.startswith("linux"):
        install = (
            "run: sudo apt-get install mediainfo libmediainfo-dev (Ubuntu, Debian) or "
            "sudo dnf install mediainfo mediainfo-devel (Fedora, RHEL)"
        )
    else:
        install = "see https://mediaarea.net/en/MediaInfo/Download"
    logger.error(
        "The MediaInfo library is missing, so the app can't read video metadata and will exit. "
        "With the official Docker image this is a broken build; please report it. For local installs, {}",
        install,
    )
    sys.exit(1)


_exit_without_mediainfo()


def _refuse_profile_5_on_a_mac(
    video_file: str, reason: str, worker_type: str
) -> tuple[bool, int, bool, float, str, str]:
    """Log and record why a Mac worker can't make a Profile 5 file's previews, and return the failed result."""
    logger.error("Couldn't make previews for {}: {}. The file is skipped. " + JOB_CONTINUES, video_file, reason)
    record_failure(video_file, 0, reason, worker_type=worker_type)
    return False, 0, False, 0.0, "", reason


class CodecNotSupportedError(Exception):
    """A GPU run couldn't produce the preview; the file goes to another GPU, or the same worker reruns it on the CPU.

    Attributes:
        kind: Why (``FALLBACK_*``): an unsupported codec (the default, and the usual cause), a hardware accelerator
            error, a run that stopped part-way, an I/O error, a stall, or a signal.
    """

    def __init__(self, message: str = "", *, kind: str = FALLBACK_CODEC) -> None:
        super().__init__(message)
        self.kind = kind


class WorkingFolderError(OSError):
    """FFmpeg couldn't write the thumbnails: the folder they go to is full, over its quota, read-only, or not writable
    by the user this runs as.

    Not the file's failure, nor the device's: the run's frames are deleted and no other device or filter chain is
    tried. An ``OSError`` with the errno (``FOLDER_WRITE_ERRNOS``) and the folder, so a node reports it as its temp
    folder's problem.
    """


def working_folder_failure(exc: OSError, tmp_folder: str | None = None) -> str:
    """The sentence a file that couldn't be written to the working folder fails with: the folder, why, and the fix.

    Args:
        exc: The error, with the folder as its ``filename``.
        tmp_folder: The app's working folder (``Config.tmp_folder``), where a bigger disk goes (``working_folder_hint``).

    Returns:
        The sentence.
    """
    folder, move = working_folder_hint(tmp_folder)
    where = f"{folder} {exc.filename}" if isinstance(exc.filename, str) else folder
    why = exc.strerror or os.strerror(exc.errno or 0)
    if exc.errno == errno.EROFS:
        state = "is read-only"
    elif exc.errno in FOLDER_PERMISSION_ERRNOS:
        state = "can't be written to"
    else:
        state = "is full"
    fix = folder_write_fix(exc.errno)
    return f"Couldn't write the thumbnails: {where} {state} ({why}). {fix}, or {move}."


def folder_write_fix(code: int | None) -> str:
    """What to do about a working folder that refused a thumbnail write, by why it refused.

    Args:
        code: The errno (``FOLDER_WRITE_ERRNOS``).

    Returns:
        The fix, worded to start a sentence.
    """
    if code == errno.EROFS:
        return "Make it writable"
    if code in FOLDER_PERMISSION_ERRNOS:
        user = "the node's user" if is_node_mode() else "the app's user"
        return f"Let {user} write to it (in Docker, check PUID and PGID)"
    return "Free up space there"


def gpu_fallback_announcement(kind: str, video_file: str) -> str:
    """The INFO line saying a file's GPU run stopped, worded by why; the worker then logs where the file goes next.

    Args:
        kind: ``CodecNotSupportedError.kind``.
        video_file: The file.

    Returns:
        The line.
    """
    if kind == FALLBACK_STALL:
        return (
            f"FFmpeg stopped making progress on {video_file} on the GPU. If this keeps happening, check the disk or "
            "network share the file is on: a stalled read stalls the CPU run too."
        )
    if kind == FALLBACK_IO_ERROR:
        return (
            f"FFmpeg hit an I/O error on {video_file} on the GPU. If this keeps happening, check {_io_error_places()}."
        )
    if kind == FALLBACK_STOPPED_PART_WAY:
        return f"The GPU run for {video_file} stopped part-way."
    if kind == FALLBACK_SIGNAL:
        return f"FFmpeg was stopped by a signal on the GPU for {video_file}."
    if kind == FALLBACK_HWACCEL:
        return f"The GPU's decoder or filters failed on {video_file}."
    return f"Hardware acceleration could not handle the codec for {video_file}. The GPU doesn't support it, so another device takes over. No action needed."


def gpu_fallback_advice(kind: str) -> str:
    """What a user seeing many CPU retries of this kind could check.

    Args:
        kind: ``CodecNotSupportedError.kind``.

    Returns:
        One or two sentences.
    """
    if kind == FALLBACK_STALL:
        return (
            "If this keeps happening, check the disk or network share your media is on. "
            "A slow or failing read slows the CPU retry too."
        )
    if kind == FALLBACK_IO_ERROR:
        return f"If this keeps happening, check {_io_error_places()}."
    if kind == FALLBACK_CODEC:
        return (
            "The file still gets a preview, just slower. If this happens for many "
            f"files, your GPU may not support the codec. Consider raising the CPU worker count under {cpu_workers_hint()}."
        )
    return (
        "The file still gets a preview, just slower. If this happens for many files, "
        f"check the GPU driver under {gpu_details_hint()}."
    )


class CancellationError(Exception):
    """Raised when processing is cancelled by user request.

    Propagates through the call chain to immediately stop FFmpeg,
    skip all retry/fallback paths, and exit the worker thread cleanly.
    """

    pass


def video_has_no_decoder(stderr_lines: list[str]) -> bool:
    """Whether FFmpeg said it has no decoder for the video: no device can decode it, so a CPU rerun fails the same.

    Args:
        stderr_lines: One FFmpeg run's stderr lines, stripped or as printed (a full-decode or a keyframe-only run).

    Returns:
        True when the file has a video stream and FFmpeg found no decoder for it.
    """
    if any(NO_DECODER_PHRASE in line for line in stderr_lines):
        return True
    # A file with no video stream leaves the option unused too; that isn't a video nothing can decode.
    return any(_KEYFRAME_OPTION_UNUSED_RE.search(line) for line in stderr_lines) and any(
        _VIDEO_STREAM_LISTED_RE.match(line) for line in stderr_lines
    )


# FFmpeg's H.264 and HEVC parser on a corrupt stretch of video, and its stop once too many packets were corrupt (exit
# 69). The parser splits the stream before any decoder, GPU or CPU, sees it.
_DAMAGED_PACKET_LINE = "Error splitting the input into NAL units"
_DECODE_ERROR_RATE_RE = re.compile(r"Decode error rate [\d.]+ exceeds maximum")
DAMAGED_VIDEO_SUMMARY = "The video is damaged in this part of the file, so no device can decode it"
# A CUDA call that failed, as FFmpeg's ff_cuda_check prints it ("cuvidMapVideoFrame(...) failed -> CUDA_ERROR_LAUNCH_FAILED:
# ..."). Its errors also count towards the error-rate stop, so a few damaged packets beside it don't make the file the
# reason. ``_detect_hwaccel_runtime_error`` matches "cuda error" only.
_CUDA_CALL_FAILED = "cuda_error_"


def video_is_damaged(returncode: int, stderr_lines: list[str]) -> bool:
    """Whether FFmpeg stopped on corrupt video: another device splits the same bytes and fails the same way.

    A GPU failure in the same run (a driver error, or the decoder's verdict that the GPU lacks the codec) may be the
    real reason, so it doesn't count then.

    Args:
        returncode: The run's exit code.
        stderr_lines: The run's stderr lines.

    Returns:
        True when the run failed on corrupt packets and on nothing the GPU did.
    """
    if returncode == 0 or not any(_DECODE_ERROR_RATE_RE.search(line) for line in stderr_lines):
        return False
    if not any(_DAMAGED_PACKET_LINE in line for line in stderr_lines):
        return False
    stderr_text = " ".join(stderr_lines).lower()
    gpu_verdicts = (*_GPU_LACKS_CODEC_VERDICTS, GPU_CANT_DECODE_VERDICT.lower())
    if _CUDA_CALL_FAILED in stderr_text or any(verdict in stderr_text for verdict in gpu_verdicts):
        return False
    return not _detect_hwaccel_runtime_error(stderr_lines)


def video_input_unreadable(returncode: int, stderr_lines: list[str], *, frames_written: bool) -> bool:
    """Whether FFmpeg couldn't open the file at all: another device reads the same bytes and fails the same way.

    Only an open failure that names a file error counts, and only when no frame was written. A damaged file that
    FFmpeg resyncs past prints container errors yet decodes, and a bare "Error opening input" can be a device problem.

    Args:
        returncode: The run's exit code.
        stderr_lines: One FFmpeg run's stderr lines.
        frames_written: The run (or an earlier one on this file) wrote thumbnails.

    Returns:
        True when the run failed opening a file that is gone, unreadable or not a parsable container. Not for a run
        stopped from outside (a signal, the stall watchdog, or a disk's I/O error): ``_was_interrupted``.
    """
    if returncode == 0 or frames_written or _was_interrupted(returncode, stderr_lines):
        return False
    return any(
        INPUT_OPEN_FAILED_PHRASE in line and any(error in line for error in _INPUT_FILE_ERRORS) for line in stderr_lines
    )


def _diagnose_ffmpeg_exit_code(
    returncode: int, stderr_lines: list[str] | None = None, output_folder: str | None = None
) -> str:
    """Classify FFmpeg exit codes into actionable diagnostics.

    Args:
        returncode: FFmpeg process exit code
        stderr_lines: That run's stderr, when the caller has it. It tells a video no device can decode
            (``no_decoder``) or a file it couldn't open (``bad_input``) from other failures, and exit 251 from a GPU
            error (``gpu_error``) from a disk's (``io_error``). A thumbnail write the folder refused
            (``folder_write_error``) is told by the exit code too.
        output_folder: The folder the run wrote to, so a permission error can be checked against it.

    Returns:
        str: Diagnostic classification string

    """
    if returncode == 0:
        return "success"

    if _folder_write_errno(returncode, stderr_lines or [], output_folder) is not None:
        return "folder_write_error"

    ended_by = exit_signal(returncode)
    if ended_by is not None:
        return f"signal:{_signal_label(ended_by)}"

    if stderr_lines and video_has_no_decoder(stderr_lines):
        return "no_decoder"

    if stderr_lines and video_input_unreadable(returncode, stderr_lines, frames_written=False):
        return "bad_input"

    if returncode == FFMPEG_IO_ERROR_EXIT:
        if stderr_lines and not _io_cut_off(returncode, stderr_lines):
            return "gpu_error"
        return "io_error"

    if returncode > 128:
        return "high_exit_non_signal"

    return "error"


def exit_signal(returncode: int) -> int | None:
    """The number of the signal that ended FFmpeg, raw as Popen reports it (-n) or as a wrapper shell does (128 + n).

    Only the stop and crash signals are read from 128 + n. FFmpeg's own errors exit with 256 - errno, so 140 is a stale
    network share (ESTALE), not a signal. 134 stands for both a SIGABRT and a full quota (EDQUOT): a caller that has
    the stderr asks :func:`_folder_write_errno` first.

    Args:
        returncode: FFmpeg exit code.

    Returns:
        The signal's number, or None when the code reports no signal.
    """
    if returncode < 0:
        return -returncode
    number = returncode - 128
    return number if number in _STOP_SIGNALS or number in _CRASH_SIGNALS else None


def _signal_label(number: int) -> str:
    """The signal's name (``SIGTERM``), or its number when this platform doesn't name it."""
    try:
        return signal.Signals(number).name
    except ValueError:
        return str(number)


def _is_signal_killed(returncode: int) -> bool:
    """Whether a signal ended FFmpeg. 134 doesn't count: without the stderr it may be a full quota."""
    return exit_signal(returncode) is not None and returncode != 128 + signal.SIGABRT


def _crash_signal(returncode: int) -> signal.Signals | None:
    """The signal FFmpeg crashed with (SIGSEGV, SIGABRT, SIGBUS, SIGFPE or SIGILL), raw or as a shell's 128+n.

    Args:
        returncode: FFmpeg exit code.

    Returns:
        The crash signal, or None when the code reports no crash.
    """
    number = exit_signal(returncode)
    return signal.Signals(number) if number is not None and number in _CRASH_SIGNALS else None


def _was_interrupted(returncode: int, stderr_lines: list[str]) -> bool:
    """Whether a run was stopped from outside wherever it was, rather than ending on the file itself.

    Interrupted: a SIGTERM, SIGINT, SIGHUP or SIGKILL (raw, as FFmpeg's own 255 after a SIGTERM or SIGINT it handled, or
    as a shell's 129/130/143/137), the stall watchdog, or an I/O error (exit 251) whose stderr shows no GPU, hardware
    accelerator or OpenCL error. Such a run's frames say nothing about how much of the file decodes.

    Ended on the file: a non-zero exit of its own, a crash (SIGSEGV, SIGABRT, SIGBUS, SIGFPE or SIGILL, raw or as
    128+n), exit 251 from a GPU error, or a GPU run stopped at the decoder's verdict that it can't decode the file
    (``GPU_CANT_DECODE_LINE``). These happen at the same place on every scan.

    Args:
        returncode: FFmpeg exit code.
        stderr_lines: That run's stderr (with ``STALL_WATCHDOG_LINE`` when the watchdog stopped it).

    Returns:
        True when the run was stopped from outside.
    """
    if returncode == 0:
        return False
    if STALL_WATCHDOG_LINE in stderr_lines:
        return True
    if GPU_CANT_DECODE_LINE in stderr_lines:
        return False
    if returncode == FFMPEG_IO_ERROR_EXIT:
        return not _detect_hwaccel_runtime_error(stderr_lines)
    if returncode == FFMPEG_SIGNALLED_EXIT:
        return True
    return exit_signal(returncode) is not None and _crash_signal(returncode) is None


def _folder_write_errno(returncode: int, stderr_lines: list[str], output_folder: str | None = None) -> int | None:
    """Why a run couldn't write its thumbnails, when the folder was the problem (``FOLDER_WRITE_ERRNOS``).

    Told by the exit code, or by the error's text on a line about the output: a full folder may cut off the stderr
    log too, and older FFmpeg builds exit 1 after a failed write. Not by the text alone on any line: Mesa says
    "Read-only file system" about its shader cache on a read-only root, and the run is fine, and a video this user may
    not read says "Permission denied" on an input line. When FFmpeg couldn't create a frame file it says only
    "I/O error", so the folder itself is asked (:func:`_folder_refuses_new_files`).

    Args:
        returncode: FFmpeg exit code.
        stderr_lines: That run's stderr.
        output_folder: The folder the run wrote to, so it can be asked; None to judge by the exit code and text alone.

    Returns:
        The errno, or None when the run didn't fail on writing.
    """
    if returncode <= 0:
        return None
    code = _FOLDER_WRITE_EXITS.get(returncode)
    if code is not None:
        return code
    output_lines = [line for line in _without_metadata_tags(stderr_lines) if _OUTPUT_SIDE_RE.search(line)]
    for code, texts in _FOLDER_WRITE_TEXT.items():
        if any(text in line for text in texts for line in output_lines):
            if code == errno.EPERM:
                # AVERROR(EPERM) is -1, FFmpeg's catch-all, so "Operation not permitted" also ends an encoder's bare
                # failure: the folder's only when it refuses a new file now.
                return None if output_folder is None else _folder_refuses_new_files(output_folder)
            return code
    if (
        output_folder is not None
        and returncode == FFMPEG_IO_ERROR_EXIT
        and any(_FRAME_FILE_NOT_CREATED_RE.match(line) for line in stderr_lines)
    ):
        return _folder_refuses_new_files(output_folder)
    return None


def _folder_refuses_new_files(folder: str) -> int | None:
    """Whether ``folder`` is full, over its quota, read-only or not writable by this user now, found by writing a small
    file there and removing it.

    Args:
        folder: The folder FFmpeg couldn't create a frame file in, its frames not yet deleted.

    Returns:
        The errno (``FOLDER_WRITE_ERRNOS``), or None when the file was written or failed for another reason.
    """
    path = os.path.join(folder, f".write-check-{uuid.uuid4().hex}")
    fd = None
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, bytes(_WRITE_CHECK_BYTES))
        # NFS only reports a full disk once the bytes are flushed.
        os.fsync(fd)
    except OSError as exc:
        return exc.errno if exc.errno in FOLDER_WRITE_ERRNOS else None
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
            with contextlib.suppress(OSError):
                os.remove(path)
    return None


def _io_cut_off(returncode: int, stderr_lines: list[str]) -> bool:
    """An I/O error (exit 251) that isn't a GPU error: the video's disk or share, or the working folder, failed."""
    return returncode == FFMPEG_IO_ERROR_EXIT and _was_interrupted(returncode, stderr_lines)


def hwaccel_in(args: Sequence[str]) -> str | None:
    """The GPU decoder an FFmpeg command asks for (``-hwaccel``: ``cuda``, ``vaapi``…), or None for software decode.

    Args:
        args: An FFmpeg command, or the arguments before its ``-i``.

    Returns:
        The value after ``-hwaccel``, or None when there is none.
    """
    for flag, value in itertools.pairwise(args):
        if flag == "-hwaccel":
            return value
    return None


def _fails_on_every_device(rc: int, stderr_lines: list[str], *, stopped_part_way: bool) -> bool:
    """Whether a run that wrote nothing would end the same way on another GPU or the CPU.

    Args:
        rc: The run's exit code.
        stderr_lines: The run's stderr.
        stopped_part_way: A run's frames were discarded, or a run was cut off, so the file can be read.

    Returns:
        True when FFmpeg has no decoder for the video, or couldn't open or parse the file.
    """
    return video_has_no_decoder(stderr_lines) or (
        not stopped_part_way and video_input_unreadable(rc, stderr_lines, frames_written=False)
    )


def _gpu_hand_off(
    rc: int, stderr_lines: list[str], stderr_lines_all: list[str], *, stopped_part_way: bool, hwaccel: str | None
) -> tuple[str, str] | None:
    """Whether a failed GPU run goes to the CPU, and why.

    Args:
        rc: The last run's exit code.
        stderr_lines: The last run's stderr (with ``STALL_WATCHDOG_LINE`` when the watchdog stopped it).
        stderr_lines_all: Every run's stderr.
        stopped_part_way: A run's frames were discarded, or a run was cut off, before this point.
        hwaccel: The GPU decoder the run asked for (``hwaccel_in``).

    Returns:
        ``(kind, reason)`` for the hand-off (``FALLBACK_*``), or None when the app is stopping, when every device
        would fail the same way, or when the failure has no cause known here.
    """
    if is_shutting_down():
        # A stop kills FFmpeg (SIGTERM, exit 143): the app ending, not the GPU failing. The file is dropped unrecorded.
        return None
    if rc != 0 and STALL_WATCHDOG_LINE in stderr_lines:
        return FALLBACK_STALL, f"FFmpeg stopped making progress for {FFMPEG_STALL_TIMEOUT_SEC} s"
    if rc != 0 and GPU_CANT_DECODE_LINE in stderr_lines:
        return FALLBACK_CODEC, "the GPU can't decode this video's codec"
    if _fails_on_every_device(rc, stderr_lines, stopped_part_way=stopped_part_way):
        return None
    should_fallback, reason = classify_cpu_fallback_reason(
        rc,
        stderr_lines,
        stderr_lines_all,
        detect_codec_error=_detect_codec_error,
        detect_hwaccel_runtime_error=_detect_hwaccel_runtime_error,
        is_signal_killed=_is_signal_killed,
    )
    if should_fallback and reason == "codec error":
        return FALLBACK_CODEC, reason
    if _gpu_lacks_the_decoder(rc, stderr_lines, hwaccel, stderr_lines_all):
        return FALLBACK_CODEC, "codec error"
    frames_refused = rc != 0 and any(_FRAMES_REFUSED_PHRASE in line for line in stderr_lines)
    # Judged on the last run's own stderr: a GPU error in an earlier tier's run doesn't make this run's plain 251 one.
    if _io_cut_off(rc, stderr_lines):
        return FALLBACK_IO_ERROR, "I/O error"
    if should_fallback and reason == "hardware accelerator runtime error":
        return FALLBACK_HWACCEL, reason
    # The GPU decoded the frames, so its filter chain failed on them (a 10-bit surface into an 8-bit chain).
    if frames_refused:
        return FALLBACK_HWACCEL, "the GPU's filters couldn't take the decoded frames"
    if should_fallback:
        return FALLBACK_SIGNAL, f"signal kill (signal {exit_signal(rc)})"
    if rc == FFMPEG_SIGNALLED_EXIT:
        return FALLBACK_SIGNAL, f"FFmpeg was stopped by a signal (exit code {rc})"
    if stopped_part_way:
        return FALLBACK_STOPPED_PART_WAY, "GPU run stopped part-way"
    return None


def _gpu_lacks_the_decoder(rc: int, stderr_lines: list[str], hwaccel: str | None, stderr_lines_all: list[str]) -> bool:
    """Whether a GPU run failed because the GPU has no decoder for the video: FFmpeg decoded it in software, without a
    word (ProRes, WMV, DivX 3 on NVIDIA, MPEG-2 4:2:2…) or after the decoder said the GPU lacks the codec or profile
    (``_GPU_LACKS_CODEC_VERDICTS``: VP8, H.264 High 10 or H.263 on NVIDIA, MPEG-4 part 2 on VAAPI…), and the GPU
    scaler refused those frames.

    A normal hand-off to the CPU, and the same on every run: full-frame decode asks the same decoder.

    Args:
        rc: The run's exit code.
        stderr_lines: The run's stderr.
        hwaccel: The GPU decoder the run asked for (``hwaccel_in``).
        stderr_lines_all: Every run's stderr so far, this one's included.

    Returns:
        True for a codec the GPU lacks. False otherwise, and for a driver error in any run: a decoder whose GPU
        set-up failed in the driver falls back to software and ends the same way. FFmpeg's generic set-up failure line
        after the decoder's own verdict isn't one: the verdict says why, as in ``classify_cpu_fallback_reason``. False
        too for a run that asked for no GPU decoder: it decoded in software on purpose, so the GPU filters refusing its
        frames is theirs.
    """
    if rc == 0 or hwaccel is None or not any(_FRAMES_REFUSED_PHRASE in line for line in stderr_lines):
        return False
    stderr_text = " ".join(stderr_lines).lower()
    if any(verdict in stderr_text for verdict in _GPU_LACKS_CODEC_VERDICTS):
        return not _detect_hwaccel_runtime_error(
            [line for line in stderr_lines_all if _HWACCEL_INIT_FAILED not in line.lower()]
        )
    return _decoded_in_software(stderr_lines, hwaccel) and not _detect_hwaccel_runtime_error(stderr_lines_all)


def h264_side_data_twice(rc: int, stderr_lines: list[str]) -> bool:
    """Whether FFmpeg refused an H.264 video's frames for carrying the same side data twice (issue #408).

    A 3D MKV whose H.264 also holds a frame-packing SEI gives each frame two Stereo3D entries, and FFmpeg's filter
    thread ends with "File exists" on every device. Read without the SEI (``STRIP_H264_SEI_BSF``) the frames carry the
    header's entry alone and decode fine: the runner (``create_ffmpeg_runner``) reruns it that way at once, and every
    later run too.

    Args:
        rc: The run's exit code.
        stderr_lines: The run's stderr, with FFmpeg's listing of the input.

    Returns:
        True for such a run of an H.264 video; False otherwise, and when the listing is missing.
    """
    if rc == 0 or not any(line.lstrip().startswith("[vf#") and _SIDE_DATA_TWICE_LINE in line for line in stderr_lines):
        return False
    video = input_video_stream(stderr_lines)
    return video is not None and video.codec == "h264"


def _decoded_in_software(stderr_lines: list[str], hwaccel: str | None) -> bool:
    """Whether FFmpeg decodes this video in software on a GPU worker, told by its codec, profile and pixel format.

    Args:
        stderr_lines: One FFmpeg run's stderr, with FFmpeg's listing of the input.
        hwaccel: The GPU decoder the run asked for (``-hwaccel``); None decodes everything in software.

    Returns:
        True when FFmpeg has no ``hwaccel`` decoder for the input's video (ProRes on CUDA or VAAPI, DivX 3, WMV 7/8,
        H.264 4:2:2 or 4:4:4 on VAAPI), or the video isn't 4:2:0 (MPEG-2 4:2:2, VP9 4:4:4: true of a run whose frames
        the GPU scaler refused, see ``_NOT_4_2_0_PIXEL_FORMAT_RE``); False when it has one, or the listing is missing.
    """
    video = input_video_stream(stderr_lines)
    if video is None:
        return False
    if hwaccel is None or _NOT_4_2_0_PIXEL_FORMAT_RE.match(video.pixel_format or ""):
        return True
    if video.codec == "h264":
        return any(chroma in video.line for chroma in _H264_SOFTWARE_ONLY_CHROMA)
    return video.codec not in _GPU_DECODABLE_CODECS.get(hwaccel, frozenset())


def _without_metadata_tags(stderr_lines: list[str]) -> list[str]:
    """FFmpeg stderr without the container's metadata tags, so an excerpt of its last lines shows the cause.

    A tag block is a ``Metadata:`` line and the tag lines right after it (title, BPS, _STATISTICS_TAGS…).

    Args:
        stderr_lines: FFmpeg stderr lines, stripped.

    Returns:
        The lines that aren't part of a tag block, in order.
    """
    kept: list[str] = []
    in_tag_block = False
    for line in stderr_lines:
        if line == "Metadata:":
            in_tag_block = True
        elif in_tag_block and _METADATA_TAG_RE.match(line):
            continue
        else:
            in_tag_block = False
            kept.append(line)
    return kept


def _extract_ffmpeg_error_summary(stderr_lines: list[str]) -> str:
    """Extract a concise, human-readable error summary from FFmpeg stderr.

    Scans the last lines for the most informative error messages (e.g.
    "Error opening input", "Invalid data found", codec errors) and
    returns the single best line suitable for UI display.

    Args:
        stderr_lines: Full FFmpeg stderr output lines.

    Returns:
        Short error string, or empty string if nothing useful was found.
    """
    if not stderr_lines:
        return ""

    error_keywords = (
        "error",
        "invalid",
        "permission denied",
        "no such file",
        "cannot",
        "failed",
        "unknown",
        "unrecognized",
        "not found",
        "codec",
        "corrupt",
    )

    candidates: list[str] = []
    for line in stderr_lines[-10:]:
        stripped = line.strip()
        if not stripped or SAYS_NOTHING_RE.search(stripped):
            continue
        lower = stripped.lower()
        if not any(kw in lower for kw in error_keywords):
            continue
        # Drop FFmpeg internal address prefixes like "[in#0 @ 0x...]"
        # and demuxer tags like "[matroska,webm @ 0x...]"
        clean = re.sub(r"\[.*?@\s*0x[0-9a-fA-F]+\]\s*", "", stripped).strip()
        if not clean:
            continue
        candidates.append(clean)

    if not candidates:
        return ""

    # Prefer the last line that starts with "Error" — FFmpeg puts the
    # most user-readable summary there (e.g. "Error opening input files:
    # Invalid data found when processing input").
    for candidate in reversed(candidates):
        if candidate.lower().startswith("error"):
            return candidate

    return candidates[-1]


def _save_ffmpeg_failure_log(video_file: str, returncode: int | None, stderr_lines: list[str]) -> None:
    """Save FFmpeg stderr output to a per-file log for post-mortem debugging.

    Files are written to {CONFIG_DIR}/logs/ffmpeg_failures/ with a sanitised
    filename derived from the media path.  Old logs are not cleaned automatically
    — the directory is capped at 500 files (oldest removed first).  A long stderr
    is written as its first and last 200 lines with the count omitted between them.

    Args:
        video_file: Path to the media file that failed.
        returncode: FFmpeg exit code, or None while termination is pending.
        stderr_lines: Complete FFmpeg stderr output lines.

    """
    log_dir = os.path.join(os.environ.get("CONFIG_DIR", "/config"), "logs", "ffmpeg_failures")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        return  # best-effort

    # Build a safe filename from the media basename + timestamp
    base = re.sub(r"[^\w\-.]", "_", os.path.basename(video_file))[-120:]
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(log_dir, f"{timestamp}_{os.getpid()}_{time.monotonic_ns() % 10**6:06d}_{base}.log")

    try:
        exit_diagnosis = (
            "process_exit_pending" if returncode is None else _diagnose_ffmpeg_exit_code(returncode, stderr_lines)
        )
        kept_lines = stderr_lines
        omitted = len(stderr_lines) - 2 * _FAILURE_LOG_EDGE_LINES
        if omitted > 0:
            kept_lines = [
                *stderr_lines[:_FAILURE_LOG_EDGE_LINES],
                f"… {omitted} lines omitted …",
                *stderr_lines[-_FAILURE_LOG_EDGE_LINES:],
            ]
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(f"file: {video_file}\n")
            fh.write(f"exit_code: {returncode}\n")
            fh.write(f"exit_diagnosis: {exit_diagnosis}\n")
            fh.write(f"signal_killed: {None if returncode is None else _is_signal_killed(returncode)}\n")
            fh.write(f"lines: {len(stderr_lines)}\n")
            fh.write("-" * 72 + "\n")
            for line in kept_lines:
                fh.write(line + "\n")
        logger.debug("Saved FFmpeg failure log to {}", log_path)
    except OSError:
        pass  # best-effort

    # Cap directory at 500 files — remove oldest first
    try:
        logs = sorted(
            (os.path.join(log_dir, f) for f in os.listdir(log_dir)),
            key=os.path.getmtime,
        )
        while len(logs) > 500:
            os.remove(logs.pop(0))
    except OSError:
        pass


def _verify_tmp_folder_health(path: str, min_free_mb: int = 512) -> tuple[bool, list[str]]:
    """Verify that a temporary directory is writable and has free space.

    Args:
        path: Temporary directory path to validate.
        min_free_mb: Warning threshold for free disk space in MB.

    Returns:
        Tuple of ``(is_healthy, messages)`` where messages contains warning
        and error diagnostics suitable for logging.

    """
    messages: list[str] = []

    if not path:
        return False, ["Temporary directory path is empty"]

    try:
        os.makedirs(path, exist_ok=True)
    except OSError as error:
        return False, [f"Unable to create temporary directory {path}: {error}"]

    probe_path = os.path.join(path, f".tmp_write_probe_{os.getpid()}_{time.time_ns()}")
    try:
        with open(probe_path, "w", encoding="utf-8") as probe_file:
            probe_file.write("ok")
        os.remove(probe_path)
    except OSError as error:
        try:
            if os.path.exists(probe_path):
                os.remove(probe_path)
        except OSError:
            pass
        return False, [f"Temporary directory is not writable: {path} ({error})"]

    try:
        usage = shutil.disk_usage(path)
        free_mb = usage.free / (1024 * 1024)
        if free_mb < min_free_mb:
            messages.append(f"Temporary directory {path} has low free space ({free_mb:.1f} MB < {min_free_mb} MB)")
    except OSError as error:
        messages.append(f"Unable to read disk usage for temporary directory {path}: {error}")

    return True, messages


def parse_ffmpeg_progress_line(
    line: str,
    total_duration: float | None,
    progress_callback: Callable[[float, float, float | None, str | None, float], None] | None = None,
) -> float | None:
    """Read the video's length or the position from one FFmpeg line, and report a position to the callback.

    Args:
        line: FFmpeg output line to parse.
        total_duration: The video's length in seconds as known so far.
        progress_callback: Called with the percent done, the position and the length in seconds, FFmpeg's speed
            (``"1.23x"``) and the seconds left at that speed. The speed is None while FFmpeg prints ``speed=N/A``
            (a GPU decoder warming up, a very fast run), so the worker keeps showing the last one it had.

    Returns:
        The video's length in seconds: from this line when it states one, else ``total_duration``.
    """
    if "Duration:" in line:
        stated = re.search(r"Duration: (\d{2}):(\d{2}):(\d{2}\.\d{2})", line)
        return _clock_seconds(stated) if stated else total_duration

    position = re.search(r"time=(\d{2}):(\d{2}):(\d{2}\.\d{2})", line)
    if position is None or progress_callback is None:
        return total_duration

    speed_match = re.search(r"speed=\s*([0-9]+\.?[0-9]*|\.[0-9]+)x", line)
    current_time = _clock_seconds(position)
    percent: float = 0
    remaining_time: float = 0
    if total_duration and total_duration > 0:
        # One decimal: a whole percent of a long film moves too rarely to look alive (issue #144).
        percent = min(100.0, round((current_time / total_duration) * 100, 1))
        speed = float(speed_match.group(1)) if speed_match else 0
        remaining_media = max(0, total_duration - current_time)
        remaining_time = remaining_media / speed if speed > 0 else remaining_media
    progress_callback(
        percent, current_time, total_duration, speed_match.group(1) + "x" if speed_match else None, remaining_time
    )
    return total_duration


def _clock_seconds(clock: re.Match[str]) -> float:
    """Seconds of a matched ``HH:MM:SS.ss``."""
    hours, minutes, seconds = clock.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _detect_codec_error(returncode: int, stderr_lines: list[str]) -> bool:
    """Whether a failed run says its decoder can't handle the video's codec.

    Judged line by line: "Could not find codec parameters for stream 2 (Subtitle: ...)" is a warning FFmpeg prints
    about a picture subtitle or an unknown audio track of a file whose video decodes fine, so it counts only about a
    video stream.

    Args:
        returncode: FFmpeg exit code.
        stderr_lines: That run's stderr lines.

    Returns:
        True for a codec or decoder error, by the stderr or by an exit code FFmpeg uses for one.
    """
    for line in stderr_lines:
        said = line.lower()
        if any(pattern in said for pattern in _CODEC_ERROR_PATTERNS):
            return True
        if "could not find codec parameters" in said and "(video:" in said:
            return True
    return returncode in _CODEC_ERROR_EXITS


def _detect_hwaccel_runtime_error(stderr_lines: list[str]) -> bool:
    """Detect GPU hardware accelerator runtime errors in FFmpeg output.

    These errors indicate that the hardware decoder started successfully but
    hit a driver-level failure at runtime (surface sync errors, transfer
    failures, etc.), or that the GPU couldn't start the decode at all (its
    device can't be set up).  They are distinct from codec-not-found errors and
    typically produce non-standard exit codes (e.g. 251).

    Retrying on CPU almost always succeeds because these are driver bugs,
    resource exhaustion, or firmware issues specific to the GPU decode path.

    Args:
        stderr_lines: List of FFmpeg stderr lines

    Returns:
        bool: True if a hardware accelerator runtime error is detected

    """
    if not stderr_lines:
        return False

    stderr_text = " ".join(stderr_lines).lower()

    hwaccel_error_patterns = [
        # VAAPI / VDPAU surface errors
        "failed to sync surface",
        "failed to transfer data to output frame",
        # CUDA-specific decode errors
        "cuda error",
        "cuvid decode error",
        "nv12 to nv12 not supported",
        # QSV / VDPAU / D3D11VA runtime failures
        "hardware accelerator failed",
        "hwaccel initialisation returned error",
        "failed to get hw frames constraints",
        "failed to initialise vaapi connection",
        "failed to create surface",
        # The decoder's GPU device couldn't be set up, so nothing decoded: FFmpeg 7+ says "Hardware device setup failed
        # for decoder", older builds "Device setup failed for decoder on input stream". A running container that lost
        # its GPU (NVML "Unknown Error" after a host daemon-reload) exits 187 after "cuInit(0) failed".
        "device setup failed for decoder",
        # OpenCL filters (Intel and AMD tone-map Dolby Vision Profile 5 in OpenCL); these often end in exit 251. Not a
        # bare "opencl": at -loglevel debug a working run names OpenCL on many lines (platforms, devices, formats).
        "failed to enqueue kernel",
        "cl image",
        "opencl error",
    ]

    if any(pattern in stderr_text for pattern in hwaccel_error_patterns):
        return True

    # Generic AVHWFramesContext failures (VAAPI, CUDA, D3D11VA, QSV). Only a line that also reads as an error counts:
    # at -loglevel debug a working VAAPI run logs "[AVHWFramesContext @ …] Created surface …" for every surface.
    error_words = ("fail", "error", "unable", "cannot", "could not", "unsupported", "invalid")
    return any(
        "avhwframescontext" in line and any(word in line for word in error_words)
        for line in (raw.lower() for raw in stderr_lines)
    )


def _clean_output_images(output_folder: str) -> None:
    """Remove any ``*.jpg`` files in ``output_folder``, silently ignoring
    files that vanish or are unremovable.

    Called at the start of each extraction — and again between FFmpeg retry
    tiers — so a run only ever counts the frames it produced itself, never
    leftovers sitting in the (deterministic) frame-cache slot.
    """
    for img in glob.glob(os.path.join(glob.escape(output_folder), "*.jpg")):
        try:
            os.remove(img)
        except OSError:
            pass


def _video_duration_seconds(media_info) -> float | None:
    """Runtime of the first video track in seconds, or ``None`` when
    MediaInfo didn't report a usable duration.

    MediaInfo reports milliseconds, and returns it as a str on some builds —
    hence the float() rather than trusting the attribute's type.
    """
    try:
        tracks = getattr(media_info, "video_tracks", None) or []
        duration_ms = float(getattr(tracks[0], "duration", 0) or 0) if tracks else 0.0
    except (TypeError, ValueError, IndexError):
        return None
    return duration_ms / 1000.0 if duration_ms > 0 else None


def _expected_frame_count(media_info, interval: float) -> float | None:
    """How many thumbnails a complete run writes: the runtime over the thumbnail interval.

    Args:
        media_info: The file's parsed MediaInfo.
        interval: Seconds between thumbnails.

    Returns:
        The expected count, or ``None`` when the runtime is unknown.
    """
    duration_s = _video_duration_seconds(media_info)
    if duration_s is None or interval <= 0:
        return None
    return duration_s / interval


def _fast_pass_came_up_short(written: int, expected_frames: float | None) -> bool:
    """Whether a keyframe-only pass that exited 0 wrote too few thumbnails to publish (issue #445).

    Short means under ``PUBLISH_MIN_FRAME_RATIO`` of the expected count *and* more than two thumbnails missing: a
    complete fast pass can end a thumbnail or two early (its last keyframe sits before the end), which on a short clip
    is a large share but no reason to decode it again. With no known runtime only one thumbnail or none counts as
    short: a clip that really is shorter than the interval then costs one cheap full decode.

    Args:
        written: Thumbnails the pass wrote.
        expected_frames: Thumbnails the runtime asks for, or ``None`` when the runtime is unknown.

    Returns:
        True when the file should be decoded again in full.
    """
    if not expected_frames:
        return written <= 1
    return written < expected_frames * PUBLISH_MIN_FRAME_RATIO and expected_frames - written > 2


#: The keyframe probe reads the whole file where it can't sample it, so it gets longer than any other. Past this the
#: storage stalled, and the file is decoded in full.
KEYFRAME_PROBE_TIMEOUT_S = 120
#: The end-of-file probe only picks which warning to log, so it gets far less
#: time than the keyframe probe: a stalled read falls back to the generic
#: warning instead of holding a worker. Measured cost is 0.3-5 s.
END_PROBE_TIMEOUT_S = 30


def _ffprobe_output(
    args: list[str], video_file: str, *, ffmpeg_path: str | None, timeout_s: float, what_for: str
) -> str | None:
    """What ffprobe prints about a file, or None when it can't say; never held up much past ``timeout_s``.

    ffprobe stuck in a read on a stalled mount can't be killed until that read returns, and ``subprocess.run`` waits
    for it without a limit. Such a one is left to a reaper thread, so the worker goes on. Unlike the calls in
    ``markers.probe`` this starts one however many are stuck: their caller can put a file off, but a preview made
    without its answer lies on its side or has the wrong colors.

    Args:
        args: ffprobe's arguments, without ``-v`` and the file.
        video_file: The file.
        ffmpeg_path: The FFmpeg that decodes the file; the ffprobe beside it is used (``ffprobe_path_for``).
        timeout_s: How long ffprobe may take.
        what_for: What the answer is for, for the Debug log line that says there is none.

    Returns:
        Its standard output, or None when it is missing, failed or timed out.
    """
    # Every caller has an answer for "ffprobe can't say", so no failure to start or read it may fail the file.
    cant_run = "{}: ffprobe could not run for '{}': {}: {}"
    try:
        proc = subprocess.Popen(
            [ffprobe_path_for(ffmpeg_path), "-v", "error", *args, video_file],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except Exception as exc:
        logger.debug(cant_run, what_for, video_file, type(exc).__name__, exc)
        return None
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        kill_and_collect(proc, what=f"ffprobe reading {os.path.basename(video_file)}", reaper_name=FFPROBE_REAPER)
        logger.debug("{}: ffprobe timed out after {}s for '{}'", what_for, timeout_s, video_file)
        return None
    except Exception as exc:
        proc.kill()
        logger.debug(cant_run, what_for, video_file, type(exc).__name__, exc)
        return None
    if proc.returncode != 0:
        logger.debug(
            "{}: ffprobe exited {} for '{}': {}", what_for, proc.returncode, video_file, (stderr or "").strip()[:200]
        )
        return None
    return stdout


def _probe_video_end_seconds(
    video_file: str, stated_duration_s: float, *, ffmpeg_path: str | None = None
) -> float | None:
    """Return where the file's video really ends, in seconds from its start.

    Seeks to just before the runtime the file states and reads on to the end
    of the file. A complete file answers with packets up to that runtime. A
    file cut short — an interrupted download or copy keeps the header, and
    with it the full runtime — has nothing past the cut, so the read returns
    the last packets before it (measured on a 42 min remux cut at 1.2 GB:
    packets end at 10.5 min, 2.4 s to probe).

    Args:
        video_file: Path to the media file.
        stated_duration_s: The runtime the file claims, in seconds.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used.

    Returns:
        Seconds from the start of the file to its last video packet, or
        ``None`` when ffprobe gives no usable answer.
    """
    try:
        return last_video_time_s(
            video_file,
            ffprobe=ffprobe_path_for(ffmpeg_path),
            from_s=max(0.0, stated_duration_s - 10),
            timeout_s=END_PROBE_TIMEOUT_S,
        )
    except ProbeError as exc:
        logger.debug("end-probe: {}", exc)
        return None


def _warn_if_frame_count_disagrees_with_duration(
    video_file: str,
    output_folder: str,
    image_count: int,
    media_info,
    config: Config,
    cut_short_callback: Callable[[float], None] | None = None,
) -> None:
    """Warn when the thumbnails don't span the movie's actual runtime.

    A BIF's playback timeline is positional: thumbnail *i* is presented at
    ``i * frame_interval``. So ``image_count * interval`` must track the
    source duration, or the scrubber drifts — the failure is silent, and
    surfaces only as previews that lag the playhead.

    This is a backstop, not the fix: the known cause (frames left behind by a
    previous run) is prevented by cleaning the output folder up front. It
    stays because every other route to a wrong count — a partial BIF unpack, a
    truncated extraction — would otherwise ship a wrong-length BIF with
    nothing in the logs to show for it.

    Too few thumbnails from a file whose video stops where the thumbnails do,
    30 s or more before its stated runtime (``is_cut_short``), is the file's fault, not ours: the file
    was cut short, and the warning says so and suggests re-downloading it.
    Every other mismatch is unexplained and asks to be reported.

    Logs only (and tells ``cut_short_callback`` where the video ends, for a cut-short file); a slightly-off count
    is never worth failing an otherwise good preview over.
    """
    duration_s = _video_duration_seconds(media_info)
    if duration_s is None:
        return

    interval = config.plex_bif_frame_interval
    expected = duration_s / interval
    # Two intervals of slack absorbs the usual rounding (fps=…:round=up emits
    # a final frame at the tail) without hiding a real mismatch.
    if expected > 0 and abs(image_count - expected) > 2:
        span_s = image_count * interval
        slack_s = 2 * interval
        video_end_s = (
            _probe_video_end_seconds(video_file, duration_s, ffmpeg_path=config.ffmpeg_path)
            if image_count < expected
            else None
        )
        if video_end_s is not None and is_cut_short(video_end_s, duration_s) and span_s >= video_end_s - slack_s:
            logger.warning(
                "'{}' looks cut short: it says it runs {:.0f} min, but its video stops at {:.0f} min, so its "
                "preview thumbnails stop there too. The download or copy was probably interrupted. "
                "Re-download the file and its previews will be rebuilt.",
                os.path.basename(video_file),
                duration_s / 60,
                video_end_s / 60,
            )
            if cut_short_callback is not None:
                cut_short_callback(video_end_s)
            return
        logger.warning(
            "Preview thumbnails for '{}' span {:.0f} min but the video runs {:.0f} min "
            "({} thumbnails x {}s). Scrubbing would be out of sync. "
            "Please report it with this log line. Frames folder: {}",
            os.path.basename(video_file),
            image_count * interval / 60,
            duration_s / 60,
            image_count,
            interval,
            output_folder,
        )


def _keyframe_probe_window_length(gap_limit: float, anchored: bool = False) -> float:
    """Window length, in seconds, for one sample of the keyframe probe.

    Sized so a file whose keyframes honour ``gap_limit`` always lands at
    least two keyframes inside a window — that's what lets the parser read
    "this window held one keyframe" as "the gap here is larger than the
    window", rather than as a measurement artefact.  It is always longer than
    ``gap_limit``, which also keeps the sparse verdict reachable (the probe
    can never report a gap larger than one window).

    Args:
        gap_limit: Largest keyframe gap the caller would still accept.
        anchored: The container's windows open on a keyframe (see
            :data:`KEYFRAME_PROBE_ANCHORED_FORMATS`), so one gap_limit plus a
            margin is enough.  Otherwise the window must fit two full gaps.

    Returns:
        The window length in seconds.
    """
    if anchored:
        return gap_limit * KEYFRAME_PROBE_ANCHORED_WINDOW_FACTOR
    return max(KEYFRAME_PROBE_WINDOW_MIN_S, gap_limit * KEYFRAME_PROBE_WINDOW_FACTOR)


def _container_format(media_info) -> str | None:
    """MediaInfo's General ``Format`` for the file (``Matroska``, ``MPEG-4``,
    ``MPEG-TS``...), or ``None`` when MediaInfo didn't report one."""
    tracks = getattr(media_info, "general_tracks", None) or []
    fmt = getattr(tracks[0], "format", None) if tracks else None
    return fmt if isinstance(fmt, str) else None


def _keyframe_probe_min_spacing(window_len: float, gap_limit: float, anchored: bool) -> float:
    """Shortest distance between window starts that keeps adjacent windows
    apart, in seconds.

    Args:
        window_len: The window length from :func:`_keyframe_probe_window_length`.
        gap_limit: Largest keyframe gap the caller would still accept.
        anchored: Whether the container's windows open on a keyframe.

    Returns:
        The minimum spacing; a file whose windows would sit closer is scanned
        in full instead.
    """
    if not anchored:
        return window_len * KEYFRAME_PROBE_MIN_SPACING_FACTOR
    # The 3x term is the algebra above.  -read_intervals rounds each start and
    # each length to whole seconds, which at a 1 s interval eats
    # more than that margin, so the rounded term covers both roundings and the
    # one-gap_limit rewind.
    rounded = round(window_len) + window_len + gap_limit + 1.0
    return max(window_len * KEYFRAME_PROBE_ANCHORED_MIN_SPACING_FACTOR, rounded)


def _keyframe_probe_window_starts(duration_s: float, count: int) -> list[float]:
    """Evenly spaced window start offsets across ``duration_s``.

    Starts sit at ``duration * i / (count + 1)``, so the first window never
    begins at 0 and the last starts one spacing before EOF.  The caller only
    samples a file whose spacing is longer than a window
    (:func:`_keyframe_probe_min_spacing`), so the last window ends inside the
    runtime too: one that ran past the end would answer with the file's final
    keyframe rather than nothing, which reads as a false "sparse here" signal.
    """
    return [duration_s * i / (count + 1) for i in range(1, count + 1)]


def _parse_keyframe_times(stdout: str, dts_fallback: bool) -> list[float]:
    """Extract keyframe timestamps from ``ffprobe`` csv output.

    Input rows are ``pts_time,dts_time,flags`` (``-of csv=p=0``); FFprobe
    prints the fields in that order whatever order they were requested in.
    Fields are read by position because a row can carry more after the
    flags: MPEG-TS rows end in a trailing comma (``10.041700,10.008333,K__,``).
    With ``dts_fallback``, a keyframe whose ``pts_time`` is ``N/A`` uses its
    ``dts_time``: AVI keyframes of MPEG-4 Part 2 (Xvid, DivX) carry only DTS,
    and there DTS equals the display time. Any other codec reorders frames, so
    its DTS runs ahead of the display time; such a keyframe is skipped, which
    leaves the probe without a verdict. Rows whose flags lack ``K`` are
    non-key packets; rows with no usable timestamp are skipped.
    """
    kf_times: list[float] = []
    for line in stdout.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 3:
            continue
        pts, dts, flags = parts[0], parts[1], parts[2]
        # FFprobe flags column contains "K" (or "K_", "K__") on keyframe
        # packets and "_" on non-key. Pure "K" substring check is fine.
        if "K" not in flags:
            continue
        for value in (pts, dts) if dts_fallback else (pts,):
            try:
                kf_times.append(float(value))
                break
            except ValueError:
                continue
    return kf_times


def _max_gap_within_windows(kf_times: list[float], window_len: float) -> float | None:
    """Largest keyframe gap in ``kf_times``, ignoring the jumps *between*
    sample windows.

    The probe issues one ffprobe call covering several disjoint windows, so
    consecutive timestamps in the output straddle a window boundary whenever
    they're further apart than a window is long.  Those jumps are an artefact
    of sampling, not keyframe spacing, and must not be measured.

    A window holding fewer than two keyframes means the real gap there is at
    least ``window_len`` (see :func:`_keyframe_probe_window_length`), which is
    always beyond the caller's limit.  The returned value is then a *lower
    bound* rather than the true gap: the fast/slow decision is still correct,
    but the gap quoted in the caller's log line understates reality on that rare
    path (keyframes further apart than a whole window, which is 1.5 or 3 times
    the gap limit by container).

    Timestamps are de-duplicated first.  ``-read_intervals`` seeks to the
    keyframe *preceding* each window start, so when several windows land in
    the same GOP, ffprobe re-emits that one keyframe once per window.  Left
    in, those repeats cluster together (distance 0) and mask the sparse rule:
    a file with 300 s keyframes reported a 0.0 s gap and was cleared for the
    fast path — the one direction that costs a wasted pass rather than time.

    Returns:
        Max gap in seconds, or ``None`` when no window yielded a measurable
        pair and none looked sparse either (i.e. the probe learned nothing).
    """
    if not kf_times:
        return None

    # Round before de-duplicating: the repeats are re-reads of one packet, so
    # they're byte-identical in the output, but rounding costs nothing and
    # guards against a container reporting the same frame at 1 µs of drift.
    ordered = sorted({round(ts, 3) for ts in kf_times})
    clusters: list[list[float]] = [[ordered[0]]]
    for ts in ordered[1:]:
        if ts - clusters[-1][-1] > window_len:
            clusters.append([ts])
        else:
            clusters[-1].append(ts)

    # Any window holding a lone keyframe dominates the answer: clusters split
    # on jumps larger than a window, so every *measured* gap is <= window_len
    # by construction, and the unmeasurable one is larger than all of them.
    if any(len(cluster) < 2 for cluster in clusters):
        return window_len

    gaps = [b - a for cluster in clusters for a, b in zip(cluster, cluster[1:], strict=False)]
    return max(gaps) if gaps else None


def _probe_max_keyframe_gap(
    video_file: str,
    duration_s: float | None = None,
    gap_limit: float | None = None,
    container: str | None = None,
    dts_keyframes: bool = False,
    *,
    ffmpeg_path: str | None = None,
) -> float | None:
    """Return the biggest gap, in seconds, between consecutive keyframes
    on the first video stream — without decoding anything.

    Used by :func:`generate_images` to decide whether
    ``-skip_frame:v nokey`` is safe at the user's configured thumbnail
    interval.  When the largest keyframe gap exceeds the interval, the
    fast keyframe-only decode path produces duplicate thumbnails — the
    fps filter has no fresh input frames to choose from between
    keyframes, so it repeats the previous one across multiple output
    slots (issue #238).

    With ``duration_s`` and ``gap_limit`` known, the file is *sampled*:
    ffprobe seeks to :data:`KEYFRAME_PROBE_WINDOWS` windows spread across
    the runtime and reads only those (discussion #283 — the full-file scan
    this replaced read every byte of the container).  Without them — no
    duration from MediaInfo, or a file too short to sample meaningfully —
    it falls back to scanning the whole file, which is cheap on exactly
    those files.

    Args:
        video_file: Path to the media file.
        duration_s: Runtime in seconds, when known.
        gap_limit: Largest keyframe gap the caller would still accept, used
            to size the sample windows.
        container: MediaInfo's General ``Format``.  A container in
            :data:`KEYFRAME_PROBE_ANCHORED_FORMATS` gets the shorter window.
        dts_keyframes: Read a keyframe's DTS when it has no PTS. Only for
            MPEG-4 Part 2 in AVI, whose DTS is its display time.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used.

    Returns:
        Max keyframe gap in seconds, or ``None`` when the probe could
        not reach a verdict (corrupt headers, ffprobe failure, fewer
        than two keyframes found).  Callers must treat ``None`` as
        "not safe" — better to take the slow path on a quirky file
        than ship a BIF full of duplicate frames.
    """
    window_len: float | None = None
    read_intervals: str | None = None

    if duration_s and gap_limit and duration_s > 0 and gap_limit > 0:
        anchored = container in KEYFRAME_PROBE_ANCHORED_FORMATS
        candidate = _keyframe_probe_window_length(gap_limit, anchored=anchored)
        min_spacing = _keyframe_probe_min_spacing(candidate, gap_limit, anchored)
        # Sampling needs the runtime to be long enough that the windows sit
        # well apart (see _keyframe_probe_min_spacing). Otherwise adjacent
        # windows merge and their boundary reads as a keyframe gap.
        # Short files fall back to the full scan, which is cheap on exactly
        # those files and exact besides.
        if duration_s > (KEYFRAME_PROBE_WINDOWS + 1) * min_spacing:
            window_len = candidate
            starts = _keyframe_probe_window_starts(duration_s, KEYFRAME_PROBE_WINDOWS)
            read_intervals = ",".join(f"{start:.0f}%+{window_len:.0f}" for start in starts)

    args = ["-select_streams", "V:0"]
    if read_intervals:
        args += ["-read_intervals", read_intervals]
    args += ["-show_entries", "packet=pts_time,dts_time,flags", "-of", "csv=p=0"]
    stdout = _ffprobe_output(
        args,
        video_file,
        ffmpeg_path=ffmpeg_path,
        timeout_s=KEYFRAME_PROBE_TIMEOUT_S,
        what_for="keyframe-probe (sampled)" if read_intervals else "keyframe-probe (full scan)",
    )
    if stdout is None:
        return None

    kf_times = _parse_keyframe_times(stdout, dts_fallback=dts_keyframes)

    if window_len is not None:
        # A file holding less video than its container declares (truncated
        # download, bad remux — MediaInfo still reports the header's runtime)
        # lands its last windows past the real content, where ffprobe answers
        # with the file's final keyframe. That reads as sparse spacing, so such
        # a file takes the slow path. Left deliberately alone, without re-measuring
        # the real runtime: nothing distinguishes it from a healthy file whose tail
        # simply has sparse keyframes (long static end credits), and a correction
        # would turn those from a correct "slow" into a wrong "fast". A truncated file
        # yields a short BIF whichever path it takes, and
        # _warn_if_frame_count_disagrees_with_duration is what surfaces that.
        gap = _max_gap_within_windows(kf_times, window_len)
        if gap is None:
            logger.debug(
                "keyframe-probe: sampled {} window(s) of '{}' but found no measurable keyframe pair",
                KEYFRAME_PROBE_WINDOWS,
                video_file,
            )
        return gap

    if len(kf_times) < 2:
        logger.debug("keyframe-probe: full scan of '{}' found {} keyframe(s)", video_file, len(kf_times))
        return None
    return max(b - a for a, b in zip(kf_times, kf_times[1:], strict=False))


def _has_duplicate_thumbnails(output_folder: str, threshold: float = KEYFRAME_DUPLICATE_TOLERANCE) -> bool:
    """Return ``True`` when more than ``threshold`` fraction of the
    ``img-*.jpg`` files in ``output_folder`` are byte-identical to the
    immediately preceding image in lexicographic (== timestamp) order.

    This is the post-extract safety net for the keyframe-probe upfront
    check (issue #238).  When the probe wrongly cleared the fast path
    — typically because the file has mid-file GOP variations the probe
    couldn't see — the resulting frame-pack contains runs of identical
    JPEGs.  A high adjacent-duplicate ratio is the unambiguous signature
    of that bug (legitimate consecutive-identical frames from fade-outs
    or solid colour cuts stay well under the tolerance).  ``threshold``
    defaults to :data:`KEYFRAME_DUPLICATE_TOLERANCE` so this safety net and
    the up-front keyframe probe agree on what counts as "too many".

    Hashing ~7000 JPGs of a 4-hour movie takes ~150 ms on warm cache,
    so this runs unconditionally on every successful fast-path output.
    """
    paths = sorted(glob.glob(os.path.join(glob.escape(output_folder), "img-*.jpg")))
    if len(paths) < 2:
        return False
    dup_pairs = 0
    prev_hash: bytes | None = None
    for p in paths:
        try:
            with open(p, "rb") as f:
                # MD5 used here as a fast byte-identity hash, not for any
                # security property — adjacent JPGs that match byte-for-byte
                # are the bug signature (see issue #238). ``usedforsecurity=
                # False`` tells FIPS / bandit this is non-cryptographic.
                h = hashlib.md5(f.read(), usedforsecurity=False).digest()
        except OSError:
            prev_hash = None
            continue
        if prev_hash is not None and h == prev_hash:
            dup_pairs += 1
        prev_hash = h
    return dup_pairs > len(paths) * threshold


# NVDEC on a Pascal card (a Quadro P5000, driver 580) hands VP9 Profile 2 (10/12-bit) frames back at a quarter of their
# values and FFmpeg reports success, so every thumbnail is green with no red or blue: SDR comes out 0,130,0 and after
# HDR tone mapping red and blue stay under 50 while green never drops below 59. A pixel counts as green-only when red
# and blue are both at most _GREEN_ONLY_MAX_RED_BLUE and green leads them by _GREEN_ONLY_MIN_LEAD; such frames are 99.9%
# green-only. Of 7,900 real thumbnails one came to 98.8% and seven more passed 50%, all far apart, so the first, middle
# and last all have to be; a false alarm costs a CPU rerun.
_GREEN_ONLY_MAX_RED_BLUE = 64
_GREEN_ONLY_MIN_LEAD = 40
_GREEN_ONLY_SHARE = 0.98


def _thumbnails_lost_their_colour(output_folder: str) -> bool:
    """Whether a run's thumbnails came out green-only, as a GPU decoder that lost the colours leaves them.

    Only the first, middle and last thumbnails are read, each at a quarter of its size: all three have to be, so real
    green footage (a forest, a green screen) never counts. A thumbnail that can't be read counts as not green-only.

    Args:
        output_folder: The run's folder of ``img-*.jpg`` thumbnails.

    Returns:
        True when every one read is green-only.
    """
    # Local: only this check needs them, and only once a GPU run has made thumbnails.
    import numpy as np
    from PIL import Image

    paths = sorted(glob.glob(os.path.join(glob.escape(output_folder), "img-*.jpg")))
    if not paths:
        return False
    for path in {paths[0], paths[len(paths) // 2], paths[-1]}:
        try:
            with Image.open(path) as image:
                image.draft("RGB", (image.width // 4, image.height // 4))
                rgb = np.asarray(image.convert("RGB"), dtype=np.int16)
        except (OSError, ValueError):
            return False
        red_or_blue = np.maximum(rgb[..., 0], rgb[..., 2])
        green_only = (red_or_blue <= _GREEN_ONLY_MAX_RED_BLUE) & (rgb[..., 1] >= red_or_blue + _GREEN_ONLY_MIN_LEAD)
        if green_only.mean() < _GREEN_ONLY_SHARE:
            return False
    return True


_FFPROBE_TRANSFER_TO_MEDIAINFO = {
    "smpte2084": "PQ",
    "arib-std-b67": "HLG",
    "bt709": "BT.709",
    "smpte170m": "BT.601",
    "bt470m": "BT.470 System M",
    "bt470bg": "BT.470 System B/G",
    "smpte240m": "SMPTE 240M",
    "iec61966-2-1": "sRGB/sYCC",
}
_FFPROBE_FALLBACK_TIMEOUT_S = 30


def _video_details_from_ffprobe(video_file: str, *, ffmpeg_path: str | None = None) -> dict[str, str]:
    """The length and HDR details of the first video stream, in MediaInfo's field names; empty if ffprobe can't say.

    Args:
        video_file: The file.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used.

    Returns:
        ``Duration`` (ms), ``Transfer_characteristics``, ``HDR_format`` (Dolby Vision) and ``HDR_Format_Profile``, for
        those the file declares.
    """
    answer = _ffprobe_output(
        ["-select_streams", "V:0", "-show_streams", "-show_entries", "format=duration", "-of", "json"],
        video_file,
        ffmpeg_path=ffmpeg_path,
        timeout_s=_FFPROBE_FALLBACK_TIMEOUT_S,
        what_for="video details",
    )
    try:
        data = json.loads(answer or "{}")
        stream = data["streams"][0]
        # A Matroska stream states no length of its own; the container's is the file's longest track.
        length = stream.get("duration") or (data.get("format") or {}).get("duration")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return {}
    details: dict[str, str] = {}
    with contextlib.suppress(TypeError, ValueError):
        if length is not None:
            details["Duration"] = str(round(float(length) * 1000))
    # A curve not in the table (unknown, unspecified, bt2020-10, reserved...) counts as undeclared.
    transfer = _FFPROBE_TRANSFER_TO_MEDIAINFO.get(str(stream.get("color_transfer")))
    for side_data in stream.get("side_data_list") or []:
        if "dv_profile" in side_data:
            details["HDR_format"] = "Dolby Vision"
            try:
                prefix = "dav1" if stream.get("codec_name") == "av1" else "dvhe"
                details["HDR_Format_Profile"] = f"{prefix}.{int(side_data['dv_profile']):02d}"
            except (TypeError, ValueError):
                pass
            # The stream's own curve wins: a Dolby Vision record on a BT.709 stream is SDR.  Only a stream that
            # declares none falls back on the record: Profile 5 (id 0) has no base layer, so no transfer.
            if transfer is None:
                transfer = {1: "PQ", 4: "HLG"}.get(side_data.get("dv_bl_signal_compatibility_id"))
    if transfer:
        details["Transfer_characteristics"] = transfer
    return details


def read_media_info(video_file: str, *, ffmpeg_path: str | None = None, **parse_options: Any) -> MediaInfo:
    """The file's details as MediaInfo reads them; a file it can't read gets its length and HDR details from ffprobe,
    and one warning.

    MediaInfo copies a tag into its XML as it is, so a title holding U+FFFF makes the XML unreadable and pymediainfo
    raises ``ParseError``. FFmpeg reads the file fine, so it is processed on what ffprobe says about its HDR (an HDR
    file is still tone mapped) and its length (its keyframes are sampled, not read from the whole file) rather than
    failed over a tag.

    Args:
        video_file: The file.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used; None for the one on PATH.
        **parse_options: Passed on to ``MediaInfo.parse`` (``parse_speed``).

    Returns:
        The file's details, or a video track holding ffprobe's when MediaInfo's answer can't be read.

    Raises:
        OSError: The file is missing, or the MediaInfo library can't be loaded.
        RuntimeError: MediaInfo couldn't open the file.
    """
    try:
        return MediaInfo.parse(video_file, **parse_options)
    except ET.ParseError as exc:
        logger.warning(
            "MediaInfo couldn't read the details of {} ({}); using what ffprobe says about its length and HDR.",
            video_file,
            exc,
        )
        details = _video_details_from_ffprobe(video_file, ffmpeg_path=ffmpeg_path)
        fields = "".join(f"<{name}>{value}</{name}>" for name, value in details.items())
        return MediaInfo(f'<Mediainfo><File><track type="Video">{fields}</track></File></Mediainfo>')


def display_turn(video_file: str, *, ffmpeg_path: str | None = None) -> str | None:
    """The filters that show the first video stream's frames as FFmpeg shows them on the CPU, from its display matrix
    (a phone's portrait video stored landscape is turned a quarter; a selfie video may be mirrored too).

    Read from ffprobe, not MediaInfo: MediaInfo reads the angle from MP4 and MOV but not from Matroska, and reads a
    mirrored stream as a turn (a mirror image as upside down).

    Args:
        video_file: The file.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used.

    Returns:
        The filters (:func:`display_rotation.rotation_filter`), or None for a stream shown as stored or one ffprobe can't
        read.
    """
    answer = _ffprobe_output(
        ["-select_streams", "V:0", "-show_entries", "stream_side_data=displaymatrix", "-of", "json"],
        video_file,
        ffmpeg_path=ffmpeg_path,
        timeout_s=_FFPROBE_FALLBACK_TIMEOUT_S,
        what_for="display turn",
    )
    try:
        streams = json.loads(answer or "{}").get("streams") or [{}]
        return rotation_filter(display_matrix(streams[0]))
    except (ValueError, AttributeError, TypeError) as exc:
        logger.debug("Couldn't read how {} is shown turned, so it is taken as stored: {}", video_file, exc)
        return None


def is_greyscale_h264(media_info: MediaInfo) -> bool:
    """Whether the video is H.264 in greyscale (4:0:0), as MediaInfo reads it before FFmpeg runs (FFmpeg lists it as
    4:2:0). Intro & Credits frames check it too (``markers.credits.frames``).

    Args:
        media_info: The file's ``MediaInfo.parse`` result.

    Returns:
        True for an AVC video track whose colour space is luma only.
    """
    tracks = media_info.video_tracks
    return bool(tracks) and tracks[0].format == "AVC" and tracks[0].color_space == "Y"


_MPEG4_PART2_CODEC_IDS = frozenset({"XVID", "DIVX", "DX50", "FMP4"})
# MS-MPEG4 (DivX 3 and Microsoft's own v1 to v3) is not MPEG-4 Part 2, though MediaInfo can name it the same.
_MS_MPEG4_CODEC_IDS = frozenset({"DIV1", "DIV2", "DIV3", "DIV4", "MPG4", "MP41", "MP42", "MP43", "COL0", "COL1"})


def _is_avi_container(media_info: MediaInfo) -> bool:
    """Whether MediaInfo reads the file's container as AVI.

    MediaInfo names an OpenDML (large) AVI ``AVI`` too and lists OpenDML in its format profile, so it matches.
    A variant this misses only leaves low_delay and the DTS fallback off, which is the behaviour without them.
    """
    return any(track.format == "AVI" for track in getattr(media_info, "general_tracks", ()))


def is_mpeg4_part2(media_info: MediaInfo) -> bool:
    """Whether the video is MPEG-4 Part 2 (Xvid, DivX), as MediaInfo reads it.

    MediaInfo names the format ``MPEG-4 Visual`` on most such files but leaves the
    FourCC (``xvid``) as the format on some, so the codec ID is checked too. MS-MPEG4
    (DivX 3, ``DIV3`` and ``MP43``) is not MPEG-4 Part 2 and is excluded.

    Args:
        media_info: The file's ``MediaInfo.parse`` result.

    Returns:
        True when the first video track is MPEG-4 Part 2.
    """
    tracks = media_info.video_tracks
    if not tracks:
        return False
    track = tracks[0]
    codec_id = str(track.codec_id or "").upper()
    if codec_id in _MS_MPEG4_CODEC_IDS:
        return False
    return track.format == "MPEG-4 Visual" or codec_id in _MPEG4_PART2_CODEC_IDS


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
    failure, raises :class:`CodecNotSupportedError` so the worker can
    retry the whole item on CPU in-place.

    Args:
        video_file: Path to input video file.
        output_folder: Directory where thumbnail images are written.
        gpu: GPU type (``NVIDIA``/``AMD``/``INTEL``/``WINDOWS_GPU``/``APPLE``) or ``None``.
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
    # CPU's, VideoToolbox's and D3D11VA's), so no other worker pays for the probe. Apple's Dolby Vision Profile 5 run
    # keeps VideoToolbox frames on the GPU and probes the turn itself, below.
    shown_turn = display_turn(video_file, ffmpeg_path=config.ffmpeg_path) if gpu in ("NVIDIA", "INTEL", "AMD") else None
    fps_value = round(1 / config.plex_bif_frame_interval, 6)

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

    # Check if we have HDR Format. Note: Sometimes it can be returned as "None" (string) hence the check for None type or "None" (String)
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
            #    used; QSV/D3D11VA stay on software decode.  See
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
            from ..gpu.vulkan_probe import dv5_no_vulkan_fix, get_vulkan_device_info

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
            use_intel_opencl_dv5_path = (
                gpu == "INTEL" and gpu_device_path is not None and gpu_device_path.startswith("/dev/dri/")
            )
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
    keyframes_without_pts = is_mpeg4_part2(media_info) and _is_avi_container(media_info)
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
        use_libplacebo=use_libplacebo,
        dv5_software_fallback=dv5_software_fallback,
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
        refused = _folder_write_errno(rc, run_stderr, output_folder)
        if refused is not None:
            _clean_output_images(output_folder)
            raise WorkingFolderError(refused, _FOLDER_WRITE_TEXT[refused][0], output_folder)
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
        interval = config.plex_bif_frame_interval
        gap_limit = interval / (1 - KEYFRAME_DUPLICATE_TOLERANCE)
        max_gap = _probe_max_keyframe_gap(
            video_file,
            duration_s=_video_duration_seconds(media_info),
            gap_limit=gap_limit,
            container=_container_format(media_info),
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
    _clean_output_images(output_folder)

    # Set once a run's frames were discarded, or a run was interrupted (stopped from outside: a SIGTERM, SIGINT, SIGHUP
    # or SIGKILL, FFmpeg's 255, the stall watchdog, or an I/O error with no GPU error; see ``_was_interrupted``) whatever
    # it wrote. The libplacebo tiers (NVIDIA's after tonemap_cuda, and software decode) and the DV-safe tier are for runs
    # that ended on the file having written nothing (a filter chain the GPU or file can't take, or a crash), so they're
    # skipped: a DV-safe rerun would turn a stalled disk into a full-length wrong-colour preview. A GPU run goes to the
    # CPU fallback instead; a CPU run fails and is retried later.
    partial_discarded = False
    expected_frames = _expected_frame_count(media_info, config.plex_bif_frame_interval)

    def _count_usable_frames(rc: int, run_stderr: list[str]) -> int:
        """Frames the last FFmpeg run wrote that may be published; a discarded set is deleted and counts as none.

        An interrupted run (``_was_interrupted``) stopped wherever that landed, so its frames are discarded on every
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
        interrupted = _was_interrupted(rc, run_stderr)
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
        _clean_output_images(output_folder)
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
        or _gpu_lacks_the_decoder(rc, stderr_lines, hwaccel_in(last_command), stderr_lines)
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
        _clean_output_images(output_folder)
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
        came_up_short = _fast_pass_came_up_short(written, expected_frames)
        if came_up_short or _has_duplicate_thumbnails(output_folder):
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
            _clean_output_images(output_folder)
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
        _clean_output_images(output_folder)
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
    # NVIDIA Container Runtime an Intel GPU can be invisible to OpenCL ("No matching devices found"): NEO enumerates GPUs
    # through /dev/dri/by-path/, which that runtime fills for NVIDIA cards only.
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
        cause = _extract_ffmpeg_error_summary(stderr_lines) or f"exit code {rc}"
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
        _clean_output_images(output_folder)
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
            _clean_output_images(output_folder)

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
                cut_off = _gpu_hand_off(
                    rc, stderr_lines, stderr_lines_all, stopped_part_way=False, hwaccel=hwaccel_in(last_command)
                )
                disk = cut_off if cut_off and cut_off[0] in (FALLBACK_STALL, FALLBACK_IO_ERROR) else None
                if gpu is not None:
                    # Still failing on GPU even with DV-safe filter -> another GPU or the CPU takes it.
                    _clean_output_images(output_folder)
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
        hand_off = _gpu_hand_off(
            rc, stderr_lines, stderr_lines_all, stopped_part_way=partial_discarded, hwaccel=hwaccel_in(last_command)
        )
        if (
            hand_off is None
            and not is_shutting_down()
            and not _fails_on_every_device(rc, stderr_lines, stopped_part_way=partial_discarded)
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
            _clean_output_images(output_folder)
            # The worker catches this and reruns the file with gpu=None.
            raise CodecNotSupportedError(
                f"GPU processing failed ({fallback_reason}) for {video_file} (exit code {rc})", kind=fallback_kind
            )

    if image_count > 0 and gpu is not None and _thumbnails_lost_their_colour(output_folder):
        logger.info(
            "The GPU decoded {} without its colors (every thumbnail came out green), so its decoder can't handle this "
            "video; another GPU or the CPU makes its thumbnails instead.",
            video_file,
        )
        _clean_output_images(output_folder)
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
            frame_second = frame_no * config.plex_bif_frame_interval
            os.rename(image, os.path.join(output_folder, f"{frame_second:010d}.jpg"))
        image_count = len(glob.glob(os.path.join(glob.escape(output_folder), "*.jpg")))
        # A short set kept from a non-zero exit was already warned about; the drift backstop would call it a bug.
        if rc == 0:
            _warn_if_frame_count_disagrees_with_duration(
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
        # Prefix with server name (when this Config view was derived per-server)
        # so multi-server installs see which server the preview was generated for.
        _server_prefix = f"[{config.server_display_name}] " if getattr(config, "server_display_name", None) else ""
        logger.info(
            "{}{}: made {} thumbnails in {}s on the {}, speed {}{}",
            _server_prefix,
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
        error_summary = NO_DECODER_SUMMARY if no_decoder else _extract_ffmpeg_error_summary(stderr_lines_all)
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
                f"FFmpeg exit {rc} ({_diagnose_ffmpeg_exit_code(rc, stderr_lines, output_folder)}){fallback_suffix}"
                if rc != 0
                else f"0 images{fallback_suffix}"
            )
            if error_summary:
                reason = f"{reason}: {error_summary}"
            if not no_decoder:
                if failed_on_disk is not None:
                    # The simpler chain's run was stopped by the disk, not the file.
                    places = (
                        _io_error_places()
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


def _cleanup_temp_directory(tmp_path: str) -> None:
    """Clean up temporary directory, logging warnings on failure.

    Args:
        tmp_path: Path to temporary directory

    """
    try:
        if os.path.exists(tmp_path):
            logger.debug("Cleaning up temp directory: {}", tmp_path)
            shutil.rmtree(tmp_path)
            logger.debug("Cleaned up temp directory: {}", tmp_path)
        else:
            logger.debug("Temp directory already absent, skipping cleanup: {}", tmp_path)
    except Exception as cleanup_error:
        logger.warning(
            "Couldn't delete the temp folder {}: {}. Delete it by hand if it grows.",
            tmp_path,
            cleanup_error,
        )


# A write updates its temp file's mtime as it goes and finishes in seconds. A temp of the same target untouched for
# this long, or since before this process started (a restart cuts a write off and starts that file again at once),
# was left behind by an interrupted write.
_STALE_BIF_TEMP_SECONDS = 3600
_PROCESS_STARTED = time.time()


def _bif_temp_path(bif_filename: str) -> str:
    """Return the fixed temp path for a BIF, the stem every write adds its own unique part to.

    The unique part keeps concurrent publishers of a shared Plex bundle from removing or replacing one another's
    temp file. The names stay short even when an Emby sidecar approaches the filesystem limit.

    Args:
        bif_filename: The BIF's final path.

    Returns:
        The temporary path beside it.
    """
    folder, name = os.path.split(bif_filename)
    digest = hashlib.sha1(name.encode("utf-8", "surrogateescape"), usedforsecurity=False).hexdigest()[:16]
    return os.path.join(folder, f".{digest}.bif-tmp")


def _remove_leftover_temps(bif_filename: str) -> None:
    """Remove the temp files interrupted writes of this BIF left beside it.

    Nothing else removes them from a Plex bundle. Only regular files named like this target's temps are touched:
    another target's, and a young one another worker may be writing, stay. The fixed name without a unique part is
    one no write uses, so it goes whatever its age.

    Args:
        bif_filename: The BIF's final path.
    """
    fixed_name = _bif_temp_path(bif_filename)
    with contextlib.suppress(OSError):
        os.remove(fixed_name)
    stem = os.path.basename(fixed_name).removesuffix(".bif-tmp")
    unique_name = re.compile(re.escape(stem) + r"\.[0-9a-f]{32}\.bif-tmp")
    stale_before = max(time.time() - _STALE_BIF_TEMP_SECONDS, _PROCESS_STARTED)
    try:
        with os.scandir(os.path.dirname(fixed_name) or ".") as entries:
            temps = [entry for entry in entries if unique_name.fullmatch(entry.name)]
    except OSError as exc:
        logger.debug("Couldn't look for leftover temp files beside {}: {}", bif_filename, exc)
        return
    for temp in temps:
        try:
            info = temp.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= stale_before:
                continue
            os.remove(temp.path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.debug("Couldn't remove the leftover temp file {}: {}", temp.path, exc)
            continue
        logger.info("Removed {}, left by an interrupted preview write", temp.path)


def _keep_owner_and_mode(new_file: str, replaced_file: str) -> None:
    """Give a replacement file the mode and owner of the file it replaces.

    A BIF Plex made itself must stay Plex's. A renamed-in replacement is a new file, so copy them across. A new BIF (nothing
    to replace) keeps the defaults it was created with, as before. Best-effort: a non-root process can't give a
    file away, so it falls back to keeping the group, which is what lets the server read it.

    Args:
        new_file: The freshly written file.
        replaced_file: The path it is about to be renamed over.
    """
    try:
        replaced = os.stat(replaced_file)
    except OSError:
        return
    with contextlib.suppress(OSError):
        os.chmod(new_file, replaced.st_mode & 0o7777)
    if not hasattr(os, "chown"):
        return
    try:
        current = os.stat(new_file)
    except OSError:
        return
    if (current.st_uid, current.st_gid) == (replaced.st_uid, replaced.st_gid):
        return
    try:
        os.chown(new_file, replaced.st_uid, replaced.st_gid)
    except OSError:
        with contextlib.suppress(OSError):
            os.chown(new_file, -1, replaced.st_gid)


class BifConfig(Protocol):
    """The config fields ``generate_bif`` reads; a full :class:`Config` or a small shim both qualify."""

    plex_bif_frame_interval: int
    server_display_name: str | None


@contextlib.contextmanager
def _reading_thumbnails(path: str, images_path: str) -> Iterator[None]:
    """Say once why a thumbnail, or their folder, can't be read; the error still reaches the caller."""
    try:
        yield
    except PermissionError as e:
        logger.error(
            "Can't read {}: permission denied ({}). Check that the user running this app can read {} (in Docker, "
            "check PUID/PGID). The file is skipped. " + JOB_CONTINUES,
            path,
            e,
            images_path,
        )
        raise


def generate_bif(
    bif_filename: str,
    images_path: str,
    config: BifConfig,
    *,
    before_publish: Callable[[], None] | None = None,
) -> None:
    """Build a .bif file from thumbnail images.

    Args:
        bif_filename: Path to output .bif file
        images_path: Directory containing .jpg thumbnail images
        config: Configuration object
        before_publish: Optional source-stability check run after packing,
            immediately before replacement. Raising preserves the old BIF.

    Raises:
        PermissionError: If permission denied accessing files or directories
        ValueError: ``images_path`` holds no thumbnails; nothing is written and the old BIF is kept.

    """
    magic = [0x89, 0x42, 0x49, 0x46, 0x0D, 0x0A, 0x1A, 0x0A]
    version = 0

    with _reading_thumbnails(images_path, images_path):
        images = [img for img in os.listdir(images_path) if os.path.splitext(img)[1] == ".jpg"]
    images.sort()
    if not images:
        # A preview with no thumbnails is worse than the old one: Plex and Emby take it as done.
        raise ValueError(f"no thumbnails in {images_path} to write a preview from")

    # Written beside the target and renamed over it once complete, so a crash or error part-way never leaves a
    # short BIF where Plex/Emby read it.
    _remove_leftover_temps(bif_filename)
    tmp_filename = f"{_bif_temp_path(bif_filename).removesuffix('.bif-tmp')}.{uuid.uuid4().hex}.bif-tmp"
    try:
        # Exclusive creation retains normal 0666/umask permissions.
        f = open(tmp_filename, "xb")
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            logger.error(
                "Can't write the preview file {} ({}). The user running this app needs write access to {}. In "
                "Docker, check that it is mounted read-write and PUID/PGID match the folder's owner. "
                "The file is skipped. " + JOB_CONTINUES,
                bif_filename,
                e.strerror or e,
                os.path.dirname(bif_filename),
            )
        raise

    try:
        with f:
            array.array("B", magic).tofile(f)
            f.write(struct.pack("<I", version))
            f.write(struct.pack("<I", len(images)))
            f.write(struct.pack("<I", 1000 * config.plex_bif_frame_interval))
            array.array("B", [0x00 for x in range(20, 64)]).tofile(f)

            bif_table_size = 8 + (8 * len(images))
            image_index = 64 + bif_table_size
            timestamp = 0

            # Get the length of each image
            for image in images:
                path = os.path.join(images_path, image)
                with _reading_thumbnails(path, images_path):
                    statinfo = os.stat(path)
                f.write(struct.pack("<I", timestamp))
                f.write(struct.pack("<I", image_index))
                timestamp += 1
                image_index += statinfo.st_size

            f.write(struct.pack("<I", 0xFFFFFFFF))
            f.write(struct.pack("<I", image_index))

            # Now copy the images
            for image in images:
                path = os.path.join(images_path, image)
                with _reading_thumbnails(path, images_path), open(path, "rb") as img_file:
                    data = img_file.read()
                f.write(data)
            f.flush()
            try:
                # Without this a power loss soon after can keep the rename and lose the data (a 0-byte BIF).
                os.fsync(f.fileno())
            except OSError as exc:
                logger.debug("fsync failed for {}: {}", tmp_filename, exc)
        _keep_owner_and_mode(tmp_filename, bif_filename)
        if before_publish is not None:
            before_publish()
        os.replace(tmp_filename, bif_filename)
    except BaseException:
        # The target keeps what it had; only the partial write goes.
        with contextlib.suppress(OSError):
            os.remove(tmp_filename)
        raise
    # Server context — destination path encodes the server but the log is silent on it.
    _bif_server_prefix = f"[{config.server_display_name}] " if getattr(config, "server_display_name", None) else ""
    logger.info("{}Wrote preview file {} ({} thumbnails)", _bif_server_prefix, bif_filename, len(images))
