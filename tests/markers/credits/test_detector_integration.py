"""Real ffmpeg and the real text detection model: the detector on generated clips of a story, a roll and a scene."""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess

import pytest

from media_preview_generator.markers.credits import detector, frames, textdet_helper

pytestmark = pytest.mark.integration

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


@pytest.fixture
def real_model(monkeypatch):
    """ffmpeg, with the text detection model set for the helper; skips without either or the font."""
    model = os.environ.get(textdet_helper.MODEL_ENV, textdet_helper.DEFAULT_MODEL_PATH)
    ffmpeg = shutil.which("ffmpeg")
    if not (ffmpeg and os.path.isfile(model) and os.path.isfile(FONT)):
        pytest.skip("needs ffmpeg, the DejaVuSans font and the text detection model")
    monkeypatch.setenv(textdet_helper.MODEL_ENV, model)
    return ffmpeg


H264 = ["-c:v", "libx264", "-preset", "veryfast"]
VP9 = ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-row-mt", "1", "-b:v", "1M"]


def _generated_roll(path, ffmpeg: str, *, scene_s: int, gop: int, encoder: list[str] = H264, fontsize: int = 24) -> str:
    """420 s of text-free gradients, then 120 s of names scrolling up over black (a new line every 3 s, 20 px/s), then
    optionally a scene after the credits; a keyframe every ``gop`` frames at 24 fps, names ``fontsize`` px high
    on the 640x360 picture. The gradients' colours are given: left "random", ffmpeg draws them from a source its
    ``seed`` doesn't set, so every run made another picture (grey 94-170 on the first frame) and the small-text test
    answered at 320x180 on some of them."""
    roll = ",".join(
        f"drawtext=fontfile={FONT}:text='NAME {i}':fontcolor=white:fontsize={fontsize}:x=(w-tw)/2:y=h-20*t+{i * 60}"
        for i in range(40)
    )
    inputs = ["-f", "lavfi", "-i",
              "gradients=size=640x360:rate=24:speed=0.02:seed=3:c0=0x3050a0:c1=0xc08040,trim=duration=420,"
              "setpts=PTS-STARTPTS",  # fmt: skip
              "-f", "lavfi", "-i", f"color=c=black:size=640x360:rate=24:duration=120,{roll}"]  # fmt: skip
    if scene_s:
        inputs += [
            "-f",
            "lavfi",
            "-i",
            f"gradients=size=640x360:rate=24:speed=0.05:seed=9:c0=0x406030:c1=0xa0a0c0,trim=duration={scene_s},"
            "setpts=PTS-STARTPTS",
        ]
    streams = "".join(f"[{i}:v]" for i in range(len(inputs) // 4))
    subprocess.run([ffmpeg, "-v", "error", *inputs, "-filter_complex", f"{streams}concat=n={len(inputs) // 4}:v=1:a=0[v]", "-map", "[v]",
            *encoder, "-g", str(gop), "-pix_fmt", "yuv420p", str(path)], check=True)  # fmt: skip
    return str(path)


def _find_credits_on_the_cpu(clip: str, ffmpeg: str, *, duration_s: int, frames_read: dict[int, int] | None = None):
    """``find_credits`` with the CPU helper; ``frames_read`` counts the frames text detection read, by frame height."""
    # A throwaway pool of this test's own, closed here: the app's singleton (``get_textdet_pool``) is never closed,
    # since ``close_all`` ends a pool permanently.
    pool = textdet_helper.TextDetectorPool()

    def detect_boxes(planes):
        if frames_read is not None:
            frames_read[planes.shape[1]] = frames_read.get(planes.shape[1], 0) + len(planes)
        return pool.detect_boxes(planes, gpu=None, gpu_device_path=None)

    try:
        return detector.find_credits(clip, duration_ms=duration_s * 1000, is_episode=False, ffmpeg=ffmpeg,
                                     detect_boxes=detect_boxes, gpu=None, gpu_device_path=None)  # fmt: skip
    finally:
        pool.close_all()


@pytest.mark.timeout(600)
@pytest.mark.parametrize(("scene_s", "expected_end"), [(0, None), (60, 540.0)])
def test_real_decode_and_detection_on_a_generated_roll(tmp_path, real_model, scene_s, expected_end):
    clip = _generated_roll(tmp_path / "movie.mkv", real_model, scene_s=scene_s, gop=48)
    result = _find_credits_on_the_cpu(clip, real_model, duration_s=540 + scene_s)
    assert result.start_s is not None and abs(result.start_s - 420.0) <= 10.0
    if expected_end is None:
        assert result.end_s is None and result.end_rows == ()
    else:
        assert result.end_s is not None and abs(result.end_s - expected_end) <= 3.0


@pytest.mark.timeout(900)
def test_an_intra_only_encode_answers_like_a_normal_one(tmp_path, real_model):
    # Every frame a keyframe: read in full, the keyframe pass would put all 14400 frames of this tail through text
    # detection. Thinned before decode it reads about what the 2 s GOP encode of the same picture does at 320x180, and
    # answers the same start and end. The answer ends in a scene, so the rest of the file is read again at 640x360:
    # the GOP encode from the end, the intra-only one from the tail's own start (its stride counts from the seek),
    # which is its whole tail again, thinned the same way.
    answers = {}
    frames_read: dict[int, dict[int, int]] = {48: {}, 1: {}}
    for gop in (48, 1):
        clip = _generated_roll(tmp_path / f"gop{gop}.mkv", real_model, scene_s=60, gop=gop)
        answers[gop] = _find_credits_on_the_cpu(clip, real_model, duration_s=600, frames_read=frames_read[gop])
    normal, intra = answers[48], answers[1]
    assert normal.start_s is not None and intra.start_s is not None and abs(intra.start_s - normal.start_s) <= 2.0
    assert normal.end_s is not None and intra.end_s is not None and abs(intra.end_s - normal.end_s) <= 2.0
    assert min(later[0] - earlier[0] for earlier, later in itertools.pairwise(intra.key_rows)) >= 2.0
    assert len(intra.key_rows) <= 600 / frames.INTRA_ONLY_SPACING_S + 1
    assert frames_read[1][180] <= 1.1 * frames_read[48][180]
    assert frames_read[1][360] <= 600 / frames.INTRA_ONLY_SPACING_S + 1


@pytest.mark.timeout(900)
def test_the_rest_of_an_intra_only_file_is_read_on_the_keyframes_the_320x180_reading_read(
    tmp_path, real_model, monkeypatch
):
    # The thinning keeps one packet in so many counted from the seek. Read again at 640x360 from the answer's end, an
    # all-I encode would keep other frames than the 320x180 reading did, and the text that reading boxed would match
    # none of them; seeking where the tail's pass did, the frames after the end are the same ones.
    clip = _generated_roll(tmp_path / "gop1.mkv", real_model, scene_s=60, gop=1)
    keyframe_times: dict[int, list[float]] = {1: [], 2: []}
    decode_rows = detector.frames.decode_rows

    def recording(path, *, keyframes_only, scale, **kwargs):
        rows = decode_rows(path, keyframes_only=keyframes_only, scale=scale, **kwargs)
        if keyframes_only:
            keyframe_times[scale].extend(round(row[0], 3) for row in rows)
        return rows

    monkeypatch.setattr(detector.frames, "decode_rows", recording)
    result = _find_credits_on_the_cpu(clip, real_model, duration_s=600)
    assert result.end_s is not None  # the 60 s scene follows it, so the rest of the file was read again
    after_the_end = [t for t in keyframe_times[2] if t >= result.end_s]
    assert len(after_the_end) >= 60 / frames.INTRA_ONLY_SPACING_S - 1
    assert set(after_the_end) <= set(keyframe_times[1])


@pytest.mark.timeout(900)
def test_a_vp9_encode_is_read_from_its_keyframes_like_an_h264_one(tmp_path, real_model):
    # VP9's decoder ignores -skip_frame: without its non-key packets dropped before the decoder, the keyframe pass would
    # put all 14400 frames of this tail through text detection (24 a second). With the drop it reads the keyframes
    # the H.264 encode of the same picture has, and answers the same start and end.
    answers = {}
    frames_read: dict[str, dict[int, int]] = {"h264": {}, "vp9": {}}
    for name, encoder, suffix in (("h264", H264, "mkv"), ("vp9", VP9, "webm")):
        clip = _generated_roll(tmp_path / f"{name}.{suffix}", real_model, scene_s=60, gop=48, encoder=encoder)
        answers[name] = _find_credits_on_the_cpu(clip, real_model, duration_s=600, frames_read=frames_read[name])
    h264, vp9 = answers["h264"], answers["vp9"]
    assert h264.start_s is not None and vp9.start_s is not None and abs(vp9.start_s - h264.start_s) <= 2.0
    assert h264.end_s is not None and vp9.end_s is not None and abs(vp9.end_s - h264.end_s) <= 2.0
    assert len(vp9.key_rows) <= 600 / 2 + 5  # a keyframe every 2 s (and one at each cut the encoder chose)
    assert sum(frames_read["vp9"].values()) <= 1.1 * sum(frames_read["h264"].values())


@pytest.mark.timeout(900)
def test_a_roll_too_small_to_box_at_320x180_is_found_at_640x360_on_a_real_decode(tmp_path, real_model):
    # Names 7 px high on the 640x360 picture: 3.5 px at 320x180, which boxes nothing (measured: 0 boxes at 6-7 px, 3 at
    # 640x360), so the 320x180 reading has no answer and the tail is read again at 640x360, which answers on the roll.
    clip = _generated_roll(tmp_path / "movie.mkv", real_model, scene_s=0, gop=48, fontsize=7)
    result = _find_credits_on_the_cpu(clip, real_model, duration_s=540)
    assert result.scale == 2
    assert result.start_s is not None and abs(result.start_s - 420.0) <= 10.0
