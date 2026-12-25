"""The ``tonemap_cuda`` probe that picks NVIDIA's Dolby Vision Profile 5 path, the helpers built on it, and the
``tonemap_videotoolbox`` probe Apple's Profile 5 path needs."""

from __future__ import annotations

import subprocess
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from media_preview_generator.gpu import ffmpeg_capabilities
from media_preview_generator.gpu.ffmpeg_capabilities import (
    _reset_tonemap_cuda_dovi_cache,
    dv5_uses_cuda,
    ffmpeg_has_tonemap_cuda_dovi,
    ffmpeg_has_tonemap_videotoolbox_dovi,
    log_nvidia_dv5_path,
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


@pytest.fixture
def logs():
    messages: list[tuple[str, str]] = []
    sink = logger.add(lambda m: messages.append((m.record["level"].name, m.record["message"])), level="DEBUG")
    yield messages
    logger.remove(sink)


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
        assert run.call_args.kwargs["timeout"] == 30

    @pytest.mark.parametrize(
        "error",
        [FileNotFoundError("ffmpeg"), subprocess.TimeoutExpired(["ffmpeg"], 5), OSError("exec format error")],
        ids=["missing", "timeout", "oserror"],
    )
    def test_not_available_and_warned_when_ffmpeg_cant_run(self, error: Exception, logs) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run", side_effect=error):
            assert ffmpeg_has_tonemap_cuda_dovi() is False

        warnings = [m for level, m in logs if level == "WARNING"]
        assert len(warnings) == 1
        assert warnings[0].startswith("Couldn't check whether FFmpeg has CUDA tone mapping for Dolby Vision")

    def test_not_available_and_warned_when_ffmpeg_exits_nonzero(self, logs) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run") as run:
            run.return_value = MagicMock(returncode=1, stdout=JELLYFIN_HELP)
            assert ffmpeg_has_tonemap_cuda_dovi() is False

        assert any(level == "WARNING" and "exited with code 1" in m for level, m in logs)

    @pytest.mark.parametrize("stdout", [JELLYFIN_HELP, UNKNOWN_FILTER], ids=["present", "absent"])
    def test_probes_once_when_called_again(self, stdout: str) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run") as run:
            run.return_value = MagicMock(returncode=0, stdout=stdout)
            answers = {ffmpeg_has_tonemap_cuda_dovi() for _ in range(3)}

        assert answers == {stdout is JELLYFIN_HELP}
        assert run.call_count == 1

    @pytest.mark.parametrize(
        "failure",
        [
            {"side_effect": FileNotFoundError("ffmpeg")},
            {"side_effect": subprocess.TimeoutExpired(["ffmpeg"], 5)},
            {"return_value": MagicMock(returncode=1, stdout="")},
        ],
        ids=["missing", "timeout", "nonzero_exit"],
    )
    def test_failed_probe_is_not_cached_and_a_later_answer_is(self, failure: dict) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run", **failure) as run:
            assert ffmpeg_has_tonemap_cuda_dovi() is False
            assert ffmpeg_has_tonemap_cuda_dovi() is False
            assert run.call_count == 2
            run.side_effect = None
            run.return_value = MagicMock(returncode=0, stdout=JELLYFIN_HELP)
            assert ffmpeg_has_tonemap_cuda_dovi() is True
            assert ffmpeg_has_tonemap_cuda_dovi() is True
        assert run.call_count == 3


# Trimmed ``ffmpeg -hide_banner -h filter=tonemap_videotoolbox`` output of jellyfin-ffmpeg 8 for macOS.
VIDEOTOOLBOX_HELP = """Filter tonemap_videotoolbox
  Tonemap and convert colors using VideoToolbox
tonemap_videotoolbox AVOptions:
   tonemap           <int>        ..FV....... Tonemap algorithm selection (from 0 to 7) (default none)
   apply_dovi        <boolean>    ..FV....... Apply Dolby Vision metadata if possible (default true)
"""


class TestFFmpegHasTonemapVideotoolboxDovi:
    @pytest.mark.parametrize(
        ("stdout", "expected"),
        [
            pytest.param(VIDEOTOOLBOX_HELP, True, id="present"),
            pytest.param("Unknown filter 'tonemap_videotoolbox'.\n", False, id="unknown_filter"),
        ],
    )
    def test_asks_ffmpeg_about_the_videotoolbox_filter(self, stdout: str, expected: bool) -> None:
        with (
            patch.object(ffmpeg_capabilities, "ffmpeg_binary", return_value="/opt/ffmpeg/ffmpeg"),
            patch.object(ffmpeg_capabilities.subprocess, "run") as run,
        ):
            run.return_value = MagicMock(returncode=0, stdout=stdout)
            assert ffmpeg_has_tonemap_videotoolbox_dovi() is expected
            assert ffmpeg_has_tonemap_videotoolbox_dovi() is expected

        assert run.call_count == 1
        assert run.call_args.args[0] == ["/opt/ffmpeg/ffmpeg", "-hide_banner", "-h", "filter=tonemap_videotoolbox"]

    def test_failed_probe_warns_and_is_asked_again(self, logs) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run", side_effect=FileNotFoundError("ffmpeg")) as run:
            assert ffmpeg_has_tonemap_videotoolbox_dovi() is False
            run.side_effect = None
            run.return_value = MagicMock(returncode=0, stdout=VIDEOTOOLBOX_HELP)
            assert ffmpeg_has_tonemap_videotoolbox_dovi() is True

        warnings = [m for level, m in logs if level == "WARNING"]
        assert warnings == [
            "Couldn't check whether FFmpeg has VideoToolbox tone mapping for Dolby Vision (ffmpeg). Dolby Vision "
            "Profile 5 files fail on this Mac until FFmpeg answers."
        ]

    def test_cached_apart_from_the_cuda_answer(self) -> None:
        def help_text(argv: list[str], **_: object) -> MagicMock:
            return MagicMock(returncode=0, stdout=VIDEOTOOLBOX_HELP if argv[-1].endswith("videotoolbox") else "")

        with patch.object(ffmpeg_capabilities.subprocess, "run", side_effect=help_text) as run:
            assert ffmpeg_has_tonemap_videotoolbox_dovi() is True
            assert ffmpeg_has_tonemap_cuda_dovi() is False
            assert ffmpeg_has_tonemap_videotoolbox_dovi() is True
        assert run.call_count == 2


@pytest.mark.parametrize(
    ("probe", "help_text"),
    [
        pytest.param(ffmpeg_has_tonemap_cuda_dovi, JELLYFIN_HELP, id="cuda"),
        pytest.param(ffmpeg_has_tonemap_videotoolbox_dovi, VIDEOTOOLBOX_HELP, id="videotoolbox"),
    ],
)
def test_callers_arriving_together_wait_for_one_probe(probe, help_text: str) -> None:
    callers = 8
    together = threading.Barrier(callers)
    answers: list[bool] = []

    def slow_ffmpeg(*_args: object, **_kwargs: object) -> MagicMock:
        time.sleep(0.05)
        return MagicMock(returncode=0, stdout=help_text)

    def ask() -> None:
        together.wait(5)
        answers.append(probe())

    with patch.object(ffmpeg_capabilities.subprocess, "run", side_effect=slow_ffmpeg) as run:
        threads = [threading.Thread(target=ask) for _ in range(callers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)

    assert run.call_count == 1
    assert answers == [True] * callers


class TestDv5UsesCuda:
    @pytest.mark.parametrize(
        ("gpu_type", "has_filter", "expected"),
        [
            ("NVIDIA", True, True),
            ("NVIDIA", False, False),
            ("INTEL", True, False),
            ("AMD", True, False),
            (None, True, False),
        ],
        ids=["nvidia_with", "nvidia_without", "intel", "amd", "cpu"],
    )
    def test_only_nvidia_with_the_filter(self, gpu_type, has_filter, expected) -> None:
        with patch.object(ffmpeg_capabilities, "ffmpeg_has_tonemap_cuda_dovi", return_value=has_filter) as probe:
            assert dv5_uses_cuda(gpu_type) is expected
        assert probe.called is (gpu_type == "NVIDIA")


class TestLogNvidiaDv5Path:
    NVIDIA = {"type": "NVIDIA", "device": "cuda:0"}
    INTEL = {"type": "INTEL", "device": "/dev/dri/renderD128"}

    def _info(self, logs) -> list[str]:
        return [m for level, m in logs if level == "INFO" and m.startswith("Dolby Vision Profile 5 on NVIDIA")]

    @pytest.mark.parametrize(
        ("stdout", "says"),
        [(JELLYFIN_HELP, "tone-mapped with CUDA"), (UNKNOWN_FILTER, "tone-mapped with libplacebo on Vulkan")],
        ids=["cuda", "libplacebo"],
    )
    def test_logs_the_path_once_when_an_nvidia_gpu_exists(self, stdout, says, logs) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run", return_value=MagicMock(returncode=0, stdout=stdout)):
            log_nvidia_dv5_path([self.INTEL, self.NVIDIA])
            log_nvidia_dv5_path([self.NVIDIA])

        info = self._info(logs)
        assert len(info) == 1
        assert says in info[0]

    def test_says_nothing_and_probes_nothing_without_nvidia(self, logs) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run") as run:
            log_nvidia_dv5_path([self.INTEL])
        run.assert_not_called()
        assert self._info(logs) == []

    def test_logs_again_after_a_probe_that_couldnt_answer(self, logs) -> None:
        with patch.object(ffmpeg_capabilities.subprocess, "run", side_effect=FileNotFoundError("ffmpeg")) as run:
            log_nvidia_dv5_path([self.NVIDIA])
            run.side_effect = None
            run.return_value = MagicMock(returncode=0, stdout=JELLYFIN_HELP)
            log_nvidia_dv5_path([self.NVIDIA])
            log_nvidia_dv5_path([self.NVIDIA])

        info = self._info(logs)
        assert len(info) == 2
        assert "tone-mapped with CUDA" in info[1]


class TestAskingFfmpegItsVersion:
    @pytest.mark.parametrize(
        ("line", "version"),
        [
            ("ffmpeg version 7.1.1-1ubuntu1.2 Copyright (c)", (7, 1, 1)),
            ("ffmpeg version 8.1.2-Jellyfin Copyright (c)", (8, 1, 2)),
            ("ffmpeg version 8.0 Copyright (c)", (8, 0, 0)),
            ("ffmpeg version 8 Copyright (c)", (8, 0, 0)),
            ("ffmpeg version n7.1-184-gdeadbee Copyright (c)", (7, 1, 0)),
            ("ffmpeg version N-109542-gdeadbee Copyright (c)", None),
            ("ffmpeg version 2025-10-12-git-deadbee Copyright (c)", None),
        ],
    )
    def test_reads_the_version_without_warning(self, monkeypatch, loguru_caplog, line, version):
        monkeypatch.setattr(
            ffmpeg_capabilities.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, line + "\n", "")
        )

        assert ffmpeg_capabilities._get_ffmpeg_version() == version
        assert ffmpeg_capabilities._check_ffmpeg_version() is True
        assert not [r for r in loguru_caplog.records if r.levelname == "WARNING"]

    @pytest.mark.parametrize(
        "answer",
        [subprocess.TimeoutExpired("ffmpeg", 30), OSError("no such file"), subprocess.CompletedProcess([], 1, "", "x")],
        ids=["timeout", "cannot_start", "exit_code"],
    )
    def test_warns_once_when_ffmpeg_cannot_be_asked(self, monkeypatch, loguru_caplog, answer):
        def run(*_, timeout, **__):
            assert timeout == 30
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(ffmpeg_capabilities.subprocess, "run", run)

        assert ffmpeg_capabilities._check_ffmpeg_version() is True
        (warning,) = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
        assert warning.startswith("Couldn't ask FFmpeg for its version")
