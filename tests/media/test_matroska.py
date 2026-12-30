"""The seek index of a Matroska file, read from its headers alone."""

from __future__ import annotations

import io
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from media_preview_generator.media import matroska
from media_preview_generator.media.matroska import VideoIndex, VideoTrack, find_keyframe, read_video_index
from tests.helpers.skips import needs_ffmpeg

INFO, TRACKS, CUES, CLUSTER = "1549a966", "1654ae6b", "1c53bb6b", "1f43b675"
VIDEO, AUDIO = 1, 2


def _element(eid: str, data: bytes) -> bytes:
    return bytes.fromhex(eid) + ((1 << 56) | len(data)).to_bytes(8, "big") + data


def _integer(eid: str, value: int) -> bytes:
    return _element(eid, value.to_bytes(8, "big"))


def _track(number: int, kind: int) -> bytes:
    codec = _element("86", b"V_VP9\0") + _element("63a2", b"set-up")
    return _element("ae", _integer("d7", number) + _integer("83", kind) + codec)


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

    assert _read(path) == VideoIndex(
        times_ms=[0, 5_005],
        cluster_offsets=[_segment(path) + 500, _segment(path) + 900],
        block_offsets=[None, None],
        track=VideoTrack(number=2, codec="V_VP9", private=b"set-up", encoded=False),
        scale_ns=1_000_000,
    )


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


# ---------------------------------------------------------------------------
# The frame behind an entry
# ---------------------------------------------------------------------------

KEYFRAME, PLAIN, LACED = 0x80, 0x00, 0x82


def _simple(time: int, flags: int, frame: bytes, track: int = 1) -> bytes:
    return _element("a3", bytes([0x80 | track]) + time.to_bytes(2, "big", signed=True) + bytes([flags]) + frame)


def _group(time: int, frame: bytes, *, needs_others: bool) -> bytes:
    block = _element("a1", b"\x81" + time.to_bytes(2, "big", signed=True) + b"\0" + frame)
    return _element("a0", block + (_element("fb", b"\xd8") if needs_others else b""))


def _find(*children: bytes, points_at: int | None = None) -> bytes | None:
    """The frame found for an entry at 5 s in a cluster that starts at 4 s; ``points_at`` counts children."""
    start = _integer("e7", 4_000)
    place = None if points_at is None else len(start) + len(b"".join(children[:points_at]))
    source = io.BytesIO(b"before" + _element(CLUSTER, start + b"".join(children)) + _simple(1_000, KEYFRAME, b"next"))
    track = VideoTrack(number=1, codec="V_VP9", private=b"", encoded=False)
    found = find_keyframe(source, VideoIndex([5_000], [6], [place], track, 1_000_000), 0)
    return found and source.getvalue()[found[0] : sum(found)]


@pytest.mark.parametrize("points_at", [None, 2])
@pytest.mark.parametrize("wanted", [_simple(1_000, KEYFRAME, b"it"), _group(1_000, b"it", needs_others=False)])
def test_the_frame_an_entry_stands_for(wanted, points_at):
    """Other tracks and other times come first. Not every file says where in the cluster the frame is."""
    others = _simple(1_000, KEYFRAME, b"sound", track=2), _simple(-40, KEYFRAME, b"early")

    assert _find(*others, wanted, _simple(1_040, PLAIN, b"late"), points_at=points_at) == b"it"


@pytest.mark.parametrize(
    "there",
    [
        _simple(1_000, PLAIN, b"it"),
        _simple(1_000, LACED, b"it"),
        _group(1_000, b"it", needs_others=True),
        _simple(1_001, KEYFRAME, b"it"),
        _simple(1_000, KEYFRAME, b"it", track=2),
        _element("ec", b"nothing"),
    ],
)
def test_an_entry_that_stands_for_no_keyframe(there):
    assert _find(there) is None
    assert _find(there, points_at=0) is None


def test_an_entry_that_points_past_the_cluster():
    """The next cluster's frame isn't it, whatever its time."""
    assert _find(_simple(0, KEYFRAME, b"other"), points_at=1) is None


def test_an_entry_that_points_at_no_cluster():
    track = VideoTrack(number=1, codec="V_VP9", private=b"", encoded=False)
    source = io.BytesIO(_simple(5_000, KEYFRAME, b"it"))

    assert find_keyframe(source, VideoIndex([5_000], [0], [None], track, 1_000_000), 0) is None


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
    listed = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "packet=pts,size,flags", "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.split()
    sizes = {int(pts): int(size) for pts, size, flags in (line.split(",")[:3] for line in listed) if "K" in flags}

    index = _read(path)

    assert index.times_ms == [0, 3_000, 6_000, 9_000] == list(sizes)
    unplaced = replace(index, block_offsets=[None] * 4)
    with open(path, "rb") as source:
        assert all(matroska.is_cluster(source, offset) for offset in index.cluster_offsets)
        assert not matroska.is_cluster(source, index.cluster_offsets[0] + 1)
        found = [find_keyframe(source, index, entry) for entry in range(4)]
        assert [length for _, length in found] == list(sizes.values())
        assert [find_keyframe(source, unplaced, entry) for entry in range(4)] == found
