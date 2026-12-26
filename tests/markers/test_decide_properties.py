"""What holds for any set of candidates, over dense random files."""

import functools
import itertools
import math
import random
from dataclasses import replace

import pytest

from media_preview_generator.markers import decide as decide_module
from media_preview_generator.markers.decide import (
    decide,
)
from media_preview_generator.markers.decide_agreement import (
    agree_value,
    tolerance_ms,
)
from media_preview_generator.markers.decide_model import (
    START_SEGMENTS,
    DecisionContext,
    DecisionStatus,
    independence_group,
    resolve_end_ms,
    sanity_problem,
)
from media_preview_generator.markers.decide_refine import (
    shortened_by,
)
from media_preview_generator.markers.decide_sources import (
    SHARED_PART_REASON,
)
from media_preview_generator.markers.models import (
    SEASON_AUDIO_SOURCES,
    SERVER_SOURCES,
    Candidate,
    Marker,
    spans_problem,
)
from tests.markers.decision_helpers import ORDER, S, T, _can_answer

# Server markers come up twice as often, so several servers' markers often land in one file.
_NON_CHAPTER_SOURCES = [s for s in S if s not in (S.USER, S.CHAPTERS)] + [S.SERVER_MARKERS]


def _random_candidates(rng, mtype, duration, anchor):
    """Candidates on a coarse grid near `anchor`, so agreeing sets bridge and conflict, and compared
    values and cross-type overlaps often land exactly on their tolerance boundaries."""
    step = tolerance_ms(mtype) // 4
    if rng.random() < 0.35:
        # A bridge: the middle centre agrees with both outer ones, which don't agree with each other.
        offsets = [0, 3, 6]
    else:
        offsets = list(itertools.accumulate(rng.choice((3, 4, 5, 6, 8)) for _ in range(rng.choice((0, 1, 2, 2)))))
        offsets.insert(0, 0)
    first = anchor + step * rng.randint(-4, 4)
    centres = [first + step * offset for offset in offsets]
    if rng.random() < 0.25:
        # One source (or the IntroDB pair) only: what a lone source decides on. The sources that may decide alone come
        # up more often: credit text three times (besides chapters the only one for credits and previews), SkipDB twice
        # (intros and recaps). Season audio (which may decide an intro alone) comes up as often as the rest: the draws
        # stay as they were, so every seed keeps its files.
        crowd = [S.THEINTRODB, S.INTRODB, S.SERVER_MARKERS_IMPORTED]
        alone = [*_NON_CHAPTER_SOURCES, S.CHAPTERS, S.CREDITS_TEXT, S.CREDITS_TEXT, S.SKIPDB]
        sources = rng.choice((crowd, [rng.choice(alone)]))
        count, chapter_count = rng.randint(1, 4), 0
    else:
        sources, count, chapter_count = _NON_CHAPTER_SOURCES, rng.randint(2, 7), rng.choice((0, 0, 1, 2))
    out = []
    for i in range(count):
        source = S.CHAPTERS if i < chapter_count else rng.choice(sources)
        value = rng.choice(centres) + step * rng.choice((-1, 0, 0, 1))
        if source is S.CHAPTERS and rng.random() < 0.5:
            value = centres[0]  # a chapter at one end of a bridge, the far pair at the other
        if mtype in START_SEGMENTS:
            end = None if rng.random() < 0.04 else value
            start = max(0, value - rng.choice((2_000, 5_000, 20_000, 30_000, 45_000, 60_000)))
        else:
            start = value
            end = rng.choice(
                (None, None, start + 2_000, start + 5_000, start + 30_000, duration + 2_000, duration + 2_001)
            )
        confidence = rng.choice((0.5, 0.9, 1.0, 1.0, 1.0, 0.0, math.nan, math.inf))
        c = Candidate(mtype, start, end, source, confidence, f"server-{rng.randint(1, 3)}")
        out.append(c)
        roll = rng.random()
        if roll < 0.08:
            out.append(c)  # the same object twice
        elif roll < 0.16:
            out.append(Candidate(mtype, start, end, source, c.confidence, "another-server"))
        elif roll < 0.3 and source is S.CHAPTERS:
            other_end = start + 30_000 if end is None else end + rng.choice((-15_000, 15_000))
            out.append(Candidate(mtype, start, other_end, source, c.confidence))  # tied chapter start
    return out


# Each shape a rule needs that the base draws rarely or never make: a function from the file so far to the file with the
# shape, or None where the file has nothing to give it to. ``_random_file`` draws them in this order.
def _shape_intro_chapter_limit(rng, cands, x, locked):
    """The season's intro-chapter limit, inside the 2-60 s spread of generated intro lengths."""
    return cands, replace(x, intro_chapter_limit_ms=rng.choice((20_000, 35_000, 50_000))), locked


def _shape_importer_database(rng, cands, x, locked):
    """The database an importer plugin's copy names (rule 8). A copy that appears twice gets one name."""
    named = {}
    for c in cands:
        if c.source is S.SERVER_MARKERS_IMPORTED and id(c) not in named:
            named[id(c)] = replace(c, copied_from=rng.choice(("", "introdb", "skipdb", "aniskip")))
    return ([named.get(id(c), c) for c in cands], x, locked) if named else None


def _shape_intros_at_the_start(rng, cands, x, locked):
    """Intros in the first seconds of the file, where an online one shorter than 20 s is a logo and is left out."""
    moved = {}
    for c in cands:
        if c.type is T.INTRO and id(c) not in moved:
            start = rng.choice((0, 1_999, 2_000))
            end = start + rng.choice((7_000, 15_000, 19_999, 20_000, 22_000))
            moved[id(c)] = replace(c, start_ms=start, end_ms=end)
    return ([moved.get(id(c), c) for c in cands], x, locked) if moved else None


def _shape_credit_text_hint(rng, cands, x, locked):
    """Credit text read with the credits chapter as its hint, on both sides of the 10 s agreement tolerance, sometimes
    read with another chapter's start, sometimes beside another source agreeing with the chapter (rule 3's move)."""
    chapters = [c for c in cands if c.type is T.CREDITS and c.source is S.CHAPTERS]
    if not chapters:
        return None
    chosen = max(chapters, key=lambda c: c.start_ms)
    hint_ms = chosen.start_ms if rng.random() < 0.8 else chosen.start_ms + 5_000
    offset = rng.choice((-60_000, -10_001, -10_000, 10_000, 10_001, 30_000))
    cands = [c for c in cands if c.source is not S.CREDITS_TEXT or c.type is not T.CREDITS]
    verdict = rng.choice(("move", "move", "keep"))
    words = f"the frames {verdict} the credits chapter at {hint_ms} ms"
    cands.append(Candidate(T.CREDITS, chosen.start_ms + offset, None, S.CREDITS_TEXT, 1.0, words))
    if rng.random() < 0.3:
        other = rng.choice((S.SKIPDB, S.SERVER_MARKERS))
        cands.append(Candidate(T.CREDITS, chosen.start_ms + 2_000, None, other, origin="server-1"))
    return cands, x, locked


def _shape_online_intro_inside_the_chapter(rng, cands, x, locked):
    """An online intro ending inside the intro chapter, 5-5.001 s or more before its end, often with season audio
    agreeing with that answer or with the chapter (rule 3's season audio check)."""
    chapters = [c for c in cands if c.type is T.INTRO and c.source is S.CHAPTERS and c.end_ms is not None]
    if not chapters:
        return None
    chosen = min(chapters, key=lambda c: c.start_ms)
    end = chosen.end_ms - rng.choice((5_000, 5_001, max(5_001, (chosen.end_ms - chosen.start_ms) // 2)))
    crowd = rng.choice((S.INTRODB, S.SKIPDB, S.SERVER_MARKERS_IMPORTED))
    cands = [*cands, Candidate(T.INTRO, chosen.start_ms, end, crowd, 1.0, "jellyfin-1")]
    if rng.random() < 0.6:
        cands = [c for c in cands if c.source not in SEASON_AUDIO_SOURCES]
        audio_end = rng.choice((end + 2_000, end - 1_000, chosen.end_ms - 1_000))
        cands.append(Candidate(T.INTRO, chosen.start_ms + 1_000, audio_end, S.SEASON_AUDIO, 1.0, "4/5"))
    return cands, x, locked


def _shape_partial_season_match(rng, cands, x, locked):
    """Season audio one other episode supports, starting 15-15.001 s or more after an online intro that agrees on the
    end (rule 4: a partial match doesn't set the start)."""
    online = [c for c in cands if c.type is T.INTRO and c.source in (S.INTRODB, S.SKIPDB) and c.end_ms is not None]
    if not online:
        return None
    o = rng.choice(online)
    shift = rng.choice((15_000, 15_001, 40_000))
    cands = [c for c in cands if not (c.type is T.INTRO and c.source in SEASON_AUDIO_SOURCES)]
    end = o.end_ms + rng.choice((-1_000, 2_000))
    support = rng.choice(("1/1", "1/2", "2/2"))
    cands.append(Candidate(T.INTRO, o.start_ms + shift, end, S.SEASON_AUDIO, 1.0, support))
    return cands, x, locked


def _shape_ends_past_the_file(rng, cands, x, locked):
    """Credits and previews ending just past the file, on both sides of the 5 s an online answer may overshoot by
    (rule 2)."""
    ended = {}
    for c in cands:
        if c.type in (T.CREDITS, T.PREVIEW) and id(c) not in ended and rng.random() < 0.5:
            ended[id(c)] = replace(c, end_ms=x.duration_ms + rng.choice((2_001, 4_999, 5_000, 5_001)))
    return ([ended.get(id(c), c) for c in cands], x, locked) if ended else None


def _shape_another_releases_intro(rng, cands, x, locked):
    """An IntroDB or TheIntroDB intro of a season audio answer's length (or 5-5.001 s off it) shifted 10-80 s
    (rule 14)."""
    audio = [c for c in cands if c.type is T.INTRO and c.source is S.SEASON_AUDIO and c.end_ms is not None]
    if not audio:
        return None
    a = rng.choice(audio)
    shift = rng.choice((-80_000, -40_000, -15_001, -15_000, -10_000, 15_001, 40_000))
    length = a.end_ms - a.start_ms + rng.choice((-5_001, -5_000, 0, 3_000, 5_000, 5_001))
    start = max(0, a.start_ms + shift)
    crowd = rng.choice((S.INTRODB, S.THEINTRODB))
    return [*cands, Candidate(T.INTRO, start, start + length, crowd, rng.choice((0.9, 1.0)))], x, locked


def _shape_contradicted_credits_chapter(rng, cands, x, locked):
    """Credits replaced by a chapter SkipDB contradicts (Somebody Somewhere S03), with credit text agreeing with
    SkipDB, with the chapter, or not yet answered, and sometimes a server's marker (rule 3)."""
    end_anchor = x.duration_ms * rng.choice((80, 86, 93)) // 100 // 5_000 * 5_000
    early = end_anchor - rng.choice((15_000, 60_000))
    scene = [
        Candidate(T.CREDITS, end_anchor, None, S.CHAPTERS),
        Candidate(T.CREDITS, early, x.duration_ms, S.SKIPDB),
    ]
    text_at = rng.choice((None, early + 2_000, end_anchor + 1_000))
    if text_at is not None:
        scene.append(Candidate(T.CREDITS, text_at, None, S.CREDITS_TEXT))
    if rng.random() < 0.3:
        at = rng.choice((early + 3_000, end_anchor))
        scene.append(Candidate(T.CREDITS, at, None, S.SERVER_MARKERS, origin="server-1"))
    return [c for c in cands if c.type is not T.CREDITS] + scene, x, locked


def _shape_two_audio_intros(rng, cands, x, locked):
    """Two season audio intros agreeing on the end, one starting 2 s before it, so one source's own answers leave too
    short a skip once composed (rule 6)."""
    start = rng.randrange(50_000, min(150_000, x.duration_ms // 2), 5_000)
    end = start + 30_000
    pair = [
        Candidate(T.INTRO, start, end, S.SEASON_AUDIO, 1.0, "3/5"),
        Candidate(T.INTRO, end - 2_000, end + 1_000, S.SEASON_AUDIO, 1.0, "2/5"),
    ]
    return [c for c in cands if c.type is not T.INTRO] + pair, x, locked


def _shape_conflicting_credit_clusters(rng, cands, x, locked):
    """Credits replaced by two agreeing clusters that conflict, credit text in one of them (in both, a fifth of the
    time): only credit text wins such a conflict."""
    near = x.duration_ms * rng.choice((80, 86, 93)) // 100 // 5_000 * 5_000
    far = near + rng.choice((-30_000, 30_000))
    scene = [
        Candidate(T.CREDITS, near, None, S.CREDITS_TEXT),
        Candidate(T.CREDITS, near + 1_000, None, S.SKIPDB),
        Candidate(T.CREDITS, far, None, S.THEINTRODB),
        Candidate(T.CREDITS, far + 2_000, None, S.SERVER_MARKERS, origin="server-1"),
    ]
    if rng.random() < 0.2:
        scene.append(Candidate(T.CREDITS, far + 1_000, None, S.CREDITS_TEXT))
    return [c for c in cands if c.type is not T.CREDITS] + scene, x, locked


def _shape_shared_part(rng, cands, x, locked):
    """Season audio and one online intro whose edges lie too far apart to agree, with 20 s or more in common (rules 5
    and 13): only the part they share counts."""
    start = rng.randrange(20_000, min(60_000, x.duration_ms // 5), 1_000)
    online = rng.choice((S.INTRODB, S.THEINTRODB, S.SKIPDB))
    pair = [
        Candidate(T.INTRO, start, start + 40_000, S.SEASON_AUDIO, 1.0, "4/5"),
        Candidate(T.INTRO, start + 8_000, start + 50_000, online),
    ]
    return [c for c in cands if c.type is not T.INTRO] + pair, x, locked


# (shape, the share of files it is drawn for).
_SHAPES = (
    (_shape_intro_chapter_limit, 0.5),
    (_shape_importer_database, 1.0),
    (_shape_intros_at_the_start, 0.1),
    (_shape_credit_text_hint, 0.2),
    (_shape_online_intro_inside_the_chapter, 0.3),
    (_shape_partial_season_match, 0.1),
    (_shape_ends_past_the_file, 0.2),
    (_shape_another_releases_intro, 0.2),
    (_shape_contradicted_credits_chapter, 0.05),
    (_shape_two_audio_intros, 0.03),
    (_shape_conflicting_credit_clusters, 0.025),
    (_shape_shared_part, 0.02),
)


def _random_file(rng):
    """One file's candidates, context and locks."""
    duration = rng.choice((240_000, 1_320_000, 1_320_000, 2_700_000, 6_000_000))
    is_movie = rng.random() < (0.8 if duration == 6_000_000 else 0.1)
    order = ORDER if rng.random() < 0.4 else tuple(rng.sample(ORDER, rng.randint(2, len(ORDER))))
    enabled = frozenset(t for t in T if rng.random() < 0.85)
    rng.choice((0, 1))  # an unused draw, so every seed keeps the files it has
    x = DecisionContext(duration, is_movie, enabled, order)
    # Intro and recap share an anchor, as do credits and preview, so their decided markers overlap.
    start_anchor = rng.randrange(50_000, min(150_000, duration // 2), 5_000)
    end_anchor = duration * rng.choice((80, 86, 93)) // 100 // 5_000 * 5_000
    cands = [
        c
        for t in T
        if rng.random() < 0.8
        for c in _random_candidates(rng, t, duration, start_anchor if t in START_SEGMENTS else end_anchor)
    ]
    locked = {}
    for t in T:
        roll = rng.random()
        start = start_anchor - 20_000 if t in START_SEGMENTS else end_anchor
        if roll < 0.06:
            locked[t] = (Marker(t, start, start + 40_000, ("user",), locked=rng.random() < 0.5),)
        elif roll < 0.08:
            wrong_type = T.CREDITS if t is T.INTRO else T.INTRO
            locked[t] = (Marker(wrong_type, start, start + 40_000, ("user",)),)
    for shape, share in _SHAPES:
        if rng.random() < share and (shaped := shape(rng, cands, x, locked)) is not None:
            cands, x, locked = shaped
    cands = [c for c in cands if _can_answer(c.source, c.type)]
    return [_without_words(c) for c in cands], x, locked


def _without_words(c):
    """Credit text as a reader that proved no words answers. A credit text answer carrying words is a credits section
    (``test_decide_sections.py``), and the draws name a server in every origin."""
    if c.source is S.CREDITS_TEXT and not c.origin.startswith("the frames "):
        return replace(c, origin="")
    return c


# One seed of dense random files; more seeds repeat the same branches.
FILES = 1000


def _checked_edge(marker):
    return marker.end_ms if marker.type in START_SEGMENTS else marker.start_ms


def _decide_unshortened(cands, x, locked):
    """decide() without rule 7's last step (a server's own credits/preview start moving a decided start later)."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(decide_module, "shorten_to_server_markers", lambda decision, sane, ctx: decision)
        return decide(cands, x, locked)


def _unlocked_decided(decision):
    return decision.status is DecisionStatus.DECIDED and not decision.markers[0].locked


class TestProperties:
    """Properties of the finished decide() over dense random files (chapters, every crowd
    source, SkipDB, season audio and its hint, credit text, several servers' own markers and importer copies naming each
    database, locks). The rest pin the season-audio and server-marker rules and rules 6-7 as properties
    rather than cells."""

    SEEDS = (20260913,)
    FILES = FILES

    @staticmethod
    @functools.cache
    def _generated(seed, count):
        """The seed's random files, drawn once for all the properties (drawing costs as much as deciding them)."""
        rng = random.Random(seed)
        return tuple(_random_file(rng) for _ in range(count))

    def _files(self, seed):
        for cands, x, locked in self._generated(seed, self.FILES):
            yield list(cands), x, dict(locked)

    @pytest.mark.parametrize("seed", SEEDS)
    def test_rule_7_only_moves_a_decided_credits_or_preview_start_later(self, seed):
        moved = 0
        for cands, x, locked in self._files(seed):
            got, raw = decide(cands, x, locked), _decide_unshortened(cands, x, locked)
            for mtype in T:
                shortened, before = got[mtype], raw[mtype]
                if mtype in START_SEGMENTS:  # intros and recaps are never moved
                    assert shortened == before, (cands, x)
                elif _unlocked_decided(shortened):  # never decides an undecided type, never lengthens
                    assert _unlocked_decided(before), (cands, x)
                    assert shortened.markers[0].start_ms >= before.markers[0].start_ms, (cands, x)
                    assert shortened.markers[0].end_ms == before.markers[0].end_ms, (cands, x)
                    moved += next(iter(shortened.markers), None) != next(iter(before.markers), None)
                else:  # an undecided type, or a moved start that failed sanity: the decision is as it was
                    assert shortened == before, (cands, x)
        assert moved  # a generator that stopped reaching rule 7 would pass this vacuously

    @pytest.mark.parametrize("seed", SEEDS)
    def test_season_audio_decides_alone_only_an_intro_and_never_with_markers_on_servers(self, seed):
        # This season's audio decides an intro alone; the previous season's hint and markers already on a server still
        # never decide on their own, and season audio and a server's own still never agree on their own.
        only_agree = SEASON_AUDIO_SOURCES | SERVER_SOURCES
        alone = 0
        for cands, x, locked in self._files(seed):
            for mtype, decision in decide(cands, x, locked).items():
                if not _unlocked_decided(decision):
                    continue
                sources = {S(s) for s in decision.markers[0].decided_by}
                if sources <= only_agree:
                    assert mtype is T.INTRO, (cands, x, decision)
                    assert S.SEASON_AUDIO in sources, (cands, x, decision)
                    if decision.reason.startswith(SHARED_PART_REASON):
                        continue  # shortened to what a server's marker covers of it too
                    assert not sources & SERVER_SOURCES, (cands, x, decision)
                    assert decision.reason.startswith("single source (season_audio)"), (cands, x, decision)
                    alone += 1
        assert alone  # a generator that stopped reaching the rule would pass this vacuously

    @pytest.mark.parametrize("seed", SEEDS)
    def test_markers_on_servers_never_supply_the_checked_edge_unless_they_shortened_it(self, seed):
        for cands, x, locked in self._files(seed):
            for mtype, decision in decide(cands, x, locked).items():
                if not _unlocked_decided(decision):
                    continue
                of_type = [c for c in cands if c.type is mtype]
                edge = _checked_edge(next(iter(decision.markers), None))
                from_a_source = any(
                    agree_value(c, x.duration_ms) == edge for c in of_type if c.source not in SERVER_SOURCES
                )
                moved_by_a_server = shortened_by(decision) is not None and any(
                    c.start_ms == edge for c in of_type if c.source is S.SERVER_MARKERS
                )
                shared = decision.reason.startswith(SHARED_PART_REASON) and any(
                    c.source is S.SEASON_AUDIO and c.start_ms < edge < resolve_end_ms(c, x.duration_ms) for c in of_type
                )
                assert from_a_source or moved_by_a_server or shared, (cands, x, decision)

    @pytest.mark.parametrize("seed", SEEDS)
    def test_markers_on_servers_only_shorten_a_skip_decided_on_the_same_edge(self, seed):
        compared = 0
        for cands, x, locked in self._files(seed):
            got = decide(cands, x, locked)
            without = decide([c for c in cands if c.source not in SERVER_SOURCES], x, locked)
            for mtype in T:
                with_servers, bare = got[mtype], without[mtype]
                if not (_unlocked_decided(with_servers) and _unlocked_decided(bare)):
                    continue
                if shortened_by(with_servers) is None and (
                    _checked_edge(next(iter(with_servers.markers), None))
                    != _checked_edge(next(iter(bare.markers), None))
                ):
                    continue  # a server's agreement confirmed another source's edge: another decision, not a longer one
                # A server's marker can also change which rule decides: it can make an agreeing pair
                # contradict the chapter, or a composed marker fail sanity, after which the chapter's or the file's own
                # read's own edges stand. Rule 7 is about the same decision with and without the servers' markers.
                same_sources = set(with_servers.markers[0].decided_by) - {"server_markers"} == set(
                    bare.markers[0].decided_by
                )
                if not same_sources or with_servers.rule is not bare.rule:
                    continue
                compared += 1
                assert with_servers.markers[0].end_ms <= bare.markers[0].end_ms, (cands, x)
                # The start of an intro or recap can go back to where another source has it, never before that.
                listed = [c.start_ms for c in cands if c.type is mtype and c.source not in SERVER_SOURCES]
                floor = min(listed) if mtype in START_SEGMENTS else bare.markers[0].start_ms
                assert with_servers.markers[0].start_ms >= floor, (cands, x)
        assert compared

    @pytest.mark.parametrize("seed", SEEDS)
    def test_every_decided_span_passes_the_sanity_and_span_checks(self, seed):
        for cands, x, locked in self._files(seed):
            for mtype, decision in decide(cands, x, locked).items():
                if not _unlocked_decided(decision):
                    continue
                assert spans_problem(mtype, decision.markers) is None, (cands, x, decision)
                for marker in decision.markers:
                    probe = Candidate(mtype, marker.start_ms, marker.end_ms, S.CHAPTERS)
                    assert sanity_problem(probe, x) is None, (cands, x, decision)

    @pytest.mark.parametrize("seed", SEEDS)
    def test_input_order_never_matters(self, seed):
        shuffler = random.Random(seed)
        for cands, x, locked in self._files(seed):
            shuffled = cands[:]
            shuffler.shuffle(shuffled)
            assert decide(shuffled, x, locked) == decide(cands, x, locked), (cands, shuffled, x, locked)

    @pytest.mark.parametrize("seed", SEEDS)
    def test_a_lock_of_the_right_type_always_wins(self, seed):
        won = 0
        for cands, x, locked in self._files(seed):
            got = decide(cands, x, locked)
            for mtype, lock in locked.items():
                if any(m.type is not mtype for m in lock):
                    continue
                assert got[mtype].markers == tuple(replace(m, locked=True) for m in lock), (cands, x, locked)
                won += 1
        assert won

    @pytest.mark.parametrize("seed", SEEDS)
    def test_one_group_that_does_not_read_the_file_never_decides_alone(self, seed):
        never_alone = {S.INTRODB, S.THEINTRODB, S.SKIPDB, S.SEASON_AUDIO_PREVIOUS, *SERVER_SOURCES}
        checked = 0
        for cands, x, locked in self._files(seed):
            for mtype, decision in decide(cands, x, locked).items():
                if not _unlocked_decided(decision):
                    continue
                sources = {S(name) for name in decision.markers[0].decided_by}
                if sources <= never_alone:
                    groups = {independence_group(c) for c in cands if c.type is mtype and c.source in sources}
                    assert len(groups) > 1, (cands, x, decision)
                    checked += 1
        assert checked
