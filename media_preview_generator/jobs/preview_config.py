"""Turns a preview job's saved overrides into the Config it runs with."""

import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from loguru import logger

from ..config import Config, ConfigValidationError, derive_legacy_plex_view, split_library_selectors
from ..results_versions.registry import redo_scope
from ..results_versions.state import read_state
from ..scan_filters import FILTER_CONFIG_KEYS
from ..utils import parse_utc
from ..web.job_models import Job
from ..web.jobs import JobManager
from ..web.settings_manager import SettingsManager

# The source of a scheduled "Recently added" scan's job: its lookback and libraries are read only from such a job.
RECENTLY_ADDED_JOB_SOURCE = "scheduled_recently_added"


# The only Config attributes a job override may set directly; the other overrides are the named keys the
# override loop in run_job translates itself. Anything else that names a Config attribute (ffmpeg_path,
# plex_token, ...) is ignored, since the saved job config is replayed on every start path.
_CONFIG_ATTRIBUTE_OVERRIDES = frozenset({"regenerate_thumbnails", "sort_by"}) | FILTER_CONFIG_KEYS


def fail_invalid_config(job_manager: JobManager, job_id: str, exc: ConfigValidationError) -> None:
    """Fail a job whose saved settings don't validate, listing what is wrong."""
    job_manager.complete_job(job_id, error=f"Configuration validation failed: {'; '.join(exc.errors)}")


class LibrarySelectionError(ValueError):
    """A job names a library that no saved server has."""


def resolve_library_names(
    ids: list[str], titles: list[str], media_servers: list, pinned_server_id: str | None
) -> dict[str, list[str]]:
    """Turn a job's library names (or unusual ids) into the ids each saved server has for them.

    Args:
        ids: Library ids picked alongside the names.
        titles: Library names, lowercased.
        media_servers: The ``media_servers`` setting.
        pinned_server_id: The only server to look on, when the job is pinned to one.

    Returns:
        Server id -> library ids.

    Raises:
        LibrarySelectionError: A name matches no library. Scanning everything instead would not be what was asked.
    """
    from ..servers.registry import saved_server_configs

    by_server: dict[str, list[str]] = {}
    found: set[str] = set()
    for server in saved_server_configs(media_servers):
        if not server.enabled or (pinned_server_id and server.id != pinned_server_id):
            continue
        for library in server.libraries:
            # An id that doesn't look like one (neither digits nor a UUID) arrives among the names.
            keys = {library.name.lower(), str(library.id).lower()}
            if keys & set(titles) or str(library.id) in ids:
                found |= keys
                by_server.setdefault(server.id, []).append(str(library.id))
    missing = [title for title in titles if title not in found]
    if missing:
        raise LibrarySelectionError(
            f"No library named {', '.join(repr(title) for title in missing)} on the server(s) this job runs on, "
            "so nothing was scanned. Start the job again and pick the libraries from the list."
        )
    return by_server


def _apply_library_scope(config: Config, overrides: dict, media_servers: list, pinned_server_id: str | None) -> None:
    """Limit ``config`` to the libraries the job picked, whatever order its keys are in.

    The most exact selection wins: ``libraries`` pairs, else ``selected_library_ids``, else ``selected_libraries``
    (ids or names; empty means every library). A job with none of them keeps the saved settings' selection.

    Args:
        config: The job's Config.
        overrides: The job's config overrides.
        media_servers: The ``media_servers`` setting.
        pinned_server_id: The server the job is pinned to, if any.

    Raises:
        LibrarySelectionError: A library name in a scan matches no saved library.
    """
    by_server: dict[str, list[str]] = {}
    for pair in overrides.get("libraries") or []:
        ids = by_server.setdefault(str(pair["server_id"]), [])
        if str(pair["library_id"]) not in ids:
            ids.append(str(pair["library_id"]))
    if by_server:
        config.library_ids_by_server = by_server
        config.plex_library_ids = None
        return

    if not {"selected_library_ids", "selected_libraries"} & overrides.keys():
        return
    ids, _ = split_library_selectors(overrides.get("selected_library_ids"))
    titles: list[str] = []
    if not ids:
        ids, titles = split_library_selectors(overrides.get("selected_libraries"))
    config.plex_library_ids = ids or None
    # Scans only read ids. A webhook job runs its own files, so it needs no titles resolved.
    if titles and media_servers and not overrides.get("webhook_paths"):
        config.library_ids_by_server = resolve_library_names(ids, titles, media_servers, pinned_server_id)
        config.plex_library_ids = None


@contextmanager
def working_folder(base: str) -> Iterator[str]:
    """A job's own scratch folder under ``base``, deleted however the job ends.

    Args:
        base: The configured temp folder.

    Yields:
        The new folder's path.
    """
    from ..utils import setup_working_directory

    path = setup_working_directory(base)
    logger.debug("Created working temp folder: {}", path)
    try:
        yield path
    finally:
        if os.path.isdir(path):
            try:
                shutil.rmtree(path)
                logger.debug("Cleaned up working temp folder: {}", path)
            except OSError as exc:
                logger.warning(
                    "Could not clean up the working temp folder at {} ({}). "
                    "Leftover scratch files won't affect future jobs but will use disk space: "
                    "you can safely delete this folder manually if it grows too large.",
                    path,
                    exc,
                )


def apply_job_config(config: Config, job: Job, config_overrides: dict | None, settings: SettingsManager) -> None:
    """Lay this job's server name and overrides over a Config loaded for its pinned server.

    Args:
        config: The Config from ``load_config(server_id=...)``, which holds the pinned server's connection settings.
        job: The job as saved now.
        config_overrides: What the start call asked for.
        settings: The settings manager.

    Raises:
        LibrarySelectionError: A library name in a scan matches no saved library.
    """
    overrides = config_overrides or {}
    media_servers = settings.get("media_servers") or []
    pinned_server_id = overrides.get("server_id") or None

    # Log lines are prefixed "[<name>]" so servers can be told apart.
    server_display_name = derive_legacy_plex_view(media_servers, server_id=pinned_server_id).get("server_display_name")
    if pinned_server_id:
        pinned = next(
            (e for e in media_servers if isinstance(e, dict) and e.get("id") == pinned_server_id),
            None,
        )
        if pinned:
            server_display_name = pinned.get("name") or pinned_server_id
            if str(pinned.get("type") or "").lower() != "plex":
                # The Config's libraries are a Plex server's, and their ids mean nothing to this one.
                config.plex_library_ids = None
        if not pinned or not pinned.get("enabled", True):
            logger.warning(
                "This job is set to a server that isn't set up or is turned off (id {!r}), so its files are "
                "skipped. Pick another server in the job or schedule.",
                pinned_server_id,
            )
    if server_display_name:
        config.server_display_name = server_display_name

    for key, value in overrides.items():
        if key == "force_generate":
            config.regenerate_thumbnails = bool(value)
        elif key == "redo_older":
            config.redo_older = frozenset(redo_scope(value))
            config.redo_previews_since = _previews_since_epoch() if "previews" in config.redo_older else None
        elif key == "webhook_paths":
            config.webhook_paths = [str(path).strip() for path in value if str(path).strip()]
        elif key == "retry_owed":
            if isinstance(value, dict):
                config.retry_owed = {
                    str(path): {str(server_id): str(status) for server_id, status in owed.items()}
                    for path, owed in value.items()
                    if isinstance(owed, dict)
                }
        elif key == "regenerated_paths":
            # A retry queued by an earlier version: the files it had already regenerated.
            if isinstance(value, list | tuple):
                config.retry_owed = {str(path): {} for path in value if path}
        elif key == "webhook_deleted_paths":
            # Radarr/Sonarr deletedFiles[] from upgrade events.
            # Forwarded to process_canonical_path so cleanup +
            # deleted-path nudge target the right paths.
            if isinstance(value, list | tuple):
                config.webhook_deleted_paths = [str(path).strip() for path in value if str(path).strip()] or None
        elif key == "source":
            # Trigger pill (sonarr/radarr/sportarr/plex/…) so
            # spawned retry-chain rows can render the same
            # source pill the parent dispatch row carries.
            if value:
                config.webhook_source = str(value).strip().lower() or None
        elif key == "webhook_item_id_hints":
            # Per-path ``{server_id: item_id}`` hints from vendor
            # webhooks — passed through to process_canonical_path
            # so it skips reverse lookups.
            if isinstance(value, dict) and value:
                cleaned: dict[str, dict[str, str]] = {}
                for path, by_server in value.items():
                    if not isinstance(path, str) or not path:
                        continue
                    if not isinstance(by_server, dict):
                        continue
                    inner = {str(sid): str(item_id) for sid, item_id in by_server.items() if sid and item_id}
                    if inner:
                        cleaned[path] = inner
                config.webhook_item_id_hints = cleaned or None
        elif key == "server_id":
            # Pin downstream dispatchers to publish for this server only.
            config.server_id_filter = str(value) if value else None
        elif key in ("lookback_hours", "library_ids") and overrides.get("source") == (RECENTLY_ADDED_JOB_SOURCE):
            # A scheduled "Recently added" scan (start_recently_added_job_async).
            if key == "lookback_hours":
                # The saved window: a schedule tick while this scan waited may have widened it
                # (_widen_recently_added_window).
                hours = (job.config or {}).get("lookback_hours", value)
                config.recently_added_since = recently_added_since(job, hours)
            else:
                config.recently_added_library_ids = [str(v) for v in value or []] or None
        elif key in ("follow_up_kinds", "make_previews") and overrides.get("source") == (RECENTLY_ADDED_JOB_SOURCE):
            if key == "follow_up_kinds":
                config.recently_added_follow_up_kinds = [str(v) for v in value] if value is not None else None
            else:
                config.recently_added_make_previews = bool(value)
        elif key in _CONFIG_ATTRIBUTE_OVERRIDES:
            setattr(config, key, value)
        elif hasattr(config, key):
            # Every start path replays the saved job config here (revival, resume, Reprocess,
            # schedules), so only the allow-listed attributes may reach Config.
            logger.warning("Job {}: ignored config override {!r}, which a job can't set", job.id[:8], str(key))

    _apply_library_scope(config, overrides, media_servers, pinned_server_id)


def _previews_since_epoch() -> float | None:
    """When the previews version was last bumped, as epoch seconds; None when it is not recorded or unreadable."""
    entry = read_state().get("previews")
    if entry is None:
        return None
    since = parse_utc(entry.since)
    return None if since is None else since.timestamp()


def recently_added_since(job: Job, lookback_hours: float | str | None) -> datetime | None:
    """When a scheduled "Recently added" scan's window starts: the schedule's lookback before the job was created.

    The scan lists from there to when it runs (``run_processing``, after the job gate), so a run that waited for a slot,
    or was revived after a restart, still lists everything added in the hour(s) before the schedule fired.

    Args:
        job: The Recently Added job.
        lookback_hours: The schedule's window, in hours.

    Returns:
        The window's start (UTC), or None when ``lookback_hours`` isn't a number.
    """
    try:
        hours = float(lookback_hours)  # type: ignore[arg-type]  # None is refused by the except
    except (TypeError, ValueError):
        return None
    created = parse_utc(job.created_at) or datetime.now(UTC)
    return created - timedelta(hours=hours)
