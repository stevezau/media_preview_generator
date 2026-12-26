"""Every ffprobe the generator runs: the one beside the configured FFmpeg, and never waited for without a limit."""

from __future__ import annotations

import json
import subprocess
import time
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.media import ffprobe as ffprobe_mod
from media_preview_generator.processing import generator, keyframes, media_details
from media_preview_generator.processing.keyframes import _probe_video_end_seconds, probe_max_keyframe_gap
from media_preview_generator.processing.media_details import _video_details_from_ffprobe, display_turn, ffprobe_output
from media_preview_generator.subprocesses import bounded_process
from tests.helpers import ffmpeg_runs

TURNED = "\n00000000:            0      -65536           0\n00000001:        65536           0           0\n" + (
    "00000002:            0           0  1073741824\n"
)
ANSWER = {
    "streams": [{"duration": "20.0", "side_data_list": [{"displaymatrix": TURNED}]}],
    "packets": [{"pts_time": "12.5"}],
    "format": {"start_time": "0.0", "duration": "20.0"},
}


@pytest.fixture
def ffmpeg_with_its_own_ffprobe(tmp_path):
    """The path of an FFmpeg whose folder has an ffprobe that prints ``answer``, whatever the file."""

    def install(answer: str = json.dumps(ANSWER), *, exit_code: int = 0) -> str:
        (tmp_path / "answer").write_text(answer)
        ffprobe = tmp_path / "ffprobe"
        ffprobe.write_text(f"#!/bin/sh\ncat '{tmp_path}/answer'\nexit {exit_code}\n")
        ffprobe.chmod(0o755)
        return str(tmp_path / "ffmpeg")

    return install


class StuckProcess:
    """An ffprobe in an uninterruptible read: killing it does nothing until the read returns."""

    def __init__(self) -> None:
        self.killed = False

    def communicate(self, timeout: float | None = None):
        if timeout is None:
            return "", ""  # the reaper's own wait: the read has returned by now
        raise subprocess.TimeoutExpired("ffprobe", timeout)

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None):
        raise AssertionError("waited for a process that can't die")


@pytest.mark.parametrize(
    ("ask", "expected"),
    [
        (lambda ffmpeg: display_turn("/m/v.mkv", ffmpeg_path=ffmpeg), "transpose=cclock"),
        (lambda ffmpeg: _video_details_from_ffprobe("/m/v.mkv", ffmpeg_path=ffmpeg), {"Duration": "20000"}),
        (lambda ffmpeg: _probe_video_end_seconds("/m/v.mkv", 20.0, ffmpeg_path=ffmpeg), 12.5),
    ],
    ids=["display-turn", "video-details", "video-end"],
)
def test_asks_the_ffprobe_beside_the_configured_ffmpeg(ffmpeg_with_its_own_ffprobe, ask, expected):
    assert ask(ffmpeg_with_its_own_ffprobe()) == expected


def test_the_keyframe_probe_asks_it_too(ffmpeg_with_its_own_ffprobe):
    ffmpeg = ffmpeg_with_its_own_ffprobe("0.0,0.0,K_\n4.0,4.0,K_\n")

    assert probe_max_keyframe_gap("/m/v.mkv", ffmpeg_path=ffmpeg) == 4.0


def test_an_ffprobe_that_failed_gives_no_answer(ffmpeg_with_its_own_ffprobe):
    ffmpeg = ffmpeg_with_its_own_ffprobe("half an answer", exit_code=1)

    assert ffprobe_output([], "/m/v.mkv", ffmpeg_path=ffmpeg, timeout_s=5, what_for="test") is None


def test_a_missing_ffprobe_gives_no_answer():
    with patch.object(media_details, "ffprobe_path_for", return_value="/nowhere/ffprobe"):
        assert ffprobe_output([], "/m/v.mkv", ffmpeg_path=None, timeout_s=5, what_for="test") is None


def test_text_that_isnt_utf8_is_still_read(tmp_path):
    ffprobe = tmp_path / "ffprobe"
    ffprobe.write_text("#!/bin/sh\nprintf 'caf\\351'\n")
    ffprobe.chmod(0o755)

    assert ffprobe_output([], "v", ffmpeg_path=str(tmp_path / "ffmpeg"), timeout_s=5, what_for="test") == "caf�"


def test_one_stuck_on_a_stalled_mount_doesnt_hold_the_worker(monkeypatch):
    stuck = StuckProcess()
    monkeypatch.setattr(bounded_process, "KILL_WAIT_S", 0.01)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: stuck)
    started = time.monotonic()

    assert ffprobe_output([], "/m/v.mkv", ffmpeg_path=None, timeout_s=0.01, what_for="test") is None

    assert stuck.killed
    assert time.monotonic() - started < 5


def test_other_stuck_ones_dont_stop_a_healthy_files_probe(ffmpeg_with_its_own_ffprobe, monkeypatch):
    """Refused, as Intro & Credits' own probes are, a phone's portrait video would get thumbnails on their side."""
    monkeypatch.setattr(bounded_process, "_stuck", {ffprobe_mod.FFPROBE_REAPER: ffprobe_mod.MAX_STUCK_PROCESSES})

    assert display_turn("/m/v.mkv", ffmpeg_path=ffmpeg_with_its_own_ffprobe()) == "transpose=cclock"


def test_a_preview_passes_its_ffmpeg_to_every_probe(mock_config, tmp_path):
    """A clip whose frames stop early, so the end-of-file probe runs too."""
    out = tmp_path / "frames"
    out.mkdir()
    mock_config.thumbnail_interval = ffmpeg_runs.INTERVAL_S
    mock_config.ffmpeg_path = "/opt/its-own/ffmpeg"
    track = MagicMock(hdr_format=None, transfer_characteristics=None, duration=ffmpeg_runs.DURATION_S * 1000)
    attempts = [(0, ffmpeg_runs.EXPECTED // 2)] * 2
    with (
        patch.object(generator, "read_media_info", return_value=MagicMock(video_tracks=[track])) as details,
        patch.object(generator, "display_turn", return_value=None) as turn,
        patch.object(generator, "probe_max_keyframe_gap", return_value=None) as gap,
        patch.object(keyframes, "_probe_video_end_seconds", return_value=None) as end,
        patch(
            "media_preview_generator.processing.ffmpeg_runner.create_ffmpeg_runner",
            ffmpeg_runs._ffmpeg_script(attempts, str(out), []),
        ),
    ):
        generator.generate_images("/m/v.mkv", str(out), "NVIDIA", "cuda:0", mock_config)

    assert [spy.call_args.kwargs.get("ffmpeg_path") for spy in (details, turn, gap, end)] == ["/opt/its-own/ffmpeg"] * 4
