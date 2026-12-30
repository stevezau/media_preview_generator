"""A video whose 3D layout or rotation is stored twice: FFmpeg refuses it, so it is read again without the SEI."""

from __future__ import annotations

import shutil

import pytest

from media_preview_generator.markers.audio import end_picture
from media_preview_generator.markers.credits import frames
from tests.helpers.side_data_twice import make_3d_h264_mkv
from tests.helpers.skips import needs_ffmpeg

DROP_SEI = "filter_units=remove_types=6"
REFUSED = (
    "  Stream #0:0: Video: h264 (High), yuv420p(tv, progressive), 1920x1008, 23.98 fps, 23.98 tbr\\n"
    "[vf#0:0 @ 0x5ce1e7324d00] Task finished with error code: -17 (File exists)\\n"
    "Conversion failed!\\n"
)


def _no_boxes(planes):
    return [()] * len(planes)


def _rows(
    path, *, ffmpeg: str | None = None, start_s=0.0, keyframes_only=True, detect_boxes=_no_boxes, gpu=None,
    gpu_device_path=None, **options,
):  # fmt: skip
    return frames.decode_rows(
        str(path), ffmpeg=ffmpeg or shutil.which("ffmpeg"), start_s=start_s, length_s=None, start_time_s=0.0, fps=None,
        keyframes_only=keyframes_only, gpu=gpu, gpu_device_path=gpu_device_path, detect_boxes=detect_boxes, **options,
    )  # fmt: skip


def _refusing_ffmpeg(tmp_path, *, frames_first: int = 0, scale: int = 1) -> tuple[str, object]:
    """An ffmpeg that writes ``frames_first`` frames, then refuses the video; each run's arguments go to the log."""
    log, fake = tmp_path / "runs", tmp_path / "ffmpeg"
    size = 320 * 180 * 3 // 2 * scale * scale * frames_first
    fake.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\nprintf '{REFUSED}' >&2\nhead -c {size} /dev/zero\nexit 239\n")
    fake.chmod(0o755)
    return str(fake), log


@needs_ffmpeg
@pytest.mark.parametrize(("keyframes_only", "every_s"), [(True, 2.0), (False, 0.2)])
def test_a_3d_open_gop_video_gives_the_frames_asked_for(tmp_path, keyframes_only, every_s):
    clip = tmp_path / "movie.mkv"
    make_3d_h264_mkv(clip, seconds=20)

    rows = _rows(clip, keyframes_only=keyframes_only)

    assert [row[0] for row in rows] == [pytest.approx(n * every_s) for n in range(round(20 / every_s))]


@needs_ffmpeg
@pytest.mark.parametrize("keyframes_only", [True, False])
def test_a_read_that_starts_part_way_gives_its_frames(tmp_path, keyframes_only):
    """Credits are read near the end of a file, and an open-GOP encode marks where it can be joined in the SEI."""
    clip, plain = tmp_path / "movie.mkv", tmp_path / "plain.mkv"
    make_3d_h264_mkv(clip, seconds=20)
    make_3d_h264_mkv(plain, seconds=20, stored_twice=False)

    rows = _rows(clip, start_s=11.0, keyframes_only=keyframes_only)

    if keyframes_only:
        assert [row[0] for row in rows] == [12.0, 14.0, 16.0, 18.0]
    else:
        assert len(rows) == 45
        assert rows == _rows(plain, start_s=11.0, keyframes_only=False)


@needs_ffmpeg
def test_the_end_picture_of_a_3d_video_is_read(tmp_path):
    clip, plain = tmp_path / "movie.mkv", tmp_path / "plain.mkv"
    make_3d_h264_mkv(clip, seconds=8)
    make_3d_h264_mkv(plain, seconds=8, stored_twice=False)

    got, expected = (
        end_picture.decode_frames(
            str(path), 5.0, 2.0, ffmpeg=shutil.which("ffmpeg"), gpu=None, gpu_device_path=None, container_start_s=0.0,
            download_format=None,
        )
        for path in (clip, plain)
    )  # fmt: skip

    assert len(expected) > 10
    assert [at for at, _frame in got] == [at for at, _frame in expected]
    assert all((mine == theirs).all() for (_at, mine), (_at2, theirs) in zip(got, expected, strict=True))


@pytest.mark.parametrize("window", [{"keyframes_only": False}, {"keyframes_only": False, "skip_non_ref": True}])
def test_a_command_for_every_frame_only_gains_the_filter(window):
    def command(drop_sei_bsf):
        return frames.decode_command(
            "ffmpeg", "/m/a.mkv", start_s=0.0, length_s=None, fps=None, gpu=None, gpu_device_path=None,
            drop_sei_bsf=drop_sei_bsf, **window,
        )[0]  # fmt: skip

    again = command(DROP_SEI)

    at = again.index("-bsf:V:0")
    assert again[at + 1] == DROP_SEI and at < again.index("-i")
    del again[at : at + 2]
    at = again.index("-flags")
    assert again[at + 1] == "+output_corrupt" and at < again.index("-i")
    assert again[:at] + again[at + 2 :] == command(None)


@pytest.mark.parametrize(
    ("window", "packet_filters"),
    [
        ({}, DROP_SEI),
        ({"keep_every": 5}, f"noise=drop=mod(n\\,5),{DROP_SEI}"),
        ({"drop_non_key": True}, f"noise=drop=not(key),{DROP_SEI}"),
    ],
)
def test_an_h264_keyframe_command_picks_the_i_pictures_itself(window, packet_filters):
    again, _hw = frames.decode_command(
        "ffmpeg", "/m/a.mkv", start_s=0.0, length_s=None, fps=None, gpu=None, gpu_device_path=None,
        keyframes_only=True, drop_sei_bsf=DROP_SEI, **window,
    )  # fmt: skip

    assert "-skip_frame" not in again
    assert again.count("-bsf:V:0") == 1 and again[again.index("-bsf:V:0") + 1] == packet_filters
    assert again[again.index("-vf") + 1].startswith("select=eq(pict_type\\,I),")


def test_an_hevc_keyframe_command_still_decodes_keyframes_only():
    """HEVC says which frames are keyframes outside the SEI, so a long 4K tail isn't decoded whole."""
    drop_hevc_sei = "filter_units=remove_types=39"
    again, _hw = frames.decode_command(
        "ffmpeg", "/m/a.mkv", start_s=0.0, length_s=None, fps=None, gpu=None, gpu_device_path=None,
        keyframes_only=True, drop_sei_bsf=drop_hevc_sei,
    )  # fmt: skip

    assert again[again.index("-skip_frame") + 1] == "nokey"
    assert again[again.index("-bsf:V:0") + 1] == drop_hevc_sei
    assert "select" not in again[again.index("-vf") + 1]


@pytest.mark.parametrize(("gpu", "device"), [(None, None), ("NVIDIA", "cuda:0"), ("INTEL", "/dev/dri/renderD128")])
def test_it_is_read_again_once_on_the_same_device(tmp_path, gpu, device):
    fake, log = _refusing_ffmpeg(tmp_path)

    with pytest.raises(frames.SideDataTwiceError, match=r"^a\.mkv stores its 3D layout or rotation twice$"):
        _rows("/m/a.mkv", ffmpeg=fake, gpu=gpu, gpu_device_path=device)

    commands = log.read_text().splitlines()
    assert [DROP_SEI in command for command in commands] == [False, True]
    assert ["-hwaccel" in command for command in commands] == [gpu is not None] * 2


def test_it_is_not_read_again_after_a_frame_was_read(tmp_path):
    """``detect_boxes`` may keep its planes, so a read that already gave it some isn't started over."""
    fake, log = _refusing_ffmpeg(tmp_path, frames_first=1)
    seen: list[int] = []

    with pytest.raises(frames.FrameDecodeError, match="ffmpeg exited 239"):
        _rows("/m/a.mkv", ffmpeg=fake, detect_boxes=lambda planes: seen.append(len(planes)) or _no_boxes(planes))

    assert seen == [1]
    assert len(log.read_text().splitlines()) == 1
