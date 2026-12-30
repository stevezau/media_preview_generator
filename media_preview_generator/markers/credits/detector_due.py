"""When a file's credits are read, what an answer is based on and offers, and the failures that stop another read."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, cast

from loguru import logger

from ...marker_types import ONLINE_SOURCES, SERVER_SOURCES, Candidate, FileIdentity, MarkerType, Source
from ...media.media_length import is_cut_short
from ..changes import Change, Step
from ..decide_agreement import CREDITS_START_TOLERANCE_MS
from ..decide_chapters import chapter_hint, chapter_over_story, credits_chapter_start_ms
from ..decide_model import (
    credits_limits_ms,
    earliest_credits_start_ms,
    timed_on_any_release,
)
from ..job_log import clock
from ..speed import online_time_scale
from . import frames, roll_rule
from .detector_reads import CreditsTextResult, Section, section_holding

if TYPE_CHECKING:
    from ..pipeline_context import PipelineContext
    from ..store_rows import FileRecord


# Stored with every answer. Bump it when a change to how credits are read can move an answer (the roll rule, the tail
# lengths, the frame format, the models, which sections are found). A bump reads no file again by itself: older answers
# are kept until the user redoes older results or forces a run. Say what the bump can change in CREDITS_TEXT_CHANGES.
CREDITS_TEXT_VERSION = 20
# What each version can change (``changes``): a redo reads only those files. Compare the old code with the new on files
# a narrow entry leaves out before relying on it.
CREDITS_TEXT_CHANGES: dict[int, Change] = {
    # Names on a panel beside a picture. Older answers don't say whether a scene was checked. The ones that lost their
    # credits to it found nothing. The ones whose start only moved past it are left out: about 1 in 100 of those would
    # start earlier now. HEVC: the FFmpeg before 19 handed on an open-GOP video's keyframes out of order, and 1 in 20
    # of the x265 answers with credits moved once it didn't. 1 in 4 of those without any then got some.
    19: Change(steps=frozenset({Step.SCENE}), found_nothing=True, unrecorded=False, codecs=frozenset({"hevc"})),
    # Reads nothing differently: 19 left the HEVC answers out at first, and only a new version offers its redo again.
    # No release has 19 with the old FFmpeg, so its own answers stand.
    20: Change(unrecorded=False),
}
# A stored answer's version is CREDITS_TEXT_VERSION for Automatic and CREDITS_TEXT_VERSION + window seconds * this
# for a window the user chose. The smallest window (300 s) gives 300,000 plus the version, so a chosen window's version
# never equals Automatic's, and another window's answer is asked again.
WINDOW_VERSION_STEP = 1000
# Stored with every answer, at the front of what it was based on (``detector_runs``).
LOOK_BACK_BASIS = "steps back to the earliest kept start"
# In a "nothing found"'s basis, after the servers' credits sections it was to check: the check couldn't finish then.
_UNREAD_SINCE = " unread since "
# A file whose decode timed out isn't decoded again for this long unless it changes or the run is forced.
TIMEOUT_RETRY = timedelta(days=1)
_GIVES_UP = "credits_text_gives_up"
# Why a file's credit text can't be read when its tail gave no frame on the CPU because its video stops before the tail
# (a download or copy cut short: 105 MB of a 42-minute remux). Kept as the file's detector
# failure: it isn't read again until it changes (a new download) or a forced re-detect (:func:`gives_up`).
CUT_SHORT = "the file ends before its stated length"
# The failure kept for a file others decided when the read that only checks it timed out or stalled, followed by the
# version it was read at: not asked again until the version changes or the file does (``credits_text_failed_here``).
CHECK_GAVE_UP = "reading it to check the decided credits ran out of time; read at version "


def _timed_out_lately(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether this exact file timed out decoding its credit text less than ``TIMEOUT_RETRY`` ago (never on a forced
    run)."""
    if ctx.force:
        return False
    failed_at = ctx.store.credits_text_timed_out_at(FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns))
    return failed_at is not None and ctx.now() - failed_at < TIMEOUT_RETRY


def gives_up(rec: FileRecord, ctx: PipelineContext) -> str | None:
    """Why the detector won't decode this file now (its duration is unknown, it timed out lately, or it was found cut
    short as it is now), or None.

    Read once per run of the file (``ctx.run_memo``), so the check stage's hand-off and the detector itself can't
    disagree: the day after a timeout could otherwise end between the two reads and put a full decode on the checking
    thread.
    """
    memo = ctx.run_memo(rec.canonical_path)
    if _GIVES_UP not in memo:
        if not rec.duration_ms:
            memo[_GIVES_UP] = "the file's duration is unknown"
        elif _timed_out_lately(rec, ctx):
            memo[_GIVES_UP] = "reading the file timed out less than a day ago; a forced re-detect tries now"
        else:
            memo[_GIVES_UP] = _cut_short_before(rec, ctx)
    return memo[_GIVES_UP]


def _cut_short_before(rec: FileRecord, ctx: PipelineContext) -> str | None:
    """The recorded reason (``CUT_SHORT``) when an earlier run found this file as it is now cut short, else None; a
    forced run reads it again.

    A reason measured against another length than the file's now doesn't hold: older builds took a subtitle track's
    length as the file's (#434), and the intact files they found cut short are read again once.
    """
    if ctx.force:
        return None
    failure = ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT)
    return failure if readable_end_from_reason(failure, cast(int, rec.duration_ms)) is not None else None


def cut_short_reason(readable_s: float, duration_ms: int) -> str:
    """The failure kept for a file cut short: ``CUT_SHORT`` with how much of it can be read."""
    return f"{CUT_SHORT} ({clock(int(readable_s * 1000))} of {clock(duration_ms)} readable)"


def readable_end_from_reason(reason: str | None, duration_ms: int) -> int | None:
    """Where the file's video ends, in ms to the second, from a kept ``CUT_SHORT`` reason; None for any other reason
    (or none), and for one measured against another length than ``duration_ms`` (it doesn't hold for the file now).

    This parses the text ``cut_short_reason`` writes; the round-trip tests guard the two staying in step.
    """
    prefix = f"{CUT_SHORT} ("
    suffix = f" of {clock(duration_ms)} readable)"
    if not reason or not reason.startswith(prefix) or not reason.endswith(suffix):
        return None
    parts = reason[len(prefix) : -len(suffix)].split(":")
    if not 2 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds * 1000


def cut_short_failure(
    rec: FileRecord, ctx: PipelineContext, ffmpeg: str, cancel_check: Callable[[], bool] | None
) -> str | None:
    """Why a file whose tail gave no frame on the CPU has none there: ``CUT_SHORT`` with how much of it can be read,
    when its video stops ``media_length.CUT_SHORT_MIN_S`` or more before its stated length; None when it doesn't, or
    that can't be told (its tail is then "nothing found", as a VP9 tail whose container flags no keyframe always
    was)."""
    duration_ms = cast(int, rec.duration_ms)
    tail_start = frames.tail_start_s(duration_ms, tail_s=file_tail_s(rec, ctx))
    readable_s = frames.readable_video_s(rec.canonical_path, ffmpeg, from_s=tail_start, cancel_check=cancel_check)
    if readable_s is None or not is_cut_short(readable_s, duration_ms / 1000.0):
        return None
    return cut_short_reason(readable_s, duration_ms)


def gpu_missed(name: str, fallback_callback: Callable[[str], None] | None) -> None:
    """Show that the GPU read no frames where the CPU did: a GPU fallback, on the worker's row and in the log."""
    reason = f"The GPU read no frames in the end of {name}, but the CPU did; its credits were read on the CPU"
    logger.warning(reason)
    if fallback_callback is not None:
        fallback_callback(reason)


def check_gave_up_signature(rec: FileRecord, ctx: PipelineContext) -> str:
    """The failure recorded when a read that only checks a decided file timed out or stalled: it holds for the version
    the file is read at now (:func:`credits_text_failed_here`)."""
    return f"{CHECK_GAVE_UP}{credits_answer_version(rec, ctx)}"


def credits_text_failed_here(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether reading this file's credit text failed as the file is now: a decode error (``detector_failures``,
    dropped when the file's identity changes) or a timeout (``credits_text_timeouts``, keyed by the identity).

    A check read that gave up (:func:`check_gave_up_signature`) is the whole answer while its version is the file's
    version, whatever the timeouts say a day on; at another version it says nothing, and the file is read again.

    A credits chapter that rule 3 holds for credit text then decides as it did before rule 3: the file
    would otherwise wait for an answer that may never come. Text detection being unavailable says
    nothing about the file and isn't recorded.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        True when a failure is recorded for this identity.
    """
    failure = ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT)
    if failure is not None and failure.startswith(CHECK_GAVE_UP):
        return failure == check_gave_up_signature(rec, ctx)
    if failure is not None:
        return True
    return ctx.store.credits_text_timed_out_at(FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns)) is not None


def credits_text_needs_worker(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether reading a file's credit text needs a worker: only when it is going to be decoded.

    A file with no known duration, one that timed out lately, or one found cut short as it is now makes
    :func:`detect_credits_text` give up at once, so that happens on the checking thread instead of holding a worker
    (one by default) every run.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        True when the detector will decode the file.
    """
    return gives_up(rec, ctx) is None


def section_candidates(result: CreditsTextResult, chapter_label: str) -> tuple[Candidate, ...]:
    """One credits candidate per section, in time order; one for the roll alone when no section was read.

    A candidate's ``origin`` is the words that proved its section (``", ".join(section.words)``, for the job log).
    The section holding the roll carries the credits chapter label instead when the file has a credits chapter
    (``decide_chapters.read_chapter_hint`` reads it back whole), so it is the only candidate the chapter rules read. It
    is also flagged ``credit_roll``: its origin may hold a label or no words, so the flag is how ``decide`` finds the
    roll.

    Args:
        result: The answer, found (``start_s`` not None).
        chapter_label: :func:`chapter_origin`'s label, or empty without a credits chapter.

    Returns:
        The candidates.
    """
    sections = result.sections or (Section(cast(float, result.start_s), result.end_s),)
    roll = section_holding(sections, cast(float, result.start_s))
    candidates = []
    for section in sections:
        holds_roll = section is roll
        origin = chapter_label if holds_roll and chapter_label else ", ".join(section.words)
        end_ms = None if section.end_s is None else int(round(section.end_s * 1000))
        candidates.append(
            Candidate(
                MarkerType.CREDITS,
                int(round(section.start_s * 1000)),
                end_ms,
                Source.CREDITS_TEXT,
                origin=origin,
                credit_roll=holds_roll,
            )
        )
    return tuple(candidates)


def chapter_origin(result: CreditsTextResult, chapter_ms: int) -> str:
    """The label an answer read against a credits chapter carries (``decide_chapters.chapter_hint``): whether the frames
    keep the chapter or move it, and where to when that isn't the answer's own start (``roll_rule.chapter_moves_to``).

    Args:
        result: The answer, found (``start_s`` not None).
        chapter_ms: The start of the credits chapter the rules decide from.

    Returns:
        The label.

    Raises:
        ValueError: The answer found nothing: there is no start to read the chapter against.
    """
    start_s = result.start_s
    if start_s is None:
        raise ValueError("a credits chapter is only read against a found start")
    for passed_s in (result.prose_start_s, result.scene_start_s):
        # The chapter sits on what the start moved past, or agrees with where it begins: prose cards (A Beautiful
        # Imperfection: chapter and the roll rule both on the epilogue) whose words show it off the roll, or a scene
        # still playing under the first names. So it moves too.
        if passed_s is not None and passed_s - roll_rule.CHAPTER_AGREES_S <= chapter_ms / 1000.0 < start_s:
            return chapter_hint(chapter_ms, moves=True)
    rows = roll_rule.without_overlays(result.key_rows, result.overlays)
    moved_s = roll_rule.chapter_moves_to(rows, start_s, chapter_ms / 1000.0)
    if moved_s is None:
        return chapter_hint(chapter_ms, moves=False)
    if result.scene_start_s is not None and result.scene_start_s - roll_rule.CHAPTER_AGREES_S <= moved_s < start_s:
        # The first text after a chapter before the scene is the names over it.
        moved_s = start_s
    to_ms = int(round(moved_s * 1000))
    return chapter_hint(chapter_ms, moves=True, to_ms=None if to_ms == int(round(start_s * 1000)) else to_ms)


def story_chapter_evidence(
    result: CreditsTextResult, chapter_ms: int | None, duration_ms: int
) -> tuple[Candidate, ...]:
    """What tells the rules that a credits chapter sits on story, when the reader left out the credits there because
    people talk behind them until they end (:func:`without_scenes`); empty when it doesn't."""
    if chapter_ms is None or not any(
        start_s - roll_rule.CHAPTER_AGREES_S <= chapter_ms / 1000.0 < end_s for start_s, end_s in result.story_spans
    ):
        return ()
    return (chapter_over_story(chapter_ms, duration_ms),)


def nothing_found_basis(
    online_starts_ms: Sequence[int],
    server_sections_ms: Sequence[tuple[int, int | None]] = (),
    story_chapter_ms: int | None = None,
    unread_at: datetime | None = None,
) -> str:
    """What a "nothing found" is based on (``detector_runs``): the look-back, the online credits starts the frames were
    read at again (:func:`read_at_online_start`) and the servers' credits sections checked
    (:func:`_proven_server_sections`), so a file the online sources or a server give a start for later, or another
    one, is read again (:func:`credits_text_due`). Also the credits chapter found on story, and when the check of the
    servers' sections couldn't finish (``unread_at``), so it is tried again ``TIMEOUT_RETRY`` later."""
    basis = LOOK_BACK_BASIS
    if online_starts_ms:
        basis += f"; online credits start at {', '.join(f'{ms} ms' for ms in online_starts_ms)}"
    if server_sections_ms:
        sections = ", ".join(
            f"{start_ms}-{'' if end_ms is None else end_ms} ms" for start_ms, end_ms in server_sections_ms
        )
        basis += f"; server credits sections at {sections}"
        if unread_at is not None:
            basis += f"{_UNREAD_SINCE}{unread_at.isoformat()}"
    if story_chapter_ms is not None:
        basis += f"; credits chapter at {story_chapter_ms} ms"
    return basis


def _unread_since(basis: str | None) -> datetime | None:
    """When the check of the servers' credits sections that ``basis`` records as unfinished was made; None for none."""
    _, found, rest = (basis or "").partition(_UNREAD_SINCE)
    return datetime.fromisoformat(rest.partition(";")[0]) if found else None


def answer_basis(chapter_ms: int | None) -> str:
    """What an answer is based on (``detector_runs``): the look-back, and the credits chapter it was read against."""
    return LOOK_BACK_BASIS if chapter_ms is None else f"{LOOK_BACK_BASIS}; credits chapter at {chapter_ms} ms"


def file_credits_limits_ms(rec: FileRecord, ctx: PipelineContext) -> tuple[int, int]:
    """``decide_model.credits_limits_ms`` for a file, with the user's windows and its length: a movie's cap is never
    less than ``frames.TAIL_FRACTION`` of the file, which is how much of a long film's end is read.

    Of 24 films over 2 h 30, nine gained or moved to credits that the server's own marker or the chapter agrees with,
    and one gained wrong ones.
    """
    window_ms, movie_cap_ms = credits_limits_ms(
        is_episode=rec.season_key is not None,
        tv_window_s=ctx.settings.credits_tv_s,
        movie_window_s=ctx.settings.credits_movie_s,
    )
    return window_ms, max(movie_cap_ms, int((rec.duration_ms or 0) * frames.TAIL_FRACTION))


def credits_chapter_hint_ms(rec: FileRecord, ctx: PipelineContext) -> int | None:
    """The start of the credits chapter the decision rules would decide this file's credits from, when chapters are
    among the sources turned on: the detector reads the frames against it (``roll_rule.chapter_moves_to``).

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        The chapter's start in ms, or None (no sane credits chapter, or chapters are off).
    """
    if not rec.duration_ms or not ctx.settings.source_enabled(Source.CHAPTERS.value):
        return None
    window_ms, movie_cap_ms = file_credits_limits_ms(rec, ctx)
    return credits_chapter_start_ms(
        ctx.store.get_evidence(rec.id),
        duration_ms=rec.duration_ms,
        is_movie=rec.is_movie,
        credits_window_ms=window_ms,
        movie_credits_max_from_end_ms=movie_cap_ms,
    )


def server_credits_sections_ms(rec: FileRecord, ctx: PipelineContext) -> tuple[tuple[int, int | None], ...]:
    """The servers' own credits sections for the reader to check (:func:`_proven_server_sections`), in start order.

    Every server credits marker turned on and made for this file (a stale one, made for an earlier file at this path, is
    left out), starting inside the file; an end at or past the file's end is None.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        ``(start_ms, end_ms)`` pairs, each once; empty for none or a file of unknown length.
    """
    if not rec.duration_ms:
        return ()
    sections = {
        (c.start_ms, None if c.end_ms is None or c.end_ms >= rec.duration_ms else c.end_ms)
        for c in ctx.store.get_evidence(rec.id)
        if c.type is MarkerType.CREDITS
        and c.source in SERVER_SOURCES
        and not c.stale
        and ctx.settings.source_enabled(Source.SERVER_MARKERS.value)  # an importer plugin's copies follow it
        and 0 <= c.start_ms < rec.duration_ms
    }
    return tuple(sorted(sections, key=lambda section: section[0]))


def online_credits_starts_ms(rec: FileRecord, ctx: PipelineContext) -> tuple[int, ...]:
    """Where the online sources turned on put an episode's credits start, for reading its frames there when its tail
    gave no roll (:func:`read_at_online_start`), in the order to read them.

    Their middle answer, when all of them agree within the decision's tolerance. When every one of them may be timed on
    another release (``decide_model.timed_on_any_release``) and the file is 25 fps or film rate, that start on the
    file's own clock follows it (``speed.online_time_scale``, by the frame rate stored when the file was probed): the
    decision reads such an answer either way (``decide_agreement.on_file_clock``), and the two lie 4.3 % apart, over 50
    s on a 22-minute episode. Empty for a movie, a file of unknown length, no online answer, online answers that
    disagree (a guess between them could read a roll that is neither's); a start the decision refuses is left out:
    before the tail, or on an episode under 15 minutes before its second half.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        Milliseconds; empty for none.
    """
    if rec.season_key is None or not rec.duration_ms:
        return ()
    scale = online_time_scale(ctx.store.get_frame_rate(rec.id)[1])
    # A start past the end of the file can still be one on the file's clock: credits timed on the longer film-rate
    # release can start after a 25 fps file ends.
    agreeing = [
        c
        for c in ctx.store.get_evidence(rec.id)
        if c.type is MarkerType.CREDITS
        and c.source in ONLINE_SOURCES
        and ctx.settings.source_enabled(c.source.value)
        and 0 < c.start_ms
        and (c.start_ms < rec.duration_ms or (scale is not None and timed_on_any_release(c)))
    ]
    starts = sorted(c.start_ms for c in agreeing)
    if not starts or starts[-1] - starts[0] > CREDITS_START_TOLERANCE_MS:
        return ()
    start_ms = starts[len(starts) // 2]
    candidates = [start_ms]
    if scale is not None and all(timed_on_any_release(c) for c in agreeing):
        candidates.append(int(round(start_ms * scale)))
    tail_s = file_tail_s(rec, ctx)
    # Inside the tail (the frames are read there) and no earlier than the decision keeps even when credit text and an
    # online start agree (``decide``'s ``credits_scan_window_ms``; the second half of an episode under 15 minutes).
    earliest_ms = max(
        frames.tail_start_s(rec.duration_ms, tail_s=tail_s) * 1000,
        earliest_credits_start_ms(
            rec.duration_ms, is_movie=False, credits_window_ms=int(tail_s * 1000), movie_credits_max_from_end_ms=0
        ),
    )
    return tuple(ms for ms in candidates if earliest_ms <= ms < rec.duration_ms)


def file_tail_s(rec: FileRecord, ctx: PipelineContext) -> float:
    """The tail length for a file (:func:`frames.tail_length_s`). A file whose path names no episode (``season_key``
    None) is a movie, as it is everywhere else."""
    return frames.tail_length_s(
        is_episode=rec.season_key is not None,
        duration_ms=rec.duration_ms,
        tv_s=ctx.settings.credits_tv_s,
        movie_s=ctx.settings.credits_movie_s,
    )


def file_earliest_start_s(rec: FileRecord, ctx: PipelineContext) -> float:
    """The earliest credits start the decision keeps for a file, from the same numbers the pipeline decides it with."""
    window_ms, movie_cap_ms = file_credits_limits_ms(rec, ctx)
    earliest_ms = earliest_credits_start_ms(
        cast(int, rec.duration_ms),
        is_movie=rec.is_movie,
        credits_window_ms=window_ms,
        movie_credits_max_from_end_ms=movie_cap_ms,
    )
    return earliest_ms / 1000.0


def credits_answer_version(rec: FileRecord, ctx: PipelineContext) -> int:
    """The version a file's credit text answer is stored under, which depends on the window it was read from.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        :data:`CREDITS_TEXT_VERSION` when the user has no window for the file's kind, else that with the window added.
    """
    chosen = ctx.settings.credits_tv_s if rec.season_key is not None else ctx.settings.credits_movie_s
    return CREDITS_TEXT_VERSION if chosen is None else CREDITS_TEXT_VERSION + chosen * WINDOW_VERSION_STEP


def credits_text_due(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether a stored answer of this version is asked again anyway: a found start not read against the credits
    chapter the rules would decide from now (:func:`credits_chapter_hint_ms`; with chapters off or no such chapter, a
    found start is never asked again), a "nothing found" not yet read at the credits starts the online sources give the
    episode now (:func:`online_credits_starts_ms`; read there once per start, whenever it arrives), or a "nothing found"
    that didn't check the servers' credits sections the file has now (:func:`server_credits_sections_ms`; once per set
    of sections; a check that couldn't finish is tried again ``TIMEOUT_RETRY`` later, as after any timeout).

    Known behaviour: a found start is never read again for a server's marks, though a found answer also takes in the
    servers' sections it was handed (:func:`_proven_server_sections`). Marks that arrive after the read, and sections
    the check didn't get to (``server_sections_unread``), are not added until the file is read again, so the answer
    depends on whether the app or the server got to the file first. Reading again would decode the tail a second time
    for every file a server marks after this app, mostly to add nothing.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        True when the detector should read the file again.
    """
    if not rec.duration_ms:
        return False
    run = ctx.store.get_detector_run(rec.id, Source.CREDITS_TEXT)
    stored = [row for row in ctx.store.evidence_rows(rec.id) if row.source is Source.CREDITS_TEXT]
    found = any(not row.found_nothing for row in stored)
    if found and run is not None and run.startswith(LOOK_BACK_BASIS):
        # Read again only against a chapter it wasn't read against: the chapter never changes the start, and a label
        # for a chapter the rules don't choose now moves nothing (``decide_chapters._text_moves_chapter`` matches its
        # start).
        chapter_ms = credits_chapter_hint_ms(rec, ctx)
        return chapter_ms is not None and run != answer_basis(chapter_ms)
    if not stored or found:
        return False
    online_starts_ms = online_credits_starts_ms(rec, ctx)
    server_sections_ms = server_credits_sections_ms(rec, ctx)
    on_story = any(row.type is not None for row in stored)  # the answer that the file's credits chapter is story
    chapter_ms = credits_chapter_hint_ms(rec, ctx) if on_story else None
    if not (online_starts_ms or server_sections_ms or chapter_ms is not None):
        return False
    unread_at = _unread_since(run)
    if run != nothing_found_basis(online_starts_ms, server_sections_ms, chapter_ms, unread_at):
        return True
    return unread_at is not None and ctx.now() - unread_at >= TIMEOUT_RETRY
