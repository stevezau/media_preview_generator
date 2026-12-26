"""Create Intro & Credits jobs from the API, webhook batches and schedules."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterable
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

from loguru import logger

from ..audio_jobs.follow_ups import (
    audio_follow_up_files,
    files_name,
    follow_up_name,
    follow_up_priority,
    local_candidates,
    queue_audio_paths,
    start_after_join,
)
from ..audio_jobs.kind import AudioJobKind
from ..job_kinds import (
    JOB_KIND_INTRO_CREDITS,
    JOB_KIND_LABELS,
    PRIORITY_HIGH,
    PRIORITY_NORMAL,
)
from ..jobs.lifecycle import FILES_SEALED, WEBHOOK_FILES, server_pin
from ..processing.types import ProcessableItem
from ..results_versions.registry import REDO_MARKER
from ..scan_filters import pick_filter_config
from ..servers.base import ServerConfig
from ..servers.registry import saved_server_configs
from ..utils import utcnow as _utcnow
from ..web.job_models import Job, is_live_retry_chain
from ..web.jobs import get_job_manager
from ..web.settings_manager import get_settings_manager
from .audio.season_files import season_group, season_videos
from .external_ids import ids_from_path, season_label
from .job_log import show_name
from .job_runner import FOLLOW_UP_LOCK, MAX_RETRY_FILES, sent_by_a_sender, start_intro_credits_job_async
from .ownership import marker_matches
from .settings import load_server

# Serialises Inspector re-detect's "is this file already queued?" with the job creation, so a double-click queues one
# job. Webhook follow-ups use job_runner.FOLLOW_UP_LOCK, which their runner also takes to read the files.
_redetect_lock = threading.Lock()
_REDETECT_SOURCE = "inspector"
_SEASON_PUBLISH_SOURCE = "inspector_season"


def markers_enabled_anywhere() -> bool:
    """Whether any enabled server has Intro & Credits turned on (Plex also needs the DB-write confirmation).

    Returns:
        True when at least one enabled server has Intro & Credits on.
    """
    for entry in get_settings_manager().get("media_servers") or []:
        if isinstance(entry, dict) and entry.get("enabled", True):
            if load_server(entry.get("markers"), str(entry.get("type") or "")).enabled:
                return True
    return False


def _server_configs() -> list[ServerConfig]:
    return saved_server_configs(get_settings_manager().get("media_servers"))


def marker_owned_paths(paths: list[str], server_id: str | None = None) -> list[str]:
    """Paths held by a library that Intro & Credits goes to on an enabled server.

    Runs on webhook threads, so it reads settings only: no disk or network access.

    Args:
        paths: File paths as the webhook sender reported them.
        server_id: Only this server counts (the job would be pinned to it); None = any server.

    Returns:
        The owned paths, in input order.
    """
    configs = _server_configs()
    owners = [cfg for cfg in configs if cfg.id == server_id] if server_id else configs
    return [
        path
        for path in paths
        if any(marker_matches(candidate, owners) for candidate in local_candidates(path, configs))
    ]


def create_intro_credits_job(
    *,
    library_name: str,
    priority: int,
    source: str,
    libraries: list[dict] | None = None,
    file_paths: list[str] | None = None,
    follows_job_id: str | None = None,
    parent_schedule_id: str = "",
    force: bool = False,
    item_id_hints: dict[str, dict[str, str]] | None = None,
    retry_attempt: int = 0,
    retry_delay_s: int = 0,
    verify: bool = False,
    verify_chain: bool = False,
    chain_attempt: int = 0,
    reconcile: bool = False,
    parent_job_id: str | None = None,
    max_retries: int = 0,
    server_id: str | None = None,
    scan_filters: dict | None = None,
    webhook_files: bool = False,
    redo_older: bool = False,
    results_versions_redo: str | None = None,
    start: bool = True,
) -> Job:
    """Create and start an Intro & Credits job.

    Args:
        library_name: Job title shown in the queue.
        priority: 1 high, 2 normal, 3 low.
        source: What created it (``manual``, ``schedule``, a webhook source).
        libraries: ``[{"server_id", "library_id"}]`` to enumerate; empty with no ``file_paths`` = every library
            that Intro & Credits goes to.
        file_paths: Explicit files or folders instead of libraries.
        follows_job_id: The Recently Added preview job whose files these are, shown as its companion; never waited for.
        parent_schedule_id: Schedule that created it.
        force: Re-detect files already done.
        item_id_hints: ``{path: {server_id: item_id}}`` from vendor webhooks.
        retry_attempt: For a retry of files a server hadn't indexed yet or that weren't on disk yet: which retry this
            is (1-based).
        retry_delay_s: Seconds to wait before it takes a slot: a retry's or a verify job's delay, or a webhook's.
        verify: A later check of files published after they were replaced (``job_runner._queue_verify``).
        verify_chain: For a retry that follows a verify job (directly or through other retries): it queues no verify.
        chain_attempt: For a verify job: the retries its chain already used, so a retry it queues goes on counting.
        reconcile: Check servers: list the files of drifted published items instead of libraries or paths
            (``reconcile.find_drift``).
        parent_job_id: For a retry: the job whose retry chain it belongs to. The retry is hidden from the queue like
            a preview retry (``is_retry``); that job's row shows it.
        max_retries: For a retry: the retry count in force (the row's "Retry N/M").
        server_id: Publish to this server only (``jobs.lifecycle.server_pin``): the webhook's or scan's pin, as
            ``jobs.worker.resolve_per_item_pin`` resolved it, or of the job whose retry or check it is. None = every
            server with Intro & Credits on.
        scan_filters: Scan-filter keys (``scan_filters.FILTER_CONFIG_KEYS``) limiting which library files are listed;
            other keys are ignored. Not used with ``file_paths``.
        webhook_files: A webhook's (or a Recently Added scan's) job: episodes of the same season join it until it
            runs (``jobs.lifecycle.WEBHOOK_FILES``).
        redo_older: Read again the answers an earlier version of the detectors made, and only those
            (``pipeline_context.PipelineContext.redo_older``).
        results_versions_redo: For a retry of a results versions redo: the feature key the job redoes, so the end of
            the chain marks it redone.
        start: False leaves the job pending for the caller to start (``job_runner.start_intro_credits_job_async``),
            so a caller holding the job manager's lock never takes the job gate's lock.

    Returns:
        The created job.
    """
    config: dict[str, Any] = {
        **pick_filter_config(scan_filters),
        "kind": JOB_KIND_INTRO_CREDITS,
        "source": source,
        "libraries": list(libraries or []),
        "file_paths": list(file_paths or []),
        "follows_job_id": follows_job_id,
        "force": bool(force),
        "webhook_item_id_hints": dict(item_id_hints or {}),
    }
    if verify:
        config["verify"] = True
    if redo_older:
        config["redo_older"] = True
    if results_versions_redo:
        config[REDO_MARKER] = results_versions_redo
    if webhook_files:
        config[WEBHOOK_FILES] = True
    if reconcile:
        config["reconcile"] = True
    if server_id:
        config["server_id"] = server_id
    if chain_attempt:
        config["chain_attempt"] = int(chain_attempt)
    if verify_chain:
        config["verify_chain"] = True
    if retry_attempt:
        config["retry_attempt"] = int(retry_attempt)
    if retry_attempt or verify or retry_delay_s:
        # The due time (not just the delay) is stored so a job revived after a restart doesn't wait again in full.
        config["retry_delay"] = int(retry_delay_s)
        config["retry_not_before"] = (_utcnow() + timedelta(seconds=int(retry_delay_s))).isoformat()
    if parent_job_id:
        config.update(is_retry=True, parent_job_id=parent_job_id, max_retries=int(max_retries))
    jm = get_job_manager()
    job = jm.create_job(
        library_name=library_name,
        config=config,
        priority=priority,
        kind=JOB_KIND_INTRO_CREDITS,
        parent_schedule_id=parent_schedule_id,
    )
    if start:
        start_intro_credits_job_async(job.id)
    logger.info("Created Intro & Credits job {} ({}, source={})", job.id[:8], library_name, source)
    return job


def _queued_in_waiting_follow_ups(
    jm,
    configs: list[ServerConfig],
    server_id: str | None = None,
    source: str | None = None,
) -> set[str]:
    """Local paths (every candidate) of the files webhook follow-ups that have never started list.

    A follow-up that has never started reads its files when it runs, so a file already listed there is covered. A
    revived one (PENDING again, started_at kept) may already have published the file's old version. So is one that
    publishes to fewer servers than the request: a follow-up pinned to one server covers only a request with the same
    pin; an unpinned one covers any request. And a Recently Added scan's follow-up doesn't cover a sender's files: it
    gives them no retry when missing from disk and no later verify (``job_runner.sent_by_a_sender``).

    Args:
        jm: The job manager.
        configs: Server configs.
        server_id: The request's pin (``jobs.lifecycle.server_pin``); None = every server with Intro & Credits on.
        source: The request's source; None = any waiting follow-up covers it.

    Returns:
        The covered local paths.
    """
    queued: set[str] = set()
    for job in jm.get_pending_jobs():
        cfg = job.config or {}
        if job.kind != JOB_KIND_INTRO_CREDITS or job.started_at is not None:
            continue
        if not cfg.get(WEBHOOK_FILES) or cfg.get("force"):
            continue
        if server_pin(cfg) not in (None, server_id):
            continue
        if source is not None and sent_by_a_sender(source) and not sent_by_a_sender(cfg.get("source")):
            continue
        for path in cfg.get("file_paths") or []:
            queued |= local_candidates(str(path), configs)
    return queued


def _season_folders(paths: Iterable[str], configs: list[ServerConfig]) -> set[str]:
    """Season folders of the episode files among ``paths`` (every local candidate of each sender path)."""
    return {
        os.path.dirname(candidate)
        for path in paths
        for candidate in local_candidates(str(path), configs)
        if ids_from_path(candidate).is_episode
    }


def _joinable_follow_ups(jm, configs: list[ServerConfig]) -> list[tuple[Job, set[str]]]:
    """Webhook jobs whose runner hasn't read its files yet, with the season folders they already cover (maybe none).

    Call under ``FOLLOW_UP_LOCK``. Retries, verify jobs and forced re-detects keep their own file lists.
    """
    joinable = []
    for job in jm.get_pending_jobs():
        cfg = job.config or {}
        if job.kind != JOB_KIND_INTRO_CREDITS or not cfg.get(WEBHOOK_FILES):
            continue
        if cfg.get(FILES_SEALED) or cfg.get("force") or cfg.get("retry_attempt") or cfg.get("verify"):
            continue
        joinable.append((job, _season_folders(cfg.get("file_paths") or [], configs)))
    return joinable


def _join(jm, job: Job, paths: list[str], hints: dict[str, dict[str, str]] | None, delay_s: int = 0) -> bool:
    """Add episodes (and their item id hints) to a waiting follow-up's config, and push its start back for them.

    Returns:
        False when the job is no longer pending (cancelled since it was listed, even between this read and the
        write), and nothing was added.
    """
    live = jm.get_job(job.id)
    if live is None:
        return False
    cfg = dict(live.config or {})
    cfg["file_paths"] = list(dict.fromkeys([*(cfg.get("file_paths") or []), *paths]))
    joined_hints = dict(cfg.get("webhook_item_id_hints") or {})
    joined_hints.update({p: h for p, h in (hints or {}).items() if p in paths})
    cfg["webhook_item_id_hints"] = joined_hints
    cfg.update(start_after_join(live, cfg, delay_s))
    if not jm.update_job_config_if_pending(job.id, cfg):
        return False
    jm.update_job_library_name(job.id, files_name(JOB_KIND_LABELS[JOB_KIND_INTRO_CREDITS], len(cfg["file_paths"])))
    return True


def submit_webhook_follow_up(
    *,
    preview_job_id: str | None,
    paths: list[str],
    source: str,
    item_id_hints: dict[str, dict[str, str]] | None = None,
    server_id: str | None = None,
    delay_s: int = 0,
) -> str | None:
    """Queue the Intro & Credits job for a webhook's or a Recently Added scan's files.

    Only files a server with Intro & Credits on holds are queued (the pinned server, for a pinned job), and not files a
    waiting job that publishes at least as widely already lists. Vendor webhooks arrive one at a time: a webhook's
    files join the waiting job of the same sender and pin, and an episode whose season folder a waiting job with the
    same pin already covers joins that one, while the job stays within 500 files. A new job runs at NORMAL, or at the
    preview job's priority when that is lower, and starts ``delay_s`` later; it never waits for another job.

    Args:
        preview_job_id: The Recently Added preview job that listed the files, shown as the job's companion; None for a
            webhook.
        paths: The files' paths.
        source: Webhook source (``sonarr``, ``plex``…).
        item_id_hints: ``{path: {server_id: item_id}}`` from vendor webhooks.
        server_id: Publish to this server only (``submit_follow_ups``).
        delay_s: Seconds a new job waits before it starts: the webhook delay, so the servers can add the files first.

    Returns:
        The new job's id; the joined job's id when the episodes all joined waiting jobs; None when nothing needed
        queueing.
    """
    if not paths or not markers_enabled_anywhere():
        return None
    origin = f"preview job {preview_job_id}" if preview_job_id else f"{source} webhook"
    owned = marker_owned_paths(list(paths), server_id)
    if not owned:
        logger.debug(
            "No server with Intro & Credits on{} holds the files of {}",
            f" that the job is pinned to ({server_id})" if server_id else "",
            origin,
        )
        return None
    configs = _server_configs()
    jm = get_job_manager()
    with FOLLOW_UP_LOCK:
        queued = _queued_in_waiting_follow_ups(jm, configs, server_id, source)
        fresh = [p for p in owned if not (local_candidates(p, configs) & queued)]
        if not fresh:
            logger.info("Intro & Credits for {}: its files are already pending", origin)
            return None
        rest = list(fresh)
        joined_id: str | None = None
        for waiting, folders in _joinable_follow_ups(jm, configs):
            # Only a job that publishes where this one would, and whose files get the same retries and verify.
            if server_pin(waiting.config) != server_id:
                continue
            if sent_by_a_sender(waiting.config.get("source")) != sent_by_a_sender(source):
                continue
            # A webhook's files join its sender's waiting job, as they'd share a batch; others join by season.
            same_batch = preview_job_id is None and waiting.config.get("source") == source
            mine = list(rest) if same_batch else [p for p in rest if _season_folders([p], configs) & folders]
            if not mine or len(waiting.config.get("file_paths") or []) + len(mine) > MAX_RETRY_FILES:
                continue
            if not _join(jm, waiting, mine, item_id_hints, delay_s):
                continue
            logger.info(
                "Intro & Credits for {}: {} {} job {} {}",
                origin,
                len(mine),
                "file(s) join" if same_batch else "episode(s) join",
                waiting.id[:8],
                "from the same sender" if same_batch else "of the same season",
            )
            rest = [p for p in rest if p not in mine]
            joined_id = joined_id or waiting.id
        if not rest:
            return joined_id
        preview = jm.get_job(preview_job_id) if preview_job_id else None
        hints = {p: h for p, h in (item_id_hints or {}).items() if p in rest}
        job = create_intro_credits_job(
            library_name=follow_up_name(JOB_KIND_LABELS[JOB_KIND_INTRO_CREDITS], rest, paths, preview),
            priority=follow_up_priority(preview),
            source=source,
            file_paths=rest,
            follows_job_id=preview_job_id,
            item_id_hints=hints or None,
            server_id=server_id,
            retry_delay_s=delay_s,
            webhook_files=True,
        )
    return job.id


class _ServerLookup:
    """The part of a ``ServerRegistry`` that ``resolve_per_item_pin`` reads, over the saved server configs."""

    def __init__(self, configs: list[ServerConfig]) -> None:
        self._by_id = {cfg.id: cfg for cfg in configs}

    def get_config(self, server_id: str) -> ServerConfig | None:
        return self._by_id.get(server_id)


def submit_follow_ups(
    *, preview_job_id: str | None, items: list[ProcessableItem], source: str, pin: str | None, delay_s: int = 0
) -> list[str]:
    """Queue the Intro & Credits jobs of a webhook's or a Recently Added scan's files, by the server each publishes to.

    Each file's server comes from the rule the preview workers use (``jobs.worker.resolve_per_item_pin``): the job's pin
    wins; else a non-Plex server the item came from (an Emby or Jellyfin webhook, or a Recently Added listing) gets it
    alone; else every server with Intro & Credits on does. One ``submit_webhook_follow_up`` per server.

    Args:
        preview_job_id: The Recently Added preview job that listed the files; None for a webhook.
        items: The files, with the server each came from (``ProcessableItem.server_id``) and their item id hints.
        source: What sent the files (``sonarr``, ``emby``, ``recently_added``…).
        pin: The webhook's or the scan's server pin; None when it has none.
        delay_s: Seconds a new job waits before it starts (``submit_webhook_follow_up``).

    Returns:
        The ids of the jobs queued or joined, one per server group that needed one.
    """
    if not items or not markers_enabled_anywhere():
        return []
    from ..jobs.worker import resolve_per_item_pin

    lookup = _ServerLookup(_server_configs())
    job_config = SimpleNamespace(server_id_filter=pin or None, library_ids_by_server=None)
    groups: dict[str | None, list[ProcessableItem]] = {}
    for item in items:
        # No multi-server picks in this config, so the pin is one server or none, never a set.
        pin_of_item = cast("str | None", resolve_per_item_pin(job_config, item, lookup))
        groups.setdefault(pin_of_item, []).append(item)
    queued = []
    for server_id, group in groups.items():
        hints = {item.canonical_path: dict(item.item_id_by_server) for item in group if item.item_id_by_server}
        job_id = submit_webhook_follow_up(
            preview_job_id=preview_job_id,
            paths=[item.canonical_path for item in group],
            source=source,
            server_id=server_id,
            item_id_hints=hints or None,
            delay_s=delay_s,
        )
        if job_id:
            queued.append(job_id)
    return queued


def submit_webhook_jobs(
    *,
    paths: list[str],
    source: str,
    pin: str | None,
    item_id_hints: dict[str, dict[str, str]] | None = None,
    delay_s: int = 0,
) -> list[str]:
    """Queue a webhook's Intro & Credits, Plex loudness and Plex voice activity jobs.

    Each only where that feature is on for the files. The webhook calls this when it arrives, beside its preview job
    (queued only when Previews is on for the files): none of these jobs waits for another. Each starts ``delay_s``
    later, so the servers can add the files first.
    Never raises: a markers, loudness or voice activity problem must not cost the files their previews.

    Args:
        paths: The webhook's file paths.
        source: Webhook source (``sonarr``, ``plex``…).
        pin: The server the webhook is pinned to; None when it isn't.
        item_id_hints: ``{path: {server_id: item_id}}`` from vendor webhooks.
        delay_s: The webhook delay in seconds.

    Returns:
        The ids of the jobs queued or joined.
    """
    hints = item_id_hints or {}
    # As the preview orchestrator builds a webhook path's item: the first server with an item id sent it.
    items = [
        ProcessableItem(
            canonical_path=path,
            server_id=next(iter(hints.get(path) or {}), ""),
            item_id_by_server=dict(hints.get(path) or {}),
        )
        for path in paths
    ]
    queued: list[str] = []
    try:
        queued += submit_follow_ups(preview_job_id=None, items=items, source=source, pin=pin, delay_s=delay_s)
    except Exception:
        logger.exception("Couldn't create the Intro & Credits job for a {} webhook", source)
    return (
        queued
        + submit_loudness_follow_up(None, paths, source, pin, delay_s=delay_s)
        + submit_voice_follow_up(None, paths, source, pin, delay_s=delay_s)
    )


def _reuse_or_create(
    jobs: Iterable[Job], reusable: Callable[[Job, dict[str, Any]], bool], what: str, create: Callable[[], Job]
) -> str:
    """The id of the first Intro & Credits job among ``jobs`` that ``reusable`` accepts, else of a new one.

    Call under ``_redetect_lock``, with ``jobs`` listed under it.

    Args:
        jobs: The queued or running jobs to look through.
        reusable: Whether a job (and its config) already does what was asked.
        what: What was asked, as the log names it.
        create: Creates the job when none does.
    """
    for job in jobs:
        if job.kind == JOB_KIND_INTRO_CREDITS and reusable(job, job.config or {}):
            logger.info("{} is already pending as job {}", what, job.id[:8])
            return job.id
    return create().id


def submit_redetect(path: str) -> str:
    """Queue an Inspector re-detect for one file: a forced single-file job at HIGH that asks every source again.

    While this file's previous re-detect is still queued or running, that job is returned instead: a second forced
    job would spend the online sources' budget twice and hold a HIGH slot that incoming webhook previews need.

    Args:
        path: The file's local path, already validated by the caller.

    Returns:
        The id of the new or the reused job.
    """
    jm = get_job_manager()
    with _redetect_lock:
        return _reuse_or_create(
            [*jm.get_pending_jobs(), *jm.get_running_jobs()],
            lambda _job, cfg: (
                cfg.get("source") == _REDETECT_SOURCE
                and bool(cfg.get("force"))
                and list(cfg.get("file_paths") or []) == [path]
                # A job only counting down to its retry doesn't stand in for a new click: it has done its forced run,
                # or found the file held by another job and forces it later (``job_runner._force_of``). The click
                # asks now.
                and not is_live_retry_chain(cfg)
            ),
            f"Re-detect for {os.path.basename(path)}",
            lambda: create_intro_credits_job(
                library_name=f"Intro & Credits: {os.path.basename(path)}",
                priority=PRIORITY_HIGH,
                source=_REDETECT_SOURCE,
                file_paths=[path],
                force=True,
            ),
        )


def submit_publish_retry(path: str) -> str:
    """Queue the job that delivers an Inspector save to the servers its publish didn't write.

    The save's own publish is bounded to answer the page quickly: a server whose row came back waiting or failed (the
    file busy in a running job, the deadline, a busy Plex database, a server down or not indexed yet) gets it from
    this job instead. It is a single-file HIGH job, not forced: it publishes the saved markers and asks no source
    again; its retry chain takes a server that hasn't indexed the file yet, as any job's does. A job for the file
    that hasn't started yet (an earlier one of these, or a queued re-detect) reads the saved markers when it runs, so
    that job is returned instead. A running one isn't: it decided from the markers as they were before the save.

    Args:
        path: The file's local path, already validated by the caller.

    Returns:
        The id of the new or the reused job.
    """
    jm = get_job_manager()
    with _redetect_lock:
        return _reuse_or_create(
            jm.get_pending_jobs(),
            lambda job, cfg: (
                job.started_at is None
                and cfg.get("source") == _REDETECT_SOURCE
                and list(cfg.get("file_paths") or []) == [path]
                # A retry counting down to its due time could be an hour away.
                and not cfg.get("retry_not_before")
                and not is_live_retry_chain(cfg)
            ),
            f"Intro & Credits for {os.path.basename(path)}",
            lambda: create_intro_credits_job(
                library_name=f"Intro & Credits: {os.path.basename(path)}",
                priority=PRIORITY_HIGH,
                source=_REDETECT_SOURCE,
                file_paths=[path],
            ),
        )


def _season_job_name(episode: str) -> str:
    """The job title: the show and the parsed season, so two seasons of one flat show folder read apart."""
    show = show_name(episode)
    season = ids_from_path(episode).season
    if season is None:
        return f"Intro & Credits: {show}"
    return f"Intro & Credits: {show} · {season_label(season)}"


def submit_season_publish(episode: str) -> str:
    """Queue the Season view's "Publish": a NORMAL-priority, not forced job over an episode's season group.

    The group is the one the Season view lists (``season_group``: the same show's season folders on every disk of the
    library, the same season number, at most the 40 nearest), so a flat folder holding several seasons sends only this
    season. Jobs publish every decided marker, so decided episodes go to every server that doesn't show them yet and
    undecided ones are checked again. While a Publish of exactly these episodes is still queued or running, that job is
    returned instead.

    Args:
        episode: The local path of any episode of the season, already validated by the caller.

    Returns:
        The id of the new or the reused job.
    """
    group = season_group(episode, season_videos(episode, _server_configs()))
    episodes = list(group.episodes)
    jm = get_job_manager()
    # Shared with re-detect: a double-click on either Inspector button queues one job.
    with _redetect_lock:
        return _reuse_or_create(
            [*jm.get_pending_jobs(), *jm.get_running_jobs()],
            lambda _job, cfg: (
                cfg.get("source") == _SEASON_PUBLISH_SOURCE
                and sorted(cfg.get("file_paths") or []) == episodes
                # A job only counting down to its retry has published; its retry lists only the files still waiting.
                and not is_live_retry_chain(cfg)
            ),
            f"Publish for {os.path.basename(group.folder)}",
            lambda: create_intro_credits_job(
                library_name=_season_job_name(episode),
                priority=PRIORITY_NORMAL,
                source=_SEASON_PUBLISH_SOURCE,
                file_paths=episodes,
            ),
        )


def submit_loudness_follow_up(
    preview_job_id: str | None,
    paths: list[str],
    source: str,
    pin: str | None,
    *,
    delay_s: int = 0,
) -> list[str]:
    """Queue Plex loudness for a webhook's files, or for eligible files enumerated by a preview run.

    See :func:`_submit_audio_follow_up`.
    """
    from ..loudness.job import LOUDNESS_KIND

    return _submit_audio_follow_up(LOUDNESS_KIND, preview_job_id, paths, source, pin, delay_s=delay_s)


def submit_voice_follow_up(
    preview_job_id: str | None,
    paths: list[str],
    source: str,
    pin: str | None,
    *,
    delay_s: int = 0,
) -> list[str]:
    """Queue Plex voice activity for a webhook's files, or for eligible files enumerated by a preview run.

    See :func:`_submit_audio_follow_up`.
    """
    from ..voice.job import VOICE_KIND

    return _submit_audio_follow_up(VOICE_KIND, preview_job_id, paths, source, pin, delay_s=delay_s)


def _submit_audio_follow_up(
    spec: AudioJobKind,
    preview_job_id: str | None,
    paths: list[str],
    source: str,
    pin: str | None,
    *,
    delay_s: int = 0,
) -> list[str]:
    """Queue a loudness or voice activity job for a webhook's files, or for eligible files a preview run listed.

    Never raises: a failure here must not cost the files their Intro & Credits job.

    Returns:
        The id of the job queued, as a list; empty when nothing was queued.

    The job starts as soon as a worker is free; it doesn't wait for the preview or Intro & Credits jobs. A file
    Plex hasn't added yet comes back "Not in Plex yet" and is retried.
    """
    from ..audio_jobs.runner import WEBHOOK_JOIN_LOCK

    try:
        configs = _server_configs()
        wanted = audio_follow_up_files(spec, configs, paths, pin)
        if wanted is None:
            return []
        paths, pin = wanted
        jm = get_job_manager()
        with WEBHOOK_JOIN_LOCK:
            return queue_audio_paths(jm, configs, preview_job_id, paths, source, pin, spec, delay_s=delay_s)
    except Exception:
        origin = f"preview job {preview_job_id[:8]}" if preview_job_id else f"a {source} webhook"
        logger.exception("Couldn't create the {} job for {}", spec.label, origin)
        return []
