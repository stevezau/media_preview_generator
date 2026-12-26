"""Deciding a file's markers from everything stored, including the passes over its intro."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace

from ..marker_types import SEASON_AUDIO_SOURCES, Candidate, MarkerType, Source, resolve_end_ms
from .audio.fingerprint import ChromaprintState
from .audio.matcher import QUORUM
from .audio.season_known import known_titles, pictured_titles
from .audio.season_listed import late_titles_decided, late_titles_named, listed_titles
from .audio.season_openings import (
    SeasonOpenings,
    copied_opening_unheard,
    late_listings,
    listed_opening_heard,
    listing_shifts,
    opening_plays_later,
    season_opening_ends,
)
from .credits.detector_due import file_credits_limits_ms
from .credits.frames import tail_length_s
from .credits.textdet_helper import TextDetState
from .decide import (
    HEARD_OVER_LISTED_REASON,
    answer_outcomes,
    decide,
    late_intro,
    with_late_intro,
)
from .decide_agreement import INTRO_END_TOLERANCE_MS
from .decide_chapters import is_online
from .decide_model import (
    DecisionContext,
    DecisionStatus,
    FittedCandidates,
    TypeDecision,
    episode_parts,
    fit_to_readable_end,
    heard_after_a_scene,
    is_short_opening,
)
from .decide_sources import (
    SEASON_OPENING_TOLERANCE_MS,
    listed_opening_ends_ms,
    openings,
    season_audio_overruled_chapter,
)
from .decision_rules import Rule
from .job_log import clock, display_name, titled, write_line
from .pipeline_context import PipelineContext
from .pipeline_facts import answered_at_this_version, decision_order, frame_rate_for_decision, stored_readable_end_ms
from .store_rows import FileRecord

# Sources whose answers only a local detector makes (the previous-season hint included).
_LOCAL_DETECTOR_SOURCES = SEASON_AUDIO_SOURCES | {Source.CREDITS_TEXT}


def _log_fitted(rec: FileRecord, fitted: FittedCandidates, end_ms: int, ctx: PipelineContext) -> None:
    """Say, once a file a job, what a cut-short file's end did to its candidates: a warning for a credits marker skipped
    and another for one shortened (both when one of each happened)."""
    credits_dropped = [c for c in fitted.dropped if c.type is MarkerType.CREDITS]
    credits_trimmed = [c for c in fitted.trimmed if c.type is MarkerType.CREDITS]
    texts = []
    if credits_dropped:
        start = min(c.start_ms for c in credits_dropped)
        texts.append(
            f"Credits marker skipped: it starts at {clock(start)} but the file can only be read to {clock(end_ms)}."
        )
    if credits_trimmed:
        texts.append(f"Credits marker shortened to {clock(end_ms)}: the file can only be read that far.")
    logged = ctx._fitted_logged.setdefault(rec.canonical_path, set())
    for text in texts:
        if text not in logged:
            logged.add(text)
            write_line(titled(display_name(rec.canonical_path), text), "WARNING")


def _with_a_late_intro(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    decisions: dict[MarkerType, TypeDecision],
    intro_chapter_limit: int | None,
) -> dict[MarkerType, TypeDecision]:
    """:func:`decide_from_stored`'s answers with the intro after 35% of the file, where two separate proofs give one
    (``decide.late_intro``). The sound and the show's name on screen are only where season audio answered; a job without
    it keeps an intro they already decided and takes no new one."""
    evidence, order = ctx.store.get_evidence(rec.id), decision_order(ctx.settings)
    enabled = [c for c in evidence if c.source.value in order]
    if not late_listings(rec, enabled):
        return decisions
    dctx = _file_context(ctx, rec, types, order, evidence, intro_chapter_limit)
    fitted = fit_to_readable_end(enabled, stored_readable_end_ms(rec, ctx)).candidates
    heard = named = None
    if Source.SEASON_AUDIO.value in order and answered_at_this_version(ctx, rec, Source.SEASON_AUDIO):
        unavailable = Source.SEASON_AUDIO.value in _unavailable_sources(ctx)
        named = late_titles_named(ctx, rec, fitted, only_decided=unavailable)
        heard = late_titles_decided(ctx, rec) if unavailable else listed_titles(ctx, rec, fitted, late=True)
    late = late_intro(fitted, dctx, decisions, heard, named)
    return decisions if late is None else with_late_intro(decisions, late)


def _file_context(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    order: tuple[str, ...],
    evidence: list[Candidate],
    intro_chapter_limit: int | None,
) -> DecisionContext:
    """What the decision rules take from the file and the settings, whichever of its answers they weigh."""
    # The window of the file's kind, chosen the way the detector chooses it (an episode has a season key); the credit
    # text detector bounds its reads with the same two numbers (``credits.detector_due.file_credits_limits_ms``).
    is_episode = rec.season_key is not None
    credits_window_ms, movie_cap_ms = file_credits_limits_ms(rec, ctx)
    # Only episodes can use the scan window as an exception, and only when
    # credit text independently corroborates an online start (decide.py).
    credits_scan_window_ms = (
        int(tail_length_s(is_episode=True, duration_ms=rec.duration_ms, tv_s=ctx.settings.credits_tv_s) * 1000)
        if is_episode
        else 0
    )
    return DecisionContext(
        rec.duration_ms or 0,
        rec.is_movie,
        types,
        order,
        intro_chapter_limit,
        movie_credits_max_from_end_ms=movie_cap_ms,
        credits_window_ms=credits_window_ms,
        frame_rate=frame_rate_for_decision(ctx, rec, evidence, order),
        credits_scan_window_ms=credits_scan_window_ms,
        episode_parts=episode_parts(rec.canonical_path) if is_episode else 1,
    )


def outcomes_of_answers(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    decisions: dict[MarkerType, TypeDecision],
    intro_chapter_limit: int | None,
) -> dict[MarkerType, list[dict]]:
    """What the decisions made of every stored answer, for the file page (``decide.answer_outcomes``)."""
    evidence, order = ctx.store.get_evidence(rec.id), decision_order(ctx.settings)
    return answer_outcomes(
        evidence,
        _file_context(ctx, rec, types, order, evidence, intro_chapter_limit),
        decisions,
        unavailable=frozenset(_unavailable_sources(ctx)),
        readable_end_ms=stored_readable_end_ms(rec, ctx),
    )


def _unavailable_sources(ctx: PipelineContext) -> set[str]:
    """The local detectors' sources whose stored answers this job can't produce again (:func:`_decide_by`)."""
    registered = {source.value for spec in ctx.local_detectors for source in (spec.source, *spec.stored_sources)}
    unavailable = {source.value for source in _LOCAL_DETECTOR_SOURCES} - registered
    if ctx.chromaprint is ChromaprintState.UNKNOWN:
        unavailable -= {s.value for s in SEASON_AUDIO_SOURCES}
    if ctx.credits_text is TextDetState.UNKNOWN:
        unavailable -= {Source.CREDITS_TEXT.value}
    return unavailable


def intro_settled(
    ctx: PipelineContext, rec: FileRecord, found: Iterable[Candidate], intro_chapter_limit: int | None
) -> bool:
    """Whether the file gets an intro from the other sources' stored answers and what season audio found now, so nothing
    else has to look for one."""
    evidence = [c for c in ctx.store.get_evidence(rec.id) if c.source not in SEASON_AUDIO_SOURCES]
    decided = _decide_by(ctx, rec, frozenset({MarkerType.INTRO}), [*evidence, *found], intro_chapter_limit)
    return decided[MarkerType.INTRO].status is DecisionStatus.DECIDED


@dataclass(frozen=True)
class _Inputs:
    """What the passes over a file's intro are asked about."""

    ctx: PipelineContext
    rec: FileRecord
    types: frozenset[MarkerType]
    intro_chapter_limit: int | None
    # The stored answers without a late name card, which says nothing about the first 35% of the file.
    evidence: list[Candidate]
    # ``evidence`` without the titles only the show's name tells.
    others: list[Candidate]
    # ``_ends_heard_first``, asked only when the two differ.
    heard_to: tuple[int, ...] | None


def _inputs(
    ctx: PipelineContext, rec: FileRecord, types: frozenset[MarkerType], intro_chapter_limit: int | None
) -> _Inputs:
    stored = ctx.store.get_evidence(rec.id)
    late_card = late_titles_named(ctx, rec, stored)
    evidence = [c for c in stored if c is not late_card]
    others = [c for c in evidence if not _told_by_the_name(c, rec)]
    heard_to = _ends_heard_first(ctx, rec, evidence) if len(others) < len(evidence) else None
    return _Inputs(ctx, rec, types, intro_chapter_limit, evidence, others, heard_to)


def _if_it_answers_the_intro(decisions: dict[MarkerType, TypeDecision]) -> dict[MarkerType, TypeDecision] | None:
    """``decisions``, unless they leave the intro without evidence: one that is off or locked is answered."""
    return None if decisions[MarkerType.INTRO].status is DecisionStatus.NO_EVIDENCE else decisions


def _held_back(asked: _Inputs) -> dict[MarkerType, TypeDecision] | None:
    """Answers when titles only the show's name tells are stored and the intro is answered without them, a listed
    opening heard to end short of them."""
    if len(asked.others) == len(asked.evidence):
        return None
    decisions = _decide_by(
        asked.ctx, asked.rec, asked.types, asked.others, asked.intro_chapter_limit, heard_to_ms=asked.heard_to
    )
    return _if_it_answers_the_intro(decisions)


def _all_answers(asked: _Inputs) -> dict[MarkerType, TypeDecision] | None:
    """Answers when all stored answers give the intro, or no intro is asked for."""
    decisions = _decide_by(asked.ctx, asked.rec, asked.types, asked.evidence, asked.intro_chapter_limit)
    return decisions if MarkerType.INTRO not in asked.types else _if_it_answers_the_intro(decisions)


def _held_back_any_end(asked: _Inputs) -> dict[MarkerType, TypeDecision] | None:
    """Answers when the titles only the show's name tells stay out and a listed opening may end anywhere. Only where
    :func:`_held_back` held one to an end (``heard_to`` may be empty), else it already asked this."""
    if asked.heard_to is None:
        return None
    decisions = _decide_by(asked.ctx, asked.rec, asked.types, asked.others, asked.intro_chapter_limit)
    return _if_it_answers_the_intro(decisions)


def _contradicted_settled(asked: _Inputs) -> dict[MarkerType, TypeDecision]:
    """Always answers: all stored answers, with an intro that agreeing sources leave contradicted settled."""
    return _decide_by(asked.ctx, asked.rec, asked.types, asked.evidence, asked.intro_chapter_limit, settle_intro=True)


def _told_by_the_name(found: Candidate, rec: FileRecord) -> bool:
    """Whether these are titles only the show's name on screen tells: season audio's that show it, but for those half of
    the season plays, which its sound tells too. A short opening needs the name however many play it."""
    if found.source is not Source.SEASON_AUDIO or not found.shows_name:
        return False
    return found.confidence < QUORUM or is_short_opening(found, rec.duration_ms or 0)


def _ends_heard_first(ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate]) -> tuple[int, ...] | None:
    """Where the opening IntroDB or TheIntroDB lists has to stop in the season's other episodes
    (``listed_opening_heard``) to come before titles that count for the show's name on screen: where one of them ends
    it (Curb Your Enthusiasm: the music runs on into the scene). Heard to end elsewhere, it stops short of the titles:
    Black Mirror's end with the episode's own card, and few of Futurama's episodes share all of theirs. None when no
    such titles open the file."""
    enabled = set(decision_order(ctx.settings))
    found = [c for c in evidence if c.source.value in enabled]
    if not any(c.source is Source.SEASON_AUDIO and c.shows_name for c in openings(found, rec.duration_ms or 0)):
        return None
    return listed_opening_ends_ms([c for c in found if c.source is not Source.SEASON_AUDIO], rec.duration_ms or 0)


def _decide_over_other_listings(asked: _Inputs) -> dict[MarkerType, TypeDecision] | None:
    """Answers when season audio heard the titles elsewhere than listed online, and the intro is decided without
    those listings.

    People also list the recap or a scene, and no two sources agree on one here. The titles show the show's name; or
    neither they nor what is listed do, or a server has the same titles, and enough other episodes play them after a
    scene; or a server has the same titles and only one database answers, with times that overlap them (one timed on
    another release can miss by a few seconds). None for a short opening (a promo names the show too), where an answer
    that isn't online contradicts them, or with an intro chapter: one that doesn't decide is contradicted by listings
    that agree."""
    order = decision_order(asked.ctx.settings)
    enabled = [c for c in asked.evidence if c.source.value in order]
    duration_ms = asked.rec.duration_ms or 0
    online = [c for c in enabled if c.type is MarkerType.INTRO and is_online(c)]
    if not online:
        return None  # nothing to leave out: the answers here already left the intro undecided
    on_a_server = _heard_where_a_server_has_it(enabled, duration_ms)
    alone = _one_database(online)
    if any(c.type is MarkerType.INTRO and c.source is Source.CHAPTERS for c in enabled) or not any(
        c.source is Source.SEASON_AUDIO
        and not is_short_opening(c, duration_ms)
        and (
            c.shows_name
            or heard_after_a_scene(c, online, duration_ms, on_a_server=c in on_a_server)
            or (alone and c in on_a_server and all(_overlap(c, o, duration_ms) for o in online))
        )
        for c in enabled
    ):
        return None
    heard = [c for c in enabled if c.type is not MarkerType.INTRO or not is_online(c)]
    decisions = _decide_by(asked.ctx, asked.rec, asked.types, heard, asked.intro_chapter_limit)
    intro = decisions[MarkerType.INTRO]
    if intro.status is not DecisionStatus.DECIDED:
        return None
    reason = f"{HEARD_OVER_LISTED_REASON}; {intro.reason}"
    return {**decisions, MarkerType.INTRO: replace(intro, reason=reason, rule=Rule.HEARD_OVER_LISTED)}


def _one_database(listings: list[Candidate]) -> bool:
    """Whether one database alone gave these listings; an importer plugin's copy is one answer with it."""
    return len({c.copied_from if c.source is Source.SERVER_MARKERS_IMPORTED else c.source.value for c in listings}) == 1


def _overlap(first: Candidate, second: Candidate, duration_ms: int) -> bool:
    return first.start_ms < resolve_end_ms(second, duration_ms) and second.start_ms < resolve_end_ms(first, duration_ms)


def _heard_where_a_server_has_it(evidence: Iterable[Candidate], duration_ms: int) -> list[Candidate]:
    """The titles season audio heard in this file that end where one of the servers has its own intro end. A short
    opening isn't one: a server marks the logo every episode opens on too."""
    intros = [c for c in evidence if c.type is MarkerType.INTRO and not c.stale]
    ends = [resolve_end_ms(c, duration_ms) for c in intros if c.source is Source.SERVER_MARKERS]
    return [
        c
        for c in intros
        if c.source is Source.SEASON_AUDIO
        and not is_short_opening(c, duration_ms)
        and any(abs(resolve_end_ms(c, duration_ms) - end) <= INTRO_END_TOLERANCE_MS for end in ends)
    ]


def _decide_by_other_episodes(asked: _Inputs) -> dict[MarkerType, TypeDecision] | None:
    """Answers when the titles the show's other episodes tell, in place of what season audio found in the season,
    decide the intro.

    They are the ones listed online that they play too (``listed_titles``), or the ones they have as their intro, by
    their sound (``known_titles``) or their pictures (``pictured_titles``). None when they tell none, or the other
    sources contradict them. Season audio looks first, and where a server has the titles it heard too, none elsewhere
    replace them: every episode can also open on the same prologue, which people list (Battlestar Galactica: 0-18 s, the
    titles at 663-706 s).

    One online listing alone doesn't contradict their own intros: it can be timed on another release, or list the recap.
    In a sample of 22 files where one did, these were the titles each time.
    """
    ctx, rec, evidence = asked.ctx, asked.rec, asked.evidence
    if not answered_at_this_version(ctx, rec, Source.SEASON_AUDIO):
        return None
    enabled = decision_order(ctx.settings)
    others = [c for c in evidence if c.source.value in enabled and c.source not in SEASON_AUDIO_SOURCES]
    duration_ms = rec.duration_ms or 0
    heard = _heard_where_a_server_has_it((c for c in evidence if c.source.value in enabled), duration_ms)
    listings = [c for c in others if c.type is MarkerType.INTRO]
    without_listing = [c for c in others if c.type is not MarkerType.INTRO]
    alone = _one_database(listings) and all(is_online(c) for c in listings)
    over_a_listing = (others, without_listing) if alone else (others,)
    for told_by, tell, against, from_their_intros in (
        (Rule.LISTED_TITLES, lambda: listed_titles(ctx, rec, others), (others,), False),
        (Rule.KNOWN_TITLES, lambda: known_titles(ctx, rec), over_a_listing, True),
        (Rule.KNOWN_PICTURES, lambda: pictured_titles(ctx, rec), over_a_listing, True),
    ):
        if (titles := tell()) is None:
            continue
        titles_end_ms = resolve_end_ms(titles, duration_ms)
        if any(titles_end_ms <= c.start_ms or titles.start_ms >= resolve_end_ms(c, duration_ms) for c in heard):
            continue
        for answers in against:
            decisions = _decide_by(ctx, rec, asked.types, [*answers, titles], asked.intro_chapter_limit)
            intro = decisions[MarkerType.INTRO]
            if intro.status is DecisionStatus.DECIDED:
                # The name on screen is why these titles were given, so it isn't said a second time.
                why = (
                    intro.reason[len(f"{Rule.NAME_SHOWN.phrase}; ") :]
                    if intro.rule is Rule.NAME_SHOWN
                    else intro.reason
                )
                told = replace(intro, reason=f"{told_by.phrase}; {why}", told_by_others=from_their_intros, rule=told_by)
                return {**decisions, MarkerType.INTRO: told}
    return None


# The passes over a file's intro, in order. The first that answers gives every type, the others' from the same call.
# They take an intro only in the first 35% of the file; a later one comes after (``_with_a_late_intro``).
_INTRO_PASSES: tuple[Callable[[_Inputs], dict[MarkerType, TypeDecision] | None], ...] = (
    _held_back,
    _all_answers,
    _held_back_any_end,
    _decide_by_other_episodes,
    _decide_over_other_listings,
    _contradicted_settled,
)


def decide_from_stored(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    intro_chapter_limit: int | None = None,
) -> dict[MarkerType, TypeDecision]:
    """Decide from everything stored for the enabled sources, so a forced and a normal run always agree.

    Args:
        ctx: The job's context.
        rec: The file.
        types: The enabled types.
        intro_chapter_limit: The season's limit on an intro chapter deciding alone (``season_intro_chapter_limit``).

    Returns:
        A decision for every type.
    """
    asked = _inputs(ctx, rec, types, intro_chapter_limit)
    decisions = next(found for intro_pass in _INTRO_PASSES if (found := intro_pass(asked)) is not None)
    if MarkerType.INTRO not in types:
        return decisions
    return _with_a_late_intro(ctx, rec, types, decisions, intro_chapter_limit)


def _decide_by(
    ctx: PipelineContext,
    rec: FileRecord,
    types: frozenset[MarkerType],
    evidence: list[Candidate],
    intro_chapter_limit: int | None,
    *,
    heard_to_ms: tuple[int, ...] | None = None,
    settle_intro: bool = False,
) -> dict[MarkerType, TypeDecision]:
    """:func:`decide_from_stored` by these of the stored answers.

    Stored answers of a local detector this job doesn't have can't be produced again by this job (season audio can't be
    re-matched as the season changes; credit text can't be re-read at all), so they may leave a type undecided but never
    help decide it: a type the decision with them decides is decided again without them, and an intro chapter they
    overrule isn't published instead (:func:`_decided_again_without_them`). When the chromaprint check
    didn't answer (``ctx.chromaprint`` UNKNOWN), stored season audio answers count as usual until it does, and the same
    for credit text while ``ctx.credits_text`` is UNKNOWN.
    ``intro_chapter_limit`` is the season's limit on an intro chapter deciding alone (``season_intro_chapter_limit``).
    With ``heard_to_ms``, a listed opening the season's other episodes play (``listed_opening_heard``) only counts when
    their sound ends at one of these. With ``settle_intro``, an intro that agreeing sources leave contradicted is
    settled (``decide``), but not by such an opening: it can be the logos before the chapter (Alien: Earth).
    """
    order = decision_order(ctx.settings)
    # A lock always wins: the editor only ever writes a lock the user asked for, and dropping it here
    # would silently republish over that edit with no way back (the detected answer a lock replaced isn't stored). To
    # let detection decide a type again the user unlocks it.
    locked = ctx.store.get_locked(rec.id)
    file_ctx = _file_context(ctx, rec, types, order, evidence, intro_chapter_limit)
    readable_end_ms = stored_readable_end_ms(rec, ctx)

    season_openings = (
        season_opening_ends(ctx, rec, evidence, set(order)) if MarkerType.INTRO in types else SeasonOpenings()
    )
    unheard = MarkerType.INTRO in types and copied_opening_unheard(ctx, rec, evidence, set(order))
    shifts = listing_shifts(ctx, rec, evidence, set(order)) if MarkerType.INTRO in types else {}
    unavailable = _unavailable_sources(ctx)
    # A rule waiting for a local detector's answer (credit text checking a credits chapter SkipDB contradicts) must not
    # wait for one with nothing stored that can't run here, that found nothing at its version now, or that failed to
    # read the file as it is (decisions are automatic, never an open-ended wait). An older version's "nothing" is read
    # again (``detector_pending``), so the rule waits for that.
    answered = {c.source.value for c in evidence}
    cant_answer = frozenset(
        Source(source_id)
        for source_id in order
        if source_id not in answered
        and Source(source_id) in _LOCAL_DETECTOR_SOURCES
        and (source_id in unavailable or not _may_still_answer(ctx, rec, Source(source_id)))
    )

    def decide_from(
        sources: tuple[str, ...], heard: Candidate | None = None, later: bool = False
    ) -> dict[MarkerType, TypeDecision]:
        enabled = set(sources)
        dctx = replace(
            file_ctx,
            source_order=sources,
            # Season audio is waited for where it has no answer, unless other episodes heard the listed opening.
            answered_sources=cant_answer - {Source.SEASON_AUDIO} if heard else cant_answer,
            season_opening_ends_ms=season_openings.others,
            confirmed_opening_ends_ms=season_openings.confirmed_before,
            copied_opening_unheard=unheard,
            opening_plays_later=later,
            heard_opening=heard,
            listing_shifts_ms=shifts,
        )
        fitted = fit_to_readable_end([c for c in evidence if c.source.value in enabled], readable_end_ms)
        if readable_end_ms is not None:
            _log_fitted(rec, fitted, readable_end_ms, ctx)
        return decide(fitted.candidates, dctx, locked, settle_intro=settle_intro)

    decisions = decide_from(order)
    heard: Candidate | None = None
    later = False
    audio = Source.SEASON_AUDIO.value
    undecided = MarkerType.INTRO in types and decisions[MarkerType.INTRO].status is not DecisionStatus.DECIDED
    if undecided and audio in order and audio not in unavailable:
        if Source.SEASON_AUDIO not in cant_answer:
            later = opening_plays_later(ctx, rec, evidence, set(order))
        elif not settle_intro:  # season audio has no answer to give
            heard = listed_opening_heard(ctx, rec, evidence, set(order))
            if heard is not None and heard_to_ms is not None:
                heard_ms = resolve_end_ms(heard, rec.duration_ms or 0)
                if all(abs(heard_ms - end) > SEASON_OPENING_TOLERANCE_MS for end in heard_to_ms):
                    heard = None
        if heard or later:
            decisions = decide_from(order, heard, later)
    if not any(c.source.value in unavailable and c.source.value in order for c in evidence):
        return decisions
    without = decide_from(tuple(source_id for source_id in order if source_id not in unavailable), heard, later)
    return {
        mtype: _decided_again_without_them(decision, without[mtype])
        if decision.status is DecisionStatus.DECIDED
        else decision
        for mtype, decision in decisions.items()
    }


def _decided_again_without_them(decision: TypeDecision, without: TypeDecision) -> TypeDecision:
    """The decision without the stored answers this job can't produce again. An intro chapter stored season audio
    overrules is left undecided instead of published: those answers may leave a type undecided."""
    overrules_the_chapter = season_audio_overruled_chapter(decision.rule, decision.notes)
    if without.status is not DecisionStatus.DECIDED or not overrules_the_chapter:
        return without
    if season_audio_overruled_chapter(
        without.rule, without.notes
    ):  # season audio still runs here; another detector doesn't
        return without
    return TypeDecision(
        without.type,
        DecisionStatus.NO_EVIDENCE,
        (),
        without.markers[0],
        decision.reason,
        rule=decision.rule,
        notes=decision.notes,
    )


def _may_still_answer(ctx: PipelineContext, rec: FileRecord, source: Source) -> bool:
    """Whether a local detector registered here may still give an answer stored under ``source`` for this file: it
    hasn't answered at its version now, and hasn't failed to read the file as it is (``LocalDetectorSpec.failed_here``).
    """
    if answered_at_this_version(ctx, rec, source):
        return False
    return not any(source in spec.stored_sources and spec.has_failed(rec, ctx) for spec in ctx.local_detectors)
