"""Plex's voice activity blob: gzip level 6 of 25 ASCII 0/1 characters per second."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from media_preview_generator.voice import blob

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "voice"


def test_known_bits_bytes_are_gzip6_mtime0():
    bits = [True, False, True]
    data = blob.encode(bits)
    text = ("1" * 25 + "0" * 25 + "1" * 25).encode("ascii")
    assert data == gzip.compress(text, compresslevel=6, mtime=0)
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
