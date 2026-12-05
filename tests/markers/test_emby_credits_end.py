"""Native and legacy Emby credits contract."""

from media_preview_generator.markers.inspect import _expected
from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.markers.publishers.emby import (
    CREDITS_BEFORE_END_NOTE,
    ONE_CREDITS_SPAN_NOTE,
    ONE_CREDITS_START_NOTE,
    _post_body,
    _shows,
    credits_note,
    without_plugin_rows,
)
from media_preview_generator.servers.base import ServerType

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


SECOND = Marker(C, 500000, 520000, ())


def test_several_credits_spans_publish_the_first_start_and_its_end():
    body = _post_body([SECOND, M], 42, native=True)
    assert body["credits_start_ticks"] == 1000000000
    assert body["credits_end_ticks"] == 1200000000


def test_several_credits_spans_read_back_against_the_first_span():
    assert _shows([START, END], [M, SECOND], C, native=True)
    assert _shows([START, END], [SECOND, M], C, native=True)
    assert not _shows([START, dict(END, start_ms=520000)], [M, SECOND], C, native=True)


def test_note_names_the_first_span_only_when_several_and_nothing_for_an_early_end_on_native():
    assert credits_note([M, SECOND], 900000, native=True) == ONE_CREDITS_SPAN_NOTE
    assert credits_note([M], 900000, native=True) == ""
    assert credits_note([M], 900000) == CREDITS_BEFORE_END_NOTE
    assert credits_note([M, SECOND], 900000) == ONE_CREDITS_START_NOTE


def test_inspector_expects_one_credits_span_on_emby():
    expected = _expected(ServerType.EMBY, [SECOND, M], (), 900000)
    assert [(e["start_ms"], e["end_ms"]) for e in expected if e["type"] == "credits"] == [(100000, 120000)]
