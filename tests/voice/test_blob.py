"""Plex's voice activity blob: gzip level 6 of 25 ASCII 0/1 characters per second."""

from __future__ import annotations

import gzip
import zlib
from pathlib import Path

import pytest

from media_preview_generator.voice import blob

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "voice"


def test_known_bits_bytes_are_gzip6_mtime0():
    bits = [True, False, True]
    data = blob.encode(bits)
    text = ("1" * 25 + "0" * 25 + "1" * 25).encode("ascii")
    assert gzip.decompress(data) == text
    assert data[10:-8] == zlib.compress(text, 6)[2:-4]
    assert data[:10] == bytes.fromhex("1f8b08000000000000ff")
    assert data[4:8] == b"\x00\x00\x00\x00"


@pytest.mark.parametrize("name", ["plex_blob_a.gz", "plex_blob_b.gz"])
def test_round_trip_plex_blob_byte_identical(name):
    raw = (FIXTURES / name).read_bytes()
    bits = blob.decode(raw)
    assert bits and len(bits) * blob.CHARS_PER_SECOND == len(gzip.decompress(raw))
    assert blob.encode(bits) == raw


def test_round_trip_plex_blob_a_byte_identical():
    raw = (FIXTURES / "plex_blob_a.gz").read_bytes()
    assert len(blob.decode(raw)) == 7477
    assert blob.encode(blob.decode(raw)) == raw


def test_round_trip_plex_blob_b_byte_identical():
    raw = (FIXTURES / "plex_blob_b.gz").read_bytes()
    assert len(blob.decode(raw)) == 1310
    assert blob.encode(blob.decode(raw)) == raw


def test_decode_rejects_partial_second():
    with pytest.raises(ValueError, match="multiple"):
        blob.decode(gzip.compress(b"1" * 24))


def test_decode_rejects_other_chars():
    with pytest.raises(ValueError, match="0 or 1"):
        blob.decode(gzip.compress(b"1" * 24 + b"x"))


def test_seconds_for_floors():
    assert blob.seconds_for(7_477_999) == 7477
    assert blob.seconds_for(999) == 0


def test_a_blob_that_expands_past_the_longest_speech_map_is_refused(monkeypatch):
    # 4 MiB of zeros gzip to a few KiB; with the limit lowered the same bytes must be refused unread.
    bomb = gzip.compress(b"0" * (4 * 1024 * 1024), compresslevel=6, mtime=0)
    assert len(bomb) < 10_000
    monkeypatch.setattr(blob, "MAX_SECONDS", 1000)
    with pytest.raises(ValueError, match="longer than"):
        blob.decode(bomb)


def test_a_blob_at_the_limit_decodes(monkeypatch):
    monkeypatch.setattr(blob, "MAX_SECONDS", 100)
    assert len(blob.decode(blob.encode([True] * 100))) == 100
    with pytest.raises(ValueError, match="longer than"):
        blob.decode(blob.encode([True] * 101))


def test_a_truncated_blob_is_refused():
    with pytest.raises(ValueError, match="not a gzip blob"):
        blob.decode(blob.encode([True] * 50)[:-8])
