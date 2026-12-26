"""Creating a library scan job from what was asked for."""

from collections.abc import Callable

from loguru import logger

from ..config import split_library_selectors
from ..results_versions.registry import redo_scope
from ..scan_filters import FILTER_CONFIG_KEYS
from ..web.job_models import Job
from ..web.job_scope import resolve_job_server, set_library_scope
from ..web.job_start import failed_unless_started
from ..web.jobs import get_job_manager
from ..web.scheduler import fold_regenerate_alias
from ..web.settings_manager import get_settings_manager


class ScanJobRefused(ValueError):
    """The request can't become a job; the message goes back to the caller."""


def text_list(data: dict, field: str) -> list[str]:
    """A field that holds a list of text values, empty when it isn't sent.

    Raises:
        ScanJobRefused: It holds anything else.
    """
    values = data.get(field)
    if values is None:
        return []
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ScanJobRefused(f"{field} must be a list of text values")
    return values


def _refuse_unknown_library_names(scope: dict, server_id: str | None) -> None:
    """Refuse a library name no saved server has; the job would fail on it once started.

    Args:
        scope: The new job's config, whose library ids win over its names.
        server_id: The server the job is pinned to, if any.

    Raises:
        ScanJobRefused: A name no saved server has.
    """
    from ..web.routes.job_runner import LibrarySelectionError, resolve_library_names

    ids, _ = split_library_selectors(scope.get("selected_library_ids"))
    if ids:
        return
    ids, titles = split_library_selectors(scope.get("selected_libraries"))
    servers = get_settings_manager().get("media_servers") or []
    if titles and servers:
        try:
            resolve_library_names(ids, titles, servers, server_id)
        except LibrarySelectionError as e:
            raise ScanJobRefused(str(e)) from e


def create_scan_job(
    priority: int,
    raw_config: dict,
    library_names: list[str],
    server: tuple[str | None, str | None, str | None],
    library_ids: list[str],
    library_name: str,
    picks: list[dict[str, str]] | None = None,
    *,
    start: Callable[[str, dict], None],
) -> Job:
    """Create and start one library-scan job.

    Args:
        priority: The job's priority.
        raw_config: The job settings asked for; keys a job can't set are dropped.
        library_names: Libraries asked for by name.
        server: ``(id, name, type)`` of the configured server the request names, or three Nones when it names none.
        library_ids: Libraries asked for by id.
        library_name: The job's title.
        picks: Exact ``{server_id, library_id}`` pairs on several servers: an unpinned job that scans each server's
            own libraries.
        start: Starts the saved job with its config overrides.

    Raises:
        ScanJobRefused: The libraries asked for can't be used.
    """
    server_id, server_name, server_type = server if server[0] else resolve_job_server(None, library_ids)

    # Job.library_id is a display field — keep it for the single-library case
    # so the existing UI shows the ID, otherwise leave it None and let
    # library_name carry the human label (e.g. "3 Libraries").
    display_library_id = library_ids[0] if len(library_ids) == 1 else None

    # Allow-list of config keys the API accepts as job overrides. Anything
    # else (notably credentials like ``plex_token`` / ``plex_url`` /
    # ``plex_config_folder``, or ``ffmpeg_path``) is dropped before the job
    # is saved: revival, resume and Reprocess replay the saved config as
    # overrides, so a key saved here would reach the worker's Config later.
    _ALLOWED_OVERRIDES = {
        *FILTER_CONFIG_KEYS,
        "force_generate",
        "regenerate_thumbnails",
        "redo_older",
        "sort_by",
        "selected_libraries",
        "selected_library_ids",
    }
    config_overrides = {k: v for k, v in raw_config.items() if k in _ALLOWED_OVERRIDES}
    fold_regenerate_alias(config_overrides)
    if "redo_older" in config_overrides:
        config_overrides["redo_older"] = redo_scope(config_overrides["redo_older"])
    dropped = sorted(str(k) for k in raw_config if k not in _ALLOWED_OVERRIDES)
    if dropped:
        logger.warning("New job: ignored config key(s) a job can't set: {!r}", dropped)
    for key in ("selected_libraries", "selected_library_ids"):
        text_list(config_overrides, key)
    set_library_scope(config_overrides, picks=picks, library_ids=library_ids, library_names=library_names)
    if server_id:
        # Pin the dispatcher to this server only — handled in job_runner.
        config_overrides["server_id"] = server_id

    if not picks:
        _refuse_unknown_library_names(config_overrides, server_id)

    job_manager = get_job_manager()
    job = job_manager.create_job(
        library_id=display_library_id,
        library_name=library_name,
        config=dict(config_overrides),
        priority=priority,
        server_id=server_id,
        server_name=server_name,
        server_type=server_type,
    )

    with failed_unless_started(job.id):
        start(job.id, config_overrides)
    return job
