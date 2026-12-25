"""The runner reads FFmpeg's stderr file as it grows, and bytes that aren't UTF-8 must not fail the file."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from media_preview_generator.processing.ffmpeg_runner import create_ffmpeg_runner


def _runner_kwargs(tmp_path):
    """Minimal kwargs to instantiate the runner — only the bits the SUT touches."""
    config = SimpleNamespace(
        ffmpeg_path="/usr/bin/ffmpeg",
        plex_bif_frame_interval=10,
        thumbnail_quality=4,
        log_level="INFO",
        ffmpeg_threads=1,
    )
    return dict(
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


def _run_with_stderr(tmp_path, written_per_poll: list[bytes]) -> tuple[int, list[str], int]:
    """Run the runner over an FFmpeg that writes one chunk before each poll, then exits 0.

    Returns:
        The exit code, the stderr lines, and how many times the stderr file was opened for reading.
    """
    stderr_path: list[str] = []
    opened_for_reading: list[str] = []
    real_open = open

    def open_spy(path, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "r")
        if isinstance(path, str) and os.path.basename(path).startswith("ffmpeg_output_"):
            (stderr_path if mode == "w" else opened_for_reading).append(path)
        return real_open(path, *args, **kwargs)

    def popen(*_a, **_kw):
        proc = MagicMock(pid=12345, returncode=0)
        pending = iter(written_per_poll)

        def poll():
            chunk = next(pending, None)
            if chunk is None:
                return 0
            with real_open(stderr_path[0], "ab") as fh:
                fh.write(chunk)
            return None

        proc.poll.side_effect = poll
        return proc

    with patch("builtins.open", side_effect=open_spy), patch("subprocess.Popen", side_effect=popen):
        runner = create_ffmpeg_runner(**_runner_kwargs(tmp_path))
        rc, _seconds, _speed, stderr_lines = runner(use_skip=False, init_vulkan=False)
    return rc, stderr_lines, len(opened_for_reading)


def test_runner_survives_non_utf8_progress_bytes(tmp_path):
    """Latin-1 paths or stream tags put bytes like 0xc5 in FFmpeg's stderr."""
    rc, stderr_lines, _opened = _run_with_stderr(tmp_path, [b"x" * 1989 + b"\xc5\n"])

    assert rc == 0
    assert any("x" * 1000 in line for line in stderr_lines)


def test_stderr_is_read_on_from_where_the_last_read_stopped(tmp_path):
    """Each poll reads only what FFmpeg added since the last one, from one open file.

    The file can reach tens of MB. A line FFmpeg had only half written at one poll is parsed once, whole, when the
    rest arrives.
    """
    rc, stderr_lines, opened = _run_with_stderr(
        tmp_path, [b"first line\nhalf of a ", b"second line\n", b"third line\n"]
    )

    assert rc == 0
    assert stderr_lines == ["first line", "half of a second line", "third line"]
    assert opened == 1, f"stderr file opened for reading {opened} times"


def test_a_line_ffmpeg_never_finished_is_still_returned(tmp_path):
    # Killed before the newline.
    _rc, stderr_lines, _opened = _run_with_stderr(tmp_path, [b"complete line\nConversion failed"])

    assert stderr_lines == ["complete line", "Conversion failed"]
