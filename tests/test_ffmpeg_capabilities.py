"""The ``tonemap_cuda`` probe that picks NVIDIA's Dolby Vision Profile 5 path."""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.gpu import ffmpeg_capabilities
from media_preview_generator.gpu.ffmpeg_capabilities import (
    _reset_tonemap_cuda_dovi_cache,
    ffmpeg_has_tonemap_cuda_dovi,
)

# Trimmed ``ffmpeg -hide_banner -h filter=tonemap_cuda`` output of jellyfin-ffmpeg 8.
JELLYFIN_HELP = """Filter tonemap_cuda
  GPU accelerated HDR to SDR tonemapping
    Inputs:
       #0: default (video)
    Outputs:
       #0: default (video)
tonemap_cuda AVOptions:
   tonemap           <int>        ..FV....... Tonemap algorithm selection (from 0 to 7) (default none)
     bt2390          7            ..FV.......
   apply_dovi        <boolean>    ..FV....... Apply Dolby Vision metadata if possible (default true)
   peak              <double>     ..FV....... Signal peak override (from 0 to DBL_MAX) (default 0)
"""
# An FFmpeg without the filter still exits 0.
UNKNOWN_FILTER = "Unknown filter 'tonemap_cuda'.\n"
# A tonemap_cuda build without Jellyfin's Dolby Vision option.
NO_DOVI_HELP = "Filter tonemap_cuda\ntonemap_cuda AVOptions:\n   tonemap <int> ..FV.......\n"


@pytest.fixture(autouse=True)
def _fresh_probe():
    _reset_tonemap_cuda_dovi_cache()
    yield
    _reset_tonemap_cuda_dovi_cache()


class TestFFmpegHasTonemapCudaDovi:
    @pytest.mark.parametrize(
        ("returncode", "stdout", "expected"),
        [
            pytest.param(0, JELLYFIN_HELP, True, id="present"),
            pytest.param(0, UNKNOWN_FILTER, False, id="unknown_filter"),
            pytest.param(0, NO_DOVI_HELP, False, id="no_apply_dovi"),
            pytest.param(1, JELLYFIN_HELP, False, id="nonzero_exit"),
            pytest.param(0, None, False, id="no_stdout"),
        ],
    )
    def test_answer_when_ffmpeg_prints(self, returncode: int, stdout: str | None, expected: bool) -> None:
        with (
            patch.object(ffmpeg_capabilities, "ffmpeg_binary", return_value="/usr/lib/jellyfin-ffmpeg/ffmpeg"),
            patch.object(ffmpeg_capabilities.subprocess, "run") as run,
        ):
            run.return_value = MagicMock(returncode=returncode, stdout=stdout)
            assert ffmpeg_has_tonemap_cuda_dovi() is expected

        assert run.call_args.args[0] == ["/usr/lib/jellyfin-ffmpeg/ffmpeg", "-hide_banner", "-h", "filter=tonemap_cuda"]
        assert run.call_args.kwargs["timeout"] == 5

    @pytest.mark.parametrize(
        "error",
        [FileNotFoundError("ffmpeg"), subprocess.TimeoutExpired(["ffmpeg"], 5), OSError("exec format error")],
        ids=["missing", "timeout", "oserror"],
    )
    def test_not_available_when_ffmpeg_cant_run(self, error: Exception) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run", side_effect=error):
            assert ffmpeg_has_tonemap_cuda_dovi() is False

    @pytest.mark.parametrize("stdout", [JELLYFIN_HELP, UNKNOWN_FILTER], ids=["present", "absent"])
    def test_probes_once_when_called_again(self, stdout: str) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run") as run:
            run.return_value = MagicMock(returncode=0, stdout=stdout)
            answers = {ffmpeg_has_tonemap_cuda_dovi() for _ in range(3)}

        assert answers == {stdout is JELLYFIN_HELP}
        assert run.call_count == 1

    def test_failed_probe_is_cached_too(self) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run", side_effect=FileNotFoundError("ffmpeg")) as run:
            assert ffmpeg_has_tonemap_cuda_dovi() is False
            assert ffmpeg_has_tonemap_cuda_dovi() is False
        assert run.call_count == 1

    def test_reset_probes_again(self) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run") as run:
            run.return_value = MagicMock(returncode=0, stdout=UNKNOWN_FILTER)
            assert ffmpeg_has_tonemap_cuda_dovi() is False
            _reset_tonemap_cuda_dovi_cache()
            run.return_value = MagicMock(returncode=0, stdout=JELLYFIN_HELP)
            assert ffmpeg_has_tonemap_cuda_dovi() is True
        assert run.call_count == 2
