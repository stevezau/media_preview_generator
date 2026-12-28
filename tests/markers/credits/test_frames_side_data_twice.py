"""A video whose 3D layout or rotation is stored twice: FFmpeg refuses it, so it is read again without the SEI."""

from __future__ import annotations

import shutil

import pytest

from media_preview_generator.markers.credits import frames
from tests.helpers.side_data_twice import make_3d_h264_mkv
from tests.helpers.skips import needs_ffmpeg

DROP_SEI = "filter_units=remove_types=6"


def _command(path, *, ffmpeg: str | None = None, keyframes_only: bool = True, **options) -> list[str]:
    command, _hw = frames.decode_command(
        ffmpeg or shutil.which("ffmpeg") or "ffmpeg", str(path), start_s=0.0, length_s=None,
        keyframes_only=keyframes_only, fps=None, gpu=None, gpu_device_path=None, **options,
    )  # fmt: skip
    return command


def _no_boxes(planes):
    return [()] * len(planes)


@needs_ffmpeg
@pytest.mark.parametrize(("keyframes_only", "every_s"), [(True, 2.0), (False, 0.2)])
def test_a_3d_open_gop_video_gives_the_frames_asked_for(tmp_path, keyframes_only, every_s):
    clip = tmp_path / "movie.mkv"
    make_3d_h264_mkv(clip, seconds=20)

    rows = frames.run_decode(
        _command(clip, keyframes_only=keyframes_only), hw_active=False, detect_boxes=_no_boxes, pts_offset_s=0.0
    )

    assert [row[0] for row in rows] == [pytest.approx(n * every_s) for n in range(round(20 / every_s))]


def test_the_second_read_drops_the_sei_and_picks_the_i_pictures_itself():
    first = _command("/m/a.mkv", scale=2)
    again = frames._without_sei(first, DROP_SEI)

    assert "-skip_frame" in first and "-skip_frame" not in again
    assert again[again.index("-bsf:V:0") + 1] == DROP_SEI
    assert again.index("-bsf:V:0") < again.index("-i")
    assert again[again.index("-vf") + 1] == "select=eq(pict_type\\,I)," + first[first.index("-vf") + 1]
    assert again[again.index("-ss") :][:4] == first[first.index("-ss") :][:4]


@pytest.mark.parametrize("options", [{}, {"skip_non_ref": True}])
def test_a_read_of_every_frame_changes_nothing_but_the_sei(options):
    first = _command("/m/a.mkv", keyframes_only=False, **options)
    again = frames._without_sei(first, DROP_SEI)

    at = again.index("-bsf:V:0")
    assert again[at + 1] == DROP_SEI
    assert again[:at] + again[at + 2 :] == first


def test_the_packets_already_dropped_stay_dropped():
    first = _command("/m/a.mkv", keyframes_only=False, keep_every=5)
    again = frames._without_sei(first, DROP_SEI)

    assert again.count("-bsf:V:0") == 1
    assert again[again.index("-bsf:V:0") + 1] == f"{first[first.index('-bsf:V:0') + 1]},{DROP_SEI}"


@pytest.mark.parametrize(("frames_first", "runs"), [(0, 2), (1, 1)])
def test_it_is_read_again_once_and_never_after_a_frame_was_read(tmp_path, monkeypatch, frames_first, runs):
    """``detect_boxes`` may keep its planes, so a read that already gave it some isn't started over."""
    log = tmp_path / "runs"
    fake = tmp_path / "ffmpeg"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\nhead -c {320 * 180 * 3 // 2 * frames_first} /dev/zero\nexit 239\n')
    fake.chmod(0o755)
    monkeypatch.setattr(frames, "side_data_twice_fix", lambda _rc, _lines: DROP_SEI)
    seen: list[int] = []

    with pytest.raises(frames.FrameDecodeError, match="ffmpeg exited 239"):
        frames.run_decode(
            _command("/m/a.mkv", ffmpeg=str(fake)), hw_active=False, pts_offset_s=0.0, chunk_frames=1,
            detect_boxes=lambda planes: seen.append(len(planes)) or _no_boxes(planes),
        )  # fmt: skip

    commands = log.read_text().splitlines()
    assert [DROP_SEI in command for command in commands] == [False, True][:runs]
    assert sum(seen) == frames_first
