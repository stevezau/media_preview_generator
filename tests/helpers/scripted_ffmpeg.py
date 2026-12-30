"""``generate_images`` run against scripted FFmpeg processes."""

import contextlib
import json
import os
import subprocess
from typing import NamedTuple
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from media_preview_generator.gpu import VulkanProbeResult
from media_preview_generator.processing import generator
from media_preview_generator.processing.ffmpeg_exits import (
    CancellationError,
    CodecNotSupportedError,
)
from media_preview_generator.processing.generator import generate_images


@pytest.fixture(autouse=True)
def _safe_keyframe_probe(monkeypatch):
    """Patch the issue-#238 keyframe probe + duplicate-check to safe
    no-op defaults for every test of a file that imports this fixture.

    The probe and the post-extract validator were added in the fix for
    duplicate-thumbnail bugs on files whose keyframe spacing exceeds
    the user's thumbnail interval.  In production they call ffprobe
    and hash JPGs on disk; in these tests neither is realistic — the
    video path is fake and ``subprocess.run`` is a blanket MagicMock.
    Letting the real probe run here would always return ``None``
    (unsafe) and force the no-skip-frame retry path, breaking every
    assertion about the first attempt's command shape.

    The dedicated probe behaviour itself is covered in
    ``test_keyframe_probe.py``.
    """
    from media_preview_generator.processing import generator as _gen

    monkeypatch.setattr(_gen, "probe_max_keyframe_gap", lambda *_a, **_kw: 0.5)
    monkeypatch.setattr(_gen, "has_duplicate_thumbnails", lambda *_a, **_kw: False)


_HARDWARE_VULKAN = VulkanProbeResult(device="Quadro P4000 (NVIDIA)", is_software=False)


class FfmpegRun(NamedTuple):
    """One scripted FFmpeg run."""

    returncode: int | None = 0  # None: it never exits on its own, so only the app can end it
    stderr: str = ""
    frames: int | None = None  # None: one thumbnail when it exits 0, none otherwise
    waits: tuple = ()  # what each proc.wait() does, when a test needs one to time out


class Generated(NamedTuple):
    """What one ``generate_images`` call did."""

    result: object  # its return value, or the CancellationError or CodecNotSupportedError it raised
    commands: list[list[str]]
    popen_kwargs: list[dict]
    processes: list[MagicMock]
    messages: list[str]  # "LEVEL - message", DEBUG and up
    thumbnails: list[str]  # the .jpg names left in the output folder
    tonemap_cuda_probe: MagicMock

    @property
    def vf(self) -> str:
        """The first run's filter chain."""
        return _after(self.commands[0], "-vf")


def _after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


def generate(
    mock_config,
    output_folder: str,
    *,
    gpu: str | None = None,
    device: str | None = None,
    video: str = "/test/video.mkv",
    hdr_format: str | None = None,
    transfer: str | None = None,
    duration_ms: int = 5_000,  # one thumbnail's worth, so a fast pass that makes one isn't short
    runs: tuple[FfmpegRun, ...] = (FfmpegRun(),),
    matrix: tuple[int, ...] | None = None,
    turn_probes: list | None = None,
    vulkan: VulkanProbeResult = _HARDWARE_VULKAN,
    tonemap_cuda: bool = False,
    tonemap_videotoolbox: bool = False,
    patches: dict[str, object] | None = None,
    progress_callback=None,
    cancel_check=None,
    cancel_after_runs: int | None = None,
    pause_check=None,
) -> Generated:
    """Run the real ``generate_images`` and FFmpeg runner with a fake ``Popen`` that plays ``runs`` in turn.

    The fake writes each run's thumbnails and stderr where the real FFmpeg would. Runs past the end of ``runs``
    behave as its last one.

    Args:
        matrix: The display matrix ffprobe answers with; ``turn_probes`` collects the commands that asked for it.
        patches: Return values for ``processing.generator`` functions, by name.
        cancel_after_runs: ``cancel_check`` turns True once this many FFmpeg runs have started.
    """
    commands: list[list[str]] = []
    popen_kwargs: list[dict] = []
    processes: list[MagicMock] = []

    def popen(args, **kwargs):
        run = runs[min(len(commands), len(runs) - 1)]
        commands.append(args)
        popen_kwargs.append(kwargs)
        frames = run.frames if run.frames is not None else int(run.returncode == 0)
        for i in range(1, frames + 1):
            with open(os.path.join(output_folder, f"img-{i:06d}.jpg"), "wb") as fh:
                fh.write(b"\xff\xd8\xff")
        kwargs["stderr"].write(run.stderr)
        kwargs["stderr"].flush()
        proc = MagicMock(pid=4242, returncode=-9 if run.returncode is None else run.returncode)
        proc.poll.return_value = run.returncode
        if run.waits:
            proc.wait.side_effect = list(run.waits)
        processes.append(proc)
        return proc

    def probe(cmd, *_args, **_kwargs):
        stdout = ""
        if "stream_side_data=displaymatrix" in cmd:
            stdout = _ffprobe_side_data(matrix)
            if turn_probes is not None:
                turn_probes.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout)

    if cancel_after_runs is not None:

        def cancel_check():
            return len(commands) >= cancel_after_runs

    # MaxCLL taken as the tone mapper's npl made thumbnails dark, so every track here states one.
    track = MagicMock(
        hdr_format=hdr_format,
        frame_rate="23.976",
        transfer_characteristics=transfer,
        duration=duration_ms,
        maximum_content_light_level="1000",
    )
    messages: list[str] = []
    sink = logger.add(messages.append, format="{level} - {message}", level="DEBUG")
    extra = contextlib.ExitStack()
    try:
        with (
            extra,
            patch("media_preview_generator.processing.media_details.MediaInfo") as mediainfo,
            patch("subprocess.Popen", side_effect=popen),
            patch("subprocess.run", side_effect=probe),
            patch("media_preview_generator.gpu.vulkan_probe.get_vulkan_device_info", return_value=vulkan),
            patch("media_preview_generator.gpu.vulkan_probe.get_vulkan_env_overrides", return_value={}),
            patch(
                "media_preview_generator.gpu.ffmpeg_capabilities.ffmpeg_has_tonemap_cuda_dovi",
                return_value=tonemap_cuda,
            ) as cuda_probe,
            patch(
                "media_preview_generator.gpu.ffmpeg_capabilities.ffmpeg_has_tonemap_videotoolbox_dovi",
                return_value=tonemap_videotoolbox,
            ),
        ):
            for name, value in (patches or {}).items():
                extra.enter_context(patch(f"{generator.__name__}.{name}", return_value=value))
            mediainfo.parse.return_value = MagicMock(video_tracks=[track])
            try:
                result = generate_images(
                    video,
                    output_folder,
                    gpu,
                    device,
                    mock_config,
                    progress_callback,
                    cancel_check=cancel_check,
                    pause_check=pause_check,
                )
            except (CancellationError, CodecNotSupportedError) as exc:
                result = exc
    finally:
        logger.remove(sink)
    thumbnails = sorted(name for name in os.listdir(output_folder) if name.endswith(".jpg"))
    return Generated(result, commands, popen_kwargs, processes, messages, thumbnails, cuda_probe)


def _ffprobe_side_data(matrix: tuple[int, ...] | None) -> str:
    """ffprobe's JSON for ``-show_entries stream_side_data=displaymatrix``, as it prints it."""
    if matrix is None:
        return json.dumps({"programs": [], "streams": [{}]})
    rows = "".join(
        f"{row:08x}: {matrix[row * 3]:11d} {matrix[row * 3 + 1]:11d} {matrix[row * 3 + 2]:11d}\n" for row in range(3)
    )
    return json.dumps({"programs": [], "streams": [{"side_data_list": [{"displaymatrix": f"\n{rows}"}]}]})
