"""Runs ``generate_images`` end to end with only FFmpeg, ffprobe and the filesystem faked."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

from media_preview_generator.processing.generator import generate_images

GENERATOR = "media_preview_generator.processing.generator"


def make_integration_config(tmp_path):
    """Minimal Config mock matching what generate_images reads."""
    cfg = MagicMock()
    cfg.thumbnail_interval = 2
    cfg.thumbnail_quality = 4
    cfg.tmp_folder = str(tmp_path)
    cfg.ffmpeg_path = "/usr/bin/ffmpeg"
    cfg.ffmpeg_threads = 2
    cfg.tonemap_algorithm = "hable"
    cfg.log_level = "INFO"
    cfg.server_display_name = None
    return cfg


def _wire_integration_mocks(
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


@dataclass
class FakeRun:
    ffmpeg_argvs: list[list[str]]
    ffprobe_argvs: list[list[str]]
    has_duplicates: MagicMock


def run_with_fake_ffmpeg(
    tmp_path: Path,
    *,
    probe_stdout: str,
    video_path: str = "/test/film.mkv",
    interval: int = 2,
    has_duplicates: bool = False,
    duration_ms: int | None = None,
    image_count: int | None = None,
    video_format: str | None = None,
    container: str | None = None,
    frame_rate: str | None = "23.976",
    frame_rate_mode: str | None = "CFR",
    slow_path_callback: Callable[[], None] | None = None,
) -> FakeRun:
    """Run ``generate_images`` with only the subprocess and filesystem boundary faked.

    ``video_format``, ``container``, ``frame_rate`` and ``frame_rate_mode`` are what MediaInfo reports; the rest is as
    for :func:`_wire_integration_mocks`.
    """
    with (
        patch("media_preview_generator.processing.media_details.MediaInfo") as mock_mediainfo,
        patch("subprocess.Popen") as mock_popen,
        patch("subprocess.run") as mock_run,
        patch(f"{GENERATOR}.os.rename"),
        patch(f"{GENERATOR}.os.remove"),
        patch("os.path.exists") as mock_exists,
        patch("builtins.open", new_callable=mock_open) as mock_file,
        patch("time.sleep"),
        patch(f"{GENERATOR}.glob.glob") as mock_glob,
        patch(
            "media_preview_generator.processing.generator.has_duplicate_thumbnails", return_value=has_duplicates
        ) as mock_has_dupes,
    ):
        cfg = make_integration_config(tmp_path)
        cfg.thumbnail_interval = interval
        _wire_integration_mocks(
            mock_run=mock_run,
            mock_popen=mock_popen,
            mock_mediainfo=mock_mediainfo,
            mock_exists=mock_exists,
            mock_file=mock_file,
            mock_glob=mock_glob,
            probe_stdout=probe_stdout,
            temp_dir=str(tmp_path),
            duration_ms=duration_ms,
            image_count=image_count,
        )
        info = mock_mediainfo.parse.return_value
        info.video_tracks[0].frame_rate, info.video_tracks[0].frame_rate_mode = frame_rate, frame_rate_mode
        if video_format is not None:
            info.video_tracks[0].format, info.video_tracks[0].codec_id = video_format, None
        if container is not None:
            info.general_tracks = [MagicMock(format=container)]

        generate_images(video_path, str(tmp_path), None, None, cfg, slow_path_callback=slow_path_callback)

    argvs = [c.args[0] for c in mock_popen.call_args_list]
    return FakeRun(
        ffmpeg_argvs=[argv for argv in argvs if Path(argv[0]).name != "ffprobe"],
        ffprobe_argvs=[argv for argv in argvs if Path(argv[0]).name == "ffprobe"],
        has_duplicates=mock_has_dupes,
    )
