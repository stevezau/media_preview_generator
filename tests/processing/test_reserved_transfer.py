"""A video whose frames switch to a "reserved" transfer tag part-way, which FFmpeg's scaler refuses to convert.

The clip is HEVC, 10 fps, 4 s: frames 0-19 are tagged bt709 and 20-39 reserved. Every chain here is the app's own.
No test asserts that the chain without the fix fails: an older FFmpeg may accept the tag.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from media_preview_generator.inspector.frames import video_filter
from media_preview_generator.markers.credits import frames as credit_frames
from media_preview_generator.processing import ffmpeg_runner
from media_preview_generator.processing.filter_chain import build_fps_filter
from tests.helpers.skips import needs_ffmpeg

pytestmark = needs_ffmpeg

CLIP = Path(__file__).parents[1] / "fixtures" / "media" / "reserved_transfer_midway.mkv"
FRAMES_PER_SECOND = 2
EXPECTED_FRAMES = 8
TAG_FIX = "setparams=color_trc=bt709,"


def _preview_vf() -> str:
    settings = SimpleNamespace(
        gpu=None,
        turn=None,
        fps_filter=build_fps_filter(FRAMES_PER_SECOND),
        base_scale="scale=w=320:h=240:force_original_aspect_ratio=decrease",
    )
    return ffmpeg_runner._assemble_vf(settings, False, "sdr")


def _credits_command(path: Path) -> list[str]:
    command, _hw = credit_frames.decode_command(
        "ffmpeg", str(path), start_s=0.0, length_s=None, keyframes_only=False, fps=FRAMES_PER_SECOND,
        gpu=None, gpu_device_path=None,
    )  # fmt: skip
    return command


def _run(command: list[str]) -> bytes:
    done = subprocess.run(command, capture_output=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr.decode(errors="replace")[-2000:]
    return done.stdout


def _decoded(path: Path, vf: str) -> list[str]:
    """One checksum per picture the chain hands to the encoder."""
    out = _run(["ffmpeg", "-v", "error", "-i", str(path), "-an", "-vf", vf, "-f", "framemd5", "-"])
    return [line.rsplit(",", 1)[-1].strip() for line in out.decode().splitlines() if not line.startswith("#")]


def _mjpeg_count(path: Path, vf: str, out_dir: Path) -> int:
    out_dir.mkdir()
    _run(["ffmpeg", "-v", "error", "-i", str(path), "-an", "-vf", vf, "-q:v", "4", str(out_dir / "%03d.jpg")])
    return len(list(out_dir.glob("*.jpg")))


@pytest.mark.parametrize(
    ("vf", "expected"),
    [(_preview_vf(), EXPECTED_FRAMES), (video_filter(320, hdr=False), 4)],  # the inspector takes one frame a second
    ids=["preview", "inspector"],
)
def test_mid_stream_reserved_clip_yields_every_frame(vf: str, expected: int, tmp_path: Path) -> None:
    assert _mjpeg_count(CLIP, vf, tmp_path / "out") == expected


def test_mid_stream_reserved_clip_yields_every_credits_frame() -> None:
    raw = _run(_credits_command(CLIP))

    assert len(raw) == EXPECTED_FRAMES * credit_frames.FRAME_W * credit_frames.FRAME_H * 3 // 2


@pytest.fixture(scope="module", params=["bt709", "arib-std-b67", "smpte2084"], ids=["bt709", "hlg", "pq"])
def tagged_clip(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("tagged") / f"{request.param}.mkv"
    _run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=10:d=1",
         "-vf", f"format=yuv420p,setparams=color_primaries=bt709:color_trc={request.param}:colorspace=bt709",
         "-c:v", "ffv1", str(path)]
    )  # fmt: skip
    return path


def test_the_tag_leaves_the_pixels_identical(tagged_clip: Path) -> None:
    credits = _credits_command(tagged_clip)
    credits_vf = credits[credits.index("-vf") + 1].removesuffix(",showinfo")

    for vf in (_preview_vf(), video_filter(320, hdr=False), credits_vf):
        assert TAG_FIX in vf
        with_tag = _decoded(tagged_clip, vf)
        assert with_tag and with_tag == _decoded(tagged_clip, vf.replace(TAG_FIX, ""))
