"""Unit tests for the retry-cascade classifier helpers.

Covers :mod:`media_preview_generator.processing.retry_cascade` — the
pure predicate layer pulled out of ``generate_images`` so retry reason
classification is unit-testable without spinning up FFmpeg.
"""

import pytest

from media_preview_generator.processing.ffmpeg_exits import is_signal_killed
from media_preview_generator.processing.retry_cascade import (
    classify_cpu_fallback_reason,
    classify_dv_safe_retry_reason,
)


class TestClassifyDvSafeRetryReason:
    def test_no_stderr_returns_none(self):
        assert classify_dv_safe_retry_reason([], use_libplacebo=False) is None

    def test_dv_rpu_stderr_picks_dv_label(self):
        # Real upstream FFmpeg signature.
        stderr = [
            "Multiple Dolby Vision RPUs found in one AU. Skipping previous.",
        ]
        assert classify_dv_safe_retry_reason(stderr, use_libplacebo=False) == "Dolby Vision RPU parsing error"

    def test_zscale_stderr_picks_zscale_label(self):
        # Real zscale error shape from FFmpeg when tonemapping DV5.
        stderr = [
            "[Parsed_zscale_1 @ 0x55eb] no path between colorspaces",
        ]
        assert classify_dv_safe_retry_reason(stderr, use_libplacebo=False) == "zscale colorspace conversion error"

    def test_zscale_name_and_an_unrelated_error_on_different_lines_is_not_a_zscale_error(self):
        # At DEBUG a working HDR10 run names the filter; a later CUDA failure ends on the generic error.
        stderr = [
            "[Parsed_zscale_1 @ 0x55eb] Setting 't' to value 'linear'",
            "[h264 @ 0x1] Failed setup for format cuda: Generic error in an external library",
        ]
        assert classify_dv_safe_retry_reason(stderr, use_libplacebo=False) is None

    def test_zscale_reason_on_its_own_line_is_a_zscale_error(self):
        stderr = [
            "[Parsed_zscale_2 @ 0x55eb] code 1027: image dimensions must be divisible by subsampling factor",
            "[vf#0:0 @ 0x55ec] Error while filtering: Generic error in an external library",
        ]
        assert classify_dv_safe_retry_reason(stderr, use_libplacebo=False) == "zscale colorspace conversion error"

    def test_libplacebo_failure_only_fires_when_libplacebo_was_active(self):
        # Generic failure stderr that doesn't match DV-RPU or zscale
        # patterns; libplacebo was active so we should catch it here.
        stderr = ["Conversion failed"]
        assert classify_dv_safe_retry_reason(stderr, use_libplacebo=True) == "libplacebo tone mapping error"

    def test_libplacebo_failure_ignored_without_libplacebo(self):
        stderr = ["Conversion failed"]
        assert classify_dv_safe_retry_reason(stderr, use_libplacebo=False) is None

    def test_dv_rpu_wins_over_libplacebo_catchall(self):
        # Both conditions present; DV label should be preferred as it's
        # the more specific diagnosis.
        stderr = [
            "Multiple Dolby Vision RPUs found in one AU",
            "Conversion failed",
        ]
        assert classify_dv_safe_retry_reason(stderr, use_libplacebo=True) == "Dolby Vision RPU parsing error"

    def test_catchall_names_cuda_when_tonemap_cuda_ran(self):
        stderr = ["[Parsed_tonemap_cuda_1 @ 0x5600] Failed to configure output pad", "Conversion failed"]
        assert (
            classify_dv_safe_retry_reason(stderr, use_libplacebo=True, tone_mapper="CUDA") == "CUDA tone mapping error"
        )

    def test_tone_mapper_name_ignored_without_a_dv5_tone_mapper(self):
        assert classify_dv_safe_retry_reason(["Conversion failed"], use_libplacebo=False, tone_mapper="CUDA") is None

    def test_specific_labels_win_over_cuda_catchall(self):
        stderr = ["[Parsed_zscale_1 @ 0x55eb] no path between colorspaces"]
        assert (
            classify_dv_safe_retry_reason(stderr, use_libplacebo=True, tone_mapper="CUDA")
            == "zscale colorspace conversion error"
        )


class TestClassifyCpuFallbackReason:
    @pytest.fixture
    def predicates(self):
        """Injectable detector stubs, overridable per-test."""
        return {
            "detect_codec_error": lambda rc, lines: False,
            "detect_hwaccel_runtime_error": lambda lines: False,
            "is_signal_killed": lambda rc: False,
        }

    def test_no_signal_no_codec_no_hwaccel_returns_false(self, predicates):
        should, reason = classify_cpu_fallback_reason(1, [], [], **predicates)
        assert should is False
        assert reason is None

    def test_codec_error_wins_first(self, predicates):
        predicates["detect_codec_error"] = lambda rc, lines: True
        predicates["detect_hwaccel_runtime_error"] = lambda lines: True
        predicates["is_signal_killed"] = lambda rc: True
        should, reason = classify_cpu_fallback_reason(234, ["hevc: no decoder"], ["..."], **predicates)
        assert should is True
        assert reason == "codec error"

    def test_hwaccel_runtime_error_wins_over_signal(self, predicates):
        predicates["detect_hwaccel_runtime_error"] = lambda lines: True
        predicates["is_signal_killed"] = lambda rc: True
        should, reason = classify_cpu_fallback_reason(139, [], ["Failed to sync surface"], **predicates)
        assert should is True
        assert reason == "hardware accelerator runtime error"

    @pytest.mark.parametrize(
        ("returncode", "name"),
        [(-9, "SIGKILL"), (-11, "SIGSEGV"), (137, "SIGKILL"), (139, "SIGSEGV"), (143, "SIGTERM")],
    )
    def test_signal_kill_names_the_signal(self, predicates, returncode, name):
        """Negative from Python, 128+n from a shell."""
        predicates["is_signal_killed"] = is_signal_killed
        should, reason = classify_cpu_fallback_reason(returncode, [], [], **predicates)
        assert should is True
        assert reason == f"signal kill ({name})"

    @pytest.mark.parametrize(
        ("last_run", "earlier_runs", "expected"),
        [
            pytest.param(["No decoder"], [], "codec error", id="codec-error-in-the-last-run"),
            pytest.param([], ["No decoder"], None, id="codec-error-only-earlier"),
            pytest.param([], ["Failed to sync surface"], "hardware accelerator runtime error", id="gpu-error-earlier"),
        ],
    )
    def test_each_check_reads_its_own_runs_output(self, predicates, last_run, earlier_runs, expected):
        """Some GPU errors are only printed by the first run; a codec verdict counts only from the last one."""
        predicates["detect_codec_error"] = lambda rc, lines: "No decoder" in lines
        predicates["detect_hwaccel_runtime_error"] = lambda lines: "Failed to sync surface" in lines

        _should, reason = classify_cpu_fallback_reason(1, last_run, earlier_runs + last_run, **predicates)

        assert reason == expected
