"""What changes a result after the first decision: a server's later start, a contradiction settled."""

import itertools
from dataclasses import replace

import pytest

from media_preview_generator.marker_types import Candidate, Marker
from media_preview_generator.markers.decide import (
    decide,
    rests_on_a_disagreement,
)
from media_preview_generator.markers.decide_agreement import confirmed_early_credits, tolerance_ms
from media_preview_generator.markers.decide_chapters import (
    TEXT_CHECKS_CHAPTER_REASON,
    TEXT_OVER_CHAPTER_REASON,
    chapter_over_story,
)
from media_preview_generator.markers.decide_model import (
    DecisionStatus,
    TypeDecision,
)
from media_preview_generator.markers.decide_refine import (
    shorten_to_server_markers,
    shortened_by,
)
from media_preview_generator.markers.decision_rules import Note, Rule
from media_preview_generator.markers.store_rows import read_sentence
from tests.markers.decision_helpers import DUR, MOVIE_DUR, S, T, credits, ctx, intro, spans, the_marker


def _permutations(cands):
    return [list(p) for p in itertools.permutations(cands)]


class TestServerMarkersShortenTheDecidedEdge:
    """Rule 7: once credits or a preview are decided, the servers' own markers pull the start later, toward a shorter
    skip. Intros and recaps never move (frame check on a scale run: every intro end was already right)."""

    PLEX_CREDITS = credits(S.SERVER_MARKERS, 1_255_500, None, "plex-1")  # 16.5 s after 1_239_000

    @pytest.mark.parametrize(
        ("decided", "server", "marker", "reason"),
        [
            # Avatar (2009): the "End Credits" chapter starts on the last story shot; Plex's own credits start 16.5 s
            # later, on the roll
            (
                [credits(S.CHAPTERS, 5_500_000)],
                credits(S.SERVER_MARKERS, 5_516_500, None, "plex-1"),
                Marker(T.CREDITS, 5_516_500, MOVIE_DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (plex-1)",
            ),
            (
                [credits(S.CHAPTERS, 1_239_000)],
                PLEX_CREDITS,
                Marker(T.CREDITS, 1_255_500, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (plex-1)",
            ),
            (
                [credits(S.THEINTRODB, 1_239_000), credits(S.SKIPDB, 1_241_000)],
                PLEX_CREDITS,
                Marker(T.CREDITS, 1_255_500, DUR, ("theintrodb", "skipdb", "server_markers")),
                "sources agree: theintrodb, skipdb; start shortened to the server's own marker (plex-1)",
            ),
            # a Jellyfin server's own preview segment starts 15 s after a "Preview" chapter
            (
                [Candidate(T.PREVIEW, 1_280_000, None, S.CHAPTERS)],
                Candidate(T.PREVIEW, 1_295_000, None, S.SERVER_MARKERS, origin="jf-1"),
                Marker(T.PREVIEW, 1_295_000, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (jf-1)",
            ),
        ],
        ids=["movie-chapter-credits", "chapter-credits", "agreed-credits", "chapter-preview"],
    )
    def test_the_start_moves_to_the_servers_own_marker(self, decided, server, marker, reason):
        movie = decided[0].start_ms >= 5_000_000
        x = ctx(is_movie=movie, duration=MOVIE_DUR if movie else DUR, types=(marker.type,))
        for order in _permutations([*decided, server]):
            d = decide(order, x, {})[marker.type]
            assert d.status is DecisionStatus.DECIDED
            assert (the_marker(d), d.proposed, d.reason) == (marker, None, reason)
        assert shortened_by(d) == (server.origin,)
        # Without the server's marker the same sources decide the longer skip.
        d = decide(decided, x, {})[marker.type]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).start_ms < marker.start_ms
        assert "server_markers" not in the_marker(d).decided_by

    @pytest.mark.parametrize(
        ("decided", "servers", "marker", "reason"),
        [
            # Plex's intro ends 7 s before the chapter's (it stops partway through the opening)
            (
                [intro(S.CHAPTERS, 126_771, 157_000)],
                [intro(S.SERVER_MARKERS, 127_000, 150_000, "plex-1")],
                Marker(T.INTRO, 126_771, 157_000, ("chapters",)),
                "chapters",
            ),
            (
                [intro(S.THEINTRODB, 126_000, 157_000), intro(S.SKIPDB, 126_500, 158_000)],
                [
                    intro(S.SERVER_MARKERS, 127_000, 150_000, "plex-1"),
                    intro(S.SERVER_MARKERS, 127_000, 146_000, "jf-1"),
                ],
                Marker(T.INTRO, 126_500, 157_000, ("theintrodb", "skipdb")),
                "sources agree: theintrodb, skipdb",
            ),
            (
                [Candidate(T.RECAP, 20_000, 60_000, S.CHAPTERS)],
                [Candidate(T.RECAP, 20_000, 45_000, S.SERVER_MARKERS, origin="jf-1")],
                Marker(T.RECAP, 20_000, 60_000, ("chapters",)),
                "chapters",
            ),
        ],
        ids=["chapter-intro", "agreed-intro-two-servers", "chapter-recap"],
    )
    def test_an_intro_or_recap_is_never_shortened_by_an_earlier_server_end(self, decided, servers, marker, reason):
        x = ctx(types=(marker.type,))
        for order in _permutations([*decided, *servers]):
            d = decide(order, x, {})[marker.type]
            assert d.status is DecisionStatus.DECIDED
            assert (the_marker(d), d.proposed, d.reason) == (marker, None, reason)

    @pytest.mark.parametrize(
        ("server_start", "end", "shortened"),
        [
            (1_244_000, None, False),  # exactly 5 s after the start: online times that close are nearly always right
            (1_244_001, None, True),
            (
                1_249_000,
                None,
                True,
            ),  # Guardians of the Galaxy S01E07, 1923 S01E05: the online start cuts the last scene
            (1_230_000, None, False),  # an earlier start would lengthen the skip
            (1_249_000, 1_254_000, False),  # exactly 5 s before the end: the skip would all but vanish
            (1_249_000, 1_254_001, True),
        ],
    )
    @pytest.mark.parametrize("online", [S.THEINTRODB, S.INTRODB, S.SKIPDB])
    def test_credits_only_online_databases_timed_move_from_5_s(self, online, server_start, end, shortened):
        cands = [credits(online, 1_239_000, end), credits(S.SERVER_MARKERS, server_start, None, "plex-1")]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).start_ms == (server_start if shortened else 1_239_000)
        assert ("shortened" in d.reason) is shortened

    @pytest.mark.parametrize(
        ("plex", "jellyfin", "start"),
        [
            (1_246_000, 1_269_000, 1_246_000),  # Plex nearly agrees: Jellyfin's far later start doesn't outrank it
            (1_246_000, 1_248_000, 1_248_000),  # both nearly agree: the later one
        ],
    )
    def test_a_server_that_nearly_agrees_outranks_a_far_later_one(self, plex, jellyfin, start):
        cands = [
            credits(S.SKIPDB, 1_239_000),
            credits(S.SERVER_MARKERS, plex, None, "plex-1"),
            credits(S.SERVER_MARKERS, jellyfin, None, "jf-1"),
        ]
        assert the_marker(decide(cands, ctx(), {})[T.CREDITS]).start_ms == start

    def test_a_movies_online_credits_still_move_from_10_s(self):
        # Batman Returns, Flight: the online start is at the cut to black, the server's a few seconds into the roll.
        start = MOVIE_DUR - 400_000
        cands = [credits(S.SKIPDB, start), credits(S.SERVER_MARKERS, start + 9_000, None, "plex-1")]
        assert the_marker(decide(cands, ctx(is_movie=True, duration=MOVIE_DUR), {})[T.CREDITS]).start_ms == start

    @pytest.mark.parametrize("read", [S.CHAPTERS, S.CREDITS_TEXT])
    def test_credits_read_from_the_file_still_move_from_10_s(self, read):
        # The server's own detection is often a few seconds late, and a read of this file isn't early.
        cands = [
            credits(read, 1_239_000),
            credits(S.THEINTRODB, 1_239_000),
            credits(S.SERVER_MARKERS, 1_248_000, None, "plex-1"),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert the_marker(d).start_ms == 1_239_000

    @pytest.mark.parametrize(
        ("server_start", "shortened"),
        [
            (1_249_000, False),  # exactly the 10 s tolerance after the start
            (1_249_001, True),
            (1_290_000, False),  # exactly 10 s before the end: the skip would all but vanish
            (1_289_999, True),
            (1_230_000, False),  # an earlier start would lengthen the skip
            (1_200_000, False),
            (1_310_000, False),  # starts after the decided credits end
        ],
    )
    def test_credits_bounds(self, server_start, shortened):
        chapter = credits(S.CHAPTERS, 1_239_000, 1_300_000)
        server = credits(S.SERVER_MARKERS, server_start, None, "plex-1")
        d = decide([chapter, server], ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        if shortened:
            assert the_marker(d) == Marker(T.CREDITS, server_start, 1_300_000, ("chapters", "server_markers"))
            assert d.reason == "chapters; start shortened to the server's own marker (plex-1)"
        else:
            assert (the_marker(d), d.reason) == (
                Marker(T.CREDITS, 1_239_000, 1_300_000, ("chapters",)),
                "chapters",
            )

    @pytest.mark.parametrize(
        ("servers", "marker", "reason"),
        [
            # the latest start wins, whichever server it came from
            (
                [
                    credits(S.SERVER_MARKERS, 1_255_000, None, "plex-1"),
                    credits(S.SERVER_MARKERS, 1_262_000, None, "jf-1"),
                ],
                Marker(T.CREDITS, 1_262_000, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (jf-1)",
            ),
            (
                [
                    credits(S.SERVER_MARKERS, 1_262_000, None, "plex-1"),
                    credits(S.SERVER_MARKERS, 1_262_000, None, "jf-1"),
                ],
                Marker(T.CREDITS, 1_262_000, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (jf-1, plex-1)",
            ),
            # servers that split their credits: each offers its first piece inside the skip, the latest offer wins
            # (the latest piece overall, 1290 s, would skip Jellyfin's gap)
            (
                [
                    credits(S.SERVER_MARKERS, 1_255_000, 1_275_000, "plex-1"),
                    credits(S.SERVER_MARKERS, 1_280_000, None, "plex-1"),
                    credits(S.SERVER_MARKERS, 1_262_000, 1_285_000, "jf-1"),
                    credits(S.SERVER_MARKERS, 1_290_000, None, "jf-1"),
                ],
                Marker(T.CREDITS, 1_262_000, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (jf-1)",
            ),
            # a server whose own credits agree with the decided start blocks it, whatever another server says
            (
                [
                    credits(S.SERVER_MARKERS, 1_242_000, None, "plex-1"),
                    credits(S.SERVER_MARKERS, 1_262_000, None, "jf-1"),
                ],
                Marker(T.CREDITS, 1_239_000, DUR, ("chapters",)),
                "chapters",
            ),
            # an open-ended own marker (Emby's CreditsStart, Plex's final credits) that started 19 s before the decided
            # start covers it: that server says the credits are running, so another server's later start is ignored
            (
                [
                    credits(S.SERVER_MARKERS, 1_220_000, None, "emby-1"),
                    credits(S.SERVER_MARKERS, 1_262_000, None, "plex-1"),
                ],
                Marker(T.CREDITS, 1_239_000, DUR, ("chapters",)),
                "chapters",
            ),
            # an importer plugin's copy is crowd data, not checked against this cut: it never shortens
            (
                [credits(S.SERVER_MARKERS_IMPORTED, 1_265_000, None, "jf-1")],
                Marker(T.CREDITS, 1_239_000, DUR, ("chapters",)),
                "chapters",
            ),
            (
                [
                    credits(S.SERVER_MARKERS, 1_252_000, None, "plex-1"),
                    credits(S.SERVER_MARKERS_IMPORTED, 1_265_000, None, "jf-1"),
                ],
                Marker(T.CREDITS, 1_252_000, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (plex-1)",
            ),
        ],
        ids=[
            "latest-start",
            "tied-start",
            "split-credits-latest-first-piece",
            "one-server-agrees",
            "open-ended-own-marker-covers",
            "imported-credits-never",
            "imported-beside-own",
        ],
    )
    def test_several_servers_give_the_shortest_skip_whatever_the_order(self, servers, marker, reason):
        for order in _permutations([credits(S.CHAPTERS, 1_239_000), *servers]):
            d = decide(order, ctx(), {})[marker.type]
            assert d.status is DecisionStatus.DECIDED
            assert (the_marker(d), d.proposed, d.reason) == (marker, None, reason)

    # Avengers Infinity War's shape in a 100-minute movie: Plex splits its credits around a gap (a non-final piece,
    # then the final 12 s), and the chapter's credits run to the end of the file.
    AVENGERS_PLEX = (
        credits(S.SERVER_MARKERS, 5_293_500, 5_897_500, "plex-1"),
        credits(S.SERVER_MARKERS, 5_987_500, None, "plex-1"),
    )

    @pytest.mark.parametrize(
        ("chapter_start", "plex", "start", "reason"),
        [
            # Plex's first piece starts 4.5 s after the chapter: Plex agrees the credits have begun
            (5_289_000, AVENGERS_PLEX, 5_289_000, "chapters"),
            # the chapter starts 33.5 s before Plex's first piece: that piece, not the final 12 s, is the new start
            (
                5_260_000,
                AVENGERS_PLEX,
                5_293_500,
                "chapters; start shortened to the server's own marker (plex-1)",
            ),
            # a piece that covers the chapter's start blocks it
            (
                5_289_000,
                (credits(S.SERVER_MARKERS, 5_250_000, 5_897_500, "plex-1"), AVENGERS_PLEX[1]),
                5_289_000,
                "chapters",
            ),
        ],
        ids=["first-piece-agrees", "first-piece-later", "piece-covers-start"],
    )
    def test_a_server_that_splits_its_credits_never_pulls_the_start_to_its_last_piece(
        self, chapter_start, plex, start, reason
    ):
        x = ctx(is_movie=True, duration=MOVIE_DUR)
        for order in _permutations([credits(S.CHAPTERS, chapter_start), *plex]):
            d = decide(order, x, {})[T.CREDITS]
            assert d.status is DecisionStatus.DECIDED
            by = ("chapters",) if start == chapter_start else ("chapters", "server_markers")
            assert (the_marker(d), d.reason) == (Marker(T.CREDITS, start, MOVIE_DUR, by), reason)

    def test_contradiction_guard_judges_the_edge_the_sources_decided(self):
        # TheIntroDB and SkipDB agree on 1239 s; Plex's 1257 s shortens it. Judged after shortening, the two
        # sources would be an agreeing pair outside the tolerance of their own result.
        cands = [
            credits(S.THEINTRODB, 1_239_000),
            credits(S.SKIPDB, 1_245_000),
            credits(S.SERVER_MARKERS, 1_257_000, None, "plex-1"),
        ]
        for order in _permutations(cands):
            d = decide(order, ctx(), {})[T.CREDITS]
            assert d.status is DecisionStatus.DECIDED
            assert the_marker(d) == Marker(T.CREDITS, 1_257_000, DUR, ("theintrodb", "skipdb", "server_markers"))

    def test_a_shortened_marker_failing_sanity_keeps_the_unshortened_one(self, monkeypatch):
        # A defensive branch: with the real minimum a shortened credits marker always passes sanity (it keeps > 10 s,
        # sanity asks >= 3 s), so the minimum is raised to reach it.
        monkeypatch.setattr("media_preview_generator.markers.decide_model.MIN_SEGMENT_MS", 12_000)
        chapter = credits(S.CHAPTERS, 1_250_000, 1_300_000)
        server = credits(S.SERVER_MARKERS, 1_289_000, None, "plex-1")  # 31 s to the end of the file: sane itself
        d = decide([chapter, server], ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d), d.proposed) == (
            Marker(T.CREDITS, 1_250_000, 1_300_000, ("chapters",)),
            None,
        )
        assert d.reason == "chapters"

    def test_a_locked_marker_is_never_shortened(self):
        lock = Marker(T.CREDITS, 1_239_000, DUR, ("user",), locked=True)
        d = decide([self.PLEX_CREDITS, credits(S.CHAPTERS, 1_239_000)], ctx(), {T.CREDITS: (lock,)})[T.CREDITS]
        assert (d.status, d.markers, d.reason) == (DecisionStatus.DECIDED, (lock,), "locked by user")

    def test_a_server_marker_of_another_type_changes_nothing(self):
        cands = [credits(S.CHAPTERS, 1_239_000), Candidate(T.PREVIEW, 1_255_500, 1_300_000, S.SERVER_MARKERS)]
        d = decide(cands, ctx(types=(T.CREDITS, T.PREVIEW)), {})[T.CREDITS]
        assert (the_marker(d), d.reason) == (Marker(T.CREDITS, 1_239_000, DUR, ("chapters",)), "chapters")

    def test_a_preview_keeps_the_10s_tolerance_that_online_credits_give_up(self):
        cands = [Candidate(T.PREVIEW, 1_225_000, None, S.INTRODB)]
        cands.append(Candidate(T.PREVIEW, 1_233_000, None, S.SERVER_MARKERS, origin="plex"))
        d = decide(cands, ctx(types=(T.PREVIEW,)), {})[T.PREVIEW]
        assert the_marker(d).start_ms == 1_225_000

    def test_only_the_best_ranked_servers_later_sections_are_added(self):
        def server(start, end, origin):
            return credits(S.SERVER_MARKERS, start, end, origin)

        cands = [credits(S.CHAPTERS, 1_090_000, 1_150_000)]
        cands += [server(1_100_000, 1_150_000, "a"), server(1_250_000, 1_300_000, "a")]
        cands += [server(1_090_000, 1_150_000, "b"), server(1_200_000, 1_220_000, "b")]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert [m.start_ms for m in d.markers][1:] == [1_250_000]


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("chapters; start shortened to the server's own marker (plex-1)", ("plex-1",)),
        ("sources agree: theintrodb, skipdb; start shortened to the server's own marker (a, b)", ("a", "b")),
        ("chapters; start shortened to the server's own marker", ()),
        ("chapters", None),
        ("", None),
    ],
)
def test_shortened_by_reads_back_the_reason_decide_writes(reason, expected):
    assert shortened_by(read_sentence(reason)) == expected


class TestAgreeingSourcesContradictAChapter:
    """Issue #629: a file whose sources contradict its chapter gets the answer a read of the file settles, else what
    the sources have in common."""

    def _credits(self, cands, x=None):
        d = decide(cands, x or ctx(), {})[T.CREDITS]
        assert decide(cands[::-1], x or ctx(), {})[T.CREDITS] == d
        return d

    def _intro(self, cands, x=None):
        d = decide(cands, x or ctx(), {})[T.INTRO]
        assert decide(cands[::-1], x or ctx(), {})[T.INTRO] == d
        return d

    def test_online_answers_agreeing_with_each_other_do_not_outvote_credit_text(self):
        # Family Guy S10E09: credit text and TheIntroDB agree; SkipDB agrees only with TheIntroDB.
        cands = [
            credits(S.CHAPTERS, 1_283_000, 1_293_200),
            credits(S.CREDITS_TEXT, 1_256_000),
            credits(S.THEINTRODB, 1_255_800),
            credits(S.SKIPDB, 1_245_900, 1_293_200),
        ]
        d = self._credits(cands)
        assert (d.status, the_marker(d).start_ms) == (DecisionStatus.DECIDED, 1_256_000)
        assert d.reason.startswith(TEXT_OVER_CHAPTER_REASON)

    def test_credit_text_agreeing_with_a_chapter_backs_it_against_an_agreeing_pair(self):
        # Suits S02E04: the chapter decided alone, credit text agrees, IntroDB and SkipDB start 12 s later.
        cands = [
            credits(S.CHAPTERS, 1_260_000, DUR),
            credits(S.CREDITS_TEXT, 1_263_000),
            credits(S.INTRODB, 1_272_000, 1_310_000),
            credits(S.SKIPDB, 1_272_000, 1_310_000),
        ]
        d = self._credits(cands)
        assert d.markers == (Marker(T.CREDITS, 1_260_000, DUR, ("chapters", "credits_text")),)
        assert d.reason == (
            "chapters, credit text agrees; agreeing sources contradict the result: IntroDB/TheIntroDB, SkipDB"
        )

    def test_a_chapter_season_audio_agrees_with_keeps_its_end_against_a_shorter_agreeing_answer(self):
        # Season audio and SkipDB end 4 s before each other and the chapter; IntroDB and the server end 60 s before
        # them. The chapter was kept before: nothing here may shorten it.
        cands = [
            intro(S.CHAPTERS, 30_000, 130_000),
            intro(S.SEASON_AUDIO, 30_000, 126_000),
            intro(S.SKIPDB, 30_000, 122_000),
            intro(S.INTRODB, 30_000, 70_000),
            intro(S.SERVER_MARKERS, 30_000, 70_000, "plex-1"),
        ]
        d = self._intro(cands)
        assert d.markers == (Marker(T.INTRO, 30_000, 130_000, ("chapters", "season_audio")),)

    def test_a_confirmed_short_opening_comes_before_another_chapter(self):
        cands = [
            intro(S.CHAPTERS, 0, 15_000),
            intro(S.CHAPTERS, 60_000, 100_000),
            intro(S.SEASON_AUDIO, 0, 15_000, "7/7"),
            intro(S.INTRODB, 60_000, 100_000),
            intro(S.SKIPDB, 60_000, 100_000),
        ]
        x = ctx()
        assert [m.end_ms for m in decide(cands, x, {})[T.INTRO].markers] == [100_000]
        d = decide(cands, replace(x, opening_plays_later=True), {})[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(0, 15_000)]

    def test_an_intro_settled_here_never_takes_a_decided_recap_away(self):
        intros = [
            intro(S.CHAPTERS, 0, 45_000),
            intro(S.CHAPTERS, 45_500, 90_500),
            intro(S.SKIPDB, 60_000, 90_000),
        ]
        recap = Candidate(T.RECAP, 30_000, 53_000, S.CHAPTERS)
        x = replace(ctx(), enabled_types=frozenset(T))
        assert decide(intros, x, {})[T.INTRO].status is DecisionStatus.DECIDED
        out = decide([*intros, recap], x, {})
        assert out[T.RECAP].markers == (Marker(T.RECAP, 30_000, 53_000, ("chapters",)),)
        assert out[T.INTRO].status is DecisionStatus.NO_EVIDENCE

    @pytest.mark.parametrize(("gap", "joined"), [(0, True), (1_000, True), (1_001, False)])
    def test_credits_chapters_that_touch_are_one_roll(self, gap, joined):
        # Little Miss Sunshine: "Credits" then "End Credits"; Plex starts in the first and runs to the end.
        cands = [
            credits(S.CHAPTERS, 1_200_000, 1_216_000),
            credits(S.CHAPTERS, 1_216_000 + gap, 1_320_000),
            credits(S.SERVER_MARKERS, 1_202_000, None, "plex-1"),
        ]
        end = 1_320_000 if joined else 1_216_000
        assert self._credits(cands).markers == (Marker(T.CREDITS, 1_200_000, end, ("chapters",)),)

    def test_a_touching_chapter_the_agreeing_source_ends_before_is_left_out(self):
        # Tomo-chan S01E03: the last "Credits" chapter is the scene after them.
        cands = [
            credits(S.CHAPTERS, 1_200_000, 1_260_000),
            credits(S.CHAPTERS, 1_260_000, 1_321_000),
            credits(S.THEINTRODB, 1_199_500, 1_260_000),
        ]
        assert self._credits(cands).markers == (Marker(T.CREDITS, 1_200_000, 1_260_000, ("chapters",)),)

    def test_intro_chapters_that_touch_are_one_opening(self):
        # The Peripheral S01E03.
        cands = [
            intro(S.CHAPTERS, 311_000, 387_000),
            intro(S.CHAPTERS, 387_000, 407_000),
            intro(S.SERVER_MARKERS, 310_500, 405_200, "plex-1"),
        ]
        assert self._intro(cands).markers == (Marker(T.INTRO, 311_000, 407_000, ("chapters",)),)

    def test_of_two_chapters_that_touch_the_one_that_adds_least_is_joined(self):
        cands = [
            intro(S.CHAPTERS, 0, 20_000),
            intro(S.CHAPTERS, 40_000, 60_000),
            intro(S.CHAPTERS, 50_000, 60_000),
            intro(S.CHAPTERS, 60_000, 100_000),
            intro(S.SKIPDB, 41_000, 100_000),
        ]
        assert self._intro(cands).markers == (Marker(T.INTRO, 50_000, 100_000, ("chapters",)),)

    def test_a_touching_chapter_that_would_make_the_intro_too_long_is_left_out(self):
        cands = [
            intro(S.CHAPTERS, 0, 5_000),
            intro(S.CHAPTERS, 10_000, 200_000),
            intro(S.CHAPTERS, 200_000, 320_000),
            intro(S.SKIPDB, 15_000, 315_000),
            intro(S.INTRODB, 15_000, 315_000),
        ]
        assert [(m.start_ms, m.end_ms) for m in self._intro(cands).markers] == [(200_000, 320_000)]

    def test_a_chapter_credit_text_read_as_story_is_no_side(self):
        cands = [
            credits(S.CHAPTERS, 1_270_000, 1_300_000),
            credits(S.CHAPTERS, 1_200_000, 1_215_000),
            chapter_over_story(1_270_000, DUR),
            credits(S.THEINTRODB, 1_230_000),
            credits(S.SKIPDB, 1_230_000),
        ]
        assert [m.start_ms for m in self._credits(cands).markers] == [1_230_000]

    def test_a_file_the_first_chapter_already_decided_keeps_it(self):
        # Panchayat S03E05: season audio is 5.2 s off the first chapter's end, 4.8 s off the second's.
        cands = [
            intro(S.CHAPTERS, 94_000, 147_000),
            intro(S.CHAPTERS, 147_000, 157_000),
            intro(S.SEASON_AUDIO, 93_600, 152_200, "7/7"),
            intro(S.THEINTRODB, 96_000, 153_000),
        ]
        d = self._intro(cands)
        assert d.markers == (Marker(T.INTRO, 96_000, 152_200, ("theintrodb", "season_audio")),)

    def test_a_chapter_at_an_earlier_section_credit_text_read_stands(self):
        # Cyberpunk: Edgerunners S02: the roll, a scene, then more of the roll. The chapter marks the first part.
        cands = [
            credits(S.CHAPTERS, 1_190_000, DUR),
            credits(S.CREDITS_TEXT, 1_186_000, 1_250_000),
            replace(credits(S.CREDITS_TEXT, 1_270_000), credit_roll=True),
            credits(S.INTRODB, 1_200_100, DUR),
            credits(S.SKIPDB, 1_200_100, DUR),
        ]
        d = self._credits(cands)
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(1_190_000, 1_250_000), (1_270_000, DUR)]

    def test_credits_nothing_settles_start_at_the_latest_start(self):
        # Community S02E06: the online answers start on the tag scene.
        cands = [
            credits(S.CHAPTERS, 1_270_000, 1_283_700),
            credits(S.THEINTRODB, 1_238_300),
            credits(S.SKIPDB, 1_238_700, 1_278_400),
        ]
        d = self._credits(cands)
        assert d.markers == (Marker(T.CREDITS, 1_270_000, 1_278_400, ("chapters", "theintrodb", "skipdb")),)
        assert d.reason == f"{Rule.LATEST_START.phrase}: chapters and TheIntroDB and SkipDB"
        assert rests_on_a_disagreement(d.notes)

    def test_the_latest_start_leaves_out_earlier_credit_text_sections(self):
        # Community S04E06: a joke credit and credits over the tag scene, before the chapter nothing else agrees with.
        cands = [
            credits(S.CHAPTERS, 1_285_000, 1_299_500),
            credits(S.CREDITS_TEXT, 1_201_000, 1_204_000),
            replace(credits(S.CREDITS_TEXT, 1_227_400, 1_274_000), credit_roll=True),
            credits(S.SKIPDB, 1_248_200, 1_293_000),
            credits(S.THEINTRODB, 1_249_300),
        ]
        assert [(m.start_ms, m.end_ms) for m in self._credits(cands).markers] == [(1_285_000, 1_293_000)]

    @pytest.mark.parametrize(("end", "used"), [(1_272_999, False), (1_273_000, True)])
    def test_an_end_too_near_the_latest_start_is_left_out(self, end, used):
        # Everybody Loves Raymond S08E03: SkipDB ends 1.3 s into the chapter.
        cands = [
            credits(S.CHAPTERS, 1_270_000, 1_300_000),
            credits(S.THEINTRODB, 1_230_000),
            credits(S.SKIPDB, 1_230_000, end),
        ]
        assert the_marker(self._credits(cands)).end_ms == (end if used else 1_300_000)

    @pytest.mark.parametrize(("start", "decided"), [(70_000, True), (70_001, False)])
    def test_an_intro_nothing_settles_is_the_part_every_side_has_if_20_seconds(self, start, decided):
        # The Leftovers S03E07: IntroDB and SkipDB end the titles 24 s after the chapter starts them.
        cands = [
            intro(S.CHAPTERS, start, 163_000),
            intro(S.INTRODB, 2_000, 90_000),
            intro(S.SKIPDB, 2_000, 90_000),
        ]
        d = self._intro(cands)
        if decided:
            assert d.markers == (Marker(T.INTRO, 70_000, 90_000, ("chapters", "introdb", "skipdb")),)
            assert rests_on_a_disagreement(d.notes)
        else:
            assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    @pytest.mark.parametrize(("audio_end", "end"), [(50_400, 50_400), (33_800, 33_800), (33_799, 67_700)])
    def test_lone_season_audio_limits_the_shared_part_while_20_seconds_are_left(self, audio_end, end):
        # Dark Matter S02E08: season audio stops with the titles, everything else runs on into the first scene.
        cands = [
            intro(S.CHAPTERS, 13_800, 67_700),
            intro(S.INTRODB, 12_000, 93_000),
            intro(S.SKIPDB, 9_400, 93_400),
            intro(S.SEASON_AUDIO, 0, audio_end, "7/7"),
        ]
        by = (
            ("chapters", "introdb", "skipdb", "season_audio") if end == audio_end else ("chapters", "introdb", "skipdb")
        )
        assert self._intro(cands).markers == (Marker(T.INTRO, 13_800, end, by),)

    def test_lone_credit_text_can_give_the_latest_start(self):
        cands = [
            credits(S.CHAPTERS, 1_240_000, 1_300_000),
            credits(S.THEINTRODB, 1_220_000),
            credits(S.SKIPDB, 1_221_000, 1_310_000),
            credits(S.CREDITS_TEXT, 1_262_000),
        ]
        d = self._credits(cands)
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(1_262_000, 1_300_000)]

    @pytest.mark.parametrize("mtype", [T.INTRO, T.CREDITS])
    def test_a_servers_own_marker_stays_instead_of_the_part_they_share(self, mtype):
        # Plex keeps its own marker while nothing is written, which is at least as good as the shared part.
        if mtype is T.INTRO:
            pair = [intro(S.THEINTRODB, 2_000, 90_000), intro(S.SERVER_MARKERS, 2_000, 90_000, "plex-1")]
            cands = [intro(S.CHAPTERS, 30_000, 163_000), *pair]
        else:
            pair = [credits(S.THEINTRODB, 1_238_000), credits(S.SERVER_MARKERS, 1_239_000, None, "plex-1")]
            cands = [credits(S.CHAPTERS, 1_270_000, 1_283_000), *pair]
        d = decide(cands, ctx(), {})[mtype]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())
        assert d.reason.startswith("chapters contradicted by agreeing sources")

    def test_a_lone_disagreeing_answer_still_waits_for_credit_text(self):
        # One source never overrides a chapter, so there is no shared part to fall back on.
        cands = [credits(S.CHAPTERS, 1_270_000, 1_283_000), credits(S.SKIPDB, 1_238_000, DUR)]
        d = self._credits(cands)
        assert (d.status, d.reason) == (DecisionStatus.NO_EVIDENCE, TEXT_CHECKS_CHAPTER_REASON)

    def test_credits_are_settled_though_the_intro_needs_no_settling(self):
        cands = [intro(S.CHAPTERS, 60_000, 90_000), credits(S.CHAPTERS, 1_200_000)]
        cands += [credits(S.INTRODB, 1_100_000), credits(S.SKIPDB, 1_100_000)]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert (d.rule, the_marker(d).start_ms) == (Rule.LATEST_START, 1_200_000)

    def test_another_chapter_is_undone_like_the_first_where_two_sources_contradict_it(self):
        cands = [Candidate(T.RECAP, 13_750, 58_750, S.CHAPTERS), Candidate(T.RECAP, 52_500, 72_500, S.CHAPTERS)]
        cands.append(replace(Candidate(T.RECAP, 40_000, 60_000, S.SERVER_MARKERS_IMPORTED), copied_from="skipdb"))
        cands.append(Candidate(T.RECAP, 63_750, 68_750, S.SERVER_MARKERS))
        d = decide(cands, ctx(types=(T.RECAP,)), {})[T.RECAP]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    def test_a_contradicted_last_preview_chapter_gives_way_to_an_earlier_one(self):
        cands = [Candidate(T.PREVIEW, 1_145_000, None, S.CHAPTERS)]
        cands.append(Candidate(T.PREVIEW, 1_152_500, 1_182_500, S.CHAPTERS))
        cands.append(Candidate(T.PREVIEW, 1_145_000, 1_175_000, S.SERVER_MARKERS))
        cands.append(Candidate(T.PREVIEW, 1_137_500, 1_142_500, S.INTRODB))
        d = decide(cands, ctx(types=(T.PREVIEW,)), {})[T.PREVIEW]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(1_145_000, DUR)]

    def test_only_a_chapter_ending_where_the_intro_starts_is_joined_to_it(self):
        cands = [intro(S.CHAPTERS, 16_250, 76_250), intro(S.CHAPTERS, 16_250, 61_250)]
        x = replace(ctx(), intro_chapter_limit_ms=50_000)
        d = decide([*cands, intro(S.SEASON_AUDIO, 17_250, 75_250)], x, {})[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(17_250, 76_250)]

    def test_other_chapters_take_no_part_in_what_the_sides_share(self):
        cands = [credits(S.CHAPTERS, 1_130_000, 1_160_000), credits(S.CHAPTERS, 1_130_000, 1_135_000)]
        copy = Candidate(T.CREDITS, 1_135_000, 1_140_000, S.SERVER_MARKERS_IMPORTED, confidence=0.5)
        d = decide([*cands, copy, credits(S.CREDITS_TEXT, 1_145_000)], ctx(), {})[T.CREDITS]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(1_145_000, DUR)]


CREDITS_TOLERANCE_MS = tolerance_ms(T.CREDITS)


def _start_at(start_ms, *, mtype=T.CREDITS, by=("skipdb",)):
    return TypeDecision(mtype, DecisionStatus.DECIDED, (Marker(mtype, start_ms, DUR, by),), None, "given")


def _server(start_ms, end_ms=None, origin="plex"):
    return credits(S.SERVER_MARKERS, start_ms, end_ms, origin)


def _moved_to(decision, *cands, context=None):
    """Where the servers' markers leave the start of ``decision``."""
    [marker] = shorten_to_server_markers(decision, list(cands), context or ctx(is_movie=True)).markers
    return marker.start_ms


class TestWhenAServersMarkerMovesTheStart:
    """A decided start of 1100 s in a movie; a second server starting at 1200 s would move it there."""

    LATER = 1_200_000

    def test_an_intro_is_never_moved(self):
        decision = _start_at(60_000, mtype=T.INTRO)
        assert (
            shorten_to_server_markers(decision, [intro(S.SERVER_MARKERS, 70_000, 100_000, "plex")], ctx()) is decision
        )

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            (1_050_000, 1_100_000),  # ends where the decided start is
            (1_100_000, None),  # starts there
            (1_100_000 + CREDITS_TOLERANCE_MS, None),  # starts the tolerance after it
        ],
        ids=["ends there", "starts there", "within the tolerance"],
    )
    def test_a_server_that_backs_the_start_keeps_it(self, start, end):
        cands = [_server(start, end, "plex"), _server(self.LATER, origin="jellyfin")]
        assert _moved_to(_start_at(1_100_000), *cands) == 1_100_000

    def test_a_server_past_the_tolerance_moves_it(self):
        start = 1_100_000 + CREDITS_TOLERANCE_MS + 1
        assert _moved_to(_start_at(1_100_000), _server(start)) == start

    def test_it_can_move_up_to_a_credit_words_section_but_not_past_one(self):
        words = credits(S.CREDITS_TEXT, self.LATER, 1_250_000, "CAST")
        assert _moved_to(_start_at(1_100_000), _server(self.LATER), words) == self.LATER
        assert _moved_to(_start_at(1_100_000), _server(self.LATER + 1), words) == 1_100_000

    @pytest.mark.parametrize(("origin", "named"), [("plex", ("plex",)), ("", ())], ids=["named", "no name"])
    def test_the_servers_that_moved_it_are_named(self, origin, named):
        d = shorten_to_server_markers(_start_at(1_100_000), [_server(self.LATER, origin=origin)], ctx(is_movie=True))
        assert (Note.SHORTENED in d.notes, d.shortening_servers) == (True, named)

    def test_an_episodes_online_start_prefers_a_server_still_within_the_usual_tolerance(self):
        near = 1_100_000 + CREDITS_TOLERANCE_MS
        cands = [_server(near, origin="plex"), _server(self.LATER, origin="jellyfin")]
        assert _moved_to(_start_at(1_100_000), *cands, context=ctx()) == near


class TestWhatIsKeptEarlyInAnEpisodesTail:
    def test_a_pair_too_short_to_skip_is_not_kept(self):
        short = replace(ctx(), credits_scan_window_ms=600_000)
        cands = [credits(S.CREDITS_TEXT, 900_000, 901_000), credits(S.SKIPDB, 900_000, 901_000)]
        assert confirmed_early_credits(cands, short) == []
        long_enough = [credits(S.CREDITS_TEXT, 900_000, 960_000), credits(S.SKIPDB, 900_000, 960_000)]
        assert confirmed_early_credits(long_enough, short) == long_enough


def test_a_servers_later_start_never_moves_an_intro():
    answers = [intro(S.CHAPTERS, 60_000, 90_000), intro(S.SERVER_MARKERS, 70_000, 90_000, "plex-1")]
    marker = the_marker(decide(answers, ctx(), {})[T.INTRO])
    assert (marker.start_ms, marker.end_ms) == (60_000, 90_000)


@pytest.mark.parametrize("near_start", [1_204_000, 1_205_000], ids=["4-s-after", "5-s-after"])
def test_a_server_starting_within_5_s_keeps_an_episodes_online_only_credits_start(near_start):
    """One server says the credits are running there, so another server's later start moves nothing."""
    answers = [
        credits(S.INTRODB, 1_200_000),
        credits(S.SKIPDB, 1_200_000),
        credits(S.SERVER_MARKERS, near_start, None, "plex-1"),
        credits(S.SERVER_MARKERS, 1_208_000, None, "plex-2"),
    ]
    assert the_marker(decide(answers, ctx(), {})[T.CREDITS]).start_ms == 1_200_000


class TestChaptersThatTouchTheOneTakenInstead:
    """Agreeing sources contradict the first intro or last credits chapter, and another chapter a read of the file
    agrees with is used. A release can cut that opening or roll in two."""

    @staticmethod
    def _intro(first_end, audio_start, extra=()):
        answers = [
            intro(S.CHAPTERS, 30_000, first_end),
            intro(S.CHAPTERS, 60_000, 90_000),
            intro(S.SEASON_AUDIO, audio_start, 90_000),
            # the contradicting pair, which also starts early enough to run through the first chapter
            intro(S.INTRODB, 30_000, 150_000),
            intro(S.SERVER_MARKERS, 30_000, 150_000, "plex-1"),
            *extra,
        ]
        return spans(decide(answers, ctx(), {})[T.INTRO])

    @pytest.mark.parametrize(
        ("first_end", "audio_start", "expected"),
        [
            (60_000, 60_000, (60_000, 90_000)),
            (60_000, 35_000, (30_000, 90_000)),
            (60_000, 35_001, (60_000, 90_000)),
            (59_000, 35_000, (30_000, 90_000)),
            (58_999, 35_000, (60_000, 90_000)),
        ],
        ids=["no-agreeing-source-runs-through-it", "5-s-into-it", "further-in", "1-s-gap", "a-wider-gap"],
    )
    def test_the_one_before_an_intro_is_joined_where_an_agreeing_source_runs_through_it(
        self, first_end, audio_start, expected
    ):
        assert self._intro(first_end, audio_start) == [expected]

    def test_one_after_an_intro_is_never_joined(self):
        assert self._intro(60_000, 60_000, extra=[intro(S.CHAPTERS, 90_000, 94_000)]) == [(60_000, 90_000)]

    @staticmethod
    def _credits(extra, text_start=1_100_000, text_end=None):
        answers = [
            credits(S.CHAPTERS, 1_250_000),
            credits(S.CHAPTERS, 1_100_000, 1_150_000),
            credits(S.CREDITS_TEXT, text_start, text_end),
            credits(S.INTRODB, 1_180_000),
            credits(S.SKIPDB, 1_180_000),
            *extra,
        ]
        return spans(decide(answers, ctx(), {})[T.CREDITS])

    def test_one_before_credits_is_never_joined(self):
        before = credits(S.CHAPTERS, 1_085_000, 1_100_000)
        assert self._credits([before], text_start=1_092_000) == [(1_100_000, 1_150_000)]

    def test_of_two_after_credits_the_one_ending_first_is_joined(self):
        after = [credits(S.CHAPTERS, 1_150_500, 1_175_000), credits(S.CHAPTERS, 1_150_000, 1_165_000)]
        assert self._credits(after) == [(1_100_000, 1_165_000)]

    @pytest.mark.parametrize(
        ("text_end", "end"), [(1_160_000, 1_170_000), (1_159_999, 1_150_000)], ids=["10-s-short-of-it", "shorter"]
    )
    def test_one_after_credits_is_joined_where_an_agreeing_source_runs_to_its_end(self, text_end, end):
        after = credits(S.CHAPTERS, 1_150_000, 1_170_000)
        assert self._credits([after], text_end=text_end) == [(1_100_000, end)]

    def test_a_source_agreeing_with_the_first_chapter_does_not_keep_the_search_at_it(self):
        answers = [
            intro(S.CHAPTERS, 10_000, 40_000),
            intro(S.CHAPTERS, 60_000, 90_000),
            intro(S.SKIPDB, 15_000, 40_000),
            intro(S.SEASON_AUDIO, 60_000, 90_000),
            intro(S.INTRODB, 120_000, 150_000),
            intro(S.SERVER_MARKERS, 120_000, 150_000, "plex-1"),
        ]
        assert spans(decide(answers, ctx(), {})[T.INTRO]) == [(60_000, 90_000)]
