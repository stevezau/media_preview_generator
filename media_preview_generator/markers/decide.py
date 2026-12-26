"""Decision rules for one file's markers (:func:`decide`).

Comments here, in the other markers modules and in the tests cite these rules by number:

1. A user's lock wins, even for a type that is turned off (:func:`_decide_types`).
2. Every answer has to pass the sanity checks (:func:`sanity_problem`): inside the file and at least 3 s long; an intro
   or recap in the first 35 %, at most 5 minutes long and ending before the file does; credits and previews in the last
   25 %, or in the credits window the user chose; a movie's credits in its last 15 minutes. An IntroDB or TheIntroDB
   intro under 20 s from the file's start is a logo.
3. A chapter decides (the first intro or recap, the last credits or preview) unless independent sources that agree with
   each other contradict it; one source never does. Where the detector that reads this file is one of them, they decide
   instead; where it agrees with the chapter, the chapter stays. A chapter only an online answer contradicts waits for
   that detector, and an intro chapter much longer than the season's needs another source
   (:func:`decide_from_chapters`).
4. Without a chapter, two independent sources that agree decide: an intro's or recap's end within 5 s, the start of
   credits or a preview within 10 s. The other edge is the one that skips less (:func:`compose_cluster`).
5. Groups of agreeing sources that conflict decide nothing unless credit text is in exactly one, and a result an
   agreeing pair contradicts is undone unless a read of this file backs it (:func:`decide_from_cliques`,
   :func:`undone_if_contradicted`).
6. One source decides alone only when it reads this file: chapters, credit text, or season audio for an intro. Credit
   text also wins against answers that disagree with it (:func:`_decide_from_single_source`).
7. Markers a server already has only back other sources: they never decide alone, nor supply the edge sources agree on.
   They can shorten a skip, and a server's own can start decided credits or a preview later
   (:func:`shorten_to_server_markers`).
8. Sources that copy each other count as one (:func:`independence_group`): IntroDB and TheIntroDB, an importer
   plugin's copy and the database it imports, season audio and the previous season's.
9. An intro and a recap that overlap by more than 5 s are both left out, or only a chapter's recap where season audio
   overruled the file's intro chapter (:func:`_demote_overlapping_intro_and_recap`).
10. A preview marker is only ever the user's own: detection never decides one, so nothing here checks it against the
    credits.
11. A type nothing decides has no marker, and the reason says why. ``Marker.decided_by`` names the sources that supplied
    an edge and those that agree with them.
12. Online times from a release at the other speed of a PAL speed-up are read on this file's clock
    (:func:`on_file_clock`).
13. An agreed intro's or recap's end comes from a source that reads this file, when one agrees
    (:func:`compose_cluster`).
14. An IntroDB or TheIntroDB intro as long as season audio's but elsewhere in the file is another release's, and counts
    for nothing (:func:`without_another_releases_intro`).
15. A file replaced by one of the same length keeps its marker of a type nothing answers for (``carry_over``).
16. A rule change alone never takes a published marker off (:func:`keep_published`).

The order they apply in, with the stages that have no number:

- The answers: a server's marker made for an earlier file is dropped, a listed intro moves to where the season's files
  play it (:func:`moved_listings`), and the sound other episodes share with a listed opening joins as season audio's
  (``DecisionContext.heard_opening``).
- Each type by itself (:func:`_decide_types`): the lock (1), or the sane answers (2, 12, 14), for credits with an early
  start two sources agree on (:func:`confirmed_early_credits`) and one start per source
  (:func:`for_the_start_rules`). Then a chapter, agreeing sources or one source decide (:func:`decide_type`: 3 to 8
  and 13), or the part of an intro two sources share (:func:`_part_both_have`).
- The types against each other (9, 10), and what settles agreeing sources that contradict a chapter or each other
  (:func:`settle_a_contradiction`).
- Decided credits and previews: a server's later start (7), the sections credit text read (:func:`credit_sections`) and
  a server's later ones (:func:`server_sections_after`).
- The intro's stages (``_INTRO_STAGES``), the first that answers ending :func:`decide`:

  1. :func:`_usual_rules_answer`: the types above, short openings left out, give the intro, lock it or have it off.
  2. :func:`_confirmed_short_opening`: a short opening something confirms is the intro.
  3. :func:`_copied_and_unheard`: an opening copied between databases that nothing heard is left out, with its reason.
  4. :func:`_left_undecided`: the contradiction is settled, or the reason says what would confirm a short opening.

``intro_passes.decide_from_stored`` calls :func:`decide` on different sets of the stored answers, the first of these
that answers the intro giving every type (``intro_passes._INTRO_PASSES``):

1. ``_held_back``: without the titles only the show's name tells, a listed opening held to where those titles start.
2. ``_all_answers``: everything stored.
3. ``_held_back_any_end``: as 1, a listed opening ending anywhere.
4. ``_decide_by_other_episodes``: with what the show's other episodes tell.
5. ``_decide_over_other_listings``: without the times listed online.
6. ``_contradicted_settled``: everything, a contradicted intro settled.

``intro_passes._with_a_late_intro`` then asks for an intro after 35 % of the file (:func:`late_intro`), and the
pipeline applies rules 16 and 15.

Every result depends only on the set of candidates, never on the order they arrive in.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import combinations
from typing import cast

from .decide_agreement import (
    READS_THE_FILE,
    agree,
    agree_value,
    agreeing_cliques,
    checked_value,
    composed_marker,
    confirmed_early_credits,
    decide_from_cliques,
    marker_agreement,
    moved_listings,
    on_file_clock,
    tolerance_ms,
    without_another_releases_intro,
)
from .decide_chapters import story_chapters, without_story_chapters
from .decide_model import (
    INDEPENDENCE_GROUP,
    KEPT_BEFORE_RULE_CHANGE,
    MIN_ONLINE_INTRO_AT_START_MS,
    DecisionContext,
    DecisionStatus,
    TypeDecision,
    decided_marker,
    demote,
    fit_to_readable_end,
    fits_anywhere,
    independence_group,
    is_short_opening,
    overlap_ms,
    resolve_end_ms,
    sanity_problem,
    starts_late,
)
from .decide_refine import (
    LATEST_START_REASON,
    credit_sections,
    credit_text_sections,
    for_the_start_rules,
    server_sections_after,
    settle_a_contradiction,
    shorten_to_server_markers,
    shortened_by,
)
from .decide_sources import (
    AGREEMENT_ONLY,
    CHAPTER_OVER_STORY_REASON,
    MIN_SHORT_OPENING_MS,
    NO_EVIDENCE_REASON,
    SHARED_PART_REASON,
    copied_times,
    decide_short_opening,
    decide_type,
    openings,
    without_audio_openings,
)
from .models import (
    ONLINE_SOURCES,
    SEASON_AUDIO_SOURCES,
    SERVER_SOURCES,
    STALE_SERVER_MARKERS_DETAIL,
    Candidate,
    Marker,
    MarkerType,
    Source,
    ordered_spans,
    spans_problem,
)

# These rules' version: a change that can decide stored answers differently raises it, and every file decided under
# older rules is decided again from what it has stored (``markers.versions``; each run records the version a file was
# decided under in ``version_reruns``, under ``DECIDE_RULES``). The version also covers the carry-over: a replaced
# file's marker only content detectors decided isn't carried to a file they read now and found nothing in, so the
# version re-run lists the files holding a carried marker too.
DECIDE_RULES = "decide_rules"
DECIDE_RULES_VERSION = 25
# How close an answer's edge is to a decided one to count as the same edge (:func:`answer_outcomes`).
SAME_EDGE_MS = 2_000
# How far an intro may run into a recap (rule 9), and a preview into the credits (``carry_over``, where a replaced
# file's marker is checked against the other type's). Conventions, not measured: the distances at which two answers for
# the same edge still agree (rule 4).
INTRO_RECAP_MAX_OVERLAP_MS = 5_000
INTRO_RECAP_OVERLAP_REASON = "intro and recap overlap"
RECAP_BACK_REASON = "the intro it overlapped gave way to one later in the file"
PREVIEW_CREDITS_MAX_OVERLAP_MS = 10_000
# The reason of a file whose only answer is season audio's short opening (:func:`without_audio_openings`).
UNCONFIRMED_OPENING_REASON = (
    f"only season audio found an intro, {MIN_SHORT_OPENING_MS // 1000} to {MIN_ONLINE_INTRO_AT_START_MS // 1000} s at the"
    " very start of the file, which can be a logo; the show's name on screen, IntroDB, TheIntroDB or the show's other"
    " episodes need to confirm it"
)
# A short opening decided by two other episodes playing the sound of a listing (``DecisionContext.heard_opening``),
# read back by ``audio.season`` as ``decide_sources.PLAYS_LATER_REASON`` is.
HEARD_OPENING_REASON = "two other episodes of the season play the sound of the opening IntroDB or TheIntroDB lists"
# Titles nothing in the file settles, told by other episodes that have them as their intro
# (``audio.season_known.known_titles``, which reads it back: such an intro is no proof for the next episode, and stays
# when the others are deleted).
KNOWN_TITLES_REASON = "two other episodes of the show have the same sound as their intro"
# The same, told by their pictures (``audio.season_known.pictured_titles``, which reads it back).
KNOWN_PICTURES_REASON = "another episode of the season has the same pictures as its intro"
# Titles only online listings give, which other episodes play too (``audio.season_listed.listed_titles``, which reads it
# back).
LISTED_TITLES_REASON = "two other episodes of the show play the sound of the titles listed online"
# An intro season audio heard, where people list another part of the file.
HEARD_OVER_LISTED_REASON = "season audio heard the titles elsewhere, so the times listed online don't count"
# A late intro (:func:`late_intro`) that season audio heard where only the file's own intro chapter lists it; read back
# with ``LISTED_TITLES_REASON`` (``audio.season_listed.listed_titles``).
LISTED_CHAPTER_REASON = "two other episodes of the show play the sound of this file's intro chapter"
# A late intro two separate sources agree on; the sources follow.
LATE_SOURCES_REASON = "two separate sources agree on an intro later in the file: "
# In the reason of every late intro: what tells it from an earlier one decided the same way.
LATE_INTRO_NOTE = "an intro later in the file"
# A late intro where season audio read the show's name on a card of its own at a listing.
LATE_NAME_REASON = "the show's name is on screen where an intro is listed"
# A title card this close before the credits is the end title (Foe: the name, then the credits; The Bad Guy S01E01: the
# name, the next episode's trailer, then the credits). False cards ended up to 35 s before the credits, the real ones
# found so far nine minutes or more, so the limit sits between the two.
END_TITLE_BEFORE_CREDITS_MS = 120_000
# A late intro may run this far into the credits: the sources that say where each is differ by a few seconds.
LATE_INTRO_PAST_CREDITS_MS = 5_000
# An intro decided by an online listing moved to where the season's files play it
# (``DecisionContext.listing_shifts_ms``). Read back by ``audio.season`` too.
LISTING_MOVED_REASON = "the times listed online are off by the same amount here and in two other episodes of the season"
# An opening left out because no other episode of the season has its sound (``DecisionContext.copied_opening_unheard``);
# read back by ``audio.season_openings.copied_opening_unheard``.
COPIED_OPENING_REASON = (
    "SkipDB has exactly the same intro times as IntroDB or TheIntroDB, so one copied the other,"
    " and no other episode of the season has that sound"
)


def rests_on_a_disagreement(reason: str) -> bool:
    """Whether a decision's reason says its sources disagree and only what they have in common was used
    (:func:`_part_both_have`, :func:`_part_the_sides_share`): one more source can still give the whole of it."""
    return SHARED_PART_REASON in (reason or "") or LATEST_START_REASON in (reason or "")


def keep_published(
    decision: TypeDecision,
    published: Marker,
    *,
    candidates: Iterable[Candidate],
    changed: Iterable[Candidate],
    duration_ms: int,
    read_by: Iterable[Source] = (),
    told_by_others: bool = False,
) -> TypeDecision:
    """Today's decision for a type, or the marker published before the rules changed, kept in its place.

    A re-decide that only a rule change causes never takes a published marker off the servers: where today's rules leave
    the type without a marker, the marker stays while a source it was decided by still gives an answer that agrees with
    it, and no new or changed answer disagrees with it. An answer that disagreed before and is only stored again (a
    forced run, a parser's new version reading the same answer) is no news. An answer agrees as two sources do (rule 4):
    its end within 5 s for an intro or recap, its start within 10 s for credits or a preview. Today's rules deciding the
    type, whatever the answer, replace it; a marker carried over from a replaced file rests on no source and isn't kept.

    A marker resting only on sources that never decide alone (an online answer, rule 6) was kept for installs with
    nothing that reads the file to check it. Where something did read the file, the check has been made: it isn't kept
    when a source that reads the file answers the type and disagrees, or when a detector that reads the file for the
    type (``read_by``) read it at its version now and gave no agreeing answer (a lone SkipDB intro that season audio
    found nothing to match, 9 s into the story).

    Args:
        decision: Today's decision for the type.
        published: The marker decided and published before.
        candidates: The type's answers now, from the sources turned on (a server's marker made for an earlier file
            left out).
        changed: Those of them that are new or changed since the file's run began.
        duration_ms: The file's length.
        read_by: The local detectors that read this file for the type at their version now, found anything or not.
        told_by_others: Whether the published marker came from other episodes (``TypeDecision.told_by_others``).

    Returns:
        ``decision``, or the kept marker decided with the reason :data:`KEPT_BEFORE_RULE_CHANGE` and today's.
    """
    if decision.status is not DecisionStatus.NO_EVIDENCE:
        return decision
    checked = checked_value(published.type, published)
    candidates = list(candidates)

    def agrees(candidate: Candidate) -> bool:
        return abs(agree_value(candidate, duration_ms) - checked) <= tolerance_ms(published.type)

    supported = any(c.source.value in published.decided_by and agrees(c) for c in candidates)
    if not supported or not all(agrees(c) for c in changed):
        return decision
    if _rests_on_answers_that_never_decide_alone(published) and not _unchecked_by_the_file(candidates, read_by, agrees):
        return decision
    return TypeDecision(
        published.type,
        DecisionStatus.DECIDED,
        (published,),
        None,
        f"{KEPT_BEFORE_RULE_CHANGE}; today's rules: {decision.reason}",
        told_by_others,
    )


def _rests_on_answers_that_never_decide_alone(marker: Marker) -> bool:
    """Whether every source a marker was decided by is one that never decides alone (rule 6: online answers, a server's
    markers, the previous season's hint); a user's or a carried-over marker names no such source."""
    agreement_only = {source.value for source in AGREEMENT_ONLY}
    return bool(marker.decided_by) and set(marker.decided_by) <= agreement_only


def _unchecked_by_the_file(
    candidates: list[Candidate], read_by: Iterable[Source], agrees: Callable[[Candidate], bool]
) -> bool:
    """Whether nothing that reads the file speaks against a kept marker: no answer of a source that reads the file
    disagrees with it, and every detector that read the file for its type (``read_by``) gave an agreeing answer (its
    own source's or, for season audio, its previous-season hint's: one group, rule 8)."""
    if any(c.source in READS_THE_FILE and not agrees(c) for c in candidates):
        return False
    return all(
        any(independence_group(c) == INDEPENDENCE_GROUP.get(source, source.value) and agrees(c) for c in candidates)
        for source in read_by
    )


def _recap_gives_way(intro: TypeDecision, recap: TypeDecision) -> bool:
    """Whether a recap that overlaps an intro is the one to drop, not both (rule 9): the recap is labelled by a chapter,
    and the intro is one season audio heard in this file with a second independent source agreeing. A release's chapter
    labels can name the title sequence "Recap" (Smoke S01, Severance S02E10)."""
    marker = decided_marker(recap)
    if recap.is_locked or Source.CHAPTERS.value not in marker.decided_by:
        return False
    backing = {
        Source(source) for source in (*decided_marker(intro).decided_by, *intro.confirmed_by) if source != "user"
    }
    groups = {INDEPENDENCE_GROUP.get(source, source.value) for source in backing - SERVER_SOURCES}
    return Source.SEASON_AUDIO in backing and len(groups) >= 2


def _demote_overlapping_intro_and_recap(out: dict[MarkerType, TypeDecision]) -> None:
    """The cross-type overlap check (rule 9), run once every per-type decision is already made.

    Both markers are read before either is possibly rewritten.
    """
    intro_d, recap_d = out[MarkerType.INTRO], out[MarkerType.RECAP]
    if (
        intro_d.status is DecisionStatus.DECIDED
        and recap_d.status is DecisionStatus.DECIDED
        and overlap_ms(intro_d, recap_d) > INTRO_RECAP_MAX_OVERLAP_MS
    ):
        if not intro_d.is_locked and not _recap_gives_way(intro_d, recap_d):
            out[MarkerType.INTRO] = demote(intro_d, INTRO_RECAP_OVERLAP_REASON)
        if not recap_d.is_locked:
            out[MarkerType.RECAP] = demote(recap_d, INTRO_RECAP_OVERLAP_REASON)


def _usable_lock(mtype: MarkerType, lock: object) -> bool:
    """Whether a lock is a non-empty tuple of markers that passes :func:`spans_problem` for ``mtype``."""
    return (
        isinstance(lock, tuple)
        and bool(lock)
        and all(isinstance(span, Marker) for span in lock)
        and spans_problem(mtype, lock) is None
    )


def _decided_unlocked(decision: TypeDecision) -> bool:
    """Whether the rules, not the user's lock, decided the type."""
    return decision.status is DecisionStatus.DECIDED and not decision.is_locked


def decide(
    candidates: list[Candidate],
    ctx: DecisionContext,
    locked: Mapping[MarkerType, tuple[Marker, ...]],
    *,
    settle_intro: bool = True,
) -> dict[MarkerType, TypeDecision]:
    """Decide every marker type for one file.

    Args:
        candidates: All evidence gathered so far (any types, any sources, any order).
        ctx: File duration, movie flag, enabled types and the user's source order.
        locked: User-locked spans by type. A lock is the user's whole answer for the type: it always wins,
            including over a disabled type, and every span is returned with `locked=True` so the cross-type
            overlap checks never demote it, whatever the passed flags say. A value that isn't a tuple of
            :class:`Marker`, or fails :func:`spans_problem` for its key, is ignored. The flag carries on to the
            publishers, which read it to override "Keep Plex's" / "Keep Emby's" for that type — so nothing here may drop
            it from a decided marker.
        settle_intro: Whether an intro agreeing sources leave contradicted is settled (:func:`settle_a_contradiction`).

    Returns:
        A decision for every :class:`MarkerType`.
    """
    # A server's own marker made for an earlier file at this path (``Candidate.stale``: Plex keeps an item's markers
    # when its file is replaced) counts for nothing, as an unusable server answer: it confirms, decides and shortens
    # nothing. Every rule below reads ``candidates``, so dropping it here covers them all; :func:`late_intro` takes its
    # own list from the caller and drops them there.
    candidates = [c for c in candidates if not c.stale]
    if ctx.listing_shifts_ms:
        as_listed = replace(ctx, listing_shifts_ms={})
        moved = moved_listings(candidates, ctx)
        if moved is None:
            return decide(candidates, as_listed, locked, settle_intro=settle_intro)
        # An intro the usual rules decide from the times as listed comes before a contradiction settled from the moved
        # ones.
        out = decide(moved, as_listed, locked, settle_intro=False)
        if not _decided_unlocked(out[MarkerType.INTRO]):
            listed = decide(candidates, as_listed, locked, settle_intro=False)
            if listed[MarkerType.INTRO].status is not DecisionStatus.NO_EVIDENCE or not settle_intro:
                return listed
            out = decide(moved, as_listed, locked)
        intro = out[MarkerType.INTRO]
        if not _decided_unlocked(intro):
            return decide(candidates, as_listed, locked)
        out[MarkerType.INTRO] = replace(intro, reason=f"{LISTING_MOVED_REASON}; {intro.reason}")
        return out
    if ctx.heard_opening is not None:
        with_heard = [*candidates, ctx.heard_opening]
        out = decide(with_heard, replace(ctx, heard_opening=None), locked, settle_intro=settle_intro)
        intro = out[MarkerType.INTRO]
        if intro.status is DecisionStatus.DECIDED:
            out[MarkerType.INTRO] = replace(intro, reason=f"{HEARD_OPENING_REASON}; {intro.reason}")
        return out
    usual = without_audio_openings(candidates, ctx.duration_ms)
    usual_ctx = _with_audio_answered(ctx) if len(usual) < len(candidates) else ctx
    first = _decide_types(usual, usual_ctx, locked)
    asked = _StageInputs(candidates, ctx, locked, settle_intro, usual, usual_ctx, first)
    return next(found for stage in _INTRO_STAGES if (found := stage(asked)) is not None)


@dataclass(frozen=True)
class _StageInputs:
    """What the intro's stages in :func:`decide` are asked about."""

    candidates: list[Candidate]
    ctx: DecisionContext
    locked: Mapping[MarkerType, tuple[Marker, ...]]
    settle_intro: bool
    # ``candidates`` without season audio's short openings, and the context that goes with them.
    usual: list[Candidate]
    usual_ctx: DecisionContext
    # Every type by the usual rules, from ``usual``.
    first: dict[MarkerType, TypeDecision]


def _usual_rules_answer(asked: _StageInputs) -> dict[MarkerType, TypeDecision] | None:
    """Answers when the usual rules give the intro, or it is locked or off."""
    return None if asked.first[MarkerType.INTRO].status is DecisionStatus.NO_EVIDENCE else asked.first


def _confirmed_short_opening(asked: _StageInputs) -> dict[MarkerType, TypeDecision] | None:
    """Answers when a confirmed short opening decides the intro and takes no recap's place: the logos it can be lie in
    front of a recap."""
    opening = decide_short_opening([c for c in asked.candidates if c.type is MarkerType.INTRO], asked.ctx)
    if opening is None:
        return None
    with_opening = _decide_types(asked.candidates, asked.ctx, asked.locked, opening)
    takes_none = with_opening[MarkerType.RECAP].status is asked.first[MarkerType.RECAP].status
    decided = with_opening[MarkerType.INTRO].status is DecisionStatus.DECIDED
    return with_opening if decided and takes_none else None


def _copied_and_unheard(asked: _StageInputs) -> dict[MarkerType, TypeDecision] | None:
    """Answers when the opening is one database's copy of another and no other episode has its sound."""
    if not asked.ctx.copied_opening_unheard:
        return None
    intro = replace(asked.first[MarkerType.INTRO], reason=COPIED_OPENING_REASON)
    return {**asked.first, MarkerType.INTRO: intro}


def _left_undecided(asked: _StageInputs) -> dict[MarkerType, TypeDecision]:
    """Always answers: the contradiction settled when asked to; where that says nothing, a short opening season audio
    heard is named as unconfirmed."""
    out = asked.first
    if asked.settle_intro:
        out = _decide_types(asked.usual, asked.usual_ctx, asked.locked, settle_intro=True)
    heard = any(c.source in SEASON_AUDIO_SOURCES for c in openings(asked.candidates, asked.ctx.duration_ms))
    if heard and out[MarkerType.INTRO].reason == NO_EVIDENCE_REASON:
        return {**out, MarkerType.INTRO: replace(out[MarkerType.INTRO], reason=UNCONFIRMED_OPENING_REASON)}
    return out


_INTRO_STAGES: tuple[Callable[[_StageInputs], dict[MarkerType, TypeDecision] | None], ...] = (
    _usual_rules_answer,
    _confirmed_short_opening,
    _copied_and_unheard,
    _left_undecided,
)


def _with_audio_answered(ctx: DecisionContext) -> DecisionContext:
    """The context once season audio read the file and found nothing: no rule waits for its answer."""
    return replace(ctx, answered_sources=ctx.answered_sources | {Source.SEASON_AUDIO})


def _decide_types(
    candidates: list[Candidate],
    ctx: DecisionContext,
    locked: Mapping[MarkerType, tuple[Marker, ...]],
    intro: TypeDecision | None = None,
    *,
    settle_intro: bool = False,
) -> dict[MarkerType, TypeDecision]:
    """Every type's decision (:func:`decide`), with the intro's when it is already made (``intro``).

    Contradictions are settled (:func:`settle_a_contradiction`) once every type has its usual decision, an intro's only
    with ``settle_intro``, and only where the answer takes no other type's marker away
    (:func:`_demote_overlapping_intro_and_recap`).
    """
    out: dict[MarkerType, TypeDecision] = {}
    settled: dict[MarkerType, TypeDecision] = {}
    on_clock: dict[MarkerType, list[Candidate]] = {}
    type_contexts: dict[MarkerType, DecisionContext] = {}
    for mtype in MarkerType:
        lock = locked.get(mtype)
        if _usable_lock(mtype, lock):
            held = tuple(replace(span, locked=True) for span in ordered_spans(cast(tuple[Marker, ...], lock)))
            out[mtype] = TypeDecision(mtype, DecisionStatus.DECIDED, held, None, "locked by user")
        elif mtype not in ctx.enabled_types:
            out[mtype] = TypeDecision(mtype, DecisionStatus.DISABLED, (), None, "detection off")
        else:
            of_type = [c for c in candidates if c.type is mtype]
            type_ctx = ctx
            on_clock[mtype] = without_another_releases_intro(on_file_clock(of_type, ctx), ctx)
            if mtype is MarkerType.CREDITS and (early := confirmed_early_credits(of_type, ctx)):
                # Everything else was read on the file's clock under the usual position rule above.
                type_ctx = replace(ctx, credits_window_ms=ctx.credits_scan_window_ms)
                on_clock[mtype] = [*on_clock[mtype], *early]
            type_contexts[mtype] = type_ctx
            for_start_rules = on_clock[mtype]
            sections: list[Candidate] = []
            if mtype is MarkerType.CREDITS:
                sections = credit_text_sections(for_start_rules, type_ctx)
                for_start_rules = for_the_start_rules(for_start_rules, type_ctx)
            made = intro if mtype is MarkerType.INTRO else None
            out[mtype] = made or decide_type(mtype, of_type, for_start_rules, type_ctx)
            if settle_intro or mtype is not MarkerType.INTRO:
                weighed = without_story_chapters(of_type, for_start_rules)
                if answer := settle_a_contradiction(out[mtype], weighed, sections, type_ctx):
                    settled[mtype] = answer

    _demote_overlapping_intro_and_recap(out)
    for mtype, decision in settled.items():
        with_answer = {**out, mtype: decision}
        _demote_overlapping_intro_and_recap(with_answer)
        if with_answer == {**out, mtype: decision}:
            out = with_answer
    for mtype, decision in out.items():
        if decision.status is DecisionStatus.DECIDED and not decision.is_locked:
            shortened = shorten_to_server_markers(decision, on_clock[mtype], type_contexts[mtype])
            with_sections = credit_sections(shortened, on_clock[mtype], type_contexts[mtype])
            out[mtype] = server_sections_after(with_sections, on_clock[mtype], type_contexts[mtype])
    return out


def late_intro(
    candidates: list[Candidate],
    ctx: DecisionContext,
    decisions: Mapping[MarkerType, TypeDecision],
    heard: Candidate | None,
    named: Candidate | None = None,
) -> TypeDecision | None:
    """The intro that starts after 35% of the file, on two separate proofs, for a file whose usual decision it may
    replace (:func:`_gives_way_to_a_late_intro`).

    A proof is an independence group's answer, the sound: other episodes of the show play what is listed there
    (``heard``), or the picture: a card with the show's name (``named``). One listing alone, and databases that copied
    each other, are one proof. It is refused when it runs into the credits or overlaps the recap, each by more than 5 s.
    Credits nobody could decide don't refuse the sound: a series can play its opening song over the end of an episode
    (Demon Slayer S05E01), where the names on screen look like credits.
    A card told by its name alone must also end ``END_TITLE_BEFORE_CREDITS_MS`` before the credits.

    Args:
        candidates: The file's stored answers of the enabled sources.
        ctx: The file's context.
        decisions: The decisions the usual rules made.
        heard: Season audio's answer for a listing after 35% of the file (``audio.season_listed.listed_titles``); None
            when the other episodes don't play it.
        named: Season audio's stored answer when the show's name is on screen at such a listing
            (``audio.season_listed.late_titles_named``).

    Returns:
        The intro's decision, or None to keep the usual one.
    """
    if not _gives_way_to_a_late_intro(decisions[MarkerType.INTRO], ctx):
        return None
    anywhere = replace(ctx, intro_anywhere=True)
    candidates = [c for c in candidates if not c.stale]
    credits_answers = [c for c in candidates if c.type is MarkerType.CREDITS]
    credits_answers = without_story_chapters(credits_answers, credits_answers)
    of_type = [c for c in candidates if c.type is MarkerType.INTRO and c.source not in SEASON_AUDIO_SOURCES]
    pool = on_file_clock(of_type, anywhere)
    late = [c for c in pool if starts_late(c.start_ms, ctx.duration_ms)]
    by_sound = _heard_late_intro(late, heard, ctx)
    found = by_sound or _paired_late_intro(pool, late, anywhere)
    past_credits_ms = LATE_INTRO_PAST_CREDITS_MS
    if found is None:
        found, past_credits_ms = _heard_late_intro(late, named, ctx, LATE_NAME_REASON), -END_TITLE_BEFORE_CREDITS_MS
    if found is None:
        return None
    marker = decided_marker(found)
    credits_at = _credits_start_ms(credits_answers if by_sound is None else [], ctx, decisions, marker.start_ms)
    if credits_at is not None and marker.end_ms - credits_at > past_credits_ms:
        return None
    recap = decisions[MarkerType.RECAP]
    if (
        recap.status is DecisionStatus.DECIDED
        and overlap_ms(found, recap) > INTRO_RECAP_MAX_OVERLAP_MS
        and not _recap_gives_way(found, recap)
    ):
        return None
    return found


def with_late_intro(decisions: Mapping[MarkerType, TypeDecision], late: TypeDecision) -> dict[MarkerType, TypeDecision]:
    """``decisions`` with the intro replaced by ``late`` (:func:`late_intro`). A recap dropped for overlapping the intro
    that gave way comes back where it lies clear of the late one; a decided one the late intro outweighs
    (:func:`_recap_gives_way`) is dropped."""
    out = {**decisions, MarkerType.INTRO: late}
    recap = decisions[MarkerType.RECAP]
    if recap.status is DecisionStatus.DECIDED and overlap_ms(late, recap) > INTRO_RECAP_MAX_OVERLAP_MS:
        out[MarkerType.RECAP] = demote(recap, INTRO_RECAP_OVERLAP_REASON)
    if recap.reason != INTRO_RECAP_OVERLAP_REASON or recap.proposed is None:
        return out
    back = TypeDecision(MarkerType.RECAP, DecisionStatus.DECIDED, (recap.proposed,), None, RECAP_BACK_REASON)
    if overlap_ms(late, back) <= INTRO_RECAP_MAX_OVERLAP_MS:
        out[MarkerType.RECAP] = back
    return out


def rests_on_an_intro_chapter(decision: TypeDecision) -> bool:
    """Whether an intro was decided by the file's intro chapter alone: it can be the opening scene, so it gives way to a
    late intro (:func:`late_intro`). Not the user's lock, nor one another source agrees with (``confirmed_by``; a
    server's marker confirms nothing here)."""
    return (
        decision.type is MarkerType.INTRO
        and decision.status is DecisionStatus.DECIDED
        and not decision.is_locked
        and set(decided_marker(decision).decided_by) == {Source.CHAPTERS.value}
        and not decision.confirmed_by
    )


def _gives_way_to_a_late_intro(decision: TypeDecision, ctx: DecisionContext) -> bool:
    """Whether an intro decision may be replaced by one later in the file: none was made, or it rests on an intro
    chapter alone (it can be the opening scene: Alice in Borderland S03E01) or on a short opening season audio alone
    found (a logo: American Horror Story S13E01). A lock and a disabled type stay."""
    if decision.status is DecisionStatus.NO_EVIDENCE:
        return True
    if decision.status is not DecisionStatus.DECIDED or decision.is_locked:
        return False
    marker = decided_marker(decision)
    as_answer = Candidate(MarkerType.INTRO, marker.start_ms, marker.end_ms, Source.SEASON_AUDIO)
    return rests_on_an_intro_chapter(decision) or (
        set(marker.decided_by) == {Source.SEASON_AUDIO.value} and is_short_opening(as_answer, ctx.duration_ms)
    )


def _heard_late_intro(
    late: list[Candidate], heard: Candidate | None, ctx: DecisionContext, told_by: str | None = None
) -> TypeDecision | None:
    """The intro where the other episodes' sound has it (or the show's name on screen, with ``told_by`` as the reason):
    that and the listing it overlaps are two proofs. It starts no earlier than a listing that ends where the sound does:
    the music can start under the scene before the titles."""
    if heard is None or not fits_anywhere(heard, ctx.duration_ms):
        return None
    end_ms = resolve_end_ms(heard, ctx.duration_ms)
    listed = [c for c in late if c.start_ms < end_ms and resolve_end_ms(c, ctx.duration_ms) > heard.start_ms]
    if not listed:
        return None
    sources = {Source.SEASON_AUDIO, *(c.source for c in listed)}
    # It can start before 35% of the file, when the listing starts after it (The Good Fight S04E02).
    start_ms = max([heard.start_ms, *(c.start_ms for c in listed if agree(c, heard, ctx.duration_ms))])
    marker = composed_marker(MarkerType.INTRO, end_ms, start_ms, sources, ctx)
    only_the_chapter = all(c.source is Source.CHAPTERS for c in listed)
    reason = told_by or (LISTED_CHAPTER_REASON if only_the_chapter else LISTED_TITLES_REASON)
    reason += f"; {LATE_INTRO_NOTE}: {', '.join(marker.decided_by)}"
    return TypeDecision(MarkerType.INTRO, DecisionStatus.DECIDED, (marker,), None, reason)


def _paired_late_intro(pool: list[Candidate], late: list[Candidate], ctx: DecisionContext) -> TypeDecision | None:
    """The intro two separate sources agree on, one of them after 35% of the file. Nothing when two such groups of
    agreeing answers conflict."""
    cliques = [
        clique
        for clique in agreeing_cliques(pool, MarkerType.INTRO, ctx)
        if any(any(c is other for other in late) for c in clique)
        and any(
            independence_group(a) != independence_group(b) and not copied_times(a, b, ctx.duration_ms)
            for a, b in combinations(clique, 2)
        )
    ]
    if not cliques:
        return None
    decision = decide_from_cliques(MarkerType.INTRO, cliques, ctx)
    if decision.status is not DecisionStatus.DECIDED:
        return None
    return replace(decision, reason=LATE_SOURCES_REASON + ", ".join(decided_marker(decision).decided_by))


def _credits_start_ms(
    candidates: list[Candidate],
    ctx: DecisionContext,
    decisions: Mapping[MarkerType, TypeDecision],
    intro_start_ms: int,
) -> int | None:
    """Where the credits start: the decided ones', or, undecided, the earliest sane credits answer after the intro
    starts. None when nothing says."""
    decided = decisions[MarkerType.CREDITS]
    if decided.status is DecisionStatus.DECIDED:
        return decided.markers[0].start_ms
    return min(
        (
            c.start_ms
            for c in candidates
            if c.type is MarkerType.CREDITS and c.start_ms > intro_start_ms and sanity_problem(c, ctx) is None
        ),
        default=None,
    )


def answer_key(candidate: Candidate) -> tuple[str, str, str, int, int | None]:
    """What tells one stored answer from another, for :func:`answer_outcomes`."""
    return (candidate.source.value, candidate.origin, candidate.type.value, candidate.start_ms, candidate.end_ms)


def answer_outcomes(
    candidates: Sequence[Candidate],
    ctx: DecisionContext,
    decisions: Mapping[MarkerType, TypeDecision],
    *,
    unavailable: frozenset[str] = frozenset(),
    readable_end_ms: int | None = None,
) -> dict[MarkerType, list[dict]]:
    """What the decisions made of every stored answer, for the file page to show. It decides nothing: an answer is left
    out here by the same functions that leave it out of :func:`decide`.

    Args:
        candidates: Every stored answer of the file, those of sources turned off included.
        ctx: The file's context (``source_order`` names the sources turned on).
        decisions: The decisions as they are stored.
        unavailable: Sources whose stored answers this job couldn't produce again.
        readable_end_ms: Where a cut-short file can be read to.

    Returns:
        Per type, one record per answer: its identity (``source``, ``origin``, ``start_ms``, ``end_ms``) and ``kind``:
        ``used`` (behind a decided section; ``edges`` names the ones it shares), ``agrees`` or ``differs`` (``gap_ms``
        between the checked edges; ``section`` is the decided section compared with) or ``set_aside`` (``why``).
    """
    fitted = {answer_key(c): fit_to_readable_end([c], readable_end_ms).candidates for c in candidates}
    out: dict[MarkerType, list[dict]] = {}
    for mtype, decision in decisions.items():
        of_type = [c for c in candidates if c.type is mtype]
        markers = decision.markers if decision.status is DecisionStatus.DECIDED else ()
        type_ctx = replace(ctx, intro_anywhere=any(starts_late(m.start_ms, ctx.duration_ms) for m in markers))
        weighed = [
            fit for c in of_type if not c.stale and c.source.value in ctx.source_order for fit in fitted[answer_key(c)]
        ]
        read = without_another_releases_intro(on_file_clock(weighed, type_ctx), type_ctx)
        if mtype is MarkerType.CREDITS:
            read += confirmed_early_credits(weighed, type_ctx)
        out[mtype] = [
            {
                "source": c.source.value,
                "origin": c.origin,
                "start_ms": c.start_ms,
                "end_ms": c.end_ms,
                **_outcome(c, of_type, fitted[answer_key(c)], read, decision, markers, type_ctx, unavailable),
            }
            for c in of_type
        ]
    return out


def _outcome(
    candidate: Candidate,
    of_type: list[Candidate],
    fitted: list[Candidate],
    read: list[Candidate],
    decision: TypeDecision,
    markers: tuple[Marker, ...],
    ctx: DecisionContext,
    unavailable: frozenset[str],
) -> dict:
    """One answer's ``kind`` and what goes with it (:func:`answer_outcomes`)."""

    def set_aside(why: str) -> dict:
        return {"kind": "set_aside", "why": why}

    kind, source = candidate.type.value, candidate.source
    if candidate.stale:
        return set_aside(STALE_SERVER_MARKERS_DETAIL)
    if source.value not in ctx.source_order:
        return set_aside("this source is turned off")
    if decision.status is DecisionStatus.DISABLED:
        return set_aside(decision.reason)
    if decision.is_locked:
        return set_aside(f"you set the {kind} yourself")
    if not fitted:
        return set_aside("it starts past where the file can be read")
    # As the rules read it: the answer itself, or its times moved to this file's speed.
    as_read = next(
        (r for r in read if r == fitted[0]),
        next((r for r in read if (r.source, r.origin) == (source, candidate.origin) and r not in of_type), None),
    )
    # A decision never rests on them; an undecided type did weigh them.
    if markers and source.value in unavailable:
        return set_aside("this job couldn't run this check again, so its stored answer doesn't count")
    servers = shortened_by(decision.reason) or ()
    if markers and source is Source.SERVER_MARKERS and candidate.origin in servers:
        return {"kind": "used", "gap_ms": 0, "section": 0, "edges": ["start"]}
    compared = [marker_agreement(as_read or fitted[0], m, ctx.duration_ms) for m in markers]
    section = min(range(len(markers)), key=lambda i: compared[i][1]) if markers else 0
    if markers:
        marker, (agrees, gap) = markers[section], compared[section]
        alone = sum(c.source is source for c in of_type) == 1
        if source.value in marker.decided_by and (alone or agrees):
            used = as_read or fitted[0]
            edges = [
                edge
                for edge, mine, theirs in (
                    ("start", used.start_ms, marker.start_ms),
                    ("end", resolve_end_ms(used, ctx.duration_ms), marker.end_ms),
                )
                if abs(mine - theirs) <= SAME_EDGE_MS
            ]
            return {"kind": "used", "gap_ms": gap, "section": section, "edges": edges}
    if source is Source.CHAPTERS and candidate.start_ms in story_chapters(of_type):
        return set_aside(CHAPTER_OVER_STORY_REASON)
    if as_read is None:
        problem = sanity_problem(fitted[0], ctx)
        return set_aside(problem or "it times the intro on a release with more or less before it")
    if not markers:
        return set_aside(decision.reason)
    agrees, gap = compared[section]
    if agrees:
        return {"kind": "agrees", "gap_ms": gap, "section": section}
    if decision.reason.startswith(HEARD_OVER_LISTED_REASON) and source in ONLINE_SOURCES:
        return set_aside(HEARD_OVER_LISTED_REASON)
    return {"kind": "differs", "gap_ms": gap, "section": section}
