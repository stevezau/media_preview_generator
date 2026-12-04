"""Native and legacy Emby credits contract."""

from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.markers.publishers.emby import (
    _post_body,
    _shows,
    without_plugin_rows,
)

C = MarkerType.CREDITS
M = Marker(C, 100000, 120000, ())
START = {"marker_type": "CreditsStart", "start_ms": 100000}
END = {"marker_type": "CreditsEnd", "start_ms": 120000}
CHAPTER = {"marker_type": "Chapter", "start_ms": 0}


def test_legacy_and_native_payloads():
    assert "credits_end_ticks" not in _post_body([M], 42)
    assert _post_body([M], 42, native=True)["credits_end_ticks"] == 1200000000


def test_native_readback_requires_real_end():
    assert _shows([START], [M], C)
    assert not _shows([START], [M], C, native=True)
    assert _shows([START, END], [M], C, native=True)
    assert not _shows([START, dict(END, start_ms=90000)], [M], C, native=True)
    assert not _shows([START, dict(END, start_ms=125000)], [M], C, native=True)
    assert not _shows([START, END, END], [M], C, native=True)


def test_ownership_filters_complete_pair_only():
    state = {
        "intro_start_ticks": None,
        "intro_end_ticks": None,
        "credits_start_ticks": 1000000000,
        "credits_end_ticks": 1200000000,
    }
    assert without_plugin_rows([CHAPTER, START, END], state) == [CHAPTER]
    assert without_plugin_rows([CHAPTER, START], state) == [CHAPTER, START]
    assert without_plugin_rows([CHAPTER, START, END], dict(state, credits_end_ticks=None)) == [CHAPTER, END]
