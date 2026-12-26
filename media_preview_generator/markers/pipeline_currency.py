"""What keeps a stored decision: what is carried over, what changed and what is stale."""

from __future__ import annotations

from collections.abc import Mapping

from .carry_over import ReadNow, carry_over, is_carried_over, previous_decisions
from .decide import (
    DECIDE_RULES,
    DECIDE_RULES_VERSION,
    INTRO_RECAP_OVERLAP_REASON,
    keep_published,
    rests_on_a_disagreement,
)
from .decide_agreement import AUDIO_OR_SERVER
from .decide_model import DecisionStatus, TypeDecision, kept_before_rule_change
from .decide_sources import without_audio_openings
from .missing import gone_now
from .models import SERVER_SOURCES, STALE_SERVER_MARKERS_DETAIL, Candidate, MarkerType, Source
from .pipeline_context import ONLINE_LABELS, LocalDetectorSpec, PipelineContext
from .pipeline_facts import Owning, answer_from_another_version, answered_at_this_version, decision_order, rests_only_on
from .pipeline_item import ItemServers
from .pipeline_lookups import PARSER_VERSIONS
from .store import MarkerStore
from .store_rows import DecisionRow, EvidenceRow, FileRecord, PreviousDecision

CHAPTERS_AND_SERVERS = frozenset({Source.CHAPTERS.value, *(s.value for s in SERVER_SOURCES)})
# An intro season audio decided alone (with the previous season's hint, or beside agreeing server markers): an online
# answer may still disagree and send it to review, so the sources keep being asked on their schedule.
_SEASON_AUDIO_AND_SERVERS = frozenset(s.value for s in AUDIO_OR_SERVER)


def carry_over_decisions(
    ctx: PipelineContext,
    rec: FileRecord,
    servers: ItemServers,
    owners: list[Owning],
    decisions: dict[MarkerType, TypeDecision],
) -> dict[MarkerType, TypeDecision]:
    """The file's final decisions with the carry-over (``carry_over``): a type no source answered
    for keeps what the file it replaced had decided, at the same length, unless only content detectors that read this
    file now decided it. The servers' item ids are asked only when a type has no evidence (publishing asks them next
    anyway); a server that can't name the item, or a replaced file's disk that can't tell, leaves a marker carried
    before as it is."""

    def previous(wanted: frozenset[MarkerType]) -> dict[MarkerType, PreviousDecision | None]:
        item_ids = {owner.config.id: servers.item_id(owner) for owner in owners}
        items = [(server_id, item_id) for server_id, item_id in item_ids.items() if item_id]
        configs = list(ctx.registry.configs())
        return previous_decisions(
            ctx.store,
            rec,
            items,
            wanted=wanted,
            gone=lambda other: gone_now(other, configs),
            items_known=len(items) == len(item_ids),
        )

    return carry_over(
        decisions,
        rec.duration_ms or 0,
        previous,
        kept=ctx.store.get_markers(rec.id),
        enabled=decision_order(ctx.settings),
        read_by=lambda mtype: _content_read_by(ctx, rec, mtype),
    )


def _content_read_by(ctx: PipelineContext, rec: FileRecord, mtype: MarkerType) -> dict[str, ReadNow]:
    """The local detectors of a type whose stored answer is today's verdict on the file (``_read_now``), per source
    their answers are stored under, with the version they read it at (the carry-over's ``read_by``)."""
    return {
        source.value: ReadNow(spec.answer_version(rec, ctx), spec.version_step)
        for spec in _read_now(ctx, rec, mtype)
        for source in spec.stored_sources
    }


def _read_now(ctx: PipelineContext, rec: FileRecord, mtype: MarkerType) -> list[LocalDetectorSpec]:
    """The local detectors of a type whose stored answer is today's verdict on the file: read at their version now,
    with something to compare it with (``LocalDetectorSpec.compared``), and not out of date (``LocalDetectorSpec.due``).
    An answer that is due and whose read again failed this time (the detector unavailable, a cancel) is an older
    verdict: season audio's "nothing" from before a sibling was fingerprinted counts for nothing, though "compared"
    asked now would say it had one."""
    return [
        spec
        for spec in ctx.local_detectors
        if mtype in spec.types
        and answered_at_this_version(ctx, rec, spec.source)
        and spec.has_compared(rec, ctx)
        and not spec.is_due(rec, ctx)
    ]


def keep_published_before_rule_change(
    ctx: PipelineContext, rec: FileRecord, decisions: dict[MarkerType, TypeDecision]
) -> dict[MarkerType, TypeDecision]:
    """The file's decisions with a marker published before the decision rules changed kept where today's rules leave
    its type without a marker (``decide.keep_published``): a rule change alone never takes a marker
    off the servers; new or changed evidence can, and so can a detector that read the file and found nothing to agree
    with a marker resting only on sources that never decide alone (below).

    A type is looked at when its stored decision is decided with a marker of ours, and either it was kept this way
    before, or the file was last decided under older rules (``DECIDE_RULES`` in ``version_reruns``) and a server was
    sent that marker (its type and start in a publish state). Only answers of the sources turned on count; the new or
    changed ones are those not stored when the job's first stage of the file began (``_answers_before``), so an answer
    only stored again (a forced run, a parser's new version) is no news. A locked type is always decided (``decide``),
    and a marker carried over from a replaced file rests on no source, so neither is ever kept here. The local detectors
    of the type whose stored answer is today's verdict on the file (``_read_now``: at their version now, with something
    to compare it with, not due) go with it (``read_by``): a lone online answer isn't kept once one of them read the
    file without an answer agreeing with it. Season audio with no other episode to match finds nothing whatever the file
    holds, so it doesn't count. A recap today's intro took the place of isn't kept: it would lie over that intro.
    """
    undecided = [
        t
        for t, d in decisions.items()
        if d.status is DecisionStatus.NO_EVIDENCE and not _intro_took_its_place(t, decisions)
    ]
    if not undecided:
        return decisions
    stored = ctx.store.get_decisions(rec.id)
    markers = ctx.store.get_markers(rec.id)
    older_rules = ctx.store.version_rerun(rec.id, DECIDE_RULES) != DECIDE_RULES_VERSION
    sent: set[tuple[MarkerType, int]] | None = None
    answers: list[tuple[Candidate, tuple]] | None = None
    known = ctx._answers_before.get(rec.canonical_path, frozenset())
    out = dict(decisions)
    for mtype in undecided:
        row, spans = stored.get(mtype), markers.get(mtype, ())
        # Keeping a published answer is a rule of the start (one span); a type with several sections isn't re-kept.
        if row is None or row.status is not DecisionStatus.DECIDED or len(spans) != 1:
            continue
        marker = spans[0]
        if not kept_before_rule_change(row.reason):
            if not older_rules:
                continue
            if sent is None:
                sent = {(m.type, m.start_ms) for state in ctx.store.publish_states(rec.id) for m in state.markers}
            if (mtype, marker.start_ms) not in sent:
                continue
        if answers is None:
            answers = _answers_now(ctx, rec)
            if _season_audio_is_current(ctx, rec):
                # A short opening it found again is no answer (``decide`` counts it as none): it keeps no logo an older
                # version published, and is no news against another marker. One held from before Redo still is.
                stands = without_audio_openings([c for c, _key in answers], rec.duration_ms or 0)
                answers = [(c, key) for c, key in answers if c in stands]
        of_type = [(c, key) for c, key in answers if c.type is mtype]
        out[mtype] = keep_published(
            decisions[mtype],
            marker,
            candidates=[c for c, _key in of_type],
            changed=[c for c, key in of_type if key not in known],
            duration_ms=rec.duration_ms or 0,
            read_by=[spec.source for spec in _read_now(ctx, rec, mtype)],
            told_by_others=row.told_by_others,
        )
    return out


def _intro_took_its_place(mtype: MarkerType, decisions: Mapping[MarkerType, TypeDecision]) -> bool:
    """Whether this is a recap left undecided because it overlaps an intro that is decided."""
    intro = decisions.get(MarkerType.INTRO)
    return (
        mtype is MarkerType.RECAP
        and decisions[mtype].reason == INTRO_RECAP_OVERLAP_REASON
        and intro is not None
        and intro.status is DecisionStatus.DECIDED
    )


def _season_audio_is_current(ctx: PipelineContext, rec: FileRecord) -> bool:
    """Whether season audio's stored answer is from its version now, not an older one an upgrade holds until Redo."""
    return any(
        spec.source is Source.SEASON_AUDIO
        and ctx.store.evidence_version(rec.id, spec.source) == spec.answer_version(rec, ctx)
        for spec in ctx.local_detectors
    )


def row_answer_key(row: EvidenceRow) -> tuple:
    """What one stored answer says, whenever it was stored."""
    return (row.source, row.origin, row.type, row.start_ms, row.end_ms)


def _answers_now(ctx: PipelineContext, rec: FileRecord) -> list[tuple[Candidate, tuple]]:
    """The file's stored answers from the sources turned on, each with its ``row_answer_key``; a server's marker made
    for an earlier file (``Candidate.stale``) left out, as ``decide`` leaves it out. Credit text's answer that a credits
    chapter sits on story (``chapter_over_story``) stays in: it speaks against a marker published from that chapter."""
    enabled = set(decision_order(ctx.settings))
    return [
        (Candidate(row.type, row.start_ms, row.end_ms, row.source), row_answer_key(row))
        for row in ctx.store.evidence_rows(rec.id)
        if row.type is not None
        and row.start_ms is not None
        and row.source.value in enabled
        and row.detail != STALE_SERVER_MARKERS_DETAIL
    ]


def decisions_changed(
    store: MarkerStore,
    file_id: int,
    stored: Mapping[MarkerType, DecisionRow],
    decisions: dict[MarkerType, TypeDecision],
    fingerprint: str,
) -> bool:
    """Whether saving would change anything (``decided_at`` and marker times then mean "last changed")."""
    markers = store.get_markers(file_id)
    for mtype, d in decisions.items():
        row = stored.get(mtype)
        proposed = (d.proposed.start_ms, d.proposed.end_ms) if d.proposed else (None, None)
        if row is None or (
            row.status,
            row.reason,
            (row.proposed_start_ms, row.proposed_end_ms),
            row.told_by_others,
        ) != (d.status, d.reason, proposed, d.told_by_others):
            return True
        if row.settings_fingerprint != fingerprint:
            return True
        current = markers.get(mtype, ())
        if any(m.locked for m in current):
            continue
        if current != (d.markers if d.status is DecisionStatus.DECIDED else ()):
            return True
    return False


def decided_beyond_chapters(decision: TypeDecision) -> bool:
    """Decided, and not by chapters alone nor by season audio alone (:func:`_needs_another_source`): two agreeing
    sources may still veto a chapter. A marker carried over from a replaced file stands only until the file has evidence
    of its own.

    A chapter or season audio answer that markers already on servers shortened or confirmed still stands alone: server
    markers never decide on their own (rule 7).
    """
    if decision.status is not DecisionStatus.DECIDED or any(is_carried_over(m) for m in decision.markers):
        return False
    return not (rests_only_on(decision, CHAPTERS_AND_SERVERS) or _needs_another_source(decision))


def _needs_another_source(decision: TypeDecision) -> bool:
    """Whether season audio decided a type alone, where one disagreeing source takes it back, or sources that disagree
    left only what they have in common, where one more source can give the whole of it."""
    return rests_only_on(decision, _SEASON_AUDIO_AND_SERVERS) or rests_on_a_disagreement(decision.reason)


def all_decided(decisions: dict[MarkerType, TypeDecision], types: frozenset[MarkerType]) -> bool:
    return all(decided_beyond_chapters(decisions[t]) for t in types)


def only_confirming_chapters(decisions: dict[MarkerType, TypeDecision], types: frozenset[MarkerType]) -> bool:
    """Every type is decided and some only by chapters, so the search goes on only to let sources contradict them.

    A type that :func:`_needs_another_source` isn't: TheIntroDB is asked for it on its usual schedule, like every online
    source.
    """
    return (
        all(decisions[t].status is DecisionStatus.DECIDED for t in types)
        and not all_decided(decisions, types)
        and not any(_needs_another_source(decisions[t]) for t in types)
    )


def stale_evidence(ctx: PipelineContext, rec: FileRecord, source: Source) -> bool:
    """Whether stored evidence of an online source or a local detector was made by an older parser or detector
    version, so it is derived again. (Markers on servers are always visited; ``server_markers_due`` checks their
    reader version per server.)"""
    if source in ONLINE_LABELS:
        stored = ctx.store.evidence_fetched_at(rec.id, source) is not None
        return stored and ctx.store.evidence_version(rec.id, source) != PARSER_VERSIONS[source]
    return any(answer_from_another_version(ctx, rec, spec) for spec in ctx.local_detectors if spec.source is source)


def refreshing(ctx: PipelineContext, path: str, source: Source) -> bool:
    """Whether a forced run still has to ask ``source`` again for this file."""
    return ctx.force and source not in ctx._refreshed.get(path, ())


def mark_refreshed(ctx: PipelineContext, path: str, source: Source) -> None:
    if ctx.force:
        ctx._refreshed.setdefault(path, set()).add(source)
