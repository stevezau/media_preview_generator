"""Read a video once and tell whether data is missing, cut off or unreadable.

Raw evidence goes in the result so the verdict can be recomputed without reading the file again.
"""

from __future__ import annotations

import errno
import math
import os
import re
import struct
import time
from collections import Counter

SCAN_VERSION = 1
CHUNK = 8 << 20
ERROR_STEP = 1 << 20
MIN_RUN = 8192
BLOCK = 16384  # BitTorrent transfers 16 KiB blocks; one that never arrived leaves that many zeros
MAX_RUNS = 500
MAX_READ_ERRORS = 10
# A file system that compresses also leaves short runs of zeros unallocated, so only a long one means missing data.
HOLE_RUN = 1 << 20
AVI_SLACK = 64 << 10  # old AVI muxers declare slightly wrong sizes

OK, SUSPECT, DAMAGED, TRUNCATED, READ_ERROR = "ok", "suspect", "damaged", "truncated", "read_error"

_ZEROS = bytes(64)  # a short needle: a long one crawls through many shorter runs
_NON_ZERO = re.compile(rb"[^\x00]")
_EBML, _SEGMENT, _CLUSTER, _INFO = 0x1A45DFA3, 0x18538067, 0x1F43B675, 0x1549A966
_VOID, _CRC = 0xEC, 0xBF
_TIMESTAMP_SCALE, _DURATION = 0x2AD7B1, 0x4489
_MP4_TYPES = (b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"moof", b"styp", b"pnot")


class FileChanged(Exception):
    """The file was modified while it was being read, so there is no verdict."""


class ZeroRuns:
    """Collects runs of at least ``MIN_RUN`` zero bytes from chunks fed in order."""

    def __init__(self) -> None:
        self.runs = []  # type: list[tuple[int, int]]
        self.total = 0
        self.bytes = 0
        self._tail = None  # type: int | None

    def _add(self, start: int, end: int) -> None:
        if end - start >= MIN_RUN:
            self.total += 1
            self.bytes += end - start
            if len(self.runs) < MAX_RUNS:
                self.runs.append((start, end - start))

    def feed(self, data: bytes, offset: int) -> None:
        """Scan one chunk that starts at ``offset``."""
        pos = 0
        if self._tail is not None:
            hit = _NON_ZERO.search(data)
            if hit is None:
                return
            pos = hit.start()
            self._add(self._tail, offset + pos)
            self._tail = None
        tail = len(data.rstrip(b"\x00")) if data.endswith(b"\x00") else len(data)
        pos = data.find(_ZEROS, pos, tail)
        while pos >= 0:
            hit = _NON_ZERO.search(data, pos)
            end = hit.start() if hit else tail
            self._add(offset + pos, offset + end)
            pos = data.find(_ZEROS, end, tail)
        if tail < len(data):
            self._tail = offset + tail

    @property
    def open_at(self):  # type: () -> int | None
        """Where a run of zeros still open at the end of the last chunk starts."""
        return self._tail

    def gap(self, offset: int) -> None:
        """Close an open run at ``offset``: the bytes after it could not be read."""
        if self._tail is not None:
            self._add(self._tail, offset)
            self._tail = None

    finish = gap


def _at(handle, offset: int, size: int) -> bytes:
    handle.seek(offset)
    return handle.read(size)


def _vint(data: bytes, pos: int, keep_marker: bool = False) -> tuple:
    """Return ``(value, length)`` of an EBML number; value is None when unknown-size, length 0 when invalid."""
    if pos >= len(data) or data[pos] == 0:
        return None, 0
    length = 9 - data[pos].bit_length()
    if pos + length > len(data):
        return None, 0
    value = int.from_bytes(data[pos : pos + length], "big")
    if keep_marker:
        return value, length
    value &= (1 << (7 * length)) - 1
    return (None if value == (1 << (7 * length)) - 1 else value), length


def _element(handle, offset: int) -> tuple:
    """Return ``(id, data_offset, size)`` of the EBML element at ``offset``; id is None when there is none."""
    head = _at(handle, offset, 16)
    ident, id_len = _vint(head, 0, keep_marker=True)
    size, size_len = _vint(head, id_len) if id_len else (None, 0)
    if not id_len or not size_len:
        return None, offset, None
    return ident, offset + id_len + size_len, size


def _mkv_duration(handle, offset: int, size: int) -> float:
    data, pos, scale, duration = _at(handle, offset, min(size, 64 << 10)), 0, 1000000, 0.0
    while pos < len(data):
        ident, id_len = _vint(data, pos, keep_marker=True)
        length, size_len = _vint(data, pos + id_len) if id_len else (None, 0)
        if not size_len or length is None:
            break
        pos += id_len + size_len
        value = data[pos : pos + length]
        if ident == _TIMESTAMP_SCALE and length <= 8:
            scale = int.from_bytes(value, "big")
        elif ident == _DURATION and length in (4, 8):
            duration = struct.unpack(">f" if length == 4 else ">d", value)[0] if len(value) == length else 0.0
        pos += length
    return duration * scale / 1e9


def _read_mkv(handle, size: int, info: dict) -> None:
    info["container"] = "mkv"
    _, start, declared = _element(handle, 0)
    ident = _VOID
    while ident in (_VOID, _CRC) and declared is not None:
        ident, start, declared = _element(handle, start + declared)
    if ident != _SEGMENT:
        info["broken"] = "the main section is missing"
        return
    if declared is None:
        info["notes"].append("this file does not declare its size, so a cut can't be ruled out")
    else:
        info["declared"] = start + declared
        info["cut"] = start + declared > size
    pos = start
    for _ in range(64):
        ident, data, length = _element(handle, pos)
        if ident == _INFO and length:
            info["duration"] = _mkv_duration(handle, data, length)
        if ident in (None, _CLUSTER, _INFO) or length is None:
            return
        pos = data + length


def _mp4_duration(handle, offset: int) -> float:
    data = _at(handle, offset, 4096)
    at = data.find(b"mvhd")
    if at < 0 or len(data) < at + 36:
        return 0.0
    fmt, skip = (">IQ", 24) if data[at + 4] == 1 else (">II", 16)
    scale, duration = struct.unpack_from(fmt, data, at + skip)
    return duration / scale if scale else 0.0


def _read_mp4(handle, size: int, info: dict) -> None:
    info["container"] = "mp4"
    pos, index = 0, False
    while pos < size:
        head = _at(handle, pos, 16)
        length, kind = struct.unpack(">I4s", head[:8]) if len(head) >= 8 else (0, b"")
        header = 8
        if length == 1 and len(head) == 16:
            length, header = struct.unpack(">Q", head[8:])[0], 16
        elif length == 0 and kind.strip(b"\x00"):
            length = size - pos
        if length < header or not all(32 <= c < 127 or c == 0xA9 for c in kind):
            # A few odd bytes after a complete index are harmless.
            if not index:
                info["broken"] = f"its structure breaks at byte {pos}"
            break
        if kind == b"moov":
            info["duration"] = _mp4_duration(handle, pos + header)
        index = index or kind in (b"moov", b"moof")
        pos += length
        if pos > size:
            info["declared"], info["cut"] = pos, True
            return
    if not index and not info["broken"]:
        info["broken"] = "it has no index (moov), so players can't open it"


def _read_avi(handle, size: int, info: dict) -> None:
    info["container"] = "avi"
    pos = 0
    while pos + 12 <= size:
        head = _at(handle, pos, 12)
        if head[:4] != b"RIFF":
            break
        length = struct.unpack("<I", head[4:8])[0]
        pos += 8 + length + (length & 1)
    info["declared"] = pos
    info["cut"] = pos > size + AVI_SLACK
    # avih: microseconds per frame is its first field and the frame count its fifth.
    head = _at(handle, 0, 4096)
    at = head.find(b"avih")
    if at >= 0 and len(head) >= at + 28:
        fields = struct.unpack_from("<5I", head, at + 8)
        info["duration"] = fields[0] * fields[4] / 1e6


def read_structure(handle, size: int, path: str) -> dict:
    """Read the container's own idea of its size and duration, without reading the media data."""
    info: dict = {"container": "other", "declared": None, "cut": False, "broken": "", "duration": 0.0, "notes": []}
    head = _at(handle, 0, 16)
    if head[:4] == b"\x1a\x45\xdf\xa3":
        _read_mkv(handle, size, info)
    elif head[:4] == b"RIFF":
        _read_avi(handle, size, info)
    elif head[4:8] in _MP4_TYPES:
        _read_mp4(handle, size, info)
    elif not head.strip(b"\x00"):
        info["broken"] = "its beginning is empty"
    else:
        info["notes"].append("this format does not declare its size, so a cut can't be ruled out")
    return info


def _is_padding(handle, start: int, length: int) -> bool:
    """Whether a zero run is filler the muxer reserved: an MKV Void, an MP4 free/skip box or an AVI JUNK chunk.

    The filler must end where the zeros do, or chance bytes before a real gap would pass for its header.
    """
    before = min(start, 16)
    data = _at(handle, start - before, before + 16)
    base, end = start - before, start + length

    def ends_here(filler_end: int) -> bool:
        return filler_end <= end <= filler_end + 16

    for at in range(before):
        if data[at] == 0xEC:
            size, size_len = _vint(data, at + 1)
            header_end = at + 1 + size_len
            if size_len and size is not None and header_end >= before and ends_here(base + header_end + size):
                return True
        tag = data[at : at + 4]
        if tag in (b"free", b"skip", b"wide") and at >= 4:
            size = struct.unpack(">I", data[at - 4 : at])[0]
            if ends_here(base + at - 4 + size):
                return True
        if tag == b"JUNK" and len(data) >= at + 8:
            size = struct.unpack("<I", data[at + 4 : at + 8])[0]
            if ends_here(base + at + 8 + size):
                return True
    return False


def _torrent_pattern(runs: list) -> bool:
    """Whether the runs look like torrent blocks that never arrived.

    Blocks are aligned to the torrent, not to the file, so in one file every gap starts (or ends, when its first bytes
    did get written) at the same position modulo 16 KiB.
    """
    if any(length % BLOCK <= 8 for _, length in runs):
        return True
    for marks in ([s % BLOCK for s, _ in runs], [(s + n) % BLOCK for s, n in runs]):
        count = Counter(marks).most_common(1)[0][1]
        if count >= 2 and count * 4 >= len(runs):
            return True
    return False


def _never_written(runs: list, size: int, allocated: int | None) -> bool:
    """Whether the disk holds no data for a long run: the file was created at full size and never filled there."""
    return allocated is not None and size - allocated > 65536 and any(length >= HOLE_RUN for _, length in runs)


def classify(detail: dict) -> tuple:
    """Return ``(state, reason)`` from the stored evidence alone."""
    runs = detail["runs"]
    missing = f"{detail['run_count']} missing piece" + ("s" if detail["run_count"] != 1 else "")
    if detail["errors"]:
        places = len(detail["errors"])
        return READ_ERROR, f"the disk could not read {places} place{'s' if places != 1 else ''}"
    if detail["cut"]:
        return TRUNCATED, f"it declares {detail['declared'] / 1e6:.0f} MB but has {detail['size'] / 1e6:.0f} MB"
    if detail["broken"]:
        return DAMAGED, detail["broken"] + (f" ({missing})" if runs else "")
    if runs and (_never_written(runs, detail["size"], detail["allocated"]) or _torrent_pattern(runs)):
        return DAMAGED, missing
    if runs:
        many = detail["run_count"] != 1
        return SUSPECT, f"{detail['run_count']} empty stretch{'es' if many else ''} that can be harmless"
    return OK, ""


def minute(detail: dict, offset: int) -> str:
    """Approximate position of a byte offset, as ``m:ss`` or a percentage when the duration is unknown."""
    share = offset / detail["size"] if detail["size"] else 0.0
    if not (math.isfinite(detail["duration"]) and detail["duration"] > 0):
        return f"{100 * share:.0f}%"
    return "{}:{:02d}".format(*divmod(int(share * detail["duration"]), 60))


def _read(handle, offset: int, size: int, retries: int, wait: float) -> bytes:
    for attempt in range(retries + 1):
        try:
            return _at(handle, offset, size)
        except OSError as exc:
            if exc.errno != errno.EIO or attempt == retries:
                raise
            time.sleep(wait)
    raise AssertionError("unreachable")


def scan_file(
    path: str,
    retries: int = 3,
    wait: float = 10.0,
    opener=None,
    keep_cached: bool = False,
    tick=None,
    on_damage=None,
    zeros=None,
) -> dict:
    """Read ``path`` from start to end and return its evidence, including ``state`` and ``reason``.

    Args:
        path: Video to read.
        retries: Extra attempts at a place the disk fails to read.
        wait: Seconds between those attempts.
        opener: Replacement for ``open``, for tests.
        keep_cached: Leave the file in the page cache, for a decode that reads it right after.
        tick: Called with ``(bytes read, size)`` after each chunk; what it raises stops the read.
        on_damage: Called once, as soon as the evidence so far already makes the file damaged, cut or unreadable.
            The read goes on to the end, so the result holds every place.
        zeros: The ``ZeroRuns`` to collect into, for a caller that watches a run still open.

    Returns:
        JSON-serialisable evidence.

    Raises:
        FileChanged: The file changed while it was being read.
        OSError: It could not be opened, or failed for a reason other than the disk.
    """
    began = time.monotonic()
    before = os.stat(path)
    size, offset = before.st_size, 0
    zeros = zeros if zeros is not None else ZeroRuns()
    errors = []  # type: list[int]
    with (opener or (lambda p: open(p, "rb", buffering=0)))(path) as handle:
        try:
            info = read_structure(handle, size, path)
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            info = {"container": "other", "declared": None, "cut": False, "broken": "", "duration": 0.0, "notes": []}
        blocks = getattr(before, "st_blocks", None)
        allocated = None if blocks is None else blocks * 512
        told, looked, real = [False], [0], []  # type: list[bool], list[int], list[tuple[int, int]]

        def tell() -> None:
            if on_damage is not None and not told[0]:
                told[0] = True
                on_damage()

        def judge_new_runs() -> None:
            # Mirrors ``classify``: only what it would call damaged stops the decode early.
            for start, length in zeros.runs[looked[0] :]:
                if errors or not _is_padding(handle, start, length):
                    real.append((start, length))
            looked[0] = len(zeros.runs)
            if real and (_never_written(real, size, allocated) or _torrent_pattern(real)):
                tell()

        if info["cut"] or info["broken"]:
            tell()
        step = CHUNK
        while offset < size:
            try:
                data = _read(handle, offset, min(step, size - offset), 0 if step == CHUNK else retries, wait)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
                if step == CHUNK:
                    step = ERROR_STEP  # narrow the failing chunk down before retrying
                    continue
                errors.append(offset)
                zeros.gap(offset)
                tell()
                offset += ERROR_STEP
                if len(errors) >= MAX_READ_ERRORS:
                    break
                continue
            if not data:
                raise FileChanged(path)
            zeros.feed(data, offset)
            offset += len(data)
            if len(zeros.runs) > looked[0]:
                judge_new_runs()
            if tick:
                tick(offset, size)
            if step != CHUNK and offset % CHUNK == 0:
                step = CHUNK
        zeros.finish(min(offset, size))
        judge_new_runs()
        kept, padding = [], []
        for start, length in zeros.runs:
            if not errors and _is_padding(handle, start, length):
                padding.append([start, length])
            else:
                kept.append([start, length])
        if hasattr(os, "posix_fadvise") and opener is None and not keep_cached:
            try:
                os.posix_fadvise(handle.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            except OSError:
                pass  # only a courtesy to the page cache
    after = os.stat(path)
    if (after.st_size, after.st_mtime_ns) != (size, before.st_mtime_ns):
        raise FileChanged(path)
    detail = dict(
        info,
        size=size,
        mtime_ns=before.st_mtime_ns,
        runs=kept,
        padding=padding,
        run_count=zeros.total - len(padding),
        zero_bytes=zeros.bytes,
        errors=errors,
        allocated=allocated,
        seconds=round(time.monotonic() - began, 1),
    )
    detail["state"], detail["reason"] = classify(detail)
    return detail
