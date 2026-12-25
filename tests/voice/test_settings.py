"""Per-server voice activity settings and how a path maps to the libraries that take it."""

from __future__ import annotations

import pytest

from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.voice import settings as vs


def _cfg(voice, *, type_=ServerType.PLEX, server_id="p1", remote="/data/movies", exclude=None):
    return ServerConfig(
        id=server_id,
        type=type_,
        name="Plex",
        enabled=True,
        url="http://plex",
        auth={},
        libraries=[
            Library(id="1", name="Films", remote_paths=(remote,), enabled=True, kind="movie"),
            Library(id="3", name="Music", remote_paths=("/data/music",), enabled=True, kind="track"),
        ],
        exclude_paths=exclude or [],
        voice=voice,
    )


def test_validate_each_field():
    assert vs.validate_server_voice(None, "plex") == ({"enabled": False, "library_ids": None}, "")
    assert vs.validate_server_voice({"enabled": True, "library_ids": [1, "1", "2"]}, "plex") == (
        {"enabled": True, "library_ids": ["1", "2"]},
        "",
    )
    assert vs.validate_server_voice([], "plex") == (None, "voice must be an object")
    assert vs.validate_server_voice({"library_ids": "1"}, "plex") == (None, "voice.library_ids must be a list or null")
    assert vs.validate_server_voice({"enabled": "true"}, "plex") == (None, "voice.enabled must be a boolean")


@pytest.mark.parametrize("server_type", ["emby", "jellyfin"])
def test_emby_jellyfin_refused(server_type):
    block, error = vs.validate_server_voice({"enabled": True}, server_type)
    assert block is None and error == "Voice activity is for Plex servers only"
    assert vs.validate_server_voice({"enabled": False}, server_type)[1] == ""


def test_music_library_refused():
    block, error = vs.validate_server_voice(
        {"enabled": True, "library_ids": ["3"]}, "plex", library_kinds={"3": "track"}
    )
    assert block is None and "movie and TV libraries only" in error
    # A stored music choice reads as off rather than breaking the server.
    assert vs.load_server_voice(_cfg({"enabled": True, "library_ids": ["3"]})).enabled is False


def test_missing_block_is_off_v25_settings():
    """A v25 settings.json has no voice key: it loads, reads as off and needs no upgrade step."""
    from media_preview_generator.servers.registry import server_config_from_dict, server_config_to_dict

    cfg = server_config_from_dict({"id": "p1", "type": "plex", "name": "Plex", "url": "http://plex", "libraries": []})
    assert cfg.voice == {}
    assert vs.load_server_voice(cfg).enabled is False
    assert vs.voice_libraries(cfg) == []
    assert vs.voice_enabled_anywhere([cfg]) is False
    assert server_config_to_dict(cfg)["voice"] == {}


def test_enabled_anywhere_skips_disabled_servers():
    on = _cfg({"enabled": True}, server_id="p1")
    off = _cfg({"enabled": True}, server_id="p2")
    off.enabled = False
    assert vs.voice_enabled_anywhere([on]) is True
    assert vs.voice_enabled_anywhere([off]) is False
    assert vs.voice_enabled_anywhere([off, on]) is True


def test_default_libraries_are_movies_and_tv():
    assert [lib.id for lib in vs.voice_libraries(_cfg({"enabled": True}))] == ["1"]


def test_matches_plex_only():
    plex = _cfg({"enabled": True}, server_id="p1")
    emby = _cfg({"enabled": True}, type_=ServerType.EMBY, server_id="e1")
    jelly = _cfg({"enabled": True}, type_=ServerType.JELLYFIN, server_id="j1")
    matches = vs.voice_matches("/data/movies/Film/Film.mkv", [plex, emby, jelly])
    assert list(matches) == ["p1"]


def test_matches_needs_the_opt_in():
    assert vs.voice_matches("/data/movies/Film/Film.mkv", [_cfg({})]) == {}


def test_excluded_path():
    cfg = _cfg({"enabled": True}, exclude=[{"value": "/data/movies/Film", "type": "path"}])
    assert vs.voice_matches("/data/movies/Film/Film.mkv", [cfg]) == {}
    assert vs.voice_matches("/data/movies/Other/Other.mkv", [cfg]) != {}
