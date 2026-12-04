"""read_server_markers: markers already on Plex/Jellyfin/Emby as agreement evidence."""

from __future__ import annotations

from unittest.mock import MagicMock, create_autospec

import pytest

from media_preview_generator.markers.models import Candidate, MarkerType, Source
from media_preview_generator.markers.sources.server_markers import (
    imported_detail,
    importer_database,
    importer_plugin,
    read_server_markers,
)
from media_preview_generator.servers.base import ServerConfig, ServerType
from media_preview_generator.servers.emby import NOTHING_STORED, EmbyServer
from media_preview_generator.servers.jellyfin import JellyfinServer
from media_preview_generator.servers.plex import PlexServer

T = MarkerType


def _cfg(t):
    return ServerConfig(id=f"{t.value}-1", type=t, name="x", enabled=True, url="http://x", auth={})


def _src(t, start, end, origin):
    return Candidate(t, start, end, Source.SERVER_MARKERS, origin=origin)


class TestPlex:
    # Plex can't tell our markers from its own, so include_ours changes nothing; callers decide whether to read.
    @pytest.mark.parametrize("include_ours", [False, True])
    def test_final_credits_run_to_end(self, include_ours):
        server = create_autospec(PlexServer, instance=True)
        server.get_markers.return_value = [
            {"type": "intro", "start_ms": 990, "end_ms": 29306, "final": False},
            {"type": "credits", "start_ms": 1156521, "end_ms": 1186521, "final": False},
            {"type": "credits", "start_ms": 1294044, "end_ms": 1322272, "final": True},
        ]
        assert read_server_markers(server, _cfg(ServerType.PLEX), "7", include_ours=include_ours) == [
            _src(T.INTRO, 990, 29306, "plex-1"),
            _src(T.CREDITS, 1156521, 1186521, "plex-1"),
            _src(T.CREDITS, 1294044, None, "plex-1"),
        ]
        # Evidence is unknown while the library hides a type; what clients see is what Plex serves.
        server.get_markers.assert_called_once_with("7", unknown_if_hidden=not include_ours)

    def test_final_flag_only_changes_credits(self):
        # "Runs to the end" only means something for credits; an intro keeps its end whatever the flag says.
        server = create_autospec(PlexServer, instance=True)
        server.get_markers.return_value = [{"type": "intro", "start_ms": 5, "end_ms": 30_000, "final": True}]
        assert read_server_markers(server, _cfg(ServerType.PLEX), "7") == [_src(T.INTRO, 5, 30_000, "plex-1")]

    def test_other_marker_types_are_ignored(self):
        server = create_autospec(PlexServer, instance=True)
        server.get_markers.return_value = [
            {"type": "commercial", "start_ms": 1, "end_ms": 5000, "final": False},
            {"type": "credits", "start_ms": 10, "end_ms": 20, "final": False},
        ]
        assert read_server_markers(server, _cfg(ServerType.PLEX), "7") == [_src(T.CREDITS, 10, 20, "plex-1")]

    def test_no_markers_is_empty(self):
        server = create_autospec(PlexServer, instance=True)
        server.get_markers.return_value = []
        assert read_server_markers(server, _cfg(ServerType.PLEX), "7") == []

    def test_read_failure_is_none(self):
        server = create_autospec(PlexServer, instance=True)
        server.get_markers.return_value = None
        assert read_server_markers(server, _cfg(ServerType.PLEX), "7") is None


class TestPlexLibraryHidingMarkers:
    """Plex serves no marker of a type, ours included, while the item's library has its own setting for that type off
    (``enableIntroMarkerGeneration`` / ``enableCreditsMarkerGeneration``). Its empty answer then says nothing, so the
    evidence read is unknown (None), never "none there" ([]).

    Driven through a real ``PlexServer`` with only its connection mocked, so the library read is the one the job makes.
    """

    ITEM = (
        '<MediaContainer librarySectionID="2"><Video ratingKey="7" librarySectionID="2">{markers}</Video>'
        "</MediaContainer>"
    )
    INTRO_XML = '<Marker type="intro" startTimeOffset="990" endTimeOffset="29306"/>'

    @staticmethod
    def _plex(markers_xml: str, intro: str, credits: str):
        import xml.etree.ElementTree as ET
        from unittest.mock import patch

        server = PlexServer(_cfg(ServerType.PLEX))
        conn = MagicMock()

        def query(path, **_kwargs):
            if path.startswith("/library/metadata/"):
                return ET.fromstring(TestPlexLibraryHidingMarkers.ITEM.format(markers=markers_xml))
            assert path == "/library/sections/2/prefs"
            return ET.fromstring(
                f'<MediaContainer><Setting id="enableIntroMarkerGeneration" value="{intro}"/>'
                f'<Setting id="enableCreditsMarkerGeneration" value="{credits}"/></MediaContainer>'
            )

        conn.query.side_effect = query
        return server, patch.object(PlexServer, "_connect", return_value=conn)

    @pytest.mark.parametrize(("intro", "credits"), [("0", "1"), ("1", "0"), ("0", "0")])
    def test_a_setting_off_is_unknown_not_none(self, intro, credits):
        server, connected = self._plex("", intro, credits)
        with connected:
            assert read_server_markers(server, _cfg(ServerType.PLEX), "7") is None

    def test_a_setting_off_hides_markers_plex_does_have(self):
        server, connected = self._plex(self.INTRO_XML, "1", "0")
        with connected:
            assert read_server_markers(server, _cfg(ServerType.PLEX), "7", duration_ms=None) is None

    def test_settings_on_and_no_markers_is_none_there(self):
        server, connected = self._plex("", "1", "1")
        with connected:
            assert read_server_markers(server, _cfg(ServerType.PLEX), "7") == []

    def test_settings_on_returns_the_markers(self):
        server, connected = self._plex(self.INTRO_XML, "1", "1")
        with connected:
            assert read_server_markers(server, _cfg(ServerType.PLEX), "7") == [_src(T.INTRO, 990, 29306, "plex-1")]

    def test_what_clients_see_is_what_plex_serves(self):
        # The Inspector: with the setting off, clients really do see no marker.
        server, connected = self._plex("", "0", "0")
        with connected:
            assert read_server_markers(server, _cfg(ServerType.PLEX), "7", include_ours=True) == []


class TestItemWideMarkersOfOtherVersions:
    """Plex serves one marker set per item: with ``duration_ms`` (evidence), an item holding another cut of the file
    gives no evidence (None), since its markers may describe that cut. Emby keeps each version's markers on its own
    item, so its markers always describe the item's own cut and it has no version check."""

    INTRO = [{"type": "intro", "start_ms": 24_500, "end_ms": 113_900, "final": False}]
    EMBY_INTRO = [
        {"marker_type": "IntroStart", "start_ms": 24_500, "name": ""},
        {"marker_type": "IntroEnd", "start_ms": 113_900, "name": ""},
    ]

    @staticmethod
    def _server(stype, markers, durations=None):
        if stype is ServerType.PLEX:
            server = create_autospec(PlexServer, instance=True)
            server.get_markers.return_value = markers
            server.get_part_durations.return_value = durations
            return server
        server = create_autospec(EmbyServer, instance=True)
        server.get_chapter_markers.return_value = markers
        server.get_emby_marker_state.return_value = NOTHING_STORED
        return server

    VERSIONS = [
        pytest.param([1_444_574], True, id="one-version"),
        pytest.param([], True, id="no-version-listed"),
        pytest.param([1_444_574, 1_446_574], True, id="two-versions-same-cut-2s"),
        pytest.param([1_442_573, 1_444_574], False, id="two-versions-2001ms-apart"),
        pytest.param([1_444_574, 1_384_574], False, id="web-and-bluray-60s-apart"),
        pytest.param([1_444_574, None], False, id="a-version-without-duration"),
        pytest.param(None, False, id="versions-unreadable"),
    ]

    @pytest.mark.parametrize(("durations", "evidence"), VERSIONS)
    def test_plex_markers_count_only_when_every_version_is_this_cut(self, durations, evidence):
        server = self._server(ServerType.PLEX, self.INTRO, durations)
        found = read_server_markers(server, _cfg(ServerType.PLEX), "777", duration_ms=1_444_574)
        assert found == ([_src(T.INTRO, 24_500, 113_900, "plex-1")] if evidence else None)
        server.get_part_durations.assert_called_once_with("777")

    def test_emby_markers_are_the_items_own_with_a_duration_given(self):
        server = self._server(ServerType.EMBY, self.EMBY_INTRO)
        found = read_server_markers(server, _cfg(ServerType.EMBY), "777", duration_ms=1_444_574)
        assert found == [_src(T.INTRO, 24_500, 113_900, "emby-1")]

    @pytest.mark.parametrize("stype", [ServerType.PLEX, ServerType.EMBY], ids=lambda t: t.value)
    def test_no_markers_needs_no_version_check(self, stype):
        server = self._server(stype, [])
        assert read_server_markers(server, _cfg(stype), "777", duration_ms=1_444_574) == []
        if stype is ServerType.PLEX:  # Emby has no version check to skip
            server.get_part_durations.assert_not_called()

    @pytest.mark.parametrize("stype", [ServerType.PLEX, ServerType.EMBY], ids=lambda t: t.value)
    def test_what_clients_see_ignores_versions(self, stype):
        # The Inspector shows the server's real state, whatever cut it belongs to.
        markers = self.INTRO if stype is ServerType.PLEX else self.EMBY_INTRO
        server = self._server(stype, markers)
        found = read_server_markers(server, _cfg(stype), "777", include_ours=True)
        assert found == [_src(T.INTRO, 24_500, 113_900, f"{stype.value}-1")]
        if stype is ServerType.PLEX:  # Emby has no version check to skip
            server.get_part_durations.assert_not_called()

    def test_jellyfin_segments_are_per_version_and_need_no_check(self):
        server = create_autospec(JellyfinServer, instance=True)
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": 245_000_000, "EndTicks": 1_139_000_000}
        ]
        server.get_bridge_markers.return_value = []
        found = read_server_markers(server, _cfg(ServerType.JELLYFIN), "bd", duration_ms=1_444_574)
        assert found == [_src(T.INTRO, 24_500, 113_900, "jellyfin-1")]


class TestImporterPlugins:
    @pytest.mark.parametrize(
        ("names", "importer"),
        [
            (["TheIntroDB"], "TheIntroDB"),
            (["Media Preview Bridge", "IntroDB"], "IntroDB"),
            (["Intro DB Segments"], "Intro DB Segments"),
            (["SkipDB"], "SkipDB"),
            (["AniSkip"], "AniSkip"),
            (["Ani-Skip Segments", "Trakt", "TheIntroDB"], "Ani-Skip Segments, TheIntroDB"),
            # Intro Skipper fingerprints the server's own files: local detection, not a crowd database
            (["Intro Skipper"], None),
            (["Media Preview Bridge", "Trakt", "Chapter Segments Provider"], None),
            ([], None),
        ],
    )
    def test_importer_plugin_names(self, names, importer):
        assert importer_plugin(names) == importer

    def test_imported_detail_names_the_plugin(self):
        assert imported_detail("TheIntroDB") == (
            "Markers on this server look imported from TheIntroDB; not a second opinion for that database"
        )

    @pytest.mark.parametrize(
        ("names", "database"),
        [
            (["TheIntroDB"], "introdb"),
            (["IntroDB"], "introdb"),
            (["Intro DB Segments"], "introdb"),
            (["SkipDB"], "skipdb"),
            (["Skip-DB Importer"], "skipdb"),
            (["AniSkip"], "aniskip"),
            (["Ani-Skip Segments"], "aniskip"),
            (["IntroDB", "TheIntroDB"], "introdb"),
            # importers of two databases: the server's markers could be a copy of either
            (["SkipDB", "TheIntroDB"], ""),
            (["Ani-Skip Segments", "SkipDB"], ""),
        ],
    )
    def test_importer_database_from_the_names_and_from_the_stored_detail(self, names, database):
        plugins = importer_plugin(names)
        assert importer_database(plugins) == database
        assert importer_database(imported_detail(plugins)) == database

    @pytest.mark.parametrize("text", ["", "Intro Skipper", "imported", "Chapter Segments Provider"])
    def test_importer_database_is_unknown_without_a_database_name(self, text):
        assert importer_database(text) == ""


class TestJellyfin:
    @pytest.mark.parametrize(
        "kwargs", [pytest.param({}, id="default"), pytest.param({"include_ours": False}, id="false")]
    )
    def test_excludes_our_own_segments(self, kwargs):
        server = create_autospec(JellyfinServer, instance=True)
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": 1_267_710_000, "EndTicks": 1_570_680_000},
            {"Type": "Outro", "StartTicks": 12_950_000_000, "EndTicks": 13_214_720_000},
            {"Type": "Commercial", "StartTicks": 1, "EndTicks": 2},
        ]
        server.get_bridge_markers.return_value = [
            {"type": "Intro", "startTicks": 1_267_710_000, "endTicks": 1_570_680_000}
        ]
        assert read_server_markers(server, _cfg(ServerType.JELLYFIN), "abc", **kwargs) == [
            _src(T.CREDITS, 1_295_000, 1_321_472, "jellyfin-1")
        ]
        server.get_media_segments.assert_called_once_with("abc")
        server.get_bridge_markers.assert_called_once_with("abc")

    def test_include_ours_returns_everything_jellyfin_serves(self):
        # What clients see now (the Inspector's "current"), ours included; the plugin store isn't consulted.
        server = create_autospec(JellyfinServer, instance=True)
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": 1_267_710_000, "EndTicks": 1_570_680_000},
            {"Type": "Outro", "StartTicks": 12_950_000_000, "EndTicks": 13_214_720_000},
            {"Type": "Commercial", "StartTicks": 1, "EndTicks": 2},
        ]
        server.get_bridge_markers.return_value = None
        assert read_server_markers(server, _cfg(ServerType.JELLYFIN), "abc", include_ours=True) == [
            _src(T.INTRO, 126_771, 157_068, "jellyfin-1"),
            _src(T.CREDITS, 1_295_000, 1_321_472, "jellyfin-1"),
        ]
        server.get_media_segments.assert_called_once_with("abc")
        server.get_bridge_markers.assert_not_called()

    def test_include_ours_segments_read_failure_is_none(self):
        server = create_autospec(JellyfinServer, instance=True)
        server.get_media_segments.return_value = None
        assert read_server_markers(server, _cfg(ServerType.JELLYFIN), "abc", include_ours=True) is None

    @pytest.mark.parametrize(
        "ours",
        [
            pytest.param({"type": "Outro", "startTicks": 1_267_710_000, "endTicks": 1_570_680_000}, id="other-type"),
            pytest.param({"type": "Intro", "startTicks": 1_267_700_000, "endTicks": 1_570_680_000}, id="other-start"),
            pytest.param({"type": "Intro", "startTicks": 1_267_710_000, "endTicks": 1_570_690_000}, id="other-end"),
        ],
    )
    def test_only_an_exact_match_is_ours(self, ours):
        server = create_autospec(JellyfinServer, instance=True)
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": 1_267_710_000, "EndTicks": 1_570_680_000}
        ]
        server.get_bridge_markers.return_value = [ours]
        assert read_server_markers(server, _cfg(ServerType.JELLYFIN), "abc") == [
            _src(T.INTRO, 126_771, 157_068, "jellyfin-1")
        ]

    def test_all_four_types_from_other_providers(self):
        server = create_autospec(JellyfinServer, instance=True)
        server.get_media_segments.return_value = [
            {"Type": "Recap", "StartTicks": 0, "EndTicks": 100_000},
            {"Type": "Intro", "StartTicks": 200_000, "EndTicks": 300_000},
            {"Type": "Outro", "StartTicks": 400_000, "EndTicks": 500_000},
            {"Type": "Preview", "StartTicks": 600_000, "EndTicks": 700_000},
            {"Type": "Intro", "StartTicks": None, "EndTicks": 300_000},
        ]
        server.get_bridge_markers.return_value = []
        assert read_server_markers(server, _cfg(ServerType.JELLYFIN), "abc") == [
            _src(T.RECAP, 0, 10, "jellyfin-1"),
            _src(T.INTRO, 20, 30, "jellyfin-1"),
            _src(T.CREDITS, 40, 50, "jellyfin-1"),
            _src(T.PREVIEW, 60, 70, "jellyfin-1"),
        ]

    @pytest.mark.parametrize(
        "rows",
        [
            pytest.param([], id="no-segments"),
            pytest.param(
                [{"Type": "Commercial", "StartTicks": 1, "EndTicks": 2}, {"Type": "Intro", "StartTicks": None}],
                id="none-of-our-types",
            ),
        ],
    )
    def test_nothing_to_compare_skips_the_store_read(self, rows):
        server = create_autospec(JellyfinServer, instance=True)
        server.get_media_segments.return_value = rows
        server.get_bridge_markers.return_value = None
        assert read_server_markers(server, _cfg(ServerType.JELLYFIN), "abc") == []
        server.get_bridge_markers.assert_not_called()

    def test_segments_read_failure_is_none(self):
        server = create_autospec(JellyfinServer, instance=True)
        server.get_media_segments.return_value = None
        server.get_bridge_markers.return_value = []
        assert read_server_markers(server, _cfg(ServerType.JELLYFIN), "abc") is None

    def test_unknown_own_segments_is_none(self):
        # Without knowing what we stored, our own published markers could come back as "independent" agreement.
        server = create_autospec(JellyfinServer, instance=True)
        server.get_media_segments.return_value = [
            {"Type": "Intro", "StartTicks": 1_267_710_000, "EndTicks": 1_570_680_000}
        ]
        server.get_bridge_markers.return_value = None
        assert read_server_markers(server, _cfg(ServerType.JELLYFIN), "abc") is None


BRIDGE_INSTALLED = {"installed": True, "version": "1.0.0.0", "features": ["markers"]}
NO_BRIDGE = {"installed": False, "version": None, "features": []}


def _emby(rows, stored=NOTHING_STORED, bridge=BRIDGE_INSTALLED):
    server = create_autospec(EmbyServer, instance=True)
    server.get_chapter_markers.return_value = rows
    server.get_emby_marker_state.return_value = stored
    server.get_bridge_info_cached.return_value = bridge
    return server


# An Emby episode after a large scan: the Bridge plugin's store and the chapter rows
# it wrote from it.
LAB_STORED = {
    **NOTHING_STORED,
    "intro_start_ticks": 15_000_000,
    "intro_end_ticks": 330_000_000,
    "credits_start_ticks": 12_560_000_000,
    "file_size": 908_150_615,
}
LAB_INTRO_ROWS = [
    {"marker_type": "IntroStart", "start_ms": 1_500, "name": "Intro"},
    {"marker_type": "IntroEnd", "start_ms": 33_000, "name": "Intro End"},
]
LAB_CREDITS_ROW = [{"marker_type": "CreditsStart", "start_ms": 1_256_000, "name": "Credits"}]


class TestEmby:
    @pytest.mark.parametrize("include_ours", [False, True])
    def test_chapter_markers_pair_intro_start_end(self, include_ours):
        server = _emby(
            [
                {"marker_type": "Chapter", "start_ms": 0, "name": "Chapter 1"},
                {"marker_type": "IntroStart", "start_ms": 126_771, "name": "Intro"},
                {"marker_type": "IntroEnd", "start_ms": 157_068, "name": "Intro End"},
                {"marker_type": "CreditsStart", "start_ms": 1_295_000, "name": "Credits"},
            ]
        )
        assert read_server_markers(server, _cfg(ServerType.EMBY), "42", include_ours=include_ours) == [
            _src(T.INTRO, 126_771, 157_068, "emby-1"),
            _src(T.CREDITS, 1_295_000, None, "emby-1"),
        ]
        server.get_chapter_markers.assert_called_once_with("42")

    @pytest.mark.parametrize(
        "rows",
        [
            pytest.param([{"marker_type": "IntroStart", "start_ms": 5, "name": ""}], id="start-only"),
            pytest.param([{"marker_type": "IntroEnd", "start_ms": 5, "name": ""}], id="end-only"),
            pytest.param([{"marker_type": "Chapter", "start_ms": 5, "name": "Intro"}], id="plain-chapter"),
        ],
    )
    def test_unpaired_intro_is_ignored(self, rows):
        assert read_server_markers(_emby(rows), _cfg(ServerType.EMBY), "42") == []

    def test_ambiguous_duplicates_are_ignored(self):
        # Two IntroStart (or CreditsStart) rows can't be paired without guessing; precision over coverage.
        server = _emby(
            [
                {"marker_type": "IntroStart", "start_ms": 1_000, "name": ""},
                {"marker_type": "IntroStart", "start_ms": 90_000, "name": ""},
                {"marker_type": "IntroEnd", "start_ms": 120_000, "name": ""},
                {"marker_type": "CreditsStart", "start_ms": 1_200_000, "name": ""},
                {"marker_type": "CreditsStart", "start_ms": 1_250_000, "name": ""},
            ]
        )
        assert read_server_markers(server, _cfg(ServerType.EMBY), "42") == []

    def test_credits_without_intro(self):
        server = _emby([{"marker_type": "CreditsStart", "start_ms": 7, "name": ""}])
        assert read_server_markers(server, _cfg(ServerType.EMBY), "42") == [_src(T.CREDITS, 7, None, "emby-1")]

    @pytest.mark.parametrize(
        ("end_times", "expected"),
        [
            pytest.param([1_250_000], [_src(T.CREDITS, 1_200_000, 1_250_000, "emby-1")], id="valid-pair"),
            pytest.param([], [_src(T.CREDITS, 1_200_000, None, "emby-1")], id="legacy-start-only"),
            pytest.param([1_100_000], [], id="end-before-start"),
            pytest.param([1_200_000], [], id="zero-length"),
            pytest.param([1_250_000, 1_260_000], [], id="ambiguous-ends"),
        ],
    )
    def test_credits_end_candidates_require_one_ordered_pair(self, end_times, expected):
        rows = [{"marker_type": "CreditsStart", "start_ms": 1_200_000, "name": "Credits"}]
        rows.extend({"marker_type": "CreditsEnd", "start_ms": end, "name": "Credits End"} for end in end_times)
        assert read_server_markers(_emby(rows), _cfg(ServerType.EMBY), "42") == expected

    def test_read_failure_is_none(self):
        server = _emby(None)
        assert read_server_markers(server, _cfg(ServerType.EMBY), "42") is None
        server.get_emby_marker_state.assert_not_called()


class TestEmbyOurOwnRows:
    """The Bridge plugin only shows what it stores, so its store (on the Emby server, whatever markers.db knows) says
    which chapter rows are ours; those are never a second opinion."""

    @pytest.mark.parametrize(
        ("stored", "expected"),
        [
            pytest.param(LAB_STORED, [], id="both-ours"),
            pytest.param(
                {**LAB_STORED, "credits_start_ticks": None},
                [_src(T.CREDITS, 1_256_000, None, "emby-1")],
                id="intro-ours-credits-emby-s",
            ),
            pytest.param(
                {**LAB_STORED, "intro_start_ticks": None, "intro_end_ticks": None},
                [_src(T.INTRO, 1_500, 33_000, "emby-1")],
                id="credits-ours-intro-emby-s",
            ),
            pytest.param(
                NOTHING_STORED,
                [_src(T.INTRO, 1_500, 33_000, "emby-1"), _src(T.CREDITS, 1_256_000, None, "emby-1")],
                id="nothing-stored",
            ),
            # A replaced file: the plugin keeps its store but shows nothing new; rows still equal to it are ours until
            # Emby's next update of the item removes them.
            pytest.param({**LAB_STORED, "stale": True}, [], id="stale-store"),
        ],
    )
    def test_rows_the_plugin_stores_are_left_out(self, stored, expected):
        server = _emby(LAB_INTRO_ROWS + LAB_CREDITS_ROW, stored)
        assert read_server_markers(server, _cfg(ServerType.EMBY), "23") == expected
        server.get_emby_marker_state.assert_called_once_with("23", missing_route_is_empty=True)

    @pytest.mark.parametrize(
        ("stored", "expected"),
        [
            # "Keep Emby's": the plugin stores ours but leaves Emby's own rows of the type shown.
            pytest.param(
                {**LAB_STORED, "intro_start_ticks": 14_990_000},
                [_src(T.INTRO, 1_500, 33_000, "emby-1")],
                id="other-intro-start",
            ),
            pytest.param(
                {**LAB_STORED, "intro_end_ticks": 330_010_000},
                [_src(T.INTRO, 1_500, 33_000, "emby-1")],
                id="other-intro-end",
            ),
            pytest.param(
                {**LAB_STORED, "credits_start_ticks": 12_560_010_000},
                [_src(T.CREDITS, 1_256_000, None, "emby-1")],
                id="other-credits-start",
            ),
        ],
    )
    def test_only_rows_equal_to_the_store_are_ours(self, stored, expected):
        server = _emby(LAB_INTRO_ROWS + LAB_CREDITS_ROW, stored)
        assert read_server_markers(server, _cfg(ServerType.EMBY), "23") == expected

    @pytest.mark.parametrize(
        ("stored", "expected"),
        [
            pytest.param(
                {
                    **NOTHING_STORED,
                    "intro_start_ticks": 20_000_000,
                    "intro_end_ticks": 350_000_000,
                    "replacing_intro_start_ticks": 15_000_000,
                    "replacing_intro_end_ticks": 330_000_000,
                },
                [_src(T.CREDITS, 1_256_000, None, "emby-1")],
                id="intro-rows-still-the-replaced-set",
            ),
            pytest.param(
                {
                    **NOTHING_STORED,
                    "intro_start_ticks": 15_000_000,
                    "intro_end_ticks": 330_000_000,
                    "replacing_intro_start_ticks": 20_000_000,
                    "replacing_intro_end_ticks": 350_000_000,
                },
                [_src(T.CREDITS, 1_256_000, None, "emby-1")],
                id="intro-rows-already-the-new-set",
            ),
            pytest.param(
                {
                    **NOTHING_STORED,
                    "intro_start_ticks": 15_000_000,
                    "intro_end_ticks": 330_000_000,
                    "credits_start_ticks": 12_600_000_000,
                    "replacing_credits_start_ticks": 12_560_000_000,
                },
                [],
                id="credits-row-still-the-replaced-one",
            ),
            pytest.param(
                {**NOTHING_STORED, "replacing_credits_start_ticks": 12_560_000_000},
                [_src(T.INTRO, 1_500, 33_000, "emby-1")],
                id="a-delete-under-way-keeps-emby-s-intro",
            ),
        ],
    )
    def test_a_write_still_under_way_leaves_out_either_set(self, stored, expected):
        # The plugin saves its store before the rows: after an Emby crash in between, the item can show either set,
        # and both are ours.
        server = _emby(LAB_INTRO_ROWS + LAB_CREDITS_ROW, stored)
        assert read_server_markers(server, _cfg(ServerType.EMBY), "23") == expected

    def test_a_plugin_build_without_the_replacing_fields_still_reads(self):
        # An older plugin answers no Replacing*Ticks at all (the app reads what it has).
        stored = {key: value for key, value in LAB_STORED.items() if not key.startswith("replacing_")}
        server = _emby(LAB_INTRO_ROWS + LAB_CREDITS_ROW, stored)
        assert read_server_markers(server, _cfg(ServerType.EMBY), "23") == []

    def test_an_unreadable_store_gives_no_evidence(self):
        # Without knowing what the plugin stored, our own markers could come back as "independent" agreement.
        server = _emby(LAB_INTRO_ROWS + LAB_CREDITS_ROW, None)
        assert read_server_markers(server, _cfg(ServerType.EMBY), "23") is None
        server.get_bridge_info_cached.assert_called_once_with()

    @pytest.mark.parametrize(
        "bridge",
        [
            pytest.param(NO_BRIDGE, id="no-plugin"),
            pytest.param({"installed": True, "version": "0.9", "features": []}, id="plugin-without-markers"),
        ],
    )
    def test_a_server_without_the_bridge_keeps_all_its_markers_as_evidence(self, bridge):
        # An Emby with no markers route can answer the store read with anything (401 on an unrouted path, a proxy's
        # 502 or HTML page): the Ping settles it, and nothing there can be ours.
        server = _emby(LAB_INTRO_ROWS + LAB_CREDITS_ROW, None, bridge)
        assert read_server_markers(server, _cfg(ServerType.EMBY), "23") == [
            _src(T.INTRO, 1_500, 33_000, "emby-1"),
            _src(T.CREDITS, 1_256_000, None, "emby-1"),
        ]

    def test_a_server_that_cant_be_pinged_gives_no_evidence(self):
        server = _emby(LAB_INTRO_ROWS + LAB_CREDITS_ROW, None, None)
        assert read_server_markers(server, _cfg(ServerType.EMBY), "23") is None

    def test_a_store_that_answers_needs_no_ping(self):
        server = _emby(LAB_INTRO_ROWS + LAB_CREDITS_ROW, LAB_STORED)
        assert read_server_markers(server, _cfg(ServerType.EMBY), "23") == []
        server.get_bridge_info_cached.assert_not_called()

    def test_include_ours_shows_what_clients_see_without_reading_the_store(self):
        server = _emby(LAB_INTRO_ROWS + LAB_CREDITS_ROW, None)
        assert read_server_markers(server, _cfg(ServerType.EMBY), "23", include_ours=True) == [
            _src(T.INTRO, 1_500, 33_000, "emby-1"),
            _src(T.CREDITS, 1_256_000, None, "emby-1"),
        ]
        server.get_emby_marker_state.assert_not_called()

    def test_no_marker_rows_skips_the_store_read(self):
        server = _emby([{"marker_type": "Chapter", "start_ms": 0, "name": "Chapter 1"}], None)
        assert read_server_markers(server, _cfg(ServerType.EMBY), "23") == []
        server.get_emby_marker_state.assert_not_called()


def _emby_item(versions):
    """Emby's answer for item 53: an intro and a credits start, and every version Emby lists with it."""
    return {
        "Id": "53",
        "Chapters": [
            {"StartPositionTicks": 0, "MarkerType": "Chapter", "Name": "Chapter 1"},
            {"StartPositionTicks": 245_000_000, "MarkerType": "IntroStart", "Name": "Intro"},
            {"StartPositionTicks": 1_139_000_000, "MarkerType": "IntroEnd", "Name": "Intro End"},
            {"StartPositionTicks": 12_950_000_000, "MarkerType": "CreditsStart", "Name": "Credits"},
        ],
        "MediaSources": [{"Path": path, "ItemId": item} for path, item in versions],
    }


class TestEmbyOwnVersion:
    """Emby's path lookup can fall back to a search that returns another version's item (servers/emby.py). Read as
    evidence for a file, an Emby item counts only when it is that file's own version: the publisher's own check
    (``publishers.emby.own_version``), with a real EmbyServer in both auth shapes."""

    OWN = "/media/tv/Show/S01E01.mkv"
    EXTENDED = "/media/tv/Show/S01E01 - Extended.mkv"
    FOUND = [_src(T.INTRO, 24_500, 113_900, "emby-1"), _src(T.CREDITS, 1_295_000, None, "emby-1")]

    @staticmethod
    def _server(user_id, versions, mappings=None):
        cfg = ServerConfig(
            id="emby-1",
            type=ServerType.EMBY,
            name="Emby",
            enabled=True,
            url="http://emby:8096",
            auth={"method": "api_key", "api_key": "k", "user_id": user_id},
            path_mappings=mappings or [],
        )
        item = _emby_item(versions)
        answer = {"Items": [item]} if user_id is None else item
        # The Bridge plugin stores nothing for the item: every marker row is Emby's own.
        stored = {"Id": "53", "Found": True, "Stale": False, "Stored": 0}

        def request(method, path, **_kwargs):
            body = stored if path.startswith("/MediaPreviewBridge/Markers/") else answer
            return MagicMock(status_code=200, json=MagicMock(return_value=body))

        server = EmbyServer(cfg)
        server._request = MagicMock(side_effect=request)
        return server, cfg

    @pytest.mark.parametrize("user_id", [None, "u1"], ids=["api-key", "user-id"])
    @pytest.mark.parametrize(
        ("versions", "canonical_path", "mappings", "evidence"),
        [
            pytest.param([(EXTENDED, "55"), (OWN, "53")], OWN, None, True, id="own-version"),
            pytest.param([(OWN, "53")], OWN, None, True, id="only-version"),
            # One file only: the item found for this path, even when path mappings don't map it back.
            pytest.param([("/srv/elsewhere.mkv", "53")], OWN, None, True, id="only-version-unmapped"),
            pytest.param(
                [("/tv/Show/S01E01.mkv", "53"), ("/tv/Show/S01E01 - Extended.mkv", "55")],
                OWN,
                [{"remote_prefix": "/tv", "local_prefix": "/media/tv"}],
                True,
                id="own-version-through-a-path-mapping",
            ),
            pytest.param([(EXTENDED, "53"), (OWN, "55")], OWN, None, False, id="another-version-fallback"),
            pytest.param(
                [(EXTENDED, "53"), ("/media/tv/Show/S01E01 - Copy.mkv", "54")],
                OWN,
                None,
                False,
                id="several-versions-none-this-file",
            ),  # fmt: skip
        ],
    )
    def test_markers_are_evidence_only_for_this_files_own_version(
        self, user_id, versions, canonical_path, mappings, evidence
    ):
        server, cfg = self._server(user_id, versions, mappings)
        found = read_server_markers(server, cfg, "53", duration_ms=1_444_574, canonical_path=canonical_path)
        assert found == (self.FOUND if evidence else None)
        request, *store_read = server._request.call_args_list
        if user_id is None:
            assert request.args == ("GET", "/Items")
            assert request.kwargs["params"] == {"Ids": "53", "Fields": "Chapters,MediaSources,AlternateMediaSources"}
        else:
            assert request.args == ("GET", "/Users/u1/Items/53")
        # Only this file's own version is checked for rows of ours.
        assert [c.args for c in store_read] == ([("GET", "/MediaPreviewBridge/Markers/53")] if evidence else [])

    def test_another_versions_item_is_named_in_a_debug_line(self, loguru_caplog):
        server, cfg = self._server(None, [(self.EXTENDED, "53"), (self.OWN, "55")])
        assert read_server_markers(server, cfg, "53", canonical_path=self.OWN) is None
        (record,) = [r for r in loguru_caplog.records if "own version" in r.getMessage()]
        assert record.levelname == "DEBUG"
        assert "item 53" in record.getMessage() and "this file is item 55" in record.getMessage()

    def test_an_item_that_cant_be_read_is_none(self):
        server = create_autospec(EmbyServer, instance=True)
        server.get_chapters_and_versions.return_value = None
        assert read_server_markers(server, _cfg(ServerType.EMBY), "53", canonical_path=self.OWN) is None

    @pytest.mark.parametrize("include_ours", [False, True])
    def test_without_a_file_nothing_is_checked(self, include_ours):
        # The Inspector shows what clients of this item see, whichever version it is.
        server = _emby([{"marker_type": "CreditsStart", "start_ms": 7, "name": ""}])
        assert read_server_markers(server, _cfg(ServerType.EMBY), "53", include_ours=include_ours) == [
            _src(T.CREDITS, 7, None, "emby-1")
        ]
        server.get_chapters_and_versions.assert_not_called()


def test_unknown_server_type_is_none():
    config = MagicMock(type="kodi", id="k-1")
    assert read_server_markers(MagicMock(), config, "1") is None
    assert read_server_markers(MagicMock(), config, "1", include_ours=True) is None
