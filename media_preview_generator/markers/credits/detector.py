"""The credit text detector: keyframes of the tail → the roll rule → one frame a second just before its start (and
around its end when a scene follows the roll) → one credits candidate per section from ``credits_text``. The pipeline
registers it as a local detector that runs on a worker whenever it decodes (:func:`credits_text_needs_worker`).

The rows the result carries are the ones that were decoded. The roll rule reads the chosen run without the text that
sits in one place right across the story (``roll_rule.overlay_boxes``), and the 1 fps refine and end rows the same way
-- which is also what keeps its band steps (``roll_rule.same_roll``, ``roll_rule.reach_back``) from walking a start back
over story keyframes whose only box is a channel bug.
"""

from __future__ import annotations

import functools
import os
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, cast

import numpy as np
from loguru import logger

from ...marker_types import FileIdentity, MarkerType, Source
from ...shutdown import is_shutting_down
from ...subprocesses.freeze import Freeze
from ..changes import Step
from ..decide_model import (
    episode_parts,
    part_edges_ms,
)
from ..progress import WorkerProgress
from . import credit_words, frames, roll_rule
from .detector_due import (
    CREDITS_TEXT_CHANGES,
    CREDITS_TEXT_VERSION,
    CUT_SHORT,
    TIMEOUT_RETRY,
    WINDOW_VERSION_STEP,
    answer_basis,
    chapter_origin,
    check_gave_up_signature,
    credits_answer_version,
    credits_chapter_hint_ms,
    credits_text_due,
    credits_text_failed_here,
    credits_text_needs_worker,
    cut_short_failure,
    file_earliest_start_s,
    file_tail_s,
    gives_up,
    gpu_missed,
    nothing_found_basis,
    online_credits_starts_ms,
    section_candidates,
    server_credits_sections_ms,
    story_chapter_evidence,
)
from .detector_ends import picture_end_s
from .detector_reads import EDGE_MAX_READS, EDGE_STEP_S, EPISODE_EDGE, FILES_OWN_FAILURES, CreditsTextResult
from .detector_rows import past_prose
from .detector_scene import without_scenes
from .detector_sections import find_sections, read_on_sections
from .detector_server import SERVER_SECTIONS_TIMEOUT_S, with_server_sections
from .detector_start import read_at_online_start, read_credits, the_roll
from .textdet_helper import TextDetCancelledError, TextDetShuttingDownError, TextDetUnavailableError, get_textdet_pool

if TYPE_CHECKING:
    from ..pipeline_context import DetectorAnswer, LocalDetectorSpec, PipelineContext
    from ..store_rows import FileRecord


EDGE_READ_S = 1.5
READING_PHASE = "Reading the credits…"
# Shown while the CPU reads again a tail the GPU read no frames from (and how the job log tells that reading apart).
CPU_RECHECK_PHASE = "The GPU read no frames there; reading the credits on the CPU…"


def find_credits(
    path: str,
    *,
    duration_ms: int,
    is_episode: bool,
    tail_s: float | None = None,
    ffmpeg: str,
    detect_boxes: Callable[[np.ndarray], list[tuple[roll_rule.Box, ...]]],
    gpu: str | None,
    gpu_device_path: str | None,
    cancel_check: Callable[[], bool] | None = None,
    phase: Callable[[str], None] | None = None,
    earliest_start_s: float | None = None,
    pause_check: Callable[[], bool] | None = None,
    ffmpeg_threads: int | None = None,
    read_text: Callable[[np.ndarray], list[list[str]]] | None = None,
    progress_callback: WorkerProgress | None = None,
    online_starts_s: Sequence[float] = (),
    server_sections_s: Sequence[tuple[float, float | None]] = (),
    original_title: str | None = None,
) -> CreditsTextResult:
    """Decode the tail, find the roll, refine its start and, when a scene follows it, its end.

    The container's start time is probed here, once, and handed to every
    decode: the pipeline's own probe is None on the re-run path, and a stale or defaulted start time would put a
    recording's answers tens of thousands of seconds out.

    An intra-only stream (every frame a keyframe: ProRes, DNxHD, MJPEG, an all-I H.264) has its keyframe pass thinned
    before the decoder to one frame per ``frames.INTRA_ONLY_SPACING_S``, the keyframe spacing the roll rule was measured
    at; decoded and read for text in full it would run past the decode timeout and never answer (the tail is still read
    from disk in full). A VP9 stream's decoder ignores ``-skip_frame``, so its keyframe pass drops the packets not
    flagged as keyframes before the decoder instead (``frames.keyframe_thinning``). Nothing else is thinned: other
    files' keyframe passes and every file's 1 fps refine decodes are decoded in full.

    A roll can begin before the tail does. When the run starts under 30 s into the tail and nothing lit comes before it
    (``roll_rule.opens_on_the_run``), the keyframes of the ``roll_rule.READ_BEFORE_TAIL_S`` before the tail are read
    through the same keyframe pass, and the roll rule runs on both when the run continues into them
    (``roll_rule.joined_before``). The run has then crossed the tail's edge, so while it still starts under 30 s after
    the first row read (``roll_rule.too_little_story``) the step before is read and put in front too
    (``roll_rule.rows_before``), whether it is more of the roll or the story the start needs, until the start has that
    story. The first step reads what it always has; the later ones never read further back than 30 s before
    ``earliest_start_s`` and are never shorter than 30 s (:func:`next_step_start`), and all of them share one decode's
    time limit (``LOOK_BACK_TIMEOUT_S``): a later step that runs past it is a timeout, as any decode's is. A run still
    too close to the first row when the steps stop has no answer, as one that began too early always had. A step whose
    window holds no keyframe isn't empty: ffmpeg gives the first keyframe after the window (exit 0, on the GPU and the
    CPU alike), which is the first row already read, and the join drops it, so the step adds nothing.

    All of that reads 320x180 frames. When it gives no answer and decoded any frame at all, it is done once more at
    ``RETRY_SCALE`` times the size, 640x360 -- the tail, its steps and its refine windows, through the same keyframe
    pass and start time, with the boxes brought back to 320x180 pixels (``frames.run_decode``) -- because credit cards
    too small to box at 320x180 leave the roll no run, or leave story captions as the last run to be refused. The
    larger reading finds its runs, and reads a frame's own text, without what the 320x180 one boxed
    (:func:`not_seen`): that text was read and held no roll, and the larger reading is for the text too small to box
    there, so its roll has to be made of that text. Read again, an epilogue card the smaller frame boxed is glued onto
    the roll only the larger frame shows, and a lower third whose words box apart at 640x360 makes a run over lit
    story. The larger reading's answer is kept when it has one, the 320x180 reading otherwise.

    An answer at 320x180 that ends in a scene -- more than 30 s of the file follows its end (``roll_rule.credits_end``)
    -- has the rest of the file, from that end, read again at 640x360 the same way, the keyframes before it being the
    320x180 reading's (all of their text seen). The roll whose names only the larger frame boxes is then the last run,
    after the scene: at 320x180 verdict and epilogue cards, or a card mid-episode, were the last run and answered 20 s
    to 6 min early (Accused (2020): 26 of 47 answers). After the end, a keyframe holding any text only the larger frame
    boxes is read whole: a roll the 320x180 reading half boxed there -- its cards boxed as blocks, a frame short of a 15
    s run -- is made of that text too (I Survived a Serial Killer S01E04: without it, the roll kept too few boxes for a
    run and story captions stayed the answer, 92 s early), while a card it boxed whole (an epilogue card on black) is
    still seen text. The larger reading's roll starts on dense text (``roll_rule.start_on_dense_text``, in either case).
    The larger reading's answer is kept only when it starts at or after that end (its keyframes before it are all seen
    text, but its start's 1 fps walk can reach back past it). An answer that runs to the end of the file has nowhere
    after it for a roll to be, and is not read again, unless it came from only a short run at the file's end
    (``roll_rule.short_end_run_only``): that may be a card after a roll the 320x180 reading missed, so the whole tail is
    read at the larger size and that reading's answer is kept when it has one.

    A GPU failure, a cancel or the app stopping in either reading is the file's, and so is a timeout of the larger
    reading of a tail without an answer (it waits a day, as a 320x180 timeout does). A larger reading that times out
    after an answer, can't be decoded or can't have its text detected keeps the 320x180 answer or "nothing found"
    (raised, both readings would run and fail again every day). A card at the start that can't be read keeps the start
    the same way (a GPU failure, a cancel or the app stopping there is the file's too). A file takes up to two readings'
    time and, where its start is on black, the card step's: a 30 s decode and one read, and on prose cards two decodes
    of the rest of 90 s and a read per card, each decode with the decode limit. The sections step after them has one
    limit of its own, ``SECTIONS_TIMEOUT_S``, for the dense decode, every card read and every refine; when it runs out
    the roll's answer stands without sections.

    An episode whose readings find no roll, given the online sources' credits start inside its tail, has its frames
    read again around that start (:func:`read_at_online_start`): two more readings of a 125 s window at 2 frames a
    second, with their own steps back and refine windows. A second start (the same one on the file's clock) is read
    the same way when the first holds no roll.

    Args:
        path: The media file (read only).
        duration_ms: Its duration.
        is_episode: Picks the default tail when ``tail_s`` is None: the last 450 s instead of 900 s.
        tail_s: The length of the tail to read, overriding both (the user's window in Settings); None = by kind.
        ffmpeg: ffmpeg binary.
        detect_boxes: Text boxes per chunk of luma planes.
        gpu: The worker's GPU type, None on a CPU worker.
        gpu_device_path: The worker's device.
        cancel_check: True once the job is cancelled.
        phase: Shows the step on the worker row.
        earliest_start_s: The earliest credits start the decision keeps for this file
            (``decide_model.earliest_credits_start_ms``): the steps after the first stop 30 s before it, the story a
            start there needs. None reads the first step only.
        pause_check: True while everything is paused (Pause all, quiet hours, the job's schedule's stop time): the
            running decode's ffmpeg stops where it is and no decode starts until the resume (``frames.run_decode``),
            and the time limits leave the pause out, the look-back's shared one included.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads`` (``frames.decode_command``); None on a CPU worker.
        read_text: The words on luma planes (``TextDetectorPool.read_text``): the card the start lands on is read, and
            a start on prose cards moves past them (:func:`past_prose`). None reads no card.
        progress_callback: The file's progress callback; each decode reports its own percent, speed and ETA to it
            (``frames.run_decode``).
        online_starts_s: Where the online sources put the credits start (:func:`online_credits_starts_ms`), in the
            order to read them; empty for none. Only an episode's, inside its tail, are read at.
        server_sections_s: The servers' own credits sections (start, end or None for the file's end), in seconds; the
            ones the answer's sections don't cover are read and kept when their words prove them credits
            (:func:`_proven_server_sections`), the answer's only sections when the tail held no roll. Empty for none.
            An episode file holding several episodes (:func:`decide_model.episode_parts`) has the end of each but the
            last read the same way, each with a time limit of its own.
        original_title: A film's title in its original language, as its server gives it; its end title card may read it
            instead of the name the file carries (:func:`credit_words.title_keys_of`). None for none.

    Returns:
        The start, the end, and the rows they came from, with the scale they were read at.

    Raises:
        frames.GpuReadNothingError: A GPU decode gave no frames. A keyframe pass gives none only when no keyframe
            follows its start anywhere in the file (a VP9 tail whose container flags none, or a file cut short before
            it): a window without one gives the first keyframe after it instead.
        frames.GpuDecodeError: A GPU decode failed.
        frames.DecodeTimeoutError: A decode, or the start time or video packet probe before them, ran past its time
            limit.
        frames.FrameDecodeError: ffprobe couldn't read the start time, either probe wasn't started (earlier ffprobes
            being stuck), or ffmpeg couldn't decode the frames.
        frames.DecodeCancelledError: The job was cancelled before or during a decode.
        TextDetCancelledError: The job was cancelled while text detection waited for a helper (either reading).
        TextDetUnavailableError: Text detection couldn't answer.
    """
    show = phase or (lambda _text: None)
    show(READING_PHASE)
    start_time_s = frames.container_start_s(path, ffmpeg, cancel_check=cancel_check)
    thinning = frames.keyframe_thinning(path, ffmpeg, cancel_check=cancel_check)
    # One freeze for every decode of the file, so the time it holds adds up for the look-back's shared limit.
    decode = {"ffmpeg": ffmpeg, "gpu": gpu, "gpu_device_path": gpu_device_path, "detect_boxes": detect_boxes,
              "cancel_check": cancel_check, "start_time_s": start_time_s,
              "download_format": thinning.download_format, "pause_check": Freeze.of(pause_check),
              "ffmpeg_threads": ffmpeg_threads, "progress_callback": progress_callback,
              "duration_s": duration_ms / 1000.0}  # fmt: skip
    tail_start = frames.tail_start_s(
        duration_ms,
        tail_s=frames.tail_length_s(is_episode=is_episode, duration_ms=duration_ms) if tail_s is None else tail_s,
    )
    read = functools.partial(read_credits, path, duration_ms=duration_ms, tail_start=tail_start, decode=decode,
                             thinning=thinning, earliest_start_s=earliest_start_s, show=show)  # fmt: skip
    found = the_roll(path, read)
    # The tail's rows run to the end of the file (an online start's reading stops at its window).
    picture_end = picture_end_s(found.key_rows, duration_ms / 1000.0)
    if found.start_s is None and is_episode:
        for online_start_s in online_starts_s:
            if online_start_s < tail_start:
                continue
            found = found.through(Step.ONLINE_START)
            at_online_start = read_at_online_start(path, online_start_s, duration_ms, decode, thinning, show)
            if at_online_start is not None:
                found = at_online_start.through(*(found.steps or ()))
                break
            found = found.through(Step.LARGER_FRAMES)  # read there too before it found nothing
    if read_text is None:
        return found
    own_titles = credit_words.title_keys(path) | credit_words.title_keys_of(original_title)
    # A show puts its own title on screen mid-episode as often as at its end: only a film's title card is credits.
    titles = frozenset() if is_episode else own_titles
    # A file holding several episodes ends each but the last with credits of its own, around where it ends: each such
    # edge is read like a server's section, and kept only where credit words prove it.
    edges_s = (
        [(lo / 1000, hi / 1000) for lo, hi in part_edges_ms(duration_ms, episode_parts(path))] if is_episode else []
    )
    sections_of = functools.partial(with_server_sections, path, decode=decode, read_text=read_text, show=show,
                                    earliest_start_s=earliest_start_s, titles=titles, edges_s=edges_s)  # fmt: skip

    def check(found: CreditsTextResult) -> CreditsTextResult:
        checked = sections_of(found, server_sections_s=server_sections_s)
        # Each edge has a time limit of its own.
        for edge in edges_s:
            reads = min(EDGE_MAX_READS, (edge[1] - edge[0]) / EDGE_STEP_S)
            limit_s = max(SERVER_SECTIONS_TIMEOUT_S, reads * EDGE_READ_S)
            checked = sections_of(checked, server_sections_s=[edge], timeout_s=limit_s, kind=EPISODE_EDGE)
        return checked

    # Right before its credits, a show's logo card is the ending's as much as a film's title card is.

    def finish(found: CreditsTextResult) -> CreditsTextResult:
        read_on = read_on_sections(path, check(found), decode=decode, read_text=read_text, show=show, picture_end=picture_end,
                           titles=own_titles)  # fmt: skip
        return (
            without_scenes(path, read_on, decode=decode, show=show, picture_end=picture_end) if is_episode else read_on
        )

    if found.start_s is None:
        return finish(found)
    try:
        found = past_prose(path, found, decode=decode, read_text=read_text, show=show)
    except (frames.GpuDecodeError, TextDetShuttingDownError):
        # As at 640x360: a GPU failure is the worker's CPU rerun of the file, and the app stopping is no answer.
        raise
    except (frames.FrameDecodeError, TextDetUnavailableError) as exc:
        # The answer was found: a card that can't be read (a slow or stalled decode, a helper that died) keeps the start
        # where the roll's frames put it, rather than losing the answer or reading the file again every day.
        logger.warning("Kept the credits start of {} at {:.1f} s: reading the card there failed: {}",
                       os.path.basename(path), found.start_s, exc)  # fmt: skip
    try:
        found = find_sections(path, found, decode=decode, read_text=read_text, show=show, tail_start_s=tail_start,
                          earliest_start_s=earliest_start_s, picture_end=picture_end,
                          is_episode=is_episode)  # fmt: skip
    except FILES_OWN_FAILURES:
        # The worker's CPU rerun, a mount that stalled and a reader that can't answer are the file's, as in the main
        # read: the sections are asked again, not stored as missing.
        raise
    except frames.FrameDecodeError as exc:
        # A timeout or a file no decoder reads: the roll's answer stands without its sections, rather than being lost
        # or read again every day.
        logger.warning("Kept the credits of {} without sections: reading them failed: {}", os.path.basename(path), exc)
        return without_scenes(path, found, decode=decode, show=show, picture_end=picture_end) if is_episode else found
    return finish(found)


def detect_credits_text(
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
    """The local detector: a credits candidate from the file's on-screen credit roll.

    A job paused on its own doesn't block the worker here: one file's decode is bounded, and the job pauses
    between files. Everything paused (``pause_check``) freezes the running decode where it is, as previews' FFmpeg.

    The file is decoded on the worker's GPU, whatever its codec, with the worker's own ``ffmpeg_threads``. Text
    detection runs on the worker's GPU as its own self-test decides.

    A GPU decode that exits cleanly without a frame (``frames.GpuReadNothingError``) isn't taken as the GPU's failure:
    the same file is read again here on the CPU, as the worker's CPU rerun would read it. Frames there make it a GPU
    fallback (on the worker's row, and a warning); none there either, with the file's video stopping before its tail, is
    a file cut short (``CUT_SHORT``), recorded and not read again until it or its stated length changes. A CPU worker's
    reading, or a CPU rerun's, that finds no frame of the tail is measured the same way.

    Args:
        rec: The file (its identity matches the disk: the pipeline just checked).
        ctx: The job's context (``config.ffmpeg_path``, ``store``, ``now``, ``force``).
        gpu: The worker's GPU type, None on a CPU worker.
        gpu_device_path: The worker's device.
        phase_callback: Worker row step text.
        cancel_check: True once the job is cancelled.
        pause_check: True while everything is paused (:func:`find_credits`); None never pauses.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads``; None on a CPU worker and for the CPU rerun.
        fallback_callback: Shows on the worker's row that text detection was read on the CPU although the worker has
            a GPU (``TextDetectorPool.detect_boxes``'s ``on_cpu``), or that the GPU read no frames where the CPU did. A
            GPU decode that failed otherwise reruns the whole file on the CPU through the worker instead, which shows
            that on its row itself.
        gpu_worker: Whether a GPU worker runs the file. On its CPU rerun (``gpu`` None) text detection gets a CPU
            helper of its own instead of one of the CPU workers' (``TextDetectorPool.detect_boxes``).
        progress_callback: The worker row's progress callback (:func:`find_credits`).

    Returns:
        One candidate per credits section (the one holding the roll flagged ``credit_roll``; its end None when it
        runs to the end of the file). With no credit roll ("nothing found"), none, or only the candidate saying the
        file's credits chapter sits on story (:func:`story_chapter_evidence`), which can also go beside the sections.
        Either way based on :data:`LOOK_BACK_BASIS`.

    Raises:
        CodecNotSupportedError: The GPU decode failed (not by reading no frames); the worker reruns the file on the
            CPU.
        DetectorUnavailableError: No answer this time (duration unknown, decode failed, timed out now or in the last
            day, the file cut short now or before, cancelled, text detection failed); no answer is stored (a decode
            error or a file cut short is recorded as the file's detector failure). A failure of the 640x360 reading
            alone that doesn't raise (:func:`find_credits`: not on the GPU, a cancel, the app stopping, or a timeout
            of a tail without an answer) is not one: that stores the 320x180 answer or "nothing found". Nor is a card
            at the start that can't be read (the same failures): that stores the start the roll gave.
    """
    from ...nodes import remote_ops
    from ...nodes.executor import current_placement
    from ...processing.ffmpeg_exits import FALLBACK_CODEC, CodecNotSupportedError
    from ..pipeline_context import DetectorAnswer, DetectorUnavailableError

    reason = gives_up(rec, ctx)
    if reason is not None:
        # A file cut short was counted failed on the run that found it; a redo only repeats the stored reason.
        raise DetectorUnavailableError(reason, this_file=not reason.startswith(CUT_SHORT))
    # The process's one pool: never closed here, since closing it ends it for every later file.
    pool = get_textdet_pool()
    name = os.path.basename(rec.canonical_path)
    ffmpeg = ctx.config.ffmpeg_path
    online_starts_ms = online_credits_starts_ms(rec, ctx)
    server_sections_ms = server_credits_sections_ms(rec, ctx)

    def read(device: str | None, device_path: str | None, threads: int | None) -> CreditsTextResult:
        common: dict[str, Any] = {
            "duration_ms": cast(int, rec.duration_ms),
            "is_episode": rec.season_key is not None,
            "tail_s": file_tail_s(rec, ctx),
            "ffmpeg": ffmpeg,
            "gpu": device,
            "gpu_device_path": device_path,
            "cancel_check": cancel_check,
            "phase": phase_callback,
            "earliest_start_s": file_earliest_start_s(rec, ctx),
            "pause_check": pause_check,
            "ffmpeg_threads": threads,
            "progress_callback": progress_callback,
        }
        if rec.original_title:
            common["original_title"] = rec.original_title
        if online_starts_ms:
            common["online_starts_s"] = [start_ms / 1000.0 for start_ms in online_starts_ms]
        if server_sections_ms:
            common["server_sections_s"] = [
                (start_ms / 1000.0, None if end_ms is None else end_ms / 1000.0)
                for start_ms, end_ms in server_sections_ms
            ]
        text_worker = gpu_worker or gpu is not None
        if current_placement() is not None:
            # A remote worker reads on its node, with the node's own text detection; its CPU notes come back here.
            return remote_ops.find_credits(
                rec.canonical_path, gpu_worker=text_worker, on_cpu=fallback_callback, **common
            )
        return find_credits(
            rec.canonical_path,
            detect_boxes=lambda planes: pool.detect_boxes(
                planes,
                gpu=device,
                gpu_device_path=device_path,
                gpu_worker=text_worker,
                on_cpu=fallback_callback,
                cancel_check=cancel_check,
            ),
            read_text=lambda planes: pool.read_text(
                planes,
                gpu=device,
                gpu_device_path=device_path,
                gpu_worker=text_worker,
                on_cpu=fallback_callback,
                cancel_check=cancel_check,
            ),
            **common,
        )

    try:
        try:
            result = read(gpu, gpu_device_path, ffmpeg_threads)
        except frames.GpuReadNothingError as exc:
            # A GPU that silently misses frames and a file cut short look the same here: the CPU (the worker model's
            # fallback, as a failed decode's rerun) reads the file again, and only frames there make it the GPU's miss.
            logger.info("{}: {}; checking on CPU", name, exc)
            if phase_callback is not None:
                phase_callback(CPU_RECHECK_PHASE)
            result = read(None, None, None)
            if result.key_rows:
                gpu_missed(name, fallback_callback)
        if not result.key_rows:
            cut_short = cut_short_failure(rec, ctx, ffmpeg, cancel_check)
            if cut_short is not None:
                # Kept for this file as it is (a new identity drops it): not read again, and rule 3 stops waiting.
                ctx.store.set_detector_failure(rec.id, Source.CREDITS_TEXT, cut_short)
                logger.warning("Credit text can't be read for {}: {}", name, cut_short)
                raise DetectorUnavailableError(cut_short, this_file=True)
    except frames.GpuDecodeError as exc:
        # The kind tells the worker whether another GPU is worth a try: a read error or a stall isn't this GPU's doing.
        raise CodecNotSupportedError(str(exc), kind=exc.fallback_kind or FALLBACK_CODEC) from exc
    except (frames.DecodeCancelledError, TextDetCancelledError) as exc:
        raise DetectorUnavailableError("cancelled") from exc
    except frames.DecodeTimeoutError as exc:
        now = ctx.now()
        identity = FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns)
        ctx.store.record_credits_text_timeout(identity, now, forget_before=now - TIMEOUT_RETRY)
        raise DetectorUnavailableError(str(exc), this_file=True, timed_out=True) from exc
    except frames.ReadStalledError as exc:
        raise DetectorUnavailableError(str(exc), this_file=True, timed_out=True) from exc
    except frames.FrameDecodeError as exc:
        # Kept for this file as it is (a new identity drops it): rule 3 stops waiting for an answer it may never get.
        if not is_shutting_down():  # a stop kills ffmpeg with the app: nothing about the file
            ctx.store.set_detector_failure(rec.id, Source.CREDITS_TEXT, str(exc) or type(exc).__name__)
        raise DetectorUnavailableError(str(exc), this_file=True) from exc
    except TextDetUnavailableError as exc:
        raise DetectorUnavailableError(str(exc), this_file=True) from exc
    steps = None if result.steps is None else frozenset(result.steps)
    if result.start_s is None:
        logger.debug("No credit roll in the end of {}", os.path.basename(rec.canonical_path))
        unread_at = ctx.now() if result.server_sections_unread else None
        chapter_ms = credits_chapter_hint_ms(rec, ctx) if result.story_spans else None
        story = story_chapter_evidence(result, chapter_ms, cast(int, rec.duration_ms))
        basis = nothing_found_basis(online_starts_ms, server_sections_ms, chapter_ms if story else None, unread_at)
        return DetectorAnswer(story, basis, steps)
    chapter_ms = credits_chapter_hint_ms(rec, ctx)
    story = story_chapter_evidence(result, chapter_ms, cast(int, rec.duration_ms))
    chapter_label = "" if chapter_ms is None or story else chapter_origin(result, chapter_ms)
    return DetectorAnswer((*section_candidates(result, chapter_label), *story), answer_basis(chapter_ms), steps)


def credits_text_spec() -> LocalDetectorSpec:
    """The detector as the pipeline registers it: credits only, on a worker whenever it decodes, answers kept per file
    identity. It reads every file whose credits aren't locked, whoever decided them (``reads_every_answer``): only the
    file's own frames give its sections and first card, and a release's "Credits" chapter is often off the first card.
    A check read of a decided file that times out or stalls is not asked again at this version (``check_gave_up``).

    Returns:
        Its spec.
    """
    from ..pipeline_context import LocalDetectorSpec

    return LocalDetectorSpec(
        source=Source.CREDITS_TEXT,
        types=frozenset({MarkerType.CREDITS}),
        detect=detect_credits_text,
        version=CREDITS_TEXT_VERSION,
        version_of=credits_answer_version,
        version_step=WINDOW_VERSION_STEP,
        changes=CREDITS_TEXT_CHANGES,
        due=credits_text_due,
        needs_worker=credits_text_needs_worker,
        failed_here=credits_text_failed_here,
        reads_every_answer=True,
        check_gave_up=check_gave_up_signature,
    )
