"""Why an FFmpeg run ended: the exceptions, and what its exit code and stderr say about the next step."""

import contextlib
import errno
import itertools
import os
import re
import signal
import uuid
from collections.abc import Sequence
from typing import NamedTuple

from ..media.ffprobe import NO_DECODER_HINTS
from ..shutdown import is_shutting_down
from ..utils import (
    PERMISSION_ERRNOS,
    cpu_workers_hint,
    gpu_details_hint,
    is_node_mode,
    working_folder_hint,
)
from .exit_signals import CRASH_SIGNALS, exit_signal, signal_label
from .retry_cascade import (
    classify_cpu_fallback_reason,
)

# Added to the stderr lines a run returns when the stall watchdog stopped it: the exit code (-9) alone reads like an OOM
# kill, and the retry cascade words its CPU hand-off by the real cause (``ffmpeg_exits.gpu_hand_off``).
STALL_WATCHDOG_LINE = "[media_preview_generator] FFmpeg stopped making progress and was stopped by the stall watchdog"


# Added to the stderr lines of a GPU run stopped at the decoder's own verdict that it can't decode the file on this
# GPU; the retry cascade hands the file to the CPU as an unsupported codec (``ffmpeg_exits.gpu_hand_off``).
GPU_CANT_DECODE_LINE = "[media_preview_generator] The GPU can't decode this video's codec; the GPU run was stopped"

# Printed by FFmpeg decoders that have no software path (its AV1 decoder for GPUs) when the GPU can't decode the file:
# once per packet to the end of the file, with no frame ever written. Not the generic "hwaccel initialisation returned
# error": decoders with a software path print that and carry on, or FFmpeg ends the run itself.
GPU_CANT_DECODE_VERDICT = "Your platform doesn't support hardware accelerated"


# If FFmpeg produces no progress output for this many seconds, the process is
# killed to avoid hanging the worker indefinitely (e.g. unresponsive NAS).
FFMPEG_STALL_TIMEOUT_SEC = 300
# What FFmpeg itself exits with once it handled a SIGTERM or SIGINT: stopped from outside, wherever it was.
FFMPEG_SIGNALLED_EXIT = 255
# AVERROR(EIO): a read or write failed. A GPU decoder or an OpenCL filter that fails exits with it too; only the stderr
# tells the two apart (``was_interrupted``).
FFMPEG_IO_ERROR_EXIT = 251
# The errors a thumbnail write fails with when the folder is the problem: full, over its quota, read-only, or not
# writable by the user this runs as (PUID/PGID). FFmpeg exits with AVERROR(errno), which the OS reports in 8 bits:
# ENOSPC 228, EROFS 226. Only a write fails with those two (the video is only read), so
# their exit codes are the working folder's, never the file's. EDQUOT's 134 is also a wrapper shell's SIGABRT, so only
# its text in the stderr counts. A video this user may not read exits EACCES's 243 too, so a permission error is the
# folder's only on a line about the output, or when the folder itself refuses a new file.
FOLDER_WRITE_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES, errno.EPERM})
_FOLDER_WRITE_EXITS = {256 - code: code for code in (errno.ENOSPC, errno.EROFS)}
# Their text as FFmpeg prints it (glibc's words; macOS spells EDQUOT's "Disc"). Not os.strerror: Windows has no EDQUOT,
# and its stand-in's text there is "Unknown error", which any failed run may print.
FOLDER_WRITE_TEXT = {
    errno.ENOSPC: ("No space left on device",),
    errno.EROFS: ("Read-only file system",),
    errno.EDQUOT: ("Disk quota exceeded", "Disc quota exceeded"),
    errno.EACCES: ("Permission denied",),
    errno.EPERM: ("Operation not permitted",),
}
# A line about writing the output: FFmpeg 6.1+ prefixes them [out#N/image2] and [vost#N:M/mjpeg], older builds name
# the call that failed.
_OUTPUT_SIDE_RE = re.compile(r"^\[(?:out#|vost#|image2 )|av_interleaved_write_frame\(\)|Error writing trailer")
# FFmpeg's image2 muxer couldn't create a frame file. It reports that as AVERROR(EIO), exit 251, whatever the real
# error: a full btrfs, ZFS or XFS folder refuses the new file itself, and so do a read-only one and one this user may
# not write to (stock FFmpeg 8.0.1 into a chmod 555 folder).
_FRAME_FILE_NOT_CREATED_RE = re.compile(r"^\[image2 @ [^\]]*\] Could not open file")
# What the check that asks the folder why writes: a few thumbnails' worth.
_WRITE_CHECK_BYTES = 1 << 16
# FFmpeg's statement that it has no decoder at all for the stream it was asked to decode (previews decode only video).
# Not "unknown codec": FFmpeg also prints that for audio and subtitle streams of files whose video decodes fine.
NO_DECODER_PHRASE = NO_DECODER_HINTS[0]
# What FFmpeg prints when it can't open or parse the file at all (gone, or a damaged container).
INPUT_OPEN_FAILED_PHRASE = "Error opening input"
_INPUT_FILE_ERRORS = ("No such file or directory", "Invalid data found when processing input", "Permission denied")
# A run that skips frames stops earlier, at input open: with no decoder for any video stream nothing takes
# ``-skip_frame:v`` (previews) or the bare ``-skip_frame`` (Intro & Credits; only a video decoder takes it, so unknown
# audio next to a video that decodes never leaves it over), and FFmpeg rejects the leftover option before it gets to
# say the phrase above. The wording in the brackets depends on the build.
_KEYFRAME_OPTION_UNUSED_RE = re.compile(r"Codec AVOption skip_frame(?::v)? \(.*\) is not a decoding option")
_VIDEO_STREAM_LISTED_RE = re.compile(r"^\s*Stream #\S+ Video: ")
# The filter graph refusing the frames it was given: the GPU scaler (scale_vaapi, scale_cuda) can't take frames decoded
# in software, nor GPU frames in a format the chain wasn't built for.
_FRAMES_REFUSED_PHRASE = "Impossible to convert between the formats"
# A GPU decoder's own verdict that the GPU lacks the video's codec or profile, after which FFmpeg decodes it in
# software: NVDEC's for a profile it can't decode (VP8 on Pascal, H.264 High 10 / 4:2:2 / 4:4:4, HEVC 4:2:2) and for
# H.263, VAAPI's for a codec or profile the driver lacks (MPEG-4 part 2, H.263, VP8 on a UHD 770; H.264 High 10 only at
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
# The codecs FFmpeg has a GPU decoder for, by ``-hwaccel``: libavcodec's *_nvdec, *_vaapi and *_videotoolbox
# hwaccels (jellyfin-ffmpeg 8.1.3 has the same NVDEC and VAAPI ones). It decodes any other codec in software without a
# word at -loglevel info: ProRes on CUDA and VAAPI, H.263 and VVC on CUDA, MPEG-1 on VAAPI, DivX 3 and WMV 7/8 on all.
_GPU_DECODABLE_CODECS = {
    "cuda": frozenset(
        {"av1", "h264", "hevc", "mjpeg", "mpeg1video", "mpeg2video", "mpeg4", "vc1", "vp8", "vp9", "wmv3"}
    ),
    "vaapi": frozenset(
        {"av1", "h263", "h264", "hevc", "mjpeg", "mpeg2video", "mpeg4", "vc1", "vp8", "vp9", "vvc", "wmv3"}
    ),
    "videotoolbox": frozenset({"av1", "h263", "h264", "hevc", "mpeg1video", "mpeg2video", "mpeg4", "prores", "vp9"}),
}
# H.264 profiles FFmpeg offers no VAAPI decoder for. NVDEC tries them and says it lacks the capabilities.
_H264_SOFTWARE_ONLY_CHROMA = ("4:2:2", "4:4:4")
NO_DECODER_SUMMARY = "This file's video can't be decoded by any device (unknown or protected codec)"
# How FFmpeg's filter thread ends when a frame carries one kind of side data twice (exit 239, on the CPU, VAAPI and CUDA
# alike). A 3D MKV whose H.264 also holds a frame-packing SEI does: its StereoMode header and the SEI each add a
# Stereo3D entry to every frame. From jellyfin-ffmpeg 8.1.4-1 so does a video whose rotation is in the container and in
# an SEI.
_SIDE_DATA_TWICE_LINE = "Task finished with error code: -17 (File exists)"
# Codec -> the filter that drops its SEI NAL units before the decoder, and with them the stream's copy.
DROP_H264_SEI = "filter_units=remove_types=6"
_DROP_SEI_BSF = {"h264": DROP_H264_SEI, "hevc": "filter_units=remove_types=39"}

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
    generic set-up failure line isn't one where ``gpu_lacks_the_decoder`` says so.

    Args:
        stderr_lines: The GPU run's stderr, with FFmpeg's listing of the input.
        stderr_lines_all: Every run's stderr.

    Returns:
        True for any other video with no driver error; False for 8-bit 4:2:0 H.264, a driver error, and when the
        listing is missing.
    """
    lines_all = stderr_lines_all
    verdicts = (*_GPU_LACKS_CODEC_VERDICTS, GPU_CANT_DECODE_VERDICT.lower())
    if any(verdict in " ".join(lines_all).lower() for verdict in verdicts) or _vaapi_refused_high10(stderr_lines):
        lines_all = [line for line in lines_all if _HWACCEL_INIT_FAILED not in line.lower()]
    if _detect_hwaccel_runtime_error(lines_all):
        return False
    video = input_video_stream(stderr_lines)
    if video is None:
        return False
    return not (video.codec == "h264" and video.pixel_format in ("yuv420p", "yuvj420p"))


def io_error_places() -> str:
    """Where an I/O error (exit 251) comes from: reading the video, or writing thumbnails to the working folder."""
    folder, _move = working_folder_hint()
    return f"the disk or network share the video is on, and that {folder} isn't full and is writable"


class CodecNotSupportedError(Exception):
    """A GPU run couldn't produce the preview; the file goes to another GPU, or the same worker reruns it on the CPU.

    Attributes:
        kind: Why (``FALLBACK_*``): an unsupported codec (the default, and the usual cause), a hardware accelerator
            error, a run that stopped part-way, an I/O error, a stall, or a signal.
    """

    def __init__(self, message: str = "", *, kind: str = FALLBACK_CODEC) -> None:
        super().__init__(message)
        self.kind = kind


class FfmpegStartError(RuntimeError):
    """This machine couldn't start FFmpeg, so nothing is known about the file and no other device is tried."""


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
        tmp_folder: The app's working folder (``Config.tmp_folder``), where a bigger disk goes
            (``working_folder_hint``).

    Returns:
        The sentence.
    """
    folder, move = working_folder_hint(tmp_folder)
    where = f"{folder} {exc.filename}" if isinstance(exc.filename, str) else folder
    why = exc.strerror or os.strerror(exc.errno or 0)
    if exc.errno == errno.EROFS:
        state = "is read-only"
    elif exc.errno in PERMISSION_ERRNOS:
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
    if code in PERMISSION_ERRNOS:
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
            f"FFmpeg hit an I/O error on {video_file} on the GPU. If this keeps happening, check {io_error_places()}."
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
        return f"If this keeps happening, check {io_error_places()}."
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
# A CUDA call that failed, as FFmpeg's ff_cuda_check prints it ("cuvidMapVideoFrame(...) failed ->
# CUDA_ERROR_LAUNCH_FAILED: ..."). Its errors also count towards the error-rate stop, so a few damaged packets beside it
# don't make the file the reason. ``_detect_hwaccel_runtime_error`` matches "cuda error" only.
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
        stopped from outside (a signal, the stall watchdog, or a disk's I/O error): ``was_interrupted``.
    """
    if returncode == 0 or frames_written or was_interrupted(returncode, stderr_lines):
        return False
    return any(
        INPUT_OPEN_FAILED_PHRASE in line and any(error in line for error in _INPUT_FILE_ERRORS) for line in stderr_lines
    )


def diagnose_ffmpeg_exit_code(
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

    if folder_write_errno(returncode, stderr_lines or [], output_folder) is not None:
        return "folder_write_error"

    ended_by = exit_signal(returncode)
    if ended_by is not None:
        return f"signal:{signal_label(ended_by)}"

    if stderr_lines and video_has_no_decoder(stderr_lines):
        return "no_decoder"

    if stderr_lines and video_input_unreadable(returncode, stderr_lines, frames_written=False):
        return "bad_input"

    if returncode == FFMPEG_IO_ERROR_EXIT:
        if stderr_lines and not io_cut_off(returncode, stderr_lines):
            return "gpu_error"
        return "io_error"

    if returncode > 128:
        return "high_exit_non_signal"

    return "error"


def is_signal_killed(returncode: int) -> bool:
    """Whether a signal ended FFmpeg. 134 doesn't count: without the stderr it may be a full quota."""
    return exit_signal(returncode) is not None and returncode != 128 + signal.SIGABRT


def crash_signal(returncode: int) -> signal.Signals | None:
    """The signal FFmpeg crashed with (SIGSEGV, SIGABRT, SIGBUS, SIGFPE or SIGILL), raw or as a shell's 128+n.

    Args:
        returncode: FFmpeg exit code.

    Returns:
        The crash signal, or None when the code reports no crash.
    """
    number = exit_signal(returncode)
    return signal.Signals(number) if number is not None and number in CRASH_SIGNALS else None


def was_interrupted(returncode: int, stderr_lines: list[str]) -> bool:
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
    return exit_signal(returncode) is not None and crash_signal(returncode) is None


def folder_write_errno(returncode: int, stderr_lines: list[str], output_folder: str | None = None) -> int | None:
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
    output_lines = [line for line in without_metadata_tags(stderr_lines) if _OUTPUT_SIDE_RE.search(line)]
    for code, texts in FOLDER_WRITE_TEXT.items():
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


def io_cut_off(returncode: int, stderr_lines: list[str]) -> bool:
    """An I/O error (exit 251) that isn't a GPU error: the video's disk or share, or the working folder, failed."""
    return returncode == FFMPEG_IO_ERROR_EXIT and was_interrupted(returncode, stderr_lines)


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


def fails_on_every_device(rc: int, stderr_lines: list[str], *, stopped_part_way: bool) -> bool:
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


def gpu_hand_off(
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
    if fails_on_every_device(rc, stderr_lines, stopped_part_way=stopped_part_way):
        return None
    should_fallback, reason = classify_cpu_fallback_reason(
        rc,
        stderr_lines,
        stderr_lines_all,
        detect_codec_error=_detect_codec_error,
        detect_hwaccel_runtime_error=_detect_hwaccel_runtime_error,
        is_signal_killed=is_signal_killed,
    )
    if should_fallback and reason == "codec error":
        return FALLBACK_CODEC, reason
    if gpu_lacks_the_decoder(rc, stderr_lines, hwaccel, stderr_lines_all):
        return FALLBACK_CODEC, "codec error"
    frames_refused = rc != 0 and any(_FRAMES_REFUSED_PHRASE in line for line in stderr_lines)
    # Judged on the last run's own stderr: a GPU error in an earlier tier's run doesn't make this run's plain 251 one.
    if io_cut_off(rc, stderr_lines):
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


def gpu_lacks_the_decoder(rc: int, stderr_lines: list[str], hwaccel: str | None, stderr_lines_all: list[str]) -> bool:
    """Whether a GPU run failed because the GPU has no decoder for the video: FFmpeg decoded it in software, without a
    word (ProRes, WMV, DivX 3 on NVIDIA, MPEG-2 4:2:2…) or after the decoder said the GPU lacks the codec or profile
    (``_GPU_LACKS_CODEC_VERDICTS``: VP8, H.264 High 10 or H.263 on NVIDIA, MPEG-4 part 2 on VAAPI…), and the GPU
    scaler refused those frames. On H.264 High 10 VAAPI says it only at -loglevel debug (``_vaapi_refused_high10``).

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
    if any(verdict in stderr_text for verdict in _GPU_LACKS_CODEC_VERDICTS) or _vaapi_refused_high10(stderr_lines):
        return not _detect_hwaccel_runtime_error(
            [line for line in stderr_lines_all if _HWACCEL_INIT_FAILED not in line.lower()]
        )
    return _decoded_in_software(stderr_lines, hwaccel) and not _detect_hwaccel_runtime_error(stderr_lines_all)


# What FFmpeg's H.264 and HEVC decoders print when a frame's reference is missing. The GPU decoders print them too:
# FFmpeg keeps the list of references for them.
_MISSING_REFERENCE_LINES = (
    "Could not find ref with POC",
    "Duplicate POC in a sequence",
    "Error constructing the frame RPS",
    "Missing reference picture",
    "reference picture missing during reorder",
    "mmco: unref short failure",
    "co located POCs unavailable",
)


def missed_references(stderr_lines: list[str]) -> bool:
    """Whether a run's decoder missed a frame it needed, so some thumbnails may be damaged."""
    return any(said in line for line in stderr_lines for said in _MISSING_REFERENCE_LINES)


def without_sei_args(packet_filters: str) -> list[str]:
    """The input options that read a video through ``packet_filters``, which drop its SEI (``side_data_twice_fix``).

    H.264's SEI also says where an open-GOP encode can be joined: without it a read that starts part-way through the
    file gives no picture at all, unless the decoder is told to hand them on.
    """
    return ["-bsf:V:0", packet_filters, "-flags", "+output_corrupt"]


def side_data_twice_fix(rc: int, stderr_lines: list[str]) -> str | None:
    """How to read a video whose frames FFmpeg refused for carrying the same side data twice (issues #408, #589).

    A video whose 3D layout or rotation is both in the container and in an SEI gives each frame two entries, and
    FFmpeg's filter thread ends with "File exists" on every device. Read without the SEI the frames carry the
    container's entry alone and decode fine, so each reader runs it again that way at once: the preview runner
    (``create_ffmpeg_runner``), which then reads the file so for good, and the credits decode
    (``frames.reading_side_data_once``) and the Inspector (``inspector.frames``), which find out on each read.

    Args:
        rc: The run's exit code.
        stderr_lines: The run's stderr, with FFmpeg's listing of the input.

    Returns:
        The bitstream filter that drops the SEI, for such a run of an H.264 or HEVC video (``without_sei_args`` takes
        it); None otherwise, and when the listing is missing.
    """
    if rc == 0 or not any(line.lstrip().startswith("[vf#") and _SIDE_DATA_TWICE_LINE in line for line in stderr_lines):
        return None
    video = input_video_stream(stderr_lines)
    return _DROP_SEI_BSF.get(video.codec) if video is not None else None


def _vaapi_refused_high10(stderr_lines: list[str]) -> bool:
    """Whether VAAPI failed to set up the decoder for an H.264 High 10 video and the GPU scaler then refused the frames.

    At -loglevel info FFmpeg names no verdict for a profile the driver lacks, only its generic set-up failure line.

    Args:
        stderr_lines: One FFmpeg run's stderr, with FFmpeg's listing of the input.

    Returns:
        True for such a run; a driver error on other lines is the caller's to look for.
    """
    video = input_video_stream(stderr_lines)
    if video is None or video.codec != "h264" or "(High 10" not in video.line:
        return False
    return (
        (video.pixel_format or "").endswith("10le")
        and any(f"Failed setup for format vaapi: {_HWACCEL_INIT_FAILED}" in line for line in stderr_lines)
        and any(_FRAMES_REFUSED_PHRASE in line for line in stderr_lines)
    )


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


def without_metadata_tags(stderr_lines: list[str]) -> list[str]:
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
        # QSV / VDPAU runtime failures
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

    # Generic AVHWFramesContext failures (VAAPI, CUDA, QSV). Only a line that also reads as an error counts:
    # at -loglevel debug a working VAAPI run logs "[AVHWFramesContext @ …] Created surface …" for every surface.
    error_words = ("fail", "error", "unable", "cannot", "could not", "unsupported", "invalid")
    return any(
        "avhwframescontext" in line and any(word in line for word in error_words)
        for line in (raw.lower() for raw in stderr_lines)
    )
