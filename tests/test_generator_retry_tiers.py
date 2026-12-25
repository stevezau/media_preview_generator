"""What the retry ladder starts, and the one line a failed file ends with."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from media_preview_generator.processing import generator
from tests.test_processing_partial_output import EXPECTED, run  # noqa: F401 - a fixture

GENERATOR = "media_preview_generator.processing.generator"
RPU_LINE = "[hevc @ 0x55a5] Multiple Dolby Vision RPUs found in one AU."
REMUX = "filter_units=remove_types=62-63"


def _errors(outcome) -> list[str]:
    return [line for line in outcome.warnings if line.startswith("ERROR|")]


def test_nothing_is_rerun_while_the_app_is_stopping(run):  # noqa: F811
    with patch.object(generator, "is_shutting_down", return_value=True):
        outcome = run([(1, 0), (0, EXPECTED)], keyframe_gap=1.0)

    assert outcome.tiers == ["primary"]


def test_the_rerun_warning_says_what_the_fast_pass_did(run):  # noqa: F811
    outcome = run([(1, 12), (0, EXPECTED)], keyframe_gap=1.0)

    assert outcome.tiers == ["primary", "primary"]
    assert any("stopped with exit code 1 after 12 thumbnail(s)" in line for line in outcome.warnings), outcome.warnings


def test_a_file_that_fails_on_the_cpu_is_one_error_that_names_no_gpu(run):  # noqa: F811
    outcome = run([(1, 0, RPU_LINE), (1, 0, RPU_LINE)])

    assert outcome.tiers == ["primary", "dv-safe"]
    (error,) = _errors(outcome)
    assert "produced no preview frames" in error
    assert "Dolby Vision RPU parsing error" in error
    assert "GPU" not in error
    assert not any("failed on the CPU too" in line or "both failed" in line for line in outcome.warnings)
    # No Dolby Vision file, so nothing to remove.
    assert REMUX not in error


def test_a_disk_that_stopped_the_last_run_is_reported_as_tried_again(run):  # noqa: F811
    outcome = run([(1, 0, RPU_LINE), (-9, 0, generator.STALL_WATCHDOG_LINE)])

    (error,) = _errors(outcome)
    assert "tried again in a later job" in error
    assert "skipped" not in error


@pytest.mark.parametrize("dolby_vision", [True, False], ids=["dolby-vision-with-hdr10-base", "plain-hdr10"])
def test_the_remux_advice_is_only_for_dolby_vision_over_a_base_layer(run, dolby_vision):  # noqa: F811
    with (
        patch.object(generator, "track_dynamic_range", return_value="hdr"),
        patch.object(generator, "is_dolby_vision", return_value=dolby_vision),
    ):
        outcome = run([(1, 0, RPU_LINE), (1, 0, RPU_LINE)])

    (error,) = _errors(outcome)
    assert (REMUX in error) is dolby_vision
    assert "remove_dovi" not in error
