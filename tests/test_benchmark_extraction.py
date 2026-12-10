"""The extraction benchmark: the app's own ``Config`` for ``generate_images``, and the app's own mode choice."""

from __future__ import annotations

import argparse
import dataclasses
import runpy
from pathlib import Path
from unittest.mock import MagicMock

from media_preview_generator.config import Config
from media_preview_generator.processing.generator import ModeChoice
from scripts.benchmark_extraction import _config


def test_config_is_a_real_config_with_the_given_settings(tmp_path) -> None:
    args = argparse.Namespace(interval=5, quality=3, out_dir=str(tmp_path), threads=4)
    config = _config(args, "/usr/bin/ffmpeg")
    assert isinstance(config, Config)
    assert dataclasses.is_dataclass(config)
    assert config.thumbnail_interval == 5
    assert config.thumbnail_quality == 3
    assert config.ffmpeg_threads == 4
    assert config.ffmpeg_path == "/usr/bin/ffmpeg"
    assert config.tmp_folder == str(tmp_path.resolve())
    # Every other setting keeps the app's default.
    assert config.tonemap_algorithm == Config.__dataclass_fields__["tonemap_algorithm"].default
    assert config.server_display_name is None


def test_the_benchmark_script_prints_the_apps_choice(capsys) -> None:
    script = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_extraction.py"
    module = runpy.run_path(str(script))
    choose = MagicMock(return_value=ModeChoice("full", 13.0, 10.64, "its frame rate varies"))
    info = MagicMock()
    info.video_tracks = [MagicMock(hdr_format=None, transfer_characteristics="BT.709", duration=600_000)]
    module["_probe_report"].__globals__["choose_extraction_mode"] = choose
    module["_probe_report"].__globals__["read_media_info"] = lambda video: info

    module["_probe_report"]("/m/f.mkv", 10)

    assert choose.call_args.kwargs == {"keyframe_pass": True, "path_kind": "sdr"}
    out = capsys.readouterr().out
    assert "the app runs full (not seek: its frame rate varies)" in out
