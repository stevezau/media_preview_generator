#!/usr/bin/env python3
"""Time one video's thumbnail extraction in each mode, through the app's own ``generate_images``.

    python scripts/benchmark_extraction.py VIDEO OUT_DIR                       # full, keyframe and seek, CPU
    python scripts/benchmark_extraction.py VIDEO OUT_DIR --mode seek --gpu APPLE
    python scripts/benchmark_extraction.py VIDEO OUT_DIR --gpu NVIDIA --device cuda:0 --interval 10 --repeat 3

Modes: ``full`` decodes every frame, ``keyframe`` decodes keyframes only (``-skip_frame:v nokey``), ``seek`` seeks to
each thumbnail and decodes from the keyframe before it. A forced mode runs alone: no keyframe probe, no rerun after
it. The script also prints the keyframe probe's verdict and the mode the app would pick for the file.

Each mode writes its thumbnails to OUT_DIR/<mode> (emptied of JPEGs first) and prints wall time and thumbnail count.
Runs on any host with the package installed (``pip install -e .``) and ``ffmpeg``/``ffprobe`` on PATH, macOS
included. Copy the video to a local disk first unless the network read is what you want to time.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path
from typing import cast

from loguru import logger

from media_preview_generator.config import Config
from media_preview_generator.processing.generator import (
    ExtractionMode,
    choose_extraction_mode,
    generate_images,
    read_media_info,
)
from media_preview_generator.processing.hdr_detection import track_dynamic_range

MODES = ("full", "keyframe", "seek")


def _config(args: argparse.Namespace, ffmpeg: str) -> Config:
    """A ``Config`` with the settings ``generate_images`` reads; the rest stay empty or at the app's defaults."""
    return Config(
        plex_url="",
        plex_token="",
        plex_timeout=60,
        plex_verify_ssl=True,
        plex_libraries=[],
        plex_config_folder="",
        plex_local_videos_path_mapping="",
        plex_videos_path_mapping="",
        path_mappings=[],
        plex_bif_frame_interval=args.interval,
        thumbnail_quality=args.quality,
        regenerate_thumbnails=True,
        sort_by=None,
        gpu_threads=0,
        cpu_threads=1,
        ffmpeg_threads=args.threads,
        tmp_folder=str(Path(args.out_dir).resolve()),
        tmp_folder_created_by_us=False,
        ffmpeg_path=ffmpeg,
        log_level="INFO",
    )


def _probe_report(video: str, interval: float) -> None:
    """Print the mode the app would run first, from its own ``choose_extraction_mode``."""
    info = read_media_info(video)
    tracks = getattr(info, "video_tracks", None) or []
    dynamic_range = track_dynamic_range(tracks[0]) if tracks else "sdr"
    started = time.perf_counter()
    # Dolby Vision profile 5 never takes the keyframe pass; HDR takes the tone-mapping chain, which never seeks.
    choice = choose_extraction_mode(
        video, info, interval, keyframe_pass=dynamic_range != "dv_profile5", path_kind=dynamic_range
    )
    probe_s = time.perf_counter() - started
    gap = "none" if choice.max_gap is None else f"{choice.max_gap:.2f}s"
    picked = str(choice.mode)
    if choice.mode == "keyframe" and choice.max_gap is None:
        picked += ", watched for repeats (no verdict)"
    if choice.seek_inexact:
        picked += f" (not seek: {choice.seek_inexact})"
    print(f"dynamic range {dynamic_range}")
    print(f"keyframe probe: max gap {gap} in {probe_s:.1f}s (limit {choice.gap_limit:.2f}s) -> the app runs {picked}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("video", help="local video file")
    parser.add_argument("out_dir", help="folder for the thumbnails, one subfolder per mode")
    parser.add_argument("--mode", choices=MODES, action="append", help="mode to run; repeat for several (default all)")
    parser.add_argument("--interval", type=int, default=10, help="seconds between thumbnails (default 10)")
    parser.add_argument("--gpu", default=None, help="GPU type: NVIDIA, INTEL, AMD, APPLE, WINDOWS_GPU (default CPU)")
    parser.add_argument("--device", default=None, help="GPU device path, e.g. cuda:0 or /dev/dri/renderD128")
    parser.add_argument("--threads", type=int, default=2, help="FFmpeg threads on a GPU run (default 2)")
    parser.add_argument("--quality", type=int, default=4, help="JPEG quality, 2-6 (default 4)")
    parser.add_argument("--repeat", type=int, default=1, help="runs per mode (default 1)")
    parser.add_argument("--verbose", action="store_true", help="show the app's log lines (FFmpeg commands at DEBUG)")
    args = parser.parse_args()
    logger.remove()
    logger.add(sys.stderr, level="DEBUG" if args.verbose else "WARNING")

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None or shutil.which("ffprobe") is None:
        print("ffmpeg and ffprobe must be on PATH", file=sys.stderr)
        return 2
    video = str(Path(args.video).resolve())
    if not Path(video).is_file():
        print(f"no such file: {video}", file=sys.stderr)
        return 2

    config = _config(args, ffmpeg)
    _probe_report(video, args.interval)
    failed = False
    for mode in args.mode or MODES:
        out = Path(args.out_dir) / mode
        for run in range(1, args.repeat + 1):
            started = time.perf_counter()
            try:
                success, count, _hw, ffmpeg_s, speed, error = generate_images(
                    video, str(out), args.gpu, args.device, config, extraction_mode=cast(ExtractionMode, mode)
                )
            except ValueError as exc:
                print(f"{mode:8} run {run}: skipped: {exc}")
                break
            wall_s = time.perf_counter() - started
            status = "ok" if success else f"FAILED: {error}"
            print(
                f"{mode:8} run {run}: {wall_s:7.1f}s wall, {ffmpeg_s:7.1f}s in FFmpeg, {count:5d} thumbnails, "
                f"speed {speed}, {status}"
            )
            failed |= not success
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
