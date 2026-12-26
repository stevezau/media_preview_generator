"""Tests for library_health.scope."""

import pytest

from media_preview_generator.library_health.models import Cell, CellState, Feature
from media_preview_generator.library_health.scope import excluded, library_scopes
from media_preview_generator.servers.base import Library, ServerConfig, ServerType

# Plex refuses to enable markers until the user has confirmed the database write
_MARKERS_ON = {"enabled": True, "library_ids": None, "plex": {"db_write_confirmed_at": "2026-01-01"}}


def _cfg(server_type=ServerType.PLEX, libraries=None, **kwargs) -> ServerConfig:
    return ServerConfig(
        id="s1",
        type=server_type,
        name="Server",
        enabled=True,
        url="http://x",
        auth={},
        libraries=libraries or [],
        **kwargs,
    )


def _lib(lib_id="1", name="Movies", kind="movie", enabled=True) -> Library:
    return Library(id=lib_id, name=name, remote_paths=(), enabled=enabled, kind=kind)


def test_previews_off_when_library_disabled():
    scope = library_scopes(_cfg(libraries=[_lib(enabled=False)]))[0]
    assert scope.features[Feature.PREVIEWS].state == CellState.OFF


def test_previews_counted_when_library_enabled():
    scope = library_scopes(_cfg(libraries=[_lib()]))[0]
    assert scope.features[Feature.PREVIEWS] is None
    assert scope.is_movie_library is True


def test_loudness_not_applicable_on_jellyfin():
    scope = library_scopes(_cfg(ServerType.JELLYFIN, [_lib()]))[0]
    cell = scope.features[Feature.LOUDNESS]
    assert cell.state == CellState.NOT_APPLICABLE
    assert cell.reason == "Plex only"


def test_loudness_off_when_disabled_plex():
    cfg = _cfg(libraries=[_lib()], loudness={"enabled": False, "library_ids": None})
    assert library_scopes(cfg)[0].features[Feature.LOUDNESS].state == CellState.OFF


def test_loudness_counted_when_library_chosen():
    cfg = _cfg(libraries=[_lib("2", "TV", "show")], loudness={"enabled": True, "library_ids": ["2"]})
    assert library_scopes(cfg)[0].features[Feature.LOUDNESS] is None


def test_markers_default_skips_sports():
    cfg = _cfg(
        libraries=[_lib("1", "Sports", "show"), _lib("2", "TV Shows", "show")],
        markers=_MARKERS_ON,
    )
    sports, tv = library_scopes(cfg)
    assert sports.features[Feature.INTRO].state == CellState.OFF
    assert sports.features[Feature.CREDITS].state == CellState.OFF
    assert tv.features[Feature.INTRO] is None
    assert tv.features[Feature.CREDITS] is None


def test_intro_not_applicable_on_movie_library():
    cfg = _cfg(libraries=[_lib()], markers=_MARKERS_ON)
    features = library_scopes(cfg)[0].features
    assert features[Feature.INTRO].state == CellState.NOT_APPLICABLE
    assert features[Feature.CREDITS] is None


def test_excluded_uses_server_rules():
    cfg = _cfg(exclude_paths=[{"value": "/data/skip", "type": "path"}])
    check = excluded(cfg)
    assert check("/data/skip/a.mkv") is True
    assert check("/data/keep/a.mkv") is False


def test_emby_movies_kind_is_a_movie_library():
    scope = library_scopes(_cfg(ServerType.EMBY, [_lib(kind="movies")]))[0]
    assert scope.is_movie_library is True
    assert scope.features[Feature.INTRO].state == CellState.NOT_APPLICABLE


def test_jellyfin_movies_kind_is_a_movie_library():
    scope = library_scopes(_cfg(ServerType.JELLYFIN, [_lib(kind="movies")]))[0]
    assert scope.is_movie_library is True
    assert scope.features[Feature.INTRO].state == CellState.NOT_APPLICABLE


def test_tvshows_kind_is_not_a_movie_library():
    scope = library_scopes(_cfg(ServerType.EMBY, [_lib(kind="tvshows")]))[0]
    assert scope.is_movie_library is False


def test_intro_and_credits_are_both_off_with_a_reason():
    cfg = _cfg(libraries=[_lib(kind="show")], markers={"enabled": False})
    scope = library_scopes(cfg)[0]
    for feature in (Feature.INTRO, Feature.CREDITS):
        cell = scope.features[feature]
        assert (cell.state, cell.reason) == (CellState.OFF, "Intro & Credits is off for this library")


def test_cells_are_copies_the_counters_can_change():
    scope = library_scopes(_cfg(libraries=[_lib(kind="show")], markers=_MARKERS_ON))[0]
    counted = Cell(CellState.COUNTED)

    first, second = scope.cells(counted), scope.cells(counted)
    first[Feature.PREVIEWS].total = 5
    first[Feature.LOUDNESS].reason = "changed"

    assert scope.to_count == {Feature.PREVIEWS, Feature.INTRO, Feature.CREDITS}
    assert (first[Feature.INTRO].total, second[Feature.PREVIEWS].total, counted.total) == (0, 0, 0)
    assert second[Feature.LOUDNESS] == scope.features[Feature.LOUDNESS]
    assert second[Feature.LOUDNESS].reason == "Loudness is off for this library"


def test_a_library_that_cannot_be_counted_keeps_its_fixed_cells():
    scope = library_scopes(_cfg(libraries=[_lib("7", "Films")], markers=_MARKERS_ON))[0]

    result = scope.uncounted(CellState.ERROR, "x" * 500)

    assert (result.library_id, result.name, result.kind, result.total) == ("7", "Films", "movie", 0)
    for feature in (Feature.PREVIEWS, Feature.CREDITS):
        assert (result.cells[feature].state, result.cells[feature].reason) == (CellState.ERROR, "x" * 200)
    assert result.cells[Feature.INTRO].state == CellState.NOT_APPLICABLE
    assert result.cells[Feature.LOUDNESS].state == CellState.OFF


def test_a_markers_error_only_touches_the_cells_that_would_be_counted():
    libraries = [_lib("1", "Films"), _lib("2", "TV Shows", "show"), _lib("3", "Sports", "show")]

    films, tv, sports = library_scopes(_cfg(libraries=libraries, markers=_MARKERS_ON), markers_error="no answer")

    for cell in (films.features[Feature.CREDITS], tv.features[Feature.INTRO], tv.features[Feature.CREDITS]):
        assert (cell.state, cell.reason) == (CellState.ERROR, "no answer")
    assert films.features[Feature.INTRO].state == CellState.NOT_APPLICABLE
    assert sports.features[Feature.INTRO].state == CellState.OFF
    assert tv.features[Feature.PREVIEWS] is None


def test_chapters_cell_per_server_type_and_switches():
    def chapters(server_type=ServerType.PLEX, output=None, enabled=True):
        cfg = _cfg(server_type, [_lib(enabled=enabled)], output=output or {})
        return library_scopes(cfg)[0].features[Feature.CHAPTERS]

    on = {"chapter_thumbnails": True}
    assert chapters(output=on) is None
    assert chapters(output={}).state == CellState.OFF
    assert chapters(output=on, enabled=False).reason == "Previews are off for this library"
    for other in (ServerType.EMBY, ServerType.JELLYFIN):
        cell = chapters(other, output=on)
        assert cell.state == CellState.NOT_APPLICABLE and cell.reason == "Plex only"


def test_voice_cells_plex_emby_jellyfin_off():
    on = {"enabled": True, "library_ids": ["1"]}
    plex_on = library_scopes(_cfg(libraries=[_lib("1"), _lib("2", "TV", "show")], voice=on))
    assert plex_on[0].features[Feature.VOICE] is None
    off = plex_on[1].features[Feature.VOICE]
    assert (off.state, off.reason) == (CellState.OFF, "Voice activity is off for this library")
    default = library_scopes(_cfg(libraries=[_lib()]))[0].features[Feature.VOICE]
    assert default.state == CellState.OFF
    for server_type in (ServerType.EMBY, ServerType.JELLYFIN):
        cell = library_scopes(_cfg(server_type, [_lib()], voice=on))[0].features[Feature.VOICE]
        assert (cell.state, cell.reason) == (CellState.NOT_APPLICABLE, "Plex only")


@pytest.mark.parametrize("enabled", [True, False])
def test_a_photo_library_counts_previews_and_marks_the_rest_movies_and_tv_only(enabled):
    cfg = _cfg(
        libraries=[_lib("5", "Phone", "photo", enabled=enabled)],
        markers={**_MARKERS_ON, "library_ids": ["5"]},
        loudness={"enabled": True, "library_ids": ["5"]},
        voice={"enabled": True, "library_ids": ["5"]},
        output={"chapter_thumbnails": True},
    )

    features = library_scopes(cfg)[0].features

    if enabled:
        assert features[Feature.PREVIEWS] is None
    else:
        assert features[Feature.PREVIEWS].state == CellState.OFF
    for feature in (Feature.CHAPTERS, Feature.INTRO, Feature.CREDITS, Feature.LOUDNESS, Feature.VOICE):
        assert features[feature].state == CellState.NOT_APPLICABLE, feature
        assert features[feature].reason == "Movies and TV only"
