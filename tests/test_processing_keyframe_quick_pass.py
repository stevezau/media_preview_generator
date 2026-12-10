"""How ``generate_images`` runs the quick keyframe-only pass when the keyframe probe gives no verdict.

The quick pass (``-skip_frame:v nokey``) runs first and is watched: once its first thumbnails are written they are
checked for repeats, and a duplicate-heavy start stops it for a full decode. The whole-run duplicate check still covers
a pass that finishes.

The FFmpeg runner is replaced by a fake that records each call and writes the thumbnails it was asked for, so these
tests pin the generator's decisions. The runner's own early stop is covered at the bottom.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.processing import ffmpeg_runner
from media_preview_generator.processing.ffmpeg_runner import STOPPED_BY_CHECK_LINE
from media_preview_generator.processing.generator import (
    KEYFRAME_EARLY_CHECK_MIN_S,
    KEYFRAME_EARLY_CHECK_THUMBNAILS,
    _has_duplicate_thumbnails,
    generate_images,
)

GENERATOR = "media_preview_generator.processing.generator"


def _config(tmp_path: Path, interval: int = 10) -> MagicMock:
    cfg = MagicMock()
    cfg.plex_bif_frame_interval = interval
    cfg.thumbnail_quality = 4
    cfg.tmp_folder = str(tmp_path)
    cfg.ffmpeg_path = "/usr/bin/ffmpeg"
    cfg.ffmpeg_threads = 2
    cfg.tonemap_algorithm = "hable"
    cfg.log_level = "INFO"
    cfg.server_display_name = None
    return cfg


def _unique_jpeg(number: int) -> bytes:
    return b"\xff\xd8\xff" + number.to_bytes(4, "big")


class FakeRunner:
    """Stands in for ``create_ffmpeg_runner``'s closure: records each call and writes its thumbnails.

    Each run writes ``frames`` thumbnails. ``keyframe_content`` gives the bytes of thumbnail *n* of a keyframe-only
    run (unique per thumbnail by default). A run given a ``stop_check`` asks it after each thumbnail and, on True,
    stops the way the real runner does; ``stopped_at`` is then the last thumbnail it wrote.
    """

    def __init__(
        self,
        output_folder: Path,
        frames: int,
        keyframe_content: Callable[[int], bytes] | None = None,
    ) -> None:
        self.output_folder = output_folder
        self.frames = frames
        self.keyframe_content = keyframe_content
        self.calls: list[dict] = []
        self.stopped_at: int | None = None

    def factory(self, **kwargs):
        return self.run

    def run(self, use_skip: bool, **kwargs):
        self.calls.append({"use_skip": use_skip, **kwargs})
        content = self.keyframe_content if use_skip and self.keyframe_content else _unique_jpeg
        stop_check = kwargs.get("stop_check")
        for number in range(1, self.frames + 1):
            (self.output_folder / f"img-{number:06d}.jpg").write_bytes(content(number))
            if stop_check is not None and stop_check():
                self.stopped_at = number
                return -15, 1.0, "1x", [STOPPED_BY_CHECK_LINE]
        return 0, 1.0, "1x", []


def _media_info(duration_s: float) -> MagicMock:
    info = MagicMock()
    info.video_tracks = [
        MagicMock(hdr_format=None, transfer_characteristics="BT.709", duration=duration_s * 1000, frame_rate_mode="CFR")
    ]
    info.general_tracks = [MagicMock(format="Matroska")]
    return info


def _generate(
    tmp_path: Path,
    *,
    max_gap: float | None,
    interval: int = 10,
    has_duplicates: bool = False,
    keyframe_content: Callable[[int], bytes] | None = None,
    real_duplicate_check: bool = False,
):
    out = tmp_path / "out"
    duration_s = 600.0
    fake = FakeRunner(out, math.ceil(duration_s / interval), keyframe_content)
    reports: list[int] = []
    dupes = (
        MagicMock(wraps=_has_duplicate_thumbnails) if real_duplicate_check else MagicMock(return_value=has_duplicates)
    )
    with (
        patch(f"{GENERATOR}.read_media_info", return_value=_media_info(duration_s)),
        patch(f"{GENERATOR}.track_dynamic_range", return_value="sdr"),
        patch(f"{GENERATOR}._probe_max_keyframe_gap", return_value=max_gap),
        patch(f"{GENERATOR}._has_duplicate_thumbnails", dupes),
        patch.object(ffmpeg_runner, "create_ffmpeg_runner", side_effect=fake.factory),
    ):
        result = generate_images(
            "/test/film.mkv",
            str(out),
            None,
            None,
            _config(tmp_path, interval),
            slow_path_callback=lambda: reports.append(1),
        )
    return SimpleNamespace(result=result, fake=fake, reports=reports, dupes=dupes, out=out)


@pytest.fixture
def loguru_messages():
    from loguru import logger

    messages: list[tuple[str, str]] = []
    handler_id = logger.add(lambda m: messages.append((m.record["level"].name, m.record["message"])), level="DEBUG")
    yield messages
    logger.remove(handler_id)


class TestProbeWithoutVerdict:
    def test_quick_pass_runs_first_when_the_probe_has_no_verdict(self, tmp_path, loguru_messages):
        run = _generate(tmp_path, max_gap=None)

        assert [c["use_skip"] for c in run.fake.calls] == [True]
        run.dupes.assert_called_once()
        assert run.reports == []
        assert run.result[0] is True and run.result[1] == 60
        infos = [m for level, m in loguru_messages if level == "INFO" and "film.mkv" in m]
        assert any("Couldn't measure" in m and "quick pass" in m for m in infos)
        assert not any("Slow path" in m for _, m in loguru_messages)

    def test_duplicate_check_reruns_with_a_full_decode_and_reports_it(self, tmp_path, loguru_messages):
        run = _generate(tmp_path, max_gap=None, has_duplicates=True)

        assert [c["use_skip"] for c in run.fake.calls] == [True, False]
        assert run.reports == [1], "the file ended up fully decoded, so the job's slow-path count includes it"
        warns = [m for level, m in loguru_messages if level == "WARNING" and "Re-running" in m]
        assert len(warns) == 1
        assert "looked safe" not in warns[0], "no upfront check passed this file, so the warning mustn't claim one did"


class TestEarlyDuplicateCheck:
    """With no probe verdict the quick pass is watched: duplicate-heavy first thumbnails stop it for a full decode."""

    def test_stops_the_quick_pass_when_the_first_thumbnails_repeat(self, tmp_path, loguru_messages):
        # Keyframes every 20 s at a 10 s interval: every thumbnail repeats the one before it once.
        run = _generate(tmp_path, max_gap=None, keyframe_content=lambda n: _unique_jpeg((n + 1) // 2))

        first, second = run.fake.calls
        assert first["use_skip"] is True and first["stop_check"] is not None
        assert second["use_skip"] is False and second.get("stop_check") is None
        assert run.reports == [1]
        run.dupes.assert_not_called()  # the whole-run check is for a quick pass that finished
        assert run.result[0] is True and run.result[1] == 60
        lines = [m for level, m in loguru_messages if "Stopped the quick pass" in m]
        assert len(lines) == 1
        assert f"first {KEYFRAME_EARLY_CHECK_THUMBNAILS} thumbnails" in lines[0]
        assert run.fake.stopped_at == KEYFRAME_EARLY_CHECK_THUMBNAILS + 1, "judged once thumbnail 21 exists"

    @pytest.mark.parametrize(("repeats", "stops"), [(5, False), (6, True)])
    def test_more_than_a_quarter_of_the_first_20_repeating_stops_the_pass(self, tmp_path, repeats, stops):
        """The early tolerance is 25%: 5 repeats in the first 20 thumbnails keep the pass, 6 stop it."""
        repeating = set(range(2, 2 + 2 * repeats, 2))  # thumbnails 2, 4, ... repeat the one before them
        run = _generate(tmp_path, max_gap=None, keyframe_content=lambda n: _unique_jpeg(n - 1 if n in repeating else n))

        assert [c["use_skip"] for c in run.fake.calls] == ([True, False] if stops else [True])
        assert run.reports == ([1] if stops else [])

    def test_a_short_interval_judges_at_least_two_minutes_of_thumbnails(self, tmp_path, loguru_messages):
        """At a 2 s interval 20 thumbnails cover 40 s, all of which an intro can fill: the check waits for 120 s."""
        run = _generate(tmp_path, max_gap=None, interval=2, keyframe_content=lambda n: _unique_jpeg((n + 1) // 2))

        expected = KEYFRAME_EARLY_CHECK_MIN_S // 2
        assert run.fake.stopped_at == expected + 1
        assert [c["use_skip"] for c in run.fake.calls] == [True, False]
        lines = [m for level, m in loguru_messages if "Stopped the quick pass" in m]
        assert f"first {expected} thumbnails" in lines[0]

    def test_waits_for_the_first_thumbnails_before_judging(self, tmp_path):
        """Duplicates only from thumbnail 30 on: the early look at the first 20 sees nothing, the whole-run check does."""
        late = KEYFRAME_EARLY_CHECK_THUMBNAILS + 10
        run = _generate(
            tmp_path,
            max_gap=None,
            real_duplicate_check=True,
            keyframe_content=lambda n: _unique_jpeg(n if n < late else late + (n - late) // 2),
        )

        assert [c["use_skip"] for c in run.fake.calls] == [True, False]
        run.dupes.assert_called_once()
        assert run.reports == [1]

    def test_a_static_intro_doesnt_stop_the_quick_pass(self, tmp_path):
        """A black or logo intro repeats a thumbnail or two: 2 repeats in the first 20 stays under the early tolerance."""
        repeats = {2: 1, 6: 5}  # thumbnails 2 and 6 repeat the one before them
        run = _generate(
            tmp_path,
            max_gap=None,
            real_duplicate_check=True,
            keyframe_content=lambda n: _unique_jpeg(repeats.get(n, n)),
        )

        assert [c["use_skip"] for c in run.fake.calls] == [True]
        assert run.reports == []

    def test_keeps_the_quick_pass_when_the_first_thumbnails_are_clean(self, tmp_path):
        run = _generate(tmp_path, max_gap=None, real_duplicate_check=True)

        assert [c["use_skip"] for c in run.fake.calls] == [True]
        assert run.reports == []
        assert run.result[1] == 60

    def test_a_measured_gap_runs_the_quick_pass_unwatched(self, tmp_path):
        run = _generate(tmp_path, max_gap=5.0)

        assert [c["use_skip"] for c in run.fake.calls] == [True]
        assert run.fake.calls[0].get("stop_check") is None


def test_runner_stops_ffmpeg_when_the_stop_check_says_so(tmp_path):
    """The caller's check ends the run like the runner's own stops: terminate, a marker line, no failure log."""
    config = SimpleNamespace(ffmpeg_path="/usr/bin/ffmpeg", thumbnail_quality=4, log_level="INFO", ffmpeg_threads=2)
    stack_patch = patch(f"{GENERATOR}._save_ffmpeg_failure_log")
    failure_log = stack_patch.start()
    runner = ffmpeg_runner.create_ffmpeg_runner(
        video_file="/media/Movie.mkv",
        output_folder=str(tmp_path),
        gpu=None,
        gpu_device_path=None,
        config=config,
        progress_callback=None,
        ffmpeg_threads_override=None,
        cancel_check=None,
        path_kind="sdr",
        libplacebo_vf=None,
        use_libplacebo=False,
        dv5_software_fallback=False,
        base_scale="scale=w=320:h=240:force_original_aspect_ratio=decrease",
        fps_filter="fps=fps=0.1:round=up:start_time=0",
        hdr10_zscale_chain="ZSCALE_CHAIN",
    )
    proc = MagicMock(returncode=-15, pid=4242)
    proc.poll.return_value = None
    stop_check = MagicMock(side_effect=[False, True])
    with (
        patch.object(ffmpeg_runner.subprocess, "Popen", return_value=proc),
        patch.object(ffmpeg_runner.time, "sleep"),
    ):
        try:
            rc, _seconds, _speed, lines = runner(use_skip=True, stop_check=stop_check)
        finally:
            stack_patch.stop()

    proc.terminate.assert_called_once()
    assert stop_check.call_count == 2
    assert lines[-1] == STOPPED_BY_CHECK_LINE
    assert rc == -15
    failure_log.assert_not_called()
