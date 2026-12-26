"""Which libraries and files Intro & Credits goes to on each server (the one ownership rule)."""

import pytest

from media_preview_generator.markers import ownership
from media_preview_generator.servers.base import PHOTO_LIBRARY_KIND, Library, ServerType
from media_preview_generator.servers.ownership import OwnershipMatch
from tests.markers.fakes import FakeRegistry, server_config

PLEX_OFF_UNCONFIRMED = {"enabled": True}  # Plex needs the database-write confirmation before markers are on
TV = Library("tv", "TV Shows", ("/media/tv",))
PATH = "/media/tv/Show/Season 01/S01E01.mkv"


def _ids(matches):
    return {sid: [m.library_id for m in found] for sid, found in matches.items()}


class TestMarkerLibraries:
    def test_libraries_follow_the_markers_selection_not_the_preview_opt_in(self):
        cfg = server_config(
            "jf-1",
            ServerType.JELLYFIN,
            libraries=[
                Library("tv", "TV Shows", ("/media/tv",), enabled=False),
                Library("sports", "Sports", ("/media/sports",)),
                Library("matches", "Match Day", ("/media/matches",), kind="sports"),
                Library("family", "Family", ("/media/family",), kind=PHOTO_LIBRARY_KIND),
                Library("movies", "Movies", ("/media/movies",)),
            ],
        )
        assert [lib.id for lib in ownership.marker_libraries(cfg)] == ["tv", "movies"]

    def test_explicit_markers_library_ids_are_taken_literally(self):
        cfg = server_config(
            "jf-1",
            ServerType.JELLYFIN,
            markers={"enabled": True, "library_ids": ["sports", "family"]},
            libraries=[
                TV,
                Library("sports", "Sports", ("/media/sports",)),
                Library("family", "Family", ("/media/family",), kind=PHOTO_LIBRARY_KIND),
            ],
        )
        assert [lib.id for lib in ownership.marker_libraries(cfg)] == ["sports"]

    @pytest.mark.parametrize(
        ("stype", "markers"), [(ServerType.JELLYFIN, {"enabled": False}), (ServerType.PLEX, PLEX_OFF_UNCONFIRMED)]
    )
    def test_server_with_markers_off_has_no_marker_libraries(self, stype, markers):
        assert ownership.marker_libraries(server_config("s-1", stype, markers=markers)) == []


class TestMarkerMatches:
    @pytest.mark.parametrize("stype", [ServerType.PLEX, ServerType.EMBY, ServerType.JELLYFIN])
    def test_every_server_type_with_markers_on_matches_its_library(self, stype):
        cfg = server_config("s-1", stype, libraries=[TV])
        matches = ownership.marker_matches(PATH, [cfg])
        assert _ids(matches) == {"s-1": ["tv"]}
        match = matches["s-1"][0]
        assert (match.server_id, match.library_name) == ("s-1", "TV Shows")

    @pytest.mark.parametrize(
        "cfg",
        [
            server_config("jf-1", ServerType.JELLYFIN, libraries=[TV], enabled=False),
            server_config("jf-1", ServerType.JELLYFIN, libraries=[TV], markers={"enabled": False}),
            server_config("plex-1", ServerType.PLEX, libraries=[TV], markers=PLEX_OFF_UNCONFIRMED),
            server_config("jf-1", ServerType.JELLYFIN, libraries=[TV], markers={"enabled": True, "library_ids": ["x"]}),
            server_config("jf-1", ServerType.JELLYFIN, libraries=[Library("tv", "Sports", ("/media/tv",))]),
            server_config(
                "jf-1", ServerType.JELLYFIN, libraries=[Library("tv", "Match Day", ("/media/tv",), kind="sports")]
            ),
            server_config(
                "jf-1", ServerType.JELLYFIN, libraries=[TV], exclude_paths=[{"type": "path", "value": "/media/tv/Show"}]
            ),
            server_config(
                "jf-1", ServerType.JELLYFIN, libraries=[TV], exclude_paths=[{"type": "regex", "value": r"S01E0\d"}]
            ),
            server_config("jf-1", ServerType.JELLYFIN, libraries=[Library("m", "Movies", ("/media/movies",))]),
        ],
        ids=[
            "server-off",
            "markers-off",
            "plex-unconfirmed",
            "not-selected",
            "sports",
            "sports-kind",
            "excluded",
            "regex",
            "no-lib",
        ],
    )
    def test_server_that_wont_take_markers_for_the_file_has_no_match(self, cfg):
        assert ownership.marker_matches(PATH, [cfg]) == {}

    def test_every_covering_library_is_listed(self):
        cfg = server_config(
            "jf-1",
            ServerType.JELLYFIN,
            libraries=[Library("hd", "TV", ("/media/tv",)), Library("4k", "TV 4K", ("/media/tv/Show",))],
        )
        assert _ids(ownership.marker_matches(PATH, [cfg])) == {"jf-1": ["hd", "4k"]}

    @pytest.mark.parametrize(
        ("libraries", "library_ids", "expected"),
        [
            ([Library("1", "TV Shows", ("/media",), enabled=False)], ["1"], ["1"]),
            ([Library("1", "TV Shows", ("/media",), enabled=False)], None, ["1"]),
            ([Library("1", "Media", ("/media",)), Library("2", "TV", ("/media/tv",))], ["2"], ["2"]),
            ([Library("1", "Media", ("/media",)), Library("2", "TV", ("/media/tv",))], ["1"], ["1"]),
            ([Library("1", "Media", ("/media",)), Library("2", "TV", ("/media/tv",))], ["3"], []),
            ([Library("1", "Sports", ("/media",)), Library("2", "TV", ("/media/tv",))], None, ["2"]),
            ([Library("1", "Sports", ("/media",)), Library("2", "Sports Extra", ("/media/tv",))], None, []),
            ([Library("1", "Sports", ("/media/tv",))], ["1"], ["1"]),
        ],
        ids=[
            "previews-off-ticked",
            "previews-off-default",
            "overlapping-inner-ticked",
            "overlapping-outer-ticked",
            "overlapping-none-ticked",
            "sports-overlapping-normal",
            "sports-only",
            "sports-chosen",
        ],
    )
    def test_every_matching_library_counts_then_the_markers_selection_decides(self, libraries, library_ids, expected):
        cfg = server_config("plex-1", ServerType.PLEX, libraries=libraries)
        cfg.markers["library_ids"] = library_ids
        assert _ids(ownership.marker_matches(PATH, [cfg])) == ({"plex-1": expected} if expected else {})

    def test_server_paths_are_mapped_to_local_paths(self):
        cfg = server_config(
            "jf-1",
            ServerType.JELLYFIN,
            libraries=[Library("tv", "TV", ("/jf/tv",))],
        )
        cfg.path_mappings = [{"remote_prefix": "/jf", "local_prefix": "/media"}]
        assert _ids(ownership.marker_matches(PATH, [cfg])) == {"jf-1": ["tv"]}

    def test_several_servers_are_kept_in_order_and_others_left_out(self):
        configs = [
            server_config("jf-1", ServerType.JELLYFIN, libraries=[TV]),
            server_config("emby-1", ServerType.EMBY, libraries=[TV], markers={"enabled": False}),
            server_config("plex-1", ServerType.PLEX, libraries=[TV]),
        ]
        assert list(ownership.marker_matches(PATH, configs)) == ["jf-1", "plex-1"]


def test_many_files_at_once_get_the_same_answer_as_one_at_a_time():
    """The two work out a library's folders apart, so they are held to each other here."""
    jellyfin = server_config(
        "jf-1",
        ServerType.JELLYFIN,
        libraries=[Library("tv", "TV", ("/jf/tv", " ")), Library("sp", "Sports", ("/jf/sports",))],
        exclude_paths=[{"type": "path", "value": "/media/tv/Hidden"}, {"type": "regex", "value": r"sample"}],
    )
    jellyfin.path_mappings = [{"remote_prefix": "/jf", "local_prefix": "/media"}]
    configs = [
        jellyfin,
        server_config("plex-1", ServerType.PLEX, libraries=[Library("h", "Kept", ("/media/tv/Hidden/Kept",))]),
        server_config("emby-1", ServerType.EMBY, libraries=[Library("a", "All", ("/media",))], enabled=False),
        server_config(
            "emby-2", ServerType.EMBY, libraries=[Library("a", "All", ("/media",))], markers={"enabled": False}
        ),
    ]
    held = {
        "/media/tv/Show/a.mkv",
        "/media/tv/Show/b.mkv",
        "/media/tv/a.mkv",
        "/media/tv/Hidden/Kept/a.mkv",
    }
    left_out = {
        "/media/tv/Show/sample.mkv",
        "/media/tv/Hidden/a.mkv",
        "/media/tv-old/a.mkv",
        "/media/sports/a.mkv",
        "/media/movies/a.mkv",
        "/jf/tv/a.mkv",
    }

    assert ownership.paths_with_markers(held | left_out, configs) == held
    assert {path for path in held | left_out if ownership.marker_matches(path, configs)} == held


class TestOwningServers:
    """The servers whose libraries hold a file: where markers are read from and, when allowed, published to."""

    def test_every_enabled_server_with_a_covering_library_whatever_its_markers_settings(self):
        configs = {
            "jf-1": server_config("jf-1", ServerType.JELLYFIN, libraries=[TV], markers={"enabled": False}),
            "off-1": server_config("off-1", ServerType.EMBY, libraries=[TV], enabled=False),
            "plex-1": server_config(
                "plex-1",
                ServerType.PLEX,
                libraries=[
                    Library("hd", "TV", ("/media/tv",), enabled=False),
                    Library("4k", "4K", ("/media/tv/Show",)),
                ],
                markers=PLEX_OFF_UNCONFIRMED,
            ),
            "movies-1": server_config("movies-1", ServerType.EMBY, libraries=[Library("m", "M", ("/media/movies",))]),
        }
        registry = FakeRegistry(configs)
        owners = ownership.owning_servers(PATH, registry)
        assert [(cfg.id, server, [m.library_id for m in matches]) for cfg, server, matches in owners] == [
            ("jf-1", registry.get("jf-1"), ["tv"]),
            ("plex-1", registry.get("plex-1"), ["hd", "4k"]),
        ]

    @pytest.mark.parametrize("excluded", ["path", "regex"])
    def test_an_excluded_path_has_no_owner_there(self, excluded):
        rule = {"type": "path", "value": "/media/tv/Show"} if excluded == "path" else {"type": "regex", "value": "S01"}
        registry = FakeRegistry(
            {
                "jf-1": server_config("jf-1", ServerType.JELLYFIN, libraries=[TV], exclude_paths=[rule]),
                "plex-1": server_config("plex-1", ServerType.PLEX, libraries=[TV]),
            }
        )
        assert [cfg.id for cfg, _server, _matches in ownership.owning_servers(PATH, registry)] == ["plex-1"]

    def test_a_server_whose_client_could_not_be_built_is_not_an_owner(self):
        registry = FakeRegistry({"jf-1": server_config("jf-1", ServerType.JELLYFIN, libraries=[TV])})
        registry.servers_by_id["jf-1"] = None
        assert ownership.owning_servers(PATH, registry) == []

    def test_a_config_the_registry_no_longer_has_is_not_an_owner(self):
        registry = FakeRegistry({"jf-1": server_config("jf-1", ServerType.JELLYFIN, libraries=[TV])})
        registry.get_config = lambda sid: None
        assert ownership.owning_servers(PATH, registry) == []


class TestAllowedMatches:
    def test_filters_a_given_list_in_order_and_reads_each_kind_by_library_id(self):
        libraries = [
            Library("b", "TV B", ("/media/tv",)),
            Library("sp", "Match Day", ("/media/tv",), kind="sports"),
            Library("ph", "Family", ("/media/tv",), kind=PHOTO_LIBRARY_KIND),
            Library("a", "TV A", ("/media/tv",)),
        ]
        cfg = server_config("jf-1", ServerType.JELLYFIN, libraries=libraries)
        matches = [OwnershipMatch("jf-1", lib.id, lib.name, "/media/tv") for lib in libraries]
        assert [m.library_id for m in ownership.allowed_matches(cfg, matches)] == ["b", "a"]
