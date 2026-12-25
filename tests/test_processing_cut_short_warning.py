"""Tests for telling a cut-short file apart from an unexplained thumbnail shortfall.

Most "This is unexpected — please report it" warnings were files whose data
simply stops early (an interrupted download: a 42 min remux holding 1.2 GB, its
video ending at 10.5 min). The thumbnails were right; the file was short. Only a
complete file that still comes up short on thumbnails is worth a report.
"""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from media_preview_generator.markers.probe import ProbeError, ProbeStalledError, ProbeTimeoutError
from media_preview_generator.processing.generator import (
    _probe_video_end_seconds,
    _warn_if_frame_count_disagrees_with_duration,
)

GENERATOR = "media_preview_generator.processing.generator"
VIDEO = "/data/TV/Show - S03E16.mkv"
STATED_S = 2549.056  # 42.5 min in the header
INTERVAL = 6


@pytest.fixture
def loguru_caplog(caplog):
    class _PropagateHandler(logging.Handler):
        def emit(self, record):  # pragma: no cover — handler glue
            logging.getLogger(record.name).handle(record)

    handler_id = logger.add(_PropagateHandler(), level="DEBUG", format="{message}")
    caplog.set_level(logging.DEBUG)
    try:
        yield caplog
    finally:
        logger.remove(handler_id)


def _media_info(duration_s: float) -> SimpleNamespace:
    return SimpleNamespace(video_tracks=[SimpleNamespace(duration=duration_s * 1000)])


def _warn(image_count: int, video_end_s: float | None, cut_short_callback=None, interval: int = INTERVAL) -> MagicMock:
    with patch(f"{GENERATOR}._probe_video_end_seconds", return_value=video_end_s) as probe:
        _warn_if_frame_count_disagrees_with_duration(
            VIDEO,
            "/tmp/frames",
            image_count,
            _media_info(STATED_S),
            SimpleNamespace(plex_bif_frame_interval=interval, ffmpeg_path="/usr/bin/ffmpeg"),
            cut_short_callback=cut_short_callback,
        )
    return probe


class TestCutShortWarning:
    def test_says_cut_short_and_suggests_redownload_when_video_stops_where_thumbnails_do(self, loguru_caplog):
        probe = _warn(image_count=106, video_end_s=632.1)

        probe.assert_called_once_with(VIDEO, pytest.approx(STATED_S), ffmpeg_path="/usr/bin/ffmpeg")
        text = loguru_caplog.text
        assert "'Show - S03E16.mkv' looks cut short" in text
        assert "says it runs 42 min, but its video stops at 11 min" in text
        assert "Re-download the file" in text
        assert "Please report it" not in text

    def test_asks_for_a_report_when_the_video_stops_less_than_the_cut_short_minimum_early(self, loguru_caplog):
        """20 s early is the container's own slack (the shared 30 s minimum), though it is over two intervals."""
        _warn(image_count=421, video_end_s=STATED_S - 20.0)

        assert "Please report it" in loguru_caplog.text
        assert "cut short" not in loguru_caplog.text

    def test_a_video_20_s_early_is_not_cut_short_even_with_a_small_interval(self, loguru_caplog):
        """With a 2 s interval the slack is 4 s, yet 20 s early is still under the shared minimum."""
        _warn(image_count=int((STATED_S - 20.0) / 2), video_end_s=STATED_S - 20.0, interval=2)

        assert "Please report it" in loguru_caplog.text
        assert "cut short" not in loguru_caplog.text

    @pytest.mark.parametrize(
        ("early_s", "cut_short"), [(30.0, True), (29.9, False)], ids=["at the minimum", "just under it"]
    )
    def test_the_shared_cut_short_minimum_decides_the_message(self, loguru_caplog, early_s, cut_short):
        """The 30 s from ``media_length.CUT_SHORT_MIN_S``: a video stopping that much early is cut short, less is not."""
        _warn(image_count=421, video_end_s=STATED_S - early_s)

        assert ("looks cut short" in loguru_caplog.text) is cut_short
        assert ("Please report it" in loguru_caplog.text) is not cut_short

    def test_asks_for_a_report_when_file_runs_to_its_stated_end(self, loguru_caplog):
        _warn(image_count=106, video_end_s=STATED_S - 0.04)

        assert "Please report it" in loguru_caplog.text
        assert "cut short" not in loguru_caplog.text

    def test_asks_for_a_report_when_thumbnails_stop_well_before_where_the_video_stops(self, loguru_caplog):
        """The file is short, but not as short as the thumbnails: the cut doesn't explain it all."""
        _warn(image_count=106, video_end_s=1800.0)

        assert "Please report it" in loguru_caplog.text
        assert "cut short" not in loguru_caplog.text

    def test_asks_for_a_report_when_the_probe_has_no_answer(self, loguru_caplog):
        _warn(image_count=106, video_end_s=None)

        assert "Please report it" in loguru_caplog.text
        assert "cut short" not in loguru_caplog.text

    def test_does_not_probe_when_there_are_more_thumbnails_than_the_runtime_needs(self, loguru_caplog):
        probe = _warn(image_count=900, video_end_s=632.1)

        probe.assert_not_called()
        assert "Please report it" in loguru_caplog.text

    def test_stays_quiet_and_does_not_probe_when_thumbnails_span_the_runtime(self, loguru_caplog):
        probe = _warn(image_count=425, video_end_s=632.1)

        probe.assert_not_called()
        assert "out of sync" not in loguru_caplog.text
        assert "cut short" not in loguru_caplog.text


class TestCutShortCallback:
    def test_cut_short_reports_end_to_callback(self):
        callback = MagicMock()
        _warn(image_count=106, video_end_s=632.1, cut_short_callback=callback)
        callback.assert_called_once_with(632.1)

    @pytest.mark.parametrize(
        ("image_count", "video_end_s"),
        [
            (425, None),  # complete file: thumbnails span the runtime, nothing to say
            (106, STATED_S - 0.04),  # mismatch, but the video runs to its stated end
            (106, 1800.0),  # mismatch the cut doesn't explain
            (106, None),  # probe has no answer
        ],
    )
    def test_other_cases_do_not_call_it(self, image_count, video_end_s):
        callback = MagicMock()
        _warn(image_count=image_count, video_end_s=video_end_s, cut_short_callback=callback)
        callback.assert_not_called()


class TestProbeVideoEnd:
    """The packets are read by ``markers.probe.last_video_time_s`` (tests/markers/test_probe.py)."""

    @pytest.mark.parametrize(("stated_s", "from_s"), [(STATED_S, STATED_S - 10), (5.0, 0.0)], ids=["film", "short"])
    def test_reads_the_last_ten_seconds_of_the_stated_runtime(self, stated_s, from_s):
        with patch(f"{GENERATOR}.last_video_time_s", return_value=632.131) as last_time:
            assert _probe_video_end_seconds(VIDEO, stated_s) == 632.131

        assert last_time.call_args.args == (VIDEO,)
        assert last_time.call_args.kwargs["from_s"] == pytest.approx(from_s)
        assert last_time.call_args.kwargs["timeout_s"] == 30

    def test_no_packets_is_no_answer(self):
        with patch(f"{GENERATOR}.last_video_time_s", return_value=None):
            assert _probe_video_end_seconds(VIDEO, STATED_S) is None

    @pytest.mark.parametrize("error", [ProbeError, ProbeTimeoutError, ProbeStalledError])
    def test_an_ffprobe_that_cant_say_is_no_answer(self, error):
        with patch(f"{GENERATOR}.last_video_time_s", side_effect=error("ffprobe failed")):
            assert _probe_video_end_seconds(VIDEO, STATED_S) is None
