"""``thumbnail_quality`` is handed verbatim to FFmpeg's ``-q:v`` (issue #286)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from media_preview_generator.processing.ffmpeg_runner import create_ffmpeg_runner


def test_setting_reaches_ffmpeg_as_qscale(tmp_path) -> None:
    """``thumbnail_quality`` reaches FFmpeg as ``-q:v``, a qscale where lower is better.

    Asserted at the ``subprocess.Popen`` boundary rather than by grepping
    ``ffmpeg_runner.py``: a source-text match would break on a ``ruff
    format`` reflow and would still pass if a later ``args +=`` overrode
    ``-q:v``. If this fails the mapping changed and every string above
    the user-facing wording of the scale needs re-deriving.
    """
    config = SimpleNamespace(
        ffmpeg_path="/usr/bin/ffmpeg",
        plex_bif_frame_interval=10,
        thumbnail_quality=7,
        log_level="INFO",
        ffmpeg_threads=1,
    )
    captured: list[list[str]] = []

    def popen_side_effect(cmd, *_args, **_kwargs):
        captured.append(cmd)
        proc = MagicMock()
        proc.poll.side_effect = [0, 0, 0, 0]
        proc.returncode = 0
        proc.pid = 4242
        return proc

    with patch("subprocess.Popen", side_effect=popen_side_effect):
        runner = create_ffmpeg_runner(
            video_file="/fake/source.mkv",
            output_folder=str(tmp_path),
            gpu=None,
            gpu_device_path=None,
            config=config,
            progress_callback=None,
            ffmpeg_threads_override=None,
            cancel_check=None,
            pause_check=None,
            path_kind="sdr",
            libplacebo_vf=None,
            use_libplacebo=False,
            dv5_software_fallback=False,
            base_scale="scale=w=320:h=240:force_original_aspect_ratio=decrease",
            fps_filter="fps=fps=0.1:round=up:start_time=0",
            hdr10_zscale_chain="",
        )
        runner(use_skip=False, init_vulkan=False)

    assert captured, "subprocess.Popen was never called"
    cmd = captured[0]
    assert "-q:v" in cmd, f"FFmpeg argv carries no -q:v: {cmd}"
    # The last -q:v wins if it were ever set twice; assert on that one.
    last = len(cmd) - 1 - cmd[::-1].index("-q:v")
    assert cmd[last + 1] == "7", f"thumbnail_quality=7 did not reach -q:v: {cmd}"
