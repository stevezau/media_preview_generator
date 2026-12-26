"""The runner never leaves FFmpeg running, and a launch that fails surfaces its own error."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from media_preview_generator.processing.chapters import ChapterFrameArgs
from media_preview_generator.processing.ffmpeg_runner import ACTIVE_TIMEOUT_LINE, create_ffmpeg_runner
from tests.helpers.ffmpeg_runs import _fake_ffmpeg, _runner_kwargs

RUNNER = "media_preview_generator.processing.ffmpeg_runner"


class TestFfmpegRunnerCleanup:
    def test_raising_callback_kills_ffmpeg(self, tmp_path):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.pid = 4242

        def boom(*_a, **_kw):
            raise RuntimeError("callback failed")

        with (
            patch("subprocess.Popen", return_value=proc),
            # Asked once per process through the same Popen: the first test of a worker would meet the fake here.
            patch("media_preview_generator.utils._setpriv_checked", return_value=None),
        ):
            runner = create_ffmpeg_runner(**{**_runner_kwargs(tmp_path), "progress_callback": boom})
            with pytest.raises(RuntimeError, match="callback failed"):
                runner(use_skip=False, init_vulkan=False)

        proc.kill.assert_called_once()

    def test_popen_failure_surfaces_the_real_error(self, tmp_path):
        with patch("subprocess.Popen", side_effect=FileNotFoundError("no ffmpeg")):
            runner = create_ffmpeg_runner(**_runner_kwargs(tmp_path))
            with pytest.raises(FileNotFoundError):
                runner(use_skip=False, init_vulkan=False)


def _run_frame_grab(tmp_path, stderr_lines, **options):
    """One chapter frame grab against a fake FFmpeg: its result, the job-log lines and the failure logs saved."""
    logged: list[str] = []
    sink = logger.add(lambda m: logged.append(str(m)), level="INFO", format="{level}|{message}")
    frame = ChapterFrameArgs(1500, str(tmp_path / "frame.jpg"))
    try:
        with (
            patch(f"{RUNNER}.subprocess.Popen", side_effect=_fake_ffmpeg(stderr_lines, [])),
            patch(f"{RUNNER}.dies_with_caller", side_effect=lambda args: (args, None)),
            patch(f"{RUNNER}.save_ffmpeg_failure_log") as save,
        ):
            runner = create_ffmpeg_runner(**{**_runner_kwargs(tmp_path), "frame_args": frame, **options})
            result = runner(use_skip=False)
    finally:
        logger.remove(sink)
    return result, logged, save


def test_a_seek_past_the_last_frame_is_left_to_the_chapter_step(tmp_path):
    (rc, *_), logged, save = _run_frame_grab(tmp_path, ["Error: No filtered frames for output"])

    assert any("No video frame at 1.500s" in line and f"exit code {rc}" in line for line in logged), logged
    assert not any(line.startswith("ERROR|") for line in logged)
    save.assert_not_called()


def test_a_run_stopped_at_its_time_limit_keeps_its_log_when_asked(tmp_path):
    (rc, _, _, lines), _logged, save = _run_frame_grab(
        tmp_path, ["a line"], active_timeout_s=0, save_stopped_run_log=True
    )

    assert rc == -9
    assert ACTIVE_TIMEOUT_LINE in lines
    save.assert_called_once_with("/fake/source.mkv", None, lines)
