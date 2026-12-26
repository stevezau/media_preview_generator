"""Times taken on another release or speed than this file's (rules 12 and 14)."""

import itertools
from dataclasses import replace

import pytest

from media_preview_generator.marker_types import Candidate, Marker, MarkerType
from media_preview_generator.markers.decide import (
    LISTING_MOVED_REASON,
    decide,
)
from media_preview_generator.markers.decide_agreement import (
    file_clock_may_matter,
    listing_shift_ms,
    moved_listings,
    on_file_clock,
)
from media_preview_generator.markers.decide_model import (
    DecisionContext,
    DecisionStatus,
    sanity_problem,
)
from media_preview_generator.markers.decide_sources import (
    SHARED_PART_REASON,
)
from media_preview_generator.markers.decision_rules import Rule
from tests.markers.decision_helpers import DUR, S, T, credits, ctx, intro, the_marker
from tests.markers.pipeline_helpers import SOURCE_ORDER


class TestOnlineTimesFromAnotherSpeed:
    """A 25 fps release of a film-rate show plays 4.3 % fast, so IntroDB's film-rate times run late on it (Bones
    S07E01: the theme plays 310-338 s, IntroDB says 324-354 s), and the other way round on a film-rate file. An
    IntroDB or TheIntroDB answer (or an importer plugin's copy of one) on a 25 fps or film-rate file is read scaled to
    the file's own clock only when, as it is, it agrees with no other source and, scaled, it agrees with one; it then
    counts, and publishes, at the scaled times. A server's own marker counts as it does on any file: Plex's film-rate
    markers on the 25 fps Bones files were made for the item's earlier Blu-ray files, and such a marker is dropped
    before decide ("made for an earlier file"), not by the file's frame rate."""

    DUR = 2_498_304  # Bones S07E01
    ORDER = SOURCE_ORDER
    FILM = 24000 / 1001
    FILM_ON_PAL = FILM / 25

    def _ctx(self, frame_rate, types=(MarkerType.INTRO,)):
        return DecisionContext(self.DUR, False, frozenset(types), self.ORDER, frame_rate=frame_rate)

    @staticmethod
    def _audio(start, end):
        return Candidate(MarkerType.INTRO, start, end, S.SEASON_AUDIO, 1.0, "11/12")

    @staticmethod
    def _plex(start, end):
        return Candidate(MarkerType.INTRO, start, end, S.SERVER_MARKERS, origin="plex")

    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB])
    def test_film_rate_times_on_a_25_fps_file_agree_once_scaled_and_publish_scaled(self, online):
        c = [self._audio(310_000, 338_000), Candidate(MarkerType.INTRO, 324_000, 354_000, online)]
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        start, end = round(324_000 * self.FILM_ON_PAL), round(354_000 * self.FILM_ON_PAL)
        assert (start, end) == (310_729, 339_500)
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, f"sources agree: {online.value}, season_audio")
        # The scaled start is the later (shorter skip); the end is season audio's, which reads this file.
        assert the_marker(d) == Marker(MarkerType.INTRO, start, 338_000, (online.value, "season_audio"))

    @pytest.mark.parametrize("frame_rate", [24000 / 1001, 24.0], ids=["23.976", "24"])
    def test_pal_times_on_a_film_rate_file_agree_once_scaled(self, frame_rate):
        # The same show the other way round: a database entry taken from a 25 fps release, on a film-rate file.
        c = [self._audio(323_000, 352_000), Candidate(MarkerType.INTRO, 310_000, 338_000, S.INTRODB)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        scale = 25 / self.FILM
        assert (round(310_000 * scale), round(338_000 * scale)) == (323_240, 352_435)
        assert d.status is DecisionStatus.DECIDED
        # Season audio, which reads this file, sets the end; the start is the later one (IntroDB's, scaled).
        assert the_marker(d) == Marker(MarkerType.INTRO, 323_240, 352_000, ("introdb", "season_audio"))

    @pytest.mark.parametrize("frame_rate", [24000 / 1001, 24.0, 25.0, None], ids=["23.976", "24", "25", "unknown"])
    def test_raw_times_that_agree_are_kept_even_where_the_scaled_ones_would_agree_too(self, frame_rate):
        # An early intro: 4.3 % of a 60 s end is 2.6 s, inside the 5 s tolerance either way. The raw reading agrees, so
        # it is never scaled (scaled, the published start would be 33_367 or 30_689, not IntroDB's 32_000).
        c = [Candidate(MarkerType.INTRO, 32_000, 60_000, S.INTRODB), self._audio(30_000, 61_500)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, season_audio")
        assert the_marker(d) == Marker(
            MarkerType.INTRO, 32_000, 61_500, ("introdb", "season_audio")
        )  # season audio's end

    def test_raw_times_of_a_25_fps_show_timed_at_its_own_speed_are_kept(self):
        c = [self._audio(310_000, 338_000), Candidate(MarkerType.INTRO, 311_000, 339_000, S.INTRODB)]
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        assert the_marker(d) == Marker(MarkerType.INTRO, 311_000, 338_000, ("introdb", "season_audio"))

    @pytest.mark.parametrize("frame_rate", [None, 29.97, 30.0, 50.0], ids=["unknown-rate", "29.97", "30", "50"])
    def test_without_a_film_or_pal_rate_the_times_are_compared_as_they_are(self, frame_rate):
        # Read as they are, IntroDB's times disagree with season audio and share only 14 s with it, under 20 s.
        c = [self._audio(310_000, 338_000), Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            "sources disagree: IntroDB/TheIntroDB, season audio",
        )
        assert (the_marker(d), d.proposed) == (
            None,
            Marker(MarkerType.INTRO, 324_000, 354_000, ("introdb",)),
        )

    @pytest.mark.parametrize("frame_rate", [25.0, 24000 / 1001], ids=["25", "23.976"])
    def test_an_answer_that_agrees_neither_way_still_disagrees_and_proposes_its_raw_times(self, frame_rate):
        c = [self._audio(310_000, 338_000), Candidate(MarkerType.INTRO, 60_000, 90_000, S.INTRODB)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            "sources disagree: IntroDB/TheIntroDB, season audio",
        )
        assert (the_marker(d), d.proposed) == (
            None,
            Marker(MarkerType.INTRO, 60_000, 90_000, ("introdb",)),
        )

    @pytest.mark.parametrize("frame_rate", [25.0, 24000 / 1001, None], ids=["25", "23.976", "unknown"])
    def test_raw_online_times_a_servers_marker_agrees_with_are_kept_whatever_the_files_own_audio_says(self, frame_rate):
        # Two agreeing sources outweigh one that disagrees, on a 25 fps file too (a marker made for an earlier file of
        # the item, as Plex's film-rate Bones markers are, never reaches decide).
        c = [self._audio(310_466, 338_206), Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB),
             self._plex(322_622, 354_901)]  # fmt: skip
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, server_markers")
        assert the_marker(d) == Marker(MarkerType.INTRO, 324_000, 354_000, ("introdb", "server_markers"))

    @pytest.mark.parametrize("frame_rate", [25.0, 24000 / 1001, None], ids=["25", "23.976", "unknown"])
    def test_a_servers_marker_confirms_online_times_on_a_file_of_any_rate(self, frame_rate):
        # A native 25 fps show (UK, European, Australian TV): IntroDB and Plex's own marker agree and are both right.
        c = [Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB), self._plex(322_622, 354_901)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, server_markers")
        assert the_marker(d) == Marker(MarkerType.INTRO, 324_000, 354_000, ("introdb", "server_markers"))

    def test_on_a_25_fps_file_a_servers_marker_the_files_own_check_agrees_with_still_counts(self):
        # A 25 fps show timed at its own speed: everything agrees, the server's marker shortens the skip as usual (its
        # later start); the end is season audio's, which reads this file.
        c = [Candidate(MarkerType.INTRO, 300_000, 330_000, S.INTRODB), self._audio(301_000, 331_000),
             self._plex(302_000, 329_500)]  # fmt: skip
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        assert the_marker(d) == Marker(
            MarkerType.INTRO, 302_000, 331_000, ("introdb", "season_audio", "server_markers")
        )

    @pytest.mark.parametrize("frame_rate", [25.0, 24000 / 1001], ids=["25", "23.976"])
    def test_online_and_server_times_that_agree_contradict_a_chapter_at_any_rate(self, frame_rate):
        chapter = Candidate(MarkerType.INTRO, 310_000, 338_000, S.CHAPTERS, origin="Intro")
        c = [chapter, Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB), self._plex(322_622, 354_901)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(MarkerType.INTRO, 310_000, 338_000, ("chapters",))
        assert d.reason == "chapters contradicted by agreeing sources: IntroDB, a server's own marker"

    def test_a_lone_online_answer_still_needs_a_check_against_the_file(self):
        c = [Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB)]
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(MarkerType.INTRO, 324_000, 354_000, ("introdb",))
        assert d.reason == "only IntroDB has the intro; an online answer needs a check against the file"

    def test_skipdb_matches_the_files_own_duration_and_is_never_scaled(self):
        # Never scaled, SkipDB disagrees with season audio and shares only 14 s with it, under 20 s.
        c = [self._audio(310_000, 338_000), Candidate(MarkerType.INTRO, 324_000, 354_000, S.SKIPDB)]
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.NO_EVIDENCE, "sources disagree: season audio, SkipDB")
        assert (the_marker(d), d.proposed) == (
            None,
            Marker(MarkerType.INTRO, 324_000, 354_000, ("skipdb",)),
        )

    @pytest.mark.parametrize(
        ("copied_from", "agrees"), [("introdb", True), ("skipdb", False)], ids=["introdb-copy", "skipdb-copy"]
    )
    def test_an_importer_plugins_copy_of_introdb_is_read_like_introdb(self, copied_from, agrees):
        copy = Candidate(MarkerType.INTRO, 324_000, 354_000, S.SERVER_MARKERS_IMPORTED, origin="jf",
                         copied_from=copied_from)  # fmt: skip
        d = decide([self._audio(310_000, 338_000), copy], self._ctx(25.0), {})[MarkerType.INTRO]
        own = Marker(MarkerType.INTRO, 310_000, 338_000, ("season_audio",))
        if agrees:
            # Scaled, the copy agrees; being a server's marker it only lets season audio decide as it would alone.
            assert (d.status, the_marker(d), d.reason) == (
                DecisionStatus.DECIDED,
                own,
                "single source (season_audio)",
            )
        else:
            # Not scaled, the copy disagrees and shares only 14 s, under 20 s.
            assert (d.status, the_marker(d), d.proposed) == (DecisionStatus.NO_EVIDENCE, None, own)
            assert d.reason == "sources disagree: season audio, SkipDB"

    def test_a_scaled_answer_agreeing_with_a_servers_own_marker_decides_like_a_raw_one_would(self):
        # The server's marker was made on this file (it sits at the file's times, not IntroDB's raw ones).
        c = [self._plex(310_000, 338_000), Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB)]
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        assert d.status is DecisionStatus.DECIDED
        start, end = round(324_000 * self.FILM_ON_PAL), round(354_000 * self.FILM_ON_PAL)
        assert the_marker(d) == Marker(MarkerType.INTRO, start, end, ("introdb", "server_markers"))

    @pytest.mark.parametrize(
        ("text_at", "decided_by"),
        [(2_398_000, ("introdb", "credits_text")), (2_300_000, ("credits_text",))],
        ids=["agrees-scaled", "agrees-neither-way"],
    )
    def test_credits_timed_on_the_longer_film_release_are_read_scaled_though_raw_they_start_past_the_end(
        self, text_at, decided_by
    ):
        # The film-rate release runs 4.3 % longer: its credits at 41:40-43:24 start after this 41:38 file ends.
        # Scaled they start at 39:57.6; only when that agrees with another source do they count.
        text = Candidate(MarkerType.CREDITS, text_at, None, S.CREDITS_TEXT)
        online = Candidate(MarkerType.CREDITS, 2_500_000, 2_604_000, S.INTRODB)
        ctx = self._ctx(25.0, types=(MarkerType.CREDITS,))
        assert sanity_problem(online, ctx) == "starts past the end of the file"
        d = decide([text, online], ctx, {})[MarkerType.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).decided_by == decided_by
        expected_start = round(2_500_000 * self.FILM_ON_PAL) if "introdb" in decided_by else text_at
        assert the_marker(d).start_ms == expected_start

    @pytest.mark.parametrize(
        ("frame_rate", "reason"),
        [
            (25.0, "sources agree: credits_text, introdb; start from credit text"),
            (29.97, "single source (credits_text); sources disagree: credit text, IntroDB/TheIntroDB"),
        ],
    )
    def test_a_roll_found_at_the_start_on_the_files_clock_agrees_with_the_online_answer(self, frame_rate, reason):
        # IntroDB timed a film-rate release; on this 25 fps file the credits come 4.1 % sooner, where the frames
        # found them.
        duration_ms = 1_500_000
        ctx = DecisionContext(
            duration_ms, False, frozenset({T.CREDITS}),
            ("credits_text", "introdb"), credits_window_ms=0, credits_scan_window_ms=450_000, frame_rate=frame_rate,
        )  # fmt: skip
        evidence = [
            Candidate(T.CREDITS, 1_346_000, None, S.INTRODB),
            Candidate(T.CREDITS, 1_291_000, None, S.CREDITS_TEXT),
        ]
        decision = decide(evidence, ctx, {})[T.CREDITS]
        assert (decision.status, [m.start_ms for m in decision.markers], decision.reason) == (
            DecisionStatus.DECIDED,
            [1_291_000],
            reason,
        )


class TestListingsMovedByTheSeason:
    """Below Deck: TheIntroDB times the titles on a release without the channel's logo, 10 s earlier than this file."""

    HEARD = intro(S.SEASON_AUDIO, 93_000, 108_000)
    LISTED = intro(S.THEINTRODB, 83_000, 98_000)

    @staticmethod
    def _decide(*candidates, shift=10_000, locked=None, **kwargs):
        moved = replace(ctx(**kwargs), listing_shifts_ms={S.THEINTRODB: shift})
        return decide(list(candidates), moved, locked or {})

    def test_the_listing_confirms_what_the_file_plays(self):
        d = self._decide(self.HEARD, self.LISTED)[T.INTRO]
        assert d.reason.startswith(f"{LISTING_MOVED_REASON}; sources agree")
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(93_000, 108_000)]
        assert set(the_marker(d).decided_by) == {"theintrodb", "season_audio"}

    @pytest.mark.parametrize("shifts", [{}, {S.INTRODB: 10_000}, {S.THEINTRODB: 20_000}])
    def test_only_by_a_shift_of_its_own_source_that_fits(self, shifts):
        d = decide([self.HEARD, self.LISTED], replace(ctx(), listing_shifts_ms=shifts), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE

    def test_a_small_shift_gives_the_start_back(self):
        """Close enough to agree as they are, but the titles would start where they're listed."""
        cands = [self.HEARD, intro(S.THEINTRODB, 97_000, 112_000)]
        assert the_marker(decide(cands, ctx(), {})[T.INTRO]).start_ms == 97_000
        assert the_marker(self._decide(*cands, shift=-4_000)[T.INTRO]).start_ms == 93_000

    def test_a_listing_another_source_has_too_stays(self):
        cands = [self.HEARD, self.LISTED, intro(S.SKIPDB, 83_000, 98_000)]
        assert self._decide(*cands) == decide(cands, ctx(), {})

    def test_chapters_are_still_heard(self):
        """What the moved listing can't decide is decided as listed."""
        cands = [self.HEARD, self.LISTED, intro(S.CHAPTERS, 300_000, 330_000)]
        assert self._decide(*cands) == decide(cands, ctx(), {})

    def test_what_is_decided_as_listed_comes_before_a_contradiction_settled_from_the_moved_times(self):
        server = intro(S.SERVER_MARKERS, 200_000, 230_000, "plex-1")
        cands = [self.HEARD, self.LISTED, intro(S.SKIPDB, 200_000, 230_000), server]
        d = self._decide(*cands)
        assert d == decide(cands, ctx(), {})
        assert [(m.start_ms, m.end_ms) for m in d[T.INTRO].markers] == [(200_000, 230_000)]

    def test_the_moved_times_settle_a_contradiction_nothing_else_decides(self):
        cands = [
            self.HEARD,
            self.LISTED,
            intro(S.SKIPDB, 200_000, 230_000),
            intro(S.SERVER_MARKERS, 200_000, 230_000, "plex-1"),
            intro(S.INTRODB, 300_000, 330_000),
            intro(S.SERVER_MARKERS, 300_000, 330_000, "plex-2"),
        ]
        assert decide(cands, ctx(), {})[T.INTRO].status is DecisionStatus.NO_EVIDENCE
        d = self._decide(*cands)[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(93_000, 108_000)]
        assert d.reason.startswith(f"{LISTING_MOVED_REASON}; sources agree")

    def test_other_types_and_locks_stay(self):
        lock = (Marker(T.INTRO, 1_000, 30_000, ("user",), locked=True),)
        listed_credits = [credits(S.THEINTRODB, DUR - 60_000), credits(S.CREDITS_TEXT, DUR - 60_000)]
        d = self._decide(self.HEARD, self.LISTED, *listed_credits, locked={T.INTRO: lock})
        assert (d[T.INTRO].markers, d[T.INTRO].reason) == (lock, "locked by user")
        assert the_marker(d[T.CREDITS]).start_ms == DUR - 60_000


class TestListingShift:
    @pytest.mark.parametrize(
        ("listed", "shift"),
        [
            ((83_000, 98_000), 10_000),
            ((84_000, 97_000), 10_000),
            ((103_000, 118_000), -10_000),
            ((83_000, 94_000), None),
            ((83_000, 101_000), 8_500),
            ((83_000, 101_001), None),
        ],
    )
    def test_only_titles_of_one_length_are_the_same(self, listed, shift):
        heard = intro(S.SEASON_AUDIO, 93_000, 108_000)
        assert listing_shift_ms(intro(S.INTRODB, *listed), heard, DUR) == shift


class TestFileClockMayMatter:
    """The frame rate is read for a decision only when reading an online answer on the file's clock could change it:
    the answer has a candidate of its type from another group to agree with, and doesn't agree with any as it is (a
    raw reading that agrees is kept unscaled), or its raw times fall outside the file."""

    DUR = 2_498_304  # Bones S07E01, 25 fps

    @pytest.mark.parametrize(
        ("candidates", "may_matter"),
        [
            ([Candidate(T.INTRO, 324_000, 354_000, S.INTRODB)], False),
            (
                [
                    Candidate(T.INTRO, 324_000, 354_000, S.INTRODB),
                    Candidate(T.CREDITS, 2_400_000, None, S.CREDITS_TEXT),
                ],
                False,
            ),
            (
                [
                    Candidate(T.INTRO, 324_000, 354_000, S.INTRODB),
                    Candidate(T.INTRO, 320_000, 353_000, S.THEINTRODB),
                ],
                False,
            ),
            (
                [
                    Candidate(T.INTRO, 324_000, 354_000, S.INTRODB),
                    Candidate(T.INTRO, 322_000, 352_000, S.SEASON_AUDIO),
                ],
                False,
            ),
            (
                [
                    Candidate(T.INTRO, 324_000, 354_000, S.INTRODB),
                    Candidate(T.INTRO, 310_000, 338_000, S.SEASON_AUDIO),
                ],
                True,
            ),
            (
                [
                    Candidate(T.CREDITS, 2_520_000, 2_560_000, S.INTRODB),
                    Candidate(T.CREDITS, 2_418_000, None, S.CREDITS_TEXT),
                ],
                True,
            ),
            (
                [
                    Candidate(T.CREDITS, 2_500_500, None, S.INTRODB),
                    Candidate(T.CREDITS, 2_498_000, None, S.CREDITS_TEXT),
                ],
                True,
            ),
            (
                [
                    Candidate(T.INTRO, 5_000, 35_000, S.SEASON_AUDIO),
                    Candidate(T.INTRO, 5_000, 34_000, S.CHAPTERS),
                ],
                False,
            ),
        ],
        ids=[
            "online-alone",
            "another-type-only",
            "same-group-only",
            "agrees-as-it-is",
            "disagrees-as-it-is",
            "credits-disagree",
            "starts-past-the-file",
            "no-online-answer",
        ],
    )
    def test_the_cells(self, candidates, may_matter):
        assert file_clock_may_matter(candidates, self.DUR) is may_matter


class TestAnotherReleasesIntroBesideSeasonAudio:
    """Westworld S03E03-E08's IntroDB intros have season audio's
    length (within 5 s) but sit 50-80 s earlier: a release without the episode's recap. An IntroDB or TheIntroDB intro
    (or an importer plugin's copy of one) agreeing with no other source, with season audio's length and a start more
    than 15 s from it, both at least 30 s long or the show's name on screen in season audio's, is that intro on another
    release's clock and is left out, so season audio decides as it would alone. A few seconds' shift is two answers
    disagreeing about one segment's edges (Daredevil S03, Invasion S03: season audio wrong), and a short one matches by
    chance (The Big Door Prize's 16 s card)."""

    WW_S03E03 = 3_573_574
    DISAGREE = "sources disagree: IntroDB/TheIntroDB, season audio"

    @staticmethod
    def _audio(start, end, source=S.SEASON_AUDIO):
        return Candidate(T.INTRO, start, end, source, 1.0, "5/5")

    def _decide(self, cands, duration=DUR):
        x = ctx(duration=duration, types=(T.INTRO,))
        results = [decide(list(p), x, {})[T.INTRO] for p in itertools.permutations(cands)]
        assert all(r == results[0] for r in results)
        return results[0]

    def test_westworld_s03e03_season_audio_decides(self):
        d = self._decide([intro(S.INTRODB, 243_000, 341_000), self._audio(293_253, 390_838)], self.WW_S03E03)
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "single source (season_audio)")
        assert the_marker(d) == Marker(T.INTRO, 293_253, 390_838, ("season_audio",))

    def test_westworld_s03e07_five_seconds_longer_leaves_the_part_they_share(self):
        d = self._decide([intro(S.INTRODB, 232_000, 334_000), self._audio(288_051, 385_018)], 3_617_638)
        assert d.markers == (Marker(T.INTRO, 288_051, 334_000, ("introdb", "season_audio")),)
        assert d.reason.startswith(SHARED_PART_REASON)

    DISAGREEING = (intro(S.INTRODB, 285_000, 345_000), Candidate(T.INTRO, 300_000, 360_000, S.SEASON_AUDIO, 1.0, "5/5"))

    @pytest.mark.parametrize("server", [(150_000, 210_000), (5_000, 65_000)])
    def test_a_servers_own_intro_elsewhere_stays_instead_of_the_part_they_share(self, server):
        assert self._decide(self.DISAGREEING).reason.startswith(SHARED_PART_REASON)

        d = self._decide([*self.DISAGREEING, intro(S.SERVER_MARKERS, *server)])

        # Nothing is written, so the server keeps its own intro.
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    def test_a_server_intro_the_sanity_checks_reject_doesnt_hold_the_shared_part_back(self):
        late = intro(S.SERVER_MARKERS, 600_000, 660_000)  # past 35% of the file with nothing to back it

        d = self._decide([*self.DISAGREEING, late])

        assert d.markers == (Marker(T.INTRO, 300_000, 345_000, ("introdb", "season_audio")),)

    @pytest.mark.parametrize(
        ("online", "left_out"),
        [
            ((240_000, 305_000), True),  # 5 s longer
            ((240_000, 305_001), False),  # 5.001 s longer
            ((240_000, 295_000), True),  # 5 s shorter
            ((284_999, 344_999), True),  # starts 15.001 s earlier
            ((285_000, 345_000), False),  # starts 15 s earlier: the same segment's edges disagree
            ((375_001, 435_001), True),  # starts 75 s later
        ],
    )
    def test_the_length_and_shift_bounds(self, online, left_out):
        # Left out, season audio decides alone; kept, the two disagree and only 20 s they share decides.
        d = self._decide([intro(S.INTRODB, *online), self._audio(300_000, 360_000)])
        own = Marker(T.INTRO, 300_000, 360_000, ("season_audio",))
        if left_out:
            assert (d.status, the_marker(d), d.reason) == (
                DecisionStatus.DECIDED,
                own,
                "single source (season_audio)",
            )
        elif (shared := min(online[1], 360_000) - 300_000) >= 20_000:
            assert d.markers == (Marker(T.INTRO, 300_000, 300_000 + shared, ("introdb", "season_audio")),)
            assert d.reason.startswith(SHARED_PART_REASON)
        else:
            assert (d.status, the_marker(d), d.reason) == (
                DecisionStatus.NO_EVIDENCE,
                None,
                self.DISAGREE,
            )
            assert d.proposed == Marker(T.INTRO, *online, ("introdb",))

    @pytest.mark.parametrize(("length", "left_out"), [(29_999, False), (30_000, True)])
    def test_both_must_be_at_least_30_seconds_long(self, length, left_out):
        d = self._decide([intro(S.INTRODB, 250_000, 250_000 + length), self._audio(300_000, 300_000 + length)])
        own = Marker(T.INTRO, 300_000, 300_000 + length, ("season_audio",))
        if left_out:
            assert (d.status, the_marker(d), d.reason) == (
                DecisionStatus.DECIDED,
                own,
                "single source (season_audio)",
            )
        else:
            assert (d.status, the_marker(d), d.reason) == (
                DecisionStatus.NO_EVIDENCE,
                None,
                self.DISAGREE,
            )

    @pytest.mark.parametrize("shows_name", [True, False, None])
    @pytest.mark.parametrize(
        ("listed", "heard"),
        [((29_850, 49_660), (0, 20_805)), ((17_090, 36_900), (124, 18_576))],
        ids=["top-gear-s04e04", "top-gear-s04e05"],
    )
    def test_a_shorter_one_counts_when_the_shows_name_is_on_screen_in_season_audios(self, listed, heard, shows_name):
        d = self._decide([intro(S.INTRODB, *listed), replace(self._audio(*heard), shows_name=shows_name)])
        assert [(m.start_ms, m.end_ms, m.decided_by) for m in d.markers] == (
            [(*heard, ("season_audio",))] if shows_name else []
        )

    @pytest.mark.parametrize(
        ("source", "copied_from", "left_out"),
        [
            (S.INTRODB, "", True),
            (S.THEINTRODB, "", True),
            (S.SERVER_MARKERS_IMPORTED, "introdb", True),
            (S.SKIPDB, "", False),
            (S.SERVER_MARKERS_IMPORTED, "skipdb", False),
        ],
        ids=["introdb", "theintrodb", "introdb-copy", "skipdb", "skipdb-copy"],
    )
    def test_only_answers_timed_on_any_release_are_read_this_way(self, source, copied_from, left_out):
        other = Candidate(T.INTRO, 243_000, 341_000, source, origin="x", copied_from=copied_from)
        d = self._decide([other, self._audio(293_253, 390_838)], self.WW_S03E03)
        own = Marker(T.INTRO, 293_253, 390_838, ("season_audio",))
        if left_out:
            assert (d.status, the_marker(d), d.reason) == (
                DecisionStatus.DECIDED,
                own,
                "single source (season_audio)",
            )
        else:  # a SkipDB answer is timed on this file: it disagrees, so only the part they share counts
            (marker,) = d.markers
            assert (marker.start_ms, marker.end_ms) == (293_253, 341_000)
            assert set(marker.decided_by) == {source.value, "season_audio"}
            assert d.reason.startswith(SHARED_PART_REASON)

    def test_an_answer_another_source_agrees_with_is_kept(self):
        plex = intro(S.SERVER_MARKERS, 243_500, 340_000, "plex")
        d = self._decide([intro(S.INTRODB, 243_000, 341_000), plex, self._audio(293_253, 390_838)], self.WW_S03E03)
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, server_markers")

    def test_the_previous_seasons_audio_is_no_such_check(self):
        # The hint never decides alone, so the disagreement leaves the intro undecided.
        cands = [intro(S.INTRODB, 243_000, 341_000), self._audio(293_253, 390_838, S.SEASON_AUDIO_PREVIOUS)]
        d = self._decide(cands, self.WW_S03E03)
        assert (d.status, the_marker(d), d.reason) == (DecisionStatus.NO_EVIDENCE, None, self.DISAGREE)
        assert d.proposed == Marker(T.INTRO, 243_000, 341_000, ("introdb",))


class TestHowCloseAMovedListingMustBeHeard:
    """The listing is at 83 to 98 s and moves 10 s, to 93 to 108 s."""

    @pytest.mark.parametrize(("start_off", "end_off", "moves"), [
        (3_000, 0, True), (3_001, 0, False), (0, 3_000, True), (0, 3_001, False), (-3_000, -3_000, True),
    ])  # fmt: skip
    def test_both_edges_must_be_heard_within_3s(self, start_off, end_off, moves):
        heard = intro(S.SEASON_AUDIO, 93_000 + start_off, 108_000 + end_off)
        listed = intro(S.THEINTRODB, 83_000, 98_000)
        out = moved_listings([heard, listed], replace(ctx(), listing_shifts_ms={S.THEINTRODB: 10_000}))
        assert (out is not None) is moves

    def test_without_a_shift_for_its_source_nothing_moves(self):
        heard = intro(S.SEASON_AUDIO, 83_000, 98_000)
        assert moved_listings([heard, intro(S.THEINTRODB, 83_000, 98_000)], ctx()) is None


class TestWhichTimesOfAScaledAnswerCount:
    """A 25 fps file and an IntroDB answer from a film-rate release."""

    FRAME_RATE = 25.0

    @pytest.mark.parametrize(
        ("raw_start", "audio_start", "read_start"),
        [(100_000, 98_952, 95_904), (100_024, 98_976, 100_024)],
        ids=["2000-ms-further-once-scaled", "2001-ms-further"],
    )
    def test_an_intro_keeps_its_start_when_scaling_takes_it_over_2_s_further_off(
        self, raw_start, audio_start, read_start
    ):
        answers = [intro(S.INTRODB, raw_start, 200_000), intro(S.SEASON_AUDIO, audio_start, 191_808)]
        read = on_file_clock(answers, replace(ctx(), frame_rate=self.FRAME_RATE))
        assert (read[0].start_ms, read[0].end_ms) == (read_start, 191_808)

    def test_credits_are_read_scaled_even_where_the_raw_start_is_nearer(self):
        """The raw answer ends past the file, so only its scaled reading counts, although its raw start agrees too."""
        short = replace(ctx(duration=390_000), frame_rate=self.FRAME_RATE)
        answers = [credits(S.INTRODB, 310_000, 396_000), credits(S.SKIPDB, 306_800)]
        read = on_file_clock(answers, short)
        assert [(c.source, c.start_ms) for c in read] == [(S.INTRODB, 297_303), (S.SKIPDB, 306_800)]


class TestWhenTheFrameRateIsNotRead:
    def test_sources_that_disagree_without_an_online_answer_do_not_need_it(self):
        answers = [intro(S.SEASON_AUDIO, 5_000, 35_000), intro(S.CHAPTERS, 5_000, 90_000)]
        assert file_clock_may_matter(answers, DUR) is False

    def test_nothing_is_past_the_end_of_a_file_of_unknown_length(self):
        answers = [credits(S.INTRODB, 1_250_000), credits(S.CREDITS_TEXT, 1_252_000)]
        assert file_clock_may_matter(answers, 0) is False

    def test_an_answer_starting_where_the_file_ends_is_outside_it(self):
        answers = [credits(S.INTRODB, DUR), credits(S.CREDITS_TEXT, DUR - 1_000)]
        assert file_clock_may_matter(answers, DUR) is True


class TestWhatStopsAListingBeingMoved:
    """TheIntroDB lists the titles 10 s before the file plays them; other episodes are off by the same."""

    LISTED = intro(S.THEINTRODB, 20_000, 80_000)
    HEARD = intro(S.SEASON_AUDIO, 30_000, 90_000)

    def _ctx(self):
        return replace(ctx(), listing_shifts_ms={S.THEINTRODB: 10_000})

    @pytest.mark.parametrize(
        "chapter",
        [credits(S.CHAPTERS, 1_200_000), intro(S.CHAPTERS, 900_000, 930_000)],
        ids=["a-credits-chapter", "an-intro-chapter-too-late-to-be-one"],
    )
    def test_only_a_sane_intro_chapter_does(self, chapter):
        moved = moved_listings([self.LISTED, self.HEARD, chapter], self._ctx())
        assert moved is not None
        assert (moved[0].start_ms, moved[0].end_ms) == (30_000, 90_000)

    def test_another_listing_at_the_moved_time_is_no_hearing(self):
        assert moved_listings([self.LISTED, intro(S.INTRODB, 30_000, 90_000)], self._ctx()) is None

    def test_a_listed_recap_stays_where_it_is(self):
        recap = Candidate(T.RECAP, 20_000, 80_000, S.THEINTRODB)
        assert moved_listings([recap, self.HEARD], self._ctx()) is None


class TestMovedListingsAgainstAContradiction:
    """A listing moved by the season, where agreeing sources contradict each other."""

    # Two sources agree on an intro the season's sound doesn't have.
    ELSEWHERE = [intro(S.SKIPDB, 200_000, 260_000), intro(S.INTRODB, 200_000, 260_000)]
    HEARD = intro(S.SEASON_AUDIO, 93_000, 140_000)
    LISTED = intro(S.THEINTRODB, 83_000, 130_000)

    @staticmethod
    def _decide(cands, **kwargs):
        moved = replace(ctx(), listing_shifts_ms={S.THEINTRODB: 10_000})
        return decide(cands, moved, {}, **kwargs)[T.INTRO]

    def test_the_times_as_listed_decide_before_a_contradiction_is_settled_from_the_moved_ones(self):
        d = self._decide([self.HEARD, self.LISTED, *self.ELSEWHERE])
        assert (d.status, d.rule) != (DecisionStatus.DECIDED, Rule.LISTING_MOVED)
        assert the_marker(d).start_ms == 200_000

    def test_a_contradiction_is_settled_from_the_moved_times_before_the_listed_ones(self):
        overlapping = [*self.ELSEWHERE, intro(S.INTRODB, 200_000, 290_000, "b")]
        overlapping.append(intro(S.SKIPDB, 200_000, 290_000, "b"))
        d = self._decide([self.HEARD, self.LISTED, *overlapping])
        assert (d.rule, the_marker(d).start_ms) == (Rule.LISTING_MOVED, 93_000)

    def test_no_contradiction_is_settled_from_the_moved_times_when_none_is_asked_for(self):
        listed_conflict = [*self.ELSEWHERE, intro(S.INTRODB, 300_000, 360_000, "b")]
        listed_conflict.append(intro(S.SERVER_MARKERS, 300_000, 360_000))
        d = self._decide([self.HEARD, self.LISTED, *listed_conflict], settle_intro=False)
        assert d.status is DecisionStatus.NO_EVIDENCE

    def test_moved_times_that_decide_nothing_leave_the_answer_as_listed(self):
        context = replace(ctx(), listing_shifts_ms={S.THEINTRODB: -10_000}, copied_opening_unheard=True)
        cands = [intro(S.SEASON_AUDIO, 1_000, 16_000), intro(S.THEINTRODB, 11_000, 26_000)]
        assert decide(cands, context, {})[T.INTRO].rule is Rule.COPIED_OPENING
