"""The Plex server's marker helpers."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from tests.helpers.plex_wrapper import plex_server_under_test  # noqa: F401 - fixtures


class TestPlexMarkerHelpers:
    @staticmethod
    def _root(subscription):
        import xml.etree.ElementTree as ET

        return ET.fromstring(f'<MediaContainer myPlexSubscription="{subscription}" friendlyName="lab"/>')

    def test_plex_pass_is_read_fresh_from_the_server_root(self, plex_server_under_test):
        # plexapi's myPlexSubscription attribute is frozen at connect time; a claim or lapse must show up.
        conn = plex_server_under_test.connect.return_value
        conn.myPlexSubscription = True
        conn.query.side_effect = [self._root("1"), self._root("0")]
        assert plex_server_under_test.get_server_status()["plex_pass"] is True
        assert plex_server_under_test.get_server_status()["plex_pass"] is False
        assert [c.args[0] for c in conn.query.call_args_list] == ["/", "/"]

    def test_server_status_reads_pass_and_version_from_one_root_query(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value
        conn.query.return_value = ET.fromstring(
            '<MediaContainer myPlexSubscription="1" version="1.43.4.10903-e5521bd8c" friendlyName="lab"/>'
        )
        assert plex_server_under_test.get_server_status() == {"plex_pass": True, "version": "1.43.4.10903-e5521bd8c"}
        assert [c.args[0] for c in conn.query.call_args_list] == ["/"]

    @pytest.mark.parametrize("failure", ["connect", "query", "empty"])
    def test_server_status_unreachable(self, plex_server_under_test, failure):
        if failure == "connect":
            plex_server_under_test.connect.side_effect = RuntimeError("down")
        elif failure == "query":
            plex_server_under_test.connect.return_value.query.side_effect = RuntimeError("down")
        else:
            plex_server_under_test.connect.return_value.query.return_value = None
        assert plex_server_under_test.get_server_status() is None

    def test_get_markers_parses_served_markers(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        xml = ET.fromstring(
            '<MediaContainer><Video ratingKey="7"><Marker type="intro" startTimeOffset="990" '
            'endTimeOffset="29306"/><Marker type="credits" startTimeOffset="1156521" endTimeOffset="1186521"/>'
            '<Marker type="credits" startTimeOffset="1294044" endTimeOffset="1322272" final="1"/>'
            '<Marker type="bookmark" startTimeOffset="5" endTimeOffset="6"/></Video></MediaContainer>'
        )
        plex_server_under_test.connect.return_value.query.return_value = xml
        assert plex_server_under_test.get_markers("7") == [
            {"type": "intro", "start_ms": 990, "end_ms": 29306, "final": False},
            {"type": "credits", "start_ms": 1156521, "end_ms": 1186521, "final": False},
            {"type": "credits", "start_ms": 1294044, "end_ms": 1322272, "final": True},
        ]
        assert (
            plex_server_under_test.connect.return_value.query.call_args.args[0]
            == "/library/metadata/7?includeMarkers=1"
        )

    def test_get_markers_accepts_a_metadata_key(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value
        conn.query.return_value = ET.fromstring('<MediaContainer><Video ratingKey="7"/></MediaContainer>')
        assert plex_server_under_test.get_markers("/library/metadata/7") == []
        assert conn.query.call_args.args[0] == "/library/metadata/7?includeMarkers=1"

    def test_get_markers_returns_none_when_plex_fails_or_has_no_item(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value
        conn.query.side_effect = RuntimeError("down")
        assert plex_server_under_test.get_markers("7") is None
        conn.query.side_effect = None
        conn.query.return_value = ET.fromstring("<MediaContainer/>")
        assert plex_server_under_test.get_markers("7") is None

    @staticmethod
    def _library_reads(conn, markers_xml: str, prefs_by_library: dict[str, object]) -> None:
        """Serve one item's markers and each library's ``/prefs`` (an exception is raised) from ``conn.query``."""
        import xml.etree.ElementTree as ET

        def query(path, **_kwargs):
            if path.startswith("/library/metadata/"):
                return ET.fromstring(markers_xml)
            library_id = path.removeprefix("/library/sections/").removesuffix("/prefs")
            prefs = prefs_by_library[library_id]
            if isinstance(prefs, Exception):
                raise prefs
            settings = "".join(f'<Setting id="{pref}" value="{value}"/>' for pref, value in prefs.items())
            return ET.fromstring(f"<MediaContainer>{settings}</MediaContainer>")

        conn.query.side_effect = query

    ITEM_IN_TV = (
        '<MediaContainer librarySectionID="2"><Video ratingKey="7" librarySectionID="2">'
        '<Marker type="intro" startTimeOffset="990" endTimeOffset="29306"/></Video></MediaContainer>'
    )

    @pytest.mark.parametrize(
        "prefs",
        [
            {"enableIntroMarkerGeneration": "0", "enableCreditsMarkerGeneration": "1"},
            {"enableIntroMarkerGeneration": "1", "enableCreditsMarkerGeneration": "0"},
            {"enableIntroMarkerGeneration": "false", "enableCreditsMarkerGeneration": "false"},
        ],
        ids=["intro-off", "credits-off", "both-off"],
    )
    def test_get_markers_is_unknown_while_the_items_library_hides_a_type(self, plex_server_under_test, prefs):
        # Plex leaves out every marker of a type, ours included, while the library's own setting for it is off.
        conn = plex_server_under_test.connect.return_value
        self._library_reads(conn, self.ITEM_IN_TV, {"2": prefs})

        assert plex_server_under_test.get_markers("7", unknown_if_hidden=True) is None
        assert [c.args[0] for c in conn.query.call_args_list] == [
            "/library/metadata/7?includeMarkers=1",
            "/library/sections/2/prefs",
        ]

    @pytest.mark.parametrize(
        "prefs",
        [
            {"enableIntroMarkerGeneration": "1", "enableCreditsMarkerGeneration": "1"},
            {"enableCreditsMarkerGeneration": "true"},
            {},
        ],
        ids=["both-on", "movie-library-without-intro", "older-plex-without-either"],
    )
    def test_get_markers_answers_while_the_library_shows_every_type(self, plex_server_under_test, prefs):
        conn = plex_server_under_test.connect.return_value
        self._library_reads(conn, self.ITEM_IN_TV, {"2": prefs})

        assert plex_server_under_test.get_markers("7", unknown_if_hidden=True) == [
            {"type": "intro", "start_ms": 990, "end_ms": 29306, "final": False}
        ]

    def test_get_markers_as_served_never_reads_the_library(self, plex_server_under_test):
        # What clients see: a hidden type is simply not there.
        conn = plex_server_under_test.connect.return_value
        self._library_reads(conn, self.ITEM_IN_TV, {"2": {"enableIntroMarkerGeneration": "0"}})

        assert plex_server_under_test.get_markers("7") == [
            {"type": "intro", "start_ms": 990, "end_ms": 29306, "final": False}
        ]
        assert [c.args[0] for c in conn.query.call_args_list] == ["/library/metadata/7?includeMarkers=1"]

    @pytest.mark.parametrize(
        ("markers_xml", "prefs"),
        [
            (ITEM_IN_TV, RuntimeError("500")),
            ('<MediaContainer><Video ratingKey="7"/></MediaContainer>', {}),
        ],
        ids=["library-prefs-unreadable", "no-library-on-the-item"],
    )
    def test_get_markers_is_unknown_when_the_library_cant_be_read(self, plex_server_under_test, markers_xml, prefs):
        conn = plex_server_under_test.connect.return_value
        self._library_reads(conn, markers_xml, {"2": prefs})

        assert plex_server_under_test.get_markers("7", unknown_if_hidden=True) is None

    def test_each_librarys_settings_are_read_once_per_client(self, plex_server_under_test):
        # One client serves one job's run: every item of a library shares one read of its settings.
        conn = plex_server_under_test.connect.return_value
        in_movies = self.ITEM_IN_TV.replace('librarySectionID="2"', 'librarySectionID="1"')
        on = {"enableIntroMarkerGeneration": "1", "enableCreditsMarkerGeneration": "1"}
        self._library_reads(conn, self.ITEM_IN_TV, {"1": on, "2": on})
        plex_server_under_test.get_markers("7", unknown_if_hidden=True)
        plex_server_under_test.get_markers("8", unknown_if_hidden=True)
        self._library_reads(conn, in_movies, {"1": on, "2": on})
        plex_server_under_test.get_markers("9", unknown_if_hidden=True)

        library_reads = [c.args[0] for c in conn.query.call_args_list if c.args[0].startswith("/library/sections/")]
        assert library_reads == ["/library/sections/2/prefs", "/library/sections/1/prefs"]

    def test_a_failed_settings_read_is_asked_again_by_the_next_item(self, plex_server_under_test):
        # Only an answer is kept: one failed read mustn't leave the library unknown for the rest of the job.
        conn = plex_server_under_test.connect.return_value
        self._library_reads(conn, self.ITEM_IN_TV, {"2": RuntimeError("500")})
        assert plex_server_under_test.get_markers("7", unknown_if_hidden=True) is None

        self._library_reads(conn, self.ITEM_IN_TV, {"2": {"enableIntroMarkerGeneration": "1"}})
        assert plex_server_under_test.get_markers("8", unknown_if_hidden=True) == [
            {"type": "intro", "start_ms": 990, "end_ms": 29306, "final": False}
        ]
        plex_server_under_test.get_markers("9", unknown_if_hidden=True)

        library_reads = [c.args[0] for c in conn.query.call_args_list if c.args[0].startswith("/library/sections/")]
        assert library_reads == ["/library/sections/2/prefs", "/library/sections/2/prefs"]

    def test_concurrent_items_of_one_library_share_one_settings_read(self, plex_server_under_test):
        import threading
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value
        workers = 6
        started = threading.Barrier(workers)
        library_reads: list[str] = []

        def query(path, **_kwargs):
            if path.startswith("/library/metadata/"):
                started.wait(timeout=5)  # every worker is past its markers read before any library is read
                return ET.fromstring(self.ITEM_IN_TV)
            library_reads.append(path)
            return ET.fromstring(
                '<MediaContainer><Setting id="enableIntroMarkerGeneration" value="0"/></MediaContainer>'
            )

        conn.query.side_effect = query
        answers: list = []
        threads = [
            threading.Thread(
                target=lambda: answers.append(plex_server_under_test.get_markers("7", unknown_if_hidden=True))
            )
            for _ in range(workers)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert answers == [None] * workers
        assert library_reads == ["/library/sections/2/prefs"]

    def test_get_part_durations_lists_every_part_of_every_version(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        xml = ET.fromstring(
            '<MediaContainer><Video ratingKey="777" duration="1444574">'
            '<Media id="1" duration="1444574"><Part id="11" duration="1444574" file="/tv/bd.mkv"/></Media>'
            '<Media id="2" duration="1384574"><Part id="21" duration="1384574" file="/tv/web.mkv"/></Media>'
            '<Media id="3"><Part id="31" file="/tv/unknown.mkv"/></Media>'
            "</Video></MediaContainer>"
        )
        conn = plex_server_under_test.connect.return_value
        conn.query.return_value = xml
        assert plex_server_under_test.get_part_durations("/library/metadata/777") == [1_444_574, 1_384_574, None]
        assert conn.query.call_args.args[0] == "/library/metadata/777"

    def test_get_markers_hands_back_the_part_durations_from_the_same_request(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        xml = ET.fromstring(
            '<MediaContainer><Video ratingKey="777" duration="1444574">'
            '<Marker type="intro" startTimeOffset="1000" endTimeOffset="9000"/>'
            '<Media id="1" duration="1444574"><Part id="11" duration="1444574" file="/tv/bd.mkv"/></Media>'
            '<Media id="2"><Part id="21" file="/tv/unknown.mkv"/></Media>'
            "</Video></MediaContainer>"
        )
        conn = plex_server_under_test.connect.return_value
        conn.query.return_value = xml
        durations: dict = {}
        markers = plex_server_under_test.get_markers("777", part_durations=durations)
        assert markers == [{"type": "intro", "start_ms": 1000, "end_ms": 9000, "final": False}]
        assert durations == {"777": [1_444_574, None]}
        assert conn.query.call_count == 1
        assert conn.query.call_args.args[0] == "/library/metadata/777?includeMarkers=1"

    @pytest.mark.parametrize(
        ("media", "count"),
        [
            # A stacked version (two parts) is one version.
            ('<Media id="1"><Part id="11" file="/tv/cd1.mkv"/><Part id="12" file="/tv/cd2.mkv"/></Media>', 1),
            # Plex's "Optimize" copy of a version isn't another version.
            (
                '<Media id="1"><Part id="11" file="/tv/bd.mkv"/></Media>'
                '<Media id="2" proxyType="42"><Part id="21" file="/tv/Plex Versions/Optimized for TV/bd.mp4"/></Media>',
                1,
            ),
            (
                '<Media id="1"><Part id="11" file="/tv/bd.mkv"/></Media>'
                '<Media id="2"><Part id="21" file="/tv/web.mkv"/></Media>',
                2,
            ),
        ],
        ids=["stacked", "optimized-copy", "two-versions"],
    )
    def test_get_version_count_counts_versions_not_parts_or_optimized_copies(
        self, plex_server_under_test, media, count
    ):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value
        conn.query.return_value = ET.fromstring(
            f'<MediaContainer><Video ratingKey="777">{media}</Video></MediaContainer>'
        )
        assert plex_server_under_test.get_version_count("/library/metadata/777") == count
        assert conn.query.call_args.args[0] == "/library/metadata/777"

    def test_get_version_count_returns_none_when_plex_fails_or_has_no_item(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value
        conn.query.side_effect = RuntimeError("down")
        assert plex_server_under_test.get_version_count("7") is None
        conn.query.side_effect = None
        conn.query.return_value = ET.fromstring("<MediaContainer/>")
        assert plex_server_under_test.get_version_count("7") is None

    def test_get_part_durations_returns_none_when_plex_fails_or_has_no_item(self, plex_server_under_test):
        import xml.etree.ElementTree as ET

        conn = plex_server_under_test.connect.return_value
        conn.query.side_effect = RuntimeError("down")
        assert plex_server_under_test.get_part_durations("7") is None
        conn.query.side_effect = None
        conn.query.return_value = ET.fromstring("<MediaContainer/>")
        assert plex_server_under_test.get_part_durations("7") is None

    @staticmethod
    def _prefs(**values):
        return [{"id": key, "value": value} for key, value in values.items()]

    def test_marker_detection_prefs_are_read_fresh(self, plex_server_under_test):
        reads = [
            self._prefs(GenerateIntroMarkerBehavior="asap", GenerateCreditsMarkerBehavior="never"),
            self._prefs(GenerateIntroMarkerBehavior="never", GenerateCreditsMarkerBehavior="scheduled"),
        ]
        with patch.object(plex_server_under_test, "_fetch_prefs", side_effect=reads):
            assert plex_server_under_test.get_marker_detection_prefs() == {"intro": "asap", "credits": "never"}
            assert plex_server_under_test.get_marker_detection_prefs() == {"intro": "never", "credits": "scheduled"}

    def test_marker_detection_prefs_hidden_pref_is_none(self, plex_server_under_test):
        # Plex hides these prefs on servers without Plex Pass, so a missing one reads as None.
        read = self._prefs(GenerateIntroMarkerBehavior="asap")
        with patch.object(plex_server_under_test, "_fetch_prefs", return_value=read):
            assert plex_server_under_test.get_marker_detection_prefs() == {"intro": "asap", "credits": None}

    def test_marker_detection_prefs_unreachable(self, plex_server_under_test):
        with patch.object(plex_server_under_test, "_fetch_prefs", side_effect=requests.ConnectionError("down")):
            assert plex_server_under_test.get_marker_detection_prefs() == {"intro": None, "credits": None}

    @staticmethod
    def _section(key: str, section_type: str, settings: dict | Exception | None = None):
        section = MagicMock(key=key, type=section_type, title=f"Library {key}")
        if isinstance(settings, Exception):
            section.settings.side_effect = settings
        else:
            section.settings.return_value = [
                MagicMock(id=pref_id, value=value) for pref_id, value in (settings or {}).items()
            ]
        return section

    def test_library_detection_reads_each_wanted_video_library(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [
            self._section("1", "movie", {"enableCreditsMarkerGeneration": True, "enableBIFGeneration": True}),
            self._section("2", "show", {"enableIntroMarkerGeneration": True, "enableCreditsMarkerGeneration": False}),
            self._section("3", "show", {"enableIntroMarkerGeneration": True}),
            self._section("4", "artist", {"enableCreditsMarkerGeneration": True}),
        ]

        answer = plex_server_under_test.get_library_marker_detection(["1", "2", "4"])

        # Library 3 wasn't asked for, library 4 is music: neither is read.
        assert answer == {
            "1": {"type": "movie", "intro": None, "credits": True},
            "2": {"type": "show", "intro": True, "credits": False},
        }
        sections = conn.library.sections.return_value
        assert sections[2].settings.call_count == 0 and sections[3].settings.call_count == 0

    def test_library_detection_unreadable_library_is_none_not_off(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [self._section("2", "show", RuntimeError("500"))]

        assert plex_server_under_test.get_library_marker_detection(["2"]) == {
            "2": {"type": "show", "intro": None, "credits": None}
        }

    def test_library_detection_without_a_section_list_is_none(self, plex_server_under_test):
        plex_server_under_test.connect.return_value.library.sections.side_effect = RuntimeError("down")
        assert plex_server_under_test.get_library_marker_detection(["2"]) is None

    def test_library_detection_asks_nothing_for_no_libraries(self, plex_server_under_test):
        assert plex_server_under_test.get_library_marker_detection([]) == {}
        plex_server_under_test.connect.assert_not_called()

    @pytest.mark.parametrize(
        ("prefs", "expected_query"),
        [
            (["enableIntroMarkerGeneration"], "enableIntroMarkerGeneration=1"),
            (["enableCreditsMarkerGeneration"], "enableCreditsMarkerGeneration=1"),
            (
                ["enableIntroMarkerGeneration", "enableCreditsMarkerGeneration"],
                "enableIntroMarkerGeneration=1&enableCreditsMarkerGeneration=1",
            ),
        ],
    )
    def test_turn_on_writes_only_that_librarys_prefs(self, plex_server_under_test, prefs, expected_query):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie"), self._section("2", "show")]

        assert plex_server_under_test.turn_on_library_marker_detection("2", prefs) is None

        conn.put.assert_called_once_with(f"/library/sections/2/prefs?{expected_query}")

    @pytest.mark.parametrize(
        ("library_id", "prefs", "error"),
        [
            ("9", ["enableCreditsMarkerGeneration"], "library 9 not found on this Plex"),
            ("1", ["enableIntroMarkerGeneration"], "library 1 has no intro detection: only TV libraries do"),
            ("5", ["enableCreditsMarkerGeneration"], "library 5 is not a movie or TV library"),
        ],
    )
    def test_turn_on_refuses_a_library_that_cant_have_it(self, plex_server_under_test, library_id, prefs, error):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie"), self._section("5", "photo")]

        assert plex_server_under_test.turn_on_library_marker_detection(library_id, prefs) == error
        conn.put.assert_not_called()

    @pytest.mark.parametrize("prefs", [[], ["GenerateIntroMarkerBehavior"], ["enableBIFGeneration"]])
    def test_turn_on_never_writes_another_pref(self, plex_server_under_test, prefs):
        with pytest.raises(ValueError):
            plex_server_under_test.turn_on_library_marker_detection("2", prefs)
        plex_server_under_test.connect.return_value.put.assert_not_called()

    def test_turn_on_reports_plexs_refusal(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [self._section("2", "show")]
        conn.put.side_effect = RuntimeError("(400) bad_request")

        assert (
            plex_server_under_test.turn_on_library_marker_detection("2", ["enableCreditsMarkerGeneration"])
            == "(400) bad_request"
        )

    def test_library_loudness_off_writes_each_librarys_switch_and_forgets_cached_settings(self, plex_server_under_test):
        from media_preview_generator.servers import plex_scheduled_jobs

        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie"), self._section("2", "show")]
        with patch.object(plex_scheduled_jobs, "invalidate") as invalidate:
            assert plex_server_under_test.set_library_loudness_analysis_off(["1", "2"]) is None
        assert [c.args for c in conn.put.call_args_list] == [
            ("/library/sections/1/prefs?enableLoudnessAnalysis=0",),
            ("/library/sections/2/prefs?enableLoudnessAnalysis=0",),
        ]
        invalidate.assert_called_with(plex_server_under_test.id)

    def test_library_loudness_off_refuses_a_music_library_and_names_it(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [self._section("5", "artist")]
        assert (
            plex_server_under_test.set_library_loudness_analysis_off(["5"]) == "Library 5 is not a movie or TV library"
        )
        conn.put.assert_not_called()

    def test_library_loudness_off_names_the_library_plex_refused_and_masks_tokens(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie")]
        conn.put.side_effect = RuntimeError("(401) /prefs?X-Plex-Token=secret-token")
        error = plex_server_under_test.set_library_loudness_analysis_off(["1"])
        assert error == "Library 1: (401) /prefs?X-Plex-Token=****"

    @pytest.mark.parametrize(
        ("types", "expected_query"),
        [
            (["intro", "credits"], "GenerateIntroMarkerBehavior=never&GenerateCreditsMarkerBehavior=never"),
            (["credits", "intro"], "GenerateIntroMarkerBehavior=never&GenerateCreditsMarkerBehavior=never"),
            (["intro"], "GenerateIntroMarkerBehavior=never"),
            (["credits"], "GenerateCreditsMarkerBehavior=never"),
        ],
        ids=["both", "both-any-order", "intro", "credits"],
    )
    def test_server_wide_never_puts_exactly_the_types_asked_for(self, plex_server_under_test, types, expected_query):
        conn = plex_server_under_test.connect.return_value

        assert plex_server_under_test.set_marker_detection_never(types) is None

        conn.put.assert_called_once_with(f"/:/prefs?{expected_query}")

    @pytest.mark.parametrize("types", [[], ["recap"], ["intro", "enableIntroMarkerGeneration"]])
    def test_server_wide_never_writes_nothing_else(self, plex_server_under_test, types):
        with pytest.raises(ValueError):
            plex_server_under_test.set_marker_detection_never(types)
        plex_server_under_test.connect.return_value.put.assert_not_called()

    def test_loudness_never_puts_only_the_loudness_pref(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        assert plex_server_under_test.set_loudness_analysis_never() is None
        conn.put.assert_called_once_with("/:/prefs?LoudnessAnalysisBehavior=never")
        conn.put.side_effect = RuntimeError("(401) unauthorized")
        assert plex_server_under_test.set_loudness_analysis_never() == "(401) unauthorized"

    def test_voice_never_puts_only_the_voice_pref(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        assert plex_server_under_test.set_voice_activity_never() is None
        conn.put.assert_called_once_with("/:/prefs?GenerateVADBehavior=never")
        conn.put.side_effect = RuntimeError("(401) unauthorized")
        assert plex_server_under_test.set_voice_activity_never() == "(401) unauthorized"

    def test_library_voice_off_writes_each_librarys_switch_and_forgets_cached_settings(self, plex_server_under_test):
        from media_preview_generator.servers import plex_scheduled_jobs

        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie"), self._section("2", "show")]
        with patch.object(plex_scheduled_jobs, "invalidate") as invalidate:
            assert plex_server_under_test.set_library_voice_activity_off(["1", "2"]) is None
        assert [c.args for c in conn.put.call_args_list] == [
            ("/library/sections/1/prefs?enableVoiceActivityGeneration=0",),
            ("/library/sections/2/prefs?enableVoiceActivityGeneration=0",),
        ]
        invalidate.assert_called_with(plex_server_under_test.id)

    def test_library_voice_off_refuses_a_music_library(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [self._section("5", "artist")]
        assert plex_server_under_test.set_library_voice_activity_off(["5"]) == "Library 5 is not a movie or TV library"
        conn.put.assert_not_called()

    def test_library_voice_off_names_the_library_plex_refused_and_masks_tokens(self, plex_server_under_test):
        conn = plex_server_under_test.connect.return_value
        conn.library.sections.return_value = [self._section("1", "movie")]
        conn.put.side_effect = RuntimeError("(401) /prefs?X-Plex-Token=secret-token")
        error = plex_server_under_test.set_library_voice_activity_off(["1"])
        assert error == "Library 1: (401) /prefs?X-Plex-Token=****"

    def test_server_wide_never_reports_plexs_refusal(self, plex_server_under_test):
        plex_server_under_test.connect.return_value.put.side_effect = RuntimeError("(401) unauthorized")
        assert plex_server_under_test.set_marker_detection_never(["intro"]) == "(401) unauthorized"
