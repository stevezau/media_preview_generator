"""What changes a result after the first decision: a contradiction settled, a later start, credits sections."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from ..marker_types import (
    MIN_SEGMENT_MS,
    SERVER_SOURCES,
    Candidate,
    Marker,
    MarkerType,
    Source,
    resolve_end_ms,
    spans_problem,
)
from .decide_agreement import (
    MIN_SHARED_INTRO_MS,
    READS_THE_FILE,
    TEXT_OVER_ONLINE_MS,
    agree,
    agreeing_cliques,
    compose_cluster,
    composed_marker,
    names_of,
    own_marker,
    reads_that_agree,
    sort_key,
    tolerance_ms,
)
from .decide_chapters import (
    chapter_a_read_confirms,
    decide_from_chapters,
    read_chapter_hint,
)
from .decide_model import (
    REASON_SOURCE_LABELS,
    START_SEGMENTS,
    DecisionContext,
    DecisionStatus,
    TypeDecision,
    chosen_chapter,
    decided_marker,
    marker_is_sane,
)
from .decide_sources import undone_if_contradicted
from .decision_rules import Note, Rule

if TYPE_CHECKING:
    from .store_rows import DecisionRow

# The detector that reads the file for a type agreeing sources can leave contradicted (:func:`settle_a_contradiction`).
_DETECTOR_OF = {MarkerType.INTRO: Source.SEASON_AUDIO, MarkerType.CREDITS: Source.CREDITS_TEXT}
# The credits answer is the reader's sections (:func:`credit_sections`). It replaces the start rules' reason, so it
# carries none of their notes.
SECTIONS_REASON = Rule.CREDIT_SECTIONS.phrase
SECTIONS_WORDS_SHOWN = 3
LATER_SECTIONS_REASON = Note.LATER_SECTIONS.phrase
# Credits whose agreeing sources and chapter start apart (:func:`_part_the_sides_share`).
LATEST_START_REASON = Rule.LATEST_START.phrase
# Two chapters of a type this close are one opening or roll cut in two (:func:`_from_another_chapter`).
TOUCHING_CHAPTERS_MS = 1_000


def settle_a_contradiction(
    decision: TypeDecision, sane: list[Candidate], sections: Sequence[Candidate], ctx: DecisionContext
) -> TypeDecision | None:
    """A decision for a type the usual rules left undecided because agreeing sources contradict its chapter or each
    other. In order: the chapter, where a read of this file agrees with it; the answers the detector that read this
    file agrees with; another chapter a second source agrees with; else what the sides have in common.

    Args:
        decision: The type's decision by the usual rules.
        sane: The candidates those rules weighed.
        sections: Every credits section credit text read (``sane`` holds one of them).
        ctx: The file's context.

    Returns:
        The decision, or None: nothing contradicted the type, or nothing settles it.
    """
    if decision.status is not DecisionStatus.NO_EVIDENCE:
        return None
    if decision.rule not in (Rule.CHAPTERS_CONTRADICTED, Rule.SOURCES_CONFLICT, Rule.RESULT_CONTRADICTED):
        return None
    chapters = [c for c in sane if c.source is Source.CHAPTERS]
    chosen = chosen_chapter(chapters, ctx.duration_ms) if chapters else None
    if chosen is not None and (reads := reads_that_agree(own_marker(chosen, ctx), [*sections, *sane], ctx)):
        confirmed = chapter_a_read_confirms(chosen, reads, ctx)
        reason = f"{confirmed.reason}; {decision.reason}"
        return replace(confirmed, reason=reason, notes=confirmed.notes | decision.notes)
    settled = _from_the_files_own_read(decision, sane, ctx)
    if settled is None and chosen is not None:
        settled = _from_another_chapter(chosen, chapters, sane, ctx)
    return settled or _part_the_sides_share(decision.type, sane, chosen, ctx)


def _from_the_files_own_read(
    undecided: TypeDecision, sane: list[Candidate], ctx: DecisionContext
) -> TypeDecision | None:
    """The decision of the agreeing answers that hold the detector that reads this file (season audio for an intro,
    credit text for credits). None without any.

    Online answers that agree only with each other don't outvote them: two databases can hold the same shorter cut of
    the titles (Silo S02: TheIntroDB and SkipDB 15 s before the end IntroDB and season audio have), or start on the
    scene before the roll. Several such groups hold the same reading, so credits start where credit text does.
    """
    mtype = undecided.type
    if mtype not in _DETECTOR_OF:
        return None
    detector = _DETECTOR_OF[mtype]
    others = [c for c in sane if c.source is not Source.CHAPTERS]
    read = {
        id(c): c
        for clique in agreeing_cliques(others, mtype, ctx)
        if any(c.source is detector for c in clique)
        for c in clique
    }
    if not read:
        return None
    marker, _ = compose_cluster(list(read.values()), mtype, ctx, text_start=mtype is MarkerType.CREDITS)
    if not marker_is_sane(marker, ctx):
        return None
    names = ", ".join(marker.decided_by)
    notes = undecided.notes
    if len(others) < len(sane):
        rule = Rule.AUDIO_OVER_CHAPTER if mtype is MarkerType.INTRO else Rule.TEXT_OVER_CHAPTER
        reason = rule.phrase + names
        notes = frozenset({Note.AUDIO_OVER_CHAPTER}) if rule is Rule.AUDIO_OVER_CHAPTER else frozenset()
    else:
        rule = Rule.SOURCES_AGREE
        side = f"the side {REASON_SOURCE_LABELS[detector]} agrees with is used"
        reason = f"{rule.phrase}{names}; {undecided.reason}, {side}"
    return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, reason, rule=rule, notes=notes)


def _from_another_chapter(
    chosen: Candidate, chapters: list[Candidate], sane: list[Candidate], ctx: DecisionContext
) -> TypeDecision | None:
    """The decision from another chapter of the type that a second source agrees with, where agreeing sources contradict
    the first intro or last credits chapter: a release can label the logo before the titles "Intro" too, or the scene
    after the roll "Credits".

    A release can also cut one opening or roll into chapters that touch. The next one (before an intro, after credits)
    is joined on when a source agreeing with the chapter runs through it too, unless agreeing sources have already
    shortened the chapter on that side.

    Args:
        chosen: The chapter the rules decided from.
        chapters: Every chapter of the type.
        sane: The type's candidates that passed the sanity checks.
        ctx: The file's context.

    Returns:
        The decision, or None when no other chapter has such a source, or agreeing sources contradict it as well.
    """
    mtype, d = chosen.type, ctx.duration_ms
    others = [c for c in sane if c.source is not Source.CHAPTERS]
    confirmed = [c for c in chapters if c is not chosen and any(agree(c, o, d) for o in others)]
    if not confirmed:
        return None
    chapter = chosen_chapter(confirmed, d)
    decision = decide_from_chapters(mtype, [chapter], others, ctx)
    decision = undone_if_contradicted(decision, sane, [c for c in sane if c is not chapter], ctx)
    if decision.status is not DecisionStatus.DECIDED:
        return None
    marker = decided_marker(decision)
    agreeing = [o for o in others if agree(chapter, o, d)]
    # Of several chapters that touch it, the one that adds least.
    for c in sorted(chapters, key=lambda c: -c.start_ms if mtype in START_SEGMENTS else resolve_end_ms(c, d)):
        joined = marker
        if mtype in START_SEGMENTS and abs(resolve_end_ms(c, d) - marker.start_ms) <= TOUCHING_CHAPTERS_MS:
            if any(o.start_ms <= c.start_ms + tolerance_ms(mtype) for o in agreeing):
                joined = replace(marker, start_ms=c.start_ms)
        elif mtype not in START_SEGMENTS and abs(c.start_ms - marker.end_ms) <= TOUCHING_CHAPTERS_MS:
            if any(resolve_end_ms(o, d) >= resolve_end_ms(c, d) - tolerance_ms(mtype) for o in agreeing):
                joined = replace(marker, end_ms=resolve_end_ms(c, d))
        if joined != marker and marker_is_sane(joined, ctx):
            return replace(decision, markers=(joined,))
    return decision


def _part_the_sides_share(
    mtype: MarkerType, sane: list[Candidate], chapter: Candidate | None, ctx: DecisionContext
) -> TypeDecision | None:
    """An intro or credits whose agreeing sources contradict the file's chapter, or each other, with no read of the file
    to settle it: what the chapter and every answer of an agreeing pair have in common.

    An intro is the part they share, at least ``MIN_SHARED_INTRO_MS`` long. Credits start at the latest start:
    an early one is on the last scene, a late one is somewhere in the roll. They end at the earliest end after it.
    A lone answer of the detector that reads this file counts too, while enough is left with it (Dark Matter S02E08: the
    chapter and the online answers run on past the titles, season audio stops with them).
    Nothing is decided where a server has its own marker: with nothing written, that marker stays as it is.

    Args:
        mtype: The marker type.
        sane: Its candidates that passed the sanity checks.
        chapter: The chapter the rules decide from, None without one.
        ctx: The file's context.

    Returns:
        The decision, or None.
    """
    if mtype not in _DETECTOR_OF:
        return None
    if any(c.source is Source.SERVER_MARKERS for c in sane):
        return None
    others = [c for c in sane if c.source is not Source.CHAPTERS]
    sides = {id(c): c for clique in agreeing_cliques(others, mtype, ctx) for c in clique}
    if not sides:
        return None
    if chapter is not None:
        sides[id(chapter)] = chapter
    with_read = sides | {id(c): c for c in others if c.source is _DETECTOR_OF[mtype]}
    for answers in (list(with_read.values()), list(sides.values())):
        start = max(c.start_ms for c in answers)
        ends = [resolve_end_ms(c, ctx.duration_ms) for c in answers]
        if mtype is MarkerType.CREDITS:
            ends = [end for end in ends if end - start >= MIN_SEGMENT_MS]
        if not ends or (mtype is MarkerType.INTRO and min(ends) - start < MIN_SHARED_INTRO_MS):
            continue
        checked, other = (min(ends), start) if mtype is MarkerType.INTRO else (start, min(ends))
        marker = composed_marker(mtype, checked, other, {c.source for c in answers}, ctx)
        if marker_is_sane(marker, ctx):
            intro = mtype is MarkerType.INTRO
            rule, note = (Rule.SHARED_PART, Note.SHARED_PART) if intro else (Rule.LATEST_START, Note.LATEST_START)
            reason = f"{rule.phrase}: {names_of(marker)}"
            return TypeDecision(
                mtype, DecisionStatus.DECIDED, (marker,), None, reason, rule=rule, notes=frozenset({note})
            )
    return None


def shorten_to_server_markers(decision: TypeDecision, sane: list[Candidate], ctx: DecisionContext) -> TypeDecision:
    """Move a decided credits/preview start later to the servers' own detection when it gives a shorter skip (rule 7).

    Intros and recaps are never moved: on a scale run every checked intro end was already right, and Plex's own intro
    ended partway through the opening. Only ``server_markers`` count: an importer plugin's copy isn't checked against
    this file's cut. When any server's own marker covers the decided start or starts within the tolerance of it, that
    server says the credits are already running there, so nothing moves. Otherwise each server offers its first start
    more than the tolerance after the decided start and more than the tolerance before the decided end -- so a server
    that splits its credits into pieces can't pull the start to its last piece -- and the latest offer wins. An
    episode's credits only online databases timed move from ``TEXT_OVER_ONLINE_MS`` on: their users' release often runs
    a few seconds off this file, where the server read this one (of 28 shows 5 to 10 s apart, the online start cut into
    the last scene in 15 and the server's in 1; of 9 movies, in 1). Our own markers and another cut's never reach here:
    the pipeline doesn't store them as evidence. Runs after the contradiction guard and the overlap checks have
    judged the unshortened markers, so it can only shorten a decided marker and never decide an undecided type.

    Args:
        decision: A decided, unlocked type.
        sane: The type's candidates as the rules read them (:func:`on_file_clock`).
        ctx: The file's context.

    Returns:
        The decision unchanged (also when the shortened marker would fail sanity), or the shortened marker with
        ``server_markers`` added to decided_by.
    """
    marker = decided_marker(decision)
    mtype = decision.type
    if mtype in START_SEGMENTS:
        return decision
    tol = tolerance_ms(mtype)
    read_here = {source.value for source in READS_THE_FILE}.intersection(marker.decided_by)
    if mtype is MarkerType.CREDITS and not ctx.is_movie and not read_here:
        tol = TEXT_OVER_ONLINE_MS
    own = [c for c in sane if c.source is Source.SERVER_MARKERS]
    if any(
        c.start_ms <= marker.start_ms <= resolve_end_ms(c, ctx.duration_ms) or abs(c.start_ms - marker.start_ms) <= tol
        for c in own
    ):
        return decision
    # A start never moves past one the reader proved with words: that would skip a credits section's first card.
    text_starts = [c.start_ms for c in credit_text_sections(sane, ctx) if c.start_ms > marker.start_ms]
    # A server within the usual tolerance still says where the credits are: another one's far later start can't outrank
    # it.
    agreeing = [c for c in own if abs(c.start_ms - marker.start_ms) <= tolerance_ms(mtype)]
    first_start: dict[str, int] = {}
    for c in agreeing or own:
        if marker.start_ms + tol < c.start_ms < marker.end_ms - tol and not any(t < c.start_ms for t in text_starts):
            first_start[c.origin] = min(c.start_ms, first_start.get(c.origin, c.start_ms))
    if not first_start:
        return decision
    start = max(first_start.values())
    sources = {Source(s) for s in marker.decided_by} | {Source.SERVER_MARKERS}
    shortened = composed_marker(mtype, start, marker.end_ms, sources, ctx)
    servers = sorted(origin for origin, value in first_start.items() if value == start and origin)
    note = Note.SHORTENED.phrase + (f" ({', '.join(servers)})" if servers else "")
    if not marker_is_sane(shortened, ctx):
        return decision
    return replace(
        decision,
        markers=(shortened,),
        reason=f"{decision.reason}; {note}",
        notes=decision.notes | {Note.SHORTENED},
        shortening_servers=tuple(servers),
    )


def _words_of(candidate: Candidate) -> list[str]:
    """The credit words a reader's candidate carries as its origin; none for an answer without words (a chapter hint,
    or one that names nothing)."""
    if read_chapter_hint(candidate.origin) is not None:
        return []
    return [w for w in candidate.origin.split(", ") if w]


def credit_text_sections(sane: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """The reader's credits sections in time order, each with a real span.

    When the reader flagged a roll among several candidates, every one is a section (a roll that names no words, or
    carries the chapter label, is still one). Without the flag (a lone candidate, or an answer stored before it) only
    candidates credit words proved are sections; the rest are starts like any other. Answers that overlap one another
    are not a reading to trust, so none is a section.
    """
    found = [c for c in sane if c.type is MarkerType.CREDITS and c.source is Source.CREDITS_TEXT]
    if not (len(found) > 1 and any(c.credit_roll for c in found)):
        found = [c for c in found if _words_of(c)]
    sections = sorted((c for c in found if resolve_end_ms(c, ctx.duration_ms) > c.start_ms), key=lambda c: c.start_ms)
    if any(nxt.start_ms < resolve_end_ms(c, ctx.duration_ms) for c, nxt in zip(sections, sections[1:], strict=False)):
        return []
    return sections


def _roll_of(sections: list[Candidate]) -> Candidate:
    """The section holding the credit roll: the flagged one, or the last when a stored answer carries no flag."""
    return next((c for c in sections if c.credit_roll), sections[-1])


def for_the_start_rules(sane: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """The credits candidates the start rules weigh, once the reader has read the file.

    The start rules look for one start, so each source supplies one: the reader its roll (the section it flags; the
    earlier sections only matter to :func:`credit_sections` and :func:`settle_a_contradiction`) and each server its
    first credits marker (a server's last section agreeing with an online start is no evidence of where the credits
    begin when the server has earlier sections). A server's later section that agrees with the reader's roll stays: the
    reader read credit words there, so the two agree on the roll. Without a reader answer nothing is dropped.
    """
    sections = credit_text_sections(sane, ctx)
    if not sections:
        return sane
    roll = _roll_of(sections)
    section_ids = {id(c) for c in sections}
    first_of_server: dict[tuple[Source, str], int] = {}
    for c in sane:
        if c.source in SERVER_SOURCES:
            key = (c.source, c.origin)
            first_of_server[key] = min(c.start_ms, first_of_server.get(key, c.start_ms))
    return [
        c
        for c in sane
        if (id(c) not in section_ids or c is roll)
        and (
            c.source not in SERVER_SOURCES
            or c.start_ms == first_of_server[(c.source, c.origin)]
            or agree(c, roll, ctx.duration_ms)
        )
    ]


def _section_words(sections: list[Candidate]) -> list[str]:
    """The words that proved the sections, for the reason."""
    words: list[str] = []
    for c in sections:
        words.extend(w for w in _words_of(c) if w not in words)
    return words[:SECTIONS_WORDS_SHOWN]


def credit_sections(decision: TypeDecision, sane: list[Candidate], ctx: DecisionContext) -> TypeDecision:
    """The credits answer from the reader's sections and the start the other rules decided.

    Each section the reader found is a span. The decided span (one span from the start rules) joins the section it
    starts in, or the first section when it starts before it and runs into it:

    - it keeps its start, unless the reader's section starts more than the credits tolerance earlier: the reader is
      the only source that read this file's words, so it moves the start earlier within that one section;
    - it ends where the reader's section ends, or at its own end if that is sooner (rule 7, composed ends);
    - a decided start in the lit frames between two sections (a scene the reader saw) is dropped, the sections stand;
    - a decided span after the last section, or ending before the first, the reader can't place: it stays as its own.

    One section changes nothing: a single reader answer is a start like any other, and the rules for chapters and
    agreeing sources already weigh it (``TEXT_OVER_CHAPTER_REASON``, rule 4). So the decision is returned as it is for
    fewer than two sections, a type that isn't decided, a locked answer, an answer whose spans fail
    :func:`spans_problem`, and credits at the latest start of sources that disagree (:func:`_part_the_sides_share`):
    what lies before it may be a scene with credits over it.

    Args:
        decision: A type's decision after the start rules and rule 7.
        sane: The type's candidates as the rules read them (:func:`on_file_clock`), the reader's sections among them.
        ctx: The file's context.

    Returns:
        The decision with every span, or the decision unchanged.
    """
    if decision.type is not MarkerType.CREDITS or decision.status is not DecisionStatus.DECIDED:
        return decision
    if decision.is_locked or decision.rule is Rule.LATEST_START:
        return decision
    sections = credit_text_sections(sane, ctx)
    if len(sections) < 2:
        return decision
    ends = [resolve_end_ms(c, ctx.duration_ms) for c in sections]

    decided = decided_marker(decision)
    spans = _sections_with_decided(decided, sections, ends)
    if len(spans) == 1 and (spans[0].start_ms, spans[0].end_ms) == (decided.start_ms, decided.end_ms):
        return decision
    sane_spans = tuple(m for m in spans if marker_is_sane(m, ctx))
    if not sane_spans or spans_problem(MarkerType.CREDITS, sane_spans) is not None:
        return decision
    reason = SECTIONS_REASON.format(n=len(sections))
    if words := _section_words(sections):
        reason += f" ({', '.join(words)})"
    return replace(
        decision,
        markers=sane_spans,
        reason=reason,
        rule=Rule.CREDIT_SECTIONS,
        notes=frozenset(),
        shortening_servers=(),
    )


def server_sections_after(decision: TypeDecision, sane: list[Candidate], ctx: DecisionContext) -> TypeDecision:
    """The credits answer with the best-ranked server's credits sections that start after its last span.

    A server that splits the credits (Plex, Jellyfin) marks the credits that come back after a scene: the end cards
    after a post-credits scene, the rest of a roll a scene cut in two. An importer plugin's copy adds none, as it
    shortens none (:func:`shorten_to_server_markers`): it is a database's row nothing checked against this file, and
    credit text reads the words inside every server section anyway. Measured on the sections truth set, 8 of 9 such
    sections after the app's last span were credits. They are added as spans, each credited to that server; any that
    would break :func:`spans_problem` (more than the type's ``max_spans``) is left out.

    Args:
        decision: A type's decision after the sections stage.
        sane: The type's candidates as the rules read them.
        ctx: The file's context.

    Returns:
        The decision with the later spans, or unchanged (not decided credits, locked, or no later section).
    """
    if decision.type is not MarkerType.CREDITS or decision.status is not DecisionStatus.DECIDED:
        return decision
    if decision.is_locked:
        return decision
    servers = [c for c in sane if c.type is MarkerType.CREDITS and c.source is Source.SERVER_MARKERS]
    if not servers:
        return decision
    best = min(servers, key=sort_key(ctx))
    last_end = max(m.end_ms for m in decision.markers)
    later = sorted(
        (c for c in servers if (c.source, c.origin) == (best.source, best.origin)
         and c.start_ms > last_end + tolerance_ms(MarkerType.CREDITS)),
        key=lambda c: c.start_ms,
    )  # fmt: skip
    spans = list(decision.markers)
    for c in later:
        span = Marker(MarkerType.CREDITS, c.start_ms, resolve_end_ms(c, ctx.duration_ms), decided_by=(c.source.value,))
        if marker_is_sane(span, ctx) and spans_problem(MarkerType.CREDITS, (*spans, span)) is None:
            spans.append(span)
    added = len(spans) - len(decision.markers)
    if not added:
        return decision
    reason = LATER_SECTIONS_REASON.format(n=added, sections="section" if added == 1 else "sections")
    notes = decision.notes | {Note.LATER_SECTIONS}
    return replace(decision, markers=tuple(spans), reason=f"{decision.reason}; {reason}", notes=notes)


def _sections_with_decided(decided: Marker, sections: list[Candidate], ends: list[int]) -> list[Marker]:
    """Every section as a span, the decided span joined to the section it belongs to, in time order."""
    tol = tolerance_ms(MarkerType.CREDITS)
    text_source = Source.CREDITS_TEXT.value
    next_section = next((i for i, end in enumerate(ends) if decided.start_ms < end), None)
    joined: int | None = None  # the section the decided span joins; None: it stays as its own span
    in_a_scene = False
    if next_section is not None:
        if decided.start_ms >= sections[next_section].start_ms:
            joined = next_section
        elif next_section > 0:
            in_a_scene = True
        elif decided.end_ms > sections[0].start_ms:
            joined = 0
    spans = []
    for i, section in enumerate(sections):
        if i != joined:
            spans.append(Marker(MarkerType.CREDITS, section.start_ms, ends[i], (text_source,)))
            continue
        earlier = section.start_ms < decided.start_ms - tol
        start = section.start_ms if earlier else decided.start_ms
        by = tuple(dict.fromkeys((*decided.decided_by, text_source))) if earlier else decided.decided_by
        spans.append(Marker(MarkerType.CREDITS, start, min(decided.end_ms, ends[i]), by))
    if joined is None and not in_a_scene:
        spans.append(decided)
    return sorted(spans, key=lambda m: m.start_ms)


def shortened_by(decision: TypeDecision | DecisionRow) -> tuple[str, ...] | None:
    """Which servers' own markers shortened a decided credits/preview start (rule 7).

    Args:
        decision: A decision, as made or as stored.

    Returns:
        The server ids (empty when none is named), or None when the marker wasn't shortened.
    """
    return decision.shortening_servers if Note.SHORTENED in decision.notes else None
