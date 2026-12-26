"""Which sources agree or contradict each other about one type, and the marker agreeing sources give."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import replace
from itertools import combinations

from ..marker_types import (
    ONLINE_SOURCES,
    SEASON_AUDIO_SOURCES,
    SERVER_SOURCES,
    Candidate,
    Marker,
    MarkerType,
    Source,
    resolve_end_ms,
)
from .decide_model import (
    REASON_SOURCE_LABELS,
    START_SEGMENTS,
    DecisionContext,
    DecisionStatus,
    TypeDecision,
    end_allowance_ms,
    group_label,
    independence_group,
    length_ms,
    marker_is_sane,
    no_evidence,
    sanity_problem,
    support_of,
    timed_on_any_release,
)
from .decision_rules import Note, Rule
from .speed import online_time_scale

# How far apart two answers for an intro or recap may end and still agree (rule 4). It is how near the titles' end an
# answer had to be to count as right when season audio was measured on 118 episodes with studio chapters (91 right, 13
# wrong, 14 missed).
INTRO_END_TOLERANCE_MS = 5_000
# How near another source's start has to be to back an agreed intro's start (:func:`_backed_starts`).
INTRO_START_BACKED_MS = 5_000
# How much further from another source's start an intro may end up when its times are read at the other speed
# (:func:`on_file_clock`): an early intro's start hardly moves, and may be a second or two off for other reasons.
SCALED_START_SLACK_MS = 2_000
# Season audio and an online listing with the same titles at another time are this close in length, where a shift is
# worked out from the two (:func:`listing_shift_ms`). Tighter than the end tolerance rule 14 only drops an answer on: a
# shift is the middle of the start's and the end's, so a 5 s length difference leaves it 2.5 s uncertain, more than two
# episodes' shifts may differ by (``audio.season_openings.SAME_SHIFT_MS``).
SAME_TITLES_LENGTH_MS = 3_000
# How near a moved listing's start and end have to be to what season audio hears here (:func:`moved_listings`).
MOVED_LISTING_HEARD_WITHIN_MS = 3_000
# How far apart two answers for credits or a preview may start and still agree (rule 4): what counted as right when
# credit text was measured on 80 files (its version 3: 66 right, 1 early, 5 late).
CREDITS_START_TOLERANCE_MS = 10_000
# Credit text reads this file's own frames; an online credits start was timed on whichever release its users had. In a
# cluster of agreeing credits answers, credit text supplies the start whenever the source-order winner starts further
# than this from it (one show's IntroDB, read on this file's clock, was 6-7 s into the roll where credit text had its
# first card).
TEXT_OVER_ONLINE_MS = 5_000
# On an episode an online database's start loses to credit text's from this much before it. In 64 shows whose online
# start was 1-5 s before credit text's, the online one cut the last scene in over 20 and credit text's in none. The
# frames are read a second apart, so a smaller gap says nothing.
EPISODE_TEXT_AFTER_ONLINE_MS = 1_000
# The note a credits decision's reason carries when credit text supplied the start of agreeing answers over another
# source that isn't a server's marker, by :func:`_text_starts_over` or by the user's order
# (:func:`took_start_from_text`). A server's marker may still move that start later afterwards (rule 7), which the
# reason then adds.
TEXT_START_NOTE = Note.START_FROM_TEXT.phrase
# Season audio doesn't confirm markers already on a server on its own: a server's own intro detection matches audio
# across episodes too (precision first). Agreement needs a source outside these.
AUDIO_OR_SERVER = SERVER_SOURCES | SEASON_AUDIO_SOURCES
READS_THE_FILE = SEASON_AUDIO_SOURCES | {Source.CHAPTERS, Source.CREDITS_TEXT}
# The file reads that win a disagreement with online or server answers: where those can't settle credits, credit text
# decides, and an agreeing pair of them doesn't overrule it. Season audio doesn't: an intro disagreement stays undecided
# by these rules, unless it is about a chapter, which season audio settles by agreeing with either side
# (:func:`reads_that_agree`, :func:`_audio_over_chapter`); :func:`settle_a_contradiction` comes after them.
# Measured: where season audio and an online or server
# intro disagreed, both sides were wrong 6/10; where credit text disagreed it was right or late 45/60 while the
# disagreeing Plex/SkipDB answer was early twice as often. Chapters are a release's labels, not a read of the file.
WINS_A_DISAGREEMENT = frozenset({Source.CREDITS_TEXT})
# An IntroDB or TheIntroDB intro with season audio's length (within the 5 s end tolerance) that starts more than this
# far from it is the same intro on another release's clock (one show's S03E03-E08: 50-80 s earlier, a release without
# the episode's recap), not a contradiction (rule 14). A shift of a few seconds is two answers disagreeing about one
# segment's edges (two other shows: season audio wrong), so it still disagrees.
OTHER_RELEASE_MIN_SHIFT_MS = 15_000
# A season audio intro one other episode supports may be only part of the opening when another source starts more than
# this before it (:func:`_partial_season_match`). The same length of time as ``OTHER_RELEASE_MIN_SHIFT_MS``, which asks
# whether two answers are one intro on two clocks.
PARTIAL_MATCH_EARLIER_START_MS = 15_000
# The least two sources must share for that part to count as the intro, where they start or end it too far apart to
# agree (:func:`_part_both_have`, :func:`_part_the_sides_share`): a shorter part can be a logo (the one wrong one in 67
# shows was a 13 s logo). The same length as ``MIN_ONLINE_INTRO_AT_START_MS``, which asks whether one answer is a logo.
# It is also the least an agreed intro is cut to where season audio hears longer titles (:func:`compose_cluster`).
# Three limits say how far a listing is from season audio: within ``INTRO_END_TOLERANCE_MS`` (5 s) on the end they
# agree; further apart only the shared part counts, of this length; and an online intro of season audio's length more
# than ``OTHER_RELEASE_MIN_SHIFT_MS`` (15 s) away is the same intro on another release's clock, so it is left out.
MIN_SHARED_INTRO_MS = 20_000
# Both must be at least this long: a short card matches a stretch of another length by chance (one episode,
# a 16 s title card beside a 15 s season audio answer elsewhere). The show's name on screen in season audio's rules that
# out (Top Gear S04E04: 21 s from the file's start, listed 20 s long and 30 s later).
OTHER_RELEASE_MIN_LENGTH_MS = 30_000
# How a decision's reason starts where agreeing sources contradict the chapter, each other or the result: what
# :func:`settle_a_contradiction` settles.
CHAPTERS_CONTRADICTED = Rule.CHAPTERS_CONTRADICTED.phrase
SOURCES_CONFLICT = Rule.SOURCES_CONFLICT.phrase
RESULT_CONTRADICTED = Rule.RESULT_CONTRADICTED.phrase
ENUM_ORDER = {source: i for i, source in enumerate(Source)}


def tolerance_ms(mtype: MarkerType) -> int:
    return INTRO_END_TOLERANCE_MS if mtype in START_SEGMENTS else CREDITS_START_TOLERANCE_MS


def agree_value(c: Candidate, duration_ms: int) -> int:
    """The single number agreement is judged on: resolved end for intro/recap, start for credits/preview."""
    return resolve_end_ms(c, duration_ms) if c.type in START_SEGMENTS else c.start_ms


def checked_value(mtype: MarkerType, marker: Marker) -> int:
    """The same edge as :func:`agree_value`, read from a decided or proposed marker."""
    return marker.end_ms if mtype in START_SEGMENTS else marker.start_ms


def agree(a: Candidate, b: Candidate, duration_ms: int) -> bool:
    return abs(agree_value(a, duration_ms) - agree_value(b, duration_ms)) <= tolerance_ms(a.type)


def marker_agreement(candidate: Candidate, marker: Marker, duration_ms: int) -> tuple[bool, int]:
    """How one source's answer compares with a decided span, on the edge the decision judges its type on: the end of
    an intro or recap, the start of credits or a preview.

    Args:
        candidate: The source's answer.
        marker: A decided span of the same type.
        duration_ms: The file's length.

    Returns:
        Whether they agree, and how far apart that edge is in milliseconds.
    """
    gap = abs(agree_value(candidate, duration_ms) - checked_value(candidate.type, marker))
    return gap <= tolerance_ms(candidate.type), gap


def _precedence(source: Source, order: tuple[str, ...]) -> int:
    try:
        return order.index(source.value)
    except ValueError:
        return len(order)


def sort_key(ctx: DecisionContext) -> Callable[[Candidate], tuple]:
    """Key ranking candidates best-first.

    Order: the user's source order (sources missing from it rank after every listed one), then
    Source enum declaration order, then higher confidence (a NaN or infinite confidence counts as
    0.0, since NaN compares false both ways and would make the order depend on input order), then
    the shorter skip -- the safer checked edge (earlier intro/recap end, later credits/preview
    start), then the safer other edge (later intro/recap start, earlier resolved credits/preview
    end) -- then the raw end (no end first). The shorter-skip levels are a deliberate choice: when
    nothing else separates two candidates, a skip that is too short only shows the viewer more.
    Two candidates only tie when they differ in nothing but `origin` or `copied_from`, or in confidences that
    all rank as 0.0 (NaN/inf); either way they publish identical markers (an importer copy, the only candidate
    `copied_from` sets, never supplies an edge alone) -- so no result can depend on input order.
    """

    def key(c: Candidate) -> tuple:
        end = resolve_end_ms(c, ctx.duration_ms)
        shorter_skip = (end, -c.start_ms) if c.type in START_SEGMENTS else (-c.start_ms, end)
        return (
            _precedence(c.source, ctx.source_order),
            ENUM_ORDER[c.source],
            -(c.confidence if math.isfinite(c.confidence) else 0.0),
            *shorter_skip,
            -1 if c.end_ms is None else c.end_ms,
        )

    return key


def source_sort_key(ctx: DecisionContext) -> Callable[[Source], tuple[int, int]]:
    """Key for ranking bare Source values (e.g. a decided_by list): user's order, then enum order."""
    return lambda s: (_precedence(s, ctx.source_order), ENUM_ORDER[s])


def own_marker(candidate: Candidate, ctx: DecisionContext) -> Marker:
    """A marker made of one candidate's own edges, credited to its source alone."""
    return Marker(
        type=candidate.type,
        start_ms=candidate.start_ms,
        end_ms=resolve_end_ms(candidate, ctx.duration_ms),
        decided_by=(candidate.source.value,),
    )


def reads_that_agree(marker: Marker, candidates: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """The file reads that settle a disagreement about a marker's checked edge (an intro's or recap's end, credits' or a
    preview's start) and agree with it: credit text (``WINS_A_DISAGREEMENT``), and for an intro a chapter gave, season
    audio, which hears where the titles the season shares stop."""
    settles = WINS_A_DISAGREEMENT
    if marker.type is MarkerType.INTRO and Source.CHAPTERS.value in marker.decided_by:
        settles = settles | {Source.SEASON_AUDIO}
    checked = checked_value(marker.type, marker)
    tol = tolerance_ms(marker.type)
    return [c for c in candidates if c.source in settles and abs(agree_value(c, ctx.duration_ms) - checked) <= tol]


def rests_on_a_file_read(marker: Marker, candidates: list[Candidate], ctx: DecisionContext) -> bool:
    """Whether a read of this file backs a decided marker (:func:`reads_that_agree`). Credit text must be credited with
    it; season audio agreeing with an intro chapter backs it even where the chapter decided alone."""
    return any(
        c.source is Source.SEASON_AUDIO or c.source.value in marker.decided_by
        for c in reads_that_agree(marker, candidates, ctx)
    )


def _credit_text_with_own_marker(candidates: list[Candidate], ctx: DecisionContext) -> Candidate | None:
    """The best-ranked candidate that wins a disagreement (``WINS_A_DISAGREEMENT``, credit text) whose own edges are
    sane; None otherwise."""
    reads = [c for c in candidates if c.source in WINS_A_DISAGREEMENT and marker_is_sane(own_marker(c, ctx), ctx)]
    return min(reads, key=sort_key(ctx), default=None)


def agreeing_cliques(candidates: list[Candidate], mtype: MarkerType, ctx: DecisionContext) -> list[list[Candidate]]:
    """Every maximal set of mutually agreeing candidates that spans >= 2 independent groups and holds a candidate
    that is neither a server marker nor season audio (so it may supply times, and season audio and a server's own
    detection never decide together).

    Agreement compares exactly one number per candidate (end for intro/recap, start for
    credits/preview) against a fixed tolerance, so every maximal agreeing set is a contiguous
    window over candidates sorted by that number: sort, then for each left edge slide the right
    edge out as far as the tolerance allows. A window that doesn't reach further right than the
    last one is a subset of it and is skipped. The windows come back in ascending order of their
    smallest compared value, each sorted best-first. A window of server markers alone (a server's
    own and an importer plugin's copy) publishes nothing; the contradiction guard still counts it.
    """
    tol = tolerance_ms(mtype)
    rank = sort_key(ctx)
    by_value = sorted(candidates, key=lambda c: (agree_value(c, ctx.duration_ms), rank(c)))
    values = [agree_value(c, ctx.duration_ms) for c in by_value]
    cliques: list[list[Candidate]] = []
    last_hi, hi = -1, 0
    for lo in range(len(by_value)):
        hi = max(hi, lo)
        while hi + 1 < len(by_value) and values[hi + 1] - values[lo] <= tol:
            hi += 1
        if hi <= last_hi:
            continue
        last_hi = hi
        window = by_value[lo : hi + 1]
        if len({independence_group(c) for c in window}) >= 2 and any(c.source not in AUDIO_OR_SERVER for c in window):
            cliques.append(sorted(window, key=rank))
    return cliques


def safer_other_edge(
    mtype: MarkerType, suppliers: list[Candidate], ctx: DecisionContext
) -> tuple[int, list[Candidate]]:
    """The safer unchecked edge across `suppliers` and the candidates that have it.

    Intro/recap: the latest start. Credits/preview: the earliest end (a missing/EOF end resolves to
    duration first). Both shorten the skip rather than grow it.
    """
    if mtype in START_SEGMENTS:
        value = max(c.start_ms for c in suppliers)
        return value, [c for c in suppliers if c.start_ms == value]
    value = min(resolve_end_ms(c, ctx.duration_ms) for c in suppliers)
    return value, [c for c in suppliers if resolve_end_ms(c, ctx.duration_ms) == value]


def _backed_starts(suppliers: list[Candidate]) -> list[Candidate]:
    """The candidates whose start another source has too, within ``INTRO_START_BACKED_MS``; all of them when none is.

    One source alone can list the titles from partway in (Cosmos S01E08: 93 s, where two others have 60 and 64 s). A
    server's own marker backs a start as any other does: it can take the skip back to where another source has it, never
    before that. IntroDB and TheIntroDB back each other here, though they count as one source for whether there is an
    intro. An importer plugin's copy says nothing its database doesn't.
    """

    def backs(o: Candidate, c: Candidate) -> bool:
        copied = Source.SERVER_MARKERS_IMPORTED in (o.source, c.source) and independence_group(o) == independence_group(
            c
        )
        return o.source is not c.source and not copied and abs(o.start_ms - c.start_ms) <= INTRO_START_BACKED_MS

    return [c for c in suppliers if any(backs(o, c) for o in suppliers)] or suppliers


def edge_pool(mtype: MarkerType, confirmed: list[Candidate]) -> list[Candidate]:
    """The candidates of ``confirmed`` whose unchecked edge may be taken. An intro's or recap's start comes from none
    that may be only part of the opening (:func:`_partial_season_match`) and, where one is, from one another source
    backs (:func:`_backed_starts`); credits and previews take any."""
    if mtype not in START_SEGMENTS:
        return confirmed
    return _backed_starts([c for c in confirmed if not _partial_season_match(c, confirmed)] or confirmed)


def _edges(mtype: MarkerType, checked: int, other: int) -> tuple[int, int]:
    """(start_ms, end_ms) from the checked edge and the unchecked edge."""
    return (other, checked) if mtype in START_SEGMENTS else (checked, other)


def composed_marker(mtype: MarkerType, checked: int, other: int, sources: set[Source], ctx: DecisionContext) -> Marker:
    """A marker from its checked and unchecked edges, credited to `sources` in source order."""
    start_ms, end_ms = _edges(mtype, checked, other)
    decided_by = tuple(s.value for s in sorted(sources, key=source_sort_key(ctx)))
    return Marker(type=mtype, start_ms=start_ms, end_ms=end_ms, decided_by=decided_by)


def compose_cluster(
    cluster: list[Candidate], mtype: MarkerType, ctx: DecisionContext, *, text_start: bool = False
) -> tuple[Marker, Candidate]:
    """Build the marker a cluster of >= 2 independent groups would publish, and its time winner.

    Only confirming candidates (those agreeing with a member of a different independent group)
    may supply times. The checked edge comes from the best-ranked confirming non-server candidate
    (source order first, see :func:`sort_key`). The unchecked edge is the safer value across every confirming
    candidate, server markers included -- intro/recap start = the latest start another source backs
    (:func:`_backed_starts`), credits/preview end = the earliest end (a missing/EOF end resolves to duration first) --
    so a server marker can shorten the skip, or take its start back to where another source has it, but never sets
    the checked edge. :func:`agreeing_cliques` only
    returns clusters holding a non-server candidate, and every member of one confirms.

    decided_by names the winner, whichever candidate(s) supplied the unchecked edge, and every
    other confirming candidate that directly agrees with the winner, in source order.

    An intro's or recap's end: with a confirming source that reads this file (``READS_THE_FILE``), an answer
    :func:`timed_on_any_release` doesn't supply it, whatever the order -- its times come from another release (South
    Park S01: IntroDB's 30.0 s and season audio's 33.6 s agree, the theme ends at 35.5 s). Credits keep the order,
    except with ``text_start`` (a cluster weighed against a credits chapter, rule 3): a confirming credit text answer
    then supplies the start, which it reads from this file's frames. A confirming credit text answer also supplies the
    start when the source-order winner's is too far from it (:func:`_text_starts_over`).

    An intro left under ``MIN_SHARED_INTRO_MS`` by another answer's late start, where season audio heard titles at
    least that long from more than ``INTRO_END_TOLERANCE_MS`` earlier, takes season audio's start: the few seconds
    left aren't the titles.
    """
    confirmed = [
        c
        for c in cluster
        if any(independence_group(o) != independence_group(c) and agree(c, o, ctx.duration_ms) for o in cluster)
    ]
    confirmed_non_server = [c for c in confirmed if c.source not in SERVER_SOURCES]
    rank = sort_key(ctx)
    file_edge = mtype in START_SEGMENTS and any(c.source in READS_THE_FILE for c in confirmed_non_server)

    def winner_key(c: Candidate) -> tuple:
        return file_edge and timed_on_any_release(c), text_start and c.source is not Source.CREDITS_TEXT, rank(c)

    winner = min(confirmed_non_server, key=winner_key)
    if mtype is MarkerType.CREDITS:
        text = min((c for c in confirmed_non_server if c.source is Source.CREDITS_TEXT), key=rank, default=None)
        if text is not None and _text_starts_over(text, winner, ctx):
            winner = text
    other_edge, edge_suppliers = safer_other_edge(mtype, edge_pool(mtype, confirmed), ctx)
    agreeing_with_winner = [c for c in confirmed if agree(winner, c, ctx.duration_ms)]
    sources = {c.source for c in [winner, *edge_suppliers, *agreeing_with_winner]}
    marker = composed_marker(mtype, agree_value(winner, ctx.duration_ms), other_edge, sources, ctx)
    short = marker.end_ms - marker.start_ms < MIN_SHARED_INTRO_MS
    if mtype is MarkerType.INTRO and short and marker_is_sane(marker, ctx):
        earlier = [
            c
            for c in edge_pool(mtype, confirmed)
            if c.source is Source.SEASON_AUDIO
            and resolve_end_ms(c, ctx.duration_ms) - c.start_ms >= MIN_SHARED_INTRO_MS
            and c.start_ms < marker.start_ms - INTRO_END_TOLERANCE_MS
        ]
        if earlier:
            start_ms = min(c.start_ms for c in earlier)
            marker = composed_marker(mtype, marker.end_ms, start_ms, sources | {Source.SEASON_AUDIO}, ctx)
    return marker, winner


def _text_starts_over(text: Candidate, winner: Candidate, ctx: DecisionContext) -> bool:
    """Whether credit text supplies the start of agreeing credits answers over the source-order winner (rule 4).

    The online answers were timed on whichever release their users had. More than ``TEXT_OVER_ONLINE_MS`` from credit
    text's, a start gives way (one show's episodes: IntroDB, read on this file's clock, 6-7 s into the roll where credit
    text had its first card). On an episode, an online database's start does from ``EPISODE_TEXT_AFTER_ONLINE_MS``
    before it: skipping there cuts the end of the last scene.
    """
    later_ms = text.start_ms - winner.start_ms
    if abs(later_ms) > TEXT_OVER_ONLINE_MS:
        return True
    return not ctx.is_movie and winner.source in ONLINE_SOURCES and later_ms > EPISODE_TEXT_AFTER_ONLINE_MS


def _partial_season_match(candidate: Candidate, confirmed: list[Candidate]) -> bool:
    """Whether a season audio intro may be only part of the opening, so it doesn't set an agreed intro's start (rule 4):
    one other episode supports it (:func:`support_of`), and an agreeing answer of another source that isn't a
    server's marker starts more than ``PARTIAL_MATCH_EARLIER_START_MS`` (15 s) before it. Two files can share only part
    of their opening (a season split over three disks left two episodes matched with each other alone, at 63-112 s of a
    5-112 s title sequence IntroDB had right), where a stretch more episodes share is the opening itself.
    """
    if candidate.source is not Source.SEASON_AUDIO or support_of(candidate) != 1:
        return False
    return any(
        c.source not in SERVER_SOURCES
        and independence_group(c) != independence_group(candidate)
        and candidate.start_ms - c.start_ms > PARTIAL_MATCH_EARLIER_START_MS
        for c in confirmed
    )


def contradicting_groups(marker: Marker, pool: list[Candidate], ctx: DecisionContext) -> list[str]:
    """Groups of every agreeing cross-group pair in `pool` whose members are both beyond tolerance of marker.

    Such a pair is two independent sources saying the published checked edge is wrong. Agreement
    isn't transitive, so a third candidate agreeing with both the result and the pair (a bridge)
    can merge everything into one cluster without the pair ever agreeing with the result itself.
    """
    d = ctx.duration_ms
    value = checked_value(marker.type, marker)
    far = [c for c in pool if abs(agree_value(c, d) - value) > tolerance_ms(marker.type)]
    pairs = [
        (a, b) for a, b in combinations(far, 2) if independence_group(a) != independence_group(b) and agree(a, b, d)
    ]
    return sorted({independence_group(c) for pair in pairs for c in pair})


def decide_from_cliques(
    mtype: MarkerType, cliques: list[list[Candidate]], ctx: DecisionContext, *, text_start: bool = False
) -> TypeDecision:
    """The decision of agreeing clusters. Clusters that conflict with each other leave the type undecided, unless
    exactly one of them holds credit text (``WINS_A_DISAGREEMENT``): that cluster decides. A composed marker that
    fails sanity gives way to credit text's own edges, or leaves the type undecided; an intro's never has any."""
    composed = [compose_cluster(cl, mtype, ctx, text_start=text_start) for cl in cliques]
    values = [checked_value(mtype, m) for m, _ in composed]
    outvoted = ""
    if max(values) - min(values) > tolerance_ms(mtype):
        rank = sort_key(ctx)
        # Stable sort: clusters sharing a winner keep ascending compared-value order.
        ranked = sorted(composed, key=lambda mw: rank(mw[1]))
        names = " vs ".join(dict.fromkeys(group_label(independence_group(winner)) for _, winner in ranked))
        read = [cl for cl in cliques if any(c.source in WINS_A_DISAGREEMENT for c in cl)]
        if len(read) != 1:
            return no_evidence(mtype, ranked[0][0], Rule.SOURCES_CONFLICT, f"{SOURCES_CONFLICT}: {names}")
        cliques = read
        outvoted = f"; agreeing sources conflict ({names}), the side credit text agrees with is used"

    merged = list({id(c): c for cl in cliques for c in cl}.values())
    marker, winner = compose_cluster(merged, mtype, ctx, text_start=text_start)
    if not marker_is_sane(marker, ctx):
        text_read = _credit_text_with_own_marker(merged, ctx)
        if text_read is None:
            return no_evidence(mtype, own_marker(winner, ctx), Rule.AGREEING_OTHER_EDGE_DISAGREES)
        single = Rule.SINGLE_SOURCE.phrase.format(source=text_read.source.value)
        reason = f"{single}; {Rule.AGREEING_OTHER_EDGE_DISAGREES.phrase}"
        return TypeDecision(
            mtype, DecisionStatus.DECIDED, (own_marker(text_read, ctx),), None, reason, rule=Rule.SINGLE_SOURCE
        )
    reason = Rule.SOURCES_AGREE.phrase + ", ".join(marker.decided_by) + outvoted
    notes: frozenset[Note] = frozenset()
    if mtype is MarkerType.CREDITS and not text_start and winner.source is Source.CREDITS_TEXT:
        others = {c.source for c in merged if c.source.value in marker.decided_by} - SERVER_SOURCES - {winner.source}
        if others:
            reason += f"; {TEXT_START_NOTE}"
            notes = frozenset({Note.START_FROM_TEXT})
    return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, reason, rule=Rule.SOURCES_AGREE, notes=notes)


def file_clock_may_matter(candidates: Iterable[Candidate], duration_ms: int) -> bool:
    """Whether reading online times on the file's clock (:func:`on_file_clock`) can change a decision: an answer
    :func:`timed_on_any_release` has a candidate of its type from another independent group to agree with, and as it
    is it agrees with none of them or its times fall outside the file. A raw reading that agrees is kept unscaled, so
    the file's frame rate can't move it.

    Args:
        candidates: A file's evidence (of the sources turned on).
        duration_ms: The file's duration; 0 or less when unknown (then any disagreement may matter).

    Returns:
        True when the file's frame rate is worth reading for its decision.
    """
    found = list(candidates)
    for c in found:
        if not timed_on_any_release(c):
            continue
        others = [o for o in found if o.type is c.type and independence_group(o) != independence_group(c)]
        if not others:
            continue
        outside = duration_ms > 0 and (
            c.start_ms >= duration_ms or (c.end_ms is not None and c.end_ms > duration_ms + end_allowance_ms(c))
        )
        if outside or not any(agree(c, o, duration_ms) for o in others):
            return True
    return False


def _read_at_the_other_speed(
    raw: Candidate, scaled: Candidate, agreeing: list[Candidate], duration_ms: int
) -> Candidate:
    """An online answer whose end agrees with other sources' once scaled, with the edges it counts with.

    A release at another speed is off at both ends. Where scaling an intro or recap only brings the ends together, the
    listing just stops short of the titles (Hijack S02E07: 222-267 s, where Plex has 214-278 s), and its scaled start is
    in the middle of them: then it keeps the start it has and ends no later than those sources do.
    """
    if raw.type not in START_SEGMENTS or any(
        abs(scaled.start_ms - o.start_ms) <= abs(raw.start_ms - o.start_ms) + SCALED_START_SLACK_MS for o in agreeing
    ):
        return scaled
    ends = [resolve_end_ms(c, duration_ms) for c in (scaled, *agreeing)]
    return replace(raw, end_ms=min(ends))


def on_file_clock(of_type: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """One type's candidates that pass :func:`sanity_problem`, with online times read on the file's own clock where
    they were timed on a release at the other speed (``speed.online_time_scale``: a 25 fps file and a film-rate one).

    An answer :func:`timed_on_any_release` is read scaled only when, as it is, it agrees with no sane candidate of
    another independent group and, scaled, it is sane and agrees with one, at the edges
    :func:`_read_at_the_other_speed` gives it; that includes an answer that fails sanity as it is (credits timed on the
    longer film-rate release can start after a 25 fps file ends). A raw reading that agrees is always kept: an early
    intro can agree both ways (4.3 % of a 60 s end is 2.6 s), and scaling it then would move an edge no source reported.
    An answer that agrees neither way stays as it is, so it still disagrees (or, failing sanity, is left out). A
    server's own marker counts as on any file: one made for an earlier file of the item (``Candidate.stale``) is dropped
    as :func:`decide` starts, before this runs, and an older version's answer from a Plex server showing our markers
    isn't stored as evidence (``pipeline_facts.drop_older_reader_answer``).

    Each answer is judged against the sane candidates as they came, so the result doesn't depend on their order.

    Args:
        of_type: One type's candidates.
        ctx: The file's context (its duration and frame rate).

    Returns:
        The sane candidates, a scaled answer in place of its raw one.
    """
    sane = [c for c in of_type if sanity_problem(c, ctx) is None]
    scale = online_time_scale(ctx.frame_rate)
    if scale is None:
        return sane
    d = ctx.duration_ms
    out = []
    for c in of_type:
        raw_sane = any(c is kept for kept in sane)
        if timed_on_any_release(c):
            others = [o for o in sane if independence_group(o) != independence_group(c)]
            end_ms = None if c.end_ms is None else round(c.end_ms * scale)
            scaled = replace(c, start_ms=round(c.start_ms * scale), end_ms=end_ms)
            agreeing = [o for o in others if agree(scaled, o, d)]
            if (
                agreeing
                and not (raw_sane and any(agree(c, o, d) for o in others))
                and sanity_problem(scaled, ctx) is None
            ):
                read = _read_at_the_other_speed(c, scaled, agreeing, d)
                out.append(read if sanity_problem(read, ctx) is None else scaled)
                continue
        if raw_sane:
            out.append(c)
    return out


def without_another_releases_intro(sane: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """The candidates without an intro or recap that is season audio's on another release's clock (rule 14).

    An answer :func:`timed_on_any_release` is left out when, as it is, it agrees with no candidate of another group, and
    a season audio answer (this season's, not the previous season's hint) has its length within the 5 s end tolerance,
    a start more than ``OTHER_RELEASE_MIN_SHIFT_MS`` away, and both are at least ``OTHER_RELEASE_MIN_LENGTH_MS`` long
    or season audio's shows the show's name (``Candidate.shows_name``).
    Its times then say where the intro sits on a release with more or less before it, nothing about this file: it
    neither confirms nor contradicts, so season audio decides as it would alone. Each answer is judged against the
    candidates as they came, so the result doesn't depend on their order.

    Args:
        sane: One type's candidates as read on the file's clock (:func:`on_file_clock`).
        ctx: The file's context.

    Returns:
        ``sane`` without such answers.
    """
    audio = [c for c in sane if c.source is Source.SEASON_AUDIO]
    if not audio:
        return sane
    d = ctx.duration_ms

    def on_another_clock(c: Candidate) -> bool:
        if c.type not in START_SEGMENTS or not timed_on_any_release(c):
            return False
        if any(independence_group(o) != independence_group(c) and agree(c, o, d) for o in sane):
            return False
        return any(
            (a.shows_name or min(length_ms(c, d), length_ms(a, d)) >= OTHER_RELEASE_MIN_LENGTH_MS)
            and _same_titles(c, a, d, within_ms=INTRO_END_TOLERANCE_MS)
            and abs(c.start_ms - a.start_ms) > OTHER_RELEASE_MIN_SHIFT_MS
            for a in audio
        )

    return [c for c in sane if not on_another_clock(c)]


def confirmed_early_credits(of_type: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """Credit text and online starts that agree with each other inside the episode's tail but before the last 25 %.

    An episode under 30 minutes reads a tail longer than its last quarter, so a roll can start where the position rule
    refuses it: a short episode with a long roll, or a scene after the roll. Two independent readings of the same
    start, the file's own frames and an online database, are kept there; nothing else is (a chapter, a server's marker,
    an online answer alone). Each has to pass every other sanity check with only the window widened to the tail.

    Args:
        of_type: The credits candidates.
        ctx: The file's context.

    Returns:
        The agreeing candidates the usual rule refuses; empty when the tail reaches no earlier than the window the
        rules already keep.
    """
    if ctx.credits_scan_window_ms <= ctx.credits_window_ms:
        return []
    scan_ctx = replace(ctx, credits_window_ms=ctx.credits_scan_window_ms)
    in_tail = [c for c in of_type if sanity_problem(c, scan_ctx) is None]
    text = [c for c in in_tail if c.source is Source.CREDITS_TEXT]
    online = [c for c in in_tail if c.source in ONLINE_SOURCES]
    agreeing = [(t, o) for t in text for o in online if agree(t, o, ctx.duration_ms)]
    # One of a pair may already be kept by the usual rule (an online start just inside the last quarter): only the
    # early ones are added.
    return [c for c in in_tail if sanity_problem(c, ctx) is not None and any(c is t or c is o for t, o in agreeing)]


def source_names(decided_by: Iterable[str]) -> list[str]:
    """What a reason calls a marker's sources (``Marker.decided_by``), each once."""
    return list(dict.fromkeys(REASON_SOURCE_LABELS.get(Source(s), s) for s in decided_by))


def names_of(marker: Marker) -> str:
    """The sources a marker was decided by, as a reason names them."""
    return " and ".join(source_names(marker.decided_by))


def _same_titles(a: Candidate, b: Candidate, duration_ms: int, *, within_ms: int) -> bool:
    """Whether two answers, wherever they lie, can be the same titles: their lengths are within ``within_ms``."""
    return abs(length_ms(a, duration_ms) - length_ms(b, duration_ms)) <= within_ms


def listing_shift_ms(listed: Candidate, audio: Candidate, duration_ms: int) -> int | None:
    """How much later season audio hears the titles than an online listing of the same length has them (negative:
    earlier). None when the two aren't the same length: then they don't have the same titles."""
    start = audio.start_ms - listed.start_ms
    end = resolve_end_ms(audio, duration_ms) - resolve_end_ms(listed, duration_ms)
    same = _same_titles(listed, audio, duration_ms, within_ms=SAME_TITLES_LENGTH_MS)
    return round((start + end) / 2) if same else None


def moved_listings(candidates: list[Candidate], ctx: DecisionContext) -> list[Candidate] | None:
    """The candidates with IntroDB's and TheIntroDB's intro moved to where this file plays it, or None when neither is.

    People time them on their own copy, and another release can open with a channel's logo or leave the recap out: Below
    Deck's titles play 10 s after where TheIntroDB lists them all season. One is moved only by what other episodes of
    the season are off by (``DecisionContext.listing_shifts_ms``), only onto what season audio hears here, and only when
    no other source has the listed time. With an intro chapter none is: moved, it only repeats season audio, which
    mustn't outvote the file's own chapters by itself."""
    d = ctx.duration_ms
    intros = [c for c in candidates if c.type is MarkerType.INTRO and sanity_problem(c, ctx) is None]
    if any(c.source is Source.CHAPTERS for c in intros):
        return None
    audio = [c for c in intros if c.source is Source.SEASON_AUDIO]
    others = [c for c in intros if c.source not in SEASON_AUDIO_SOURCES]

    def moved(c: Candidate) -> Candidate:
        if c.type is not MarkerType.INTRO or any(
            agree(c, o, d) for o in others if independence_group(o) != independence_group(c)
        ):
            return c
        shift = ctx.listing_shifts_ms.get(c.source, 0)
        shifted = replace(c, start_ms=c.start_ms + shift, end_ms=resolve_end_ms(c, d) + shift)
        heard = any(
            abs(a.start_ms - shifted.start_ms) <= MOVED_LISTING_HEARD_WITHIN_MS
            and abs(resolve_end_ms(a, d) - resolve_end_ms(shifted, d)) <= MOVED_LISTING_HEARD_WITHIN_MS
            for a in audio
        )
        return shifted if shift and heard else c

    out = [moved(c) for c in candidates]
    return None if out == candidates else out
