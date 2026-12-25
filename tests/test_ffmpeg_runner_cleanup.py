"""The runner never leaves FFmpeg running, and a launch that fails surfaces its own error."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.processing.ffmpeg_runner import create_ffmpeg_runner
from tests.test_ffmpeg_runner_progress_decode import _runner_kwargs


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
