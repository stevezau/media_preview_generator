"""How previews, credits, fingerprints, loudness and voice activity start their program in Docker, the only supported
way to run the app: behind ``setpriv`` (``utils.dies_with_caller``), which starts fine and reports a program it could
not start itself. Each runs the real start with a program that is missing or not executable."""

from __future__ import annotations

import subprocess
import sys

import pytest

from media_preview_generator import utils
from media_preview_generator.loudness import analyze as loudness_analyze
from media_preview_generator.markers.audio import fingerprint
from media_preview_generator.markers.credits import frames
from media_preview_generator.processing import ffmpeg_runner
from media_preview_generator.voice import analyze as voice_analyze

pytestmark = pytest.mark.usefixtures("in_docker")


@pytest.fixture(params=["missing", "not-executable"])
def program(request, tmp_path) -> str:
    path = tmp_path / "ffmpeg"
    if request.param == "not-executable":
        path.write_text("#!/bin/sh\n")
        path.chmod(0o644)
    return str(path)


@pytest.fixture
def started(monkeypatch) -> list[tuple[list[str], object]]:
    """Every program started, as ``(command, preexec_fn)``; the programs still run."""
    if utils.dies_with_parent(["true"]) == ["true"]:  # asked before recording: the check runs a program itself
        pytest.skip("no setpriv with --pdeathsig on this host")
    calls: list[tuple[list[str], object]] = []

    class RecordingPopen(subprocess.Popen):
        def __init__(self, args, *rest, **kwargs):
            calls.append((list(args), kwargs.get("preexec_fn")))
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", RecordingPopen)
    return calls


def _assert_started_behind_setpriv(started, program: str) -> None:
    command, preexec = started[0]
    assert command[1:4] == ["--pdeathsig", "KILL", "--"] and command[0].endswith("setpriv")
    assert program in command[4:]
    assert preexec is None  # a preexec_fn isn't safe beside the app's threads


def test_a_previews_ffmpeg(program, started):
    run = ffmpeg_runner._ManagedFfmpeg(
        "Movie.mkv",
        cancel_check=None,
        pause_check=None,
        stall_limit_s=30,
        stall_advice="",
        active_timeout_s=None,
        stderr_limit_bytes=None,
        line_limit_chars=None,
    )

    run.run([program, "-i", "x"], None, on_start=lambda: None, on_line=lambda _line: None)

    _assert_started_behind_setpriv(started, program)
    assert run.returncode in (126, 127)
    assert any("failed to execute" in line and program in line for line in run.lines)


def test_a_credits_decode(program, started):
    with pytest.raises(frames.FrameDecodeError, match="could not run"):
        frames.run_decode(
            [program, "-i", "x"], hw_active=False, pts_offset_s=0.0, detect_boxes=lambda p: [], name="Movie.mkv"
        )

    _assert_started_behind_setpriv(started, program)


def test_a_fingerprint(program, started):
    with pytest.raises(fingerprint.FingerprintError, match="Couldn't start ffmpeg to fingerprint"):
        fingerprint.compute_fingerprint("/media/Movie.mkv", 600_000, ffmpeg=program)

    _assert_started_behind_setpriv(started, program)


def test_a_loudness_analysis(program, started):
    with pytest.raises(loudness_analyze.LoudnessError, match=r"ffmpeg|exit"):
        loudness_analyze._run_command(
            [program, "-i", "x"], "/media/Movie.mkv", timeout_s=30, description="audio", nice_level=0
        )

    _assert_started_behind_setpriv(started, program)


def test_a_voice_analysis_whose_helper_cannot_be_started(program, started, monkeypatch):
    # The program here is the helper's Python; the helper's own report of a missing FFmpeg is
    # tests/voice/test_helper_exit_codes.py.
    monkeypatch.setattr(sys, "executable", program)

    with pytest.raises(voice_analyze.VoiceError, match="failed to execute"):
        voice_analyze.run("ffmpeg", "/media/Movie.mkv", 0, 60, nice_level=0)

    _assert_started_behind_setpriv(started, program)
