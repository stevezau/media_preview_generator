"""Frames of a file decoded for marker detection with the worker's GPU, through the same hwaccel arguments as previews:
the ending's keyframes and 1 fps windows for credit text, and the windows the intro checks read
(``audio.end_picture``, ``audio.title_text``).

Only 320×180 NV12 leaves ffmpeg (or a whole multiple of it, ``scale``), and only the Y plane is kept unless the caller
asks for colour (``with_colour``). Each chunk of frames goes to the caller's detector as it arrives, so memory stays
bounded whatever the file's keyframe spacing. A row keeps the boxes that chunk found, not only how many
(``roll_rule.Row``); they come from the same detection call, so they cost no extra decoding or detection. Whatever the
scale, a row's boxes are in the 320×180 frame's own pixels.
"""

from __future__ import annotations

import contextlib
import functools
import itertools
import os
import queue
import re
import signal
import statistics
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any, BinaryIO, NamedTuple

import numpy as np
from loguru import logger

from ...media.ffmpeg_text import SAYS_NOTHING_RE, extract_ffmpeg_error_summary
from ...media.ffprobe import (
    ProbeError,
    ProbeStalledError,
    ProbeTimeoutError,
    VideoPacket,
    ffprobe_path_for,
    last_video_time_s,
    probe_media,
    video_packets,
)
from ...processing.ffmpeg_exits import (
    DAMAGED_VIDEO_SUMMARY,
    DROP_H264_SEI,
    FALLBACK_CODEC,
    FALLBACK_HWACCEL,
    FALLBACK_IO_ERROR,
    FALLBACK_SIGNAL,
    GPU_CANT_DECODE_VERDICT,
    GPU_LACKS_FORMAT,
    GPU_LOST_COLORS,
    GPU_MISDECODES_GRAYSCALE,
    NO_DECODER_SUMMARY,
    gpu_hand_off,
    gpu_lacks_the_format,
    hwaccel_in,
    input_video_stream,
    side_data_twice_fix,
    video_has_no_decoder,
    video_is_damaged,
    without_sei_args,
)
from ...processing.filter_chain import SDR_TRANSFER_FILTER
from ...processing.hwaccel import hwaccel_decode_args
from ...processing.media_details import is_greyscale_h264, read_media_info
from ...subprocesses.bounded_process import reap_in_background
from ...subprocesses.freeze import Freeze
from ...utils import cause_chain, dies_with_caller, scratch_dir, setpriv_could_not_start
from ..progress import StepProgress, WorkerProgress
from .roll_rule import FRAME_H, FRAME_W, Box, Row

# How much of the end of a file is read for credits. Credits chapters of 400 TV episodes ran a median 72 s and 267 s at
# the 95th percentile, 390 of them within 450 s (the rest were 462-463 s or mislabelled chapters); of 102 movies, 563 s
# at the 95th percentile and 852 s at most.
MOVIE_TAIL_S = 900.0
EPISODE_TAIL_S = 450.0
# Plex reads the last tenth of a file for credits; Automatic never reads less than that on a long file.
TAIL_FRACTION = 0.10
CHUNK_FRAMES = 64
DECODE_TIMEOUT_S = 600.0
PROBE_TIMEOUT_S = 30.0
# A stream whose first this-many video packets are all keyframes is intra-only (ProRes, DNxHD, MJPEG, an all-I H.264):
# every frame is a keyframe. A normal stream's keyframes are a GOP apart (x264 won't put IDR frames closer than
# min-keyint, keyint/10 capped at the frame rate: 23-25 frames at its default keyint of 250, 4 at a 2 s GOP), so 24
# keyframes in a row is never a normal stream.
INTRA_CHECK_PACKETS = 24
# The keyframe spacing the roll rule was measured at: the median gap between keyframes is 2.0 s on the median file of
# the 80 (1.46 s at the 10th percentile, 8.1 s at the 90th). An intra-only stream's keyframe pass keeps one packet per
# this much and drops the rest before they are decoded.
INTRA_ONLY_SPACING_S = 2.0
# Codecs whose FFmpeg decoder never reads -skip_frame, so the keyframe pass would decode every frame: VP9's (vp9.c, up
# to 8.1 and master), which every hwaccel decodes inside. Their packets not flagged as keyframes are dropped before the
# decoder instead. The other decoders honor it (H.264, HEVC, MPEG-1/2, VC-1, MPEG-4 part 2, VP8, AV1 through dav1d or
# a hwaccel), measured per codec. The sections' dense decode (``-skip_frame noref``, Plex's own credits pass) is ignored
# by the same decoders: a VP9 file's dense window decodes every frame, which its bounded window keeps affordable.
SKIP_FRAME_IGNORED = frozenset({"vp9"})
_Y_BYTES = FRAME_W * FRAME_H
# Every showinfo line is matched, `pts_time:NOPTS` included: a line that can't be read has to drop its own frame's row,
# never shift later frames onto an earlier frame's timestamp.
_PTS_RE = re.compile(rb"pts_time:(\S+)")
# NVDEC on a Pascal card hands VP9 Profile 2 (10/12-bit) frames back at a quarter (12-bit: a sixteenth) of their values
# and ffmpeg reports success: no chroma byte of a frame goes above this (a quarter of 255), where real video's sit
# around 128 (a Quadro P5000, driver 580). Previews check their thumbnails for the same loss (``processing.generator``).
_LOST_COLOUR_CHROMA_MAX = 64
_CODEC_NAMES = {
    "h263": "H.263",
    "h264": "H.264",
    "mpeg1video": "MPEG-1",
    "mpeg2video": "MPEG-2",
    "mpeg4": "MPEG-4",
    "prores": "ProRes",
    "vc1": "VC-1",
}
# ffmpeg's closing lines, which end every failed run whatever failed: its progress line, a thread or task ending, and
# "Nothing was written". Left out of the lines a GPU failure keeps for the job log (``GpuDecodeError.stderr_tail``).
_CLOSING_LINE_RE = re.compile(
    r"^frame=|Terminating thread with return code|Task finished with error code|Nothing was written into output file"
)
# How much of ffmpeg's stderr a GPU failure keeps: its last lines that say why, each cut to this many characters.
STDERR_LINES = 4
STDERR_LINE_CHARS = 240
# The GPUs whose decoded frames stay surfaces for the filter graph to download (CUDA, and VAAPI on Intel and AMD);
# any other GPU decodes and lets ffmpeg download each frame itself, as it does for a stream whose surface format isn't
# known (``DOWNLOAD_FORMATS``).
_SURFACE_VENDORS = ("NVIDIA", "INTEL", "AMD")
# The surface format CUDA and VAAPI decode each stream's pixel format into, which hwdownload has to be told: 8-bit
# 4:2:0 into NV12, 10-bit 4:2:0 into P010. Any other (4:2:2, 4:4:4, 12-bit, and MJPEG's full-range yuvj420p, whose
# VAAPI JPEG surfaces aren't reliably NV12) is left to ffmpeg to download: a wrong guess fails the GPU decode.
DOWNLOAD_FORMATS = {"yuv420p": "nv12", "nv12": "nv12", "yuv420p10le": "p010le", "p010le": "p010le"}
# Spare VAAPI decoder surfaces for the frames the filter graph holds while it downloads them: a 4K VAAPI decode on an
# Intel GPU failed without them. Not on CUDA, where this same full-frame hwdownload ran without them on every measured
# set (credit text's and the end-picture check's), and each spare is a full-size NVDEC surface.
EXTRA_HW_FRAMES = 8
# A same-size GPU copy before ``hwdownload`` on VAAPI, so the download syncs this filter's surface and never the
# decoder's: on Intel's driver that sync fails now and then ("Failed to sync surface: 1 (operation failed)" or "34 (HW
# busy now)", ffmpeg exits 251), on AV1 keyframes (15 of 16 runs) and on H.264 once ``fps`` has dropped surfaces (16 of
# 30); with the copy 0 of 40 each. Previews never met it: ``scale_vaapi`` already stands there. Naming a chroma
# location only stops ffmpeg passing the surfaces through untouched: the downloaded frames are the same bytes
# (measured on H.264 8-bit, HEVC and AV1 10-bit).
_VAAPI_COPY = "scale_vaapi=out_chroma_location=left"
# The decoder's verdict that the GPU can't decode the file, as previews look for it (``ffmpeg_runner``): a GPU run is
# stopped at the first one before any frame, instead of failing on every packet to the end of the file.
_CANT_DECODE = GPU_CANT_DECODE_VERDICT.encode()
_STDERR_PEEK_BYTES = 1 << 16
_POLL_S = 0.1
# Progress is reported at most this often: a decode shows its percent, not every frame.
_PROGRESS_EVERY_S = 0.5
_KILL_WAIT_S = 5.0
_READER_JOIN_S = 2.0
_END = object()


class FrameDecodeError(Exception):
    """ffmpeg couldn't decode the frames."""


class ReadStalledError(FrameDecodeError):
    """The file wasn't read: earlier reads of its mount are still stuck. Nothing about the file itself."""


class GpuDecodeError(FrameDecodeError):
    """The GPU decode failed; the worker reruns the file on the CPU.

    Attributes:
        stderr_tail: ffmpeg's last lines that say why (``STDERR_LINES`` of them), for the job log; empty when ffmpeg
            said nothing.
        fallback_kind: Previews' name for the failure (``processing.ffmpeg_exits.FALLBACK_*``: a codec the GPU can't
            decode, a hardware accelerator error, an I/O error, a signal), or None when it names none. Only a hardware
            accelerator error or a signal says the GPU itself is in trouble.
    """

    def __init__(
        self, message: str = "", *, stderr_tail: tuple[str, ...] = (), fallback_kind: str | None = None
    ) -> None:
        super().__init__(message)
        self.stderr_tail = stderr_tail
        self.fallback_kind = fallback_kind


def gpu_failure_lines(exc: BaseException) -> tuple[str, ...]:
    """ffmpeg's last lines for a GPU decode failure (``GpuDecodeError.stderr_tail``), from the error itself or the
    one it was raised from (the detector raises the worker's CPU rerun from it); empty for anything else."""
    for seen in cause_chain(exc):
        if isinstance(seen, GpuDecodeError):
            return seen.stderr_tail
    return ()


class SideDataTwiceError(FrameDecodeError):
    """ffmpeg refused the video for its side data before a frame was read (``side_data_twice_fix``), on any device.

    ``drop_sei_bsf`` is what :func:`decode_command` takes to read it: see :func:`reading_side_data_once`. A node's error
    comes back with the message only (``nodes.remote_ops``): that node has already read the file both ways."""

    def __init__(self, message: str, drop_sei_bsf: str | None = None) -> None:
        super().__init__(message)
        self.drop_sei_bsf = drop_sei_bsf


class GpuReadNothingError(GpuDecodeError):
    """The GPU decode exited cleanly without a frame: the GPU missed them, or the file has none there (it ends before
    its stated length). The credit text detector reads the same file on the CPU to tell which, rather than blaming the
    GPU (``detector.detect_credits_text``); anything else that meets it treats it as any GPU failure."""

    def __init__(self, message: str = "the GPU read no frames in that part of the file") -> None:
        super().__init__(message)


class NoDecoderError(FrameDecodeError):
    """ffmpeg has no decoder at all for the file's video (an unknown or protected codec): no device can decode it, so
    it is the file's failure on a GPU worker too and is never rerun on the CPU, as in previews."""


class DamagedVideoError(NoDecoderError):
    """The video is corrupt in the stretch read: every device splits the same bytes, so it is the file's failure on a
    GPU worker too and is never rerun on the CPU, like :class:`NoDecoderError`."""


class DecodeTimeoutError(FrameDecodeError):
    """The decode ran past its time limit (on the GPU or the CPU: never a reason to rerun on the CPU)."""


class DecodeCancelledError(Exception):
    """The job was cancelled during the decode."""


class KeyframeThinning(NamedTuple):
    """What the first ordinary video stream's first packets say about reading it: which packets the keyframe pass
    drops before the decoder, and the format its decoded GPU surfaces are downloaded in.

    Attributes:
        keep_every: Decode one packet in this many (an intra-only stream), or None.
        drop_non_key: Drop every packet not flagged as a keyframe (a codec in ``SKIP_FRAME_IGNORED``).
        download_format: The surfaces' format (:func:`surface_format`), or None: ffmpeg downloads each frame itself.
    """

    keep_every: int | None = None
    drop_non_key: bool = False
    download_format: str | None = None


def surface_format(pix_fmt: str | None, *, turned: bool) -> str | None:
    """The format a stream's decoded GPU surfaces are downloaded in by the filter graph, or None to let ffmpeg download
    each frame itself.

    A stream FFmpeg shows turned or mirrored is left to ffmpeg: it turns frames in memory but not surfaces, so the
    GPU's frames would be read as stored and the CPU's as shown.

    Args:
        pix_fmt: ffprobe's ``pix_fmt`` for the stream.
        turned: Whether FFmpeg shows the stream turned or mirrored (``probe.shown_turned``).

    Returns:
        ``nv12`` or ``p010le`` (``DOWNLOAD_FORMATS``), or None.
    """
    return None if turned else DOWNLOAD_FORMATS.get(pix_fmt or "")


def tail_length_s(
    *, is_episode: bool, duration_ms: int | None = None, tv_s: int | None = None, movie_s: int | None = None
) -> float:
    """How much of the end is read: the user's window for the file's kind, else the last 450 s of an episode or 900 s
    of anything else, or the last ``TAIL_FRACTION`` of the file when that is longer.

    Args:
        is_episode: The file is a TV episode (a file of unknown kind is not).
        duration_ms: The file's duration, None when unknown (the default length then).
        tv_s: The user's window for episodes, None for Automatic.
        movie_s: The user's window for movies and files of unknown kind, None for Automatic.

    Returns:
        Seconds.
    """
    chosen = tv_s if is_episode else movie_s
    if chosen is not None:
        return float(chosen)
    default_s = EPISODE_TAIL_S if is_episode else MOVIE_TAIL_S
    if duration_ms is None:
        return default_s
    return max(default_s, duration_ms / 1000.0 * TAIL_FRACTION)


def tail_start_s(duration_ms: int, *, tail_s: float) -> float:
    """Where the tail starts.

    Args:
        duration_ms: The file's duration.
        tail_s: The tail's length (:func:`tail_length_s`).

    Returns:
        Seconds from the start of the file, never below 0.
    """
    return max(0.0, duration_ms / 1000.0 - tail_s)


def _scale_filter(download_format: str | None, scale: int) -> str:
    """The one scaler every path ends in: the whole decoded frame to ``scale`` times 320x180 by the nearest pixel.

    Each vendor's own scaler blurs differently (``scale_cuda`` all but samples, ``scale_vaapi`` and swscale's default
    bicubic average), and credit text a few pixels tall was boxed on one vendor and lost on another; the same software
    scaler on every path gives bit-identical frames on NVIDIA, Intel and the CPU. ``download_format`` names the surfaces
    the filter graph downloads first, or is None when the frames arrive already downloaded.
    """
    size = f"{SDR_TRANSFER_FILTER},scale={FRAME_W * scale}:{FRAME_H * scale}:flags=neighbor,format=nv12"
    return size if download_format is None else f"hwdownload,format={download_format},{size}"


def decode_command(
    ffmpeg: str,
    path: str,
    *,
    start_s: float,
    length_s: float | None,
    keyframes_only: bool,
    fps: float | None,
    gpu: str | None,
    gpu_device_path: str | None,
    keep_every: int | None = None,
    drop_non_key: bool = False,
    skip_non_ref: bool = False,
    scale: int = 1,
    download_format: str | None = None,
    ffmpeg_threads: int | None = None,
    drop_sei_bsf: str | None = None,
) -> tuple[list[str], bool]:
    """The ffmpeg command for one decode.

    Args:
        ffmpeg: ffmpeg binary.
        path: The media file (read only).
        start_s: Where decoding starts (``-ss`` before the input, timestamps kept with ``-copyts``).
        length_s: How long to decode, or None to the end.
        keyframes_only: Decode keyframes only (the tail).
        fps: Frames per second to keep (the refine window), or None for every decoded frame.
        gpu: The worker's GPU type, None on a CPU worker.
        gpu_device_path: The worker's device.
        keep_every: Decode one packet in this many of the first ordinary video stream (the one
            :func:`keyframe_thinning` probed), counted from the seek point; the rest are still read from the file but
            dropped before the decoder (an intra-only stream's keyframe pass, where every packet decodes on its own).
        drop_non_key: Drop that stream's packets not flagged as keyframes before the decoder (the keyframe pass of a
            codec whose decoder ignores ``-skip_frame``). With neither, every packet is decoded and the command is
            exactly the plain one.
        skip_non_ref: Skip the frames nothing else is predicted from (``-skip_frame noref``): the dense section read,
            which keeps one frame in two seconds anyway. ``keyframes_only`` wins when both are set.
        scale: Decode frames this many times 320×180 (2: 640×360), on the same scaler.
        download_format: The format of the stream's decoded GPU surfaces (``KeyframeThinning.download_format``). On
            CUDA and VAAPI (``_SURFACE_VENDORS``) the frames then stay surfaces until the filter graph downloads them,
            after ``fps`` has picked the ones kept (on VAAPI through ``_VAAPI_COPY``, with or without ``fps``); None,
            or any other GPU, lets ffmpeg download each frame itself.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads`` (its GPU's entry in ``gpu_config``): ffmpeg's threads
            and filter threads, the flags previews put on a GPU worker's FFmpeg. None or 0, and any decode on the CPU
            (a CPU worker, or a GPU worker's CPU rerun), leave ffmpeg its own thread count, as previews do.
        drop_sei_bsf: The filter that drops the stream's SEI (``SideDataTwiceError.drop_sei_bsf``). An open-GOP H.264
            encode marks its keyframes there, so ``-skip_frame nokey`` would keep only the first one: a
            ``keyframes_only`` decode of H.264 then decodes every frame and keeps the I pictures.

    Returns:
        The argv, and whether decode runs on the GPU.
    """
    keep_on_gpu = gpu in _SURFACE_VENDORS and download_format is not None
    decode = hwaccel_decode_args(gpu, gpu_device_path, keep_on_gpu=keep_on_gpu)
    surfaces = keep_on_gpu and decode.active
    video_filter = _scale_filter(download_format if surfaces else None, scale)
    if surfaces and gpu != "NVIDIA":
        video_filter = f"{_VAAPI_COPY},{video_filter}"
    if fps:
        video_filter = f"fps={fps},{video_filter}"
    picks_i_pictures = keyframes_only and drop_sei_bsf == DROP_H264_SEI
    if picks_i_pictures:
        video_filter = f"select=eq(pict_type\\,I),{video_filter}"
    command = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info"]
    if gpu is not None and ffmpeg_threads is not None and ffmpeg_threads > 0:
        command += ["-threads", str(ffmpeg_threads), "-filter_threads", str(ffmpeg_threads)]
    command += decode.args
    if surfaces and gpu != "NVIDIA":
        command += ["-extra_hw_frames", str(EXTRA_HW_FRAMES)]
    packet_filters = []
    drops = (["not(key)"] if drop_non_key else []) + ([f"mod(n\\,{keep_every})"] if keep_every else [])
    if drops:
        # An input bitstream filter (ffmpeg 7.1+) drops the packets between the demuxer and the decoder: thinned by a
        # filter after it, a 4K ProRes tail still decodes every frame (measured 490 s of CPU per 900 s tail). Only on
        # V:0, the stream that was probed: ffmpeg may decode another video stream, which must not be thinned. ``n``
        # counts packets from the seek and ``key`` is the packet's keyframe flag; ``noise`` drops a packet whose
        # expression is non-zero, so ``+`` drops what either term drops. The comma is escaped from the filter list,
        # and with only ``drop`` set ``noise`` leaves every kept packet's bytes alone.
        packet_filters.append("noise=drop=" + "+".join(drops))
    if drop_sei_bsf is not None:
        command += without_sei_args(",".join([*packet_filters, drop_sei_bsf]))
    elif packet_filters:
        command += ["-bsf:V:0", *packet_filters]
    if keyframes_only:
        command += [] if picks_i_pictures else ["-skip_frame", "nokey"]
    elif skip_non_ref:
        command += ["-skip_frame", "noref"]
    command += ["-ss", f"{start_s:.3f}"]
    if length_s is not None:
        command += ["-t", f"{length_s:.3f}"]
    command += ["-copyts", "-i", path, "-an", "-sn", "-dn", "-fps_mode", "passthrough",
                "-vf", f"{video_filter},showinfo", "-f", "rawvideo", "-"]  # fmt: skip
    return command, decode.active


def _parse_pts(value: bytes, offset_s: float) -> float | None:
    """One ``showinfo`` timestamp as seconds from the start of the file, or None for an unusable one (``NOPTS``)."""
    try:
        return round(float(value) - offset_s, 3)
    except ValueError:
        return None


def container_start_s(
    path: str,
    ffmpeg: str,
    *,
    cancel_check: Callable[[], bool] | None = None,
    timeout_s: float = PROBE_TIMEOUT_S,
) -> float:
    """The container's own first timestamp in seconds, 0.0 when it has none.

    ``-copyts`` reports each frame at the container's timestamp while ``-ss`` seeks from the start of the file. A
    recorded-TV ``.ts`` with a PCR base (30000 s measured on a 40 s capture) would otherwise put every credits answer
    tens of thousands of seconds outside the file.

    Args:
        path: The media file.
        ffmpeg: The ffmpeg binary (ffprobe is taken from beside it).
        cancel_check: True once the job is cancelled; checked before probing (a stalled mount would otherwise hold the
            worker for the probe's timeout after a cancel).
        timeout_s: Hard limit for the probe, so a stalled mount holds the worker for this long plus
            ``bounded_process.KILL_WAIT_S`` at most.

    Raises:
        DecodeCancelledError: Already cancelled (nothing is probed).
        DecodeTimeoutError: ffprobe ran past ``timeout_s``: the file is left alone for a day like a decode that
            timed out, instead of taking a worker every run only to stall again.
        ReadStalledError: Earlier ffprobes are still stuck, so this one wasn't started.
        FrameDecodeError: ffprobe couldn't read the file, so there is no answer this run.
    """
    name = os.path.basename(path)
    if cancel_check and cancel_check():
        raise DecodeCancelledError(f"cancelled before decoding {name}")
    try:
        probe = probe_media(path, ffprobe=ffprobe_path_for(ffmpeg), timeout_s=timeout_s)
    except ProbeTimeoutError as exc:
        raise DecodeTimeoutError(f"reading the start time of {name} timed out after {timeout_s:g} s") from exc
    except ProbeStalledError as exc:
        raise ReadStalledError(f"could not read the start time of {name}: {exc}") from exc
    except ProbeError as exc:
        raise FrameDecodeError(f"could not read the start time of {name}: {exc}") from exc
    return (probe.start_time_ms or 0) / 1000.0


def readable_video_s(
    path: str,
    ffmpeg: str,
    *,
    from_s: float,
    cancel_check: Callable[[], bool] | None = None,
    timeout_s: float = PROBE_TIMEOUT_S,
) -> float | None:
    """How far into the file its video can be read, for a tail that gave no frames on the CPU: a file cut short (a
    download or copy that stopped) keeps its stated duration, and its tail is past its end.

    Read from ``from_s`` (the tail's start) to the end, and from the start of the file when that read finds no packet
    (an MP4's index pointing past its end). ffprobe seeks on the stream's own times, so the container's start time
    (:func:`container_start_s`) is added first: a recording whose times start 30000 s in would otherwise be read whole.
    Each probe has the probe's own time limit.

    Args:
        path: The media file.
        ffmpeg: The ffmpeg binary (ffprobe is taken from beside it).
        from_s: Where the tail starts, in seconds from the start of the file.
        cancel_check: True once the job is cancelled; checked before probing.
        timeout_s: Hard limit for each probe (plus ``bounded_process.KILL_WAIT_S``).

    Returns:
        Seconds from the start of the file to the last video packet; None when that can't be told (ffprobe failed,
        timed out, wasn't started for earlier stuck ones, or read no packet).

    Raises:
        DecodeCancelledError: Already cancelled (nothing is probed).
    """
    name = os.path.basename(path)
    ffprobe = ffprobe_path_for(ffmpeg)
    try:
        start_s = container_start_s(path, ffmpeg, cancel_check=cancel_check, timeout_s=timeout_s)
        end_s = last_video_time_s(path, ffprobe=ffprobe, from_s=from_s + start_s, timeout_s=timeout_s)
        if end_s is None:
            end_s = last_video_time_s(path, ffprobe=ffprobe, from_s=None, timeout_s=timeout_s)
    except (FrameDecodeError, ProbeError) as exc:
        logger.debug("Couldn't tell how far {} can be read: {}", name, exc)
        return None
    return end_s


def keyframe_thinning(path: str, ffmpeg: str, *, cancel_check: Callable[[], bool] | None = None,
                      timeout_s: float = PROBE_TIMEOUT_S) -> KeyframeThinning:  # fmt: skip
    """Which packets the keyframe pass drops before the decoder, from one ffprobe of the first video packets.

    Two kinds of stream make ``-skip_frame nokey`` skip nothing, so the keyframe pass would decode and read every frame
    of the tail for text: as many frames as the keyframe pass would otherwise keep one of (48 for an intra-only
    24 fps stream at ``INTRA_ONLY_SPACING_S``, a VP9 stream's whole GOP), and past the decode timeout on a movie's
    tail on the CPU.

    - An intra-only stream, where every frame is a keyframe. It is told from the first ``INTRA_CHECK_PACKETS`` packet
      flags rather than the codec, so an all-I H.264 or HEVC counts as well as ProRes, DNxHD or MJPEG, and one packet
      is kept per ``INTRA_ONLY_SPACING_S`` over their frame interval.
    - A codec whose decoder ignores ``-skip_frame`` (``SKIP_FRAME_IGNORED``: VP9): its packets not flagged as
      keyframes are dropped. A file whose container flags none in the tail gives the pass no frames, like any file
      without a keyframe in its tail: the CPU reads the tail again after the GPU and finds no roll either.

    Thinning saves the decode and the text detection, not the reading: the tail is still read from disk in full.

    Args:
        path: The media file.
        ffmpeg: The ffmpeg binary (ffprobe is taken from beside it).
        cancel_check: True once the job is cancelled; checked before probing.
        timeout_s: Hard limit for the probe (plus ``bounded_process.KILL_WAIT_S``).

    Returns:
        What to drop, with the stream's surface format. Nothing when neither applies, or when ffprobe fails on the
        packets (not a timeout or a stall, which raise): the file is then read the ordinary way, exactly as before this
        check existed. For a VP9 or
        intra-only file that means every frame of the tail, bounded by ``DECODE_TIMEOUT_S`` (rare: the start time
        probe of the same file has just succeeded).

    Raises:
        DecodeCancelledError: Already cancelled (nothing is probed).
        DecodeTimeoutError: ffprobe ran past ``timeout_s``, as :func:`container_start_s` does.
        ReadStalledError: Earlier ffprobes are still stuck, so this one wasn't started.
    """
    name = os.path.basename(path)
    if cancel_check and cancel_check():
        raise DecodeCancelledError(f"cancelled before decoding {name}")
    try:
        probed = video_packets(path, ffprobe=ffprobe_path_for(ffmpeg), packets=INTRA_CHECK_PACKETS, timeout_s=timeout_s)
    except ProbeTimeoutError as exc:
        raise DecodeTimeoutError(f"reading the video packets of {name} timed out after {timeout_s:g} s") from exc
    except ProbeStalledError as exc:
        raise ReadStalledError(f"could not read the video packets of {name}: {exc}") from exc
    except ProbeError as exc:
        logger.debug("Couldn't read the video packets of {}, so it is read the ordinary way: {}", name, exc)
        return KeyframeThinning()
    return KeyframeThinning(
        _intra_only_stride(probed.packets, name),
        probed.codec in SKIP_FRAME_IGNORED,
        surface_format(probed.pix_fmt, turned=probed.turned),
    )


def _intra_only_stride(packets: tuple[VideoPacket, ...], name: str) -> int | None:
    """One packet in how many an intra-only stream's keyframe pass keeps; None when the packets aren't all keyframes,
    are fewer than ``INTRA_CHECK_PACKETS``, their times give no frame interval, or the stride would be 1."""
    if len(packets) < INTRA_CHECK_PACKETS or not all(packet.keyframe for packet in packets):
        return None
    times = sorted(packet.pts_s for packet in packets if packet.pts_s is not None)
    intervals = [later - earlier for earlier, later in itertools.pairwise(times) if later > earlier]
    if not intervals:
        logger.debug("{} is intra-only but its packets carry no times, so it is read the ordinary way", name)
        return None
    stride = round(INTRA_ONLY_SPACING_S / statistics.median(intervals))
    return stride if stride > 1 else None


def _read_frames(stream: BinaryIO, frames: queue.Queue, stop: threading.Event, y_bytes: int = _Y_BYTES, *,
                 with_colour: bool = False) -> None:  # fmt: skip
    """Reader thread: each whole frame's Y plane (``y_bytes`` long), with ``with_colour`` its chroma after it, into the
    bounded queue, then ``_END``. The first frame always goes in whole, for the check of a GPU decode's frames
    (``_gpu_misdecoded``).

    Every put waits for room for as long as it takes (text detection on the consumer side can take longer per chunk than
    the reader takes to fill the queue), so neither a frame nor the end marker is ever dropped. Only ``stop`` (the
    consumer gave up) ends a wait.
    """
    nv12_bytes = y_bytes * 3 // 2
    first = True

    def put(item: object) -> bool:
        while not stop.is_set():
            try:
                frames.put(item, timeout=_POLL_S)
                return True
            except queue.Full:
                continue
        return False

    try:
        while not stop.is_set():
            data = stream.read(nv12_bytes)
            if len(data) < nv12_bytes:
                break  # end of stream (a partial trailing frame is dropped)
            if not put(data if first or with_colour else data[:y_bytes]):
                return
            first = False
    except (OSError, ValueError):
        pass
    put(_END)


def _said_cant_decode(stderr_file: BinaryIO, offset: int) -> tuple[bool, int]:
    """Whether ffmpeg has written the decoder's verdict that the GPU can't decode the file, at or after ``offset``.

    Read with ``pread``: ffmpeg writes through this same open file, so moving its position would move ffmpeg's writes.

    Returns:
        Whether it has, and where the next look starts (the last bytes again: a verdict may be half written).
    """
    overlap = len(_CANT_DECODE) - 1
    while True:
        data = os.pread(stderr_file.fileno(), _STDERR_PEEK_BYTES, offset)
        if _CANT_DECODE in data:
            return True, offset
        offset += max(0, len(data) - overlap)
        if len(data) < _STDERR_PEEK_BYTES:
            return False, offset


def _gpu_misdecoded(command: list[str], stderr_file: BinaryIO, frame: bytes) -> str | None:
    """Why a GPU decode's frames are wrong although ffmpeg reports success, judged at its first frame; None when they
    aren't. Previews hand the same two cases to the CPU (``processing.generator``).

    - Greyscale H.264 on NVDEC comes out in coloured stripes with its brightness off too (a Quadro P5000 and a TITAN
      RTX; Intel's VAAPI decodes it right). ffmpeg lists it as 4:2:0, so MediaInfo tells it, read only for an input
      ffmpeg lists as H.264 on NVDEC.
    - The decoder lost the colours: no byte of the frame, luma or chroma, above ``_LOST_COLOUR_CHROMA_MAX`` (it
      hands back a quarter of every value or less; a real all-green frame keeps its brightness).

    Args:
        command: The decode's argv (its ``-hwaccel`` names the GPU decoder, its ``-i`` the file).
        stderr_file: ffmpeg's stderr so far, its listing of the input among it.
        frame: The first frame whole, as NV12: the luma plane, then the chroma.

    Returns:
        The reason, worded like ``_gpu_failure``'s, or None.
    """
    if hwaccel_in(command) == "cuda":
        listing = os.pread(stderr_file.fileno(), _STDERR_PEEK_BYTES, 0).decode("utf-8", "replace")
        video = input_video_stream(listing.splitlines())
        if video is not None and video.codec == "h264" and _input_is_greyscale_h264(command):
            return GPU_MISDECODES_GRAYSCALE
    if int(np.max(np.frombuffer(frame, dtype=np.uint8))) <= _LOST_COLOUR_CHROMA_MAX:
        return GPU_LOST_COLORS
    return None


def _input_is_greyscale_h264(command: list[str]) -> bool:
    """Whether the decode's input (its ``-i``) is greyscale H.264, as MediaInfo reads it; False when it can't be read.

    Parse speed 0 reads only the file's start, which ffmpeg has just read: 11 ms warm on a 1080p H.264 movie's mkv.
    """
    try:
        source = command[command.index("-i") + 1]
        return is_greyscale_h264(read_media_info(source, ffmpeg_path=command[0], parse_speed=0))
    except (ValueError, IndexError, OSError, RuntimeError):
        return False


def _latest_pts(stderr_file: BinaryIO, offset: int) -> tuple[bytes | None, int]:
    """The last ``showinfo`` timestamp ffmpeg has written to its stderr file at or after ``offset``.

    Read with ``pread``, as :func:`_said_cant_decode` does. Only whole lines count (a half-written timestamp would read
    short), so the next look starts after the last newline seen.

    Returns:
        The timestamp's text or None, and where the next look starts.
    """
    latest = None
    while True:
        data = os.pread(stderr_file.fileno(), _STDERR_PEEK_BYTES, offset)
        whole = data[: data.rfind(b"\n") + 1]
        found = _PTS_RE.findall(whole)
        if found:
            latest = found[-1]
        offset += len(whole)
        if len(data) < _STDERR_PEEK_BYTES or not whole:
            return latest, offset


def _kill(proc: subprocess.Popen) -> None:
    """Kill ffmpeg's whole process group (it runs in its own session) and wait a bounded time for it."""
    if proc.poll() is None:  # a collected process's id may already be another process's
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_KILL_WAIT_S)


def _kill_on_cancel(
    proc: subprocess.Popen, cancel_check: Callable[[], bool], done: threading.Event, cancelled: threading.Event
) -> None:
    """Watcher thread: kill ffmpeg's group as soon as the job is cancelled, whatever the decode loop is waiting on.

    The loop itself looks at the cancel only between chunks, and one chunk's text detection can take a fresh app's whole
    helper start and self-test (10-14 s on a slow GPU): ffmpeg would decode on through all of it.
    ``cancelled`` tells the loop the kill was the cancel's, not ffmpeg failing.
    """
    while not done.wait(_POLL_S):
        if cancel_check():
            cancelled.set()
            _kill(proc)
            return


def _reap(proc: subprocess.Popen, reader: threading.Thread) -> None:
    reader.join()
    with contextlib.suppress(OSError, ValueError):
        assert proc.stdout is not None
        proc.stdout.close()
    with contextlib.suppress(OSError):
        proc.wait()


def _release(proc: subprocess.Popen, reader: threading.Thread, stop: threading.Event, name: str) -> None:
    """Let go of the decode without ever blocking the worker on its pipe.

    A process stuck in an uninterruptible read (a stalled network mount) or anything else still holding the pipe keeps
    the reader blocked in ``read()``; closing the pipe then would wait on the reader's buffer lock. Such handles go to
    a daemon reaper that closes them once the reader lets go.
    """
    stop.set()
    reader.join(timeout=_READER_JOIN_S)
    if reader.is_alive() or proc.poll() is None:
        collect = functools.partial(_reap, proc, reader)
        reap_in_background(proc, what=f"ffmpeg for {name}", reaper_name="credits-frames-reaper", collect=collect)
        return
    with contextlib.suppress(OSError, ValueError):
        assert proc.stdout is not None
        proc.stdout.close()


def run_decode(
    command: list[str],
    *,
    hw_active: bool,
    detect_boxes: Callable[[np.ndarray], list[tuple[Box, ...]]],
    pts_offset_s: float,
    cancel_check: Callable[[], bool] | None = None,
    timeout_s: float = DECODE_TIMEOUT_S,
    chunk_frames: int = CHUNK_FRAMES,
    name: str = "",
    scale: int = 1,
    pause_check: Callable[[], bool] | Freeze | None = None,
    progress_callback: WorkerProgress | None = None,
    window_start_s: float = 0.0,
    window_length_s: float | None = None,
    with_colour: bool = False,
) -> list[Row]:
    """Run one decode and read its text boxes chunk by chunk.

    Args:
        command: From :func:`decode_command`.
        hw_active: Decode runs on the GPU (a failure is then a :class:`GpuDecodeError`).
        detect_boxes: Text boxes for (n, 180 × scale, 320 × scale) uint8 luma planes, one ``(left, top, right, bottom)``
            tuple per box in those planes' pixels.
        pts_offset_s: The container's own first timestamp, subtracted from every row so they are seconds from the start
            of the file (see :func:`container_start_s`). Required, and 0.0 only for a container that starts at 0: a
            default would quietly hand back a recording's raw timestamps, tens of thousands of seconds out.
        cancel_check: True once the job is cancelled; checked between chunks and while ffmpeg exits, and by a watcher
            that kills ffmpeg within ``_POLL_S`` of a cancel even while a text detection call is in flight (the call
            itself runs to its end; nothing is sent after it).
        timeout_s: Time limit for the decode, checked between chunks: the worker is released within ``timeout_s`` plus
            one text detection call plus 7 s (the bounded kill and reader waits), not counting time paused. A stalled
            network mount must not hold a worker.
        chunk_frames: Frames per text detection request.
        name: The file's name for messages.
        scale: The frames are this many times 320×180 (the command's own ``scale``).
        pause_check: True while everything is paused (:class:`freeze.Freeze`): no ffmpeg starts, a running one's
            process group is stopped where it is until the resume, no text detection runs meanwhile, and the time
            limit moves out by the time paused. A cancel still ends the decode. A :class:`freeze.Freeze` keeps adding
            up its time paused across decodes.
        progress_callback: The worker row's progress callback; told how far the decode is through its window, from the
            timestamps ffmpeg has written so far, at most every ``_PROGRESS_EVERY_S``.
        window_start_s: Seconds from the start of the file the decode starts at (``decode_command``'s ``start_s``).
        window_length_s: Seconds the decode covers; None (the caller doesn't know) reports nothing.
        with_colour: ``detect_boxes`` gets each frame whole, as NV12: the luma plane's rows, then half as many rows of
            U and V bytes in turn.

    Returns:
        ``(pts, box count, luma, boxes)`` per frame, in decode order, the boxes in the 320×180 frame's pixels at every
        scale (each index divided by ``scale``), which is what the roll rule's pixel numbers are measured in. A frame
        ffmpeg gave no timestamp for is left out; the frames around it keep their own.

    Raises:
        DecodeCancelledError: Cancelled (ffmpeg is killed).
        GpuReadNothingError: The GPU decode exited cleanly without a frame.
        SideDataTwiceError: ffmpeg refused the video for its side data before a frame was read.
        NoDecoderError: ffmpeg has no decoder for the file's video, on the GPU or the CPU.
        DamagedVideoError: The video is corrupt in the stretch read, on the GPU or the CPU.
        GpuDecodeError: The GPU decode exited non-zero, or was stopped at the decoder's verdict that the GPU can't
            decode the file (before any frame; a CPU decode is never stopped), or at a first frame the GPU decoded
            wrong (``_gpu_misdecoded``: a codec it lacks, as previews call it).
        DecodeTimeoutError: The decode (on the GPU or the CPU) ran past ``timeout_s``; ffmpeg is killed.
        FrameDecodeError: ffmpeg couldn't be started, a CPU decode exited non-zero, text detection answered boxes for a
            number of frames it wasn't asked or boxes that aren't four numbers each, or a clean exit wrote a number of
            timestamps that doesn't match the frames.
    """
    boxes: list[tuple[Box, ...]] = []
    luma: list[float] = []
    pending: list[bytes] = []
    stop = threading.Event()
    # Two chunks in flight (7.4 MB of luma at 64 frames). Unbounded, a decoder faster than text detection would buffer
    # the whole tail: 671 keyframes on the measured 4K movie, 39 MB per worker. At scale 2 :func:`decode_rows` asks for
    # a quarter of the frames per chunk, so the queue and each chunk's copies on the way to the helper (the planes,
    # their bytes, the request) hold the same bytes as at 320x180, about 22 MB per worker at the peak.
    frames: queue.Queue = queue.Queue(maxsize=chunk_frames * 2)
    freeze = Freeze.of(pause_check)
    freeze.hold(cancel_check=cancel_check, name=name)
    if cancel_check and cancel_check():
        raise DecodeCancelledError(f"cancelled before decoding {name}")
    deadline = freeze.clock() + timeout_s
    y_bytes = _Y_BYTES * scale * scale
    stderr_seen = 0
    first_frame = True
    misdecoded: str | None = None
    step = StepProgress.maybe(progress_callback, window_length_s, clock=freeze.clock)
    progress_seen, progress_at = 0, 0.0

    def report_progress(*, final: bool = False) -> None:
        nonlocal progress_seen, progress_at
        now = time.monotonic()
        if step is None or (not final and now - progress_at < _PROGRESS_EVERY_S):
            return
        progress_at = now
        latest, progress_seen = _latest_pts(stderr_file, progress_seen)
        pts = None if latest is None else _parse_pts(latest, pts_offset_s)
        if pts is not None:
            step.update(pts - window_start_s)

    def flush() -> None:
        planes = np.frombuffer(b"".join(pending), dtype=np.uint8).reshape(len(pending), -1, FRAME_W * scale)
        found = detect_boxes(planes)
        if len(found) != len(pending):
            raise FrameDecodeError(f"text detection answered {len(found)} frames' boxes for {len(pending)} frames")
        try:
            # Floor division keeps inclusive indices inclusive: 0..639 across becomes 0..319.
            boxes.extend(
                tuple((int(a) // scale, int(b) // scale, int(c) // scale, int(d) // scale) for a, b, c, d in frame)
                for frame in found
            )
        except (TypeError, ValueError) as exc:
            # The helper's own answer is checked before it gets here; this is any other text detector's, and the
            # caller only handles the decode errors this module names.
            raise FrameDecodeError(f"text detection answered boxes that aren't four numbers each: {exc}") from exc
        luma.extend(round(float(plane.mean()), 1) for plane in planes[:, : FRAME_H * scale])
        pending.clear()

    try:
        stderr_file = tempfile.TemporaryFile(dir=scratch_dir())
    except OSError as exc:
        # The scratch folder, or too many open files: this machine's trouble, so it isn't recorded as the file's
        # failure.
        raise ReadStalledError(f"couldn't make a temporary file to decode {name}: {exc}") from exc
    with stderr_file:
        try:
            run_args, preexec = dies_with_caller(command)
            # Its own session, so a kill reaches everything ffmpeg started; the app's process group is never signalled.
            proc = subprocess.Popen(
                run_args,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                start_new_session=True,
                preexec_fn=preexec,
            )
        except OSError as exc:
            raise FrameDecodeError(f"could not run {command[0]} for {name}: {exc}") from exc
        reader = threading.Thread(
            target=_read_frames, args=(proc.stdout, frames, stop, y_bytes), kwargs={"with_colour": with_colour},
            daemon=True, name="credits-frames",
        )  # fmt: skip
        try:
            reader.start()
        except RuntimeError as exc:
            # No thread to be had (a process limit). Nothing about the file, so it isn't recorded as the file's failure;
            # and outside the block below, whose release would join a thread that never started.
            _kill(proc)
            assert proc.stdout is not None
            proc.stdout.close()
            raise ReadStalledError(f"couldn't start a thread to read {name}: {exc}") from exc
        done, cancelled = threading.Event(), threading.Event()
        watcher = None
        try:
            if cancel_check is not None:
                watcher = threading.Thread(
                    target=_kill_on_cancel, args=(proc, cancel_check, done, cancelled), daemon=True,
                    name="credits-cancel",
                )  # fmt: skip
                try:
                    watcher.start()
                except RuntimeError as exc:  # no thread to be had (a process limit): the loop's own checks remain
                    logger.warning("No cancel watcher for the decode of {}: {}", name, exc)
                    watcher = None
            while True:
                freeze.hold(proc, cancel_check=cancel_check, name=name)
                if cancelled.is_set() or (cancel_check and cancel_check()):
                    raise DecodeCancelledError(f"cancelled while decoding {name}")
                if freeze.clock() > deadline:
                    raise DecodeTimeoutError(f"decoding {name} timed out after {timeout_s:g} s")
                report_progress()
                try:
                    item = frames.get(timeout=_POLL_S)
                except queue.Empty:
                    if not reader.is_alive() and frames.empty():
                        break  # the reader died without its end marker (it only returns early once stopped)
                    if hw_active and not boxes and not pending:
                        cant_decode, stderr_seen = _said_cant_decode(stderr_file, stderr_seen)
                        if cant_decode:
                            # Left alone, ffmpeg fails on every packet to the end of the file (41 s for 4 s of a
                            # 25-minute AV1 file on a GPU without AV1 decode; 120 s and the time limit in production).
                            logger.debug("The GPU can't decode {}: its decode is stopped at ffmpeg's verdict", name)
                            _kill(proc)
                            break
                    continue
                if item is _END:
                    break
                if first_frame:
                    first_frame = False
                    misdecoded = _gpu_misdecoded(command, stderr_file, item) if hw_active else None
                    if misdecoded is not None:
                        logger.debug("{}: {}; its GPU decode is stopped at the first frame", name, misdecoded)
                        _kill(proc)
                        break
                    if not with_colour:
                        item = item[:y_bytes]
                pending.append(item)
                if len(pending) == chunk_frames:
                    flush()
            if cancelled.is_set():
                raise DecodeCancelledError(f"cancelled while decoding {name}")
            if pending:
                flush()
            while proc.poll() is None:  # ffmpeg can outlive its output; a cancel here must not wait for the deadline
                freeze.hold(proc, cancel_check=cancel_check, name=name)
                if cancel_check and cancel_check():
                    raise DecodeCancelledError(f"cancelled while decoding {name}")
                if freeze.clock() > deadline:
                    raise DecodeTimeoutError(f"decoding {name} timed out after {timeout_s:g} s")
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=_POLL_S)
            if cancelled.is_set():
                # Killed by the watcher during the last text detection call: the exit code is the kill's, not ffmpeg's.
                raise DecodeCancelledError(f"cancelled while decoding {name}")
            returncode = proc.returncode
            if returncode == 0:
                report_progress(
                    final=True
                )  # unthrottled: the row ends at the last frame, not at the last throttled look
        except BaseException:
            if not cancelled.is_set():  # the watcher already killed the whole group (its pid may be reaped by now)
                _kill(proc)
            raise
        finally:
            done.set()
            if watcher is not None:
                # It returns within a poll once ``done`` is set; one still in its own bounded kill is a daemon that
                # ends by itself, so the worker isn't held for it.
                watcher.join(2 * _POLL_S)
            _release(proc, reader, stop, name)
        stderr_file.seek(0)
        stderr = stderr_file.read()
    if misdecoded is not None:
        raise GpuDecodeError(misdecoded, fallback_kind=FALLBACK_CODEC)
    if returncode != 0:
        lines = stderr.decode("utf-8", "replace").splitlines()
        drop_sei_bsf = side_data_twice_fix(returncode, lines)
        if drop_sei_bsf is not None and not boxes:  # ``detect_boxes`` may keep what it was given
            raise SideDataTwiceError(f"{name} stores its 3D layout or rotation twice", drop_sei_bsf)
        lines = [line for line in lines if not SAYS_NOTHING_RE.search(line)]
        logger.debug("ffmpeg exited {} decoding {}; its last lines: {}", returncode, name, "\n".join(lines[-8:]))
        unstarted = setpriv_could_not_start(returncode, lines)
        if unstarted is not None:
            raise FrameDecodeError(f"could not run {command[0]} for {name}: {unstarted}")
        if video_has_no_decoder(lines):
            raise NoDecoderError(NO_DECODER_SUMMARY)
        if video_is_damaged(returncode, lines):
            raise DamagedVideoError(DAMAGED_VIDEO_SUMMARY)
        if hw_active:
            said = [line.strip()[:STDERR_LINE_CHARS] for line in lines if not _CLOSING_LINE_RE.search(line)]
            kind = _gpu_failure_kind(returncode, lines, hwaccel_in(command))
            raise GpuDecodeError(
                _gpu_failure(returncode, lines, name, kind),
                stderr_tail=tuple(line for line in said if line)[-STDERR_LINES:],
                fallback_kind=kind,
            )
        raise FrameDecodeError(_with_ffmpegs_error(f"ffmpeg exited {returncode} decoding {name} on the CPU", lines))
    if not boxes and hw_active:
        raise GpuReadNothingError()
    pts = [_parse_pts(value, pts_offset_s) for value in _PTS_RE.findall(stderr)]
    if len(pts) != len(boxes):
        # ffmpeg exited cleanly, so a showinfo line per frame is the contract. Pairing anyway would put a frame's boxes
        # on another frame's timestamp and store a credits start at the wrong second; the file is skipped instead.
        raise FrameDecodeError(f"ffmpeg wrote {len(pts)} timestamps for {len(boxes)} frames of {name}")
    rows = [(p, len(boxes[i]), luma[i], boxes[i]) for i in range(len(boxes)) if (p := pts[i]) is not None]
    if len(rows) != len(boxes):
        logger.warning("{} frames of {} have no timestamp and are dropped", len(boxes) - len(rows), name)
    return rows


def _gpu_failure_kind(returncode: int, stderr_lines: list[str], hwaccel: str | None) -> str | None:
    """Previews' name for a failed GPU decode (``FALLBACK_*`` of ``gpu_hand_off``), or None when it names none.

    The decoder's own "can't decode" verdict is a codec the GPU lacks, whatever else ffmpeg printed after it.
    ``hwaccel`` is the command's GPU decoder (``-hwaccel``), which decides the codecs it decodes.
    """
    if any(GPU_CANT_DECODE_VERDICT in line for line in stderr_lines):
        return FALLBACK_CODEC
    hand_off = gpu_hand_off(returncode, stderr_lines, stderr_lines, stopped_part_way=False, hwaccel=hwaccel)
    return hand_off[0] if hand_off else None


def _gpu_failure(returncode: int, stderr_lines: list[str], name: str, kind: str | None) -> str:
    """Why a GPU decode failed, as previews names the same failure before its CPU rerun (``gpu_hand_off``).

    Every GPU failure is rerun on the CPU; this only words it. Previews' classifier judges the exit code and stderr
    (``kind``, from :func:`_gpu_failure_kind`: an unsupported codec, a hardware accelerator error, an I/O error, a
    signal); a failure it names none of (a stall or a part-way stop can't come from here) quotes ffmpeg's error line.
    """
    said_cant_decode = any(GPU_CANT_DECODE_VERDICT in line for line in stderr_lines)
    if kind == FALLBACK_CODEC:
        codec = _video_codec(stderr_lines)
        video = f"{codec} video" if codec else "video"
        # No exit code after the decoder's verdict: a run stopped at it (``run_decode``) exits with the kill's.
        exited = "" if said_cant_decode else f" (ffmpeg exited {returncode})"
        if gpu_lacks_the_format(stderr_lines, stderr_lines):
            return f"{GPU_LACKS_FORMAT} this file's {video}{exited}"
        return f"the GPU can't decode this file's {video}{exited}"
    if kind == FALLBACK_HWACCEL:
        return f"the GPU's decoder hit a hardware or driver error (ffmpeg exited {returncode})"
    if kind == FALLBACK_IO_ERROR:
        return (
            f"ffmpeg couldn't read the file (an I/O error, ffmpeg exited {returncode}); if this keeps happening, "
            "check the disk or network share it is on"
        )
    if kind == FALLBACK_SIGNAL:
        return f"ffmpeg was stopped by a signal (exit {returncode})"
    return _with_ffmpegs_error(f"ffmpeg exited {returncode} decoding {name} on the GPU", stderr_lines)


def _video_codec(stderr_lines: list[str]) -> str | None:
    """The decoded video stream's codec as people know it (AV1, HEVC, H.264), from ffmpeg's listing of the input."""
    video = input_video_stream(stderr_lines)
    return None if video is None else _CODEC_NAMES.get(video.codec, video.codec.upper())


def _with_ffmpegs_error(message: str, stderr_lines: list[str]) -> str:
    """``message`` with the error line ffmpeg ended on, whole (previews' ``extract_ffmpeg_error_summary``)."""
    error = extract_ffmpeg_error_summary(stderr_lines)
    return f"{message}: {error}" if error else message


def reading_side_data_once(decode: Callable[[str | None], list[Row]], name: str) -> list[Row]:
    """``decode(None)``, then ``decode(drop_sei_bsf)`` on the same device for a video ffmpeg refused for its side data.

    Args:
        decode: One decode with that ``drop_sei_bsf`` for :func:`decode_command`.
        name: The file's name, for the log.

    Raises:
        Everything ``decode`` raises; :class:`SideDataTwiceError` only from its second run.
    """
    try:
        return decode(None)
    except SideDataTwiceError as exc:
        logger.debug("{} stores its 3D layout or rotation twice; reading it again without the stream's copy", name)
        return decode(exc.drop_sei_bsf)


def decode_rows(
    path: str,
    *,
    ffmpeg: str,
    start_s: float,
    length_s: float | None,
    keyframes_only: bool,
    fps: float | None,
    gpu: str | None,
    gpu_device_path: str | None,
    detect_boxes: Callable[[np.ndarray], list[tuple[Box, ...]]],
    cancel_check: Callable[[], bool] | None = None,
    timeout_s: float = DECODE_TIMEOUT_S,
    start_time_s: float,
    keep_every: int | None = None,
    drop_non_key: bool = False,
    skip_non_ref: bool = False,
    scale: int = 1,
    download_format: str | None = None,
    pause_check: Callable[[], bool] | Freeze | None = None,
    ffmpeg_threads: int | None = None,
    progress_callback: WorkerProgress | None = None,
    duration_s: float | None = None,
    with_colour: bool = False,
) -> list[Row]:
    """:func:`decode_command` then :func:`run_decode` (other arguments as there; ``scale`` goes to both).

    Rows come back as seconds from the start of the file, whatever timestamps the container carries.

    A refine decode (``fps`` set) reports the fps filter's own grid, not the time of the frame it kept. The filter
    rounds to the nearest slot, so a row holds the frame shown half a step less one source frame after its time
    (12 real files at 23.976 to 29.97 fps: 0.46-0.50 s at 1 fps, 0.96-1.00 s at 0.5 fps). Times of what a
    row shows are left as they are: text first seen in a row began within half a step either side of it, so a start
    read from rows has no lean early or late (26 real credits starts against every frame read for text: 22 within
    0.52 s, median difference 0.00 s; of the other 4, 3 were late and 1 was 1.06 s early). Reporting the frame's own
    time would make every start late by half a step on average instead.

    Args:
        start_time_s: The container's first timestamp (:func:`container_start_s`), from a probe made **in this run**:
            the store never keeps a start time, and a stale or defaulted 0.0 would put a recording's answers 30000 s
            out.
        progress_callback: As :func:`run_decode`.
        duration_s: The file's length, for a decode to its end (``length_s`` None); without it such a decode reports no
            progress.
        with_colour: As :func:`run_decode`.

    Raises:
        DecodeCancelledError: Already cancelled (nothing is decoded), plus everything :func:`run_decode` raises.
    """
    # A quarter of the frames per text detection request at 640x360: the same pixels, so the helper's per-request
    # timeout (``textdet_helper.REQUEST_TIMEOUT_S``, sized for 64 frames at 320x180) and the frame queue's bytes hold.
    return _decode_window(
        path, ffmpeg=ffmpeg, chunk_frames=max(1, CHUNK_FRAMES // (scale * scale)), start_s=start_s, length_s=length_s,
        keyframes_only=keyframes_only, fps=fps, gpu=gpu, gpu_device_path=gpu_device_path, detect_boxes=detect_boxes,
        cancel_check=cancel_check, timeout_s=timeout_s, start_time_s=start_time_s, keep_every=keep_every,
        drop_non_key=drop_non_key, skip_non_ref=skip_non_ref, scale=scale, download_format=download_format,
        pause_check=pause_check, ffmpeg_threads=ffmpeg_threads, progress_callback=progress_callback,
        duration_s=duration_s, with_colour=with_colour,
    )  # fmt: skip


def _decode_window(
    path: str,
    *,
    ffmpeg: str,
    chunk_frames: int,
    start_s: float,
    length_s: float | None,
    detect_boxes: Callable[[np.ndarray], list[tuple[Box, ...]]],
    cancel_check: Callable[[], bool] | None,
    timeout_s: float,
    start_time_s: float,
    scale: int,
    pause_check: Callable[[], bool] | Freeze | None,
    progress_callback: WorkerProgress | None,
    duration_s: float | None = None,
    with_colour: bool = False,
    **command_args: Any,
) -> list[Row]:
    """:func:`decode_rows` with its text detection request's frame count given; ``command_args`` are the rest of
    :func:`decode_command`'s."""
    name = os.path.basename(path)
    if cancel_check and cancel_check():
        raise DecodeCancelledError(f"cancelled before decoding {name}")

    def decode(drop_sei_bsf: str | None) -> list[Row]:
        command, hw_active = decode_command(ffmpeg, path, start_s=start_s, length_s=length_s, scale=scale,
                                            drop_sei_bsf=drop_sei_bsf, **command_args)  # fmt: skip
        return run_decode(command, hw_active=hw_active, detect_boxes=detect_boxes, cancel_check=cancel_check,
                          pause_check=pause_check, timeout_s=timeout_s, pts_offset_s=start_time_s, name=name,
                          scale=scale, chunk_frames=chunk_frames, progress_callback=progress_callback,
                          window_start_s=start_s, with_colour=with_colour,
                          window_length_s=_window_length_s(start_s, length_s, duration_s))  # fmt: skip

    return reading_side_data_once(decode, name)


def _window_length_s(start_s: float, length_s: float | None, duration_s: float | None) -> float | None:
    """Seconds a decode covers: ``length_s``, else up to the file's end; None when unknown or already past the end."""
    if length_s is not None:
        return length_s
    if duration_s is None or duration_s <= start_s:
        return None
    return duration_s - start_s


def read_text_at(
    path: str,
    *,
    ffmpeg: str,
    at_s: float,
    scale: int,
    gpu: str | None,
    gpu_device_path: str | None,
    read_text: Callable[[np.ndarray], list[list[str]]],
    cancel_check: Callable[[], bool] | None = None,
    timeout_s: float = DECODE_TIMEOUT_S,
    start_time_s: float,
    download_format: str | None = None,
    pause_check: Callable[[], bool] | Freeze | None = None,
    ffmpeg_threads: int | None = None,
    progress_callback: WorkerProgress | None = None,
) -> list[str]:
    """The words on the frame at ``at_s``: one second decoded at 1 fps and ``scale`` times 320x180 exactly as a refine
    window is (the worker's device, the one scaler), and its frame read (a card at a credits start).

    Args:
        path: The media file (read only).
        ffmpeg: ffmpeg binary.
        at_s: The frame's time, seconds from the start of the file.
        scale: The frame size in multiples of 320x180 (``cards.READ_SCALE``).
        gpu: The worker's GPU type, None on a CPU worker.
        gpu_device_path: The worker's device.
        read_text: The words on each of (n, H, W) uint8 luma planes.
        cancel_check: As :func:`decode_rows`.
        timeout_s: As :func:`decode_rows`.
        start_time_s: As :func:`decode_rows`.
        download_format: As :func:`decode_rows`.
        pause_check: As :func:`decode_rows`.
        ffmpeg_threads: As :func:`decode_rows`.
        progress_callback: As :func:`run_decode` (the window is the one second decoded).

    Returns:
        The frame's text, one entry per box the detection model finds on it, top to bottom; empty when ffmpeg gave no
        frame there.

    Raises:
        Everything :func:`decode_rows` raises.
    """
    lines: list[list[str]] = []

    def read(planes: np.ndarray) -> list[tuple[Box, ...]]:
        if not lines:  # a second frame (``-t 1`` at 1 fps can give two) isn't read
            lines.extend(read_text(planes))
        return [() for _ in planes]

    # One frame per request: a card's full-size frame is read on its own, not with others.
    _decode_window(path, ffmpeg=ffmpeg, chunk_frames=1, start_s=at_s, length_s=1.0, keyframes_only=False, fps=1,
                   gpu=gpu, gpu_device_path=gpu_device_path, scale=scale, download_format=download_format,
                   ffmpeg_threads=ffmpeg_threads, detect_boxes=read, cancel_check=cancel_check, pause_check=pause_check,
                   timeout_s=timeout_s, start_time_s=start_time_s, progress_callback=progress_callback)  # fmt: skip
    return lines[0] if lines else []
