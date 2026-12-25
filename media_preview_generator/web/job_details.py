"""What the Jobs page shows about a job beyond its own fields: its libraries, the files it lists and its retries.

Both come from saved settings, job selections and file results. Large loudness and
voice activity selections are read from their saved file lists; media files are not opened.
"""

from __future__ import annotations

import os
import unicodedata
from collections.abc import Iterable, Sequence
from datetime import datetime

from loguru import logger

from ..job_kinds import JOB_KIND_LOUDNESS, JOB_KIND_PREVIEWS, JOB_KIND_VOICE
from ..servers.base import PHOTO_LIBRARY_KIND, ServerConfig
from ..servers.ownership import OwnershipMatch, apply_path_mappings, webhook_path_candidates
from ..servers.registry import server_config_from_dict
from .jobs import Job, JobManager, JobStatus, is_user_visible_job

# The files of a saved list (over 500) looked up for its library names. The Jobs page works out the job's scope beside
# them, so naming every file's library would walk a list of thousands twice on every refresh.
_SAVED_LIST_NAMED_FILES = 20
LibraryIndex = list[list[tuple[str, OwnershipMatch]]]


def _chapter_warning_dismissed(job: Job) -> bool:
    """Tell whether the user dismissed the warning of this very completion (a re-run or retry completes anew)."""
    dismissed_at = (job.config or {}).get("chapter_warning_dismissed")
    return bool(dismissed_at) and dismissed_at == job.completed_at


def job_has_chapter_warning(job: Job) -> bool:
    """Identify finished preview heads that reported incomplete chapter outputs."""
    if (
        job.kind != JOB_KIND_PREVIEWS
        or job.status not in (JobStatus.COMPLETED, JobStatus.FAILED)
        or not is_user_visible_job(job)
        or _chapter_warning_dismissed(job)
    ):
        return False
    for publisher in job.publishers or []:
        if not isinstance(publisher, dict):
            continue
        chapters = publisher.get("chapter_counts")
        if isinstance(chapters, dict) and chapters:
            counts = (chapters.get(key) for key in ("failed", "waiting", "incomplete"))
        else:
            legacy = publisher.get("counts")
            if not isinstance(legacy, dict):
                continue
            counts = (legacy.get(key) for key in ("published_chapters_failed", "published_pending_chapters"))
        if any(type(count) is int and count > 0 for count in counts):
            return True
    return False


def job_file_paths(job: Job) -> list[str]:
    """Read inline or durable selected paths for job details and Inspector matching."""
    cfg = job.config or {}
    if not cfg.get("file_paths_ref"):
        return list(cfg.get("file_paths") or [])
    from ..audio_jobs.inputs import read_file_paths
    from .jobs import get_job_manager

    try:
        return read_file_paths(get_job_manager().config_dir, cfg)
    except (OSError, ValueError) as exc:
        logger.warning("Couldn't read the selected files of {} job {}: {}", job.kind, job.id, exc)
        return []


def saved_server_configs(entries: object) -> list[ServerConfig]:
    """The server configs in the ``media_servers`` setting, skipping an entry that can't be read, as a job does
    (``ServerRegistry.from_settings``): one bad entry must not cost the other servers' jobs their libraries.

    Args:
        entries: The setting's value.

    Returns:
        The configs, in settings order.
    """
    configs: list[ServerConfig] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        try:
            configs.append(server_config_from_dict(entry))
        except Exception as exc:
            # The Jobs page comes here on every refresh; the warning is the registry's, once per job.
            logger.debug("Skipped media server {!r}: {}: {}", entry.get("name"), type(exc).__name__, exc)
    return configs


def job_library_names(
    job: Job, configs: Sequence[ServerConfig], requested_paths: Sequence[str] | None = None
) -> list[str]:
    """The names of the libraries in a job's :func:`job_library_scope`, for the library tag of its row.

    Args:
        job: The job.
        configs: The saved server configs.
        requested_paths: The job's file paths when the caller already loaded them; read from the job when ``None``.

    Returns:
        Distinct library names in the order found; empty when the job names neither libraries nor files (a whole-
        server scan) or none of them is in a saved library.
    """
    paths = job_file_paths(job) if requested_paths is None else requested_paths
    if (job.config or {}).get("file_paths_ref"):
        paths = paths[:_SAVED_LIST_NAMED_FILES]
    return scope_library_names(job_library_scope(job, configs, requested_paths=paths), configs)


def scope_library_names(scope: Iterable[dict[str, str]], configs: Sequence[ServerConfig]) -> list[str]:
    """The distinct names of the saved libraries among :func:`job_library_scope` rows, in the rows' order.

    A row for a library that is no longer saved carries its id where the name would be, so it gives no name.
    """
    saved = {(server.id, str(library.id)) for server in configs for library in server.libraries}
    return _distinct(row["library_name"] for row in scope if (row["server_id"], row["library_id"]) in saved)


def job_library_scope(
    job: Job,
    configs: Sequence[ServerConfig],
    path_cache: dict[str, list[OwnershipMatch]] | None = None,
    requested_paths: Sequence[str] | None = None,
) -> list[dict[str, str]]:
    """Resolve saved job selections or requested paths to exact server/library pairs.

    This describes configured library association, not publication success. Source
    attribution on ``job.server_id`` is not a publication pin. Unknown or ambiguous
    legacy selections stay unknown. Only saved config and string paths are consulted.
    """
    cfg = job.config or {}
    pin = str(cfg.get("server_id") or "")
    servers = {server.id: server for server in configs}
    pairs: dict[tuple[str, str], dict[str, str]] = {}

    def add(server_id: str, library_id: str, library_name: str = "") -> None:
        if not server_id or not library_id or (pin and server_id != pin):
            return
        if (server_id, library_id) in pairs:
            return
        server = servers.get(server_id)
        library = next((lib for lib in server.libraries if str(lib.id) == library_id), None) if server else None
        pairs[(server_id, library_id)] = {
            "server_id": server_id,
            "server_name": server.name
            if server
            else (job.server_name if job.server_id == server_id else server_id) or server_id,
            "server_type": server.type.value
            if server
            else (job.server_type if job.server_id == server_id else "") or "",
            "library_id": library_id,
            "library_name": library.name if library else library_name or library_id,
        }

    selections = cfg.get("libraries") or []
    for pair in selections:
        if isinstance(pair, dict):
            add(str(pair.get("server_id") or ""), str(pair.get("library_id") or ""))
    if selections:
        return list(pairs.values())

    ids = [str(value) for value in cfg.get("selected_library_ids") or [] if value]
    if not ids and job.library_id:
        ids = [str(job.library_id)]
    # A webhook job also carries the whole library list of its server; the files it holds say which ones it covers.
    selected_names = [] if cfg.get("webhook_paths") else cfg.get("selected_libraries") or []
    selection_server = pin or str(job.server_id or "")
    for library_id in ids:
        if selection_server:
            add(selection_server, library_id)
        else:
            matches = [server for server in configs if any(str(lib.id) == library_id for lib in server.libraries)]
            if len(matches) == 1:
                add(matches[0].id, library_id)
    if ids:
        return list(pairs.values())
    if selected_names:
        for name in selected_names:
            name_matches = [
                (server, lib)
                for server in configs
                if not selection_server or server.id == selection_server
                for lib in server.libraries
                if lib.name == name
            ]
            if selection_server or len(name_matches) == 1:
                for server, library in name_matches:
                    add(server.id, str(library.id))
        return list(pairs.values())

    cache = path_cache if path_cache is not None else {}
    mapping_boundaries = {
        unicodedata.normalize("NFC", str(prefix)).replace("\\", "/").rstrip("/")
        for server in configs
        for mapping in server.path_mappings
        for prefix in [
            mapping.get("remote_prefix"),
            mapping.get("plex_prefix"),
            mapping.get("local_prefix"),
            *(mapping.get("webhook_prefixes") or []),
        ]
        if prefix
    }
    given = job_file_paths(job) if requested_paths is None else requested_paths
    paths = [*given, *(cfg.get("webhook_paths") or [])]
    paths.extend(
        (cfg.get("version_rerun_files") or {}).keys() if isinstance(cfg.get("version_rerun_files"), dict) else []
    )
    index = _library_index(configs)
    for path in dict.fromkeys(path for path in paths if isinstance(path, str) and path):
        # Sibling files share prefix matches. A requested folder that is itself a
        # mapping boundary may translate differently, so keep its exact key.
        normalized = unicodedata.normalize("NFC", path).replace("\\", "/")
        key = (
            "path:" + normalized
            if normalized.rstrip("/") in mapping_boundaries
            else "directory:" + os.path.dirname(normalized)
        )
        if key not in cache:
            cache[key] = _library_matches(path, list(configs), index)
        for match in cache[key]:
            add(match.server_id, match.library_id, match.library_name)
    return list(pairs.values())


def _library_index(configs: Sequence[ServerConfig]) -> LibraryIndex:
    """Translate library roots once instead of repeating that work for every file, in the order
    ``ownership.find_library_matches`` gives: by server, photo libraries last."""
    index: LibraryIndex = []
    for server in configs:
        if not server.enabled:
            continue
        for library in sorted(server.libraries, key=lambda library: library.kind == PHOTO_LIBRARY_KIND):
            prefixes = []
            for remote in library.remote_paths:
                if not (remote or "").strip():
                    continue
                for local in apply_path_mappings(remote, server.path_mappings):
                    if (local or "").strip():
                        prefix = unicodedata.normalize("NFC", local.replace("\\", "/").rstrip("/")) + "/"
                        prefixes.append((prefix, OwnershipMatch(server.id, library.id, library.name, local)))
            index.append(prefixes)
    return index


def _library_matches(path: str, configs: list[ServerConfig], index: LibraryIndex) -> list[OwnershipMatch]:
    """The libraries holding a file, whether the path is this app's or the sender's (Sonarr's ``/data/...``): the
    first of its local forms (``webhook_path_candidates``) that any library holds."""
    matches = _indexed_matches(path, index)
    if matches:
        return matches
    for candidate in webhook_path_candidates(path, configs)[1:]:
        matches = _indexed_matches(candidate, index)
        if matches:
            return matches
    return []


def _indexed_matches(path: str, index: LibraryIndex) -> list[OwnershipMatch]:
    """Match canonical paths before constructing unnecessary sender aliases."""
    path = unicodedata.normalize("NFC", path).replace("\\", "/")
    normalized = os.path.dirname(path).rstrip("/") + "/" + os.path.basename(path)
    matches = []
    for prefixes in index:
        for prefix, match in prefixes:
            if normalized.startswith(prefix):
                matches.append(match)
                break
    return matches


def _distinct(names: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        key = name.strip().casefold()
        if key and key not in seen:
            seen.add(key)
            out.append(name.strip())
    return out


def _saved_number(config: dict, key: str) -> int:
    """A whole number from a job's saved config; 0 when it's missing or damaged (a hand-edited or half-written row)."""
    try:
        return int(config.get(key) or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def chain_attempts(job_manager: JobManager, chain: Job) -> dict:
    """The lineage of a retry chain, as Job details' Attempts list reads it.

    Args:
        job_manager: The job manager.
        chain: The chain's head, the originating job.

    Returns:
        ``{"chain_id", "max_attempts", "attempts"}``: the originating run first, then each retry by attempt number.
    """
    chain_id = chain.id

    # A retry child has ``is_retry`` + ``parent_job_id``; rows saved by older versions have
    # ``is_retry_attempt`` + ``parent_chain_id``. Walk both, deduped by id for a row carrying both pairs.
    def _is_child(j):
        cfg = j.config or {}
        if cfg.get("is_retry") and cfg.get("parent_job_id") == chain_id:
            return True
        if cfg.get("is_retry_attempt") and cfg.get("parent_chain_id") == chain_id:
            return True
        return False

    seen_child_ids: set[str] = set()
    children = []
    for j in job_manager.get_all_jobs():
        if _is_child(j) and j.id not in seen_child_ids:
            seen_child_ids.add(j.id)
            children.append((_saved_number(j.config, "retry_attempt"), j))
    children.sort(key=lambda child: (child[0], child[1].created_at or ""))

    def _duration_sec(j, end_iso: str | None = None) -> float | None:
        # Wall-clock time from job creation to terminal state. Used
        # in the dropdown option label so the user can see at a glance
        # which attempt was a 30s nope vs a 5min real publish.
        # ``end_iso`` overrides completed_at: Run 1 ended when retry 1 was spawned, not when the chain finished.
        end_value = end_iso or j.completed_at
        if not end_value or not j.created_at:
            return None
        try:
            start = datetime.fromisoformat(j.created_at)
            end = datetime.fromisoformat(end_value)
            return max(0.0, (end - start).total_seconds())
        except (TypeError, ValueError):
            return None

    # Retry eligibility is shared with the scheduler; a failed chapter attempt may be retryable.
    from ..loudness.job import NOT_IN_LIBRARY, WAITING
    from ..processing.retry_queue import publisher_needs_retry, publisher_retry_count
    from ..voice import job as voice_job

    def _pending_servers(job_obj) -> list[dict]:
        """Derive the list of per-server "still pending" counts from
        the job's ``publishers`` snapshot.

        Returns an empty list when nothing is pending. Each entry:
        ``{"server_id", "server_name", "server_type", "count"}``.
        The frontend renders one badge per entry on the matching
        attempt pill so the user sees "Jellyfin was the holdout"
        without opening per-attempt logs.

        Defensive against malformed ``publishers`` entries — the field
        is typed ``list[dict]`` but persisted to disk, so a partial
        write or hand-edited row could surface non-dict elements that
        would raise ``AttributeError`` on ``.get()`` and 500 the whole
        ``/attempts`` response. Skip those entries quietly.
        """
        rows: list[dict] = []
        for pub in (job_obj.publishers or []) if job_obj else []:
            if not isinstance(pub, dict):
                continue
            counts = pub.get("counts") or {}
            if not isinstance(counts, dict):
                continue
            if job_obj.kind == JOB_KIND_LOUDNESS:
                n = sum(counts.get(status, 0) for status in (WAITING, NOT_IN_LIBRARY))
            elif job_obj.kind == JOB_KIND_VOICE:
                n = sum(counts.get(status, 0) for status in (voice_job.WAITING, voice_job.NOT_IN_LIBRARY))
            else:
                n = publisher_retry_count(pub)
            if n > 0:
                rows.append(
                    {
                        "server_id": pub.get("server_id"),
                        "server_name": pub.get("server_name"),
                        "server_type": (pub.get("server_type") or "").lower(),
                        "count": int(n),
                    }
                )
        return rows

    attempts: list[dict] = []

    # First entry: the originating dispatch == the chain Job itself.
    # Selecting it in the dropdown loads /api/jobs/<chain_id>/logs,
    # which serves the original dispatch's log file (FFmpeg + Plex/Emby
    # publish lines + the PUBLISHED_PENDING_REGISTRATION message
    # that triggered the chain). The chain's status field reflects
    # the WHOLE lifecycle (PENDING while between firings, RUNNING
    # during a firing, COMPLETED when chain succeeds, FAILED on
    # exhaustion), so the dropdown label shows the right glyph.
    #
    # ``pending_servers`` is unconditionally empty on the originating
    # entry: the chain head's ``publishers`` snapshot is refreshed at
    # terminal (Hook 3 in job_runner.py), so by the time the user
    # looks it reflects post-retry truth, not what was pending after
    # the initial dispatch. The "why" lives on the retry pills and
    # the chain-summary subtitle; reconstructing the initial pending
    # state isn't worth the complexity.
    attempts.append(
        {
            "id": chain.id,
            "retry_attempt": 0,
            "status": chain.status.value if hasattr(chain.status, "value") else str(chain.status),
            "created_at": chain.created_at,
            "started_at": chain.started_at,
            "completed_at": chain.completed_at,
            "error": chain.error,
            "duration_sec": _duration_sec(chain, end_iso=(chain.config or {}).get("retry_started_at")),
            "is_originating": True,
            "pending_servers": [],
        }
    )

    def _reconstruct_retry_reason(child_job, attempt_num: int) -> dict | None:
        """Best-effort backfill of ``retry_reason`` for legacy chains
        that ran before this field was persisted on config (the chain completed but the modal banner
        was blank because no child carried a structured reason).

        The chain head's per-file JSONL preserves the historical pending
        statuses for paths that reached the per-file orchestrator — the
        in-memory ``publishers`` ``best_per_path`` merge only affects
        display, not the JSONL — so we can rebuild ``pending_by_server``
        and ``stale_paths`` for those rows.

        Known limitation: ``unresolved`` is hard-coded to 0 because an
        unresolved path leaves NO JSONL row (the Plex resolver
        short-circuits before per-file dispatch). Legacy chains whose
        ONLY retry trigger was unresolved paths will still render a
        blank banner — there's no signal left to reconstruct from.
        Publisher-pending and stale-path triggers (the common cases)
        reconstruct correctly.

        Limited to ``retry_attempt == 1``: subsequent attempts would
        need temporal slicing of JSONL rows by ``ts`` against each
        child's ``started_at`` — brittle for the marginal value. The
        first child's reason captures the dominant signal for the vast
        majority of real chains (1-2 retries before terminal).
        """
        if attempt_num != 1:
            return None
        child_paths_raw = child_job.config.get("webhook_paths") or []
        child_paths = {p for p in child_paths_raw if isinstance(p, str)}
        pending_by_server: dict[str, int] = {}
        stale_paths = 0
        seen_files: set[str] = set()
        for fr in job_manager.get_file_results(chain.id, dedup_by_path=False):
            file_path = fr.get("file")
            if not file_path or file_path in seen_files:
                continue
            # The first row per file captures the ORIGINAL dispatch's
            # state — exactly the data that drove the retry decision.
            # Filter out files that aren't part of this child's scope so
            # a chain with 8 paths but only 2 retried doesn't surface
            # blockers from the 6 successful paths.
            if child_paths and file_path not in child_paths:
                continue
            seen_files.add(file_path)
            if fr.get("outcome") == "skipped_file_not_found":
                stale_paths += 1
                continue
            for s in fr.get("servers") or []:
                if publisher_needs_retry(s):
                    name = s.get("name") or "?"
                    pending_by_server[name] = pending_by_server.get(name, 0) + 1
        if not pending_by_server and stale_paths == 0:
            return None
        return {
            "unresolved": 0,
            "stale_paths": stale_paths,
            "pending_by_server": pending_by_server,
        }

    for attempt_num, j in children:
        # ``retry_reason`` is the structured trigger captured at spawn
        # time by ``job_runner._spawn_retry_job``. The modal's
        # "Retried Nx because…" banner derives its summary from these
        # entries — required because the live ``publishers`` snapshot
        # gets refreshed away from pending statuses once the chain
        # succeeds. For legacy children
        # without the field, fall back to a JSONL reconstruction so
        # historical chains in the DB don't render blank banners.
        retry_reason_value = j.config.get("retry_reason")
        if retry_reason_value is None:
            retry_reason_value = _reconstruct_retry_reason(j, attempt_num)
        attempts.append(
            {
                "id": j.id,
                "retry_attempt": attempt_num,
                "status": j.status.value if hasattr(j.status, "value") else str(j.status),
                "created_at": j.created_at,
                "started_at": j.started_at,
                "completed_at": j.completed_at,
                "error": j.error,
                "duration_sec": _duration_sec(j),
                "is_originating": False,
                "pending_servers": _pending_servers(j),
                "retry_reason": retry_reason_value,
            }
        )

    return {
        "chain_id": chain_id,
        "max_attempts": _saved_number(chain.config, "retry_max_attempts"),
        "attempts": attempts,
    }


def job_file_list(job: Job, results: Iterable[dict], limit: int) -> tuple[list[dict], int]:
    """The first files of a job for its row on the Jobs page, each with the title its job log names it by.

    The files the job was given come first, in order (a webhook batch, a Season, the batch a re-check holds), then the
    files it has run that it wasn't given (a library scan lists its files as it goes).

    Args:
        job: The job.
        results: Its file results (``JobManager.get_file_results``).
        limit: The most files returned.

    Returns:
        ``([{"title", "name", "path"}], total)``: the total counts every file the job lists or has run, or its
        progress total when that is larger.
    """
    from ..markers.job_log import file_title
    from ..markers.titles import TITLE_CACHE

    cfg = job.config or {}
    held = cfg.get("version_rerun_files")
    given = [str(p) for p in job_file_paths(job) if p]
    given += [str(p) for p in (held if isinstance(held, dict) else {})]
    ran = [str(r.get("file") or "") for r in results]
    ordered = [p for p in dict.fromkeys([*given, *ran]) if p]
    stored_count = cfg.get("file_paths_count")
    total = max(len(ordered), int(job.progress.total_items or 0), stored_count if type(stored_count) is int else 0)
    files = []
    for path in ordered[: max(0, limit)]:
        server_title, year = TITLE_CACHE.get(path) or (None, None)
        name = os.path.basename(path.rstrip("/")) or path
        files.append({"title": file_title(path, server_title, year), "name": name, "path": path})
    return files, total
