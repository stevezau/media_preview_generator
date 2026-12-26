"""The time between a BIF's frames: header multiplier times the index's timestamp step ("0 s interval" fix)."""

import pytest

from media_preview_generator.inspector.previews import interval_for
from media_preview_generator.output.bif_reader import interval_from_index, read_bif_metadata
from tests.conftest import write_bif as _write_bif


class TestHeaderIntervalKeptAsWritten:
    def test_the_header_field_is_kept_beside_the_derived_interval(self, tmp_path):
        """Frame reuse compares the header field as written; only the Inspector reads the index's steps."""
        meta = read_bif_metadata(_write_bif(tmp_path / "other.bif", multiplier_ms=0, timestamps=[0, 2, 4, 6]))
        assert meta.frame_interval_ms == 2000
        assert meta.header_interval_ms == 0

    def test_this_apps_bif_reads_the_same_either_way(self, tmp_path):
        meta = read_bif_metadata(_write_bif(tmp_path / "ours.bif", multiplier_ms=5000, timestamps=[0, 1, 2, 3]))
        assert meta.frame_interval_ms == meta.header_interval_ms == 5000


class TestIntervalFromIndex:
    @pytest.mark.parametrize(
        ("multiplier_ms", "timestamps", "expected"),
        [
            (5000, [0, 1, 2], 5000),
            (0, [0, 2, 4], 2000),
            (1000, [0, 10, 20], 10000),
            (0, [0, 2, 4, 5, 7, 9], 2000),
            (5000, [0], 5000),
            (0, [], 0),
            (2000, [3, 3, 3], 2000),
            (0, [0], 0),
            (0, [0, 0, 0, 0], 0),
        ],
    )
    def test_interval_from_index_when_given_header_and_timestamps(self, multiplier_ms, timestamps, expected):
        assert interval_from_index(multiplier_ms, timestamps) == expected


class TestIntervalFor:
    def test_stated_0_with_a_known_duration_is_duration_over_frames(self):
        assert interval_for({"frame_count": 10, "interval_ms": 0}, 100_000) == 10_000

    def test_stated_far_off_the_length_is_replaced_by_the_derived_interval(self):
        # 10 frames over 100 s: 10 s apart; a stated 5 s is 50% off.
        assert interval_for({"frame_count": 10, "interval_ms": 5000}, 100_000) == 10_000

    def test_stated_close_to_the_length_is_kept(self):
        # Derived 10 000; 11 000 is 10% off, inside the 25% tolerance.
        assert interval_for({"frame_count": 10, "interval_ms": 11_000}, 100_000) == 11_000

    @pytest.mark.parametrize("duration_ms", [None, 0])
    def test_stated_is_kept_when_the_duration_is_unknown(self, duration_ms):
        assert interval_for({"frame_count": 10, "interval_ms": 5000}, duration_ms) == 5000

    def test_stated_is_kept_when_there_are_no_frames(self):
        assert interval_for({"frame_count": 0, "interval_ms": 5000}, 100_000) == 5000

    def test_0_when_neither_the_preview_nor_the_length_can_tell(self):
        assert interval_for({"frame_count": 10, "interval_ms": 0}, None) == 0
