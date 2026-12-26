"""Ask an NVIDIA GPU how the decode of each frame of a video went.

FFmpeg decodes on NVIDIA but never asks the driver whether a frame was damaged, so it stays silent about damage the GPU
saw and hid. This helper feeds the video to the driver itself and asks after every frame. It runs as a process of its
own (``python -I nvdec.py <ffmpeg> <file> <gpu index>``), so a driver crash can't take the app with it. It uses the
standard library only.

It speaks as FFmpeg does with ``-progress pipe:1 -v level+...``: ``out_time_us=`` lines on stdout, damage on stderr. The
one FFmpeg that splits the file also decodes its audio, so the file is read once.
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import time

# Exit code: this GPU or driver can't decode the video; nothing is said about the file.
UNSUPPORTED = 3
CODECS = {"h264": 4, "hevc": 8}
CHUNK = 1 << 20
# cuvidDecodeStatus: still decoding, an error, an error the decoder covered up.
IN_PROGRESS, BAD = 1, (8, 9)
STATUS_WAIT_S = 5.0
SPARE_SURFACES = 4
_PREFER_CUVID = 4

_ul, _int, _uint, _ptr, _short, _byte, _ll = (
    ctypes.c_ulong,
    ctypes.c_int,
    ctypes.c_uint,
    ctypes.c_void_p,
    ctypes.c_short,
    ctypes.c_ubyte,
    ctypes.c_longlong,
)
_WINDOWS = os.name == "nt"
_callback = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)


class _CreateInfo(ctypes.Structure):
    """``CUVIDDECODECREATEINFO``."""

    _fields_ = [
        ("width", _ul),
        ("height", _ul),
        ("surfaces", _ul),
        ("codec", _int),
        ("chroma", _int),
        ("flags", _ul),
        ("bit_depth_minus8", _ul),
        ("intra_only", _ul),
        ("max_width", _ul),
        ("max_height", _ul),
        ("reserved1", _ul),
        ("display_area", _short * 4),
        ("output_format", _int),
        ("deinterlace", _int),
        ("target_width", _ul),
        ("target_height", _ul),
        ("output_surfaces", _ul),
        ("lock", _ptr),
        ("target_rect", _short * 4),
        ("histogram", _ul),
        ("reserved2", _ul * 4),
    ]


class _Format(ctypes.Structure):
    """``CUVIDEOFORMAT``."""

    _fields_ = [
        ("codec", _int),
        ("rate_num", _uint),
        ("rate_den", _uint),
        ("progressive", _byte),
        ("luma_minus8", _byte),
        ("chroma_minus8", _byte),
        ("min_surfaces", _byte),
        ("coded_width", _uint),
        ("coded_height", _uint),
        ("display_area", _int * 4),
        ("chroma", _int),
        ("bitrate", _uint),
        ("aspect", _int * 2),
        ("signal", _byte * 4),
        ("header_length", _uint),
    ]


class _Shown(ctypes.Structure):
    """``CUVIDPARSERDISPINFO``."""

    _fields_ = [
        ("index", _int),
        ("progressive", _int),
        ("top_first", _int),
        ("repeat_first", _int),
        ("timestamp", _ll),
    ]


_ON_FORMAT = _callback(_int, _ptr, ctypes.POINTER(_Format))
_ON_PICTURE = _callback(_int, _ptr, _ptr)
_ON_SHOW = _callback(_int, _ptr, ctypes.POINTER(_Shown))


class _ParserParams(ctypes.Structure):
    """``CUVIDPARSERPARAMS``."""

    _fields_ = [
        ("codec", _int),
        ("max_surfaces", _uint),
        ("clock_rate", _uint),
        ("error_threshold", _uint),
        ("display_delay", _uint),
        ("bits", _uint),
        ("reserved1", _uint * 4),
        ("user_data", _ptr),
        ("on_format", _ON_FORMAT),
        ("on_picture", _ON_PICTURE),
        ("on_show", _ON_SHOW),
        ("on_operating_point", _ptr),
        ("on_sei", _ptr),
        ("reserved2", _ptr * 5),
        ("extended", _ptr),
    ]


class _Packet(ctypes.Structure):
    """``CUVIDSOURCEDATAPACKET``; flag 1 ends the stream."""

    _fields_ = [("flags", _ul), ("size", _ul), ("payload", _ptr), ("timestamp", _ll)]


class _Status(ctypes.Structure):
    """``CUVIDGETDECODESTATUS``."""

    _fields_ = [("status", _int), ("reserved1", _uint * 31), ("reserved2", _ptr * 8)]


# Out of memory, no device, a lost context, broken memory, not permitted, unknown: the GPU's trouble, not the file's.
DRIVER_TROUBLE = frozenset((2, 3, 4, 46, 100, 101, 201, 214, 304, 400, 709, 800, 801, 999))


class Unsupported(Exception):
    """This GPU or driver can't decode the video."""


def _load(windows: str, linux: str):
    try:
        return ctypes.WinDLL(windows) if _WINDOWS else ctypes.CDLL(linux)  # type: ignore[attr-defined,unused-ignore]
    except OSError as exc:
        raise Unsupported(f"{windows if _WINDOWS else linux}: {exc}") from exc


def _checked(result: int, what: str) -> None:
    if result:
        raise Unsupported(f"{what} failed ({result})")


class Decoder:
    """One video's decode: give it the stream in pieces, read ``frames`` and what was reported."""

    def __init__(self, codec: str, gpu_index: int, on_damage) -> None:
        self.frames = 0
        self.problem = ""
        self._size = (0, 0, 0)
        self._surfaces = 0
        self._decoder = _ptr()
        self._on_damage = on_damage
        cuda = _load("nvcuda.dll", "libcuda.so.1")
        self._nv = nv = _load("nvcuvid.dll", "libnvcuvid.so.1")
        nv.cuvidDecodePicture.argtypes = [_ptr, _ptr]
        nv.cuvidGetDecodeStatus.argtypes = [_ptr, _int, _ptr]
        nv.cuvidDestroyDecoder.argtypes = [_ptr]
        nv.cuvidDestroyVideoParser.argtypes = [_ptr]
        nv.cuvidParseVideoData.argtypes = [_ptr, _ptr]
        _checked(cuda.cuInit(0), "cuInit")
        device, context = _int(), _ptr()
        _checked(cuda.cuDeviceGet(ctypes.byref(device), gpu_index), "cuDeviceGet")
        _checked(cuda.cuCtxCreate_v2(ctypes.byref(context), 0, device), "cuCtxCreate")
        # Kept on the object: the driver calls them for as long as the parser lives.
        self._callbacks = (_ON_FORMAT(self._format), _ON_PICTURE(self._picture), _ON_SHOW(self._show))
        params = _ParserParams(codec=CODECS[codec], max_surfaces=1, display_delay=2)
        params.on_format, params.on_picture, params.on_show = self._callbacks
        self._parser = _ptr()
        _checked(nv.cuvidCreateVideoParser(ctypes.byref(self._parser), ctypes.byref(params)), "cuvidCreateVideoParser")

    def _format(self, _user, pointer) -> int:
        fmt = pointer[0]
        size = (fmt.coded_width, fmt.coded_height, fmt.luma_minus8)
        surfaces = fmt.min_surfaces + SPARE_SURFACES
        if self._decoder:
            if size != self._size:
                self.problem = "the picture size changes"
                return 0
            if surfaces > self._surfaces:
                self.problem = "the video needs more reference frames later on"
                return 0
            return surfaces
        self._size, self._surfaces = size, surfaces
        info = _CreateInfo(
            width=fmt.coded_width,
            height=fmt.coded_height,
            surfaces=surfaces,
            codec=fmt.codec,
            chroma=fmt.chroma,
            flags=_PREFER_CUVID,
            bit_depth_minus8=fmt.luma_minus8,
            max_width=fmt.coded_width,
            max_height=fmt.coded_height,
            output_format=1 if fmt.luma_minus8 else 0,
            target_width=fmt.coded_width,
            target_height=fmt.coded_height,
            output_surfaces=1,
        )
        result = self._nv.cuvidCreateDecoder(ctypes.byref(self._decoder), ctypes.byref(info))
        if result:
            self._decoder = _ptr()
            self.problem = f"cuvidCreateDecoder failed ({result})"
            return 0
        return surfaces

    def _picture(self, _user, picture) -> int:
        result = self._nv.cuvidDecodePicture(self._decoder, picture) if self._decoder else 0
        if result in DRIVER_TROUBLE:
            self.problem = f"cuvidDecodePicture failed ({result})"
            return 0
        if result:
            self._on_damage()
        return 1

    def _show(self, _user, pointer) -> int:
        if not pointer or not self._decoder:
            return 1
        status = _Status()
        deadline = time.monotonic() + STATUS_WAIT_S
        while True:
            result = self._nv.cuvidGetDecodeStatus(self._decoder, pointer[0].index, ctypes.byref(status))
            if result or status.status != IN_PROGRESS:
                break
            if time.monotonic() > deadline:
                self.problem = "the GPU didn't finish a frame"
                return 0
            time.sleep(0.0002)
        if result:
            self.problem = f"cuvidGetDecodeStatus failed ({result})"
            return 0
        if status.status in BAD:
            self._on_damage()
        self.frames += 1
        return 1

    def feed(self, data: bytes) -> None:
        """Decode the next piece of the stream; an empty one ends it.

        Raises:
            Unsupported: The GPU can't go on with this video.
        """
        buffer = ctypes.create_string_buffer(data, len(data) or 1)
        packet = _Packet(flags=0 if data else 1, size=len(data), payload=ctypes.cast(buffer, _ptr))
        result = self._nv.cuvidParseVideoData(self._parser, ctypes.byref(packet))
        if self.problem:
            raise Unsupported(self.problem)
        _checked(result, "cuvidParseVideoData")

    def close(self) -> None:
        """Free the parser and the decoder."""
        self._nv.cuvidDestroyVideoParser(self._parser)
        if self._decoder:
            self._nv.cuvidDestroyDecoder(self._decoder)


def video_codec(listing: str) -> str:
    """The codec of the first real video track in what ``ffmpeg -i`` prints, "" for none."""
    for line in listing.splitlines():
        found = re.search(r"Stream #.*?: Video: (\w+)", line)
        if found and "(attached pic)" not in line:
            return found.group(1)
    return ""


def split_command(ffmpeg: str, path: str, codec: str, window: tuple[str, str] | None = None) -> list[str]:
    """The FFmpeg that hands over the video as it is and decodes the audio. Its progress goes out on stderr.

    ``window`` is the start and length in seconds to read, from the keyframe before the start; None reads it all.
    """
    return [
        *(
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-progress",
            "pipe:2",
            "-stats_period",
            "1",
            "-v",
            "repeat+level+warning",
            "-err_detect:a",
            "crccheck",
        ),
        *(("-ss", window[0], "-t", window[1]) if window else ()),
        *("-i", path, "-map", "0:V:0", "-c", "copy", "-bsf:v", f"{codec}_mp4toannexb", "-f", codec, "pipe:1"),
        *("-map", "0:a?", "-f", "null", "-"),
    ]


def main(ffmpeg: str, path: str, gpu_index: int, window: tuple[str, str] | None = None) -> int:
    """Check one file; the exit code is FFmpeg's, or ``UNSUPPORTED``."""
    listing = subprocess.run(
        [ffmpeg, "-nostdin", "-hide_banner", "-i", path], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    codec = video_codec(listing.stderr.decode("utf-8", "replace"))
    if codec not in CODECS:
        print(f"[nvdec] [info] {codec or 'no video'}", file=sys.stderr)
        return UNSUPPORTED

    def on_damage() -> None:
        print(f"[nvdec] [error] damaged frame {decoder.frames}", file=sys.stderr, flush=True)

    proc = None
    try:
        decoder = Decoder(codec, gpu_index, on_damage)
        proc = subprocess.Popen(split_command(ffmpeg, path, codec, window), stdout=subprocess.PIPE)
        assert proc.stdout is not None
        while True:
            data = proc.stdout.read(CHUNK)
            decoder.feed(data)
            if not data:
                break
        decoder.close()
        return UNSUPPORTED if not decoder.frames else proc.wait()
    except Unsupported as exc:
        print(f"[nvdec] [info] {exc}", file=sys.stderr)
        return UNSUPPORTED
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    sys.exit(
        main(sys.argv[1], sys.argv[2], int(sys.argv[3]), (sys.argv[4], sys.argv[5]) if len(sys.argv) > 5 else None)
    )
