"""What the retry ladder starts, and the one line a failed file ends with."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from media_preview_generator.processing import generator
from media_preview_generator.processing.failures import failure_scope, get_failures
from media_preview_generator.processing.ffmpeg_exits import CancellationError, CodecNotSupportedError
from tests.helpers.ffmpeg_runs import EXPECTED, FFMPEG_SIGNALLED, IO_ERROR, RAW_SIGSEGV, SHELL_SIGKILL

GENERATOR = "media_preview_generator.processing.generator"
RPU_LINE = "[hevc @ 0x55a5] Multiple Dolby Vision RPUs found in one AU."
REMUX = "filter_units=remove_types=62-63"


def _errors(outcome) -> list[str]:
    return [line for line in outcome.warnings if line.startswith("ERROR|")]


def test_nothing_is_rerun_while_the_app_is_stopping(ffmpeg_run):
    with patch.object(generator, "is_shutting_down", return_value=True):
        outcome = ffmpeg_run([(1, 0), (0, EXPECTED)], keyframe_gap=1.0)

    assert outcome.tiers == ["primary"]


def test_the_rerun_warning_says_what_the_fast_pass_did(ffmpeg_run):
    outcome = ffmpeg_run([(1, 12), (0, EXPECTED)], keyframe_gap=1.0)

    assert outcome.tiers == ["primary", "primary"]
    assert any("stopped with exit code 1 after 12 thumbnail(s)" in line for line in outcome.warnings), outcome.warnings


def test_a_file_that_fails_on_the_cpu_is_one_error_that_names_no_gpu(ffmpeg_run):
    outcome = ffmpeg_run([(1, 0, RPU_LINE), (1, 0), (1, 0)], keyframe_gap=1.0)

    assert outcome.tiers == ["primary", "primary", "dv-safe"]
    (error,) = _errors(outcome)
    assert "produced no preview frames" in error
    assert "Dolby Vision RPU parsing error" in error
    assert "GPU" not in error
    assert not any("failed on the CPU too" in line or "both failed" in line for line in outcome.warnings)
    # No Dolby Vision file, so nothing to remove.
    assert REMUX not in error


def test_a_disk_that_stopped_the_last_run_is_reported_as_tried_again(ffmpeg_run):
    outcome = ffmpeg_run([(1, 0, RPU_LINE), (1, 0), (-9, 0, generator.STALL_WATCHDOG_LINE)], keyframe_gap=1.0)

    (error,) = _errors(outcome)
    assert "tried again in a later job" in error
    assert "skipped" not in error


@pytest.mark.parametrize(
    ("attempt", "said"),
    [
        ((-9, 3, generator.STALL_WATCHDOG_LINE), "stopped by the disk"),
        ((IO_ERROR, 3), "stopped by the disk"),
        ((FFMPEG_SIGNALLED, 3), "Something outside this file stopped FFmpeg"),
        ((SHELL_SIGKILL, 0), "Something outside this file stopped FFmpeg"),
    ],
    ids=["stalled-disk", "io-error", "ffmpeg-told-to-stop", "killed"],
)
def test_a_file_whose_only_run_was_stopped_from_outside_is_not_called_damaged(ffmpeg_run, attempt, said):
    outcome = ffmpeg_run([attempt])

    assert outcome.tiers == ["primary"]
    (error,) = _errors(outcome)
    assert said in error
    assert "tried again in a later job" in error
    assert "damaged" not in error


def test_a_cancel_that_came_with_the_end_of_ffmpeg_is_no_failure(ffmpeg_run):
    with failure_scope("a-cancelled-job"):
        with pytest.raises(CancellationError):
            ffmpeg_run([(FFMPEG_SIGNALLED, 3)], cancel_check=lambda: True)

        assert get_failures() == []


@pytest.mark.parametrize("dolby_vision", [True, False], ids=["dolby-vision-with-hdr10-base", "plain-hdr10"])
def test_the_remux_advice_is_only_for_dolby_vision_over_a_base_layer(ffmpeg_run, dolby_vision):
    with (
        patch.object(generator, "track_dynamic_range", return_value="hdr"),
        patch.object(generator, "is_dolby_vision", return_value=dolby_vision),
    ):
        outcome = ffmpeg_run([(1, 0, RPU_LINE), (1, 0), (1, 0)], keyframe_gap=1.0)

    (error,) = _errors(outcome)
    assert (REMUX in error) is dolby_vision
    assert "remove_dovi" not in error


@pytest.mark.parametrize("gpu", ["NVIDIA", None])
def test_what_skipping_frames_makes_ffmpeg_print_is_no_reason_for_a_preview_in_the_wrong_colors(ffmpeg_run, gpu):
    """The first run already decodes the whole video, without the frames no other one needs: FFmpeg then prints the
    line about every Dolby Vision video, and this one failed for another reason."""
    with (
        patch.object(generator, "track_dynamic_range", return_value="hdr"),
        patch.object(generator, "is_dolby_vision", return_value=True),
    ):
        outcome = ffmpeg_run([(RAW_SIGSEGV, 0, RPU_LINE)], gpu=gpu, keyframe_gap=60.0)

    assert outcome.tiers == ["primary"]
    if gpu:
        assert isinstance(outcome.result, CodecNotSupportedError), "another GPU or the CPU makes it, in its colors"
    else:
        (error,) = _errors(outcome)
        assert REMUX not in error


def test_dolby_vision_on_an_sdr_curve_is_said_and_processed_as_sdr(ffmpeg_run):
    with (
        patch.object(generator, "track_dynamic_range", return_value="sdr"),
        patch.object(generator, "is_dolby_vision", return_value=True),
    ):
        outcome = ffmpeg_run([(0, EXPECTED)], keyframe_gap=1.0)

    assert any("has a Dolby Vision tag" in line and "as SDR" in line for line in outcome.job_log), outcome.job_log


def test_an_image_without_a_frame_number_is_left_under_its_name(ffmpeg_run, tmp_path):
    def factory(**_kwargs):
        def run(*_args, **_kw):
            for name in ("img-000001.jpg", "imgcover.jpg"):
                (tmp_path / "frames" / name).write_bytes(b"\xff\xd8\xff\xdb")
            return 0, 1.0, "10x", []

        return run

    outcome = ffmpeg_run([], keyframe_gap=1.0, duration_s=None, runner_factory=factory)

    assert outcome.frames_left == ["0000000000.jpg", "imgcover.jpg"]
