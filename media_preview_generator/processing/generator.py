"""Per-item BIF generator: FFmpeg execution and frame-pack pipeline.

Renamed from ``processing/orchestrator.py`` because this module is *not*
the workflow orchestrator — :mod:`media_preview_generator.jobs.orchestrator`
holds that role (`run_processing` scans libraries and dispatches items
to a worker pool). This module handles the per-item leaf operation:
take a single media file, extract frames via FFmpeg with HDR/HW-decode
support, retry through a 4-tier fallback ladder (skip-frame → libplacebo
(software decode, or NVIDIA after tonemap_cuda) → DV-safe filter → CPU), then
pack the JPGs into a BIF file.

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
import math
import os
import re
import shutil
import signal
import statistics
import struct
import subprocess
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator, Sequence
from enum import Enum
from typing import Any, Literal, NamedTuple, Protocol

from loguru import logger

from ..config import Config
from ..display_rotation import display_matrix, rotation_filter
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
    SEEK_LOOKBACK_S,
    STALL_WATCHDOG_LINE,
    STOPPED_BY_CHECK_LINE,
)
from .filter_chain import (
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
# Deliberately uncapped.  An earlier version clamped this at 60 s, which broke
# the guarantee for large intervals: the probe can never report a gap above
# ``window_len``, so at interval >= 57 (gap_limit 60.6) the fast path could not
# be denied for *any* file, and from interval >= 29 a compliant file could land
# a single keyframe in a window and be falsely slow-decoded.  A long interval
# means long windows; the runtime guard below is what keeps the read bounded,
# by falling back to a full scan when the windows aren't a small slice of it.
KEYFRAME_PROBE_WINDOW_FACTOR = 3.0
KEYFRAME_PROBE_WINDOW_MIN_S = 15.0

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

# Keyframes a little too far apart for the keyframe-only pass (gap_limit < gap <= this many intervals) are extracted by
# seeking to each thumbnail: FFmpeg jumps to the keyframe before the thumbnail's time and decodes forward to it. Each
# thumbnail costs about half a keyframe gap of decoding, so the share of frames decoded is ~gap / (2 * interval): 0.65
# for 13 s keyframes at a 10 s interval, and close to a full decode at this cap, where the per-run overhead tips it.
# Above the cap the file is decoded in full.
KEYFRAME_SEEK_MAX_GAP_FACTOR = 2.0

# Thumbnails per seek run. Every thumbnail is its own FFmpeg input, all open at once: each has its own decoder and
# frame pool (on one shared GPU device) and its own reader on the video, so a run of N reads N places of the file at
# the same time, times the workers running. 4 keeps that to a load a NAS or spinning disk serves without thrashing,
# while FFmpeg's start-up (process, device init, opening the file), a fraction of a second, stays small next to the 4
# half keyframe gaps of decoding it is spread over.
KEYFRAME_SEEK_BATCH_SIZE = 4

# When the probe gave no verdict, the quick pass is watched: once its first this-many thumbnails are written they are
# checked for repeats, and a duplicate-heavy start stops the pass for a full decode instead of finishing a pass whose
# output would be thrown away. A file whose keyframes are too sparse repeats about every other thumbnail.
KEYFRAME_EARLY_CHECK_THUMBNAILS = 20
# ...and at least this many seconds of them, so at a short interval a static intro can't fill the whole window.
KEYFRAME_EARLY_CHECK_MIN_S = 120

# Share of repeats in those first thumbnails that stops the pass. Higher than the whole-run tolerance because a film's
# opening is where a black or logo intro sits: 2 or 3 repeats in 20 come from that, not from sparse keyframes, which
# repeat about half. The whole-run check, which keeps KEYFRAME_DUPLICATE_TOLERANCE, still catches anything milder.
KEYFRAME_EARLY_DUPLICATE_TOLERANCE = 0.25

# How ``generate_images`` extracts frames: the keyframe-only pass, every frame, or seeking to each thumbnail.
ExtractionMode = Literal["full", "keyframe", "seek"]

# FFmpeg's lines when a seek landed past the video's last frame: the output got no frame to encode.
_NO_FRAME_AT_SEEK_PHRASES = ("No filtered frames for output stream", "received no packets")


class ProcessingResult(Enum):
    """Outcome of processing a single media item.

    Used to track what actually happened so callers can distinguish
    real work (GENERATED) from various skip/failure reasons.
    """

    GENERATED = "generated"
    SKIPPED_BIF_EXISTS = "skipped_bif_exists"
    # D13 — distinct from SKIPPED_BIF_EXISTS so the per-file outcome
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
    for line in stderr_lines:
        found = _INPUT_VIDEO_STREAM_RE.match(line)
        if found is not None and "(attached pic)" not in line:
            return not (found.group(1) == "h264" and found.group(2) in ("yuv420p", "yuvj420p"))
    return False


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
# Callbacks are keyed by ``job_id`` so concurrent jobs don't clobber each
# other. Production incident (job ``deea99db``): this was previously a
# single module-level global. A concurrent 5-second job installed its
# callback mid-run, then cleared it on exit, silencing the long-running
# job's callback for the remaining ~127k items. The Files-panel JSONL
# stopped growing after 6 seconds and ~99% of the audit trail was lost.
#
# Dispatch reads the active ``job_id`` from ``_failure_job_id_var`` — the
# same ContextVar ``failure_scope`` uses. Every call site of
# ``_notify_file_result`` already runs inside ``failure_scope(job_id)``
# (worker.py:_process_item for generation and dispatcher.py:_run_check for
# the checking stage), so no caller changes were needed.
#
# The ``""`` bucket keeps the old scope-less API working for unit tests
# that exercise ``_notify_file_result`` directly without wrapping in a
# failure_scope block.
# ---------------------------------------------------------------------------

_file_result_callback_lock = threading.Lock()
_file_result_callbacks: dict[str, Callable[..., Any]] = {}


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
        if callback is None:
            _file_result_callbacks.pop(key, None)
        else:
            _file_result_callbacks[key] = callback


def _notify_file_result(
    file_path: str,
    outcome: "ProcessingResult",
    reason: str = "",
    worker: str = "",
    servers: list[dict] | None = None,
) -> None:
    """Invoke the per-job file-result callback for the active scope.

    Looks up the callback for the thread's current ``failure_scope`` job.
    Scope-less calls (unit tests exercising ``_notify_file_result``
    directly) read from the ``""`` bucket. Runs nothing when no
    callback is registered — matches the old no-op.

    Scoped callers never fall back to ``""`` — that fallback would
    re-introduce the clobber bug (two concurrent jobs both reading one
    shared slot). Each job must register its own callback with an
    explicit ``job_id``.

    ``servers`` carries per-publisher attribution for this file (one entry
    per (server, adapter) the file fanned out to). The Jobs UI uses it to
    show per-server pills on each file row (D9). Each entry is the flat
    dict shape Worker._capture_publishers builds — keys: server_id,
    server_name, server_type, status, message, adapter_name, frame_source.
    """
    if outcome.value == ProcessingResult.FAILED.value and is_shutting_down():
        # FFmpeg dies with the app on a stop; the file is redone when the job is revived on the next start.
        logger.info("Not recording {} as failed: the app is shutting down", file_path)
        return
    key = _failure_job_id_var.get() or ""
    with _file_result_callback_lock:
        cb = _file_result_callbacks.get(key)
    if cb is not None:
        try:
            cb(file_path, outcome.value, reason, worker, servers or [])
        except Exception:
            logger.debug("File result callback error for {}", file_path, exc_info=True)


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

    # Test that native library is available
    MediaInfo.can_parse()
except ImportError:
    logger.error(
        "The pymediainfo package is missing, so the app can't read video metadata and will exit. "
        "With the official Docker image this is a broken build; please report it. "
        "For local development, run: pip install pymediainfo"
    )
    sys.exit(1)
except OSError as e:
    if "libmediainfo" in str(e).lower():
        logger.error(
            "The MediaInfo library is missing, so the app can't read video metadata and will exit. "
            "With the official Docker image this is a broken build; please report it. "
            "For local installs, install MediaInfo with:"
        )
        if sys.platform == "darwin":
            logger.error("  macOS: brew install media-info")
        elif sys.platform.startswith("linux"):
            logger.error("  Ubuntu/Debian: sudo apt-get install mediainfo libmediainfo-dev")
            logger.error("  Fedora/RHEL: sudo dnf install mediainfo mediainfo-devel")
        else:
            logger.error("  See: https://mediaarea.net/en/MediaInfo/Download")
        sys.exit(1)
except Exception:
    logger.exception(
        "Couldn't check the MediaInfo library at startup. Continuing. "
        "If files fail with metadata errors, reinstall MediaInfo."
    )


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

    Known signal exit codes are explicitly mapped. Values greater than 128
    that do not map to known signal exits are treated as non-signal failures
    to avoid misclassifying I/O and runtime errors as signal kills.

    Args:
        returncode: FFmpeg process exit code
        stderr_lines: That run's stderr, when the caller has it. It tells a video no device can decode
            (``no_decoder``) or a file it couldn't open (``bad_input``) from other failures, and exit 251 from a GPU error (``gpu_error``) from a disk's
            (``io_error``). A thumbnail write the folder refused (``folder_write_error``) is told by the exit code
            too.
        output_folder: The folder the run wrote to, so a permission error can be checked against it.

    Returns:
        str: Diagnostic classification string

    """
    if returncode == 0:
        return "success"

    if returncode < 0:
        return f"signal:{abs(returncode)}"

    known_signals = {
        129: "SIGHUP",
        130: "SIGINT",
        137: "SIGKILL",
        143: "SIGTERM",
    }
    if returncode in known_signals:
        return f"signal:{known_signals[returncode]}"

    if _folder_write_errno(returncode, stderr_lines or [], output_folder) is not None:
        return "folder_write_error"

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


def _is_signal_killed(returncode: int) -> bool:
    """Detect if FFmpeg was killed by a known signal."""
    return _diagnose_ffmpeg_exit_code(returncode).startswith("signal:")


def _crash_signal(returncode: int) -> signal.Signals | None:
    """The signal FFmpeg crashed with (SIGSEGV, SIGABRT, SIGBUS, SIGFPE or SIGILL), raw or as a shell's 128+n.

    Args:
        returncode: FFmpeg exit code.

    Returns:
        The crash signal, or None when the code reports no crash.
    """
    for crash in _CRASH_SIGNALS:
        if returncode in (-crash, 128 + crash):
            return crash
    return None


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
    if returncode < 0:
        return _crash_signal(returncode) is None
    return returncode == FFMPEG_SIGNALLED_EXIT or _is_signal_killed(returncode)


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
        ``(kind, reason)`` for the hand-off (``FALLBACK_*``), or None when the CPU wouldn't do better.
    """
    if rc != 0 and STALL_WATCHDOG_LINE in stderr_lines:
        return FALLBACK_STALL, f"FFmpeg stopped making progress for {FFMPEG_STALL_TIMEOUT_SEC} s"
    if rc != 0 and GPU_CANT_DECODE_LINE in stderr_lines:
        return FALLBACK_CODEC, "the GPU can't decode this video's codec"
    if video_has_no_decoder(stderr_lines) or (
        not stopped_part_way and video_input_unreadable(rc, stderr_lines, frames_written=False)
    ):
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
        return FALLBACK_SIGNAL, reason or "signal kill"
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
    for line in stderr_lines:
        found = _INPUT_VIDEO_STREAM_RE.match(line)
        if found is not None and "(attached pic)" not in line:
            return found.group(1) == "h264"
    return False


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
    for line in stderr_lines:
        found = _INPUT_VIDEO_STREAM_RE.match(line)
        if found is None or "(attached pic)" in line:
            continue
        codec = found.group(1)
        if hwaccel is None or _NOT_4_2_0_PIXEL_FORMAT_RE.match(found.group(2) or ""):
            return True
        if codec == "h264":
            return any(chroma in line for chroma in _H264_SOFTWARE_ONLY_CHROMA)
        return codec not in _GPU_DECODABLE_CODECS.get(hwaccel, frozenset())
    return False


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


def parse_ffmpeg_progress_line(line: str, total_duration: float | None, progress_callback=None) -> float | None:
    """Parse a single FFmpeg progress line and call progress callback if provided.

    Args:
        line: FFmpeg output line to parse
        total_duration: Total video duration in seconds
        progress_callback: Callback function for progress updates

    """
    # Parse duration
    if "Duration:" in line:
        duration_match = re.search(r"Duration: (\d{2}):(\d{2}):(\d{2}\.\d{2})", line)
        if duration_match:
            hours, minutes, seconds = duration_match.groups()
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        return total_duration

    # Parse FFmpeg progress line with all data
    elif "time=" in line:
        # Extract all FFmpeg data fields
        frame_match = re.search(r"frame=\s*(\d+)", line)
        fps_match = re.search(r"fps=\s*([0-9.]+)", line)
        q_match = re.search(r"q=([0-9.]+)", line)
        size_match = re.search(r"size=\s*(\d+)kB", line)
        time_match = re.search(r"time=(\d{2}):(\d{2}):(\d{2}\.\d{2})", line)
        bitrate_match = re.search(r"bitrate=\s*([0-9.]+)kbits/s", line)
        speed_match = re.search(r"speed=\s*([0-9]+\.?[0-9]*|\.[0-9]+)x", line)

        # Extract values
        frame = int(frame_match.group(1)) if frame_match else 0
        fps = float(fps_match.group(1)) if fps_match else 0
        q = float(q_match.group(1)) if q_match else 0
        size = int(size_match.group(1)) if size_match else 0
        bitrate = float(bitrate_match.group(1)) if bitrate_match else 0
        speed = speed_match.group(1) + "x" if speed_match else None

        if time_match:
            hours, minutes, seconds = time_match.groups()
            current_time = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
            time_str = f"{hours}:{minutes}:{seconds}"

            # Update progress (1 decimal place for UI; Issue #144)
            progress_percent: float = 0
            if total_duration and total_duration > 0:
                progress_percent = min(100.0, round((current_time / total_duration) * 100, 1))

            # Calculate remaining wall-clock time using ffmpeg speed
            remaining_time: float = 0
            if total_duration and total_duration > 0 and current_time < total_duration:
                remaining_media = total_duration - current_time
                speed_val = float(speed_match.group(1)) if speed_match else 0
                remaining_time = remaining_media / speed_val if speed_val > 0 else remaining_media

            # Call progress callback with all FFmpeg data.
            #
            # Pass speed as ``None`` (not "0.0x") when FFmpeg emitted
            # ``speed=N/A`` — common during hwaccel warm-up and on very
            # fast runs where FFmpeg's measurement window can't resolve
            # a number. The downstream worker keeps its last-known-good
            # speed when the callback receives None; substituting "0.0x"
            # here would clobber that and freeze the UI display at 0.0x
            # for the rest of the run.
            if progress_callback:
                progress_callback(
                    progress_percent,
                    current_time,
                    total_duration,
                    speed,
                    remaining_time,
                    frame,
                    fps,
                    q,
                    size,
                    time_str,
                    bitrate,
                )

    return total_duration


def _detect_codec_error(returncode: int, stderr_lines: list[str]) -> bool:
    """Detect if FFmpeg failure is due to unsupported codec/hardware decoder error.

    Checks exit codes and stderr patterns to identify codec-related errors.
    Based on FFmpeg documentation: exit code -22 (EINVAL) and 69 (max error rate)
    are common for unsupported codecs, but stderr parsing is more reliable.

    Args:
        returncode: FFmpeg exit code
        stderr_lines: List of stderr output lines (case-insensitive matching)

    Returns:
        bool: True if codec/decoder error detected, False otherwise

    """
    # Combine all stderr lines into a single lowercase string for pattern matching
    stderr_text = " ".join(stderr_lines).lower()

    # Pattern list for codec/decoder errors (based on FFmpeg documentation and common error messages)
    # Focus ONLY on errors that indicate the codec is not supported by the hardware decoder
    # Avoid patterns that could indicate other issues (corruption, memory, permissions, etc.)
    codec_error_patterns = [
        # Specific decoder errors (indicate codec not available for hardware decoder)
        "no decoder for",
        "unknown decoder",
        "decoder not found",
        "could not find codec",
        # Hardware decoder specific errors (clearly indicate hardware decoder limitations)
        "hardware decoder not found",
        "hardware decoder unavailable",
        "hwaccel decoder not found",
        "hwaccel decoder unavailable",
        # The GPU decoder's own verdicts. FFmpeg prints the generic "hwaccel initialisation returned error" right after
        # them, so they have to win over that driver error.
        *_GPU_LACKS_CODEC_VERDICTS,
        # Generic codec errors (check these carefully - only in GPU context after failure)
        "unsupported codec",
        "codec not supported",
    ]

    # Check for codec error patterns in stderr (primary detection method)
    for pattern in codec_error_patterns:
        if pattern in stderr_text:
            return True

    # Check exit codes that may indicate codec issues
    # -22 (EINVAL) - invalid argument, often codec-related
    # 234 (wrapped -22 on Unix systems)
    # 69 (max error rate) - FFmpeg hits error rate limit, often due to decode failures
    # 1 (generic error) when combined with codec error patterns in stderr
    # Note: We check returncode != 0 to avoid false positives on success
    if returncode != 0:
        # Primary codes for codec errors
        if returncode in [-22, 234, 69]:
            return True
        # For other non-zero codes, rely on stderr patterns (already checked above)

    return False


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


def _seek_thumbnail_times(duration_s: float, interval: float) -> list[float]:
    """The times of the thumbnails ``build_fps_filter`` picks, for seek mode to seek to.

    The fps filter (``round=up``, ``start_time=0``) writes thumbnail *k*, the last frame at or before ``k * interval``,
    for every mark before the end of the video (its last frame's time plus that frame's duration): a runtime of 25 s at
    10 s gives 0, 10 and 20; 30 s gives the same three; 30.03 s (29.97 fps, last frame at 29.997 s) adds 30, which
    shows that last frame. So the count is the runtime over the interval, rounded up. A stated runtime past the end of
    the video can add a mark with no frame; seek mode drops that one (see ``generate_images``).

    Args:
        duration_s: The video's runtime in seconds.
        interval: Seconds between thumbnails.

    Returns:
        The thumbnail times in seconds, at least one.
    """
    # The small margin keeps a runtime that is a whole number of intervals (30.000 s at 10 s) from rounding up through
    # float error.
    count = max(1, math.ceil(duration_s / interval - 1e-9))
    return [k * interval for k in range(count)]


# MediaInfo's container names for MPEG transport streams (.ts, and Blu-ray's .m2ts as BDAV), whatever the extension.
# FFmpeg's input -ss in one lands on the keyframe after the time, not before, so seek mode would shift thumbnails.
_TRANSPORT_STREAM_FORMATS = frozenset({"MPEG-TS", "BDAV"})

# Seek mode's frame-rate check reads this many seconds of packets at the start and at a few points through the file.
SEEK_RATE_SAMPLE_S = 3
SEEK_RATE_SAMPLE_POINTS = (0.2, 0.4, 0.6, 0.8)
# Two frames this far apart or more are in different sample windows, not a gap in the video.
_SEEK_SAMPLE_BOUNDARY_S = 2.0
# A frame gap this far off the usual one (as a share of it) means the frame rate varies. Matroska stores times in
# milliseconds, so 23.976 fps reads as 41 and 42 ms gaps, well inside it.
_SEEK_RATE_TOLERANCE = 0.25


def _is_transport_stream(media_info) -> bool:
    """Whether MediaInfo reads the file as an MPEG transport stream (``_TRANSPORT_STREAM_FORMATS``)."""
    tracks = getattr(media_info, "general_tracks", None) or []
    return bool(tracks) and getattr(tracks[0], "format", None) in _TRANSPORT_STREAM_FORMATS


def _seek_inexact_reason(video_file: str, media_info, interval: float) -> str | None:
    """Why seek mode wouldn't pick the frames a full decode picks for this file, or None when it would.

    Seek mode starts each input ``SEEK_LOOKBACK_S`` before its thumbnail and lets the fps filter pick from there,
    which matches a full decode on a steady frame rate of 2 fps or more (a frame at least every ``SEEK_LOOKBACK_S``). A
    variable or slower one is left to the full decode, as is video whose first frame comes more than one interval
    after the file's start (the full decode fills those marks with copies of it), or late enough that the full
    decode's marks, which run to the video's end, include one more than the runtime alone gives
    (``_seek_thumbnail_times``). ffprobe reads the packet times of a few short windows, nothing is decoded.

    Args:
        video_file: Path to the media file.
        media_info: The file's parsed MediaInfo.
        interval: Seconds between thumbnails.

    Returns:
        The reason, for the log, or None.
    """
    tracks = getattr(media_info, "video_tracks", None) or []
    if tracks and getattr(tracks[0], "frame_rate_mode", None) == "VFR":
        return "its frame rate varies"
    duration_s = _video_duration_seconds(media_info) or 0.0
    starts = [0.0, *(duration_s * point for point in SEEK_RATE_SAMPLE_POINTS)]
    read_intervals = ",".join(f"{start:.0f}%+{SEEK_RATE_SAMPLE_S}" for start in starts)
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-read_intervals",
        read_intervals,
        "-show_entries",
        "packet=pts_time:format=start_time",
        "-of",
        "json",
        video_file,
    ]
    unreadable = "ffprobe couldn't read its frame times"
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=END_PROBE_TIMEOUT_S, check=False)
        data = json.loads(proc.stdout or "{}") if proc.returncode == 0 else None
    except (subprocess.SubprocessError, OSError, ValueError):
        return unreadable
    if not isinstance(data, dict):
        return unreadable
    times: list[float] = []
    for packet in data.get("packets") or []:
        try:
            times.append(float(packet["pts_time"]))
        except (KeyError, TypeError, ValueError):
            continue
    times = sorted(set(times))
    if len(times) < 2:
        return unreadable
    try:
        start_s = float((data.get("format") or {}).get("start_time") or 0)
    except (TypeError, ValueError):
        start_s = 0.0
    video_start_s = times[0] - start_s
    if video_start_s > interval:
        return f"its video starts {video_start_s:.1f}s in"
    if duration_s > 0 and len(_seek_thumbnail_times(duration_s + max(0.0, video_start_s), interval)) != len(
        _seek_thumbnail_times(duration_s, interval)
    ):
        return f"its video starts {video_start_s:.1f}s in, which adds a thumbnail at its end"
    gaps = [b - a for a, b in itertools.pairwise(times) if b - a < _SEEK_SAMPLE_BOUNDARY_S]
    if not gaps or statistics.median(gaps) > SEEK_LOOKBACK_S:
        return "its frame rate is under 2 fps"
    usual = statistics.median(gaps)
    if any(abs(gap - usual) > usual * _SEEK_RATE_TOLERANCE for gap in gaps):
        return "its frame rate varies"
    return None


def _seek_possible(media_info, path_kind: str, *, keyframe_pass: bool) -> bool:
    """Whether seek mode can run on the file at all, before any probe.

    Seek mode reruns the plain chain once per thumbnail, so it needs the runtime and a chain that holds no state from
    frame to frame: not the tone-mapped HDR chain, and not Dolby Vision profile 5 (``keyframe_pass`` False). Nor an
    MPEG transport stream, where input -ss lands after the time (``_TRANSPORT_STREAM_FORMATS``).
    """
    return (
        keyframe_pass
        and path_kind == "sdr"
        and _video_duration_seconds(media_info) is not None
        and not _is_transport_stream(media_info)
    )


class ModeChoice(NamedTuple):
    """How ``choose_extraction_mode`` would extract a file, and what it measured."""

    mode: ExtractionMode
    # The keyframe probe's largest gap; None when it gave no verdict (the keyframe pass runs and is watched).
    max_gap: float | None
    # The largest gap the keyframe pass accepts.
    gap_limit: float
    # Why seek mode was ruled out for a gap in its range (``_seek_inexact_reason``).
    seek_inexact: str | None = None


def choose_extraction_mode(
    video_file: str, media_info, interval: float, *, keyframe_pass: bool, path_kind: str
) -> ModeChoice:
    """Pick the extraction mode ``generate_images`` runs first, probing the file's keyframes.

    The keyframe pass when the largest keyframe gap is within ``interval / (1 - KEYFRAME_DUPLICATE_TOLERANCE)`` or the
    probe gives no verdict; seek mode for a gap up to ``KEYFRAME_SEEK_MAX_GAP_FACTOR`` intervals on a file seeking
    matches (``_seek_possible``, ``_seek_inexact_reason``); a full decode otherwise.

    Issue #256: the comparison is not a strict ``> interval``. Keyframe spacing is rarely an exact multiple of the
    interval, so a file with 10.4 s keyframes at a 10 s interval would otherwise slow-decode in full to avoid ~4%
    duplicate frames. The limit is where the duplicate fraction ``(1 - interval / gap)`` reaches the tolerance, the
    post-extract duplicate check's threshold.

    Issue #238: with keyframes further apart than the interval, ``-skip_frame:v nokey`` leaves the fps filter no fresh
    frame for some marks, so it repeats the last keyframe. The probe samples windows across the runtime (discussion
    #283); a sparse stretch between two windows lands in the post-extract duplicate check, so a miss costs one wasted
    keyframe pass, never a wrong preview.

    Args:
        video_file: Path to the media file.
        media_info: The file's parsed MediaInfo.
        interval: Seconds between thumbnails.
        keyframe_pass: Whether the file's chain allows the keyframe pass at all (not Dolby Vision profile 5).
        path_kind: The filter chain the file takes (``sdr`` for the plain chain).

    Returns:
        The mode and the probe's measurements.
    """
    gap_limit = interval / (1 - KEYFRAME_DUPLICATE_TOLERANCE)
    if not keyframe_pass:
        return ModeChoice("full", None, gap_limit)
    max_gap = _probe_max_keyframe_gap(video_file, duration_s=_video_duration_seconds(media_info), gap_limit=gap_limit)
    if max_gap is None or max_gap <= gap_limit:
        return ModeChoice("keyframe", max_gap, gap_limit)
    if max_gap <= interval * KEYFRAME_SEEK_MAX_GAP_FACTOR and _seek_possible(
        media_info, path_kind, keyframe_pass=keyframe_pass
    ):
        inexact = _seek_inexact_reason(video_file, media_info, interval)
        return ModeChoice("seek" if inexact is None else "full", max_gap, gap_limit, inexact)
    return ModeChoice("full", max_gap, gap_limit)


# The line ``generate_images`` adds to a seek run's stderr when it exited 0 without writing all its thumbnails.
SEEK_SHORT_LINE = "[media_preview_generator] A seek run exited 0 but came up short"


def _missing_seek_thumbnails(output_folder: str, first_number: int, count: int) -> int:
    """How many of ``img-<first_number>`` to ``img-<first_number + count - 1>`` a seek run left unwritten."""
    names = (
        os.path.join(output_folder, f"img-{number:06d}.jpg") for number in range(first_number, first_number + count)
    )
    return sum(1 for name in names if not os.path.isfile(name))


def _no_frame_at_seek(stderr_lines: list[str]) -> bool:
    """Whether a seek run failed only because a seek landed past the video's last frame."""
    return any(phrase in line for line in stderr_lines for phrase in _NO_FRAME_AT_SEEK_PHRASES)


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


#: The end-of-file probe only picks which warning to log, so it gets far less
#: time than the keyframe probe: a stalled read falls back to the generic
#: warning instead of holding a worker. Measured cost is 0.3-5 s.
END_PROBE_TIMEOUT_S = 30


def _probe_video_end_seconds(video_file: str, stated_duration_s: float) -> float | None:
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

    Returns:
        Seconds from the start of the file to its last video packet, or
        ``None`` when ffprobe gives no usable answer.
    """
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-read_intervals",
        f"{max(0.0, stated_duration_s - 10):.0f}%",
        "-show_entries",
        "packet=pts_time:format=start_time",
        "-of",
        "json",
        video_file,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=END_PROBE_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        logger.debug("end-probe: timed out after {}s for '{}'", END_PROBE_TIMEOUT_S, video_file)
        return None
    except (subprocess.SubprocessError, OSError) as exc:
        logger.debug("end-probe: ffprobe could not run for '{}': {}", video_file, exc)
        return None
    if proc.returncode != 0:
        logger.debug("end-probe: ffprobe exited {} for '{}'", proc.returncode, video_file)
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return None

    times: list[float] = []
    for packet in data.get("packets") or []:
        try:
            times.append(float(packet["pts_time"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not times:
        return None
    try:
        start_s = float((data.get("format") or {}).get("start_time") or 0)
    except (TypeError, ValueError):
        start_s = 0.0
    return max(times) - start_s


def _warn_if_frame_count_disagrees_with_duration(
    video_file: str,
    output_folder: str,
    image_count: int,
    media_info,
    config: Config,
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
    well before its stated runtime, is the file's fault, not ours: the file
    was cut short, and the warning says so and suggests re-downloading it.
    Every other mismatch is unexplained and asks to be reported.

    Logs only; a slightly-off count is never worth failing an otherwise good
    preview over.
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
        video_end_s = _probe_video_end_seconds(video_file, duration_s) if image_count < expected else None
        if video_end_s is not None and video_end_s < duration_s - slack_s and span_s >= video_end_s - slack_s:
            logger.warning(
                "'{}' looks cut short: it says it runs {:.0f} min, but its video stops at {:.0f} min, so its "
                "preview thumbnails stop there too. The download or copy was probably interrupted. "
                "Re-download the file and its previews will be rebuilt.",
                os.path.basename(video_file),
                duration_s / 60,
                video_end_s / 60,
            )
            return
        logger.warning(
            "Preview thumbnails for '{}' span {:.0f} min but the video runs {:.0f} min "
            "({} thumbnails x {}s). Plex scrubbing would be out of sync. "
            "Please report it with this log line. Frames folder: {}",
            os.path.basename(video_file),
            image_count * interval / 60,
            duration_s / 60,
            image_count,
            interval,
            output_folder,
        )


def _keyframe_probe_window_length(gap_limit: float) -> float:
    """Window length, in seconds, for one sample of the keyframe probe.

    Sized so a file whose keyframes honour ``gap_limit`` always lands at
    least two keyframes inside a window — that's what lets the parser read
    "this window held one keyframe" as "the gap here is larger than the
    window", rather than as a measurement artefact.  The result is therefore
    always ``>= 2 * gap_limit``, which also keeps the sparse verdict
    reachable (the probe can never report a gap larger than one window).
    """
    return max(KEYFRAME_PROBE_WINDOW_MIN_S, gap_limit * KEYFRAME_PROBE_WINDOW_FACTOR)


def _keyframe_probe_window_starts(duration_s: float, window_len: float, count: int) -> list[float]:
    """Evenly spaced window start offsets across ``duration_s``.

    Starts sit at ``duration * i / (count + 1)``, so the first window never
    begins at 0 and the last always ends before EOF — a window that ran past
    the end answers with the file's final keyframe rather than nothing, which
    reads as a false "sparse here" signal.
    """
    return [duration_s * i / (count + 1) for i in range(1, count + 1)]


def _parse_keyframe_times(stdout: str) -> list[float]:
    """Extract keyframe presentation timestamps from ``ffprobe`` csv output.

    Input rows are ``pts_time,flags`` (``-of csv=p=0``).  Rows whose flags
    lack ``K`` are non-key packets; rows with an unparseable timestamp
    (``N/A`` on a stream carrying only DTS) are skipped rather than fatal.
    """
    kf_times: list[float] = []
    for line in stdout.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2:
            continue
        flags = parts[-1]
        # FFprobe flags column contains "K" (or "K_", "K__") on keyframe
        # packets and "_" on non-key. Pure "K" substring check is fine.
        if "K" not in flags:
            continue
        try:
            kf_times.append(float(parts[0]))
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
    but the gap quoted in the caller's WARN understates reality on that rare
    path (a file whose keyframes are 3x sparser than the thumbnail interval).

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
        candidate = _keyframe_probe_window_length(gap_limit)
        # Sampling needs the runtime to be long enough that the windows sit
        # well apart (see KEYFRAME_PROBE_MIN_SPACING_FACTOR) — otherwise
        # adjacent windows merge and their boundary reads as a keyframe gap.
        # Short files fall back to the full scan, which is cheap on exactly
        # those files and exact besides.
        if duration_s > candidate * (KEYFRAME_PROBE_WINDOWS + 1) * KEYFRAME_PROBE_MIN_SPACING_FACTOR:
            window_len = candidate
            starts = _keyframe_probe_window_starts(duration_s, window_len, KEYFRAME_PROBE_WINDOWS)
            read_intervals = ",".join(f"{start:.0f}%+{window_len:.0f}" for start in starts)

    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0"]
    if read_intervals:
        cmd += ["-read_intervals", read_intervals]
    cmd += ["-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", video_file]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        # Distinct from the generic failure below: a sampled probe timing out
        # means the storage stalled, not that the file is odd. Discussion #283
        # was exactly this, misread as "quirky file" for want of this line.
        logger.debug("keyframe-probe: timed out after 120s for '{}' (sampled={})", video_file, bool(read_intervals))
        return None
    except (subprocess.SubprocessError, OSError) as exc:
        logger.debug("keyframe-probe: ffprobe could not run for '{}': {}", video_file, exc)
        return None
    if proc.returncode != 0:
        logger.debug(
            "keyframe-probe: ffprobe exited {} for '{}': {}",
            proc.returncode,
            video_file,
            (proc.stderr or "").strip()[:200],
        )
        return None

    kf_times = _parse_keyframe_times(proc.stdout)

    if window_len is not None:
        # A file holding less video than its container declares (truncated
        # download, bad remux — MediaInfo still reports the header's runtime)
        # lands its last windows past the real content, where ffprobe answers
        # with the file's final keyframe. That reads as sparse spacing, so such
        # a file takes the slow path. Left deliberately alone: detecting it and
        # re-measuring the real runtime was implemented and reverted, because
        # nothing distinguishes it from a healthy file whose tail simply has
        # sparse keyframes (long static end credits), and the correction turned
        # those from a correct "slow" into a wrong "fast". A truncated file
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
    return _duplicate_heavy(sorted(glob.glob(os.path.join(glob.escape(output_folder), "img-*.jpg"))), threshold)


def _early_check_thumbnails(interval: float) -> int:
    """How many thumbnails the early duplicate check judges: ``KEYFRAME_EARLY_CHECK_THUMBNAILS``, or more at an interval
    so short that those cover less than ``KEYFRAME_EARLY_CHECK_MIN_S``."""
    return max(KEYFRAME_EARLY_CHECK_THUMBNAILS, math.ceil(KEYFRAME_EARLY_CHECK_MIN_S / interval))


def _first_thumbnails_repeat(output_folder: str, count: int) -> bool | None:
    """Whether the first ``count`` thumbnails of a pass still running are duplicate-heavy.

    Judged only once thumbnail ``count + 1`` exists: FFmpeg finishes each file before it starts the next, so the
    first ``count`` are then complete.

    Args:
        output_folder: The folder the pass writes ``img-*.jpg`` into.
        count: How many thumbnails to judge (``_early_check_thumbnails``).

    Returns:
        ``None`` while fewer than ``count + 1`` thumbnails exist, else whether the first ``count`` repeat more than
        ``KEYFRAME_EARLY_DUPLICATE_TOLERANCE`` allows.
    """
    paths = sorted(glob.glob(os.path.join(glob.escape(output_folder), "img-*.jpg")))
    if len(paths) <= count:
        return None
    return _duplicate_heavy(paths[:count], KEYFRAME_EARLY_DUPLICATE_TOLERANCE)


def _duplicate_heavy(paths: list[str], threshold: float) -> bool:
    """Whether more than ``threshold`` of ``paths`` are byte-identical to the one before them."""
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
# green-only. Of 7,900 real thumbnails (lab films, Green Lantern, Avatar, The Matrix, Wicked...) one came to 98.8% and
# seven more passed 50%, all far apart, so the first, middle and last all have to be; a false alarm costs a CPU rerun.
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


def _video_details_from_ffprobe(video_file: str) -> dict[str, str]:
    """The HDR details of the first video stream, in MediaInfo's field names; empty if ffprobe can't say.

    Args:
        video_file: The file.

    Returns:
        ``Transfer_characteristics``, ``HDR_format`` (Dolby Vision) and ``HDR_Format_Profile``, for those the stream
        declares.
    """
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json", video_file]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_FFPROBE_FALLBACK_TIMEOUT_S, check=False)
        stream = json.loads(proc.stdout or "{}")["streams"][0]
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, IndexError, TypeError):
        return {}
    details: dict[str, str] = {}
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


def read_media_info(video_file: str, **parse_options: Any) -> MediaInfo:
    """The file's details as MediaInfo reads them; a file it can't read gets its HDR details from ffprobe, and one
    warning.

    MediaInfo copies a tag into its XML as it is, so a title holding U+FFFF makes the XML unreadable and pymediainfo
    raises ``ParseError``. FFmpeg reads the file fine, so it is processed on what ffprobe says about its HDR (an HDR
    file is still tone mapped) rather than failed over a tag.

    Args:
        video_file: The file.
        **parse_options: Passed on to ``MediaInfo.parse`` (``parse_speed``).

    Returns:
        The file's details, or a video track holding ffprobe's HDR details when MediaInfo's answer can't be read.

    Raises:
        OSError: The file is missing, or the MediaInfo library can't be loaded.
        RuntimeError: MediaInfo couldn't open the file.
    """
    try:
        return MediaInfo.parse(video_file, **parse_options)
    except ET.ParseError as exc:
        logger.warning(
            "MediaInfo couldn't read the details of {} ({}); using what ffprobe says about its HDR.",
            video_file,
            exc,
        )
        fields = "".join(f"<{name}>{value}</{name}>" for name, value in _video_details_from_ffprobe(video_file).items())
        return MediaInfo(f'<Mediainfo><File><track type="Video">{fields}</track></File></Mediainfo>')


def display_turn(video_file: str) -> str | None:
    """The filters that show the first video stream's frames as FFmpeg shows them on the CPU, from its display matrix
    (a phone's portrait video stored landscape is turned a quarter; a selfie video may be mirrored too).

    Read from ffprobe, not MediaInfo: MediaInfo reads the angle from MP4 and MOV but not from Matroska, and reads a
    mirrored stream as a turn (a mirror image as upside down).

    Args:
        video_file: The file.

    Returns:
        The filters (:func:`display_rotation.rotation_filter`), or None for a stream shown as stored or one ffprobe can't
        read.
    """
    cmd = ["ffprobe", "-v", "error", "-select_streams", "V:0", "-show_entries", "stream_side_data=displaymatrix",
           "-of", "json", video_file]  # fmt: skip
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_FFPROBE_FALLBACK_TIMEOUT_S, check=False)
        streams = json.loads(proc.stdout or "{}").get("streams") or [{}]
        return rotation_filter(display_matrix(streams[0]))
    except (subprocess.SubprocessError, OSError, ValueError, AttributeError, TypeError) as exc:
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
    extraction_mode: ExtractionMode | None = None,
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
        cancel_check: Optional callable returning ``True`` when the job is cancelled.
        slow_path_callback: Optional callable invoked when this file's snapshot frames are too far apart for the
            interval, so it is fully decoded (decided up front, or after the fast pass produced duplicate thumbnails).
            Called only when the file ends up decoded in full: a file whose keyframe spacing couldn't be measured is
            reported only once its keyframe-only pass shows duplicates.
        extraction_mode: Run only this mode (``full``, ``keyframe`` or ``seek``), with no keyframe probe and no
            rerun after it; for benchmarks. ``None`` picks the mode from the probe.

    Returns:
        Tuple of ``(success, image_count, hw_used, seconds, speed, error_summary)``.

    Raises:
        CodecNotSupportedError: The GPU couldn't produce the preview (the worker reruns the file on the CPU).
        CancellationError: The job was cancelled.
        WorkingFolderError: FFmpeg couldn't write the thumbnails to ``output_folder`` (full, over its quota,
            read-only, or not writable by this user); none of them are kept.
        ValueError: ``extraction_mode`` asks for seek mode on a file it can't take.
    """
    media_info = read_media_info(video_file)
    if gpu == "NVIDIA" and is_greyscale_h264(media_info):
        # NVDEC decodes H.264 greyscale into coloured stripes and FFmpeg reports success (a Quadro P5000 and a TITAN
        # RTX; Intel's VAAPI decodes it right), so it's a codec the GPU lacks, known before any GPU run.
        logger.info(
            "{} is grayscale H.264, which this GPU decodes into the wrong colors; another GPU or the CPU makes its "
            "thumbnails instead.",
            video_file,
        )
        raise CodecNotSupportedError(
            f"GPU processing skipped (the GPU decodes grayscale H.264 into the wrong colors) for {video_file}",
            kind=FALLBACK_CODEC,
        )
    # Only frames kept as CUDA or VAAPI surfaces need turning by the app: FFmpeg turns frames in memory itself (the
    # CPU's, VideoToolbox's and D3D11VA's), so no other worker pays for the probe.
    shown_turn = display_turn(video_file) if gpu in ("NVIDIA", "INTEL", "AMD") else None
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

    # True for every DV5 GPU tone-map chain (libplacebo, OpenCL or CUDA):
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
    # pattern).  Intel's VAAPI→Vulkan libplacebo path is broken upstream on
    # Mesa ANV — see path_kind doc above.
    use_intel_opencl_dv5_path = False
    # True when an Apple GPU decodes DV5 with VideoToolbox and tone maps with libplacebo.
    use_apple_dv5_path = False
    # DV5 content + software/missing Vulkan: skip both libplacebo AND
    # the zscale fallback, because zscale on a DV5 stream produces a
    # green overlay (no HDR10 base layer to read).  The SDR path_kind
    # (fps + scale, no tonemap) is the same DV-safe chain used by the
    # downstream DV-safe retry; its thumbnails keep normal brightness but
    # get a green and purple tint.
    dv5_software_fallback = False

    # HDR10 / DV P7+8 zscale chain (sans fps and base_scale).  See
    # _assemble_vf below for how it's composed with the GPU-scale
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
            #  - Vulkan MUST be hardware.  libplacebo on a software
            #    rasterizer (llvmpipe/lavapipe) produces a green
            #    overlay on DV5 output.  Probe the Vulkan state
            #    first and drop to the DV-safe filter when software,
            #    unless NVIDIA can use tonemap_cuda, which needs no
            #    Vulkan (Docker Desktop's WSL2 has only Mesa Dozen,
            #    whose hwupload can't take p010 frames).
            from ..gpu.ffmpeg_capabilities import dv5_uses_cuda
            from ..gpu.vulkan_probe import dv5_no_vulkan_fix, get_vulkan_device_info

            vulkan_info = get_vulkan_device_info()
            vk_device = vulkan_info.device
            vk_is_software = vulkan_info.is_software
            dv5_vulkan_is_hardware = not vk_is_software and vk_device is not None
            use_cuda_dv5_path = dv5_uses_cuda(gpu)
            if not dv5_vulkan_is_hardware and not use_cuda_dv5_path:
                # A node has no dashboard: the fix is for its own container, so it is said here.
                how_to_fix = (
                    (dv5_no_vulkan_fix() or "The dashboard's Nodes page says why this node's GPU can't use Vulkan.")
                    if is_node_mode()
                    else "See Notifications (the bell) for steps to enable Vulkan."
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
                # Apple: VideoToolbox decode + Vulkan libplacebo via
                #   hwupload of the frames it decodes to system memory.
                #
                # Other / no device path: software decode + libplacebo
                #   via plain vulkan=vk + hwupload.
                # Filter-chain assembly for each vendor's DV5 path lives
                # in :func:`build_dv5_vf` at module top.  The reasoning
                # about fps-first placement, contrast/saturation, and
                # per-vendor hwmap/hwupload choices is documented there.
                if use_cuda_dv5_path:
                    path_kind = DV5_PATH_NVIDIA_CUDA
                elif gpu == "INTEL" and gpu_device_path is not None and gpu_device_path.startswith("/dev/dri/"):
                    use_intel_opencl_dv5_path = True
                    path_kind = DV5_PATH_INTEL_OPENCL
                else:
                    use_vaapi_dv5_path = bool(
                        gpu is not None
                        and gpu != "NVIDIA"
                        and gpu_device_path is not None
                        and gpu_device_path.startswith("/dev/dri/")
                    )
                    path_kind = DV5_PATH_VAAPI_VULKAN if use_vaapi_dv5_path else DV5_PATH_LIBPLACEBO
                    use_apple_dv5_path = gpu == "APPLE" and path_kind == DV5_PATH_LIBPLACEBO
                logger.info(
                    "Dolby Vision profile 5 detected for {} (HDR format: {}, transfer: {}). Using {} tone mapping.",
                    video_file,
                    hdr_fmt,
                    transfer,
                    {DV5_PATH_NVIDIA_CUDA: "CUDA", DV5_PATH_INTEL_OPENCL: "OpenCL"}.get(path_kind, "libplacebo"),
                )
                # The VAAPI and CUDA paths' frames stay on the GPU until their download, which FFmpeg doesn't
                # turn upright; the libplacebo path uploads frames FFmpeg has already turned.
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

    # FFmpeg subprocess machinery (previously three nested closures:
    # _gpu_scale_segment, _assemble_vf, _run_ffmpeg — ~540 lines) now lives
    # in :mod:`processing.ffmpeg_runner`.  The factory captures per-file
    # state and returns a callable with the same signature the old nested
    # _run_ffmpeg had, so the retry cascade below reads identically.
    from .ffmpeg_runner import create_ffmpeg_runner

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

    # Which mode runs first: ``choose_extraction_mode``.
    duration_s = _video_duration_seconds(media_info)
    seek_mode = False
    probe_inconclusive = False
    if extraction_mode is not None:
        if extraction_mode == "seek" and not _seek_possible(media_info, path_kind, keyframe_pass=use_skip_initial):
            raise ValueError(
                f"Can't extract {video_file} in seek mode: it needs the plain SDR chain, a known runtime and a "
                "container other than an MPEG transport stream"
            )
        seek_mode = extraction_mode == "seek"
        use_skip_initial = use_skip_initial and extraction_mode == "keyframe"
    elif use_skip_initial:
        # No upfront cancel-check before the probe: ffprobe has its own
        # 120-second timeout and the existing cancel-checks inside the
        # FFmpeg invocations downstream already cover "user cancelled
        # mid-job".  Adding one here would bypass the FFmpeg-terminate
        # path that callers (and tests) rely on.
        interval = config.plex_bif_frame_interval
        choice = choose_extraction_mode(video_file, media_info, interval, keyframe_pass=True, path_kind=path_kind)
        name = os.path.basename(video_file)
        if choice.max_gap is None:
            # The post-extract duplicate check below decides: a file with sparse keyframes gets duplicate thumbnails
            # from the quick pass and is decoded in full then, so an unreadable layout costs one quick pass at most.
            probe_inconclusive = True
            logger.info(
                "Couldn't measure how far apart the snapshot frames of '{}' are. Trying the quick pass and checking "
                "its thumbnails for repeats.",
                name,
            )
        elif choice.mode == "seek":
            logger.info(
                "'{}' stores a fresh snapshot frame every ~{:.1f}s, while thumbnails are set to every {}s. "
                "Seeking to each thumbnail so each one is unique.",
                name,
                choice.max_gap,
                interval,
            )
            use_skip_initial = False
            seek_mode = True
        elif choice.mode == "full":
            if choice.seek_inexact is not None:
                logger.info(
                    "Not seeking to each thumbnail of '{}': {}, so seeking wouldn't land on the frames a full decode "
                    "picks.",
                    name,
                    choice.seek_inexact,
                )
            logger.info(
                "Slow path for '{}': this video stores a fresh snapshot frame every ~{:.1f}s, "
                "while thumbnails are set to every {}s. Decoding every frame so each thumbnail is "
                "unique (slower).",
                name,
                choice.max_gap,
                interval,
            )
            use_skip_initial = False
            _report_slow_path()
        else:
            logger.debug(
                "keyframe-probe: file='{}' max_gap={:.2f}s interval={}s gap_limit={:.2f}s → keep -skip_frame nokey",
                video_file,
                choice.max_gap,
                interval,
                choice.gap_limit,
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

    def _extract_by_seeking() -> tuple[int, float, str, list[str]]:
        """Write each thumbnail by seeking to its time, in runs of ``KEYFRAME_SEEK_BATCH_SIZE``.

        The last thumbnail gets a run of its own: when the stated runtime ends past the end of the video, its seek
        finds no frame and FFmpeg fails the whole run. The fps filter writes no thumbnail there either, so that one is
        dropped and the rest kept.

        Returns:
            The ``(returncode, seconds, speed, stderr_lines)`` of the extraction: the failing run's code and stderr
            when one fails, the time summed over the runs.
        """
        assert duration_s is not None
        times = _seek_thumbnail_times(duration_s, config.plex_bif_frame_interval)
        starts = [*range(0, len(times) - 1, KEYFRAME_SEEK_BATCH_SIZE), len(times) - 1]
        ends = [*starts[1:], len(times)]
        if progress_callback:
            progress_callback(0, 0, duration_s, "0.0x", media_file=video_file)
        total_seconds = 0.0
        run_stderr: list[str] = []
        for start, end in zip(starts, ends, strict=True):
            if cancel_check and cancel_check():
                raise CancellationError(f"Processing cancelled for {video_file}")
            # Progress over the whole file comes from here: each run's own FFmpeg progress covers one batch.
            run_rc, run_seconds, _speed, run_stderr = _run_ffmpeg(
                use_skip=False, seek_times=times[start:end], seek_first_number=start + 1, report_progress=False
            )
            total_seconds += run_seconds
            if run_rc == 0:
                missing = _missing_seek_thumbnails(output_folder, start + 1, end - start)
                if missing:
                    # A hole in the numbering would shift every later thumbnail one interval early.
                    run_rc = 1
                    run_stderr = [*run_stderr, f"{SEEK_SHORT_LINE}: {missing} of {end - start} thumbnails missing"]
            if run_rc != 0:
                if start > 0 and end == len(times) and _no_frame_at_seek(run_stderr):
                    logger.debug(
                        "seek mode: no frame at {:.3f}s in {} (its stated runtime is {:.3f}s), so it has {} thumbnails",
                        times[start],
                        video_file,
                        duration_s,
                        start,
                    )
                    break
                return run_rc, round(total_seconds, 1), "0.0x", run_stderr
            if progress_callback:
                done_s = min(duration_s, times[end - 1])
                progress_callback(round(100 * end / len(times)), done_s, duration_s, "0.0x", media_file=video_file)
        speed = f"{duration_s / total_seconds:.0f}x" if total_seconds > 0 else "0.0x"
        if progress_callback:
            progress_callback(100, duration_s, duration_s, speed, media_file=video_file)
        return 0, round(total_seconds, 1), speed, run_stderr

    def _decode_in_full(*, report_slow_path: bool = True) -> tuple[int, float, str, list[str]]:
        """Throw away the last run's thumbnails and decode every frame instead."""
        _clean_output_images(output_folder)
        if report_slow_path:
            _report_slow_path()
        return _run_ffmpeg(use_skip=False, init_vulkan=use_libplacebo)

    # First attempt
    discarded_stderr: list[str] = []
    if seek_mode:
        rc, seconds, speed, stderr_lines = _extract_by_seeking()
        # A GPU without the decoder fails a full decode the same way: the CPU hand-off below takes the file instead.
        gpu_cant_decode = GPU_CANT_DECODE_LINE in stderr_lines or _gpu_lacks_the_decoder(
            rc, stderr_lines, hwaccel_in(last_command), stderr_lines
        )
        if rc != 0 and gpu_cant_decode:
            # Earlier batches' thumbnails would keep the file from the hand-off, which takes only a run with none.
            _clean_output_images(output_folder)
        elif rc != 0 and extraction_mode is None and not _was_interrupted(rc, stderr_lines):
            logger.warning(
                "Seeking to each thumbnail of '{}' failed (exit code {}). Decoding every frame instead (slower).",
                os.path.basename(video_file),
                rc,
            )
            discarded_stderr = stderr_lines
            rc, seconds, speed, stderr_lines = _decode_in_full()
    else:
        early_check_done = False
        early_count = _early_check_thumbnails(config.plex_bif_frame_interval)

        def _quick_pass_repeats_early() -> bool:
            nonlocal early_check_done
            if early_check_done:
                return False
            verdict = _first_thumbnails_repeat(output_folder, early_count)
            early_check_done = verdict is not None
            return bool(verdict)

        # Only a quick pass the probe couldn't vouch for is watched; a measured gap leaves the rare miss to the
        # whole-run check below.
        watch = use_skip_initial and probe_inconclusive
        rc, seconds, speed, stderr_lines = _run_ffmpeg(
            use_skip_initial,
            init_vulkan=use_libplacebo,
            stop_check=_quick_pass_repeats_early if watch else None,
        )
        if STOPPED_BY_CHECK_LINE in stderr_lines:
            logger.info(
                "Stopped the quick pass of '{}' after its first {} thumbnails: they repeat, so its snapshot frames are "
                "too far apart for the thumbnail interval. Decoding every frame instead (slower).",
                os.path.basename(video_file),
                early_count,
            )
            # The quick pass is over: the retries below that follow a quick pass don't apply to the full decode.
            use_skip_initial = False
            discarded_stderr = stderr_lines
            rc, seconds, speed, stderr_lines = _decode_in_full()
    # A run thrown away for the full decode keeps its stderr with the full decode's, for the CPU hand-off's diagnosis.
    stderr_lines_all: list[str] = [*discarded_stderr, *(stderr_lines or [])]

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
    if rc != 0 and use_skip_initial and not cant_decode and not stalled and extraction_mode is None:
        if cancel_check and cancel_check():
            raise CancellationError(f"Processing cancelled for {video_file}")
        did_retry = True
        logger.warning(
            "Fast keyframe-only decode produced no thumbnails for {}. Retrying with a full decode (slower). This is automatic. No action needed.",
            video_file,
        )
        # Its stderr is in stderr_lines_all already.
        retry_rc, seconds, speed, retry_stderr_lines = _decode_in_full(report_slow_path=False)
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
    if rc == 0 and use_skip_initial and not did_retry and extraction_mode is None:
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
            elif probe_inconclusive:
                logger.warning(
                    "Re-running '{}' with a full decode: the quick pass produced duplicate thumbnails, so its "
                    "snapshot frames are too far apart for the thumbnail interval.",
                    os.path.basename(video_file),
                )
            else:
                logger.warning(
                    "Re-running '{}' without snapshot reuse: the first pass produced duplicate "
                    "thumbnails even though the upfront check looked safe. This file has unusual "
                    "snapshot spacing, so it is decoded in full.",
                    os.path.basename(video_file),
                )
            # Not for a short pass: the job's slow-path note says a longer interval helps, which no interval does for a
            # file whose snapshot frames can't be decoded alone.
            retry_rc, seconds, speed, retry_stderr_lines = _decode_in_full(report_slow_path=not came_up_short)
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

    # Hardware DV5 path unavailable — retry with software decode + libplacebo.
    #
    # Three known scenarios trigger this:
    #   * Intel iGPU/dGPU under NVIDIA Container Runtime (before the
    #     init-dri-by-path s6 fixup lands on the host): NEO enumerates
    #     GPUs via /dev/dri/by-path/, which the NVIDIA runtime only
    #     populates for the NVIDIA cards it manages.  tonemap_opencl
    #     then fails with "No matching devices found" (CL -19).
    #   * AMD Radeon / Intel Arc DG2 via Mesa ANV: VAAPI→Vulkan DMA-BUF
    #     import succeeds but libplacebo's vkCreateImage returns
    #     VK_ERROR_OUT_OF_DEVICE_MEMORY (see libplacebo!117, mpv#8702)
    #     — generic format/modifier-not-supported, not real OOM.
    #   * Apple: VideoToolbox decode, or its hwupload of the frames to
    #     Vulkan, failed.
    #
    # Software decode + libplacebo still produces correct DV tonemapping
    # at ~5-10× (CPU-bound HEVC) — preferable to falling through to the
    # DV-safe fps+scale chain (~1.7× and a green and purple tint).
    did_sw_libplacebo_retry = False
    if (
        rc != 0
        and image_count == 0
        and not partial_discarded
        and not no_decoder
        and not input_unreadable
        and (use_vaapi_dv5_path or use_intel_opencl_dv5_path or use_apple_dv5_path)
    ):
        if cancel_check and cancel_check():
            raise CancellationError(f"Processing cancelled for {video_file}")
        did_sw_libplacebo_retry = True
        if use_apple_dv5_path:
            logger.warning(
                "Hardware Dolby Vision (VideoToolbox) didn't work for {}: the GPU couldn't decode the video or pass "
                "its frames to Vulkan for tone mapping. Using the CPU with software tone mapping, which is slower. "
                "If this happens for every Dolby Vision file, update macOS.",
                video_file,
            )
        else:
            if use_intel_opencl_dv5_path:
                hw_name = "Intel OpenCL"
                reason = "Intel OpenCL failed to start, usually a container runtime or ICD conflict"
            else:
                hw_name = "VAAPI+Vulkan"
                reason = "VAAPI→Vulkan libplacebo interop upstream bug (Mesa ANV / amdvlk on some driver+GPU combos)"
            logger.warning(
                "Hardware Dolby Vision ({}) failed for {}: {}. Using the CPU with software tone mapping, "
                "which is slower. If this happens for every Dolby Vision file, check the GPU drivers.",
                hw_name,
                video_file,
                reason,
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

    # Dolby Vision / HDR colorspace errors can abort FFmpeg when the
    # zscale/tonemap or libplacebo filter chain encounters unsupported
    # transfer characteristics or RPU parsing failures.
    # On both CPU and GPU, retry once with a DV-safe filter chain that
    # avoids zscale/tonemap/libplacebo entirely.
    if rc != 0 and image_count == 0 and not partial_discarded and not no_decoder and not input_unreadable:
        if cancel_check and cancel_check():
            raise CancellationError(f"Processing cancelled for {video_file}")
        diag_label = classify_dv_safe_retry_reason(
            stderr_lines_all,
            use_libplacebo=use_libplacebo,
            tone_mapper="CUDA" if use_cuda_dv5_path and not did_cuda_libplacebo_retry else "libplacebo",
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
                elif disk is not None:
                    # The simpler chain's own run was stopped by the disk, not the file: no remux helps.
                    logger.error(
                        "{} for {}, and the retry with simpler filters failed too: {}. The file is tried "
                        "again in a later job. If this keeps happening, check {}.",
                        diag_label,
                        video_file,
                        disk[1],
                        _io_error_places() if disk[0] == FALLBACK_IO_ERROR else "the disk or network share it is on",
                    )
                else:
                    # Already on CPU: no further fallback available without remuxing/bitstream filtering.
                    logger.error(
                        "{} for {}: the GPU and the CPU both failed, even with simpler filters. "
                        "The file is skipped. " + JOB_CONTINUES + " Try a newer FFmpeg, or remux the file "
                        "with `ffmpeg -i input -map 0 -c copy -bsf:v hevc_metadata=remove_dovi=1 output` to "
                        "strip the Dolby Vision data.",
                        diag_label,
                        video_file,
                    )

    # Check for codec errors or crash signals after every prior retry tier
    # has had a chance: skip-frame retry, libplacebo retry (NVIDIA's after
    # tonemap_cuda, or software decode), and DV-safe fps+scale retry. If this is still a GPU context and a
    # codec/crash error is detected, raise CodecNotSupportedError so the
    # worker retries the file on the CPU itself (jobs/worker.py).

    if rc != 0 and image_count == 0 and gpu is not None:
        if cancel_check and cancel_check():
            raise CancellationError(f"Processing cancelled for {video_file}")
        hand_off = _gpu_hand_off(
            rc, stderr_lines, stderr_lines_all, stopped_part_way=partial_discarded, hwaccel=hwaccel_in(last_command)
        )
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

    if rc != 0 and image_count == 0 and gpu is None and not no_decoder:
        if _detect_codec_error(rc, stderr_lines):
            logger.warning(
                "{} failed on the CPU too (exit code {}). It is skipped. The file is probably damaged "
                "or uses a codec this FFmpeg can't read. Try playing it in a media player. "
                "If it plays, FFmpeg may need an upgrade. " + JOB_CONTINUES,
                video_file,
                rc,
            )

    if image_count > 0 and gpu is not None and _thumbnails_lost_their_colour(output_folder):
        logger.info(
            "The GPU decoded {} without its colors (every thumbnail came out green), so its decoder can't handle this "
            "video; another GPU or the CPU makes its thumbnails instead.",
            video_file,
        )
        _clean_output_images(output_folder)
        raise CodecNotSupportedError(
            f"GPU processing failed (the GPU decoded the video without its colors) for {video_file}",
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
            _warn_if_frame_count_disagrees_with_duration(video_file, output_folder, image_count, media_info, config)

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
        # K2: prefix with server name (when this Config view was derived per-server)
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
                logger.error(
                    "FFmpeg produced no preview frames for {}: {}. The file may be damaged or use a codec "
                    "this FFmpeg can't read. Try playing it in a media player, then {} to see FFmpeg's "
                    "own output. The file is skipped. " + JOB_CONTINUES,
                    video_file,
                    reason,
                    debug_logging_hint(),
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


def _bif_temp_path(bif_filename: str) -> str:
    """Return the legacy fixed staging path for crash-leftover cleanup.

    New writes add a unique suffix so concurrent publishers of a shared Plex
    bundle cannot remove or replace one another's staging file. Both names
    stay short even when an Emby sidecar approaches the filesystem limit.

    Args:
        bif_filename: The BIF's final path.

    Returns:
        The temporary path beside it.
    """
    folder, name = os.path.split(bif_filename)
    digest = hashlib.sha1(name.encode("utf-8", "surrogateescape"), usedforsecurity=False).hexdigest()[:16]
    return os.path.join(folder, f".{digest}.bif-tmp")


def _keep_owner_and_mode(new_file: str, replaced_file: str) -> None:
    """Give a replacement file the mode and owner of the file it replaces.

    BIFs used to be rewritten in place, which kept the existing file's inode and so its mode and owner (a BIF
    Plex made itself stays Plex's). A renamed-in replacement is a new file, so copy them across. A new BIF (nothing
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

    try:
        images = [img for img in os.listdir(images_path) if os.path.splitext(img)[1] == ".jpg"]
    except PermissionError as e:
        logger.error(
            "Can't read the temporary thumbnails folder {}: permission denied ({}). "
            "Check that the user running this app can read it (in Docker, check PUID/PGID). The file is skipped. "
            + JOB_CONTINUES,
            images_path,
            e,
        )
        raise
    images.sort()
    if not images:
        # A preview with no thumbnails is worse than the old one: Plex and Emby take it as done.
        raise ValueError(f"no thumbnails in {images_path} to write a preview from")

    # Written beside the target and renamed over it once complete, so a crash or error part-way never leaves a
    # short BIF where Plex/Emby read it.
    legacy_tmp_filename = _bif_temp_path(bif_filename)
    # Clean the fixed name used by older releases. New workers use independent
    # names even when two source paths produce the same content-addressed bundle.
    with contextlib.suppress(FileNotFoundError, PermissionError):
        os.remove(legacy_tmp_filename)
    tmp_filename = f"{legacy_tmp_filename.removesuffix('.bif-tmp')}.{uuid.uuid4().hex}.bif-tmp"
    try:
        # Exclusive creation retains normal 0666/umask permissions.
        f = open(tmp_filename, "xb")
    except PermissionError as e:
        logger.error(
            "Can't write the preview file {}: permission denied ({}). "
            "The user running this app needs write access to {}. In Docker, check that the "
            "Plex config volume is mounted read-write and PUID/PGID match the folder's owner. "
            "The file is skipped. " + JOB_CONTINUES,
            bif_filename,
            e,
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
                try:
                    statinfo = os.stat(os.path.join(images_path, image))
                except PermissionError as e:
                    logger.error(
                        "Can't read a thumbnail file {}: permission denied ({}). "
                        "Check that the user running this app can read {} (in Docker, check PUID/PGID). "
                        "The file is skipped. " + JOB_CONTINUES,
                        os.path.join(images_path, image),
                        e,
                        images_path,
                    )
                    raise
                f.write(struct.pack("<I", timestamp))
                f.write(struct.pack("<I", image_index))
                timestamp += 1
                image_index += statinfo.st_size

            f.write(struct.pack("<I", 0xFFFFFFFF))
            f.write(struct.pack("<I", image_index))

            # Now copy the images
            for image in images:
                try:
                    with open(os.path.join(images_path, image), "rb") as img_file:
                        data = img_file.read()
                except PermissionError as e:
                    logger.error(
                        "Can't read a thumbnail file {}: permission denied ({}). "
                        "Check that the user running this app can read {} (in Docker, check PUID/PGID). "
                        "The file is skipped. " + JOB_CONTINUES,
                        os.path.join(images_path, image),
                        e,
                        images_path,
                    )
                    raise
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
    # K2: server context — destination path encodes the server but the log is silent on it.
    _bif_server_prefix = f"[{config.server_display_name}] " if getattr(config, "server_display_name", None) else ""
    logger.info("{}Wrote preview file {} ({} thumbnails)", _bif_server_prefix, bif_filename, len(images))
