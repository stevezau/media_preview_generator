"""One file's frames, from the frame cache, another server's preview or FFmpeg, held under the file's lock."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from ..library_health.failures import record_failure
from ..library_health.models import Feature
from ..logging_config import per_file_logger
from ..nodes import executor, remote_ops
from ..output.plex_hash import SourceFingerprint
from ..utils import JOB_CONTINUES
from .ffmpeg_exits import (
    FALLBACK_CODEC,
    NO_DECODER_SUMMARY,
    CancellationError,
    CodecNotSupportedError,
    FfmpegStartError,
    WorkingFolderError,
    gpu_fallback_announcement,
    working_folder_failure,
)
from .file_waits import FileMustWait
from .frame_cache import FrameCache, get_frame_cache
from .generator import generate_images
from .preview_sources import SourceFile, frame_extraction_key
from .publish_results import MultiServerResult, MultiServerStatus

if TYPE_CHECKING:
    from ..config import Config
    from ..servers.registry import ServerRegistry

# Where a set of frames came from, as each publisher's result reports it to the Job UI.
EXTRACTED = "extracted"
CACHE_HIT = "cache_hit"
# How long a file is kept aside for another job that is making its previews, before a worker looks again.
OTHER_JOB_LIMIT_S = 600.0


@dataclass(frozen=True)
class Frames:
    """The thumbnails on disk for one file, ready to publish."""

    frame_dir: str
    count: int
    origin: str
    # FFmpeg had to decode the whole file because its snapshot frames were too far apart.
    slow_path: bool = False
    # Seconds into the file where its video really ends, when well before the runtime it states.
    cut_short_s: float | None = None
    no_decoder: bool = False


@dataclass
class FrameSlot:
    """One file's folder in the frame cache, while its lock is held.

    Extraction and unpacking a preview file empty the folder first. Until the new frames are stored, an entry left from
    before (a regenerate skips the lookup) describes frames that are gone, and frames written since have no entry.
    """

    cache: FrameCache
    canonical_path: str
    extraction_key: tuple[int, int, str]
    source_fingerprint: SourceFingerprint
    unstored: bool = False

    def cached(self) -> Frames | None:
        entry = self.cache.get(self.canonical_path, extraction_key=self.extraction_key)
        if entry is None:
            return None
        return Frames(str(entry.frame_dir), entry.frame_count, CACHE_HIT)

    def folder(self) -> str:
        return str(self.cache.frame_dir_for(self.canonical_path))

    def store(self, frame_dir: str, frame_count: int) -> None:
        self.cache.put(
            self.canonical_path,
            frame_dir=Path(frame_dir),
            frame_count=frame_count,
            extraction_key=self.extraction_key,
            source_fingerprint=self.source_fingerprint,
        )
        self.unstored = False


@contextmanager
def held_frame_slot(
    config: Config,
    canonical_path: str,
    source_fingerprint: SourceFingerprint,
    cancel_check: Callable[[], bool] | None,
    *,
    may_wait: bool = False,
) -> Iterator[FrameSlot]:
    """Hold the file's generation lock, dropping the slot on the way out when its frames weren't stored.

    A second webhook for the same file within the cache's TTL waits here, then skips FFmpeg. With ``may_wait`` it waits
    in its job instead, which takes no worker. The lock is needed for a regenerate too, which never reads the cache: it
    empties the shared folder before extracting, and another dispatch for the same path could be reading those JPGs to
    build its BIF.

    Raises:
        CancellationError: Cancelled while another job held the file.
        FileMustWait: With ``may_wait``, another job holds the file.
    """
    # Anchored at ``tmp_folder``, which stays the same across jobs, not at the per-job ``working_tmp_folder``: the
    # cache has to outlive a job. An empty root would put it in the working directory (often ``/`` under gunicorn).
    root = getattr(config, "tmp_folder", None) or getattr(config, "working_tmp_folder", "") or tempfile.gettempdir()
    cache = get_frame_cache(base_dir=os.path.join(root, "frame_cache"))
    extraction_key = frame_extraction_key(config)
    slot = FrameSlot(cache, canonical_path, extraction_key, source_fingerprint)
    lock = cache.generation_lock(canonical_path)
    while not lock.acquire(timeout=0.5):
        if cancel_check and cancel_check():
            raise CancellationError("Cancelled while waiting for another job on the same file")
        if may_wait:
            logger.info(
                "Another job is making the previews of {}. This job goes on with it once that is done; the worker "
                "takes other files meanwhile.",
                canonical_path,
            )
            raise FileMustWait("another job", lambda: not lock.locked(), OTHER_JOB_LIMIT_S)

    try:
        yield slot
    finally:
        if slot.unstored:
            cache.invalidate(canonical_path)
        lock.release()


def extract_frames(
    slot: FrameSlot,
    source: SourceFile,
    registry: ServerRegistry,
    config: Config,
    *,
    gpu: str | None,
    gpu_device_path: str | None,
    progress_callback,
    ffmpeg_threads_override: int | None,
    cancel_check,
    pause_check,
    phase_callback,
) -> Frames | MultiServerResult:
    """Run FFmpeg into the file's slot.

    Returns:
        The frames, or the file's result when there's nothing to publish.

    Raises:
        CodecNotSupportedError: The worker sends the file to another GPU or the CPU.
        CancellationError: The job was cancelled.
        executor.NodeUnavailableError: The worker gives the file back to the queue.
        executor.FileNotVisibleError: The same.
    """
    canonical_path = source.path
    frame_dir = slot.folder()
    os.makedirs(frame_dir, exist_ok=True)
    if phase_callback:
        phase_callback("Extracting frames with FFmpeg…")
    logger.info("Extracting frames for {}", canonical_path)
    # One FFmpeg run may serve several servers, whose own result lines name each one.
    logger.info(
        "{}: starting FFmpeg on {} ({}) using {} (frames in {})",
        canonical_path,
        gpu or "the CPU",
        getattr(config, "server_display_name", None) or "shared",
        gpu_device_path or "no device",
        frame_dir,
    )
    # A remote worker's frames come from its node; everything around them stays here.
    extract = remote_ops.generate_images if executor.current_placement() else generate_images
    slot.unstored = True
    slow_path = False
    cut_short_s: float | None = None

    def note_slow_path() -> None:
        nonlocal slow_path
        slow_path = True

    def note_cut_short(video_end_s: float) -> None:
        nonlocal cut_short_s
        cut_short_s = video_end_s

    # A node's run doesn't report where the file ends.
    local_only = {} if executor.current_placement() else {"cut_short_callback": note_cut_short}
    try:
        generated = extract(
            canonical_path,
            frame_dir,
            gpu,
            gpu_device_path,
            config,
            progress_callback,
            ffmpeg_threads_override=ffmpeg_threads_override,
            cancel_check=cancel_check,
            pause_check=pause_check,
            slow_path_callback=note_slow_path,
            **local_only,
        )
    except CodecNotSupportedError as exc:
        # The file went away mid-run: no other GPU or CPU can read it, so it isn't a GPU failure.
        if (gone := source.gone_result(registry)) is not None:
            logger.debug("GPU run stopped for {}: the file is no longer on disk ({})", canonical_path, exc)
            return gone
        # Re-raised so the worker sends the file to another GPU or the CPU; not a publisher failure. Worded by
        # the real cause: a stall or an I/O error is the disk's, not a codec the GPU doesn't support.
        logger.info("{}", gpu_fallback_announcement(getattr(exc, "kind", FALLBACK_CODEC), canonical_path))
        raise
    except CancellationError:
        # Cancellation (job cancelled / container restart mid-FFmpeg) is
        # NOT a frame-extraction failure — don't log the scary "corrupt
        # video file" traceback or mark it FAILED here. Re-raise so the
        # worker's CancellationError handler records it cleanly.
        logger.info("Frame extraction cancelled for {}. Stopping this file.", canonical_path)
        raise
    except (executor.NodeUnavailableError, executor.FileNotVisibleError):
        raise  # not this file's failure: the worker gives it back to the queue
    except WorkingFolderError as exc:
        # The folder's condition, not the file's: no traceback, and nothing of the run is published.
        message = working_folder_failure(exc, getattr(config, "tmp_folder", None))
        logger.error("{}: {}", canonical_path, message)
        return MultiServerResult(canonical_path=canonical_path, status=MultiServerStatus.FAILED, message=message)
    except FfmpegStartError as exc:
        logger.error("{}: {}", canonical_path, exc)
        return MultiServerResult(canonical_path=canonical_path, status=MultiServerStatus.FAILED, message=str(exc))
    except Exception as exc:
        return _extraction_failed(source, registry, exc)

    return Frames(
        frame_dir,
        int(generated[1]),
        EXTRACTED,
        slow_path=slow_path,
        cut_short_s=cut_short_s,
        no_decoder=generated[-1] == NO_DECODER_SUMMARY,
    )


def _extraction_failed(source: SourceFile, registry: ServerRegistry, exc: Exception) -> MultiServerResult:
    # It passed the up-front check and went away since (an upgrade replacing it mid-run).
    if (gone := source.gone_result(registry)) is not None:
        logger.debug(
            "Frame extraction stopped for {}: the file is no longer on disk ({}: {})",
            source.path,
            type(exc).__name__,
            exc,
        )
        return gone
    logger.exception(
        "Could not extract preview frames from {} ({}: {}). "
        "The file is marked failed. It may be damaged, use an unsupported codec, or hit a crash in "
        "FFmpeg's hardware acceleration. " + JOB_CONTINUES + " The app log has the traceback. If it keeps "
        "happening on the same file, turn hardware acceleration off in Settings → Processing options → GPU device tuning.",
        source.path,
        type(exc).__name__,
        exc,
    )
    return MultiServerResult(
        canonical_path=source.path,
        status=MultiServerStatus.FAILED,
        message=f"Frame generation failed: {exc}",
    )


def no_frames_result(frames: Frames, source: SourceFile, registry: ServerRegistry) -> MultiServerResult | None:
    """The file's result when there is not one frame to publish, else None."""
    if frames.count != 0:
        return None
    canonical_path = source.path
    if frames.no_decoder:
        # Already logged, once, by the FFmpeg run that found it.
        record_failure((Feature.PREVIEWS,), canonical_path, NO_DECODER_SUMMARY)
        return MultiServerResult(
            canonical_path=canonical_path, status=MultiServerStatus.NO_FRAMES, message=NO_DECODER_SUMMARY
        )
    # FFmpeg found the file gone (an upgrade replacing it mid-run): the same outcome as the checks around it.
    if frames.origin == EXTRACTED and (gone := source.gone_result(registry)) is not None:
        return gone
    # The guidance is in the message too: the Files panel's Details cell shows it, without the log.
    message = (
        "FFmpeg produced 0 frames. The file may be damaged, use a codec "
        "this FFmpeg can't read, or have an empty video stream. Try playing "
        "it in a media player."
    )
    per_file_logger.info(
        "FFmpeg ran but produced no preview frames for {}. The file may be damaged, use a codec "
        "this FFmpeg can't read, or have an empty video stream. It is skipped.",
        canonical_path,
    )
    record_failure((Feature.PREVIEWS,), canonical_path, message)
    return MultiServerResult(canonical_path=canonical_path, status=MultiServerStatus.NO_FRAMES, message=message)
