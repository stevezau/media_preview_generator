"""The decision for one type from its sources (rules 4 to 8), and for a short opening at the file's start."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from itertools import combinations

from .decide_agreement import (
    AUDIO_OR_SERVER,
    ENUM_ORDER,
    INTRO_END_TOLERANCE_MS,
    MIN_SHARED_INTRO_MS,
    READS_THE_FILE,
    RESULT_CONTRADICTED,
    TEXT_START_NOTE,
    WINS_A_DISAGREEMENT,
    agree,
    agree_value,
    agreeing_cliques,
    composed_marker,
    contradicting_groups,
    decide_from_cliques,
    names_of,
    on_file_clock,
    own_marker,
    rests_on_a_file_read,
    safer_other_edge,
    sort_key,
    without_another_releases_intro,
)
from .decide_chapters import (
    AUDIO_OVER_CHAPTER_REASON,
    LONG_INTRO_CHAPTER_REASON,
    decide_from_chapters,
    story_chapters,
    without_story_chapters,
)
from .decide_model import (
    LATEST_INTRO_START_PERCENT,
    ONLINE_LOGO_BEFORE_MS,
    REASON_SOURCE_LABELS,
    TIMED_ON_ANY_RELEASE,
    DecisionContext,
    DecisionStatus,
    TypeDecision,
    chosen_chapter,
    decided_marker,
    failed_sanity_reason,
    group_label,
    independence_group,
    is_short_opening,
    kept_before_rule_change,
    marker_is_sane,
    no_evidence,
    refused_only_for_starting_late,
    resolve_end_ms,
    timed_on_any_release,
    times_problem,
)
from .models import SEASON_AUDIO_SOURCES, SERVER_SOURCES, Candidate, Marker, MarkerType, Source

# Why a credits chapter gives no credits when people talk behind the names on it until they end
# (:func:`chapter_over_story`).
CHAPTER_OVER_STORY_DETAIL = "people talk over the credits chapter until it ends"
CHAPTER_OVER_STORY_REASON = f"{CHAPTER_OVER_STORY_DETAIL}, so there are no credits to skip"
# At "Medium" a lone source publishes only when it reads this file itself (rule 6): chapters, credits text, which reads
# this file's own frames, and season audio's intros (alone 91 useful / 13 wrong / 14 missed on 118 episodes, against
# Plex's own 23 right / 15 wrong). IntroDB takes no duration and TheIntroDB answers the closest cut it has. SkipDB's
# duration match proves the cut, not the segment's edges (three episodes of one show alone covered 20 s of a 97 s
# title sequence, a season of another show ended 5-11 s late on 4 of 4 online cases), so it too waits for a check
# against the file. Markers already on servers never decide alone (rule 7). The previous season's audio stays a hint:
# alone it was 48 useful / 10 wrong / 24 missed (precision 83 %), so it needs a second source.
AGREEMENT_ONLY = SERVER_SOURCES | {
    Source.INTRODB,
    Source.THEINTRODB,
    Source.SKIPDB,
    Source.SEASON_AUDIO_PREVIOUS,
}
SEASON_AUDIO_WITH_SERVER_REASON = (
    "Season audio and a server's own marker agree, but both come from matching audio; needs another source"
)
_NEEDS_ANOTHER_SOURCE = "it needs another source to agree"
_ONLINE_ALONE = "an online answer needs a check against the file"
_SERVER_ALONE = "a server's marker needs another source to agree"
# Why a lone answer from a source that never decides alone (rules 6 and 7) waits for a second one.
_WHY_NOT_ALONE = {
    Source.INTRODB: _ONLINE_ALONE,
    Source.THEINTRODB: _ONLINE_ALONE,
    Source.SKIPDB: _ONLINE_ALONE,
    Source.SEASON_AUDIO: "matching audio needs another source to agree",
    Source.SEASON_AUDIO_PREVIOUS: "matching audio needs another source to agree",
    Source.SERVER_MARKERS: _SERVER_ALONE,
    Source.SERVER_MARKERS_IMPORTED: _SERVER_ALONE,
}
# A stretch at the file's start of 10-20 s is the show's title sequence only when confirmed
# (:func:`decide_short_opening`).
MIN_SHORT_OPENING_MS = 10_000
# Two openings of one season are the same one when they end this close: season audio places the same sound to well under
# a second, and a logo of another length ends elsewhere.
SEASON_OPENING_TOLERANCE_MS = 1_000
MIN_SEASON_OPENINGS = 2
# An online listing can run on past season audio's opening, over the episode's own title card: up to this far it is the
# same opening, and season audio's part of it is safe to skip. Listings that run on for longer hold logos and a scene.
LISTED_PAST_OPENING_MS = 10_000
# How far past a confirmed short opening a listing may run and still be the same opening (:func:`_holds_the_opening`):
# one show's listing ran 13.7 s past, the channel's ident and card included.
HOLDS_OPENING_MS = 15_000
# The reason of a type no source gave a candidate of (not even one failing sanity): nothing to go on.
NO_EVIDENCE_REASON = "no evidence"
# A short opening decided by the season's other episodes (:func:`_season_confirms`); the reason starts with this, so it
# stays confirmed when they are deleted or can't be read (``audio.season``).
SEASON_CONFIRMED_REASON = "two other episodes of the season confirm the opening"
# A short opening decided by a listing that runs on past it (``LISTED_PAST_OPENING_MS``).
LISTED_PAST_REASON = "IntroDB or TheIntroDB lists an opening that runs on a few seconds past the one season audio found"
# A short opening decided by its own frames (``Candidate.shows_name``).
NAME_SHOWN_REASON = "the show's name is on screen during or just after the opening season audio found"
# A short opening decided by where else its sound plays (``DecisionContext.opening_plays_later``), read back by
# ``audio.season``: what the other episodes told stands when they are deleted or can't be read.
PLAYS_LATER_REASON = "two other episodes of the show play the same sound after their opening scene"
# An intro whose every answer is refused only for starting after 35% of the file, and nothing else proves it.
LATE_NEEDS_PROOF_REASON = f"an intro after {LATEST_INTRO_START_PERCENT}% of the file needs a second proof"
# Two answers whose starts and ends are both this close are one answer copied, for a late intro and for a short opening
# (:func:`copied_times`; Watchmen S01E09: IntroDB, SkipDB and Plex's marker are the same wrong scene). The limit sits
# in a clear gap: in a copy of one library's markers.db, 774 IntroDB and SkipDB intro pairs were under 50 ms apart and
# 27 from 50 to 100 ms. An intro in the first ``LATEST_INTRO_START_PERCENT`` of the file that two databases agree on is
# not asked: there such pairs agree with season audio, chapters and Plex's markers about as often as separate answers
# do, and 302 published intros rested on one alone.
COPIED_TIMES_MS = 60
# An intro season audio and another source have, but start or end apart (:func:`_part_both_have`).
SHARED_PART_REASON = "sources disagree on where the titles start or end, so only the part they share counts"


def openings(candidates: Iterable[Candidate], duration_ms: int) -> list[Candidate]:
    """The intros at the very start of a file that are long enough to be the show's titles.

    Args:
        candidates: The file's stored answers.
        duration_ms: Its length.

    Returns:
        Those starting in the first 2 s (``ONLINE_LOGO_BEFORE_MS``) and lasting at least ``MIN_SHORT_OPENING_MS``.
    """
    return [
        c
        for c in candidates
        if c.type is MarkerType.INTRO
        and 0 <= c.start_ms < ONLINE_LOGO_BEFORE_MS
        and resolve_end_ms(c, duration_ms) - c.start_ms >= MIN_SHORT_OPENING_MS
    ]


def vouched_opening_ends_ms(candidates: Iterable[Candidate], duration_ms: int) -> tuple[int, ...]:
    """Where an episode's opening ends when something says it is the show's titles, for the season's other episodes
    (``DecisionContext.season_opening_ends_ms``): IntroDB or TheIntroDB lists it (:func:`listed_opening_ends_ms`), or
    the show's name is on screen in season audio's (``Candidate.shows_name``).

    Args:
        candidates: The episode's stored answers.
        duration_ms: Its length.

    Returns:
        The ends; empty when nothing does.
    """
    found = list(candidates)
    named = tuple(resolve_end_ms(c, duration_ms) for c in openings(found, duration_ms) if c.shows_name)
    return (*listed_opening_ends_ms(found, duration_ms), *named)


def listed_opening_ends_ms(candidates: Iterable[Candidate], duration_ms: int) -> tuple[int, ...]:
    """Where an episode's opening ends, when IntroDB or TheIntroDB lists one.

    Args:
        candidates: The episode's stored answers.
        duration_ms: Its length.

    Returns:
        The ends they give and those of season audio and SkipDB that agree with them; empty when neither lists one.
    """
    found = openings(candidates, duration_ms)
    listed = [c for c in found if c.source in TIMED_ON_ANY_RELEASE]
    return tuple(resolve_end_ms(c, duration_ms) for c in _agreeing_with_a_listed_opening(found, duration_ms) or listed)


def copied_times(first: Candidate, second: Candidate, duration_ms: int) -> bool:
    """Whether two answers have one answer's times (``COPIED_TIMES_MS``)."""
    ends_apart = resolve_end_ms(first, duration_ms) - resolve_end_ms(second, duration_ms)
    return abs(first.start_ms - second.start_ms) <= COPIED_TIMES_MS and abs(ends_apart) <= COPIED_TIMES_MS


def copied_opening(candidates: Iterable[Candidate], duration_ms: int) -> tuple[int, int] | None:
    """The short opening SkipDB lists with the same times as IntroDB or TheIntroDB, season audio finding none.

    People who time an opening on their own differ by some tenths of a second, so one database copied the other and the
    two are one answer (:func:`copied_times`).

    Args:
        candidates: The file's stored answers.
        duration_ms: Its length.

    Returns:
        Its start and end, or None when there is none.
    """
    found = [c for c in openings(candidates, duration_ms) if is_short_opening(c, duration_ms)]
    if any(c.source is Source.SEASON_AUDIO for c in found):
        return None
    listed = [c for c in found if c.source in TIMED_ON_ANY_RELEASE]
    same = (
        c for c in found if c.source is Source.SKIPDB and any(copied_times(c, other, duration_ms) for other in listed)
    )
    return next(((c.start_ms, resolve_end_ms(c, duration_ms)) for c in same), None)


def _agreeing_with_a_listed_opening(found: list[Candidate], duration_ms: int) -> list[Candidate]:
    """The IntroDB and TheIntroDB answers of ``found`` (:func:`openings`) with the season audio and SkipDB ones that
    agree with them; empty when none does.

    The two can lie on either side of 20 s: people time a title sequence to the second (20.0 s), season audio to where
    its sound stops (18.9 s)."""
    listed = [c for c in found if c.source in TIMED_ON_ANY_RELEASE]
    checks = [c for c in found if c.source in (Source.SEASON_AUDIO, Source.SKIPDB)]
    agreeing = [c for c in checks if any(agree(c, o, duration_ms) for o in listed)]
    return [*listed, *agreeing] if agreeing else []


def decide_short_opening(of_type: list[Candidate], ctx: DecisionContext) -> TypeDecision | None:
    """The intro of a file the usual rules leave without one, when its short opening is confirmed.

    Its sound alone doesn't tell a 10-20 s title sequence from the logos and rating cards that open most files, so it
    takes people who timed it: IntroDB or TheIntroDB agreeing with season audio or SkipDB on this episode, listing an
    opening here that runs on a little past season audio's (``LISTED_PAST_OPENING_MS``), or listing ones that end where
    season audio's does for at least two other episodes of the season (the show's name on screen in theirs counts as
    well). Or it takes two other episodes of the show that
    play it after their opening scene (``DecisionContext.opening_plays_later``), or the show's name on screen during it
    (``Candidate.shows_name``). Every other answer of at least 10 s still counts,
    so one that disagrees leaves the type undecided as it would anywhere else. The exception is an opening they list
    here that holds the whole of it and a little more (:func:`_holds_the_opening`, A Real Bug's Life). A copy
    (:func:`copied_opening`) that sounds like no other episode of the season confirms nothing.

    Args:
        of_type: Every intro candidate of the file.
        ctx: The file's context.

    Returns:
        The decision, or None when the opening isn't confirmed or the answers don't decide it.
    """
    if ctx.copied_opening_unheard:
        return None
    found = [c for c in openings(of_type, ctx.duration_ms) if times_problem(c, ctx) is None]
    confirmed = _agreeing_with_a_listed_opening(found, ctx.duration_ms)
    why = ""
    if not confirmed:
        audio = [c for c in found if c.source is Source.SEASON_AUDIO]
        why = SEASON_CONFIRMED_REASON
        confirmed = [c for c in audio if _season_confirms(c, ctx)]
        if not confirmed:
            why = LISTED_PAST_REASON
            confirmed = [c for c in audio if _listed_past(c, found, ctx.duration_ms)]
        if not confirmed and ctx.opening_plays_later:
            why = PLAYS_LATER_REASON
            confirmed = audio
        if not confirmed:
            why = NAME_SHOWN_REASON
            confirmed = [c for c in audio if c.shows_name]
    if not confirmed:
        return None
    logos = [c for c in of_type if c.source in SEASON_AUDIO_SOURCES and is_short_opening(c, ctx.duration_ms)]
    sane = on_file_clock([c for c in of_type if c in found or c not in logos], ctx)
    pool = without_another_releases_intro([*sane, *(c for c in found if all(c is not s for s in sane))], ctx)
    if why and all(is_short_opening(c, ctx.duration_ms) for c in confirmed):
        ends_ms = max(resolve_end_ms(c, ctx.duration_ms) for c in confirmed)
        holding = [c for c in pool if _holds_the_opening(c, ends_ms, ctx.duration_ms)]
        pool = [c for c in pool if all(c is not o for o in holding)]
    decision = decide_type(MarkerType.INTRO, of_type, pool, ctx)
    if decision.status is not DecisionStatus.DECIDED:
        return None
    marker = _ending_where_it_is_heard(decided_marker(decision), of_type, ctx.duration_ms)
    if not any(abs(resolve_end_ms(c, ctx.duration_ms) - marker.end_ms) <= INTRO_END_TOLERANCE_MS for c in confirmed):
        return None
    return replace(decision, markers=(marker,), reason=f"{why}; {decision.reason}" if why else decision.reason)


def _holds_the_opening(listing: Candidate, ends_ms: int, duration_ms: int) -> bool:
    """Whether an IntroDB or TheIntroDB answer is the short opening ending at ``ends_ms`` with a little more: it starts
    before that end and runs on no more than ``HOLDS_OPENING_MS`` past it. From the file's first seconds it has to run
    on past the end tolerance (one that agrees counts as it is); from later on, at the title card after a channel's
    logo, it may also end that much sooner."""
    past_ms = resolve_end_ms(listing, duration_ms) - ends_ms
    least_ms = INTRO_END_TOLERANCE_MS + 1 if listing.start_ms < ONLINE_LOGO_BEFORE_MS else -INTRO_END_TOLERANCE_MS
    return timed_on_any_release(listing) and listing.start_ms < ends_ms and least_ms <= past_ms <= HOLDS_OPENING_MS


def _listed_past(audio: Candidate, found: list[Candidate], duration_ms: int) -> bool:
    end = resolve_end_ms(audio, duration_ms)
    return is_short_opening(audio, duration_ms) and any(
        0 <= resolve_end_ms(c, duration_ms) - end <= LISTED_PAST_OPENING_MS
        for c in found
        if c.source in TIMED_ON_ANY_RELEASE
    )


def _ending_where_it_is_heard(marker: Marker, of_type: list[Candidate], duration_ms: int) -> Marker:
    """A short opening's marker, with season audio's end where SkipDB's agrees with it but comes sooner: the titles are
    still heard in this file (SkipDB ended one at 14 s of 18, another at 8 s of 11)."""
    ends = {source: [resolve_end_ms(c, duration_ms) for c in of_type if c.source is source] for source in Source}
    if marker.end_ms not in ends[Source.SKIPDB]:
        return marker
    heard = [e for e in ends[Source.SEASON_AUDIO] if 0 < e - marker.end_ms <= INTRO_END_TOLERANCE_MS]
    return replace(marker, end_ms=max(heard)) if heard else marker


def without_audio_openings(candidates: Iterable[Candidate], duration_ms: int) -> list[Candidate]:
    """The answers without season audio's (or its previous-season hint's) short opening: a repeated logo as often as a
    title sequence, so until something confirms it (:func:`decide_short_opening`) season audio found nothing.

    Args:
        candidates: The file's stored answers.
        duration_ms: Its length.

    Returns:
        The others, in the order given.
    """
    return [c for c in candidates if not (c.source in SEASON_AUDIO_SOURCES and is_short_opening(c, duration_ms))]


def _season_confirms(candidate: Candidate, ctx: DecisionContext) -> bool:
    end = resolve_end_ms(candidate, ctx.duration_ms)

    def ends_alike(ends: tuple[int, ...]) -> bool:
        return any(abs(end - e) <= SEASON_OPENING_TOLERANCE_MS for e in ends)

    if ends_alike(ctx.confirmed_opening_ends_ms):
        return True
    return sum(ends_alike(ends) for ends in ctx.season_opening_ends_ms) >= MIN_SEASON_OPENINGS


def season_audio_overruled_chapter(reason: str) -> bool:
    """Whether an intro decision's reason says season audio and an independent source decided it over the file's own
    chapter (:func:`_audio_over_chapter`). A kept marker's reason only quotes what today's rules would do."""
    return AUDIO_OVER_CHAPTER_REASON in (reason or "") and not kept_before_rule_change(reason)


def took_start_from_text(reason: str) -> bool:
    """Whether a credits decision's reason says credit text supplied the start of the agreeing answers (rule 4).

    Args:
        reason: The decision's reason.

    Returns:
        True when it carries :data:`TEXT_START_NOTE`.
    """
    return f"; {TEXT_START_NOTE}" in (reason or "")


def _may_decide_alone(candidate: Candidate) -> bool:
    """Whether a candidate's source reads this file well enough to publish alone at "Medium" (rule 6): chapters, credits
    text, and season audio for intros.

    Season audio was only ever measured on intros (its credits were rejected at 54 % precision), so only an intro of it
    decides. SkipDB never does (``AGREEMENT_ONLY``): its lone credits started early on a scale run, some by
    minutes (one episode: 6.7 min of story), and its lone intros missed their edges.
    """
    if candidate.source in AGREEMENT_ONLY:
        return False
    if candidate.source is Source.SEASON_AUDIO:
        return candidate.type is MarkerType.INTRO
    return True


def _decide_from_single_source(mtype: MarkerType, sane: list[Candidate], ctx: DecisionContext) -> TypeDecision:
    """No two independent sources agree. Only a lone, self-consistent group may be published, one that
    checks this file's cut itself (not IntroDB/TheIntroDB, not SkipDB, not the previous season's audio, not markers
    already on servers; season audio only for an intro).

    Any second independent group here stops that when it disagrees, or when it agrees without being able to
    form a cluster (a server's own markers and an importer plugin's copy). The one exception: markers already
    on a server that agree with season audio are no second source (a server's intro detection matches audio too), but
    they don't hold it back either (the file check is used if nothing else is), so season audio
    decides exactly as it would alone and decided_by doesn't name them. Only season audio gets here that way: any
    other source that may decide alone forms a cluster with an agreeing server marker. A group whose own candidates
    don't all agree pairwise contradicts itself. The checked edge comes from the best-ranked candidate, the unchecked
    edge is the safer value across the group's candidates, and decided_by names the sources that supplied either edge.

    Where a second group disagrees, or the group's own candidates give an insane other edge, credit text
    (``WINS_A_DISAGREEMENT``) still decides with its own edges: the file's own frames outrank an online
    answer timed on whichever release. Season audio doesn't: an intro disagreement stays undecided (measured: both sides
    wrong 6/10). A group that contradicts itself, or sources none of which may decide alone, decide nothing.
    """
    ranked = sorted(sane, key=sort_key(ctx))
    groups = sorted({independence_group(c) for c in sane})
    proposal = next((c for c in ranked if _may_decide_alone(c)), None)
    own = [c for c in sane if proposal is not None and independence_group(c) == independence_group(proposal)]
    others = [c for c in sane if proposal is None or independence_group(c) != independence_group(proposal)]
    servers_only_agree = all(c.source in SERVER_SOURCES for c in others) and all(
        agree(o, c, ctx.duration_ms) for o in others for c in own
    )
    if proposal is not None and servers_only_agree:
        if not all(agree(a, b, ctx.duration_ms) for a, b in combinations(own, 2)):
            return no_evidence(mtype, own_marker(proposal, ctx), "source disagrees with itself")
        other_edge, edge_suppliers = safer_other_edge(mtype, own, ctx)
        sources = {proposal.source, *(c.source for c in edge_suppliers)}
        marker = composed_marker(mtype, agree_value(proposal, ctx.duration_ms), other_edge, sources, ctx)
        reason = f"single source ({proposal.source.value})"
        if not marker_is_sane(marker, ctx):
            if proposal.source not in WINS_A_DISAGREEMENT:
                return no_evidence(mtype, own_marker(proposal, ctx), "sources disagree on the other edge")
            marker, reason = own_marker(proposal, ctx), f"{reason}; sources disagree on the other edge"
        return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, reason)
    disagree = any(
        independence_group(a) != independence_group(b) and not agree(a, b, ctx.duration_ms)
        for a, b in combinations(sane, 2)
    )
    if disagree:
        reason = f"sources disagree: {', '.join(map(group_label, groups))}"
        proposal = next((c for c in ranked if c.source in WINS_A_DISAGREEMENT), None)
    elif _only_audio_and_server_markers({c.source for c in sane}):
        reason = SEASON_AUDIO_WITH_SERVER_REASON
    else:
        reason = _lone_answer_reason(mtype, sane, ranked[0])
    if proposal is not None:
        reason = f"single source ({proposal.source.value}); {reason}"
        return TypeDecision(mtype, DecisionStatus.DECIDED, (own_marker(proposal, ctx),), None, reason)
    return no_evidence(mtype, own_marker(ranked[0], ctx), reason)


def _part_both_have(mtype: MarkerType, sane: list[Candidate], ctx: DecisionContext) -> TypeDecision | None:
    """The intro of a file where season audio and another source have the same titles, but start or end them too far
    apart to agree: the part they share, at least ``MIN_SHARED_INTRO_MS`` long, or ``MIN_SHORT_OPENING_MS`` (or
    all of season audio's) with the show's name on screen in season audio's. People leave a cast card or a fade out of
    the titles, and season audio stops where a season's episodes stop sounding alike. Whichever of the two is right,
    what they share lies inside the titles. A server's own marker isn't such a source, and nothing is decided where a
    server has one: with nothing written, that marker stays as it is.

    Args:
        mtype: The marker type (only intros are decided so).
        sane: Its candidates that passed the sanity checks, none agreeing with another independent one.
        ctx: The file's context.

    Returns:
        The decision with the longest such part, or None.
    """
    if mtype is not MarkerType.INTRO:
        return None
    if any(c.source is Source.SERVER_MARKERS for c in sane):
        return None
    shared = []
    for audio in (c for c in sane if c.source is Source.SEASON_AUDIO):
        least_ms = MIN_SHARED_INTRO_MS
        if audio.shows_name:  # a title card can be shorter: then all of it must be listed
            least_ms = min(MIN_SHORT_OPENING_MS, resolve_end_ms(audio, ctx.duration_ms) - audio.start_ms)
        for other in (c for c in sane if independence_group(c) != independence_group(audio)):
            spans = [(c.start_ms, resolve_end_ms(c, ctx.duration_ms)) for c in (audio, other)]
            start, end = max(a for a, _ in spans), min(b for _, b in spans)
            if end - start >= least_ms:
                shared.append((end - start, -ENUM_ORDER[other.source], start, end, other.source))
    if not shared:
        return None
    _length, _order, start, end, source = max(shared)
    marker = composed_marker(mtype, end, start, {Source.SEASON_AUDIO, source}, ctx)
    return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, f"{SHARED_PART_REASON}: {names_of(marker)}")


def _lone_answer_reason(mtype: MarkerType, sane: list[Candidate], best: Candidate) -> str:
    """Why a type nothing disagrees about is still undecided: only one source (or only copies of one) answered.

    Args:
        mtype: The marker type.
        sane: Its candidates that passed the sanity checks.
        best: The best-ranked of them.

    Returns:
        E.g. ``only IntroDB has the intro; an online answer needs a check against the file``, or
        ``only season audio found the intro; matching audio needs another source to agree``.
    """
    sources = sorted({c.source for c in sane}, key=ENUM_ORDER.__getitem__)
    names = " and ".join(dict.fromkeys(REASON_SOURCE_LABELS.get(s, s.value) for s in sources))
    if set(sources) <= READS_THE_FILE:
        found = "found"
    else:
        found = "has" if len(sources) == 1 else "have"
    return f"only {names} {found} the {mtype.value}; {_WHY_NOT_ALONE.get(best.source, _NEEDS_ANOTHER_SOURCE)}"


def _only_audio_and_server_markers(sources: set[Source]) -> bool:
    """Whether the sources are season audio plus markers already on a server and nothing else."""
    return bool(sources <= AUDIO_OR_SERVER and sources & SERVER_SOURCES and sources - SERVER_SOURCES)


def decide_type(
    mtype: MarkerType, of_type: list[Candidate], sane: list[Candidate], ctx: DecisionContext
) -> TypeDecision:
    """One type's decision from its candidates (``of_type``) and those of them read on the file's clock (``sane``,
    :func:`on_file_clock`)."""
    if story_chapters(of_type):
        sane = without_story_chapters(of_type, sane)
        if not sane:
            return TypeDecision(mtype, DecisionStatus.NO_EVIDENCE, (), None, CHAPTER_OVER_STORY_REASON)
    if not sane:
        reason = NO_EVIDENCE_REASON if not of_type else failed_sanity_reason(len(of_type))
        if mtype is MarkerType.INTRO and of_type and refused_only_for_starting_late(of_type, ctx):
            reason = LATE_NEEDS_PROOF_REASON
        return TypeDecision(mtype, DecisionStatus.NO_EVIDENCE, (), None, reason)

    chapters = [c for c in sane if c.source is Source.CHAPTERS]
    others = [c for c in sane if c.source is not Source.CHAPTERS]
    guard_pool = others
    if chapters:
        decision = decide_from_chapters(mtype, chapters, others, ctx)
        # Another chapter of this type can be one side of a contradicting pair (e.g. a second "Intro"
        # chapter that SkipDB agrees with); only the chosen chapter itself is left out.
        chosen = chosen_chapter(chapters, ctx.duration_ms)
        guard_pool = [c for c in sane if c is not chosen]
        if decision.reason == LONG_INTRO_CHAPTER_REASON:
            # A chapter the season says is too long blocks nothing that decides without it, as a credits chapter over
            # story doesn't.
            without = decide_type(mtype, of_type, guard_pool, ctx)
            if without.status is DecisionStatus.DECIDED:
                return without
    elif cliques := agreeing_cliques(sane, mtype, ctx):
        decision = decide_from_cliques(mtype, cliques, ctx)
    else:
        decision = _decide_from_single_source(mtype, sane, ctx)
        if decision.status is not DecisionStatus.DECIDED:
            decision = _part_both_have(mtype, sane, ctx) or decision

    return undone_if_contradicted(decision, sane, guard_pool, ctx)


def undone_if_contradicted(
    decision: TypeDecision, sane: list[Candidate], pool: list[Candidate], ctx: DecisionContext
) -> TypeDecision:
    """The decision, or none where an agreeing pair of ``pool`` contradicts it and no read of this file backs it."""
    if decision.status is not DecisionStatus.DECIDED or rests_on_a_file_read(decided_marker(decision), sane, ctx):
        return decision
    contradicting = contradicting_groups(decided_marker(decision), pool, ctx)
    if not contradicting:
        return decision
    reason = f"{RESULT_CONTRADICTED}: {', '.join(group_label(g) for g in contradicting)}"
    return no_evidence(decision.type, decided_marker(decision), reason)
