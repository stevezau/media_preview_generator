"""The boundary mocks that let ``generate_images`` run its keyframe probe and FFmpeg pass without either program."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock


def make_integration_config(tmp_path):
    """Minimal Config mock matching what generate_images reads."""
    cfg = MagicMock()
    cfg.plex_bif_frame_interval = 2
    cfg.thumbnail_quality = 4
    cfg.tmp_folder = str(tmp_path)
    cfg.ffmpeg_path = "/usr/bin/ffmpeg"
    cfg.ffmpeg_threads = 2
    cfg.tonemap_algorithm = "hable"
    cfg.log_level = "INFO"
    cfg.server_display_name = None
    return cfg


def wire_integration_mocks(
    *,
    mock_run,
    mock_popen,
    mock_mediainfo,
    mock_exists,
    mock_file,
    mock_glob,
    probe_stdout,
    temp_dir,
    duration_ms=None,
    image_count=None,
    mock_detect=None,
):
    """Set up the boundary mocks so generate_images runs end-to-end.

    ``subprocess.Popen`` plays both programs: ffprobe prints ``probe_stdout``, which the real
    ``_probe_max_keyframe_gap`` parses just like in production, and FFmpeg reports a clean rc=0 single-call run.

    ``duration_ms`` decides which probe mode runs: ``None`` leaves MediaInfo
    without a usable duration, so the probe falls back to the whole-file
    scan; a real value long enough to sample puts it in sampled mode
    (discussion #283).
    """
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    mock_info = MagicMock()
    mock_info.video_tracks = [MagicMock(hdr_format=None, duration=duration_ms)]
    mock_mediainfo.parse.return_value = mock_info

    mock_proc = MagicMock()
    # Two None/0 cycles so the validator-retry test gets a fresh poll
    # sequence for its second FFmpeg pass without StopIteration.
    mock_proc.poll.side_effect = [None, 0, None, 0]
    mock_proc.returncode = 0
    ffprobe_proc = MagicMock(returncode=0)
    ffprobe_proc.communicate.return_value = (probe_stdout, "")
    mock_popen.side_effect = lambda args, **_: ffprobe_proc if Path(args[0]).name == "ffprobe" else mock_proc

    mock_exists.return_value = True
    mock_file.return_value.readlines.return_value = []
    if mock_detect is not None:
        mock_detect.return_value = False

    # By default a complete run's worth of thumbnails, so the #445 short-pass check sees a full fast pass: the runtime
    # over the integration config's 2 s interval, or two when the runtime is unknown.
    count = image_count if image_count is not None else (max(2, round(duration_ms / 1000 / 2)) if duration_ms else 2)
    images = [f"{temp_dir}/img-{i:06d}.jpg" for i in range(1, count + 1)]
    renamed = [f"{temp_dir}/{i * 2:010d}.jpg" for i in range(count)]

    def glob_side_effect(pattern):
        if "img*.jpg" in pattern or "img-*.jpg" in pattern:
            return images
        if pattern.endswith("*.jpg"):
            return renamed
        return []

    mock_glob.side_effect = glob_side_effect
