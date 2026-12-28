"""Whether a local detector has to run for a file, and running it."""

from __future__ import annotations

import os
from collections.abc import Callable

from loguru import logger

from ..marker_types import MarkerType, Source
from .decide import rests_on_a_disagreement, rests_on_an_intro_chapter
from .decide_model import DecisionStatus, TypeDecision
from .pipeline_context import DetectorUnavailableError, LocalDetectorSpec, PipelineContext
from .pipeline_currency import CHAPTERS_AND_SERVERS
from .pipeline_facts import answer_counts_as_current, answer_from_another_version, rests_only_on
from .store_rows import FileRecord


def _detector_due(ctx: PipelineContext, rec: FileRecord, spec: LocalDetectorSpec) -> bool:
    """Whether a detector's stored answer is missing, from another version, or out of date by its own ``due``."""
    if not all(answer_counts_as_current(ctx, rec, spec, source) for source in spec.stored_sources):
        return True
    return spec.is_due(rec, ctx)


def _rests_on_detector(
    spec: LocalDetectorSpec, decisions: dict[MarkerType, TypeDecision], wanted: frozenset[MarkerType]
) -> bool:
    """Whether a decided type's marker was decided with this detector's own answer (a user's lock never counts).

    Such a decision can change when the answer does (season audio: a 1/1 match made before the rest of the season
    arrived), so a due answer is asked again even though the type is decided.
    """
    answers = {source.value for source in spec.stored_sources}
    return any(
        decisions[t].status is DecisionStatus.DECIDED
        and any(not marker.locked and not answers.isdisjoint(marker.decided_by) for marker in decisions[t].markers)
        for t in wanted
    )


def detector_pending(
    ctx: PipelineContext,
    rec: FileRecord,
    spec: LocalDetectorSpec,
    decisions: dict[MarkerType, TypeDecision],
    types: frozenset[MarkerType],
    *,
    refresh: bool,
) -> bool:
    """Whether a detector has to run at its source now.

    A forced run runs it once per file, and again (on the worker after the checking thread ran it) only when its answer
    is due. A normal run runs it when its stored answer is from another version, even for decided types (like an older
    parser's answer), or when its answer is due and a type it can decide is still undecided, holds only what its
    disagreeing sources have in common, or was decided with that answer, or (``reads_every_answer``) whoever decided it,
    unless the user locked it. A read that only checks a decided file isn't asked again once it failed on the file as it
    is now (``failed_here``).
    """
    wanted = spec.types & types
    if spec.reads_every_answer:
        wanted = frozenset(t for t in wanted if not decisions[t].is_locked)
    if not wanted:
        return False
    if refresh or answer_from_another_version(ctx, rec, spec):
        return True
    asks = (
        ctx.force
        or any(
            decisions[t].status is not DecisionStatus.DECIDED or rests_on_a_disagreement(decisions[t].notes)
            for t in wanted
        )
        or _rests_on_detector(spec, decisions, wanted)
        or (
            spec.reads_every_answer
            # The decision stands without the answer: a file the detector failed on isn't read again for it.
            and not spec.has_failed(rec, ctx)
        )
        or (
            spec.listing_unheard is not None
            and any(rests_on_an_intro_chapter(decisions[t]) for t in wanted)
            and not spec.has_failed(rec, ctx)
            and spec.listing_unheard(rec, ctx)
        )
    )
    return asks and _detector_due(ctx, rec, spec)


def _decided_by_chapters_alone(decision: TypeDecision) -> bool:
    """Decided by chapters (markers already on servers may have confirmed or shortened it), not locked."""
    return bool(decision.markers) and not decision.is_locked and rests_only_on(decision, CHAPTERS_AND_SERVERS)


def decided_with_a_due_answer(
    ctx: PipelineContext,
    rec: FileRecord,
    source: Source,
    decisions: dict[MarkerType, TypeDecision],
    types: frozenset[MarkerType],
) -> bool:
    """Whether a detector at ``source`` has to read the file again: a type was decided with its answer and that answer
    is due, or it reads every answer (``reads_every_answer``) of a type that isn't locked, and its answer is due."""
    return any(
        spec.source is source
        and (
            _rests_on_detector(spec, decisions, spec.types & types)
            or _reads_every_answer(ctx, rec, spec, decisions, types)
        )
        and _detector_due(ctx, rec, spec)
        for spec in ctx.local_detectors
    )


def _reads_every_answer(
    ctx: PipelineContext,
    rec: FileRecord,
    spec: LocalDetectorSpec,
    decisions: dict[MarkerType, TypeDecision],
    types: frozenset[MarkerType],
) -> bool:
    """Whether a detector that reads every answer (``reads_every_answer``) reads this file: one of its types is not the
    user's lock, and the detector didn't fail on the file as it is now."""
    return (
        spec.reads_every_answer
        and any(not decisions[t].is_locked for t in spec.types & types)
        and not spec.has_failed(rec, ctx)
    )


def only_checks(
    spec: LocalDetectorSpec, decisions: dict[MarkerType, TypeDecision], types: frozenset[MarkerType]
) -> bool:
    """Whether a detector that reads every answer (``reads_every_answer``) reads this file only to check it: each of its
    types is decided by other sources, not by its own answer, by chapters alone (it moves their start) or by the
    user."""
    wanted = spec.types & types
    return bool(wanted) and all(
        decisions[t].status is DecisionStatus.DECIDED
        and not _decided_by_chapters_alone(decisions[t])
        and not _rests_on_detector(spec, decisions, frozenset({t}))
        and not decisions[t].is_locked
        for t in wanted
    )


def only_readers_of_decided(
    pending: list[LocalDetectorSpec], decisions: dict[MarkerType, TypeDecision], types: frozenset[MarkerType]
) -> bool:
    """Whether every detector left to run reads every answer (``reads_every_answer``) and each type it reads is already
    decided, so the file can be published before the read (once the remaining sources leave it decided)."""
    return all(
        spec.reads_every_answer and all(decisions[t].status is DecisionStatus.DECIDED for t in spec.types & types)
        for spec in pending
    )


def detector_needs_worker(ctx: PipelineContext, rec: FileRecord, spec: LocalDetectorSpec) -> bool:
    return spec.needs_worker is None or spec.needs_worker(rec, ctx)


def run_detector(
    ctx: PipelineContext,
    rec: FileRecord,
    spec: LocalDetectorSpec,
    *,
    gpu: str | None,
    gpu_device_path: str | None,
    phase: Callable[[str], None],
    cancel_check: Callable[[], bool] | None,
    pause_check: Callable[[], bool] | None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    gpu_worker: bool = False,
    progress_callback: Callable[..., None] | None = None,
) -> DetectorUnavailableError | None:
    """Run one detector and store its answer under each of its sources with its version, and its basis when it gave one,
    in one transaction.

    Anything but ``DetectorUnavailableError`` propagates, so a GPU error reaches the worker's CPU fallback.

    Returns:
        None once the answer is stored; the error saying why there was none when the detector couldn't answer this
        time (its ``this_file`` tells a failed read of the file from anything else).
    """
    try:
        answer = spec.detect(
            rec,
            ctx=ctx,
            gpu=gpu,
            gpu_device_path=gpu_device_path,
            phase_callback=phase,
            cancel_check=cancel_check,
            pause_check=pause_check,
            ffmpeg_threads=ffmpeg_threads,
            fallback_callback=fallback_callback,
            gpu_worker=gpu_worker,
            progress_callback=progress_callback,
        )
        found = list(answer.candidates)
    except DetectorUnavailableError as exc:
        logger.info(
            "{} had no answer for {} this time: {}", spec.source.value, os.path.basename(rec.canonical_path), exc
        )
        return exc
    stray = [c for c in found if c.source not in spec.stored_sources]
    if stray:
        logger.warning("{} returned candidates for sources it doesn't store: {}", spec.source.value, stray)
    ctx.store.replace_detector_answer(
        rec.id,
        {source: [c for c in found if c.source is source] for source in spec.stored_sources},
        version=spec.answer_version(rec, ctx),
        run=(spec.source, answer.signature),
        steps=answer.steps,
    )
    return None
