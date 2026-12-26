"""The decision for a type the file has chapters for (rule 3)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import NamedTuple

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
from .decide_agreement import (
    CHAPTERS_CONTRADICTED,
    agree_value,
    agreeing_cliques,
    checked_value,
    compose_cluster,
    composed_marker,
    decide_from_cliques,
    edge_pool,
    own_marker,
    reads_that_agree,
    safer_other_edge,
    source_names,
    source_sort_key,
    tolerance_ms,
)
from .decide_model import (
    MOVIE_CREDITS_MAX_FROM_END_MS,
    REASON_SOURCE_LABELS,
    START_SEGMENTS,
    DecisionContext,
    DecisionStatus,
    TypeDecision,
    chosen_chapter,
    decided_marker,
    independence_group,
    marker_is_sane,
    no_evidence,
    sanity_problem,
)
from .decision_rules import Note, Rule

TEXT_CHECKS_CHAPTER_REASON = Rule.TEXT_CHECKS_CHAPTER.phrase
TEXT_OVER_CHAPTER_REASON = Rule.TEXT_OVER_CHAPTER.phrase
TEXT_MOVES_CHAPTER_REASON = Rule.TEXT_MOVES_CHAPTER.phrase
AUDIO_OVER_CHAPTER_REASON = Rule.AUDIO_OVER_CHAPTER.phrase
# :func:`chapter_hint`'s label, read back.
_CHAPTER_HINT_RE = re.compile(r"^the frames (move|keep) the credits chapter at (\d+) ms(?: to (\d+) ms)?$")


def decide_from_chapters(
    mtype: MarkerType, chapters: list[Candidate], others: list[Candidate], ctx: DecisionContext
) -> TypeDecision:
    """Accept the first intro/recap or last credits/preview chapter unless agreeing sources contradict it.

    When >= 2 independent non-chapter groups agree with the chapter's checked edge, and the safer
    unchecked edge across the chapter and those agreeing candidates (:func:`edge_pool`; server markers included: they
    may shorten the skip) is safer than the chapter's own, it replaces the chapter's; decided_by then adds every
    agreeing source. A replacement that fails sanity leaves the chapter's own edges.

    An intro chapter longer than the season's limit (``ctx.intro_chapter_limit_ms``) needs one agreeing group instead
    of none, and not markers already on a server (a chapter they alone confirm still counts as chapters alone, rule
    7); the agreeing candidates then shorten the skip the same way and are always credited. Without one, the other
    answers decide on their own where they can (:func:`decide_type`).

    Agreeing clusters that contradict the chapter leave the type undecided, unless the detector that reads this file
    settles it (:func:`reads_that_agree`: credit text, season audio for an intro). Agreeing with the chapter, it keeps
    the chapter, credited with it. An intro's agreeing clusters decide when season audio is in each
    (:func:`_audio_over_chapter`). Credits (rule 3):
    a cluster holding credit text is weighed at credit text's start. When every cluster that contradicts the chapter
    holds credit text and a source of another group, a server's own marker included, they decide instead
    (:func:`_text_over_chapter`). A SkipDB answer contradicting a chapter nothing else agrees with leaves it undecided
    while credit text is among the sources and hasn't answered, so the file's frames are read
    (``TEXT_CHECKS_CHAPTER_REASON``).
    """
    chosen = chosen_chapter(chapters, ctx.duration_ms)
    chapter_marker = own_marker(chosen, ctx)
    chapter_value = checked_value(mtype, chapter_marker)
    tol = tolerance_ms(mtype)
    text_start = mtype is MarkerType.CREDITS
    contradicting: list[tuple[list[Candidate], Marker]] = []
    for cluster in agreeing_cliques(others, mtype, ctx):
        other_marker, _ = compose_cluster(cluster, mtype, ctx, text_start=text_start)
        if abs(checked_value(mtype, other_marker) - chapter_value) > tol:
            contradicting.append((cluster, other_marker))
    if contradicting:
        clusters = [cluster for cluster, _ in contradicting]
        overruled = None
        if text_start:
            overruled = _text_over_chapter(clusters, mtype, ctx)
        elif mtype is MarkerType.INTRO:
            overruled = _audio_over_chapter(clusters, chapter_marker, others, ctx)
        if overruled is not None:
            return overruled
        names = ", ".join(source_names(contradicting[0][1].decided_by))
        reason = f"{CHAPTERS_CONTRADICTED}: {names}"
        if reads := reads_that_agree(chapter_marker, others, ctx):
            confirmed = chapter_a_read_confirms(chosen, reads, ctx)
            return replace(confirmed, reason=f"{confirmed.reason}; {reason}")
        return no_evidence(mtype, chapter_marker, Rule.CHAPTERS_CONTRADICTED, reason)
    if text_start and _text_should_check_chapter(chapter_value, others, ctx):
        return no_evidence(mtype, chapter_marker, Rule.TEXT_CHECKS_CHAPTER)
    if mtype is MarkerType.INTRO and _audio_should_check_chapter(chapter_marker, others, ctx):
        return no_evidence(mtype, chapter_marker, Rule.AUDIO_CHECKS_CHAPTER)
    if text_start and (moved := _text_moves_chapter(chosen, chapter_marker, others, ctx)) is not None:
        return moved

    marker = chapter_marker
    agreeing = [c for c in others if abs(agree_value(c, ctx.duration_ms) - chapter_value) <= tol]
    limit = ctx.intro_chapter_limit_ms
    suspect = (
        mtype is MarkerType.INTRO and limit is not None and chapter_marker.end_ms - chapter_marker.start_ms > limit
    )
    if suspect and all(c.source in SERVER_SOURCES for c in agreeing):
        return no_evidence(mtype, chapter_marker, Rule.LONG_INTRO_CHAPTER)
    if len({independence_group(c) for c in agreeing}) >= (1 if suspect else 2):
        other_edge, _ = safer_other_edge(mtype, edge_pool(mtype, [chosen, *agreeing]), ctx)
        if mtype in START_SEGMENTS:
            safer = other_edge > chapter_marker.start_ms
        else:
            safer = other_edge < chapter_marker.end_ms
        sources = {Source.CHAPTERS, *(c.source for c in agreeing)}
        if safer:
            marker = composed_marker(mtype, chapter_value, other_edge, sources, ctx)
            if not marker_is_sane(marker, ctx):
                marker = chapter_marker  # the chapter stands as it is; the agreeing sources' edge isn't taken
        elif suspect:  # an intro: the chapter keeps its own start
            marker = composed_marker(mtype, chapter_value, chapter_marker.start_ms, sources, ctx)
    confirming = {c.source for c in agreeing} - SERVER_SOURCES
    confirmed_by = tuple(s.value for s in sorted(confirming, key=source_sort_key(ctx)))
    return TypeDecision(
        mtype,
        DecisionStatus.DECIDED,
        (marker,),
        None,
        Rule.CHAPTERS.phrase,
        confirmed_by=confirmed_by,
        rule=Rule.CHAPTERS,
    )


def chapter_a_read_confirms(chapter: Candidate, reads: Sequence[Candidate], ctx: DecisionContext) -> TypeDecision:
    """The chapter as it is, credited with the reads of this file that agree with it."""
    sources = {chapter.source, *(c.source for c in reads)}
    decided_by = tuple(s.value for s in sorted(sources, key=source_sort_key(ctx)))
    marker = replace(own_marker(chapter, ctx), decided_by=decided_by)
    labels = " and ".join(dict.fromkeys(REASON_SOURCE_LABELS[c.source] for c in reads))
    reason = Rule.CHAPTERS_CONFIRMED.phrase.format(labels=labels)
    confirmed_by = tuple(source for source in decided_by if source != chapter.source.value)
    return TypeDecision(
        chapter.type,
        DecisionStatus.DECIDED,
        (marker,),
        None,
        reason,
        confirmed_by=confirmed_by,
        rule=Rule.CHAPTERS_CONFIRMED,
    )


def _text_over_chapter(clusters: list[list[Candidate]], mtype: MarkerType, ctx: DecisionContext) -> TypeDecision | None:
    """Credits decided by the agreeing clusters that contradict a credits chapter, when each holds credit text and a
    source of another group (rule 3): the file's own frames and an independent answer outvote the chapter (one season's
    run of episodes: a streaming release's "Credits" chapters 40-70 s late, credit text and SkipDB within 2 s of the
    frame-checked start). Every cluster spans two groups (:func:`agreeing_cliques`), so one with credit text holds
    another group's answer too. A server's own marker counts: Plex and Emby markers are never read back from an item
    this app published to, so it is the server's own reading of the frames (production server, 2026-12-06: 195 files
    left without credits, the chapter starting on the closing scene in 4 of 5 frame-checked). The start is credit
    text's; the rest is composed as rule 4 composes.

    Returns:
        The decision, or None when a cluster lacks credit text or the clusters disagree with each other: the chapter
        is then judged as before (``decide_from_chapters``).
    """
    if not all(any(c.source is Source.CREDITS_TEXT for c in cluster) for cluster in clusters):
        return None
    decision = decide_from_cliques(mtype, clusters, ctx, text_start=True)
    if not _agreed(decision):
        return None
    reason = TEXT_OVER_CHAPTER_REASON + ", ".join(decided_marker(decision).decided_by)
    return replace(decision, reason=reason, rule=Rule.TEXT_OVER_CHAPTER, notes=frozenset())


def _agreed(decision: TypeDecision) -> bool:
    """Whether :func:`decide_from_cliques` decided from the agreement itself, not from one file read's own edges
    (its fallback when the composed marker fails sanity): one source never overrules a chapter (rule 3)."""
    return decision.status is DecisionStatus.DECIDED and len(decided_marker(decision).decided_by) > 1


def chapter_hint(chapter_start_ms: int, *, moves: bool, to_ms: int | None = None) -> str:
    """The label a credit text answer read against a credits chapter carries (``Candidate.origin``): which chapter it
    read the frames against, and whether they show that chapter off the roll the answer starts
    (``credits.roll_rule.chapter_moves_to``), so the rules move only the chapter it was read for
    (:func:`_text_moves_chapter`).

    Args:
        chapter_start_ms: The chapter's start.
        moves: The frames show the chapter off the roll.
        to_ms: Where the frames put the moved chapter's start when that isn't the answer's own start (a chapter on the
            story before the first text of a roll the roll rule reads later, version 7); None for the answer's start.

    Returns:
        The label.
    """
    verdict = "the frames move" if moves else "the frames keep"
    target = f" to {to_ms} ms" if moves and to_ms is not None else ""
    return f"{verdict} the credits chapter at {chapter_start_ms} ms{target}"


class ChapterHint(NamedTuple):
    """What a credit text answer read against a credits chapter found (:func:`chapter_hint`)."""

    chapter_start_ms: int
    moves: bool
    to_ms: int | None


def read_chapter_hint(label: str) -> ChapterHint | None:
    """:func:`chapter_hint`'s label read back.

    Args:
        label: A credit text answer's label (``Candidate.origin``, stored as the evidence row's ``label``).

    Returns:
        The hint (``to_ms`` None: the answer's own start), or None when the label isn't one.
    """
    match = _CHAPTER_HINT_RE.match(label or "")
    if match is None:
        return None
    verdict, chapter_start_ms, to_ms = match.groups()
    return ChapterHint(int(chapter_start_ms), verdict == "move", None if to_ms is None else int(to_ms))


def chapter_over_story(chapter_start_ms: int, duration_ms: int) -> Candidate:
    """Credit text's answer that a credits chapter sits on story, with no credits to skip after it: the frames move it
    to the file's end. It starts there too, so no rule reads it as credits; :func:`story_chapter_ms` reads it back.

    Args:
        chapter_start_ms: The chapter's start.
        duration_ms: The file's duration.

    Returns:
        The answer.
    """
    label = chapter_hint(chapter_start_ms, moves=True, to_ms=duration_ms)
    return Candidate(MarkerType.CREDITS, duration_ms, duration_ms, Source.CREDITS_TEXT, origin=label)


def story_chapter_ms(start_ms: int | None, label: str) -> int | None:
    """The chapter a :func:`chapter_over_story` answer is about.

    Args:
        start_ms: The credit text answer's start.
        label: Its label (``Candidate.origin``, stored as the evidence row's ``label``).

    Returns:
        The chapter's start, or None for any other answer: only this one names its own start as where the chapter goes
        (:func:`chapter_hint` leaves that out for a found start).
    """
    hint = read_chapter_hint(label)
    return hint.chapter_start_ms if hint is not None and hint.to_ms is not None and hint.to_ms == start_ms else None


def credits_chapter_start_ms(
    candidates: Iterable[Candidate],
    *,
    duration_ms: int,
    is_movie: bool,
    credits_window_ms: int = 0,
    movie_credits_max_from_end_ms: int = MOVIE_CREDITS_MAX_FROM_END_MS,
) -> int | None:
    """The start of the credits chapter the rules decide from (rule 3: the last sane credits chapter, on a tied start
    the one with the earlier end), which the credit text detector reads the file against.

    Args:
        candidates: The file's evidence.
        duration_ms: The file's duration.
        is_movie: The file is a movie.
        credits_window_ms: The credits window the user chose for the file's kind, 0 for Automatic.
        movie_credits_max_from_end_ms: How far before the end a movie's credits may start.

    Returns:
        The chapter's start, or None when the file has no sane credits chapter.
    """
    ctx = DecisionContext(
        duration_ms,
        is_movie,
        frozenset({MarkerType.CREDITS}),
        (),
        movie_credits_max_from_end_ms=movie_credits_max_from_end_ms,
        credits_window_ms=credits_window_ms,
    )
    chapters = [
        c
        for c in candidates
        if c.source is Source.CHAPTERS and c.type is MarkerType.CREDITS and sanity_problem(c, ctx) is None
    ]
    if not chapters:
        return None
    return chosen_chapter(chapters, duration_ms).start_ms


def _text_moves_chapter(
    chosen: Candidate, chapter: Marker, others: list[Candidate], ctx: DecisionContext
) -> TypeDecision | None:
    """Credits whose start credit text moved off the chapter (rule 3): the detector read the frames against
    this chapter and found it off the roll its answer starts (:func:`chapter_hint` with ``moves``,
    ``credits.roll_rule.chapter_moves_to``: inside the roll, or on the last shot before it). The chapter gives the
    window and its end; credit text the start -- the hint's own start when it names one (the first text after a chapter
    on the story, version 7), else the answer's (a release's "Credits" chapter was more than 5 s off the first card on
    10 of 41 frame-checked files, 3 of them on the story). Nothing else may agree with the chapter's start: a source
    that does keeps it, as one source never overrides a chapter another confirms.

    Returns:
        The decision, or None when there is no such answer, another source agrees with the chapter, or the moved marker
        fails sanity.
    """
    tol = tolerance_ms(MarkerType.CREDITS)
    text = [
        (c, hint)
        for c in others
        if c.source is Source.CREDITS_TEXT
        and (hint := read_chapter_hint(c.origin)) is not None
        and hint.moves
        and hint.chapter_start_ms == chosen.start_ms
    ]
    if len(text) != 1:
        return None
    answer, hint = text[0]
    start_ms = answer.start_ms if hint.to_ms is None else hint.to_ms
    if abs(start_ms - chapter.start_ms) <= tol:
        return None
    if any(c.source is not Source.CREDITS_TEXT and abs(c.start_ms - chapter.start_ms) <= tol for c in others):
        return None
    end = min(chapter.end_ms, resolve_end_ms(answer, ctx.duration_ms))
    marker = composed_marker(MarkerType.CREDITS, start_ms, end, {Source.CHAPTERS, Source.CREDITS_TEXT}, ctx)
    if not marker_is_sane(marker, ctx):
        return None
    return TypeDecision(
        MarkerType.CREDITS,
        DecisionStatus.DECIDED,
        (marker,),
        None,
        TEXT_MOVES_CHAPTER_REASON,
        rule=Rule.TEXT_MOVES_CHAPTER,
    )


def _audio_over_chapter(
    clusters: list[list[Candidate]], chapter: Marker, others: list[Candidate], ctx: DecisionContext
) -> TypeDecision | None:
    """An intro decided by the agreeing clusters that contradict an intro chapter, when each holds this season's audio
    answer and a source of another group that isn't a server's marker (rule 3). Season audio is the sound this file
    shares with the season's other episodes, so with an independent answer it outvotes a release's label: the chapter
    may run on into the episode, stop partway through the titles (before the title card, or at a chorus) or lie off them
    altogether (a release's chapters 60-100 s late, over the story). Composed as rule 4 composes. Without season audio
    the online answers don't decide: they can agree on an end that runs into the episode. Every cluster holds a source
    that is neither a server's marker nor season audio (:func:`agreeing_cliques`), so one with season audio has the
    independent answer too.

    Returns:
        The decision, or None when a cluster lacks season audio, the clusters disagree with each other, or season audio
        agrees with the chapter too and the chapter ends first: the chapter is then judged as before
        (``decide_from_chapters``).
    """
    if not all(any(c.source is Source.SEASON_AUDIO for c in cluster) for cluster in clusters):
        return None
    decision = decide_from_cliques(MarkerType.INTRO, clusters, ctx)
    if not _agreed(decision):
        return None
    if decided_marker(decision).end_ms > chapter.end_ms and reads_that_agree(chapter, others, ctx):
        return None
    reason = AUDIO_OVER_CHAPTER_REASON + ", ".join(decided_marker(decision).decided_by)
    notes = frozenset({Note.AUDIO_OVER_CHAPTER})
    return replace(decision, reason=reason, rule=Rule.AUDIO_OVER_CHAPTER, notes=notes)


def _may_still_answer(source: Source, ctx: DecisionContext) -> bool:
    """Whether a rule can wait for this source's answer: it is turned on and hasn't read the file yet."""
    return source.value in ctx.source_order and source not in ctx.answered_sources


def _audio_should_check_chapter(chapter: Marker, others: list[Candidate], ctx: DecisionContext) -> bool:
    """Whether an intro chapter waits for season audio (rule 3): an online answer (IntroDB, TheIntroDB, SkipDB or an
    importer plugin's copy of one) ends inside the chapter, more than the tolerance before its end, nothing else agrees
    with the chapter's end, and season audio is among the sources and hasn't answered. Only an end inside the chapter
    asks: the chapter may then skip into the episode. Any other lone answer leaves the chapter deciding without the
    season being read for it: one source still never overrides a chapter. Season audio agreeing with the online answer
    does, wherever they end (:func:`_audio_over_chapter`)."""
    if not _may_still_answer(Source.SEASON_AUDIO, ctx):
        return False
    if any(c.source in SEASON_AUDIO_SOURCES for c in others):
        return False
    tol = tolerance_ms(MarkerType.INTRO)
    ends = [(c, resolve_end_ms(c, ctx.duration_ms)) for c in others]
    if any(abs(end - chapter.end_ms) <= tol for _c, end in ends):
        return False
    return any(is_online(c) and chapter.start_ms < end < chapter.end_ms - tol for c, end in ends)


def is_online(candidate: Candidate) -> bool:
    """An answer of IntroDB, TheIntroDB or SkipDB, or an importer plugin's copy of one."""
    return candidate.source in ONLINE_SOURCES or candidate.source is Source.SERVER_MARKERS_IMPORTED


def _text_should_check_chapter(chapter_value: int, others: list[Candidate], ctx: DecisionContext) -> bool:
    """Whether a credits chapter waits for credit text (rule 3): a SkipDB answer (or an importer plugin's copy of one)
    starts more than the tolerance from it, nothing else agrees with it, credit text is among the sources and hasn't
    answered. SkipDB matches this file's duration, so its disagreement is worth reading the frames for; one source
    still never overrides a chapter. A server's marker made for an earlier file never reaches here (it confirms
    nothing, :func:`decide`)."""
    if not _may_still_answer(Source.CREDITS_TEXT, ctx) or any(c.source is Source.CREDITS_TEXT for c in others):
        return False
    tol = tolerance_ms(MarkerType.CREDITS)
    if any(abs(c.start_ms - chapter_value) <= tol for c in others):
        return False
    return any(independence_group(c) == Source.SKIPDB.value for c in others)


def story_chapters(of_type: list[Candidate]) -> set[int | None]:
    """The starts of the credits chapters credit text read as story (:func:`chapter_over_story`)."""
    return {story_chapter_ms(c.start_ms, c.origin) for c in of_type if c.source is Source.CREDITS_TEXT} - {None}


def without_story_chapters(of_type: list[Candidate], sane: list[Candidate]) -> list[Candidate]:
    """``sane`` without the chapters of :func:`story_chapters`."""
    on_story = story_chapters(of_type)
    return [c for c in sane if c.source is not Source.CHAPTERS or c.start_ms not in on_story]
