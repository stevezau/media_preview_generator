"""Settings > Backups: the backups each save keeps of a config file, and putting one or a full backup back."""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from ..jobs import group_settings
from ..utils import app_backups, atomic_write_bytes, backup_max_age_days, backup_retention
from . import auth
from .config_backup import FULL_BACKUP_JSON_FILES, MARKERS_DB, NEWER_VERSION_MESSAGE
from .state_files import read_state_file

# Each save through ``atomic_json_save_with_backup`` keeps a timestamped backup
# (``<file>.YYYYMMDD-HHMMSS.bak``) next to the live file, pruning the oldest.
# Job history (jobs.db) is not included.

BACKUP_FILES = ("settings.json", "schedules.json", "webhook_history.json", "setup_state.json")

_UNREADABLE_BACKUP = (
    "This backup can't be read: it may have been cut short when it was saved. Nothing was changed. Restore another one."
)


def read_backup(name: str, path: str) -> tuple[bool, Any]:
    """Read a backup of ``name`` as the file's owner would read it.

    Args:
        name: The managed file it backs up.
        path: The backup file.

    Returns:
        ``(True, contents)``, or ``(False, None)`` when it can't be read or doesn't have the file's shape
        (``web.state_files``).
    """
    try:
        return True, read_state_file(name, path)
    except (OSError, ValueError):
        return False, None


def list_backups_for(live_path: str) -> list[dict]:
    """Return all backup snapshots for a single live file (``app_backups``), newest first.

    Recognises both the new ``filepath.{YYYYMMDD-HHMMSS}.bak`` form and the
    legacy single ``filepath.bak`` left over from older app versions.
    """
    legacy_path = live_path + ".bak"
    return [
        {
            "filename": os.path.basename(path),
            "path": path,
            # e.g. "20260429-211544"; the legacy backup names no time.
            "timestamp": None if path == legacy_path else path[len(live_path) + 1 : -len(".bak")],
            "mtime": mtime,
            "legacy": path == legacy_path,
        }
        for path, mtime in app_backups(live_path)
    ]


def backup_inventory() -> list[dict]:
    """Inspect the config directory and report all backups per managed file."""
    from .settings_manager import get_settings_manager

    cfg_dir = str(get_settings_manager().config_dir)
    rows = []
    for name in BACKUP_FILES:
        live = os.path.join(cfg_dir, name)
        live_mtime = os.path.getmtime(live) if os.path.exists(live) else None
        backups = list_backups_for(live)
        for backup in backups:
            backup["readable"] = read_backup(name, backup["path"])[0]
        # If any backup is newer than the live file the user has likely been
        # clobbered (e.g. by an old container truncating settings.json) — UI
        # surfaces this as a "restore me" highlight. Never for one that can't be restored.
        readable = [b for b in backups if b["readable"]]
        newest_bak_mtime = readable[0]["mtime"] if readable else None
        bak_newer = live_mtime is not None and newest_bak_mtime is not None and newest_bak_mtime > live_mtime
        rows.append(
            {
                "name": name,
                "live_path": live,
                "live_mtime": live_mtime,
                "backups": backups,
                "has_bak": bool(backups),
                "bak_newer": bak_newer,
            }
        )
    return rows


def _live_plex_server_id(live_servers: Any, restored_plex_url: Any) -> str | None:
    """The id of the live file's one Plex server, when the restored file's legacy Plex address is that server's.

    A 3.x settings.json has no server list: its upgrade builds the Plex server with a new random id, and what the app
    records from then on (job and webhook history, markers, the server's webhook address) names that id.

    Args:
        live_servers: ``media_servers`` before the restore.
        restored_plex_url: The restored file's ``plex_url``.
    """
    plex = (
        [s for s in live_servers if isinstance(s, dict) and s.get("type") == "plex"]
        if isinstance(live_servers, list)
        else []
    )
    if len(plex) != 1 or not isinstance(restored_plex_url, str):
        return None
    # A trailing slash doesn't name another server.
    address = restored_plex_url.strip().rstrip("/")
    if not address or str(plex[0].get("url") or "").strip().rstrip("/") != address:
        return None
    return str(plex[0].get("id") or "") or None


def _bring_restored_settings_up_to_date(
    settings: Any, live_revisions: tuple[int, int], *, setup_finished: bool, live_servers: Any
) -> None:
    """Run the start-up migrations on a restored settings.json from before this build's schema, and move its worker
    groups and nodes revisions past the live ones.

    A backup taken before an upgrade holds settings this build no longer reads as they are (a Plex helper's address
    on its server instead of on a node). Run on them until the next restart, any save would store them half-moved
    and lose what the migration would have moved.

    The running worker pool ignores groups older than the last revision it applied, so an older backup's groups (and
    every Workers save after it, until one passed the old number) would wait for a restart. And an editor still open
    on the old groups or nodes must get "changed elsewhere", not save over the restored ones at a matching number.

    A finished setup stays finished: until it is, the setup pages and the settings they save answer without signing
    in, and a backup from before it (every install's first one holds nothing else) would start it again. And a
    restored 3.x file's Plex server keeps the id the live one has (``_live_plex_server_id``).

    Args:
        settings: The settings manager, holding the restored file.
        live_revisions: ``worker_groups_revision`` and ``nodes_revision`` before the restore.
        setup_finished: Whether setup was finished before the restore.
        live_servers: ``media_servers`` before the restore.

    Raises:
        ValueError: The restored file couldn't be read; nothing is saved over it.
    """
    from ..upgrade import CURRENT_SCHEMA_VERSION, run_migrations, stored_schema_version

    if settings.load_failed:
        # Migrated and saved, the nothing a failed read leaves would replace the file with a new install.
        raise ValueError("the restored file can't be read")
    try:
        if stored_schema_version(settings) < CURRENT_SCHEMA_VERSION:
            run_migrations(settings, plex_server_id=_live_plex_server_id(live_servers, settings.get("plex_url")))
    finally:
        # Even when a migration failed: the restored file is in place either way, and the pool must follow it.
        live_groups, live_nodes = live_revisions
        updates = {
            "worker_groups_revision": max(settings.worker_groups_revision, live_groups) + 1,
            "nodes_revision": max(settings.nodes_revision, live_nodes) + 1,
        }
        if setup_finished:
            updates["setup_complete"] = True
        settings.apply_changes(updates=updates)


def _settings_replaced(settings: Any) -> str | None:
    """Make everything that read the old settings.json read the restored one: the config cache, the node registry,
    the cached Intro & Credits checks and the running worker pool.

    Args:
        settings: The settings manager, holding the restored file.

    Returns:
        A warning when the worker pool couldn't be refreshed, else None.
    """
    from ..config import clear_config_cache
    from ..markers.inspect import clear_capability_cache
    from ..nodes.registry import get_registry

    clear_config_cache()
    get_registry().settings_replaced()
    # A server's cached check names only its Plex database node: the restored file can give that node another address.
    clear_capability_cache()
    return group_settings.reconcile_group_settings(settings)


def _restored_pause_applied(settings: Any, paused_before: bool) -> None:
    """Apply the restored settings.json's quiet hours and built-in jobs as a start-up does, then do what Pause or Resume
    does when the restore pauses processing, or stops pausing it.

    Quiet hours pause and resume processing from a once-a-minute recheck that only a start-up or a quiet-hours save
    registers: without one, restored quiet hours wouldn't pause processing, and a restored quiet-hours pause wouldn't
    end. The pause is read from the settings, so the restore alone changes it, but nothing else: the jobs the old
    pause held would stay pending until the next Resume, and the dashboard would go on showing the old state.

    Args:
        settings: The settings manager, holding the restored file.
        paused_before: Whether processing was paused before the restore.
    """
    from ..jobs.start import start_pending_jobs
    from .jobs import get_job_manager
    from .scheduler import get_schedule_manager

    try:
        # Without draining: the pending jobs are started below, once, whichever owner's pause changed.
        get_schedule_manager().apply_quiet_hours(settings.get("quiet_hours") or {}, drain=False)
    except Exception:
        logger.exception("Could not apply the restored Pause schedule; they apply from the next restart")
    try:
        get_schedule_manager().apply_builtin_jobs()
    except Exception:
        logger.exception("Could not apply the restored built-in jobs; they apply from the next restart")
    paused = settings.processing_paused
    if paused == paused_before:
        return
    logger.info("Processing {} by the restored settings", "paused" if paused else "resumed")
    get_job_manager().emit_processing_paused_changed(paused)
    if not paused:
        start_pending_jobs()


def restore_refusal(name: str, path: str, settings: Any) -> str:
    """Why a backup can't be put back by this build ("" when it can).

    A backup that can't be read is refused (``read_backup``). A settings.json a newer build wrote holds fields
    this one doesn't know: its next save would drop them, and the next start would refuse the file
    (``SchemaDowngradeError``). The setup wizard's progress is only kept while setup isn't finished: put back after
    that, it starts setup again, and setup's pages answer without signing in.

    Args:
        name: The managed file it backs up.
        path: The backup file.
        settings: The settings manager.
    """
    from ..upgrade import CURRENT_SCHEMA_VERSION, stored_schema_version

    readable, data = read_backup(name, path)
    if not readable:
        return _UNREADABLE_BACKUP
    if name == "settings.json" and stored_schema_version(data) > CURRENT_SCHEMA_VERSION:
        return NEWER_VERSION_MESSAGE
    if name == "setup_state.json" and settings.is_setup_complete():
        return "Setup is already finished, and this backup would start it again. Nothing was changed."
    return ""


def _snapshot_before_restore(live: str) -> None:
    """Save the live file as a fresh timestamped backup, so a restore can be undone by restoring that one in turn.

    Best-effort: a failed snapshot never blocks the restore.

    Args:
        live: The live file about to be replaced.
    """
    if not os.path.exists(live):
        return
    try:
        from ..utils import backup_file, prune_old_backups

        backup_file(live)
        prune_old_backups(live, backup_retention(), backup_max_age_days())
    except OSError as exc:
        logger.debug("Pre-restore snapshot of {} failed: {}", live, exc)


def put_back(name: str, src_path: str, live: str, settings: Any) -> tuple[bool, str | None, str | None]:
    """Copy ``src_path`` over the live file ``live``, after saving the live one as a backup, and make everything that
    read the old file read the new one.

    Each file's owner keeps it in memory, so it must re-read the restored file (under its lock where it has one);
    otherwise the next save would write the old in-memory content back over the restore.

    Args:
        name: The managed file: one of ``BACKUP_FILES`` or ``auth.json``.
        src_path: The file to put back. It is copied, not moved.
        live: The live file to replace.
        settings: The settings manager.

    Returns:
        ``(replaced, failure, warning)``: whether the live file now holds the backup, what went wrong (None when
        nothing did; a file can be replaced and still fail to reload), and a warning to show beside a success.
    """
    from contextlib import nullcontext

    from .scheduler import get_schedule_manager
    from .webhook_history import load_history_from_disk

    # settings.json too: its pre-v4 upgrade creates a schedule, under this same order.
    schedules = get_schedule_manager() if name in ("schedules.json", "settings.json") else None
    replaced = False
    paused_before = False
    failure = None
    try:
        # The schedules lock first: a schedule save takes it, then the settings lock.
        with schedules.locked() if schedules is not None else nullcontext(), settings.locked():
            live_revisions = (settings.worker_groups_revision, settings.nodes_revision)
            setup_finished = settings.is_setup_complete()
            paused_before = settings.processing_paused
            live_servers = settings.get("media_servers")
            # Read before the snapshot: trimming the backups to the number kept (or by age) can delete this one.
            restored = Path(src_path).read_bytes()
            _snapshot_before_restore(live)
            if name == "schedules.json":
                assert schedules is not None
                schedules.restore(json.loads(restored))
            else:
                # The temp file it writes through is readable by this app's user alone, and so is the restored file.
                atomic_write_bytes(live, restored)
            replaced = True
            if name == "settings.json":
                settings.reload()
                _bring_restored_settings_up_to_date(
                    settings, live_revisions, setup_finished=setup_finished, live_servers=live_servers
                )
            elif name == "setup_state.json":
                settings.reload_setup_state()
            elif name == "webhook_history.json":
                load_history_from_disk()
    except Exception as exc:
        if not replaced:
            failure = str(exc)
            logger.warning("Couldn't restore {} from {}: {}", live, src_path, exc)
        else:
            failure = f"Restored, but couldn't update it to this version: {exc}. Check the Logs page."
            logger.exception("Restored {} from {}, but updating it to this version failed", live, src_path)
    # Whenever the file was replaced, even with its update failed: what read the old file must read this one.
    warning = _settings_replaced(settings) if replaced and name == "settings.json" else None
    if replaced and name == "settings.json" and not settings.load_failed:
        # Outside the locks: a resume starts the waiting jobs.
        _restored_pause_applied(settings, paused_before)
    return replaced, failure, warning


def staged_refusal(staged: dict[str, str], settings: Any) -> str:
    """Why the files of a full backup can't be put back by this build ("" when all of them can).

    Args:
        staged: Each file in the backup mapped to its staged path (``extract_full_backup``).
        settings: The settings manager.
    """
    for name in FULL_BACKUP_JSON_FILES:
        if name not in staged:
            continue
        refusal = restore_refusal(name, staged[name], settings)
        if refusal:
            return refusal
    return ""


@dataclass
class FullRestore:
    """What restoring a full backup did.

    Attributes:
        restored: The config files that were replaced.
        warnings: What to show beside a success.
        markers_pending: Whether the Intro & Credits database waits for the next start.
        error: What failed and what had been replaced by then, else "".
    """

    restored: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    markers_pending: bool = False
    error: str = ""


def pending_markers_restore(config_dir: str) -> str:
    """Where a restored markers database waits for the next start, which puts it in place (``store_schema``)."""
    from ..markers.store import markers_db_file
    from ..markers.store_schema import RESTORE_PENDING_SUFFIX

    return markers_db_file(config_dir) + RESTORE_PENDING_SUFFIX


def restore_staged(staged: dict[str, str], config_dir: str, settings: Any) -> FullRestore:
    """Put the checked files of a full backup in place, stopping at the first that fails.

    Args:
        staged: Each file in the backup mapped to its staged path, none of them refused (``staged_refusal``).
        config_dir: The config folder.
        settings: The settings manager.
    """
    outcome = FullRestore()
    # In list order, which config_backup chooses. A file added to the list also needs its reload in put_back.
    for name in FULL_BACKUP_JSON_FILES:
        if name not in staged:
            continue
        live = auth.AUTH_FILE if name == "auth.json" else os.path.join(config_dir, name)
        replaced, failure, warning = put_back(name, staged[name], live, settings)
        if replaced:
            outcome.restored.append(name)
        if warning:
            outcome.warnings.append(warning)
        if failure:
            outcome.error = _partial_failure(name, failure, outcome.restored)
            return outcome

    if MARKERS_DB in staged:
        try:
            os.replace(staged[MARKERS_DB], pending_markers_restore(config_dir))
        except OSError as exc:
            outcome.error = _partial_failure(MARKERS_DB, str(exc), outcome.restored)
            return outcome
        outcome.markers_pending = True

    logger.info(
        "Restored from a full backup: {}",
        ", ".join([*outcome.restored, *([MARKERS_DB] if outcome.markers_pending else [])]),
    )
    return outcome


def _partial_failure(name: str, reason: str, restored: list[str]) -> str:
    message = f"Couldn't restore {name}: {reason.rstrip('.')}."
    if not restored:
        return f"{message} Nothing was changed."
    return f"{message} Restored: {', '.join(restored)}. Each replaced file has a backup in the list below."
