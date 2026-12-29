"""The jobs that follow a webhook or a preview run: queueing an audio kind's, and the names, priority and start time
every follow-up job (Intro & Credits too) takes.
"""

from __future__ import annotations

import os
import threading
from datetime import timedelta
from typing import Any

from loguru import logger

from ..job_kinds import PRIORITY_NORMAL
from ..jobs.job_files import MAX_RETRY_FILES
from ..jobs.join_delay import joined_start_in_s, max_join_wait_s
from ..jobs.lifecycle import FILES_SEALED, WEBHOOK_FILES, server_pin
from ..servers.base import ServerConfig, ServerType
from ..servers.ownership import webhook_path_candidates
from ..servers.registry import saved_server_configs
from ..utils import parse_utc
from ..utils import utcnow as _utcnow
from ..web.job_models import Job, incoming_job_priority
from ..web.jobs import JobManager, get_job_manager
from ..web.settings_manager import get_settings_manager
from .inputs import read_file_paths
from .kind import AudioJobKind

# A webhook joining a waiting job's files takes this; so does the runner sealing them.
WEBHOOK_JOIN_LOCK = threading.Lock()


def local_candidates(path: str, configs: list[ServerConfig]) -> set[str]:
    # The candidates orchestrator.resolve_webhook_path_to_canonical tries, without its on-disk check.
    return set(webhook_path_candidates(path, configs))


def files_name(label: str, count: int) -> str:
    return f"{label} · {count} files"


def follow_up_name(label: str, rest: list[str], paths: list[str], preview: Job | None, title: str | None = None) -> str:
    """A follow-up's title: its preview job's name while it keeps every file, else the one file or the count.

    ``title`` is what the webhook calls that one file, when it says.
    """
    if len(rest) == len(paths) and preview is not None and preview.library_name:
        return f"{label} · {preview.library_name}"
    if len(rest) == 1:
        return f"{label} · {title or os.path.basename(rest[0])}"
    return files_name(label, len(rest))


def follow_up_priority(preview: Job | None) -> int:
    # Never ahead of the preview job it follows: with incoming jobs set to Low, previews still drain first.
    return max(PRIORITY_NORMAL, preview.priority if preview is not None else incoming_job_priority())


def start_after_join(job: Job, cfg: dict[str, Any], delay_s: int) -> dict[str, str]:
    """The config key to change so a file joining a waiting job gets its delay too (``join_delay``).

    Args:
        job: The waiting job.
        cfg: Its config.
        delay_s: The joining file's delay.

    Returns:
        ``{"retry_not_before": ...}``, or nothing when the file or the job has no delay, or the job already starts later
        than the file asks for.
    """
    raw = cfg.get("retry_not_before")
    if not delay_s or not raw:
        return {}
    created, start = parse_utc(job.created_at), parse_utc(raw)
    if created is None or start is None:
        return {}
    now = _utcnow()
    waited_s = (now - created).total_seconds()
    max_wait_s = max_join_wait_s(delay_s, float(cfg.get("retry_delay") or 0))
    due = now + timedelta(seconds=joined_start_in_s(delay_s, waited_s=waited_s, max_wait_s=max_wait_s))
    return {"retry_not_before": due.isoformat()} if due > start else {}


def audio_follow_up_files(
    spec: AudioJobKind, configs: list[ServerConfig], paths: list[str], pin: str | None
) -> tuple[list[str], str | None] | None:
    """The files of a webhook or preview run that get a job of the kind, and the server that job is pinned to.

    Args:
        spec: The feature's job kind.
        configs: The saved servers.
        paths: The files.
        pin: The server the webhook or scan is pinned to; None when it isn't.

    Returns:
        ``(files, pin)``, each file once; None when nothing is to be queued.
    """
    if not paths or not spec.enabled_anywhere(configs):
        return None
    # A known non-Plex originator can ask enabled Plex owners. A Plex pin never grants another server access.
    if pin is not None:
        pinned = next((cfg for cfg in configs if cfg.id == pin), None)
        if pinned is None:
            return None
        if pinned.type is ServerType.PLEX:
            if not spec.enabled_anywhere([pinned]):
                return None
        else:
            pin = None
    eligible = [cfg for cfg in configs if pin in (None, cfg.id)]
    paths = list(
        dict.fromkeys(
            path
            for path in paths
            if any(spec.matches(candidate, eligible) for candidate in local_candidates(path, configs))
        )
    )
    return (paths, pin) if paths else None


def queue_audio_paths(
    jm: JobManager,
    configs: list[ServerConfig],
    preview_job_id: str | None,
    paths: list[str],
    source: str,
    pin: str | None,
    spec: AudioJobKind,
    *,
    title: str | None = None,
    delay_s: int = 0,
) -> list[str]:
    """Persist one job of the kind, deduplicating only a preview's own work under the creation lock.

    A webhook's files (no preview job) join a waiting job of the kind from the same sender with the same pin instead,
    as they'd share a webhook batch.

    Returns:
        The new or joined job's id as a list; empty when this preview's earlier follow-ups already list every file.
    """
    if not preview_job_id:
        joined = _join_waiting_audio_job(jm, configs, paths, source, pin, spec, delay_s=delay_s)
        if joined:
            return [joined]

    queued: set[str] = set()
    for earlier in jm.get_all_jobs() if preview_job_id else []:
        cfg = earlier.config or {}
        if earlier.kind == spec.kind and cfg.get("follows_job_id") == preview_job_id and server_pin(cfg) in (None, pin):
            for path in read_file_paths(jm.config_dir, cfg):
                queued |= local_candidates(path, configs)
    rest = [path for path in paths if not (local_candidates(path, configs) & queued)]
    if not rest:
        return []
    preview = jm.get_job(preview_job_id) if preview_job_id else None
    job = spec.create(
        library_name=follow_up_name(spec.label, rest, paths, preview, title),
        priority=follow_up_priority(preview),
        source=source,
        file_paths=rest,
        follows_job_id=preview_job_id,
        server_id=pin,
        retry_delay_s=delay_s,
        **({} if preview_job_id else {"webhook_files": True}),
    )
    return [job.id]


def _join_waiting_audio_job(
    jm: JobManager,
    configs: list[ServerConfig],
    paths: list[str],
    source: str,
    pin: str | None,
    spec: AudioJobKind,
    *,
    delay_s: int = 0,
) -> str | None:
    """Add a webhook's files to a waiting job of the kind from the same sender with the same pin.

    Call under ``WEBHOOK_JOIN_LOCK``, which the runner holds to seal its files (voice jobs run on the same runner).

    Returns:
        The id of the job that now lists the files; None when no waiting job could take them.
    """
    for job in jm.get_pending_jobs():
        cfg = job.config or {}
        if job.kind != spec.kind or job.started_at is not None or not cfg.get(WEBHOOK_FILES):
            continue
        if cfg.get(FILES_SEALED) or cfg.get("retry_attempt") or cfg.get("file_paths_ref") is not None:
            continue
        if cfg.get("source") != source or server_pin(cfg) != pin:
            continue
        listed = list(cfg.get("file_paths") or [])
        covered = {candidate for path in listed for candidate in local_candidates(path, configs)}
        new = [path for path in paths if not (local_candidates(path, configs) & covered)]
        if len(listed) + len(new) > MAX_RETRY_FILES:
            continue
        if new:
            updates = {"file_paths": listed + new, **start_after_join(job, cfg, delay_s)}
            if not jm.update_job_config_if_pending(job.id, updates):
                continue
            jm.update_job_library_name(job.id, files_name(spec.label, len(listed) + len(new)))
        return job.id
    return None


def submit_audio_follow_up(
    spec: AudioJobKind,
    preview_job_id: str | None,
    paths: list[str],
    source: str,
    pin: str | None,
    *,
    title: str | None = None,
    delay_s: int = 0,
) -> list[str]:
    """Queue a loudness or voice activity job for a webhook's files, or for eligible files a preview run listed.

    Never raises: a failure here must not cost the files their Intro & Credits job.

    Returns:
        The id of the job queued, as a list; empty when nothing was queued.

    The job starts as soon as a worker is free; it doesn't wait for the preview or Intro & Credits jobs. A file
    Plex hasn't added yet comes back "Not in Plex yet" and is retried.
    """
    try:
        configs = saved_server_configs(get_settings_manager().get("media_servers"))
        wanted = audio_follow_up_files(spec, configs, paths, pin)
        if wanted is None:
            return []
        paths, pin = wanted
        jm = get_job_manager()
        with WEBHOOK_JOIN_LOCK:
            return queue_audio_paths(
                jm, configs, preview_job_id, paths, source, pin, spec, title=title, delay_s=delay_s
            )
    except Exception:
        origin = f"preview job {preview_job_id[:8]}" if preview_job_id else f"a {source} webhook"
        logger.exception("Couldn't create the {} job for {}", spec.label, origin)
        return []
