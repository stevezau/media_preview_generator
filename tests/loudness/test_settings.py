"""Per-server loudness settings."""

from __future__ import annotations

import pytest
from loguru import logger

from media_preview_generator.audio_jobs import settings as settings_mod
from media_preview_generator.loudness import settings as ls
from tests.loudness.server_configs import _cfg


def test_off_by_default_and_for_a_missing_block():
    assert settings_mod.default_block() == {"enabled": False, "library_ids": None}
    assert ls.load_server_loudness(_cfg({})).enabled is False
    assert ls.loudness_libraries(_cfg({})) == []


@pytest.mark.parametrize("enabled", ["false", "true", "", 0, 1, {}, [], None])
def test_enable_requires_a_boolean_and_invalid_stored_values_stay_off(enabled):
    block, error = ls.validate_server_loudness({"enabled": enabled}, "plex")
    assert block is None and error == "loudness.enabled must be a boolean"
    assert ls.load_server_loudness(_cfg({"enabled": enabled})).enabled is False


def test_default_libraries_are_movies_and_tv():
    assert [lib.id for lib in ls.loudness_libraries(_cfg({"enabled": True}))] == ["1", "2"]


def test_explicit_video_choice_does_not_enable_other_libraries():
    assert [lib.id for lib in ls.loudness_libraries(_cfg({"enabled": True, "library_ids": ["2"]}))] == ["2"]


@pytest.mark.parametrize("kind", ["track", "artist", "album", "photo"])
def test_explicit_non_video_library_is_refused_and_never_owned(kind):
    settings = settings_mod.ServerAudioSettings(enabled=True, library_ids=("3",))
    assert not settings_mod.library_chosen(settings, library_id="3", kind=kind)
    block, error = ls.validate_server_loudness(
        {"enabled": True, "library_ids": ["3"]}, "plex", library_kinds={"3": kind}
    )
    assert block is None and "movie and TV" in error


@pytest.mark.parametrize("kind", [None, "", "movie", "episode", "show"])
def test_explicit_video_or_legacy_untyped_library_is_supported(kind):
    settings = settings_mod.ServerAudioSettings(enabled=True, library_ids=("3",))
    assert settings_mod.library_chosen(settings, library_id="3", kind=kind)
    block, error = ls.validate_server_loudness(
        {"enabled": True, "library_ids": ["3"]}, "plex", library_kinds={"3": kind}
    )
    assert block is not None and not error


def test_stored_music_opt_in_is_disabled():
    assert not ls.load_server_loudness(_cfg({"enabled": True, "library_ids": ["3"]})).enabled


@pytest.mark.parametrize(
    ("raw", "server_type", "error"),
    [
        ({"enabled": True}, "jellyfin", "Plex servers only"),
        ({"library_ids": "all"}, "plex", "list or null"),
        ("on", "plex", "must be an object"),
    ],
)
def test_invalid_blocks_are_refused(raw, server_type, error):
    block, err = ls.validate_server_loudness(raw, server_type)
    assert block is None and error in err


def test_loudness_opt_in_is_independent_of_marker_settings():
    markers = {"enabled": False}
    assert ls.load_server_loudness(_cfg({"enabled": True}, markers=markers)).enabled is True
    assert ls.load_server_loudness(_cfg({}, markers=markers)).enabled is False


def test_an_invalid_block_reads_as_off_and_is_warned_about_once(monkeypatch):
    monkeypatch.setattr(settings_mod, "_warned", set())
    warnings = []
    sink = logger.add(warnings.append, level="WARNING")
    try:
        for _ in range(3):
            assert ls.load_server_loudness(_cfg({"enabled": "yes"})).enabled is False
    finally:
        logger.remove(sink)
    assert len(warnings) == 1


def test_enabled_anywhere_skips_disabled_servers():
    cfg = _cfg({"enabled": True})
    assert ls.loudness_enabled_anywhere([cfg]) is True
    cfg.enabled = False
    assert ls.loudness_enabled_anywhere([cfg]) is False
