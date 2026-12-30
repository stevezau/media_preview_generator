"""Season step: the v3 matcher over a season's episodes, and the season's intro chapters.

A season group is the episodes of a file's season with the same season number in their names, at most the 40 nearest
by episode number (a flat folder can hold hundreds). The season is the file's folder and, in a library spread over
several disks, the same show's folders for that season on the others (``season_folders``). Fingerprinting needs a
worker (CPU ffmpeg): the first episode of a group to get one fingerprints every member that has
none, so the rest of the season matches from cached fingerprints on the checking threads. An episode alone in its group
(a new season's first weekly release) matches against up to four cached episodes of the previous season; that answer is
a hint (``Source.SEASON_AUDIO_PREVIOUS``). Neither decides alone.

The matcher's clusters are walked with guards against a network ident or a cold-open music bed ahead of the title card
(``season_matching.FILE_START_S``); the end-picture check among them decodes video, on a worker, and its shares are
cached.
"""

from __future__ import annotations

import functools
import json
import os
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, NamedTuple, cast

import numpy as np
from loguru import logger

from ...filesystem import disk_identity
from ...marker_types import SEASON_AUDIO_SOURCES, Candidate, MarkerType, Source
from ...media.ffprobe import ProbeStalledError
from ...shutdown import is_shutting_down
from ...subprocesses.freeze import Freeze
from ..changes import Step
from ..credits import frames
from ..decide_model import is_short_opening, season_support_label
from ..progress import StepProgress, WorkerProgress, one_of
from . import end_picture, season_files, title_pictures, title_text
from .fingerprint import (
    FingerprintBusyError,
    FingerprintError,
    FingerprintHeldError,
    FingerprintSkippedError,
    FingerprintStartError,
    cached_fingerprint,
    chromaprint_ffmpeg,
    ensure_fingerprint,
    has_cached_fingerprint,
)
from .matcher import IntroCandidate, IntroSegment, Run
from .season_clock import in_own_time, in_own_times
from .season_files import folder_video, log_once_in_a_while, same_season, season_and_episode
from .season_known import OPENING_PICTURES, compared_by_pictures, known_titles, show_names
from .season_listed import (
    COMPLETED,
    NAME_READ_FURTHER_S,
    ToRead,
    completed_opening,
    contradicted_since,
    contradicting_listing,
    frames_to_read,
    listed_longer,
    listed_now,
    listed_titles,
    looked_for_with,
    pictured_openings,
)
from .season_matching import season_intro, slow_to_match
from .season_members import (
    INTRO_PICTURES,
    OTHER_SEASONS,
    SeasonView,
    StoredRun,
    cached_points,
    current_record,
    enabled_evidence,
    files_of_the_season_before,
    fingerprint_failed_lately,
    frame_rate_of,
    frame_rate_unread,
    intro_pictures,
    member_record,
    record_fingerprint_failure,
    season_intro_chapter_limit,
    season_intros,
    season_signature,
    season_view,
    stored_pictures,
    stored_run,
    with_other_seasons,
)
from .season_openings import (
    KEEP_STORED_TIMES_MS,
    listed_spots,
    listened_mark,
    on_the_grid,
    season_audio_listing_unheard,
)
from .season_pairs import (
    EndPictures,
    EndPictureUncheckedError,
    Matching,
    RetimedUnmadeError,
    SlowPairError,
    cached_retimed,
    cached_runs,
    match_season,
)
from .season_titles import (
    CARD_STAYS_S,
    LATER_TITLES_WITHIN_S,
    MAX_LATER_TITLES_READ,
    PIECE_END_TOLERANCE_S,
    PIECE_NAME_BEFORE_S,
    titles_to_their_card,
)

if TYPE_CHECKING:
    from ..pipeline_context import DetectorAnswer, LocalDetectorSpec, PipelineContext
    from ..store_rows import FileRecord

# How long before the earliest of the season's other intros starts, and after the last ends, this episode's pictures
# are read to look for them.
PICTURED_AROUND_S = 60.0
OPENING_RETRY = timedelta(days=1)
# Pairs a checking thread matches for one episode's pick: one episode's worth (its own 39 at most, and a few more). The
# quorum of a second opening asks for other episodes' pairs, up to all of the group's; more than this is a worker's job,
# and the pairs it caches serve every sibling's check after it.
MAX_INLINE_NEW_PAIRS = season_files.MAX_GROUP_EPISODES


def season_audio_due(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether the season's files or their fingerprints changed since this episode's answer, the show's other seasons or
    the times listed online did since one that found no titles, or its frames couldn't be read a day ago or more (asked
    once per run).

    Args:
        rec: The episode.
        ctx: The job's context.

    Returns:
        True when the detector should run again; False while a folder of the season's disks can't be read (the stored
        answer stands: a season read without that disk would be another one, and read again once it is back).
    """
    view = season_view(ctx, rec.canonical_path)
    current = view.signature(rec.canonical_path)
    if view.unreadable:
        folders = ", ".join(sorted(view.unreadable))
        log_once_in_a_while(folders, "Season audio waits for {} to be read again", folders)
        return False
    stored, listened, _reads, failed_at = stored_run(ctx, rec)
    if failed_at and ctx.now().timestamp() - int(failed_at) >= OPENING_RETRY.total_seconds():
        return True
    of_the_season, asked, of_the_others = stored.partition(OTHER_SEASONS)
    if asked and of_the_season == current:
        completed = of_the_others == COMPLETED
        current = with_other_seasons(current, COMPLETED if completed else looked_for_with(ctx, rec, view))
    if stored == current:
        return _listened_since(ctx, rec, view, listened) or (not failed_at and contradicted_since(ctx, rec))
    if ctx.force:
        return True
    # A run by an earlier version of this detector over the same season files is held like its answer, whose version
    # says whether a redo reads it again (``pipeline_facts.answer_counts_as_current``).
    return not any(
        view.signature(rec.canonical_path, version=v) == of_the_season
        for v in range(1, season_files.SEASON_AUDIO_VERSION)
    )


def _listened_since(ctx: PipelineContext, rec: FileRecord, view: SeasonView, listened: str | None) -> bool:
    """Whether what is listed to listen to changed since the answer. One made before anything was listened to (None)
    is only due on a forced run: an upgrade never redoes finished files by itself, and its version is older, so a redo
    reads it for that."""
    if listened is None:
        return ctx.force and bool(listed_spots(ctx, rec))
    return listened != listened_mark(ctx, rec, view)


def season_audio_needs_worker(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether this episode's season audio has to run on a worker.

    It does while an episode of the group (this one included) still needs ffmpeg or ffprobe (a sibling's frame rate
    included; this episode's own is read here, inline like its own probe, when it was stored before frame rates were
    read), while a file at another frame rate than the group has no retimed fingerprint yet (:class:`SeasonClock`),
    while a pair not matched yet is too slow for a checking thread (:func:`slow_to_match`: long constant stretches in
    both openings that don't provably rule out an intro) — one of this episode's, one that tells a file at another
    frame rate which speed its audio plays at (:func:`clock_by_audio`, pairs of other episodes included), or one of
    other episodes that the quorum of a second opening asks for (:func:`matcher.meets_opening_quorum`).

    It does while a stretch where an intro is listed isn't fingerprinted (:func:`listed_spots`).

    It does while the season step would meet a cluster starting in the first 30 s whose end picture isn't checked yet,
    or answer with a short opening whose frames weren't read for the show's name (decoding is a worker's job). That last
    question is the season step itself, run here with the end-picture check reading only markers.db: the pairs it
    matches are cached for the detector, whichever thread it then runs on. Otherwise matching is cheap enough to run
    inline. A sibling ffmpeg or ffprobe failed on lately doesn't count: the step leaves it out, or keeps it at an
    unknown speed.

    Args:
        rec: The episode.
        ctx: The job's context.

    Returns:
        True when the detector has to run on a worker.
    """
    view = season_view(ctx, rec.canonical_path)
    if view.unreadable:
        return False  # not due (season_audio_due)
    group = view.group()
    fingerprinted: dict[str, tuple[FileRecord, np.ndarray]] = {}
    for path in group.episodes:
        stored = ctx.store.get_file(path)
        if stored is None:
            return True
        if disk_identity(path) != (stored.size, stored.mtime_ns):
            continue
        cached = cached_points(ctx, stored)
        if cached is None:
            if path != rec.canonical_path and fingerprint_failed_lately(ctx, stored):
                continue
            return True
        if path != rec.canonical_path and frame_rate_unread(ctx, stored):
            return True
        fingerprinted[path] = (stored, cached)
    if rec.canonical_path not in fingerprinted:
        return False
    if own_spots := listed_spots(ctx, rec):
        stretches = [(rec, own_spots)]
        stretches += [(m, listed_spots(ctx, m)) for path, (m, _) in fingerprinted.items() if path != rec.canonical_path]
        if any(
            not has_cached_fingerprint(ctx.store, member, span_s=span)
            and not (member.id != rec.id and fingerprint_failed_lately(ctx, member, span))
            for member, spots in stretches
            for span in spots
        ):
            return True
    # Read here, inline as the file's own probe is, so the speed matched at is the one the detector will match at. A
    # rate left unread (ffprobes stuck on earlier files) is read on a worker, not guessed at here.
    frame_rate_of(ctx, rec)
    if frame_rate_unread(ctx, rec):
        return True
    records = {path: member for path, (member, _) in fingerprinted.items()}
    points = {path: cached for path, (_, cached) in fingerprinted.items()}
    previous_files = files_of_the_season_before(view)
    if view.unreadable:
        return False  # not due (season_audio_due)
    try:
        matching = match_season(
            ctx,
            rec,
            records,
            points,
            group_size=len(group.episodes),
            previous_files=previous_files,
            retimed=functools.partial(cached_retimed, ctx, rec),
            inline=True,
        )
    except (RetimedUnmadeError, SlowPairError):
        return True
    if matching is None:
        return False
    target = rec.canonical_path
    pairs = [(path, target) if path < target and not matching.previous else (target, path) for path in matching.files]
    if any(
        ctx.store.get_season_pair(records[first].id, records[second].id, matching.clock.pair_version(first, second))
        is None
        and slow_to_match(matching.points[first], matching.points[second])
        for first, second in pairs
        if first != second
    ):
        return True
    try:
        segment = _intro(ctx, target, matching, records, EndPictures(ctx, rec, records, decode=False), inline=True)
    except (EndPictureUncheckedError, SlowPairError):
        return True
    except end_picture.CheckUnavailableError:
        return False  # this episode's own file couldn't be read lately: the detector gives up without decoding
    segment, _of_the_others = completed_opening(ctx, rec, view, matching, points[target], segment)
    before = _names_read_before(ctx, rec)
    contradicted = None
    if segment is not None:
        found = _with_stored_times(ctx, rec, _candidate(segment, 1, matching.source))
        if (longer := listed_longer(ctx, rec, segment, found)) is not None:
            read = _read_of(longer, before)
            if read is None or ctx.force:
                return True
            if read.shown.alone or longer.titles(read.shown) != segment:
                return False
            before.append(_unnamed(found))
        elif (contradicted := contradicting_listing(ctx, rec, segment, found)) is not None:
            read = _read_of(contradicted, before)
            if read is None or ctx.force:
                return True
            if contradicted.titles(read.shown) is not None:
                return False
        elif _is_unread_opening(ctx, rec, found):
            return True
        elif _shown_in_opening_before(ctx, rec, found) is not False:
            return False
        else:
            before.append(_unnamed(found))
    if matching.previous:
        return False
    to_read, _signature_of_the_others = frames_to_read(ctx, rec, view, points, heard=contradicted is not None)
    card = False
    for wanted in to_read:
        read = _read_of(wanted, before)
        if read is None or ctx.force:
            return True
        if wanted.titles(read.shown) is not None:
            if not wanted.listed:
                return False
            card = not wanted.late
            break
    found_now = [] if segment is None else [replace(found, shows_name=False)]
    if not _pictures_can_tell(ctx, rec, found_now):
        return False
    pictures = EndPictures(ctx, rec, records, decode=False)
    if _pictures_wanted(ctx, rec, pictures.failed_lately) is not None:
        return True
    return not card and any(_read_of(wanted, before) is None for wanted in _beside_shared_pictures(ctx, rec))


def _intro(
    ctx: PipelineContext,
    target: str,
    matching: Matching,
    records: dict[str, FileRecord],
    end_pictures: EndPictures,
    *,
    inline: bool = False,
) -> IntroSegment | None:
    """:func:`season_intro` on the matching's points, pairs cached in markers.db; the answer, and each end picture
    checked, in the files' own seconds.

    Each pair is read from markers.db once per call.

    Raises:
        SlowPairError: ``inline``, and a pair the walk asks for (other episodes' pairs included, for the quorum of a
            second opening) isn't cached yet and is too slow for a checking thread, or more than
            ``MAX_INLINE_NEW_PAIRS`` pairs aren't cached yet.
    """
    points, clock = matching.points, matching.clock
    read: dict[tuple[str, str], list[Run]] = {}
    matched_here = 0

    def before_match() -> None:
        nonlocal matched_here
        matched_here += 1
        if inline and matched_here > MAX_INLINE_NEW_PAIRS:
            raise SlowPairError(f"more than {MAX_INLINE_NEW_PAIRS} pairs to match")

    def runs_between(first: str, second: str) -> list[Run]:
        if (first, second) not in read:
            read[(first, second)] = cached_runs(
                ctx,
                records,
                first,
                second,
                points[first],
                points[second],
                clock.pair_version(first, second),
                inline=inline,
                before_match=before_match,
            )
        return read[(first, second)]

    def card_end_s(candidate: IntroCandidate) -> float | None:
        end_s = end_pictures.card_end_s(in_own_times(candidate, target, clock.factors))
        return None if end_s is None else end_s / clock.factors.get(target, 1.0)

    segment = season_intro(
        target,
        matching.files,
        points,
        runs_between,
        end_picture_passes=lambda candidate: end_pictures(in_own_times(candidate, target, clock.factors)),
        card_end_s=card_end_s,
    )
    return None if segment is None else in_own_time(segment, clock.factors.get(target))


def _is_unread_opening(ctx: PipelineContext, rec: FileRecord, found: Candidate) -> bool:
    """Whether season audio's answer is a short opening whose frames have to be read for the show's name
    (:mod:`.title_text`): never read by this version, or a re-detect is forced."""
    if found.source is not Source.SEASON_AUDIO or not is_short_opening(found, rec.duration_ms or 0):
        return False
    return ctx.force or _shown_in_opening_before(ctx, rec, found) is None


def _shown_in_opening_before(ctx: PipelineContext, rec: FileRecord, opening: Candidate) -> bool | None:
    """Whether the show's name is on screen in this short opening, from the file's stored answer; None when this version
    hasn't read its frames, or it isn't one."""
    if not is_short_opening(opening, rec.duration_ms or 0):
        return None
    if ctx.store.evidence_version(rec.id, opening.source) != season_files.SEASON_AUDIO_ANSWER_VERSION:
        return None
    same = (opening.source, opening.start_ms, opening.end_ms)
    stored = (c for c in ctx.store.get_evidence(rec.id) if (c.source, c.start_ms, c.end_ms) == same)
    return next((c.shows_name for c in stored), None)


class _PicturesWanted(NamedTuple):
    """Pictures to read next: of which file, as which kind (``OPENING_PICTURES`` or ``INTRO_PICTURES``), and where."""

    rec: FileRecord
    window: str
    start_s: float
    length_s: float


def _pictures_wanted(
    ctx: PipelineContext, rec: FileRecord, left_out: Callable[[FileRecord], bool]
) -> _PicturesWanted | None:
    """The next pictures to read for :func:`pictured_titles`: the episode's own around where the season's other intros
    are, then those intros, the nearest first, until they tell its titles.

    Args:
        ctx: The job's context.
        rec: The episode.
        left_out: Whether a file can't be read now.

    Returns:
        What to read; None when they tell them, or everything that can be read was.
    """
    if not (intros := season_intros(ctx, rec)):
        return None
    first_s = max(0.0, min(intro.start_ms for _path, intro in intros) / 1000 - PICTURED_AROUND_S)
    last_s = max(intro.end_ms for _path, intro in intros) / 1000 + PICTURED_AROUND_S
    last_s = min(last_s, LATER_TITLES_WITHIN_S, (rec.duration_ms or 0) / 1000)
    own = stored_pictures(ctx, rec, OPENING_PICTURES)
    if own is None or own[0] > first_s or own[0] + own[1] < last_s:
        if left_out(rec) or last_s <= first_s:
            return None
        if own is not None:  # all that was read before too
            first_s, last_s = min(first_s, own[0]), max(last_s, own[0] + own[1])
        first_s, last_s = on_the_grid(first_s, last_s)
        return _PicturesWanted(rec, OPENING_PICTURES, first_s, last_s - first_s)
    if compared_by_pictures(ctx, rec, intros).told() is not None:
        return None
    for path, intro in intros:
        other = current_record(ctx, path)
        if other is not None and intro_pictures(ctx, other, intro) is None and not left_out(other):
            length_s = (intro.end_ms - intro.start_ms) / 1000
            return _PicturesWanted(other, INTRO_PICTURES, intro.start_ms / 1000, length_s)
    return None


def _read_pictures(ctx: PipelineContext, rec: FileRecord, pictures: EndPictures) -> bool:
    """Read and store the pictures :func:`pictured_titles` needs.

    Args:
        ctx: The job's context.
        rec: The episode.
        pictures: Reads them.

    Returns:
        False when they have to be tried again: the episode's own couldn't be read, now or in the last day, or only the
        worker's GPU failed on another's.

    Raises:
        end_picture.CheckUnavailableError: Cancelled, earlier ffprobes are still stuck on their files, or only the
            worker's GPU failed on the episode.
    """
    failed: set[int] = set()
    only_the_gpu = False
    while wanted := _pictures_wanted(ctx, rec, lambda other: other.id in failed or pictures.failed_lately(other)):
        try:
            found = pictures.pictures_of(wanted.rec, wanted.start_s, wanted.length_s)
        except end_picture.ReadFailedError as exc:
            if exc.gpu_attempt and wanted.rec.id == rec.id:  # the worker's CPU tries the file next
                raise end_picture.CheckUnavailableError(str(exc)) from exc
            only_the_gpu = only_the_gpu or exc.gpu_attempt
            failed.add(wanted.rec.id)
            continue
        size, mtime_ns = wanted.rec.size, wanted.rec.mtime_ns
        stored = ctx.store.set_fingerprint(
            wanted.rec.id, size=size, mtime_ns=mtime_ns, window=wanted.window, start_s=wanted.start_s,
            length_s=wanted.length_s, algorithm=title_pictures.VERSION, points=found.astype("<u8").tobytes(),
        )  # fmt: skip
        if not stored:  # replaced meanwhile
            failed.add(wanted.rec.id)
    return not only_the_gpu and rec.id not in failed and not pictures.failed_lately(rec)


def _pictures_can_tell(ctx: PipelineContext, rec: FileRecord, found: Sequence[Candidate]) -> bool:
    """Whether an episode's pictures are worth reading: the season's other episodes have intros, and neither their
    sound (after 35% of the file too), the other sources nor what season audio found give it one."""
    from ..intro_passes import intro_settled

    by_chapters = ctx.settings.source_enabled(Source.CHAPTERS.value)
    chapter_limit = season_intro_chapter_limit(ctx, rec.canonical_path) if by_chapters else None
    return (
        bool(season_intros(ctx, rec))
        and known_titles(ctx, rec) is None
        and listed_titles(ctx, rec, listed_now(ctx, rec)) is None
        and listed_titles(ctx, rec, enabled_evidence(ctx, rec), late=True) is None
        and not intro_settled(ctx, rec, found, chapter_limit)
    )


def _beside_shared_pictures(ctx: PipelineContext, rec: FileRecord) -> Iterator[ToRead]:
    """Where a card with the show's or the episode's name can tell titles only one other episode has the pictures of:
    the intro of one, or the longest stretch another without one shares (:func:`titles_to_their_card`)."""
    own = stored_pictures(ctx, rec, OPENING_PICTURES)
    pictured = compared_by_pictures(ctx, rec)
    if own is None or pictured.told() is not None:
        return
    spans = [at[:2] for at in sorted(pictured.shown, key=lambda at: -at.shown_s)]
    season = same_season(folder_video(rec.canonical_path), season_view(ctx, rec.canonical_path).videos)
    episode = season_and_episode(rec.canonical_path)
    shared: list[tuple[float, float]] = []
    for path in pictured_openings(ctx, rec):
        other = current_record(ctx, path) if path in season and season_and_episode(path) != episode else None
        theirs = None if other is None else stored_pictures(ctx, other, OPENING_PICTURES)
        if theirs is not None and (stretch := title_pictures.shared_stretch(own[2], theirs[2])) is not None:
            shared.append((stretch[0] + own[0], stretch[1] + own[0]))
    spans += sorted(shared, key=lambda span: span[0] - span[1])
    for start_s, end_s in spans[:MAX_LATER_TITLES_READ]:
        first_s = max(0.0, start_s - PIECE_NAME_BEFORE_S)
        titles = functools.partial(titles_to_their_card, IntroSegment(start_s, end_s, 1))
        yield ToRead(first_s, end_s + CARD_STAYS_S - title_text.PAST_END_S, titles)


class _NameRead(NamedTuple):
    """Frames read for the show's name: from and to where in the file, and when they showed it."""

    start_s: float
    end_s: float
    shown: title_text.NameShown


def _names_read_before(ctx: PipelineContext, rec: FileRecord) -> list[_NameRead]:
    """What this version read of the file's frames for the show's name."""
    if ctx.store.evidence_version(rec.id, Source.SEASON_AUDIO) != season_files.SEASON_AUDIO_ANSWER_VERSION:
        return []
    return [
        _NameRead(start_s, end_s, title_text.NameShown(*shown))
        for start_s, end_s, *shown in json.loads(stored_run(ctx, rec).reads or "[]")
    ]


def _unnamed(opening: Candidate) -> _NameRead:
    """The read of a short opening that doesn't show the name: longer titles can still start with it."""
    end_s = cast(int, opening.end_ms) / 1000 + NAME_READ_FURTHER_S
    return _NameRead(0.0, end_s, title_text.NameShown([], []))


def _read_of(wanted: ToRead, reads: Sequence[_NameRead]) -> _NameRead | None:
    """The read that has these frames, None when they weren't read."""
    return next(
        (
            read
            for read in reads
            if read.start_s <= wanted.start_s + PIECE_END_TOLERANCE_S
            and read.end_s >= wanted.end_s - PIECE_END_TOLERANCE_S
        ),
        None,
    )


def _candidate(segment: IntroSegment, others: int, source: Source) -> Candidate:
    return Candidate(
        MarkerType.INTRO,
        int(round(segment.start_s * 1000)),
        int(round(segment.end_s * 1000)),
        source,
        confidence=segment.support / others,
        origin=season_support_label(segment.support, others),
    )


def _with_stored_times(ctx: PipelineContext, rec: FileRecord, found: Candidate) -> Candidate:
    """``found`` with the times of the episode's stored answer from the same source, when that answer is of this
    version and neither end moved ``KEEP_STORED_TIMES_MS`` or more; ``found`` as it is otherwise. An opening and a card
    read after 35% of the file are two answers (:func:`late_titles_named`), and each keeps its own.

    Its support (``origin``, ``confidence``) is always the new match's. The stored row is this file's as it is now:
    a changed file's evidence goes with its identity (``MarkerStore.upsert_file``).
    """
    if ctx.store.evidence_version(rec.id, found.source) != season_files.SEASON_AUDIO_ANSWER_VERSION:
        return found
    for row in ctx.store.evidence_rows(rec.id):
        if row.source is not found.source or row.type is not MarkerType.INTRO:
            continue
        if row.start_ms is None or row.end_ms is None or found.end_ms is None:
            continue
        if max(abs(found.start_ms - row.start_ms), abs(found.end_ms - row.end_ms)) < KEEP_STORED_TIMES_MS:
            return replace(found, start_ms=row.start_ms, end_ms=row.end_ms)
    return found


def detect_season_audio(
    rec: FileRecord,
    *,
    ctx: PipelineContext,
    gpu: str | None = None,
    gpu_device_path: str | None = None,
    phase_callback: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    gpu_worker: bool = False,
    progress_callback: WorkerProgress | None = None,
) -> DetectorAnswer:
    """Match this episode's opening against its season (or, alone, the previous season's cached episodes).

    A sibling ffmpeg can't fingerprint is remembered, and other episodes' steps leave it out for a day while it stays
    unchanged; this episode's own fingerprint is always tried. A cluster starting in the first 30 s whose end picture
    isn't checked yet is decoded here (:class:`EndPictures`), and a short opening's frames are read for the show's name
    (:func:`.title_text.look_for_name`).

    Args:
        rec: The episode (its identity matches the disk: the pipeline just checked).
        ctx: The job's context.
        gpu: The worker's GPU type for the end-picture decode (chromaprint is CPU only), None on the CPU.
        gpu_device_path: The worker's device.
        phase_callback: Worker row step text.
        cancel_check: True once the job is cancelled.
        pause_check: True while everything is paused (Pause all, quiet hours, the job's schedule's stop time): each
            running ffmpeg stops where it is, and the step waits before its next sibling, until the resume
            (:mod:`..freeze`). A job's own pause isn't one: the step runs on.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads``, for its end-picture decodes (its fingerprints are CPU
            work, at ffmpeg's own thread count); None on a CPU worker (ffmpeg's own thread count, as previews).
        fallback_callback: Shows on the worker's row that an end-picture decode fell back to the CPU.
        gpu_worker: Whether the worker is a GPU worker, for the text detection a short opening's frames are read with
            (``TextDetectorPool.detect_boxes``).
        progress_callback: The file's progress callback; each fingerprint and end-picture decode reports its own
            percent, speed and ETA to it (:class:`..progress.StepProgress`).

    Returns:
        At most one intro candidate (season audio, or the previous-season hint), with the signature of the season files
        it was matched with (the pipeline stores both together).

    Raises:
        DetectorUnavailableError: No chromaprint ffmpeg, this episode couldn't be fingerprinted, a fingerprint ffmpeg
            couldn't be started or earlier ones or ffprobes are still stuck on their files (the season stops there),
            another job frozen by its schedule's stop time holds this episode's fingerprint, an end-picture read stalled
            or timed out, cancelled, or the app is stopping.
    """
    from ...nodes.executor import FileNotVisibleError, reading_other_file
    from ..pipeline_context import DetectorAnswer, DetectorUnavailableError

    phase = phase_callback or (lambda _text: None)
    ffmpeg = chromaprint_ffmpeg(getattr(ctx.config, "ffmpeg_path", None))
    if ffmpeg is None:
        raise DetectorUnavailableError("no ffmpeg with chromaprint")
    view = season_view(ctx, rec.canonical_path)
    if view.unreadable:
        raise DetectorUnavailableError(f"{', '.join(sorted(view.unreadable))} can't be read")
    group = view.group()
    # Asked here so that a disk that can't be read stops the run, as for the season's own: the episode would otherwise
    # be stored as having nothing to be compared with.
    previous_files = files_of_the_season_before(view)
    if view.unreadable:
        raise DetectorUnavailableError(f"{', '.join(sorted(view.unreadable))} can't be read")

    def fingerprint_of(
        member: FileRecord,
        retime: float | None = None,
        span_s: tuple[float, float] | None = None,
        progress: WorkerProgress | None = progress_callback,
        wait: bool = True,
    ) -> np.ndarray | None:
        """A group file's fingerprint (retimed by ``retime``, or of one stretch ``span_s``), computed when missing; None
        leaves it out. Only the episode's own opening is needed for an answer. With ``wait`` False, a file another
        caller holds raises :class:`FingerprintHeldError`."""
        own_file = member.id == rec.id
        needed = own_file and span_s is None
        try:
            # A failure is recorded while the file's lock is held, so siblings' steps waiting on it skip it (for a day).
            with reading_other_file(not own_file):
                found = ensure_fingerprint(
                    ctx.store,
                    member,
                    ffmpeg=ffmpeg,
                    cancel_check=cancel_check,
                    skip=None if own_file else functools.partial(fingerprint_failed_lately, ctx, member, span_s),
                    on_failure=functools.partial(record_fingerprint_failure, ctx, member, span_s),
                    retime=retime,
                    pause_check=pause_check,
                    progress=lambda total_s, clock: StepProgress.maybe(progress, total_s, clock=clock),
                    span_s=span_s,
                    wait=wait,
                )
        except FileNotVisibleError as exc:
            if own_file:
                raise  # the worker hands the episode back for a worker that can see it
            # Only the worker's node can't see the sibling (another worker may), so nothing is recorded against it.
            logger.info("Season audio leaves out {} this time: {}", os.path.basename(member.canonical_path), exc)
            return None
        except FingerprintSkippedError:
            logger.debug(
                "Season audio leaves out {}: it couldn't be fingerprinted lately",
                os.path.basename(member.canonical_path),
            )
            return None
        except FingerprintBusyError as exc:
            # Another job frozen by its schedule's stop time holds the file: nothing about the file, nothing recorded.
            if needed:
                raise DetectorUnavailableError(str(exc)) from exc
            logger.info("Season audio leaves out {} this time: {}", os.path.basename(member.canonical_path), exc)
            return None
        except FingerprintStartError as exc:
            # The machine's or the mount's fault, not this file's: nothing recorded. Every later sibling would meet the
            # same: no answer this run rather than one matched against whichever siblings were fingerprinted already.
            raise DetectorUnavailableError(str(exc)) from exc
        except FingerprintError as exc:
            if not needed:
                logger.info("Season audio leaves out {} this time: {}", os.path.basename(member.canonical_path), exc)
                return None
            if not ((cancel_check and cancel_check()) or is_shutting_down()):
                attempted = season_signature(ctx, view.signature_paths(rec.canonical_path, group))
                ctx.store.set_detector_failure(rec.id, Source.SEASON_AUDIO, attempted)
            raise DetectorUnavailableError(str(exc), this_file=True) from exc
        if found is None and own_file:
            raise DetectorUnavailableError("the file changed while it was fingerprinted")
        return found

    left_out: set[str] = set()

    def retimed(member: FileRecord, factor: float) -> np.ndarray | None:
        if cancel_check and cancel_check():
            raise DetectorUnavailableError("cancelled")
        phase("Fingerprinting audio…")  # the worker row's existing words: a retimed file is fingerprinted once more
        found = fingerprint_of(member, factor)
        if found is None:
            left_out.add(member.canonical_path)
        return found

    phase("Fingerprinting audio…")
    own = fingerprint_of(rec)
    frame_rate_of(ctx, rec)
    records: dict[str, FileRecord] = {rec.canonical_path: rec}
    points: dict[str, np.ndarray] = {rec.canonical_path: cast(np.ndarray, own)}
    others = [p for p in group.episodes if p != rec.canonical_path]
    freeze = Freeze(pause_check)

    def before_sibling(path: str) -> None:
        freeze.hold(cancel_check=cancel_check, name=os.path.basename(path))
        if cancel_check and cancel_check():
            raise DetectorUnavailableError("cancelled")

    def fingerprint_sibling(n: int, member: FileRecord, *, wait: bool) -> np.ndarray | None:
        cached = cached_points(ctx, member)
        if cached is None:
            phase(f"Fingerprinting season audio {n}/{len(others)}…")
            cached = fingerprint_of(member, progress=one_of(progress_callback, n, len(others)), wait=wait)
        return cached

    # In the group's order, which matching sees. A sibling another worker is fingerprinting is waited for only after
    # the rest, so that this worker reads one nobody has meanwhile.
    siblings: dict[str, tuple[FileRecord, np.ndarray | None]] = {}
    held: list[tuple[int, str]] = []
    for n, path in enumerate(others, 1):
        before_sibling(path)
        try:
            member = member_record(ctx, path)
        except ProbeStalledError as exc:
            raise DetectorUnavailableError(str(exc)) from exc  # every later sibling would meet the same stall
        if member is None:
            continue
        try:
            siblings[path] = member, fingerprint_sibling(n, member, wait=False)
        except FingerprintHeldError:
            siblings[path] = member, None
            held.append((n, path))
    for n, path in held:
        before_sibling(path)
        member = siblings[path][0]
        siblings[path] = member, fingerprint_sibling(n, member, wait=True)
    if held and cancel_check and cancel_check():
        raise DetectorUnavailableError("cancelled")  # a cancel ended the last wait: matching isn't started
    for path, (member, heard) in siblings.items():
        if heard is not None:
            records[path], points[path] = member, heard

    # Where intros are listed past the opening: this episode's stretches, then, when it has any, the other episodes'.
    spot_unread = False
    steps: set[Step] = set()
    own_spots = listed_spots(ctx, rec)
    stretches = [(rec, span) for span in own_spots]
    if own_spots:
        steps.add(Step.LISTED_TIMES)
        stretches += [
            (member, span) for path, member in records.items() if path in others for span in listed_spots(ctx, member)
        ]
    for member, span in stretches:
        if has_cached_fingerprint(ctx.store, member, span_s=span):
            continue
        freeze.hold(cancel_check=cancel_check, name=os.path.basename(member.canonical_path))
        if cancel_check and cancel_check():
            raise DetectorUnavailableError("cancelled")
        phase("Fingerprinting audio…")
        spot_unread |= fingerprint_of(member, span_s=span) is None

    matching = match_season(
        ctx, rec, records, points, group_size=len(group.episodes), previous_files=previous_files, retimed=retimed
    )
    if cancel_check and cancel_check():
        # A sibling's fingerprint cancelled part way is left out like a failed one: no answer without it.
        raise DetectorUnavailableError("cancelled")
    if previous_files:
        steps.add(Step.PREVIOUS_SEASON)
    phase("Matching season audio…")
    candidates: list[Candidate] = []
    end_pictures = EndPictures(
        ctx,
        rec,
        records,
        decode=True,
        gpu=gpu,
        gpu_device_path=gpu_device_path,
        cancel_check=cancel_check,
        phase=phase,
        pause_check=pause_check,
        ffmpeg_threads=ffmpeg_threads,
        fallback_callback=fallback_callback,
        progress_callback=progress_callback,
    )
    try:
        segment = None if matching is None else _intro(ctx, rec.canonical_path, matching, records, end_pictures)
    except end_picture.CheckUnavailableError as exc:
        raise DetectorUnavailableError(str(exc)) from exc
    segment, of_the_others = completed_opening(ctx, rec, view, matching, points[rec.canonical_path], segment)
    opening_unread = False

    def read_for_name(end_s: float, start_s: float = 0.0) -> title_text.NameShown | None:
        steps.add(Step.SHOW_NAME)
        phase("Reading the opening's text…")
        try:
            return title_text.look_for_name(
                rec.canonical_path, end_s, start_s=start_s, other_shows=functools.partial(show_names, ctx),
                ffmpeg=ctx.config.ffmpeg_path, original_title=rec.original_title,
                gpu=gpu, gpu_device_path=gpu_device_path, gpu_worker=gpu_worker or gpu is not None,
                cancel_check=cancel_check, pause_check=pause_check, ffmpeg_threads=ffmpeg_threads,
                fallback_callback=fallback_callback, progress_callback=progress_callback,
            )  # fmt: skip
        except frames.DecodeCancelledError as exc:
            raise DetectorUnavailableError(str(exc)) from exc

    def candidate(found: IntroSegment) -> Candidate:
        match = cast(Matching, matching)
        compared = max(found.support, len(match.files) - 1)  # the show's other seasons may support it too
        return _with_stored_times(ctx, rec, _candidate(found, compared, match.source))

    before = _names_read_before(ctx, rec)
    reads: list[_NameRead] = []

    def name_read(wanted: ToRead, known: Sequence[_NameRead] = ()) -> _NameRead | None:
        """The read of these frames, made now when there is none yet. One that fails now is tried again a day later."""
        nonlocal opening_unread
        steps.add(Step.SHOW_NAME)
        read = _read_of(wanted, [*known, *reads] if ctx.force else [*known, *reads, *before])
        if read is None:
            shown_at = read_for_name(wanted.end_s, wanted.start_s)
            if shown_at is not None:
                read = _NameRead(round(wanted.start_s, 1), round(wanted.end_s, 1), shown_at)
            else:
                opening_unread = opening_unread or _read_of(wanted, before) is None
                read = next((r for r in before if r.start_s <= wanted.start_s < r.end_s), None)
        if read is not None and read not in known and read not in reads:
            reads.append(read)
        return read

    unnamed: list[_NameRead] = []
    shown: bool | None = None
    contradicted: ToRead | None = None
    if segment is not None:
        found = candidate(segment)
        shown = _shown_in_opening_before(ctx, rec, found)
        if shown is not None:
            steps.add(Step.SHOW_NAME)
        if (longer := listed_longer(ctx, rec, segment, found)) is not None:
            if (read := name_read(longer)) is not None:
                whole = cast(IntroSegment, longer.titles(read.shown))
                shown = bool(read.shown.alone) or whole != segment
                segment, found = whole, candidate(whole)
        elif (contradicted := contradicting_listing(ctx, rec, segment, found)) is not None:
            if (read := name_read(contradicted)) is not None:
                shown = contradicted.titles(read.shown) is not None
        elif _is_unread_opening(ctx, rec, found):
            shown_at = read_for_name(cast(int, found.end_ms) / 1000)
            shown = shown if shown_at is None else bool(shown_at.alone)
            opening_unread = shown is None
        candidates.append(replace(found, shows_name=shown))
        if shown is False and is_short_opening(found, rec.duration_ms or 0):
            unnamed = [_unnamed(found)]
    look_elsewhere = segment is None or shown is False
    if matching is not None and matching.source is Source.SEASON_AUDIO and look_elsewhere:
        to_read, of_the_others = frames_to_read(ctx, rec, view, points, heard=contradicted is not None)

        def named_titles(to_read: Iterable[ToRead]) -> tuple[Candidate | None, ToRead | None]:
            for wanted in to_read:
                if (read := name_read(wanted, unnamed)) is None:
                    continue
                titles = wanted.titles(read.shown)
                if titles is not None:
                    # What season audio heard can be their first part.
                    if segment is not None and not wanted.listed and titles.start_s <= segment.end_s:
                        titles = titles._replace(start_s=min(titles.start_s, segment.start_s))
                    return replace(candidate(titles), shows_name=True), wanted
            return None, None

        named, told_by = named_titles(to_read)
        late_card = None
        if told_by is not None and told_by.late:
            named, late_card = None, named
        if (named is None or cast(ToRead, told_by).listed) and _pictures_can_tell(ctx, rec, candidates):
            steps.add(Step.PICTURES)
            try:
                opening_unread = not _read_pictures(ctx, rec, end_pictures) or opening_unread
            except end_picture.CheckUnavailableError as exc:
                raise DetectorUnavailableError(str(exc)) from exc
            # Before the cards are read: an episode whose pictures are stored meanwhile makes this due.
            of_the_others = looked_for_with(ctx, rec, view)
            if named is None:
                named, _told_by = named_titles(_beside_shared_pictures(ctx, rec))
        if named is not None:
            candidates, of_the_others = [named], None
        if late_card is not None:
            candidates.append(late_card)

    if is_shutting_down():
        # The stop killed whatever was being read, and what can't be read is left out above: no answer from the rest.
        raise DetectorUnavailableError("the app is stopping")
    # Every file read for the match (the previous season's included, which match_season adds to records) but one left
    # out for want of its retimed fingerprint: that one enters the signature as it is, so its fingerprint made later
    # makes this answer due.
    matched = {path: member for path, member in records.items() if path not in left_out}
    rates = matching.rates if matching is not None else None
    signature = season_signature(ctx, view.signature_paths(rec.canonical_path, group), matched, rates=rates)
    if of_the_others is not None:
        signature = with_other_seasons(signature, of_the_others)
    run = StoredRun(
        signature,
        listened_mark(ctx, rec, view),
        json.dumps([[r.start_s, r.end_s, *r.shown] for r in reads], separators=(",", ":")) if reads else "",
        f"{ctx.now().timestamp():.0f}" if opening_unread or spot_unread else "",
    )
    return DetectorAnswer(tuple(candidates), run.to_text(), frozenset(steps))


def season_audio_spec(ffmpeg_path: str | None) -> LocalDetectorSpec | None:
    """The season audio detector, or None when no ffmpeg with chromaprint exists (source unavailable).

    Args:
        ffmpeg_path: The configured ffmpeg.

    Returns:
        The detector spec, or None.
    """
    from ..pipeline_context import LocalDetectorSpec

    if chromaprint_ffmpeg(ffmpeg_path) is None:
        return None
    return LocalDetectorSpec(
        source=Source.SEASON_AUDIO,
        types=frozenset({MarkerType.INTRO}),
        detect=detect_season_audio,
        stores=SEASON_AUDIO_SOURCES,
        version=season_files.SEASON_AUDIO_ANSWER_VERSION,
        changes=season_files.SEASON_AUDIO_CHANGES,
        due=season_audio_due,
        needs_worker=season_audio_needs_worker,
        listing_unheard=season_audio_listing_unheard,
        failed_here=season_audio_failed_here,
        compared=season_audio_compared,
    )


def season_audio_compared(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether season audio had another episode to compare this one with: one of its season group whose stored record
    has a fingerprint. Without one it finds nothing whatever the episode holds, so its "no match" checks no marker
    (``LocalDetectorSpec.compared``).

    Args:
        rec: The episode.
        ctx: The job's context.

    Returns:
        True when another episode of the season group has a stored fingerprint.
    """
    view = season_view(ctx, rec.canonical_path)
    group = view.group()
    if view.unreadable:
        return False  # season audio waits (season_audio_due): it compared nothing this time
    for path in group.episodes:
        if path == rec.canonical_path:
            continue
        member = ctx.store.get_file(path)
        if member is not None and cached_fingerprint(ctx.store, member) is not None:
            return True
    return False


def season_audio_failed_here(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether this episode's own file couldn't be fingerprinted as it is now (``detector_failures``, dropped when the
    file's identity changes), so a rule waiting for its season audio answer (an intro chapter an online answer
    contradicts) stops waiting.

    Args:
        rec: The episode.
        ctx: The job's context.

    Returns:
        True when a fingerprint failure is recorded for this file.
    """
    return ctx.store.get_detector_failure(rec.id, Source.SEASON_AUDIO) is not None
