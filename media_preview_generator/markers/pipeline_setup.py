"""Builds an Intro & Credits job's online clients, local detectors and context."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

from loguru import logger

from ..marker_types import Source
from ..media.ffprobe import ffprobe_path_for
from .audio.fingerprint import CHROMAPRINT_RETRY_S, ChromaprintState, chromaprint_state
from .audio.season import season_audio_spec
from .credits.detector import credits_text_spec
from .credits.textdet_helper import CHECK_RETRY_S, TextDetState, text_detection_state
from .pipeline_context import LocalDetectorSpec, PipelineContext
from .season_cache import SeasonCache
from .settings import GlobalMarkersSettings, SourceSetting, get_global_settings
from .sources.introdb import IntroDbClient
from .sources.skipdb import SkipDbClient
from .sources.theintrodb import TheIntroDbClient
from .store import MarkerStore, get_marker_store

# How long a job reuses what it read of a season (its folders' listing, its files' stored facts) for the season's next
# episodes: a file added or replaced on disk meanwhile is seen at most this late.
SEASON_CACHE_TTL_S = 60.0


def build_clients(settings: GlobalMarkersSettings, store: MarkerStore | None = None) -> dict[str, Any]:
    """Online clients for the enabled online sources.

    Args:
        settings: Global detection settings.
        store: The marker store. With it TheIntroDB's answers leave out rows that are only this app's own sent spans.

    Returns:
        Client per enabled online source id.
    """
    clients: dict[str, Any] = {}
    if settings.source_enabled("theintrodb"):
        clients["theintrodb"] = TheIntroDbClient(
            cast(SourceSetting, settings.source("theintrodb")).api_key,
            own_sent=store.sent_share_spans if store is not None else None,
        )
    if settings.source_enabled("introdb"):
        clients["introdb"] = IntroDbClient()
    if settings.source_enabled("skipdb"):
        clients["skipdb"] = SkipDbClient()
    return clients


def default_local_detectors(
    settings: GlobalMarkersSettings,
    config: Any,
    chromaprint: ChromaprintState = ChromaprintState.ABSENT,
    credits_text: TextDetState = TextDetState.ABSENT,
) -> tuple[LocalDetectorSpec, ...]:
    """The local detectors a job uses: season audio when its source is on and an ffmpeg with chromaprint exists, and
    credit text when its source and credits detection are on and text detection can run here.

    Args:
        settings: Global detection settings.
        config: The job's ``Config`` (its ``ffmpeg_path``).
        chromaprint: The job's :func:`chromaprint_state`, for the warning when no detector can be registered.
        credits_text: The job's :func:`text_detection_state`, for the same reason.

    Returns:
        The detector specs, in no particular order (the pipeline runs them at their source's place).
    """
    detectors: list[LocalDetectorSpec] = []
    if settings.source_enabled(Source.SEASON_AUDIO.value):
        spec = season_audio_spec(getattr(config, "ffmpeg_path", None))
        if spec is not None:
            detectors.append(spec)
        elif chromaprint is ChromaprintState.UNKNOWN:
            logger.warning(
                "Season audio is on, but FFmpeg didn't answer the chromaprint check. No episode is matched "
                "by this job. Saved season audio answers still count, and FFmpeg is checked again in "
                f"{round(CHROMAPRINT_RETRY_S / 60)} minutes."
            )
        else:
            logger.warning(
                "Season audio is on, but this FFmpeg has no chromaprint support, so TV intros come from the other "
                "sources only."
            )
    if settings.reads_credit_text:
        if credits_text is TextDetState.AVAILABLE:
            detectors.append(credits_text_spec())
        elif credits_text is TextDetState.UNKNOWN:
            logger.warning(
                "Credit text is on, but the text detection check didn't answer. This job reads no credit "
                "text. Saved credit text answers still count, and the check runs again in "
                f"{round(CHECK_RETRY_S / 60)} minutes."
            )
        else:
            logger.warning(
                "Credit text is on, but text detection isn't available here (the reason is in Settings → Intro & "
                "Credits). Credits come from the other sources only."
            )
    return tuple(detectors)


def run_detector_checks(
    ffmpeg_path: str | None, settings: GlobalMarkersSettings | None = None
) -> tuple[ChromaprintState, TextDetState]:
    """The checks that decide which local detectors a job registers, for the sources turned on now.

    Whether an ffmpeg with chromaprint exists (only while season audio is on) and whether credit text detection can run
    here (only while credits and credit text are on). Each answer is kept for the process (one that didn't come is asked
    again 10 minutes later), so only the first job pays for them; the job runner calls this before its job takes a gate
    slot, and :func:`build_context` again after it.

    Args:
        ffmpeg_path: The configured ffmpeg (None: the candidates ``fingerprint.chromaprint_state`` looks at anyway).
        settings: The detection settings (default: the saved ones).

    Returns:
        ``(chromaprint, credits_text)``; ABSENT for a source that is off.
    """
    settings = settings or get_global_settings()
    chromaprint = (
        chromaprint_state(ffmpeg_path)
        if settings.source_enabled(Source.SEASON_AUDIO.value)
        else ChromaprintState.ABSENT
    )
    credits_text = text_detection_state() if settings.reads_credit_text else TextDetState.ABSENT
    return chromaprint, credits_text


def build_context(
    *,
    registry: Any,
    config: Any,
    priority: int | Callable[[], int],
    force: bool = False,
    recheck_empty_server_markers: bool = False,
    redo_older: bool = False,
) -> PipelineContext:
    """Context from live settings (used by the job runner).

    Also runs the checks that decide which local detectors the job registers: whether an ffmpeg with chromaprint
    exists (only while season audio is on) and whether credit text detection can run here (only while credits and
    credit text are on). Each answer is kept for the process (one that didn't come is asked again 10 minutes later),
    so usually only the first job pays for it: ffmpeg listing its muxers, and a subprocess that loads the text
    detection model.

    Args:
        registry: The job's ``ServerRegistry``.
        config: The job's ``Config``.
        priority: The job's priority, or a callable returning its current value.
        force: Re-detect.
        recheck_empty_server_markers: Check servers (``PipelineContext.recheck_empty_server_markers``).
        redo_older: Redo the answers an earlier version of the code made (``PipelineContext.redo_older``).

    Returns:
        A context for one job.
    """
    settings = get_global_settings()
    store = get_marker_store()
    ffmpeg_path = getattr(config, "ffmpeg_path", None)
    chromaprint, credits_text = run_detector_checks(ffmpeg_path, settings)
    return PipelineContext(
        registry=registry,
        config=config,
        settings=settings,
        store=store,
        priority=priority if callable(priority) else (lambda: priority),
        ffprobe=ffprobe_path_for(ffmpeg_path),
        force=force,
        redo_older=redo_older,
        clients=build_clients(settings, store),
        local_detectors=default_local_detectors(settings, config, chromaprint, credits_text),
        recheck_empty_server_markers=recheck_empty_server_markers,
        chromaprint=chromaprint,
        credits_text=credits_text,
        seasons=SeasonCache(ttl_s=SEASON_CACHE_TTL_S),
    )
