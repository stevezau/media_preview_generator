"""Which audio track Plex analyses for voice activity."""

from __future__ import annotations

import pytest

from media_preview_generator.voice.tracks import AudioTrack, choose_track, language_key


def _track(stream_id, index, language, codec="aac"):
    return AudioTrack(stream_id, index, codec, language)


JA = _track(10, 1, "ja")
EN = _track(11, 2, "en")


def test_selected_stream_wins():
    assert choose_track([JA, EN], selected_stream_id=10, default_language="en") == (JA, "selected")


def test_selected_stream_of_other_part_ignored():
    assert choose_track([JA, EN], selected_stream_id=99, default_language="en") == (EN, "language")


def test_language_match_two_letter():
    assert choose_track([JA, EN], selected_stream_id=None, default_language="en") == (EN, "language")


def test_language_match_three_letter_b_and_t():
    de = _track(12, 3, "ger")
    assert choose_track([JA, de], selected_stream_id=None, default_language="de") == (de, "language")
    de = _track(12, 3, "deu")
    assert choose_track([JA, de], selected_stream_id=None, default_language="ger") == (de, "language")


def test_region_suffix():
    us = _track(12, 3, "en-US")
    assert choose_track([JA, us], selected_stream_id=None, default_language="en") == (us, "language")
    assert choose_track([JA, EN], selected_stream_id=None, default_language="en-GB") == (EN, "language")


def test_no_match_first_track():
    assert choose_track([JA, EN], selected_stream_id=None, default_language="fr") == (JA, "first")


def test_no_default_language_first_track():
    assert choose_track([EN, JA], selected_stream_id=None, default_language=None) == (JA, "first")
    assert choose_track([EN, JA], selected_stream_id=None, default_language="") == (JA, "first")


def test_null_stream_language_skipped():
    none = _track(9, 0, None)
    zxx = _track(8, 0, "zxx")
    assert choose_track([none, zxx, EN], selected_stream_id=None, default_language="en") == (EN, "language")
    assert choose_track([none, EN], selected_stream_id=None, default_language="zxx") == (none, "first")


def test_first_is_lowest_index():
    late = _track(20, 5, "en")
    early = _track(21, 3, "en")
    assert choose_track([late, early], selected_stream_id=None, default_language="en") == (early, "language")
    assert choose_track([late, early], selected_stream_id=None, default_language="fr") == (early, "first")


def test_no_tracks_none():
    assert choose_track([], selected_stream_id=5, default_language="en") is None


@pytest.mark.parametrize(
    ("code", "key"),
    [("en", "en"), ("EN-us", "en"), ("es-419", "es"), ("ja-JP", "ja"), ("fre", "fr"), ("fra", "fr"), ("zho", "zh"),
     ("", None), (None, None), ("zxx", None), ("und", None), ("xyz", "xyz")],
)  # fmt: skip
def test_language_key(code, key):
    assert language_key(code) == key


def test_fallback_tracks_same_language_then_the_rest():
    from media_preview_generator.voice.tracks import fallback_tracks

    tracks = [
        AudioTrack(1, 1, "av3a", "chi"),
        AudioTrack(2, 2, "aac", "eng"),
        AudioTrack(3, 3, "eac3", "zh-CN"),
        AudioTrack(4, 4, "ac3", None),
    ]
    assert [(track.index, why) for track, why in fallback_tracks(tracks, tracks[0])] == [
        (3, "another track in the same language"),
        (2, "the next track"),
        (4, "the next track"),
    ]
    assert [track.index for track, _ in fallback_tracks(tracks, tracks[3])] == [1, 2, 3]
    assert fallback_tracks(tracks[:1], tracks[0]) == []
