"""When a file counts as cut short: its readable video stops this far before the length it states."""

import pytest

from media_preview_generator.media.media_length import CUT_SHORT_MIN_S, is_cut_short


class TestIsCutShort:
    @pytest.mark.parametrize(
        ("readable_s", "stated_s", "expected"),
        [
            (1129.0, 3361.0, True),
            (3361.0 - CUT_SHORT_MIN_S, 3361.0, True),
            (3361.0 - CUT_SHORT_MIN_S + 0.5, 3361.0, False),
            (3361.0, 3361.0, False),
            (3400.0, 3361.0, False),
        ],
    )
    def test_cut_short_only_when_the_gap_reaches_the_minimum(self, readable_s, stated_s, expected):
        assert is_cut_short(readable_s, stated_s) is expected

    @pytest.mark.parametrize(("readable_s", "stated_s"), [(None, 3361.0), (1129.0, None), (1129.0, 0), (None, None)])
    def test_not_cut_short_when_either_length_is_unknown(self, readable_s, stated_s):
        assert is_cut_short(readable_s, stated_s) is False
