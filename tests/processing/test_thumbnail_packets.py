"""A slow file decodes only the packets its thumbnails need, and the thumbnails are the ones a full decode makes."""

from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import random
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from media_preview_generator.media import matroska
from media_preview_generator.media.matroska import VideoIndex, VideoTrack
from media_preview_generator.processing import thumbnail_packets
from media_preview_generator.processing.ffmpeg_exits import missed_references
from media_preview_generator.processing.generator import generate_images
from media_preview_generator.processing.media_details import MediaInfo
from media_preview_generator.processing.thumbnail_packets import PacketPlan, plan_packets
from tests.helpers.ffmpeg_runs import EXPECTED, _runner, _write_frames, assert_published, make_ffmpeg_run
from tests.helpers.skips import needs_ffmpeg

PROCESSING = "media_preview_generator.processing"
GENERATOR = f"{PROCESSING}.generator"
FILTER = "noise=drop='not(key)*0'"

H264_3D_STREAM = "Stream #0:0: Video: h264 (High), yuv420p(tv, progressive), 1920x1008, 23.98 fps, 23.98 tbr"

CLIP_S = 90
KEYFRAME_S = 10
RATE = 24


# ---------------------------------------------------------------------------
# Which stretches, and the filter that keeps them
# ---------------------------------------------------------------------------


def test_each_stretch_runs_from_a_keyframe_to_just_past_its_thumbnail():
    keyframes = list(range(0, 60_000, 10_000))

    # Thumbnails at 0, 25 and 50 s. One due the moment a keyframe is shown starts at the keyframe before: which of the
    # two FFmpeg picks is down to rounding.
    assert thumbnail_packets._needed_stretches(keyframes, 1 / 25, 60_000, 500) == [
        (0, 502),
        (20_000, 25_502),
        (40_000, 50_502),
    ]


def test_stretches_that_touch_are_one():
    keyframes = [0, 10_000, 20_000, 30_000]

    # Thumbnails at 0, 8, 16, 24 and 32 s. The one at 8 s needs the video from 0 on.
    assert thumbnail_packets._needed_stretches(keyframes, 1 / 8, 39_000, 500) == [
        (0, 8_502),
        (10_000, 16_502),
        (20_000, 24_502),
        (30_000, 32_502),
    ]
    assert thumbnail_packets._needed_stretches(keyframes, 1 / 8, 39_000, 6_000) == [(0, 38_002)]


def test_an_index_without_the_first_keyframe_keeps_the_start():
    """Thumbnail 0 is then the first frame, which the index doesn't mention."""
    assert thumbnail_packets._needed_stretches([30_000, 60_000], 1 / 25, 80_000, 500) == [(0, 50_502), (60_000, 75_502)]


def _dropped(packet_filter: str, *, pts: float, dts: float, key: bool) -> bool:
    """Work out the filter's expression as FFmpeg does."""
    tokens = re.findall(r"[a-z]+|\d+|[(),*]", re.fullmatch(r"noise=drop='(.*)'", packet_filter).group(1))
    functions = {
        "if": lambda test, yes, no: yes if test else no,
        "not": lambda value: not value,
        "lt": lambda a, b: a < b,
        "lte": lambda a, b: a <= b,
    }

    def value() -> float:
        token = tokens.pop(0)
        if token.isdigit():
            return int(token)
        if token not in functions:
            return {"pts": pts, "dts": dts, "key": key}[token]
        arguments = []
        while tokens.pop(0) != ")":  # "(" before the first argument, "," before each later one
            arguments.append(value())
        return functions[token](*arguments)

    result = value()
    while tokens:
        assert tokens.pop(0) == "*"
        result *= value()
    return bool(result)


@pytest.mark.parametrize("count", [2, 3, 7, 40])
def test_the_filter_keeps_exactly_the_stretches_and_every_keyframe(count):
    stretches = [(n * 10_000, n * 10_000 + 3_000) for n in range(count)]
    packet_filter = thumbnail_packets._drop_filter(stretches)
    rng = random.Random(1)

    for _ in range(500):
        pts = rng.randrange(count * 10_000 + 20_000)
        dts = pts - rng.randrange(200)
        # The stretch a packet belongs to is the first that ends at or after its decode time; the last never ends.
        start = next((start for start, end in stretches[:-1] if dts <= end), stretches[-1][0])
        assert _dropped(packet_filter, pts=pts, dts=dts, key=False) == (pts < start), (pts, dts)
        assert not _dropped(packet_filter, pts=pts, dts=dts, key=True)


def test_a_packet_without_a_decode_time_is_kept():
    packet_filter = thumbnail_packets._drop_filter([(0, 500), (20_000, 25_500)])

    assert not _dropped(packet_filter, pts=12_000, dts=float(-(2**63)), key=False)


@pytest.mark.parametrize(
    ("line", "missed"),
    [
        ("[hevc @ 0x5581] Could not find ref with POC 41", True),
        ("[h264 @ 0x5581] reference picture missing during reorder", True),
        ("[h264 @ 0x5581] Missing reference picture, default is 65562", True),
        ("[hevc @ 0x5581] Duplicate POC in a sequence: 97.", True),
        ("[hevc @ 0x5581] Error constructing the frame RPS.", True),
        ("[h264 @ 0x5581] mmco: unref short failure", True),
        ("[h264 @ 0x5581] co located POCs unavailable", True),
        ("[h264 @ 0x5581] number of reference frames (0+5) exceeds max (4; probably corrupt input)", False),
        ("frame=  100 fps= 12 q=2.0 size=N/A time=00:10:00.00 bitrate=N/A speed=72x", False),
    ],
)
def test_missed_references(line, missed):
    assert missed_references(["Stream mapping:", line]) is missed


# ---------------------------------------------------------------------------
# Real files
# ---------------------------------------------------------------------------

_ENCODERS = {
    "h264": ["libx264", "-x264-params", f"keyint={KEYFRAME_S * RATE}:min-keyint=200:scenecut=0:bframes=5"],
    "h264-open": ["libx264", "-x264-params", f"keyint={KEYFRAME_S * RATE}:min-keyint=200:scenecut=0:open-gop=1"],
    "h264-open-no-lead": ["libx264", "-x264-params", "keyint=240:min-keyint=200:scenecut=0:open-gop=1:b-bias=-100"],
    "hevc": ["libx265", "-x265-params", f"keyint={KEYFRAME_S * RATE}:min-keyint=200:scenecut=0:open-gop=1:log-level=1"],
    "hevc-566": ["libx265", "-x265-params", "keyint=566:min-keyint=566:scenecut=0:bframes=4:b-adapt=0:log-level=1"],
    "vp9": ["libvpx-vp9", "-g", str(KEYFRAME_S * RATE), "-deadline", "realtime", "-cpu-used", "8", "-auto-alt-ref", "1"],
    "refresh": ["libx264", "-x264-params", f"keyint={KEYFRAME_S * RATE}:min-keyint=200:scenecut=0:intra-refresh=1"],
}  # fmt: skip


@functools.lru_cache(maxsize=1)
def _encoders() -> str:
    listed = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30)
    return listed.stdout


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    """A real video with a keyframe every 10 s, every frame of it different."""
    folder = tmp_path_factory.mktemp("clips")
    made: dict[tuple, str] = {}

    def make(kind: str, suffix: str = "mkv", extra: tuple[str, ...] = ()) -> str:
        encoder = _ENCODERS[kind]
        if f" {encoder[0]} " not in _encoders():
            pytest.skip(f"this FFmpeg has no {encoder[0]}")
        if (kind, suffix, extra) not in made:
            path = folder / f"{kind}{len(made)}.{suffix}"
            source = f"testsrc2=d={CLIP_S}:s=192x108:r={RATE}"
            subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", source, "-threads", "4"]
                + ["-pix_fmt", "yuv420p", "-c:v", *encoder, *extra, str(path)],
                check=True,
                capture_output=True,
                timeout=120,
            )
            made[(kind, suffix, extra)] = str(path)
        return made[(kind, suffix, extra)]

    return make


def _plan(video: str, interval: int = 6) -> PacketPlan | None:
    return plan_packets(video, MediaInfo.parse(video), fps_value=round(1 / interval, 6), ffmpeg_path=None)


def _thumbnails(video: str, folder: Path, config, **kwargs) -> dict[str, bytes]:
    success, count, *_ = generate_images(video, str(folder), None, None, config, **kwargs)
    made = {path.name: path.read_bytes() for path in folder.glob("*.jpg")}
    assert success and len(made) == count
    return made


@needs_ffmpeg
@pytest.mark.parametrize("interval", [6, 7, 9])
@pytest.mark.parametrize("kind", ["h264", "hevc", "vp9"])
def test_the_thumbnails_are_those_of_a_full_decode(clip, kind, interval, mock_config, tmp_path, loguru_caplog):
    video = clip(kind)
    mock_config.thumbnail_interval = interval
    with patch(f"{GENERATOR}.plan_packets", return_value=None):
        whole = _thumbnails(video, tmp_path / "whole", mock_config)

    plans: list[PacketPlan | None] = []

    def planned(*args, **kwargs):
        plans.append(plan_packets(*args, **kwargs))
        return plans[-1]

    with patch(f"{GENERATOR}.plan_packets", side_effect=planned), loguru_caplog.at_level("INFO"):
        quick = _thumbnails(video, tmp_path / "quick", mock_config)

    assert plans[0] is not None and plans[0].share < 0.9
    assert "Re-running" not in loguru_caplog.text and "Retrying" not in loguru_caplog.text
    assert f"Decoding about {plans[0].share:.0%} of the video so each thumbnail is unique" in loguru_caplog.text
    assert quick == whole
    assert len(set(whole.values())) == len(whole) >= CLIP_S // interval


@needs_ffmpeg
def test_far_fewer_frames_are_decoded(clip):
    """What makes it faster: the decoder never sees the packets."""
    video = clip("h264")

    def decoded(options: list[str]) -> int:
        run = subprocess.run(
            ["ffmpeg", "-nostdin", *options, "-i", video, "-fps_mode", "passthrough", "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert run.returncode == 0, run.stderr
        return int(re.findall(r"frame=\s*(\d+)", run.stderr)[-1])

    plan = _plan(video, 9)
    whole = decoded([])
    assert whole == CLIP_S * RATE
    assert decoded(["-bsf:V:0", plan.packet_filter]) == pytest.approx(whole * plan.share, rel=0.1)


@needs_ffmpeg
@pytest.mark.parametrize("kind", ["refresh", "h264-open", "h264-open-no-lead"])
def test_h264_keyframes_that_arent_a_clean_start_give_no_plan(clip, kind, loguru_caplog):
    """With intra refresh the frames marked as keyframes are predicted ones. With an open GOP they are whole pictures,
    but after a skip FFmpeg's decoder still gives later frames another one's time or an older picture."""
    with loguru_caplog.at_level("DEBUG"):
        assert _plan(clip(kind)) is None
    assert "decoding can't start at its keyframe at" in loguru_caplog.text


@needs_ffmpeg
def test_a_new_picture_with_the_number_of_a_held_one_is_noticed(clip, mock_config, tmp_path, loguru_caplog):
    """HEVC numbers its pictures up to 256 here and an open GOP doesn't start again, so a skip of about 256 frames gives
    a new picture the number of one the decoder still holds. It then drops the new one and shows a wrong picture."""
    video = clip("hevc-566")
    mock_config.thumbnail_interval = 12
    assert _plan(video, 12) is not None
    with patch(f"{GENERATOR}.plan_packets", return_value=None):
        whole = _thumbnails(video, tmp_path / "whole", mock_config)

    with loguru_caplog.at_level("INFO"):
        quick = _thumbnails(video, tmp_path / "quick", mock_config)

    assert "with a full decode: the quick decode skipped frames some thumbnails need" in loguru_caplog.text
    assert quick == whole


@needs_ffmpeg
def test_an_index_that_points_at_other_frames_gives_no_plan(clip):
    video = clip("h264")
    assert _plan(video) is not None

    with open(video, "rb") as source:
        index = matroska.read_video_index(source)
    between = replace(index, times_ms=[max(0, time_ms - 5_000) for time_ms in index.times_ms])
    with (
        patch.object(matroska, "read_video_index", return_value=between),
        pytest.raises(ValueError, match="decoding can't start at its keyframe at 5000 ms"),
    ):
        thumbnail_packets._plan_from_file(video, 1 / 6, CLIP_S * 1000, 667)


@needs_ffmpeg
def test_a_file_that_starts_later_gives_no_plan(clip, loguru_caplog):
    """FFmpeg moves such a file's times, so the plan's would be off."""
    with loguru_caplog.at_level("DEBUG"):
        assert _plan(clip("h264", extra=("-output_ts_offset", "0.5"))) is None
    assert "it starts at 0.5 s and counts in 1/1000 s" in loguru_caplog.text


@needs_ffmpeg
def test_only_matroska_is_planned(clip):
    assert _plan(clip("h264", suffix="mp4")) is None


# ---------------------------------------------------------------------------
# What is left to a full decode without asking ffprobe
# ---------------------------------------------------------------------------


def _media(**changes) -> SimpleNamespace:
    values = {
        "container": "Matroska",
        "codec": "AVC",
        "tracks": 1,
        "duration": 600_000,
        "rate": "25.000",
        "mode": "CFR",
    }
    values |= changes
    track = SimpleNamespace(
        format=values["codec"], duration=values["duration"], frame_rate=values["rate"], frame_rate_mode=values["mode"]
    )
    return SimpleNamespace(
        general_tracks=[SimpleNamespace(format=values["container"])], video_tracks=[track] * values["tracks"]
    )


@pytest.fixture
def checks():
    """The two that read the file, both content with it."""
    with (
        patch.object(thumbnail_packets, "_check_times") as times,
        patch.object(thumbnail_packets, "_plan_in_child", return_value=PacketPlan(FILTER, 0.5)) as child,
    ):
        yield SimpleNamespace(times=times, child=child)


@pytest.mark.parametrize("container", ["Matroska", "WebM"])
@pytest.mark.parametrize("codec", ["AVC", "HEVC", "VP9"])
def test_the_file_is_read_for_its_plan(checks, container, codec):
    plan = plan_packets("/m.mkv", _media(container=container, codec=codec), fps_value=0.04, ffmpeg_path="/x/ffmpeg")

    assert plan == PacketPlan(FILTER, 0.5)
    checks.times.assert_called_once_with("/m.mkv", "/x/ffmpeg")
    # Ten minutes; 16 frames at 25 fps are 640 ms.
    checks.child.assert_called_once_with("/m.mkv", 0.04, 600_000, 640)


@pytest.mark.parametrize(
    "changes",
    [
        {"container": "MPEG-4"},
        {"container": None},
        {"codec": "AV1"},
        {"codec": "MPEG Video"},
        {"tracks": 2},
        {"tracks": 0},
        {"duration": None},
        # A slideshow or a screen recording.
        {"mode": "VFR"},
        {"rate": "1.000"},
        {"rate": None},
        # Damaged: working out the thumbnails of 300 years takes hours.
        {"duration": 10**13},
    ],
)
def test_other_files_are_decoded_whole(checks, changes):
    assert plan_packets("/m.mkv", _media(**changes), fps_value=0.04, ffmpeg_path=None) is None
    checks.times.assert_not_called()
    checks.child.assert_not_called()


@pytest.mark.parametrize("failed", ["times", "child"])
@pytest.mark.parametrize(
    "error", [thumbnail_packets._DecodeWholeError("no"), subprocess.TimeoutExpired("x", 30), OSError("no")]
)
def test_a_file_that_failed_a_check_gets_no_plan(checks, failed, error):
    getattr(checks, failed).side_effect = error

    assert plan_packets("/m.mkv", _media(), fps_value=0.04, ffmpeg_path=None) is None


def _index(count: int, every_ms: int = 10_000, **track) -> VideoIndex:
    return VideoIndex([float(n * every_ms) for n in range(count)], [0] * count, _track("V_VP9", **track), 10**6)


@pytest.fixture
def every_ten_seconds(tmp_path):
    """A file with a keyframe every 10 s in its index, all of them a clean start."""
    video = tmp_path / "m.mkv"
    video.write_bytes(b"")
    with (
        patch.object(matroska, "read_video_index", return_value=_index(60)) as index,
        patch.object(thumbnail_packets, "_check_starts") as check,
    ):
        yield SimpleNamespace(video=str(video), index=index, check=check)


def test_a_plan_checks_the_keyframes_it_decodes_from(every_ten_seconds):
    plan = thumbnail_packets._plan_from_file(every_ten_seconds.video, 0.04, 600_000, 640)

    assert plan.packet_filter.startswith("noise=drop='not(key)*if(")
    # Thumbnails every 25 s: from 20 s to 25.6 s, from 40 s to 50.6 s, and so on.
    assert plan.share == pytest.approx(0.33, abs=0.02)
    (source, index, starts), _ = every_ten_seconds.check.call_args
    assert (source.name, index) == (every_ten_seconds.video, every_ten_seconds.index.return_value)
    # The entries for 20, 40 and 70 s.
    assert starts[:3] == [2, 4, 7]


def test_no_index_no_plan(every_ten_seconds):
    every_ten_seconds.index.return_value = None

    with pytest.raises(ValueError, match="no usable seek index"):
        thumbnail_packets._plan_from_file(every_ten_seconds.video, 0.04, 600_000, 640)


def test_little_to_leave_out_is_no_plan(every_ten_seconds):
    """A thumbnail every 2 s needs nearly every packet."""
    with pytest.raises(ValueError, match="the thumbnails need 100% of it"):
        thumbnail_packets._plan_from_file(every_ten_seconds.video, 0.5, 600_000, 640)
    every_ten_seconds.check.assert_not_called()


def test_a_filter_too_long_for_a_command_line_is_no_plan(every_ten_seconds, monkeypatch):
    monkeypatch.setattr(thumbnail_packets, "_MAX_FILTER_CHARS", 200)

    with pytest.raises(ValueError, match="too many for one run"):
        thumbnail_packets._plan_from_file(every_ten_seconds.video, 0.04, 600_000, 640)
    every_ten_seconds.check.assert_not_called()


def _child(stdout: bytes, code: int = 0):
    answer = subprocess.CompletedProcess([], code, stdout, b"")
    return patch.object(thumbnail_packets.bounded_process, "run_bounded", return_value=answer)


def test_the_file_is_read_in_a_process_that_can_be_given_up_on():
    """A read on a dead mount never returns, and nothing can stop it inside the app."""
    with _child(b'{"packet_filter": "f", "share": 0.5}') as run:
        assert thumbnail_packets._plan_in_child("/m\udce9.mkv", 0.04, 600_000, 640) == PacketPlan("f", 0.5)

    (command,), kwargs = run.call_args
    assert command[:3] == [sys.executable, "-m", "media_preview_generator.processing.thumbnail_packets"]
    assert json.loads(command[3]) == ["/m\udce9.mkv", 0.04, 600_000, 640]
    assert kwargs["timeout"] == 30


def test_a_read_that_never_returns_is_given_up_on(tmp_path, monkeypatch):
    """Opening a pipe nobody writes to waits forever, as a file on a dead mount does."""
    os.mkfifo(tmp_path / "m.mkv")
    monkeypatch.setattr(thumbnail_packets, "_CHECK_TIMEOUT_S", 2)

    with pytest.raises(subprocess.TimeoutExpired):
        thumbnail_packets._plan_in_child(str(tmp_path / "m.mkv"), 0.04, 600_000, 640)


@pytest.mark.parametrize(
    ("stdout", "code", "why"),
    [
        (b'{"reason": "it has no usable seek index"}', 0, "it has no usable seek index"),
        (b"", 1, "gave no answer \\(exit code 1\\)"),
        (b"null", 0, "gave no answer"),
        (b'{"share": 0.5}', 0, "gave no answer"),
    ],
)
def test_a_process_that_gave_no_plan(stdout, code, why):
    with _child(stdout, code), pytest.raises(thumbnail_packets._DecodeWholeError, match=why):
        thumbnail_packets._plan_in_child("/m.mkv", 0.04, 600_000, 640)


@pytest.mark.parametrize(("name", "why"), [("damaged.mkv", "Unknown EBML size"), ("gone.mkv", "No such file")])
def test_a_file_the_process_cant_read(tmp_path, name, why):
    (tmp_path / "damaged.mkv").write_bytes(bytes.fromhex("1a45dfa380") + b"\x18\x53\x80\x67" + b"\xff" * 40)

    with pytest.raises(thumbnail_packets._DecodeWholeError, match=why):
        thumbnail_packets._plan_in_child(str(tmp_path / name), 0.04, 600_000, 640)


# ---------------------------------------------------------------------------
# What a file is asked before it is trusted
# ---------------------------------------------------------------------------


def _track(codec: str, *, encoded: bool = False) -> VideoTrack:
    # The low two bits say how long the size in front of each unit is: 4 bytes.
    return VideoTrack(number=1, codec=codec, private=b"\x03" * 23, encoded=encoded)


def _units(*first_bytes: int) -> bytes:
    """A frame of units that hold their first byte and one more."""
    return b"".join(bytes([0, 0, 0, 2, first, 0]) for first in first_bytes)


@pytest.mark.parametrize(
    ("codec", "frame", "clean"),
    [
        # H.264: the unit's kind is its low five bits. 9, 7, 8 and 6 come before the picture; 5 is an IDR one, 1 isn't.
        ("V_MPEG4/ISO/AVC", _units(0x09, 0x67, 0x68, 0x06, 0x65), True),
        ("V_MPEG4/ISO/AVC", _units(0x09, 0x67, 0x68, 0x06, 0x41), False),
        ("V_MPEG4/ISO/AVC", _units(0x09, 0x67), False),
        # HEVC: bits 1 to 6. 32 to 39 come before the picture; 21, 20, 19 and 16 are access points, 1 and 22 aren't.
        ("V_MPEGH/ISO/HEVC", _units(32 << 1, 33 << 1, 34 << 1, 39 << 1, 21 << 1), True),
        ("V_MPEGH/ISO/HEVC", _units(20 << 1), True),
        ("V_MPEGH/ISO/HEVC", _units(19 << 1), True),
        ("V_MPEGH/ISO/HEVC", _units(16 << 1), True),
        ("V_MPEGH/ISO/HEVC", _units(32 << 1, 1 << 1), False),
        ("V_MPEGH/ISO/HEVC", _units(22 << 1), False),
        # VP9: a keyframe, one of profile 2, a predicted frame, an earlier frame shown again, no frame at all.
        ("V_VP9", b"\x82\x49", True),
        ("V_VP9", b"\x92\x49", True),
        ("V_VP9", b"\x86\x49", False),
        ("V_VP9", b"\x88\x49", False),
        ("V_VP9", b"\x02\x49", False),
        ("V_AV1", b"\x82\x49", False),
    ],
)
def test_the_first_picture_says_whether_decoding_can_start_there(codec, frame, clean):
    # Another frame follows it in the file, which must not be read for an answer.
    source = io.BytesIO(b"before" + frame + _units(0x65))

    assert thumbnail_packets._is_clean_start(source, 6, len(frame), _track(codec)) is clean


@pytest.mark.parametrize("bad", [None, 0, 990])
def test_a_sample_of_the_keyframes_is_looked_at(bad):
    """From the first to nearly the last, and one that fails is enough."""
    source = io.BytesIO(b"\x86\x82")
    looked_at: list[int] = []

    def find(source, index, entry):
        looked_at.append(entry)
        return (0, 1) if bad is not None and entry >= bad else (1, 1)

    fails = pytest.raises(ValueError, match="keyframe at 0 ms") if bad == 0 else contextlib.nullcontext()
    with patch.object(matroska, "find_keyframe", side_effect=find), fails:
        thumbnail_packets._check_starts(source, _index(1000), list(range(1000)))

    assert looked_at[0] == 0
    assert bad == 0 or (len(looked_at) == 60 and looked_at[-1] == 983)


def test_an_entry_without_a_frame_is_no_clean_start():
    with patch.object(matroska, "find_keyframe", return_value=None), pytest.raises(ValueError, match="at 10000 ms"):
        thumbnail_packets._check_starts(io.BytesIO(b"\x82"), _index(3), [1])


def test_a_video_stored_compressed_is_not_looked_at():
    """Its frames' first bytes aren't the codec's."""
    with pytest.raises(ValueError, match="compressed or encrypted"):
        thumbnail_packets._check_starts(io.BytesIO(b"\x82"), _index(3, encoded=True), [1])


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ('{"streams": [{"time_base": "1/1000"}], "format": {"start_time": "0.000000"}}', None),
        ('{"streams": [{"time_base": "1/90000"}], "format": {"start_time": "0.000000"}}', "counts in 1/90000 s"),
        ('{"streams": [{"time_base": "1/1000"}], "format": {"start_time": "0.062000"}}', "starts at 0.062 s"),
        ('{"streams": [], "format": {"start_time": "0.000000"}}', "couldn't say"),
        (None, "couldn't say"),
        ("{}", "couldn't say"),
        ("not json", "couldn't say"),
    ],
)
def test_the_times_have_to_be_the_ones_in_the_index(answer, why):
    fails = pytest.raises(thumbnail_packets._DecodeWholeError, match=why) if why else contextlib.nullcontext()
    with patch(f"{PROCESSING}.media_details.ffprobe_output", return_value=answer) as ffprobe, fails:
        thumbnail_packets._check_times("/m.mkv", "/x/ffmpeg")

    assert ffprobe.call_args.args[1] == "/m.mkv" and ffprobe.call_args.kwargs["ffmpeg_path"] == "/x/ffmpeg"


# ---------------------------------------------------------------------------
# The runs a plan leads to
# ---------------------------------------------------------------------------


@pytest.fixture
def ffmpeg_run(mock_config, tmp_path):
    return make_ffmpeg_run(mock_config, tmp_path)


def _planned_runs(ffmpeg_run, attempts, *, gap=30.0, **kwargs):
    with patch(f"{GENERATOR}.plan_packets", return_value=PacketPlan(FILTER, 0.4)) as plan:
        return ffmpeg_run(attempts, keyframe_gap=gap, **kwargs), plan


def test_a_slow_file_is_run_with_its_plan(ffmpeg_run, mock_config, tmp_path):
    outcome, plan = _planned_runs(ffmpeg_run, [(0, EXPECTED)])

    assert_published(outcome, EXPECTED)
    assert outcome.calls == [{"use_skip": False, "init_vulkan": False, "packet_filter": FILTER}]
    assert plan.call_args.args[0] == str(tmp_path / "movie.mkv")
    assert plan.call_args.kwargs == {"fps_value": 0.1, "ffmpeg_path": mock_config.ffmpeg_path}


@pytest.mark.parametrize(
    "first",
    [
        (1, 0),
        (1, EXPECTED),
        (0, EXPECTED // 2),
        (0, EXPECTED, "[hevc @ 0x5581] Could not find ref with POC 41"),
    ],
)
def test_a_plan_that_didnt_work_is_followed_by_a_full_decode(ffmpeg_run, first):
    outcome, _ = _planned_runs(ffmpeg_run, [first, (0, EXPECTED)])

    assert_published(outcome, EXPECTED)
    assert outcome.calls[1:] == [{"use_skip": False, "init_vulkan": False}]


@pytest.mark.parametrize("ending", [(1, []), (0, ["[h264 @ 0x5581] mmco: unref short failure"])])
def test_a_run_that_decoded_the_whole_video_is_not_repeated(ffmpeg_run, ending):
    """The runner leaves the filter out of a video it has to read without its SEI."""
    exit_code, stderr = ending
    runs: list[dict] = []

    def factory(*, output_folder, last_command, **_kwargs):
        def run(use_skip=False, **kwargs):
            runs.append(kwargs)
            last_command[:] = ["ffmpeg", "-bsf:V:0", "filter_units=remove_types=6"]
            _write_frames(output_folder, EXPECTED)
            return exit_code, 1.0, "10x", stderr

        return run

    outcome, _ = _planned_runs(ffmpeg_run, [], runner_factory=factory)

    assert_published(outcome, EXPECTED)
    assert [kwargs.get("packet_filter") for kwargs in runs] == [FILTER]


@pytest.mark.parametrize(("gap", "keyframes_only"), [(2.0, True), (None, False)])
def test_a_file_that_isnt_slow_for_its_keyframes_is_not_planned(ffmpeg_run, gap, keyframes_only):
    outcome, plan = _planned_runs(ffmpeg_run, [(0, EXPECTED)], gap=gap)

    plan.assert_not_called()
    assert outcome.calls == [{"use_skip": keyframes_only, "init_vulkan": False}]


def test_profile_5_is_decoded_whole(ffmpeg_run):
    outcome, plan = _planned_runs(ffmpeg_run, [(0, EXPECTED)], dv5=True)

    plan.assert_not_called()
    assert outcome.calls[0]["init_vulkan"] and "packet_filter" not in outcome.calls[0]


def _commands(tmp_path, mock_config, endings: list[tuple[int, list[str]]], packet_filter: str) -> list[list[str]]:
    """The command lines of one run of the real runner, whose FFmpeg ends as ``endings`` says, one after another."""
    commands: list[list[str]] = []

    def popen(args, **kwargs):
        exit_code, lines = endings[len(commands)]
        commands.append(args)
        kwargs["stderr"].write("\n".join(lines) + "\n")
        kwargs["stderr"].flush()
        return SimpleNamespace(pid=4242, returncode=exit_code, poll=lambda: exit_code, wait=lambda *a, **k: exit_code)

    with patch("media_preview_generator.processing.ffmpeg_runner.subprocess.Popen", side_effect=popen):
        _runner(tmp_path, mock_config, None, None)(use_skip=False, packet_filter=packet_filter)
    return commands


def test_a_video_read_without_its_sei_is_decoded_whole(tmp_path, mock_config):
    """The SEI says where an open-GOP encode can be joined, which leaving packets out relies on."""
    refused = (239, [H264_3D_STREAM, "[vf#0:0 @ 0x5ce1] Task finished with error code: -17 (File exists)"])

    first, again = _commands(tmp_path, mock_config, [refused, (0, [])], FILTER)

    assert first[first.index("-bsf:V:0") + 1] == FILTER
    assert again.count("-bsf:V:0") == 1 and again[again.index("-bsf:V:0") + 1] == "filter_units=remove_types=6"
    assert again[again.index("-vf") + 1].startswith("fps=")


def test_a_long_filter_is_shortened_in_the_log_only(tmp_path, mock_config, loguru_caplog):
    long_filter = "noise=drop='" + "x" * 50_000 + "'"

    with loguru_caplog.at_level("DEBUG"):
        (command,) = _commands(tmp_path, mock_config, [(0, [])], long_filter)

    assert long_filter in command
    logged = next(record.message for record in loguru_caplog.records if "FFmpeg command:" in record.message)
    assert len(logged) < 2_500 and "… (50013 characters)" in logged
