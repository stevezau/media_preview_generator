"""The seek index of a Matroska file, read from its headers alone."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest

from media_preview_generator.media import matroska
from media_preview_generator.media.matroska import VideoIndex, read_video_index
from tests.helpers.skips import needs_ffmpeg

INFO, TRACKS, CUES, CLUSTER = "1549a966", "1654ae6b", "1c53bb6b", "1f43b675"
VIDEO, AUDIO = 1, 2


def _element(eid: str, data: bytes) -> bytes:
    return bytes.fromhex(eid) + ((1 << 56) | len(data)).to_bytes(8, "big") + data


def _integer(eid: str, value: int) -> bytes:
    return _element(eid, value.to_bytes(8, "big"))


def _track(number: int, kind: int) -> bytes:
    return _element("ae", _integer("d7", number) + _integer("83", kind))


def _file(
    path: Path,
    cues: list[tuple[int, int, int]],
    *,
    tracks: tuple[tuple[int, int], ...] = ((1, VIDEO),),
    scale: int = 1_000_000,
    cues_off_by: int = 0,
) -> Path:
    """A file whose index holds ``cues``: the time, the track and the cluster's place of each entry."""
    parts = {
        INFO: _element(INFO, _integer("2ad7b1", scale)),
        TRACKS: _element(TRACKS, b"".join(_track(*track) for track in tracks)),
        CUES: _element(
            CUES,
            b"".join(
                _element("bb", _integer("b3", time) + _element("b7", _integer("f7", track) + _integer("f1", cluster)))
                for time, track, cluster in cues
            ),
        ),
    }

    def seek_head(places: dict[str, int]) -> bytes:
        entries = (_element("53ab", bytes.fromhex(eid)) + _integer("53ac", at) for eid, at in places.items())
        return _element("114d9b74", b"".join(_element("4dbb", entry) for entry in entries))

    at = len(seek_head(dict.fromkeys(parts, 0)))
    places = {}
    for eid, part in parts.items():
        places[eid] = at + (cues_off_by if eid == CUES else 0)
        at += len(part)
    body = seek_head(places) + b"".join(parts.values()) + _element(CLUSTER, _integer("e7", 0))
    path.write_bytes(_element("1a45dfa3", b"") + _element("18538067", body))
    return path


def _read(path: Path) -> VideoIndex | None:
    with open(path, "rb") as source:
        return read_video_index(source)


def _segment(path: Path) -> int:
    """Where the segment's content starts, which the places in an index count from."""
    return path.read_bytes().index(bytes.fromhex("114d9b74"))


def test_the_entries_of_the_first_video_track(tmp_path):
    path = _file(
        tmp_path / "a.mkv",
        [(0, 2, 500), (0, 3, 500), (4_000, 1, 700), (5_005, 2, 900)],
        tracks=((1, AUDIO), (2, VIDEO), (3, VIDEO)),
    )

    assert _read(path) == VideoIndex([0, 5_005], [_segment(path) + 500, _segment(path) + 900])


def test_times_count_in_the_files_own_unit(tmp_path):
    assert _read(_file(tmp_path / "a.mkv", [(0, 1, 0), (50_000, 1, 0)], scale=100_000)).times_ms == [0, 5_000]


def test_an_index_that_isnt_where_the_file_says(tmp_path):
    with pytest.raises(matroska.InvalidIndexError, match="Cues"):
        _read(_file(tmp_path / "a.mkv", [(0, 1, 0)], cues_off_by=4))


@pytest.mark.parametrize("cues", [[], [(0, 7, 0)], [(5_000, 1, 0), (0, 1, 0)]])
def test_an_index_without_usable_entries(tmp_path, cues):
    """None at all, none for the video, or out of order."""
    assert _read(_file(tmp_path / "a.mkv", cues)) is None


def test_another_container_has_no_index():
    # Never past the first element, so no real file is needed.
    assert read_video_index(io.BytesIO(bytes.fromhex("0000002066747970") + b"isom" * 4)) is None


def test_an_index_over_the_size_limit_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(matroska, "_MAX_INDEX_BYTES", 50)

    with pytest.raises(ValueError, match="Unsupported"):
        _read(_file(tmp_path / "a.mkv", [(0, 1, 0), (5_000, 1, 0)]))


@needs_ffmpeg
def test_a_real_file_lists_its_keyframes(tmp_path):
    path = tmp_path / "real.mkv"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=d=12:s=64x36:r=10"]
        + ["-c:v", "mpeg4", "-g", "30", "-sc_threshold", "1000000000", str(path)],
        check=True,
        capture_output=True,
        timeout=60,
    )

    index = _read(path)

    assert index.times_ms == [0, 3_000, 6_000, 9_000]
    with open(path, "rb") as source:
        assert all(matroska.is_cluster(source, offset) for offset in index.cluster_offsets)
        assert not matroska.is_cluster(source, index.cluster_offsets[0] + 1)
