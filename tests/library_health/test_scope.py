"""Tests for library_health.scope."""

import pytest

from media_preview_generator.config.paths import is_path_excluded
from media_preview_generator.library_health.models import Cell, CellState, Feature
from media_preview_generator.library_health.scope import excluded, library_scopes, name_folders, outside_folders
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


def _folder_lib(lib_id, name, kind, *folders) -> Library:
    return Library(id=lib_id, name=name, remote_paths=folders, enabled=True, kind=kind)


def test_outside_folders_follows_each_features_libraries():
    libraries = [
        _folder_lib("1", "TV", "show", "/srv/tv"),
        _folder_lib("2", "Kids", "show", "/srv/kids"),
        _folder_lib("3", "Anime", "show", "/srv/anime"),
        _folder_lib("4", "Blank", "show", "", "  "),
    ]
    cfg = _cfg(
        libraries=libraries,
        markers={**_MARKERS_ON, "library_ids": ["1", "4"]},
        loudness={"enabled": True, "library_ids": ["1", "2", "4"]},
        voice={"enabled": False, "library_ids": None},
        path_mappings=[{"remote_prefix": "/srv", "local_prefix": "/media"}],
    )
    tv, kids, anime, new = "/media/tv/a.mkv", "/media/kids/b.mkv", "/media/anime/c.mkv", "/elsewhere/d.mkv"

    outside = outside_folders(cfg, [tv, kids, anime, new])

    assert outside == {
        Feature.LOUDNESS: {anime, new},  # Kids is chosen for loudness, Anime isn't
        Feature.VOICE: {tv, kids, anime, new},  # off: no library of it covers anything
        Feature.INTRO: {kids, anime, new},
        Feature.CREDITS: {kids, anime, new},
    }


@pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
def test_outside_folders_has_no_audio_features_outside_plex(server_type):
    cfg = _cfg(
        server_type,
        [_folder_lib("1", "TV", "show", "/media/tv")],
        markers={"enabled": True, "library_ids": None},
    )

    assert outside_folders(cfg, ["/media/tv/a.mkv", "/new/b.mkv"]) == {
        Feature.INTRO: {"/new/b.mkv"},
        Feature.CREDITS: {"/new/b.mkv"},
    }


def _saved(*folders, **kwargs) -> ServerConfig:
    return _cfg(libraries=[_folder_lib("1", "TV", "show", *folders)], **kwargs)


def test_name_folders_names_each_side_of_a_drive_path_and_a_slash_path():
    paths = ["E:\\Films\\a.mkv", "/data/new/b.mkv"]

    assert name_folders(_saved("/data/media/tv"), paths) == (("/data/new", "E:/Films"), False)


def test_name_folders_never_names_a_folder_that_holds_a_saved_library():
    # The saved library is off in this app and reached through a path mapping: excluding it would still lose it.
    library = Library(id="1", name="TV", remote_paths=("/srv/tv",), enabled=False, kind="show")
    cfg = _cfg(libraries=[library], path_mappings=[{"remote_prefix": "/srv", "local_prefix": "/data/media"}])
    paths = ["/data/media/new1/a.mkv", "/data/media/new1/b.mkv", "/data/media/new2/c.mkv"]

    assert name_folders(cfg, paths) == (("/data/media/new1", "/data/media/new2"), False)


def test_name_folders_keeps_a_network_shares_prefix():
    paths = ["\\\\nas\\share\\New\\a.mkv"]

    assert name_folders(_saved("//nas/share/TV"), paths) == (("//nas/share/New",), False)


def test_name_folders_names_the_one_folder_all_the_files_are_under():
    paths = ["/media/.trailer-clips/films/A/a.mkv", "/media/.trailer-clips/films/B/b.mkv"]

    assert name_folders(_saved("/media/films"), paths) == (("/media/.trailer-clips/films",), False)


def test_name_folders_of_more_than_three_gives_the_three_with_most_files():
    paths = ["/z/1.mkv", "/z/2.mkv", "/c/3.mkv", "/b/4.mkv", "/a/5.mkv"]

    assert name_folders(_saved("/media"), paths) == (("/z", "/a", "/b"), True)
    assert name_folders(_saved("/media"), paths[:4]) == (("/z", "/b", "/c"), False)


def test_name_folders_leaves_out_a_file_directly_in_a_folder_holding_a_library():
    assert name_folders(_saved("/data/media/tv"), ["/data/media/loose.mkv"]) == ((), True)
    assert name_folders(_saved("/data/media/tv"), ["/data/media/loose.mkv", "/data/media/new/a.mkv"]) == (
        ("/data/media/new",),
        True,
    )


def test_name_folders_of_one_file_is_its_own_folder():
    assert name_folders(_saved("/media"), ["/data/new/Show/Season 1/e.mkv"]) == (("/data/new/Show/Season 1",), False)


def test_name_folders_of_nothing_is_empty():
    assert name_folders(_saved("/media"), []) == ((), False)


def test_name_folders_never_names_a_folder_inside_a_saved_library():
    # Outside for one feature's libraries can still be inside another library's folder.
    assert name_folders(_saved("/data/movies", "/data/uhd"), ["/data/movies/4k/a.mkv"]) == ((), True)


@pytest.mark.parametrize("space", [" ", "\u00a0"], ids=["space", "non-breaking-space"])
def test_name_folders_never_names_a_folder_a_rule_would_strip_to_a_saved_one(space):
    cfg = _saved("/data/tv")
    twin = f"/data/tv{space}"

    assert name_folders(cfg, [f"{twin}/a.mkv"]) == ((), True)
    assert name_folders(cfg, [f"{twin}/A/a.mkv", f"{twin}/B/b.mkv"]) == ((), True)


def test_name_folders_is_not_fooled_by_a_saved_folder_with_a_short_name():
    paths = ["/media/new/a.mkv", "/media/new2/b.mkv"]

    assert name_folders(_saved("/media/x"), paths) == (("/media/new", "/media/new2"), False)


def test_name_folders_never_names_a_folder_with_a_run_of_spaces():
    # The tooltip shows one space, and that folder is the saved library.
    assert name_folders(_saved("/data/My Shows"), ["/data/My  Shows/a.mkv"]) == ((), True)


def test_name_folders_never_names_a_folder_under_a_saved_name_ending_in_a_space():
    libraries = [_folder_lib("1", "TV", "show", "/data/tv ")]
    cfg = _cfg(libraries=libraries, markers={**_MARKERS_ON, "library_ids": []})

    assert name_folders(cfg, ["/data/tv /sub/a.mkv"]) == ((), True)


@pytest.mark.parametrize("name", ["new ", " new", "new\u00a0", "a \u00a0b"])
def test_name_folders_never_names_a_folder_whose_spaces_cant_be_retyped(name):
    assert name_folders(_saved("/media"), [f"/data/{name}/a.mkv"]) == ((), True)


_AWKWARD = [
    # (saved folders as the server has them, path mappings, the same folders as this app sees them, files, named)
    (
        ["E:\\Films"],
        [],
        ["E:/Films"],
        ["E:\\Films\\4k\\a.mkv", "E:\\New\\b.mkv", "F:\\c.mkv"],
        (("E:/New",), True),
    ),
    (
        ["\\\\nas\\share\\TV"],
        [],
        ["//nas/share/TV"],
        ["//nas/share/New/a.mkv", "//nas/share/TV/x/b.mkv"],
        (("//nas/share/New",), True),
    ),
    (
        ["/data/tv/"],
        [],
        ["/data/tv"],
        ["/data/tv-new/a.mkv", "/data/tv /b.mkv", "/data/loose.mkv"],
        (("/data/tv-new",), True),
    ),
    (
        ["/srv/tv"],
        [{"remote_prefix": "/srv", "local_prefix": "/data/media"}],
        ["/data/media/tv"],
        ["/data/media/new/a.mkv", "/data/media/loose.mkv"],
        (("/data/media/new",), True),
    ),
    (
        ["/data/movies", "/data/uhd"],
        [],
        ["/data/movies", "/data/uhd"],
        ["/data/movies/4k/a.mkv", "/other/b.mkv"],
        (("/other",), True),
    ),
    (["/"], [], ["/"], ["/data/new/a.mkv"], ((), True)),
    (
        ["/data/tv"],
        [],
        ["/data/tv"],
        ["E:\\Films\\a.mkv", "/data/new/b.mkv", "relative/c.mkv"],
        (("/data/new", "E:/Films", "relative"), False),
    ),
]


@pytest.mark.parametrize(("remote", "mappings", "local", "files", "named"), _AWKWARD)
def test_no_named_folder_typed_into_exclude_paths_reaches_a_saved_folder(remote, mappings, local, files, named):
    cfg = _saved(*remote, path_mappings=mappings)

    folders, more = name_folders(cfg, files)

    assert (folders, more) == named

    for folder in folders:
        rule = [{"value": folder, "type": "path"}]
        assert any(is_path_excluded(file, rule) for file in files), folder
        for saved in local:
            assert not is_path_excluded(f"{saved.rstrip('/')}/x", rule), (folder, saved)
            # A rule of "/" matches nothing, yet every folder is inside a library saved as "/".
            assert saved != "/" and not is_path_excluded(f"{folder}/x", [{"value": saved, "type": "path"}]), (
                folder,
                saved,
            )
