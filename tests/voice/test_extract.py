"""The ffmpeg command and PCM conversion that feed the detector."""

from __future__ import annotations

import shutil
import subprocess

import numpy as np
import pytest

from media_preview_generator.voice import extract
from tests.voice.conftest import skip_without_prerequisite

FILTER = "aresample=async=1:ochl='mono':rematrix_maxval=0.000000dB:first_pts=0:min_hard_comp=0.01:osr=8000"


@pytest.mark.parametrize("index", [0, 3])
def test_command_exact(index):
    assert extract.FILTER == FILTER
    assert extract.command("/usr/bin/ffmpeg", "/m/a b.mkv", index) == [
        "/usr/bin/ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-analyzeduration",
        "20000000",
        "-probesize",
        "20000000",
        "-core_only",
        "1",
        "-i",
        "/m/a b.mkv",
        "-filter_complex",
        f"[0:{index}] {FILTER}[0]",
        "-map",
        "[0]",
        "-c:a",
        "pcm_s24le",
        "-f",
        "s24le",
        "pipe:1",
    ]


def test_part_of_a_file_is_sought_before_it_is_opened():
    command = extract.command("ffmpeg", "/m/a.mkv", 1, start_s=1262.5, length_s=30)
    whole = extract.command("ffmpeg", "/m/a.mkv", 1)
    at = command.index("-i")
    assert command[at - 4 : at] == ["-ss", "1262.500", "-t", "30.000"]
    assert command[: at - 4] + command[at:] == whole


@pytest.mark.parametrize("index", [-1, True, False, 1.0, "1", None])
def test_rejects_negative_or_bool_index(index):
    with pytest.raises(ValueError):
        extract.command("ffmpeg", "/m/a.mkv", index)


def test_s24le_conversion_values():
    raw = bytes([0, 0, 0]) + bytes([0xFF, 0xFF, 0x7F]) + bytes([0x00, 0x00, 0x80]) + bytes([0xFF, 0xFF, 0xFF])
    out = extract.s24le_to_float32(raw)
    assert out.dtype == np.float32
    assert out.tolist() == [0.0, (2**23 - 1) / 2**23, -1.0, -1 / 2**23]


def test_s24le_rejects_partial_sample():
    with pytest.raises(ValueError):
        extract.s24le_to_float32(b"\x00\x00")


@pytest.mark.integration
def test_s24_pipe_matches_flac_round_trip(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        skip_without_prerequisite("ffmpeg not installed")
    clip = tmp_path / "clip.mkv"
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3:sample_rate=48000"]
        + ["-af", "pan=5.1|FL=c0|FR=0.5*c0|FC=c0|LFE=0*c0|BL=0.3*c0|BR=c0", "-c:a", "aac", str(clip)],
        check=True,
    )
    piped = subprocess.run(extract.command(ffmpeg, str(clip), 0), check=True, capture_output=True).stdout
    flac = tmp_path / "a.flac"
    subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(clip), "-filter_complex", f"[0:0] {FILTER}[0]", "-map", "[0]"]
        + ["-c:a", "flac", "-sample_fmt", "s32", str(flac)],
        check=True,
    )
    decoded = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(flac), "-f", "f32le", "-c:a", "pcm_f32le", "pipe:1"],
        check=True,
        capture_output=True,
    ).stdout
    expected = np.frombuffer(decoded, dtype="<f4")
    np.testing.assert_array_equal(extract.s24le_to_float32(piped), expected)
