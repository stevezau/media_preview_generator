"""Integrity scanner: missing blocks, cut files and unreadable places, against small synthetic videos."""

from __future__ import annotations

import errno
import io
import os
import random
import struct

import pytest

from media_preview_generator.integrity import scan
from media_preview_generator.integrity.store import IntegrityStore

MB = 1 << 20


def _noise(size: int, seed: int = 1) -> bytes:
    return random.Random(seed).randbytes(size).replace(b"\x00", b"\x01")


def _box(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(body), kind) + body


def _moov(seconds: int = 2400) -> bytes:
    return _box(b"moov", _box(b"mvhd", struct.pack(">IIIII", 0, 0, 0, 1000, seconds * 1000) + bytes(80)))


def _mp4(body: bytes, extra: bytes = b"") -> bytes:
    return _box(b"ftyp", b"isomiso2") + _moov() + extra + _box(b"mdat", body)


def _element(ident: bytes, body: bytes, size: bytes | None = None) -> bytes:
    return ident + (size or (0x0100000000000000 | len(body)).to_bytes(8, "big")) + body


def _mkv(body: bytes, size: bytes | None = None, extra: bytes = b"") -> bytes:
    info = _element(
        b"\x15\x49\xa9\x66", b"\x2a\xd7\xb1\x83\x0f\x42\x40" + b"\x44\x89\x88" + struct.pack(">d", 2400000.0)
    )
    segment = info + extra + _element(b"\x1f\x43\xb6\x75", body)
    return _element(b"\x1a\x45\xdf\xa3", b"\x42\x82\x88matroska") + _element(b"\x18\x53\x80\x67", segment, size)


def _holed(body: bytes, *runs: tuple[int, int]) -> bytes:
    data = bytearray(body)
    for start, length in runs:
        data[start : start + length] = bytes(length)
    return bytes(data)


@pytest.fixture
def check(tmp_path):
    def run(data: bytes, name: str = "video.mp4", **kwargs) -> dict:
        path = tmp_path / name
        path.write_bytes(data)
        return scan.scan_file(str(path), wait=0, **kwargs)

    return run


class TestZeroRuns:
    @pytest.mark.parametrize("length,state", [(8191, "ok"), (9000, "suspect"), (16384, "damaged"), (32768, "damaged")])
    def test_state_depends_on_run_length(self, check, length, state):
        result = check(_mp4(_holed(_noise(MB), (500_001, length))))
        assert result["state"] == state

    def test_reports_exact_place(self, check):
        data = _mp4(_noise(MB))
        result = check(_holed(data, (700_001, 16384)))
        assert result["runs"] == [[700_001, 16384]]

    def test_partly_written_blocks_are_damage_when_they_share_alignment(self, check):
        ends = [300_000, 300_000 + 5 * 16384, 300_000 + 9 * 16384]
        result = check(
            _mp4(_holed(_noise(MB), *[(end - n, n) for end, n in zip(ends, (14859, 13000, 15102), strict=True)]))
        )
        assert result["state"] == "damaged"
        assert result["run_count"] == 3

    @pytest.mark.parametrize("start", [scan.CHUNK - 5000, scan.CHUNK - 16384, scan.CHUNK, scan.CHUNK - 1])
    def test_run_across_chunks_is_found_once(self, check, start):
        data = _holed(_mp4(_noise(scan.CHUNK + MB)), (start, 16384))
        assert check(data)["runs"] == [[start, 16384]]

    def test_run_longer_than_a_chunk_and_run_at_the_end(self, monkeypatch, check):
        monkeypatch.setattr(scan, "CHUNK", 65536)
        size = MB
        data = _holed(_mp4(_noise(size)), (100_000, 200_000), (size - 20_000, 30_000))
        assert [tuple(r) for r in check(data)["runs"]] == [
            (100_000, 200_000),
            (size - 20_000, len(data) - size + 20_000),
        ]

    @pytest.mark.parametrize(
        "name,data",
        [
            ("a.mp4", _mp4(_noise(MB), extra=_box(b"free", bytes(65536)))),
            ("a.mkv", _mkv(_noise(MB), extra=_element(b"\xec", bytes(65536)))),
            ("b.mkv", _mkv(_noise(MB), extra=_element(b"\xec", bytes(65536), (0x10000000 | 65536).to_bytes(4, "big")))),
            (
                "a.avi",
                b"RIFF"
                + struct.pack("<I", 4 + 8 + 65536 + MB)
                + b"AVI JUNK"
                + struct.pack("<I", 65536)
                + bytes(65536)
                + _noise(MB),
            ),
        ],
    )
    def test_container_filler_is_not_damage(self, check, name, data):
        result = check(data, name)
        assert (result["state"], result["run_count"]) == ("ok", 0)
        assert len(result["padding"]) == 1

    def test_gap_after_bytes_that_look_like_a_filler_header_is_damage(self, check):
        data = bytearray(_holed(_mp4(_noise(MB)), (500_000, 16384)))
        data[499_998:500_000] = b"\xec\x21"
        assert check(bytes(data))["state"] == "damaged"


class TestEarlyWord:
    """``on_damage`` tells the decode to stop: it must agree with the final verdict, and come before the end."""

    @pytest.mark.parametrize(
        "data",
        [
            _mp4(_noise(MB)),
            _mp4(_holed(_noise(MB), (500_001, 9000))),
            _mp4(_holed(_noise(MB), (500_001, 16384))),
            _mp4(_noise(MB), extra=_box(b"free", bytes(65536))),
            (_box(b"ftyp", b"isomiso2") + _box(b"mdat", _noise(2 * MB)))[:MB],
            _box(b"ftyp", b"isomiso2") + _box(b"mdat", _noise(MB)),
            _mp4(_noise(MB) + bytes(16384)),
        ],
        ids=["ok", "suspect", "damaged", "filler", "truncated", "no-index", "zeros-to-the-end"],
    )
    def test_it_agrees_with_the_verdict(self, check, data):
        told: list[bool] = []
        result = check(data, on_damage=lambda: told.append(True))
        assert told == ([True] if result["state"] in ("damaged", "truncated", "read_error") else [])

    def test_an_unreadable_place_is_told(self, check):
        data = _mp4(_noise(12 * MB))
        told: list[bool] = []
        check(data, opener=lambda _: _BadDisk(data, range(5 * MB, 5 * MB + 1)), on_damage=lambda: told.append(True))
        assert told == [True]

    def test_it_comes_before_the_read_ends(self, monkeypatch, check):
        monkeypatch.setattr(scan, "CHUNK", 65536)
        reached: list[int] = []
        seen = {"at": 0}
        data = _mp4(_holed(_noise(4 * MB), (100_001, 16384)))
        result = check(
            data, tick=lambda done, _size: seen.update(at=done), on_damage=lambda: reached.append(seen["at"])
        )
        assert result["state"] == "damaged"
        assert reached and reached[0] < MB


class TestStructure:
    def test_mp4_cut_short(self, check):
        data = _box(b"ftyp", b"isomiso2") + _box(b"mdat", _noise(2 * MB))
        result = check(data[:MB])
        assert (result["state"], result["declared"]) == ("truncated", len(data))

    def test_mp4_without_index(self, check):
        assert check(_box(b"ftyp", b"isomiso2") + _box(b"mdat", _noise(MB)))["state"] == "damaged"

    def test_mp4_with_64_bit_and_open_ended_boxes(self, check):
        body = _noise(MB)
        wide = struct.pack(">I4sQ", 1, b"mdat", 16 + len(body)) + body
        assert check(_box(b"ftyp", b"isomiso2") + wide + _moov())["state"] == "ok"
        assert check(_box(b"ftyp", b"isomiso2") + _moov() + struct.pack(">I4s", 0, b"mdat") + body)["state"] == "ok"

    def test_mkv(self, check):
        data = _mkv(_noise(MB))
        assert check(data, "a.mkv")["state"] == "ok"
        assert check(data[:-5000], "b.mkv")["state"] == "truncated"

    def test_mkv_of_unknown_size_is_ok_with_a_note(self, check):
        result = check(_mkv(_noise(MB), size=b"\x01" + b"\xff" * 7), "a.mkv")
        assert result["state"] == "ok"
        assert result["notes"]

    @pytest.mark.parametrize("missing,state", [(32 << 10, "ok"), (MB, "truncated")])
    def test_avi_tolerates_small_differences(self, check, missing, state):
        data = b"RIFF" + struct.pack("<I", 4 + 2 * MB) + b"AVI " + _noise(2 * MB)
        assert check(data[: len(data) - missing], "a.avi")["state"] == state

    @pytest.mark.parametrize("name,data", [("a.mp4", _mp4(_noise(MB))), ("a.mkv", _mkv(_noise(MB)))])
    def test_minute_follows_position(self, check, name, data):
        result = check(data, name)
        assert scan.minute(result, len(data) // 2 + 400) == "20:00"


class TestUnallocatedRuns:
    @pytest.mark.parametrize(
        ("length", "short_by", "state"),
        [(100_000, 100_000, "suspect"), (2 * MB, 2 * MB, "damaged"), (2 * MB + 9000, 0, "suspect")],
        ids=["compressed", "never-written", "all-on-disk"],
    )
    def test_only_a_long_run_the_disk_never_stored_is_damage(self, length, short_by, state):
        detail = {"runs": [[5, length]], "run_count": 1, "errors": [], "cut": False, "broken": ""}
        detail.update(size=100 * MB, allocated=100 * MB - short_by)
        if short_by:
            detail["runs"][0][1] = length + 9000
        assert scan.classify(detail)[0] == state


class TestOddFiles:
    def test_absurd_timestamp_scale(self, check):
        absurd = _element(
            b"\x15\x49\xa9\x66", b"\x2a\xd7\xb1\x41\x00" + b"\xff" * 256 + b"\x44\x89\x84\x3f\x80\x00\x00"
        )
        body = absurd + _element(b"\x1f\x43\xb6\x75", _noise(MB))
        data = _element(b"\x1a\x45\xdf\xa3", b"\x42\x82\x88matroska") + _element(b"\x18\x53\x80\x67", body)
        assert check(data, "a.mkv")["state"] == "ok"

    def test_void_before_the_segment(self, check):
        data = _mkv(_noise(MB))
        at = data.index(b"\x18\x53\x80\x67")
        assert check(data[:at] + _element(b"\xec", bytes(100)) + data[at:], "a.mkv")["state"] == "ok"

    def test_cut_after_many_fragments(self, check):
        fragments = _box(b"moof", b"x") * 25_000
        result = check(_box(b"ftyp", b"isomiso2") + _moov() + fragments + struct.pack(">I4s", MB, b"mdat") + b"x")
        assert result["state"] == "truncated"

    def test_name_that_is_not_utf8_can_be_stored(self, check, tmp_path, monkeypatch):
        result = check(_mp4(_noise(MB)))
        monkeypatch.setattr(os, "fsencode", lambda p: p.encode("utf-8", "surrogateescape"))
        store = IntegrityStore(str(tmp_path / "i.db"))
        store.save("/v/Pel\udcedcula.mkv", result)
        assert store.get("/v/Pel\udcedcula.mkv", result["size"], result["mtime_ns"])[0] is not None


class _BadDisk(io.BytesIO):
    def __init__(self, data: bytes, bad: range, failures: int = 10**9) -> None:
        super().__init__(data)
        self.bad, self.failures = bad, failures

    def read(self, size=-1):
        start = self.tell()
        if self.failures and start < self.bad.stop and start + size > self.bad.start:
            self.failures -= 1
            raise OSError(errno.EIO, "I/O error")
        return super().read(size)


class TestReadErrors:
    def test_place_is_recorded_and_the_rest_is_read(self, check):
        data = _holed(_mp4(_noise(12 * MB)), (11 * MB, 16384))
        result = check(data, opener=lambda _: _BadDisk(data, range(5 * MB + 10, 5 * MB + 20)))
        assert result["state"] == "read_error"
        assert result["errors"] == [5 * MB]
        assert result["runs"] == [[11 * MB, 16384]]

    def test_passing_failure_is_retried(self, check):
        data = _mp4(_noise(12 * MB))
        assert check(data, opener=lambda _: _BadDisk(data, range(5 * MB, 5 * MB + 1), failures=3))["state"] == "ok"

    def test_other_errors_give_no_verdict(self, check):
        def stale(_):
            raise OSError(errno.ESTALE, "stale")

        with pytest.raises(OSError):
            check(_mp4(_noise(MB)), opener=stale)

    def test_file_that_changes_gives_no_verdict(self, tmp_path):
        path = tmp_path / "a.mp4"
        path.write_bytes(_mp4(_noise(MB)))

        def opener(name):
            handle = open(name, "rb")
            os.utime(name, (1, 1))
            return handle

        with pytest.raises(scan.FileChanged):
            scan.scan_file(str(path), opener=opener)
