"""A short opening at the file's start, and what confirms it."""

from dataclasses import replace

import pytest

from media_preview_generator.markers.decide import (
    COPIED_OPENING_REASON,
    HEARD_OPENING_REASON,
    UNCONFIRMED_OPENING_REASON,
    decide,
)
from media_preview_generator.markers.decide_model import (
    DecisionStatus,
)
from media_preview_generator.markers.decide_sources import (
    copied_opening,
)
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.markers.models import (
    Candidate,
    Marker,
)
from tests.markers.decision_helpers import ORDER, S, T, ctx, intro, the_marker
from tests.markers.pipeline_helpers import SOURCE_ORDER


class TestShortOpeningAtTheFileStart:
    """An intro of 10-20 s from the file's first 2 s is a logo as often as a title sequence, so it needs IntroDB or
    TheIntroDB to agree with a source of another kind, or to list one ending there for two other episodes."""

    @staticmethod
    def _decide(*cands, season_ends=()):
        x = replace(ctx(), season_opening_ends_ms=season_ends)
        return decide(list(cands), x, {})[T.INTRO]

    @pytest.mark.parametrize("second", [S.SEASON_AUDIO, S.SKIPDB])
    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB])
    @pytest.mark.parametrize("starts", [(0, 0), (0, 1_900)])
    def test_an_online_answer_and_another_source_decide_it(self, online, second, starts):
        d = self._decide(intro(online, starts[0], 16_000), intro(second, starts[1], 17_000))
        # Season audio reads this file, so its end is the one published; between two online answers, the source order's.
        end = 17_000 if second is S.SEASON_AUDIO else 16_000
        assert (d.status, d.markers) == (
            DecisionStatus.DECIDED,
            (Marker(T.INTRO, starts[1], end, (online.value, second.value)),),
        )
        assert d.reason.startswith("sources agree: ")

    @pytest.mark.parametrize(
        ("online_end", "second", "second_end", "end"),
        [
            # Bob's Burgers: people time it at 20 s, the sound ends a second sooner
            (20_000, S.SEASON_AUDIO, 18_900, 18_900),
            (23_900, S.SEASON_AUDIO, 19_000, 19_000),
            (20_000, S.SKIPDB, 18_900, 20_000),
            (19_000, S.SKIPDB, 21_000, 19_000),
        ],
    )
    def test_the_two_may_lie_on_either_side_of_20s(self, online_end, second, second_end, end):
        d = self._decide(intro(S.INTRODB, 0, online_end), intro(second, 0, second_end))
        assert (d.status, d.markers) == (
            DecisionStatus.DECIDED,
            (Marker(T.INTRO, 0, end, ("introdb", second.value)),),
        )

    @pytest.mark.parametrize(
        "cands",
        [
            (intro(S.SEASON_AUDIO, 0, 16_000),),
            (intro(S.SEASON_AUDIO, 0, 18_900), intro(S.INTRODB, 0, 29_000)),  # runs on for over 10 s
            (intro(S.SEASON_AUDIO, 0, 18_900), intro(S.INTRODB, 2_000, 20_000)),  # not from the start
            (intro(S.INTRODB, 0, 16_000),),
            (intro(S.SKIPDB, 0, 16_000),),
            (intro(S.INTRODB, 0, 16_000), intro(S.THEINTRODB, 0, 16_000)),  # one source, not two
            (intro(S.SEASON_AUDIO, 0, 16_000), intro(S.SKIPDB, 0, 16_000)),
            (intro(S.SEASON_AUDIO, 0, 16_000), intro(S.SERVER_MARKERS, 0, 18_000, "plex")),
            (intro(S.SEASON_AUDIO, 0, 18_000), intro(S.INTRODB, 0, 12_000)),  # ends 6 s sooner
            (intro(S.SEASON_AUDIO, 0, 12_000), intro(S.SKIPDB, 0, 18_000)),
            (intro(S.SEASON_AUDIO, 0, 9_900), intro(S.INTRODB, 0, 9_900)),  # under 10 s
        ],
        ids=[
            "audio",
            "runs-on-too-long",
            "online-later-start",
            "introdb",
            "skipdb",
            "both-online",
            "audio-skipdb",
            "audio-server",
            "ends-sooner",
            "skipdb-runs-on",
            "under-10s",
        ],
    )
    def test_nothing_else_decides_it(self, cands):
        d = self._decide(*cands)
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    @pytest.mark.parametrize(
        ("season_ends", "decided"),
        [
            (((16_900,), (15_100,)), True),
            (((16_000,),), False),
            (((16_000,), (17_100,)), False),
            (((18_000, 16_200), (15_500, 11_000)), True),
            (((16_000, 16_200),), False),
            ((), False),
        ],
        ids=["two-within-1s", "one", "second-too-far", "one-end-of-each", "one-episode-twice", "none"],
    )
    def test_two_listed_openings_of_the_season_vouch_for_season_audio(self, season_ends, decided):
        d = self._decide(intro(S.SEASON_AUDIO, 0, 16_000), season_ends=season_ends)
        assert [(m.start_ms, m.end_ms, m.decided_by) for m in d.markers] == (
            [(0, 16_000, ("season_audio",))] if decided else []
        )

    @pytest.mark.parametrize(("confirmed_ms", "decided"), [(17_000, True), (17_001, False)], ids=["within-1s", "past"])
    def test_an_opening_confirmed_before_stays_confirmed_without_the_other_episodes(self, confirmed_ms, decided):
        x = replace(ctx(), confirmed_opening_ends_ms=(confirmed_ms,))
        d = decide([intro(S.SEASON_AUDIO, 0, 16_000)], x, {})[T.INTRO]
        assert (d.status is DecisionStatus.DECIDED) == decided

    def test_the_season_never_vouches_for_an_online_answer(self):
        d = self._decide(intro(S.INTRODB, 0, 16_000), season_ends=((16_000,),) * 3)
        assert d.status is DecisionStatus.NO_EVIDENCE

    @pytest.mark.parametrize(
        "disagreeing",
        [intro(S.SERVER_MARKERS, 60_000, 90_000, "plex"), intro(S.INTRODB, 0, 12_000), intro(S.SKIPDB, 0, 12_000)],
        ids=["a-servers-later-intro", "introdb-ends-sooner", "skipdb-ends-sooner"],
    )
    def test_a_source_that_disagrees_outweighs_the_season(self, disagreeing):
        d = self._decide(intro(S.SEASON_AUDIO, 0, 19_000), disagreeing, season_ends=((19_000,),) * 2)
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB])
    def test_a_listing_that_runs_on_past_the_opening_doesnt_outweigh_the_season(self, online):
        """Futurama S06E05: TheIntroDB gives 30.2 s here and 17 s, the title sequence, on 14 other episodes."""
        d = self._decide(intro(S.SEASON_AUDIO, 0, 16_500), intro(online, 0, 30_200), season_ends=((17_200,),) * 2)
        assert d.markers == (Marker(T.INTRO, 0, 16_500, ("season_audio",)),)
        assert d.rule is Rule.SEASON_CONFIRMED

    def test_an_importers_copy_of_a_listing_that_runs_on_doesnt_outweigh_the_season(self):
        copy = replace(intro(S.SERVER_MARKERS_IMPORTED, 0, 30_200, "jf-1"), copied_from="introdb")
        d = self._decide(intro(S.SEASON_AUDIO, 0, 16_500), copy, season_ends=((17_200,),) * 2)
        assert d.markers == (Marker(T.INTRO, 0, 16_500, ("season_audio",)),)

    @pytest.mark.parametrize(
        ("cands", "season_ends"),
        [
            ((intro(S.SEASON_AUDIO, 0, 16_500), intro(S.THEINTRODB, 0, 30_200)), ((17_200,),)),
            ((intro(S.SEASON_AUDIO, 0, 16_500), intro(S.THEINTRODB, 13_000, 97_000)), ((17_200,),) * 2),
            ((intro(S.SEASON_AUDIO, 0, 16_500), intro(S.SKIPDB, 0, 30_200)), ((17_200,),) * 2),
            ((intro(S.SEASON_AUDIO, 0, 22_400), intro(S.INTRODB, 15_000, 29_000)), ((22_400,),) * 2),
            (
                (intro(S.SEASON_AUDIO, 0, 16_500), intro(S.THEINTRODB, 0, 30_200), intro(S.SKIPDB, 0, 11_000)),
                ((17_200,),) * 2,
            ),
        ],
        ids=["one-other-episode", "listed-later-in-the-file", "skipdb-runs-on", "20s-or-longer", "another-ends-sooner"],
    )
    def test_any_other_disagreement_still_outweighs_the_season(self, cands, season_ends):
        d = self._decide(*cands, season_ends=season_ends)
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB])
    @pytest.mark.parametrize(("listed_end", "decided"), [(19_101, True), (24_100, True), (24_101, False)])
    def test_a_listing_that_runs_on_up_to_10s_confirms_season_audios_part(self, online, listed_end, decided):
        d = self._decide(intro(S.SEASON_AUDIO, 0, 14_100), intro(online, 0, listed_end))
        assert d.markers == ((Marker(T.INTRO, 0, 14_100, ("season_audio",)),) if decided else ())
        assert (d.rule is Rule.LISTED_PAST) is decided

    def test_the_listing_confirms_beside_a_skipdb_answer_that_ends_too_soon(self):
        """Black Mirror S02E03: the title fades at 14 s, and the listings run on over the episode's own card."""
        d = self._decide(
            intro(S.THEINTRODB, 0, 22_500),
            intro(S.INTRODB, 0, 20_000),
            intro(S.SEASON_AUDIO, 0, 14_100),
            intro(S.SKIPDB, 0, 10_000),
        )
        assert d.markers == (Marker(T.INTRO, 0, 14_100, ("skipdb", "season_audio")),)

    @pytest.mark.parametrize(
        "other",
        [intro(S.SERVER_MARKERS, 60_000, 90_000, "plex"), intro(S.SKIPDB, 0, 30_000), intro(S.THEINTRODB, 0, 12_000)],
        ids=["a-servers-later-intro", "skipdb-runs-on", "theintrodb-ends-sooner"],
    )
    def test_a_source_that_disagrees_outweighs_a_listing_that_runs_on(self, other):
        audio, listing = intro(S.SEASON_AUDIO, 0, 18_000), intro(S.INTRODB, 0, 24_500)
        assert self._decide(audio, listing).markers != ()
        assert self._decide(audio, listing, other).markers == ()

    @pytest.mark.parametrize(
        ("skipdb_end", "end"),
        [(8_000, 10_900), (10_899, 10_900), (12_500, 12_500), (5_900, 10_900)],
        ids=["under-10s", "a-little-sooner", "later", "5s-sooner"],
    )
    def test_skipdb_never_ends_an_opening_that_is_still_heard(self, skipdb_end, end):
        """The Bear S03E09 came out as 0-8 s: under the 10 s an opening needs."""
        d = self._decide(
            intro(S.THEINTRODB, 0, 10_400), intro(S.SEASON_AUDIO, 0, 10_900), intro(S.SKIPDB, 0, skipdb_end)
        )
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(0, end)]

    @pytest.mark.parametrize("later", [True, False])
    def test_one_two_others_play_after_a_scene_is_no_logo(self, later):
        x = replace(ctx(), opening_plays_later=later)
        d = decide([intro(S.SEASON_AUDIO, 0, 14_000)], x, {})[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == ([(0, 14_000)] if later else [])
        assert d.rule is (Rule.PLAYS_LATER if later else Rule.UNCONFIRMED_OPENING)

    @pytest.mark.parametrize(("shows_name", "decided"), [(True, True), (False, False), (None, False)])
    def test_one_with_the_shows_name_on_screen_is_no_logo(self, shows_name, decided):
        d = self._decide(replace(intro(S.SEASON_AUDIO, 0, 14_000), shows_name=shows_name))
        assert [(m.start_ms, m.end_ms) for m in d.markers] == ([(0, 14_000)] if decided else [])
        assert d.rule is (Rule.NAME_SHOWN if decided else Rule.UNCONFIRMED_OPENING)

    @pytest.mark.parametrize(
        ("skipdb", "both"), [((0, 30_000), (0, 14_000)), ((4_001, 30_000), None), ((60_000, 90_000), None)]
    )
    def test_a_source_that_disagrees_outweighs_the_name_on_screen_unless_they_share_10_s(self, skipdb, both):
        named = replace(intro(S.SEASON_AUDIO, 0, 14_000), shows_name=True)
        assert [(m.start_ms, m.end_ms) for m in self._decide(named, intro(S.SKIPDB, *skipdb)).markers] == (
            [both] if both else []
        )

    @pytest.mark.parametrize("source", [S.INTRODB, S.THEINTRODB, S.SKIPDB])
    @pytest.mark.parametrize(
        ("listed", "same"),
        [
            ((9_000, 17_000), True),
            ((2_000, 9_000), True),
            ((2_000, 8_999), False),
            ((9_000, 29_000), True),
            ((9_000, 29_001), False),
            ((14_000, 24_000), False),
            ((1_000, 29_000), True),
            ((1_000, 29_001), False),
        ],
        ids=[
            "runs-on",
            "5s-sooner",
            "ends-well-before",
            "15s-past",
            "holds-a-scene",
            "after-it",
            "from-the-start",
            "from-the-start-holds-a-scene",
        ],
    )
    def test_a_listing_from_the_title_card_on_is_the_same_opening(self, source, listed, same):
        """A Real Bug's Life: the channel's logo, then the card with the show's name, where people start the intro.
        SkipDB times this very file, so its answer stays one that disagrees."""
        named = replace(intro(S.SEASON_AUDIO, 0, 14_000), shows_name=True)
        d = self._decide(named, intro(source, *listed))
        whole = same and source is not S.SKIPDB
        assert ([(m.start_ms, m.end_ms) for m in d.markers] == [(0, 14_000)]) is whole

    def test_a_listing_from_inside_an_opening_nothing_confirms_doesnt_confirm_it(self):
        audio = replace(intro(S.SEASON_AUDIO, 0, 14_000), shows_name=False)
        assert self._decide(audio, intro(S.INTRODB, 9_000, 17_000)).markers == ()

    @pytest.mark.parametrize(
        ("listed_ms", "end"),
        [(16_000, 15_500), (24_000, 15_500), (26_000, None)],
        ids=["agrees", "runs-on", "runs-on-too-long"],
    )
    def test_a_listing_the_season_opens_on_counts_as_far_as_the_sound_goes(self, listed_ms, end):
        """Season audio found nothing itself; two other episodes open on 15.5 s of the listed opening."""
        x = replace(ctx(), heard_opening=intro(S.SEASON_AUDIO, 0, 15_500))
        d = decide([intro(S.INTRODB, 0, listed_ms)], x, {})[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == ([(0, end)] if end else [])
        assert d.reason.startswith(HEARD_OPENING_REASON) is (end is not None)

    def test_no_reason_that_is_read_back_starts_with_another(self):
        """What the season told is found again by how the stored reason starts."""
        read_back = (Rule.SEASON_CONFIRMED.phrase, Rule.PLAYS_LATER.phrase, HEARD_OPENING_REASON, COPIED_OPENING_REASON)
        assert not [(a, b) for a in read_back for b in read_back if a is not b and a.startswith(b)]

    def test_a_copied_opening_no_other_episode_sounds_like_confirms_nothing(self):
        x = replace(ctx(), copied_opening_unheard=True)
        d = decide([intro(S.INTRODB, 0, 18_000), intro(S.SKIPDB, 0, 18_000)], x, {})[T.INTRO]
        assert (d.status, d.markers, d.reason) == (DecisionStatus.NO_EVIDENCE, (), COPIED_OPENING_REASON)

    @pytest.mark.parametrize(
        ("cands", "copied"),
        [
            ((intro(S.INTRODB, 0, 18_000), intro(S.SKIPDB, 0, 18_000)), (0, 18_000)),
            ((intro(S.THEINTRODB, 500, 18_000), intro(S.SKIPDB, 500, 18_000)), (500, 18_000)),
            ((intro(S.INTRODB, 0, 18_042), intro(S.SKIPDB, 60, 18_000)), (60, 18_000)),  # rounded on the way
            ((intro(S.INTRODB, 0, 18_000), intro(S.SKIPDB, 0, 18_061)), None),
            ((intro(S.INTRODB, 0, 18_000), intro(S.SKIPDB, 61, 18_000)), None),
            ((intro(S.INTRODB, 0, 18_000), intro(S.THEINTRODB, 0, 18_000)), None),
            ((intro(S.INTRODB, 0, 9_000), intro(S.SKIPDB, 0, 9_000)), None),
            ((intro(S.INTRODB, 0, 20_000), intro(S.SKIPDB, 0, 20_000)), None),
            ((intro(S.INTRODB, 60_000, 78_000), intro(S.SKIPDB, 60_000, 78_000)), None),
            ((intro(S.INTRODB, 0, 18_000), intro(S.SKIPDB, 0, 18_000), intro(S.SEASON_AUDIO, 0, 17_000)), None),
        ],
        ids=[
            "introdb",
            "theintrodb",
            "60ms-off",
            "end-61ms-off",
            "start-61ms-off",
            "no-skipdb",
            "under-10s",
            "20s",
            "later",
            "heard",
        ],
    )
    def test_the_same_times_in_two_databases_are_a_copy(self, cands, copied):
        assert copied_opening(cands, 1_320_000) == copied
        assert copied_opening(cands[::-1], 1_320_000) == copied

    @pytest.mark.parametrize("audio", [S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS])
    def test_a_logo_under_10s_never_sets_the_end_of_a_confirmed_opening(self, audio):
        d = self._decide(intro(S.INTRODB, 0, 14_900), intro(S.SKIPDB, 0, 11_000), intro(audio, 0, 9_000))
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).decided_by == ("introdb", "skipdb")

    def test_an_online_time_from_a_release_at_the_other_speed_agrees_with_the_opening(self):
        """Peep Show: a 25 fps file whose online time, 22.25 s, was taken on a film-rate release (21.3 s here)."""
        x = replace(ctx(), frame_rate=25.0, season_opening_ends_ms=((17_400,), (17_700,)))
        d = decide([intro(S.THEINTRODB, 0, 22_250), intro(S.SEASON_AUDIO, 0, 17_214)], x, {})[T.INTRO]
        assert d.markers == (Marker(T.INTRO, 0, 17_214, ("theintrodb", "season_audio")),)

    @pytest.mark.parametrize("second", [S.SKIPDB, S.INTRODB, S.SERVER_MARKERS])
    def test_the_previous_seasons_audio_confirms_nothing(self, second):
        d = self._decide(
            intro(S.SEASON_AUDIO_PREVIOUS, 0, 16_000), intro(second, 0, 16_000), season_ends=((16_000,),) * 2
        )
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    @pytest.mark.parametrize("audio", [S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS])
    @pytest.mark.parametrize(
        "others",
        [
            (intro(S.CHAPTERS, 60_000, 90_000),),
            (intro(S.CHAPTERS, 60_000, 150_000), intro(S.INTRODB, 60_000, 120_000)),  # waits for season audio
            (intro(S.INTRODB, 60_000, 90_000), intro(S.SKIPDB, 60_000, 91_000)),
            (Candidate(T.RECAP, 0, 60_000, S.CHAPTERS),),
            (),
        ],
        ids=["chapter", "chapter-introdb-ends-inside", "online-pair", "recap-over-it", "nothing"],
    )
    @pytest.mark.parametrize("season_ends", [(), ((16_000,),) * 2], ids=["unconfirmed", "season-confirms"])
    def test_a_short_opening_never_changes_what_the_other_answers_decide(self, audio, others, season_ends):
        """It counts as season audio having found nothing."""
        types = (T.INTRO, T.RECAP)
        x = replace(ctx(types=types), season_opening_ends_ms=season_ends)
        found_nothing = replace(x, source_order=tuple(s for s in x.source_order if s != "season_audio"))
        got = decide([intro(audio, 0, 16_000), *others], x, {})
        without = decide(list(others), found_nothing, {})
        if not others and audio is S.SEASON_AUDIO and season_ends:
            assert got[T.INTRO].markers == (Marker(T.INTRO, 0, 16_000, ("season_audio",)),)
            return
        assert {t: (d.status, d.markers) for t, d in got.items()} == {
            t: (d.status, d.markers) for t, d in without.items()
        }

    def test_an_opening_left_unconfirmed_leaves_season_audio_its_place_in_the_order(self):
        # Season audio has read the file, so no rule waits for it, but its other answer still ranks where the user put
        # it.
        order = ("season_audio", *(s for s in ORDER if s != "season_audio"))
        x = ctx(order=order)
        cands = [intro(S.SEASON_AUDIO, 300_000, 340_000), intro(S.SKIPDB, 296_000, 336_000)]
        alone = decide(cands, x, {})[T.INTRO]
        assert the_marker(alone).end_ms == 340_000
        with_opening = decide([*cands, intro(S.SEASON_AUDIO, 0, 15_000)], x, {})[T.INTRO]
        assert (with_opening.status, with_opening.markers) == (alone.status, alone.markers)

    def test_a_short_opening_takes_no_recaps_place(self):
        # You S04E07: logos and the title card open the file, and the recap chapter starts among them.
        x = ctx(types=(T.INTRO, T.RECAP))
        recap = Candidate(T.RECAP, 4_500, 52_500, S.CHAPTERS)
        out = decide([recap, intro(S.INTRODB, 0, 16_600), intro(S.SEASON_AUDIO, 0, 16_300, "9/9")], x, {})
        assert out[T.RECAP].markers == (Marker(T.RECAP, 4_500, 52_500, ("chapters",)),)
        assert out[T.INTRO].status is DecisionStatus.NO_EVIDENCE

    def test_a_recap_over_a_confirmed_opening_stays(self):
        x = ctx(types=(T.INTRO, T.RECAP))
        recap = Candidate(T.RECAP, 0, 60_000, S.CHAPTERS)
        out = decide([recap, intro(S.INTRODB, 0, 16_000), intro(S.SKIPDB, 0, 16_000)], x, {})
        assert out[T.RECAP].markers == (Marker(T.RECAP, 0, 60_000, ("chapters",)),)
        assert out[T.INTRO].markers == ()

    @pytest.mark.parametrize("audio", [S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS])
    def test_an_unconfirmed_one_says_what_it_needs(self, audio):
        assert self._decide(intro(audio, 0, 16_000)).reason == UNCONFIRMED_OPENING_REASON
        assert self._decide(intro(audio, 0, 9_000)).reason == "no evidence"  # nothing can confirm one that short

    def test_an_intro_the_usual_rules_give_is_left_as_they_gave_it(self):
        x = replace(ctx(), opening_plays_later=True)
        d = decide([intro(S.SEASON_AUDIO, 0, 20_000)], x, {})[T.INTRO]
        assert (d.status, d.rule) == (DecisionStatus.DECIDED, Rule.SINGLE_SOURCE)

    @pytest.mark.parametrize(
        ("types", "lock", "rule"),
        [
            ((T.CREDITS,), {}, Rule.DETECTION_OFF),
            ((T.INTRO,), {T.INTRO: (Marker(T.INTRO, 0, 30_000, ("user",)),)}, Rule.LOCKED),
        ],
        ids=["off", "locked"],
    )
    def test_a_lock_or_a_turned_off_intro_is_never_touched_by_the_opening_rules(self, types, lock, rule):
        x = replace(ctx(types=types), copied_opening_unheard=True)
        d = decide([intro(S.INTRODB, 0, 18_000), intro(S.SKIPDB, 0, 18_000)], x, lock)[T.INTRO]
        assert d.rule is rule

    def test_a_recap_chapter_beside_a_confirmed_opening_is_no_part_of_the_intro(self):
        x = ctx(types=(T.INTRO, T.RECAP))
        recap = Candidate(T.RECAP, 0, 4_000, S.CHAPTERS)
        d = decide([recap, intro(S.THEINTRODB, 0, 14_000), intro(S.SEASON_AUDIO, 0, 13_000)], x, {})[T.INTRO]
        assert (d.rule, [(m.start_ms, m.end_ms) for m in d.markers]) == (Rule.SOURCES_AGREE, [(0, 13_000)])

    def test_a_confirmed_opening_over_a_locked_recap_is_not_published(self):
        x = ctx(types=(T.INTRO, T.RECAP))
        recap = {T.RECAP: (Marker(T.RECAP, 0, 60_000, ("user",)),)}
        d = decide([intro(S.INTRODB, 0, 16_000), intro(S.SEASON_AUDIO, 0, 16_000)], x, recap)[T.INTRO]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    def test_an_opening_that_would_take_the_recap_leaves_what_the_usual_rules_had(self):
        x = ctx(types=(T.INTRO, T.RECAP))
        cands = [Candidate(T.RECAP, 0, 60_000, S.CHAPTERS), intro(S.THEINTRODB, 0, 10_000)]
        cands += [intro(S.SKIPDB, 0, 15_000), intro(S.SERVER_MARKERS, 1_999, 15_999, "plex")]
        d = decide(cands, x, {})[T.INTRO]
        assert (d.status, d.proposed.start_ms, d.proposed.end_ms) == (DecisionStatus.NO_EVIDENCE, 1_999, 15_000)

    @pytest.mark.parametrize(("end", "rule"), [(10_000, Rule.UNCONFIRMED_OPENING), (9_999, Rule.NO_EVIDENCE)])
    def test_10s_is_the_shortest_stretch_named_as_an_unconfirmed_opening(self, end, rule):
        assert self._decide(intro(S.SEASON_AUDIO, 0, end)).rule is rule

    def test_an_opening_is_measured_from_its_start(self):
        # 9 s from 2 s in: under the 10 s an opening needs, whatever the frames show.
        d = self._decide(replace(intro(S.SEASON_AUDIO, 1_999, 10_999), shows_name=True))
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    def test_the_seasons_confirmation_is_named_before_where_the_sound_plays(self):
        x = replace(ctx(), season_opening_ends_ms=((15_000,),) * 2, opening_plays_later=True)
        d = decide([intro(S.SEASON_AUDIO, 0, 15_000)], x, {})[T.INTRO]
        assert d.rule is Rule.SEASON_CONFIRMED

    def test_an_answer_that_is_no_short_opening_itself_stays_to_disagree(self):
        # Last season's audio starts at 2 s: not at the file's start, so it isn't set aside as the logo it could be.
        x = replace(ctx(order=SOURCE_ORDER), opening_plays_later=True)
        d = decide([intro(S.SEASON_AUDIO_PREVIOUS, 2_000, 19_000), intro(S.SEASON_AUDIO, 0, 13_000)], x, {})[T.INTRO]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    def test_another_sources_short_answer_still_counts_beside_the_confirmed_opening(self):
        x = replace(ctx(), opening_plays_later=True)
        d = decide([intro(S.SEASON_AUDIO, 0, 15_000), intro(S.SKIPDB, 1_999, 10_999)], x, {})[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(1_999, 15_000)]

    def test_listings_that_confirm_by_agreeing_are_all_kept(self):
        d = self._decide(
            intro(S.INTRODB, 2_000, 14_000), intro(S.THEINTRODB, 0, 19_000), intro(S.SEASON_AUDIO, 0, 15_000)
        )
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(2_000, 15_000)]

    def test_a_listing_is_held_against_the_longest_confirmed_opening(self):
        x = replace(ctx(), opening_plays_later=True)
        cands = [intro(S.SEASON_AUDIO, 0, 14_000), intro(S.SEASON_AUDIO, 0, 19_000), intro(S.INTRODB, 14_000, 19_000)]
        d = decide(cands, x, {})[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(0, 14_000)]

    @pytest.mark.parametrize(
        ("listed", "decided"),
        [(intro(S.SKIPDB, 0, 23_000), True), (intro(S.THEINTRODB, 0, 12_000), False)],
        ids=["ends-5s-past", "ends-6s-short"],
    )
    def test_the_decided_end_must_be_within_5s_of_a_confirmed_one(self, listed, decided):
        d = self._decide(replace(intro(S.SEASON_AUDIO, 0, 18_000), shows_name=True), listed)
        assert (d.status is DecisionStatus.DECIDED) is decided

    def test_only_an_end_skipdb_gave_is_moved_on_to_where_it_is_still_heard(self):
        named = [replace(intro(S.SEASON_AUDIO, *span), shows_name=True) for span in ((0, 19_000), (1_999, 18_999))]
        assert [(m.start_ms, m.end_ms) for m in self._decide(*named).markers] == [(1_999, 18_999)]
