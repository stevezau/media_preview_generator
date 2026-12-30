"""Independent, source-checked chapter image work within a Previews job."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast

from loguru import logger
from PIL import Image
from requests import RequestException

from ..media.ffprobe import ProbeError, ProbeStalledError, ProbeTimeoutError, ffprobe_path_for, probe_media
from ..output.plex_hash import (
    SourceFileChangedError,
    SourceFingerprint,
    calculate_plex_hash,
    get_source_fingerprint,
    same_source,
)
from ..output.temp_files import remove_stale_temps
from ..path_mapping import expand_path_mapping_candidates
from ..plex_db.errors import Capability, PublishError
from ..results_versions.registry import CHAPTER_THUMBNAILS_VERSION
from ..servers.plex_chapters import (
    ChapterCode,
    chapter_image_path,
    chapter_images_folder,
    chapter_manifest_path,
    chapter_url,
    is_our_chapter_url,
)
from ..utils import PERMISSION_ERRNOS, atomic_write_bytes
from .chapter_recovery import CHAPTER_IMAGE_WIDTH, inspect_seek_index, recover_bif_frame
from .ffmpeg_exits import (
    FOLDER_WRITE_ERRNOS,
    FOLDER_WRITE_TEXT,
    STALL_WATCHDOG_LINE,
    CancellationError,
    folder_write_errno,
    folder_write_fix,
)
from .ffmpeg_runner import (
    ACTIVE_TIMEOUT_LINE,
    DIAGNOSTIC_LIMIT_LINE,
    OutputFolder,
    create_ffmpeg_runner,
    has_hevc_parameter_failure,
    is_matroska_corruption_line,
)
from .filter_chain import build_hdr10_zscale_chain
from .hdr_detection import track_dynamic_range
from .media_details import read_media_info

if TYPE_CHECKING:
    from ..config import Config
    from ..servers.base import MediaServer, ServerConfig
    from ..servers.plex_chapters import Chapter, ChapterTarget

_QUALITY = 4
# The temp folder each frame is extracted into and the temp file the manifest is written through, both in the bundle's
# Chapters folder, with the eight characters ``tempfile`` adds.
_FRAME_TEMP_PREFIX = ".mpg-chapter-"
_MANIFEST_TEMP_PREFIX = ".mpg-chapters-"
_FRAME_TEMP_NAME = re.compile(re.escape(_FRAME_TEMP_PREFIX) + r"[a-z0-9_]{8}")
_MANIFEST_TEMP_NAME = re.compile(re.escape(_MANIFEST_TEMP_PREFIX) + r"[a-z0-9_]{8}\.json")
# How close to the reported end a chapter with no frame counts as past the last one: MediaInfo's video duration ran
# 1.4 s past the last frame on a Blu-ray rip.
_END_SLACK_MS = 2000
# How far before such a chapter the second seek starts: Plex can round a final chapter past the last frame.
_STEP_BACK_MS = 1000
# A chapter this much after the reported end is outside the video however its times were rounded.
_ROUNDING_MARGIN_MS = 1000
# What one seek may take and print: a damaged file can stall or repeat one complaint without end.
_SEEK_TIME_LIMIT_S = 300
_SEEK_STDERR_LIMIT_BYTES = 4 * 1024 * 1024
_SEEK_LINE_LIMIT_CHARS = 8192
_LOCKS = tuple(threading.Lock() for _ in range(64))


class UnsupportedChapterFormatError(RuntimeError):
    """No safe chapter color conversion is available for this source."""

    code = ChapterCode.UNSUPPORTED_SOURCE


class ChapterPastEndError(ValueError):
    """A chapter starts after the video ends, so no frame exists for it."""


class ChapterSeekError(RuntimeError):
    """Seeking failed on this source, so its remaining chapters come from the preview file or not at all.

    Attributes:
        cause: The name the manifest records on an image recovered after this failure.
        repeatable_reason: Why the same bytes fail the same way again; None when a later attempt can work.
    """

    cause: ClassVar[str]
    repeatable_reason: ClassVar[str | None] = None


class ChapterExtractionStalledError(ChapterSeekError, TimeoutError):
    """The managed runner stopped a seek; defer the rest of this source."""

    cause = "seek_timeout"


class ChapterSourceCorruptionError(ChapterSeekError):
    """The demuxer identified malformed container data while extracting."""

    cause = "corruption"
    repeatable_reason = "damaged container data"


class ChapterDecoderCompatibilityError(ChapterSeekError):
    """FFmpeg could not initialize the source's HEVC parameter sets."""

    cause = "decoder_compatibility"
    repeatable_reason = "HEVC parameters could not be initialized"


class ChapterDiagnosticFloodError(ChapterExtractionStalledError):
    """FFmpeg was killed for exceeding the stderr cap; the same bytes will flood it again."""

    cause = "diagnostic_flood"
    repeatable_reason = "FFmpeg produced excessive diagnostic output"


class ChapterFolderError(RuntimeError):
    """The Plex config folder refused a write. No chapter of the file can be written until that is fixed."""

    def __init__(self, code: int) -> None:
        super().__init__(
            f"Couldn't write chapter thumbnails to the Plex config folder: {FOLDER_WRITE_TEXT[code][0]}. "
            f"{folder_write_fix(code)}, then run the job again."
        )


def _refused_bundle_write(exc: OSError, folder: Path) -> ChapterFolderError | None:
    """The folder error ``exc`` stands for, None when it isn't the chapter folder refusing a write.

    A full, over-quota or read-only disk only fails a write. A permission error can also come from reading the video,
    so it counts only for a path in ``folder`` or one of the folders above it.
    """
    if exc.errno not in FOLDER_WRITE_ERRNOS:
        return None
    if exc.errno in PERMISSION_ERRNOS:
        refused = Path(os.fsdecode(exc.filename)) if exc.filename else None
        if refused is None or not (refused.is_relative_to(folder) or folder.is_relative_to(refused)):
            return None
    return ChapterFolderError(exc.errno)


def _check_folder_write(returncode: int, stderr: list[str], folder: Path) -> None:
    """Raise ``ChapterFolderError`` when FFmpeg's run failed because ``folder`` refused its image."""
    code = folder_write_errno(returncode, stderr, str(folder)) if returncode != 0 else None
    if code is not None:
        raise ChapterFolderError(code)


# In the order a manifest with several recorded causes is judged.
_REPEATABLE_SEEK_ERRORS: tuple[type[ChapterSeekError], ...] = (
    ChapterSourceCorruptionError,
    ChapterDecoderCompatibilityError,
    ChapterDiagnosticFloodError,
)


def _repeatable_reason(exc: Exception) -> str | None:
    """Short reason when this failure will repeat identically on the same file, else None.

    Timeouts, watchdog stops, signals, cancellation, Plex/ffprobe errors and generic FFmpeg exits are never
    repeatable: a plain exit 1 also covers a flaky mount or low memory.
    """
    return exc.repeatable_reason if isinstance(exc, ChapterSeekError) else None


def _recorded_seek_error(images: dict[str, dict]) -> ChapterSeekError | None:
    """The seek failure an earlier attempt met on this source, when the same bytes fail that way again.

    A recorded stall, or a cause this version doesn't know, may be over: the missing chapters are seeked again.

    Args:
        images: The manifest's entries by chapter index.
    """
    causes = {(entry.get("recovery") or {}).get("cause") for entry in images.values()}
    for error in _REPEATABLE_SEEK_ERRORS:
        if error.cause in causes:
            return error("Earlier chapter seeking failed on this source; no source-verified preview frame is available")
    return None


def _check_fatal_extraction(returncode: int, stderr: list[str], start_ms: int) -> None:
    """Reject proven container/decoder failures and bounded controller stops."""
    if any(is_matroska_corruption_line(line) for line in stderr):
        raise ChapterSourceCorruptionError(
            f"Chapter extraction failed at {start_ms}ms: malformed Matroska container data; "
            "remaining chapter attempts stopped. Completed images are preserved."
        )
    if has_hevc_parameter_failure(stderr):
        # A later decodable keyframe can produce rc=0 with the wrong image.
        # Never treat that as proof that the requested timestamp was decoded.
        raise ChapterDecoderCompatibilityError(
            f"Chapter extraction failed at {start_ms}ms: HEVC video parameters could not be initialized by FFmpeg. "
            "Automatic retries stopped; existing previews are preserved. "
            "Check decoder compatibility or the source metadata before retrying."
        )
    if DIAGNOSTIC_LIMIT_LINE in stderr:
        raise ChapterDiagnosticFloodError(
            f"Chapter extraction at {start_ms}ms produced excessive diagnostic output; remaining chapter attempts stopped."
        )
    if STALL_WATCHDOG_LINE in stderr or ACTIVE_TIMEOUT_LINE in stderr:
        raise ChapterExtractionStalledError(
            f"Chapter extraction stalled at {start_ms}ms and was stopped by the watchdog; "
            "remaining chapter attempts stopped. Completed images are preserved."
        )


@dataclass(frozen=True)
class ChapterOutcome:
    """Chapter completion independent of an item's scrubber result."""

    status: str
    completed: int = 0
    total: int = 0
    message: str = ""
    retryable: bool = False

    def to_dict(self) -> dict:
        """Return the persisted and displayed artifact outcome."""
        return asdict(self)


@dataclass
class ChapterPlan:
    """One server's chapters for one file and the local source they describe.

    ``prepare_chapters`` fills in the target, folder and outcome.
    """

    server: MediaServer
    canonical_path: str
    source_fingerprint: SourceFingerprint
    # Unset (``Path()``) until a Plex target resolves; every reader returns early without a target.
    folder: Path
    profile: dict
    target: ChapterTarget | None = None
    outcome: ChapterOutcome = field(default_factory=lambda: ChapterOutcome("queued"))

    @property
    def manifest_path(self) -> Path:
        """Return the app-owned completion manifest beside the JPEGs."""
        return chapter_manifest_path(self.folder)


def chapter_failure(exc: Exception, completed: int = 0, total: int = 0) -> ChapterOutcome:
    from ..utils import redact_secrets

    code = getattr(exc, "code", "")
    if code in {ChapterCode.UNSUPPORTED_SOURCE, ChapterCode.OTHER_VERSION, ChapterCode.SEVERAL_ITEMS}:
        return ChapterOutcome("skipped", completed, total, redact_secrets(str(exc)), False)
    if code == ChapterCode.NO_CHAPTERS:
        return ChapterOutcome("none", message="No chapters")
    waiting = code == ChapterCode.PENDING_INDEX
    retryable = (
        waiting
        or code == "source_changed"
        or isinstance(
            exc, SourceFileChangedError | ProbeTimeoutError | ProbeStalledError | RequestException | TimeoutError
        )
    )
    if isinstance(exc, PublishError):
        retryable = retryable or exc.state in {
            None,
            Capability.READY,
            Capability.UNREACHABLE,
            Capability.AGENT_UNAVAILABLE,
        }
    if code == "unsupported" or _repeatable_reason(exc):
        retryable = False
    message = str(exc)
    if isinstance(exc, PermissionError):
        message = f"Cannot write or read chapter files: {exc}. Check the app user's access to the source and the Plex config folder."
    return ChapterOutcome("waiting" if waiting else "failed", completed, total, redact_secrets(message), retryable)


def prepare_chapters(
    server: MediaServer,
    server_config: ServerConfig,
    canonical_path: str,
    config: Config,
    *,
    item_id_hint: int | None = None,
    cancel_check: Callable[[], bool] | None = None,
    trust_server_hash: bool = False,
    regenerate: bool = False,
    source_fingerprint: SourceFingerprint | None = None,
    reuse_recent_checks: bool = False,
) -> ChapterPlan:
    """Resolve only an enabled Plex server's exact source and chapter map.

    API or indexing failures remain separate from the existing BIF work.

    Args:
        server: The Plex server that lists the file.
        server_config: That server's saved settings; its output names the Plex config folder.
        canonical_path: The file, as this app reads it.
        config: The job's settings.
        item_id_hint: Plex's item id for the file, when the job names one.
        cancel_check: Stops the planning when it returns True.
        trust_server_hash: Bulk scans only. Use Plex's hash for the part at this exact path
            when its byte size matches, instead of reading the file (the same rule as BIF paths), and take Plex's
            empty chapter list as "no chapters" without probing the file.
        regenerate: Ignore a stored "unsupported source" or "failed before" stamp so an explicit regeneration retries
            the file.
        source_fingerprint: The caller's own stat of this file, when it just took one; saves a second stat.
        reuse_recent_checks: Covers only the read-side checks (a recent Plex identity and database check are reused);
            writes (``register_chapters`` / ``LocalChapters.register``) always prove identity again.

    Returns:
        The plan. Its ``target`` is unset when there is nothing to extract; its ``outcome`` then says why.

    Raises:
        ChapterError: ``ChapterCode.SEVERAL_ITEMS`` when no item id was given and Plex lists the file as several items.
        CancellationError: ``cancel_check`` returned True.
    """
    from ..servers.plex_chapters import ChapterError, resolve_chapter_target

    fingerprint = source_fingerprint or get_source_fingerprint(canonical_path)
    bundle_hash = None if trust_server_hash else calculate_plex_hash(canonical_path)
    plan = ChapterPlan(
        server,
        canonical_path,
        fingerprint,
        Path(),
        {
            "version": CHAPTER_THUMBNAILS_VERSION,
            "width": CHAPTER_IMAGE_WIDTH,
            "quality": _QUALITY,
            "tonemap": config.tonemap_algorithm,
        },
    )
    try:
        last_error = None
        for remote_path in expand_path_mapping_candidates(canonical_path, server.path_mappings):
            try:
                plan.target = resolve_chapter_target(
                    server, remote_path, item_id_hint=item_id_hint, reuse_recent_checks=reuse_recent_checks
                )
                break
            except ChapterError as exc:
                if exc.code != ChapterCode.PENDING_INDEX:
                    raise
                last_error = exc
        if plan.target is None:
            raise last_error or ChapterError("Waiting for Plex to index this source", code=ChapterCode.PENDING_INDEX)
        if plan.target.source_size != fingerprint[2] or bundle_hash not in (None, plan.target.bundle_hash):
            raise ChapterError("Waiting for Plex to analyse the current source", code=ChapterCode.PENDING_INDEX)
        plex_config_folder = server_config.output.get("plex_config_folder")
        if not plex_config_folder:
            raise ChapterError(f"{server.name} has no Plex config folder. Set it on the Servers page.")
        plan.folder = chapter_images_folder(plex_config_folder, plan.target.bundle_hash)
        _check_source(plan)
        stamped = None if regenerate or not plan.target.chapters else _unsupported_stamp(plan)
        if stamped:
            plan.target = None
            plan.outcome = ChapterOutcome("skipped", message=stamped)
            return plan
        if not plan.target.chapters and trust_server_hash and plan.target.analysed:
            # Plex writes the part's size and hash when it scans a file but chapters only when it analyses it, so an
            # empty list means "no chapters" only once the part has a duration and audio/video streams (``analysed``).
            # Probing every analysed chapterless file on every scan cost 38k probes on one library, none ever finding
            # chapters Plex lacked. Scanned-only parts, webhooks and targeted jobs keep the probe below.
            plan.outcome = ChapterOutcome("none", message="No chapters")
        elif not plan.target.chapters:
            if cancel_check and cancel_check():
                raise CancellationError("Chapter metadata check cancelled")
            source_metadata = probe_media(canonical_path, ffprobe=ffprobe_path_for(config.ffmpeg_path), timeout_s=5)
            if cancel_check and cancel_check():
                raise CancellationError("Chapter metadata check cancelled")
            _check_source(plan)
            if source_metadata.duration_ms is None or source_metadata.duration_ms <= 0:
                raise ProbeError("Could not confirm the source chapter metadata")
            if source_metadata.chapters:
                raise ChapterError("Plex has not analysed the source chapters yet", code=ChapterCode.PENDING_INDEX)
            plan.outcome = ChapterOutcome("none", message="No chapters")
        else:
            plan.outcome = ChapterOutcome("queued", total=len(plan.target.chapters))
    except CancellationError:
        raise
    except (PublishError, ProbeError, OSError, ValueError, RuntimeError) as exc:
        if getattr(exc, "code", "") == ChapterCode.SEVERAL_ITEMS:
            raise
        plan.target = None
        plan.outcome = chapter_failure(exc)
    return plan


def _profile_matches(manifest_profile: object, plan_profile: dict) -> bool:
    """Whether a manifest's images were made with this plan's settings.

    The results version is left out: an image made by an earlier version stays current until a redo asks for it.

    Args:
        manifest_profile: The ``profile`` stored in a manifest.
        plan_profile: The plan's profile.

    Returns:
        True when width, quality and tone mapping agree.
    """
    if not isinstance(manifest_profile, dict):
        return False
    return {k: v for k, v in manifest_profile.items() if k != "version"} == {
        k: v for k, v in plan_profile.items() if k != "version"
    }


def chapters_older(plan: ChapterPlan) -> bool:
    """Whether this app made the plan's chapter thumbnails with an earlier version.

    Args:
        plan: The chapter plan to check.

    Returns:
        True when its manifest matches apart from a lower version. False when there is no manifest, when Plex made
        the images, or when the manifest records an unsupported or failed file.
    """
    if plan.target is None or not plan.target.chapters or _shows_plex_images(plan):
        return False
    try:
        manifest = json.loads(plan.manifest_path.read_text())
        if not _profile_matches(manifest.get("profile"), plan.profile):
            return False
        if manifest.get("unsupported") or manifest.get("failed"):
            return False
        stored = manifest["profile"].get("version", 1)
        return isinstance(stored, int) and stored < plan.profile["version"]
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return False


def _unsupported_stamp(plan: ChapterPlan) -> str | None:
    """Return the skip message when this content (this bundle folder) and profile were already found unsupported or
    failing."""
    try:
        manifest = json.loads(plan.manifest_path.read_text())
        if not _profile_matches(manifest.get("profile"), plan.profile):
            return None
        reason = manifest.get("unsupported")
        if isinstance(reason, str) and reason:
            return reason
        failed = manifest.get("failed")
        if isinstance(failed, str) and failed:
            return (
                f"Chapter thumbnails skipped: this file failed before ({failed}); "
                "it will be retried when the file is replaced, or on Regenerate"
            )
        return None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _check_source(plan: ChapterPlan) -> None:
    if not same_source(get_source_fingerprint(plan.canonical_path), plan.source_fingerprint):
        raise SourceFileChangedError("Source changed during chapter processing; retry when the file is stable.")


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _revision(path: Path) -> str:
    """Validate a freshly extracted chapter image, then return the hash that identifies it."""
    with Image.open(path) as image:
        if image.format != "JPEG" or image.width != CHAPTER_IMAGE_WIDTH or image.height < 1:
            raise ValueError(
                f"Chapter extraction expected a 1280px JPEG; got {image.format} {image.width}x{image.height}"
            )
        image.load()
    return _file_sha256(path)


def _file_stamp(info: os.stat_result) -> dict:
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns, "ino": info.st_ino}


def _fresh_images(plan: ChapterPlan) -> dict[str, dict]:
    target = cast("ChapterTarget", plan.target)
    try:
        manifest = json.loads(plan.manifest_path.read_text())
        if not _profile_matches(manifest.get("profile"), plan.profile):
            return {}
        entries = manifest.get("images", {})
        fresh = {}
        proven: dict[str, tuple[dict, dict]] = {}
        for chapter in target.chapters:
            entry = entries.get(str(chapter.index), {})
            if entry.get("start_ms") != chapter.start_ms or entry.get("end_ms") != chapter.end_ms:
                continue
            if entry.get("past_end") is True:
                fresh[str(chapter.index)] = entry
                continue
            path = _image_path(plan, chapter.index)
            try:
                stamp = _file_stamp(os.stat(path))
                # Any write or replacement moves the size, modification time or inode, so a matching stamp is the
                # same bytes the hash below was recorded for; only a changed or unstamped image is read again.
                if all(entry.get(key) == value for key, value in stamp.items()):
                    fresh[str(chapter.index)] = entry
                    continue
                # The recorded hash was taken only after _revision decoded this image, so identical bytes are
                # already known to be a complete 1280px JPEG. Truncated or replaced files differ in their hash.
                if entry.get("sha256") == _file_sha256(path) and _file_stamp(os.stat(path)) == stamp:
                    proven[str(chapter.index)] = (dict(entry), stamp)
                    entry.update(stamp)
                    fresh[str(chapter.index)] = entry
            except OSError:
                continue
        if proven:
            _stamp_manifest(plan, proven)
        return fresh
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _image_path(plan: ChapterPlan, index: int | str) -> Path:
    return chapter_image_path(plan.folder, index)


def _folder_lock(plan: ChapterPlan) -> threading.Lock:
    return _LOCKS[hash(str(plan.folder)) % len(_LOCKS)]


def _stamp_manifest(plan: ChapterPlan, proven: dict[str, tuple[dict, dict]]) -> None:
    """Keep the stamps of images just proven unchanged by their hash, so the next check needn't read them.

    Under the folder's lock, on the manifest as it is now: a stamp is added only where the entry still has the hash
    and times that were proven and the image still has that stamp. While a worker holds the lock (this thread's own
    worker included) nothing is written; its own manifest wins and the next check hashes those images again.

    Args:
        proven: Per chapter index, the manifest entry whose hash matched and the image's stamp at that moment.
    """
    lock = _folder_lock(plan)
    if not lock.acquire(blocking=False):
        return
    try:
        manifest = json.loads(plan.manifest_path.read_text())
        if not _profile_matches(manifest.get("profile"), plan.profile):
            return
        entries = manifest.get("images", {})
        changed = False
        for index, (entry_then, stamp) in proven.items():
            entry = entries.get(index)
            if not isinstance(entry, dict):
                continue
            if any(entry.get(key) != entry_then.get(key) for key in ("sha256", "start_ms", "end_ms")):
                continue
            if _file_stamp(os.stat(_image_path(plan, index))) != stamp:
                continue
            entry.update(stamp)
            changed = True
        if changed:
            _replace_manifest(plan, manifest)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.debug("Could not record chapter image stamps in {}: {}", plan.manifest_path, exc)
    finally:
        lock.release()


def _has_image(entry: dict | None) -> bool:
    """False for a chapter with no image, which starts after the video ends."""
    return entry is not None and not entry.get("past_end")


def _registered(plan: ChapterPlan, images: dict[str, dict]) -> bool:
    target = cast("ChapterTarget", plan.target)
    return bool(target) and all(
        chapter.thumb_url
        == chapter_url(target.media_id, chapter.index, images.get(str(chapter.index), {}).get("sha256", ""))
        for chapter in target.chapters
        if not images.get(str(chapter.index), {}).get("past_end")
    )


def _registration_key(plan: ChapterPlan, images: dict[str, dict]) -> dict:
    target = cast("ChapterTarget", plan.target)
    return {
        "machine": target.machine_identifier,
        "item": target.rating_key,
        "media": target.media_id,
        "part": target.part_id,
        "images": {index: entry["sha256"] for index, entry in images.items() if _has_image(entry)},
    }


def _verified(plan: ChapterPlan, images: dict[str, dict]) -> bool:
    try:
        manifest = json.loads(plan.manifest_path.read_text())
        key = _registration_key(plan, images)
        return manifest.get("verified") == key or key in (manifest.get("also_verified") or [])
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def _other_items_verified(plan: ChapterPlan, key: dict) -> list[dict]:
    """The registrations already proven for the other Plex items of this file, with these same images.

    One file can be several Plex items (a double episode lists as both), each with its own media and part ids but one
    bundle and so one manifest: keeping only the last item's proof made every scan register the item it reached again.
    """
    try:
        manifest = json.loads(plan.manifest_path.read_text())
        if not _profile_matches(manifest.get("profile"), plan.profile):
            return []
        found = [manifest.get("verified"), *(manifest.get("also_verified") or [])]
    except (OSError, ValueError, AttributeError, TypeError):
        return []
    others: dict[object, dict] = {}
    for other in found:
        if (
            isinstance(other, dict)
            and other.get("item") != key["item"]
            and other.get("machine") == key["machine"]
            and other.get("images") == key["images"]
        ):
            others[other.get("item")] = other
    return list(others.values())


def _shows_plex_images(plan: ChapterPlan) -> bool:
    """Plex made this item's chapter thumbnails itself: every chapter has one, and none is this app's.

    Library Health counts these as done, and they need no work: replacing them would re-extract every chapter on the
    CPU for nothing (#436). A Regenerate still replaces them.
    """
    target = cast("ChapterTarget", plan.target)
    return all(chapter.thumb_url for chapter in target.chapters) and not any(
        is_our_chapter_url(chapter.thumb_url, target.media_id) for chapter in target.chapters
    )


def chapter_work_needed(plan: ChapterPlan, *, regenerate: bool = False, redo_older: bool = False) -> bool:
    """Check images and refs without starting FFmpeg or modifying Plex.

    Args:
        plan: The chapter plan to check.
        regenerate: Redo the images whatever is there.
        redo_older: Also redo images an earlier version made.
    """
    if plan.target is None or not plan.target.chapters:
        return False
    if not regenerate and _shows_plex_images(plan):
        return False
    images = _fresh_images(plan)
    return (
        regenerate
        or (redo_older and chapters_older(plan))
        or len(images) != len(plan.target.chapters)
        or not any(_has_image(entry) for entry in images.values())
        or not _registered(plan, images)
        or not _verified(plan, images)
    )


def _write_manifest(
    plan: ChapterPlan,
    images: dict[str, dict],
    *,
    verified: bool = False,
    unsupported: str | None = None,
    failed: str | None = None,
) -> None:
    # The images are current while the profile matches: Plex names this folder after the file's content, so a
    # changed file gets a new folder, and identical copies share this one. "source" is only read by older versions.
    payload = {"source": list(plan.source_fingerprint), "profile": plan.profile, "images": images}
    if unsupported:
        payload["unsupported"] = unsupported
    if failed:
        payload["failed"] = failed
    if verified:
        key = _registration_key(plan, images)
        others = _other_items_verified(plan, key)
        payload["verified"] = key
        if others:
            payload["also_verified"] = others
    _replace_manifest(plan, payload)


def _replace_manifest(plan: ChapterPlan, payload: dict) -> None:
    atomic_write_bytes(
        str(plan.manifest_path),
        json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        temp_prefix=_MANIFEST_TEMP_PREFIX,
        temp_suffix=".json",
    )


def _remove_interrupted_write_temps(folder: Path) -> None:
    """Remove what a killed run left in the Chapters folder; nothing else ever does. Called under the folder's lock."""
    for leftover in remove_stale_temps(folder, files=_MANIFEST_TEMP_NAME.fullmatch, folders=_FRAME_TEMP_NAME.fullmatch):
        logger.info("Removed {}, left by an interrupted chapter thumbnail write", leftover)


def _source_duration_ms(media_info: Any) -> float:
    """Video duration, else the container's: some Matroska files declare duration only on the container.

    The container duration can establish that a chapter is past the end, but must not expand the
    video-only one-second endpoint fallback in :func:`extract_chapter_frame`.
    """
    candidates = [*getattr(media_info, "video_tracks", ())[:1], *getattr(media_info, "general_tracks", ())]
    for track in candidates:
        try:
            duration = float(track.duration)
        except (AttributeError, TypeError, ValueError):
            continue
        if 0 < duration < float("inf"):
            return duration
    return 0


def _no_frame(rc: int, stderr_text: str, output: Path) -> bool:
    """Whether FFmpeg reached the end of the video without a frame to write (``stderr_text`` lower-cased).

    A seek past the last frame either reports no filtered frames or, when the encoder never got a frame to open
    with, says so and that nothing was written. Both lines together, so another failure that writes nothing isn't
    mistaken for the end of the video.
    """
    return (
        "no filtered frames" in stderr_text
        or (
            "could not open encoder before eof" in stderr_text and "nothing was written into output file" in stderr_text
        )
        or (rc == 0 and not output.exists())
    )


def _past_end_error(start_ms: int, source_duration_ms: float) -> ChapterPastEndError:
    where = (
        f"is outside the current video's duration ({source_duration_ms:.0f}ms)"
        if start_ms > source_duration_ms
        else f"is after the last video frame (duration {source_duration_ms:.0f}ms)"
    )
    return ChapterPastEndError(
        f"Chapter timestamp {start_ms}ms {where}; no frame exists at that position. Check the source chapter metadata."
    )


@dataclass(frozen=True)
class ChapterFrameArgs:
    """FFmpeg's arguments for one chapter's image: seek to ``start_ms``, write one frame to ``output``."""

    start_ms: int
    output: str

    def seek_args(self) -> list[str]:
        return ["-ss", f"{self.start_ms / 1000:.3f}"]

    def output_args(self, threads: int) -> list[str]:
        return ["-map", "0:V:0", "-frames:v", "1", "-threads:v", str(max(1, threads)), self.output]


def extract_chapter_frame(
    video_path: str,
    start_ms: int,
    output: Path,
    config: Config,
    *,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    ffmpeg_threads_override: int | None = None,
    media_info: Any = None,
) -> None:
    """Extract one timestamp using managed CPU decode and the existing color transforms.

    HDR10 and compatible Dolby Vision use zscale. Dolby Vision without a
    compatible base layer is explicitly unsupported in this CPU path.
    The shared runner owns cancellation, pause and stall handling.
    """
    if cancel_check and cancel_check():
        raise CancellationError("Chapter extraction cancelled")
    media_info = media_info or read_media_info(video_path, ffmpeg_path=config.ffmpeg_path)
    if not media_info.video_tracks:
        raise UnsupportedChapterFormatError("No video stream for chapter thumbnails")
    track = media_info.video_tracks[0]
    transfer = track.transfer_characteristics
    kind = track_dynamic_range(track)
    if kind == "dv_profile5":
        raise UnsupportedChapterFormatError(
            "Chapter thumbnails do not yet support Dolby Vision without an HDR10/HLG base layer; previews are preserved."
        )
    hdr = kind == "hdr"
    local_config = copy.copy(config)
    local_config.thumbnail_quality = _QUALITY
    threads = max(1, int(ffmpeg_threads_override or config.ffmpeg_threads or 2))
    # Container color metadata may be absent from decoded frames (notably PQ).
    # Supply only the input properties the source actually declares.
    input_colors = []
    for option, value, choices in (
        (
            "tin",
            transfer,
            {"pq": "smpte2084", "smpte st 2084": "smpte2084", "hlg": "arib-std-b67", "arib std-b67": "arib-std-b67"},
        ),
        ("pin", getattr(track, "color_primaries", None), {"bt.2020": "bt2020", "bt.709": "bt709"}),
        (
            "min",
            getattr(track, "matrix_coefficients", None),
            {"bt.2020 non-constant": "bt2020nc", "bt.2020 constant": "bt2020c", "bt.709": "bt709"},
        ),
    ):
        mapped = choices.get(value.strip().lower()) if isinstance(value, str) else None
        if mapped:
            input_colors.append(f"{option}={mapped}")
    tonemap = build_hdr10_zscale_chain(config.tonemap_algorithm, input_colors)
    scale = f"scale=w={CHAPTER_IMAGE_WIDTH}:h=-2"
    if hdr:
        # Tone mapping produces limited-range SDR; JPEG requires full-range
        # samples. Convert the levels during a resize, rather than just tagging
        # limited-range pixels as full-range or relaxing MJPEG compliance.
        tonemap += f",{scale}:in_range=tv:out_range=pc,format=yuvj420p"
        # The runner applies this scale before the tone map: only ever shrink there, so a smaller video isn't
        # enlarged first.
        scale = f"scale=w='min(iw,{CHAPTER_IMAGE_WIDTH})':h=-2"
    runner_from = partial(
        create_ffmpeg_runner,
        video_file=video_path,
        output_folder=str(output.parent),
        gpu=None,
        gpu_device_path=None,
        config=local_config,
        progress_callback=None,
        ffmpeg_threads_override=threads,
        cancel_check=cancel_check,
        pause_check=pause_check,
        path_kind="hdr10_zscale" if hdr else "sdr",
        libplacebo_vf=None,
        base_scale=scale,
        fps_filter="null",
        hdr10_zscale_chain=tonemap,
        active_timeout_s=_SEEK_TIME_LIMIT_S,
        stderr_limit_bytes=_SEEK_STDERR_LIMIT_BYTES,
        line_limit_chars=_SEEK_LINE_LIMIT_CHARS,
        save_stopped_run_log=True,
        output_folder_info=OutputFolder("the Plex config folder", lost="This chapter has no new image."),
    )
    rc, _, _, stderr = runner_from(frame_args=ChapterFrameArgs(start_ms, str(output)))(use_skip=False)
    _check_fatal_extraction(rc, stderr, start_ms)
    _check_folder_write(rc, stderr, output.parent)
    stderr_text = "\n".join(stderr).lower()
    premature_end = "file ended prematurely" in stderr_text
    no_frame = _no_frame(rc, stderr_text, output)
    try:
        duration_ms = float(track.duration)
    except (AttributeError, TypeError, ValueError):
        duration_ms = 0
    source_duration_ms = _source_duration_ms(media_info)
    if (
        no_frame
        and not premature_end
        and source_duration_ms > 0
        and start_ms > source_duration_ms + _ROUNDING_MARGIN_MS
    ):
        raise _past_end_error(start_ms, source_duration_ms)
    # Only the video's own duration allows the second seek: the container's can extend past the video.
    if (
        no_frame
        and not premature_end
        and _STEP_BACK_MS <= duration_ms < float("inf")
        and abs(start_ms - duration_ms) <= _END_SLACK_MS
    ):
        fallback_ms = max(0, start_ms - _STEP_BACK_MS)
        if fallback_ms < start_ms:
            if cancel_check and cancel_check():
                raise CancellationError("Chapter extraction cancelled")
            rc, _, _, stderr = runner_from(frame_args=ChapterFrameArgs(fallback_ms, str(output)))(use_skip=False)
            _check_fatal_extraction(rc, stderr, fallback_ms)
            _check_folder_write(rc, stderr, output.parent)
            stderr_text = "\n".join(stderr).lower()
            premature_end = "file ended prematurely" in stderr_text
            no_frame = _no_frame(rc, stderr_text, output)
    # The video can end before the duration MediaInfo reports, so a final chapter may have no frame even after the
    # second seek. A chapter at 0 with no frame means the video has none at all, which is a failure.
    if no_frame and not premature_end and start_ms > 0 and 0 < source_duration_ms <= start_ms + _END_SLACK_MS:
        raise _past_end_error(start_ms, source_duration_ms)
    if rc != 0:
        detail = "; source ended prematurely" if premature_end else ""
        message = f"Chapter extraction failed at {start_ms}ms (FFmpeg exit {rc}){detail}"
        raise RuntimeError(message)
    if not output.exists():
        detail = "; source ended prematurely" if premature_end else ""
        raise ValueError(
            f"No video frame was available for chapter timestamp {start_ms}ms{detail}. "
            "Check the source chapter metadata and video timeline."
        )
    _revision(output)


def _extract_or_recover(
    plan: ChapterPlan,
    chapter: Chapter,
    staged: Path,
    config: Config,
    seek_failure: ChapterSeekError | None,
    *,
    cancel_check: Callable[[], bool] | None,
    pause_check: Callable[[], bool] | None,
    ffmpeg_threads_override: int | None,
    media_info: Any,
) -> tuple[dict | None, ChapterSeekError | None]:
    """Write one chapter's frame to ``staged``: from the video, or from the preview file once seeking has failed.

    Args:
        plan: The chapter plan.
        chapter: The chapter to extract.
        staged: Where the image goes.
        config: The job's settings.
        seek_failure: The failure that ended seeking in this source; None while it still works.
        cancel_check: Stops the seek when it returns True.
        pause_check: Freezes the seek while it returns True.
        ffmpeg_threads_override: The worker's FFmpeg threads, when it sets its own.
        media_info: The source's MediaInfo result.

    Returns:
        What the manifest records of a recovered image (None for a seeked one), and the seek failure the remaining
        chapters start from.

    Raises:
        ChapterSeekError: Seeking has failed and the preview file has no frame for this chapter.
    """
    if seek_failure is None:
        try:
            extract_chapter_frame(
                plan.canonical_path,
                chapter.start_ms,
                staged,
                config,
                cancel_check=cancel_check,
                pause_check=pause_check,
                ffmpeg_threads_override=ffmpeg_threads_override,
                media_info=media_info,
            )
            return None, None
        except ChapterSeekError as exc:
            seek_failure = exc
    recovery = recover_bif_frame(plan, chapter, staged)
    if recovery is None:
        raise seek_failure
    return {**recovery, "cause": seek_failure.cause}, seek_failure


def _remember_failure(plan: ChapterPlan, images: dict[str, dict], reason: str) -> None:
    """Stamp the manifest so later scans skip this file until its content changes or it is regenerated."""
    try:
        _write_manifest(plan, images, failed=reason)
    except OSError as exc:
        logger.warning("Could not remember chapter failure for {}: {}", plan.canonical_path, exc)


def publish_chapters(
    plan: ChapterPlan,
    config: Config,
    *,
    regenerate: bool = False,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    ffmpeg_threads_override: int | None = None,
    chapter_progress_callback: Callable[[dict | None], None] | None = None,
) -> ChapterOutcome:
    """Publish missing images atomically and register only a complete current set."""
    from ..servers.plex_chapters import register_chapters

    if plan.target is None or not plan.target.chapters:
        return plan.outcome
    total = len(plan.target.chapters)
    if not regenerate and _shows_plex_images(plan):
        return ChapterOutcome("ready", total, total, "Plex's own chapter thumbnails kept")
    images: dict[str, dict[str, Any]] = {}
    processed = failed = 0

    def report(stage: str) -> None:
        if chapter_progress_callback:
            chapter_progress_callback(
                {"stage": stage, "processed": processed, "total": total, "ready": len(images), "failed": failed}
            )

    lock = _folder_lock(plan)
    report("waiting")
    while not lock.acquire(timeout=0.1):
        if cancel_check and cancel_check():
            raise CancellationError("Chapter processing cancelled")
    try:
        report("preparing")
        _check_source(plan)
        plan.folder.mkdir(parents=True, exist_ok=True)
        _remove_interrupted_write_temps(plan.folder)
        images = {} if regenerate else _fresh_images(plan)
        processed = len(images)
        if regenerate:
            _write_manifest(plan, images)
        errors: list[Exception] = []
        past_end_errors: list[Exception] = []
        media_info = None
        missing = [chapter.start_ms for chapter in plan.target.chapters if str(chapter.index) not in images]
        index_defect = (
            inspect_seek_index(
                plan.canonical_path,
                plan.source_fingerprint,
                missing,
                cancel_check=cancel_check,
                pause_check=pause_check,
            )
            if missing
            else None
        )
        seek_failure: ChapterSeekError | None
        if index_defect:
            seek_failure = ChapterSourceCorruptionError(
                f"{index_defect}; no source-verified preview frame is available for recovery. "
                "Automatic retries stopped for this source; replace or repair the media and retry."
            )
        else:
            seek_failure = _recorded_seek_error(images)
        for chapter in plan.target.chapters:
            if cancel_check and cancel_check():
                raise CancellationError("Chapter processing cancelled")
            if str(chapter.index) in images:
                continue
            report("extracting")
            _check_source(plan)
            try:
                if media_info is None:
                    try:
                        media_info = read_media_info(plan.canonical_path, ffmpeg_path=config.ffmpeg_path)
                    except (OSError, RuntimeError):
                        if seek_failure is None:
                            raise
                if seek_failure is not None and media_info is not None:
                    duration_ms = _source_duration_ms(media_info)
                    if 0 < duration_ms and chapter.start_ms > duration_ms + _ROUNDING_MARGIN_MS:
                        raise _past_end_error(chapter.start_ms, duration_ms)
                with tempfile.TemporaryDirectory(prefix=_FRAME_TEMP_PREFIX, dir=plan.folder) as temp:
                    staged = Path(temp) / "frame.jpg"
                    recovery, seek_failure = _extract_or_recover(
                        plan,
                        chapter,
                        staged,
                        config,
                        seek_failure,
                        cancel_check=cancel_check,
                        pause_check=pause_check,
                        ffmpeg_threads_override=ffmpeg_threads_override,
                        media_info=media_info,
                    )
                    revision = _revision(staged)
                    stamp = _file_stamp(os.stat(staged))
                    _check_source(plan)
                    os.replace(staged, _image_path(plan, chapter.index))
                    images[str(chapter.index)] = {
                        "start_ms": chapter.start_ms,
                        "end_ms": chapter.end_ms,
                        "sha256": revision,
                        **stamp,
                        **({"recovery": recovery} if recovery else {}),
                    }
                    _write_manifest(plan, images)
            except CancellationError:
                raise
            except (ChapterSeekError, ChapterFolderError):
                failed += 1
                processed += 1
                raise
            except ChapterPastEndError as exc:
                past_end_errors.append(exc)
                _image_path(plan, chapter.index).unlink(missing_ok=True)
                images[str(chapter.index)] = {"start_ms": chapter.start_ms, "end_ms": chapter.end_ms, "past_end": True}
                _write_manifest(plan, images)
            except (OSError, ValueError, RuntimeError) as exc:
                if isinstance(exc, OSError) and _refused_bundle_write(exc, plan.folder):
                    failed += 1
                    processed += 1
                    raise
                errors.append(exc)
                if not isinstance(exc, UnsupportedChapterFormatError):
                    failed += 1
            processed += 1
            report("extracting")
        _check_source(plan)
        real_images = {index: entry for index, entry in images.items() if _has_image(entry)}
        if len(images) == total and not real_images:
            all_past_end = (
                ("The only chapter starts" if total == 1 else f"All {total} chapters start")
                + f" after the video ends; no frame exists for {'it' if total == 1 else 'any of them'}. Check the source chapter metadata."
            )
            report("failed")
            return ChapterOutcome("failed", 0, total, all_past_end, False)
        if len(images) != total:
            outcome = chapter_failure(
                (errors or past_end_errors or [RuntimeError("Chapter images are incomplete")])[0],
                len(images),
                total,
            )
            if outcome.status == "skipped" and isinstance(errors[0], UnsupportedChapterFormatError):
                _write_manifest(plan, images, unsupported=outcome.message)
            report(outcome.status if outcome.status == "skipped" else "failed")
            return outcome
        if cancel_check and cancel_check():
            raise CancellationError("Chapter processing cancelled")
        if not _registered(plan, images) or not _verified(plan, images):
            report("registering")
            register_chapters(
                plan.server,
                plan.target,
                {int(index): entry["sha256"] for index, entry in real_images.items()},
                verify_source=lambda: _check_source(plan),
            )
            _check_source(plan)
            _write_manifest(plan, images, verified=True)
        _check_source(plan)
        report("complete")
        recovered = sum(bool(entry.get("recovery")) for entry in real_images.values())
        past_end = total - len(real_images)
        message = "Chapter thumbnails ready"
        if recovered:
            message += f"; {recovered} recovered from lower-resolution previews"
        if past_end:
            message += (
                f"; {past_end} chapter starts after the video ends and has no thumbnail"
                if past_end == 1
                else f"; {past_end} chapters start after the video ends and have no thumbnail"
            )
        return ChapterOutcome("ready", total, total, message)
    except CancellationError:
        raise
    except (PublishError, OSError, ValueError, RuntimeError) as exc:
        if isinstance(exc, OSError):
            exc = _refused_bundle_write(exc, plan.folder) or exc
        outcome = chapter_failure(exc, len(images), total)
        reason = _repeatable_reason(exc)
        if reason:
            _remember_failure(plan, images, reason)
        report("skipped" if outcome.status == "skipped" else "failed")
        return outcome
    finally:
        lock.release()
