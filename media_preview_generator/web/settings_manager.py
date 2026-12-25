"""Settings manager for persistent configuration.

Manages user-configurable settings stored in /config/settings.json.
Settings are the single source of truth for all application-level
configuration.  Migration/upgrade logic lives in ``upgrade.py``.
"""

import copy
import json
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypedDict

from loguru import logger

from ..config.worker_split import split_workers
from ..utils import atomic_write_bytes, get_config_dir
from .state_files import check_shape, newest_readable_backup, read_state_file

# Present (True) only while processing is paused because a settings save left no workers.
AUTO_PAUSED_KEY = "processing_auto_paused"

# Who can pause all processing (``processing_pause_reasons``), by the name the app shows for it.
_PAUSE_NAMES = {"manual": "Pause all", "quiet_hours": "Pause schedule"}


class WorkerGroupsConflict(ValueError):
    """A group editor attempted to overwrite a newer saved configuration."""


class NodesConflict(ValueError):
    """A node editor attempted to overwrite a newer saved node list."""


def _distribute_gpu_threads_into_dict(settings: dict[str, Any], value: int) -> None:
    """Distribute a total GPU worker count across enabled GPUs in ``gpu_config``.

    Mutates ``settings`` in place. Does nothing when ``gpu_config`` is missing, isn't a list, or has no enabled GPU.

    Args:
        settings: Settings dict containing ``gpu_config``.
        value: Total workers to assign across enabled GPUs.

    """
    raw = settings.get("gpu_config")
    if not isinstance(raw, list):
        return
    config = [e for e in raw if isinstance(e, dict)]
    enabled = [e for e in config if e.get("enabled", True)]
    if not enabled:
        return
    for entry, share in zip(enabled, split_workers(value, len(enabled)), strict=True):
        entry["workers"] = share
    settings["gpu_config"] = config


def _clear_config_cache() -> None:
    from ..config import clear_config_cache

    clear_config_cache()


# Real notification ids number a handful (plus one per GPU); this only bounds growth.
MAX_DISMISSED_NOTIFICATIONS = 200


class SettingsManager:
    """Manages persistent settings stored in a JSON file."""

    def __init__(self, config_dir: str | None = None):
        """Initialize settings manager with config directory."""
        if config_dir is None:
            config_dir = get_config_dir()
        self.config_dir = Path(config_dir)
        self.settings_file = self.config_dir / "settings.json"
        self.client_id_file = self.config_dir / "client_id"
        self.setup_state_file = self.config_dir / "setup_state.json"
        self._settings: dict[str, Any] = {}
        self._setup_state: dict[str, Any] = {}
        self._client_id: str | None = None
        self._lock = threading.RLock()
        # Set when settings.json exists but could not be read; setup then counts as complete so auth stays closed.
        self._load_failed = False
        self._refused_write_logged = False
        self._load()
        self._load_setup_state()

    def _load(self) -> None:
        """Load settings from file."""
        self._load_failed = False
        self._refused_write_logged = False
        if self.settings_file.exists():
            try:
                self._settings = read_state_file(self.settings_file.name, self.settings_file)
                logger.debug("Loaded settings from {}", self.settings_file)
            except Exception as e:
                backup = newest_readable_backup(self.settings_file)
                backup_hint = (
                    f" A backup is at {backup} (mv it to {self.settings_file} and restart to recover)."
                    if backup
                    else ""
                )
                logger.error(
                    "Couldn't read the settings file at {} ({}: {}).{}"
                    " Falling back to defaults: your previously-saved configuration will not be loaded. "
                    "The file may be corrupted or have wrong permissions; check it is valid JSON and readable "
                    "by this process. Back up the file before any manual edits.",
                    self.settings_file,
                    type(e).__name__,
                    e,
                    backup_hint,
                )
                self._settings = {}
                self._load_failed = True
        else:
            self._settings = {}
        self._migrate_global_plex_webhook_to_per_server()
        self._repair_hand_written_nodes()
        # After the node repair, which saves: a group left out here must not be written by that save.
        self._repair_hand_written_worker_groups()

    def _repair_hand_written_nodes(self) -> None:
        """Repair node records written into settings.json by hand that would otherwise misbehave.

        A record without an ``id``, or with one an earlier record has (a block copied by hand), gets an id of its own:
        without one the record is never checked or listed on the Nodes page, and every save of the node list is
        refused. A copy's recorded node id is dropped too: it was learnt at the record it was copied from, and is
        recorded again when the node answers.

        An on/off switch that isn't ``true`` or ``false`` (``"false"`` typed in quotes) is turned off: read as it
        was, any text counted as on, so a node meant to be off was checked and sent work.

        An address that isn't text (a number, ``null``, or none at all) is cleared to ``""``, a node with no address:
        read as it was, asking the node anything (its log, a Test access) failed with an error page. A key that isn't
        text is cleared the same way, to be entered again.

        Folder mappings that aren't a list are cleared to none, to be entered again: read as they were, the Nodes page
        showed text as one mapping per character, and no save of the node was accepted.

        The repairs are saved at once, so an id stays the same across restarts (worker group members and Plex servers
        point at it), but only into a file of this app version's schema. An older file is saved by its upgrade, after
        the pre-upgrade copy of the file as the old version wrote it; a newer one is refused and stays as it is
        (``upgrade.run_migrations``).
        """
        raw = self._settings.get("nodes")
        if not isinstance(raw, list):
            return
        from ..nodes.settings import new_node_id

        named: list[str] = []
        switched_off: list[str] = []
        unaddressed: list[str] = []
        unkeyed: list[str] = []
        unmapped: list[str] = []
        seen: set[str] = set()
        for node in raw:
            if not isinstance(node, dict):
                continue
            node_id = str(node.get("id") or "")
            if node_id in seen:
                node["node_uid"] = None
            if not node_id or node_id in seen:
                node["id"] = new_node_id()
                named.append(str(node.get("name") or node["id"]))
            seen.add(str(node["id"]))
            if "enabled" in node and type(node["enabled"]) is not bool:
                node["enabled"] = False
                switched_off.append(str(node.get("name") or node["id"]))
            if not isinstance(node.get("url"), str):
                node["url"] = ""
                unaddressed.append(str(node.get("name") or node["id"]))
            if not isinstance(node.get("key"), str):
                node["key"] = ""
                unkeyed.append(str(node.get("name") or node["id"]))
            if node.get("path_mappings") is not None and not isinstance(node["path_mappings"], list):
                node["path_mappings"] = []
                unmapped.append(str(node.get("name") or node["id"]))
        if not (named or switched_off or unaddressed or unkeyed or unmapped):
            return
        self._settings["nodes_revision"] = self.nodes_revision + 1
        if named:
            logger.info(
                "Gave {} node(s) in settings.json a new ID because they had none or shared one: {}",
                len(named),
                ", ".join(named),
            )
        if switched_off:
            logger.warning(
                "The on/off switch of {} in settings.json isn't true or false, so it is turned off. To use it, turn it "
                "back on from the Nodes page.",
                ", ".join(switched_off),
            )
        if unaddressed:
            logger.warning(
                "The address of {} in settings.json isn't text, so it is cleared. Enter it again on the Nodes page.",
                ", ".join(unaddressed),
            )
        if unkeyed:
            logger.warning(
                "The key of {} in settings.json isn't text, so it is cleared. Enter it again on the Nodes page.",
                ", ".join(unkeyed),
            )
        if unmapped:
            logger.warning(
                "The folder mappings of {} in settings.json aren't a list, so they are cleared. Enter them again on the "
                "Nodes page.",
                ", ".join(unmapped),
            )
        from ..upgrade import _CURRENT_SCHEMA_VERSION

        if self._settings.get("_schema_version") != _CURRENT_SCHEMA_VERSION:
            return
        try:
            self._save()
        except Exception:
            logger.warning("These node fixes hold until the app restarts; the next settings save stores them.")

    def _repair_hand_written_worker_groups(self) -> None:
        """Switch off worker groups written into settings.json by hand that this app can't use.

        Each one moves to ``worker_groups_switched_off`` as it was written, with what is wrong; the bell shows a card
        about it (``notifications``). An upgrade runs on the groups that are left.

        Every read of the groups validates the whole list, so one bad field made Settings and every job fail, with no
        page left to repair it on. Groups are added one at a time and each one the list still validates with is kept.
        A value that isn't a list is replaced by the groups the old worker counts give, as when there is no key.

        Only memory changes; the next save stores it. A newer version's file is therefore not rewritten before
        ``upgrade.run_migrations`` refuses it.
        """
        if "worker_groups" not in self._settings:
            return
        from ..worker_groups import groups_from_legacy, validate_worker_groups

        saved = self._settings["worker_groups"]
        earlier = self._settings.get("worker_groups_switched_off")
        switched_off: list[Any] = list(earlier) if isinstance(earlier, list) else []

        def _switch_off(group: Any, reason: str) -> None:
            if not any(isinstance(record, dict) and record.get("group") == group for record in switched_off):
                switched_off.append({"group": group, "reason": reason})
            self._settings["worker_groups_switched_off"] = switched_off

        if not isinstance(saved, list):
            logger.warning(
                "The worker groups in settings.json aren't a list, so the old worker counts are used. Check them under "
                "Settings → Workers."
            )
            _switch_off(saved, "Worker groups must be a list")
            self._settings["worker_groups"] = groups_from_legacy(copy.deepcopy(self._settings))
            return
        usable: list[Any] = []
        for group in saved:
            try:
                validate_worker_groups([*usable, group])
            except ValueError as exc:
                name = (group.get("name") or group.get("id")) if isinstance(group, dict) else group
                logger.warning(
                    "Switched off the worker group {!r} in settings.json: {}. Add it again under Settings → Workers.",
                    name,
                    exc,
                )
                _switch_off(group, str(exc))
            else:
                usable.append(group)
        self._settings["worker_groups"] = usable

    def _migrate_global_plex_webhook_to_per_server(self) -> None:
        """One-shot migration: move legacy global Plex webhook keys onto the Plex server entry.

        Pre-multi-server installs stored ``plex_webhook_public_url`` /
        ``plex_webhook_enabled`` at the top level. With multi-server they need
        to live on each Plex server's ``output`` so the registration can use
        the right per-server token. A file that still has the old keys holds at
        most one Plex server, so the move is a straight copy.

        A file from before the v7 upgrade has no server list yet: the keys stay for that step, which moves them onto
        the Plex server it makes. The move is made in memory only, so the upgrade's pre-upgrade copy of settings.json
        is the file as the old build wrote it; the next save stores it.
        """
        saved_url = self._settings.get("plex_webhook_public_url")
        legacy_url = saved_url.strip() if isinstance(saved_url, str) else ""
        legacy_enabled = self._settings.get("plex_webhook_enabled")
        if not legacy_url and legacy_enabled is None:
            return  # nothing to migrate

        media_servers = self._settings.get("media_servers")
        if not isinstance(media_servers, list):
            return
        plex_entry = next(
            (s for s in media_servers if isinstance(s, dict) and s.get("type") == "plex"),
            None,
        )
        if plex_entry is not None:
            output = plex_entry.get("output")
            if not isinstance(output, dict):
                output = plex_entry["output"] = {}
            if legacy_url and not output.get("webhook_public_url"):
                output["webhook_public_url"] = legacy_url
            if legacy_enabled is not None and "webhook_enabled" not in output:
                output["webhook_enabled"] = bool(legacy_enabled)
            logger.info(
                "Migrated legacy global plex_webhook_* keys onto Plex server {!r}",
                plex_entry.get("name") or plex_entry.get("id"),
            )

        self._settings.pop("plex_webhook_public_url", None)
        self._settings.pop("plex_webhook_enabled", None)

    def _save(self) -> None:
        """Write settings.json, then drop the config built from the values before."""
        self._write_settings_file()
        _clear_config_cache()

    def _write_settings_file(self) -> None:
        """Save settings to file atomically, unless the file couldn't be read (see ``load_failed``)."""
        if self._load_failed:
            # The memory copy is empty defaults: writing it would replace the owner's real file and open setup.
            if not self._refused_write_logged:
                self._refused_write_logged = True
                logger.error(
                    "Not writing {}: it could not be read, so this app is leaving it untouched. Fix the file or "
                    "restore a backup (Settings → Backups), then restart; changes made meanwhile are not saved.",
                    self.settings_file,
                )
            return
        if self._file_already_holds_these_settings():
            return
        try:
            from ..utils import atomic_json_save_with_backup

            atomic_json_save_with_backup(str(self.settings_file), self._settings, permissions=0o600)
            logger.debug("Saved settings to {}", self.settings_file)
        except Exception:
            logger.exception(
                "Couldn't save settings to {}. The file keeps its previous contents. Check the config "
                "directory exists and is writable, and that the disk isn't full.",
                self.settings_file,
            )
            raise

    def _file_already_holds_these_settings(self) -> bool:
        """True when writing would only repeat the file, and push a real restore point out of the backups.

        Compared with the file, not with memory: the file may have been replaced since it was loaded.
        """
        try:
            on_disk = self.settings_file.read_bytes()
        except OSError:
            return False
        return on_disk == json.dumps(self._settings, indent=2).encode("utf-8")

    def _load_setup_state(self) -> None:
        """Load setup wizard state from file."""
        if self.setup_state_file.exists():
            try:
                self._setup_state = read_state_file(self.setup_state_file.name, self.setup_state_file)
                logger.debug("Loaded setup state from {}", self.setup_state_file)
            except Exception:
                logger.exception(
                    "Could not read setup-state file at {}. "
                    "The setup wizard will treat this as a fresh install: you may be asked "
                    "to re-complete first-run setup. Check the file is valid JSON and readable.",
                    self.setup_state_file,
                )
                self._setup_state = {}
        else:
            self._setup_state = {}

    def reload(self) -> None:
        """Re-read settings.json into memory (after the file was replaced on disk)."""
        with self._lock:
            self._load()

    @property
    def load_failed(self) -> bool:
        """Whether settings.json exists but couldn't be read at the last load (the settings in memory are empty)."""
        return self._load_failed

    def reload_setup_state(self) -> None:
        """Re-read setup_state.json into memory (after the file was replaced on disk)."""
        with self._lock:
            self._load_setup_state()

    def _save_setup_state(self) -> None:
        """Save setup wizard state to file atomically."""
        try:
            from ..utils import atomic_json_save_with_backup

            atomic_json_save_with_backup(str(self.setup_state_file), self._setup_state)
            logger.debug("Saved setup state to {}", self.setup_state_file)
        except Exception:
            logger.exception(
                "Could not save setup-state to {}. "
                "Wizard progress was NOT persisted; check the config directory is writable.",
                self.setup_state_file,
            )
            raise

    def get(self, key: str, default: Any = None) -> Any:
        """Get a setting value."""
        with self._lock:
            return self._settings.get(key, default)

    @contextmanager
    def _undone_unless_saved(self, save: Callable[[], None]) -> Iterator[None]:
        """Hold the lock while the block changes the settings or the setup state, then save them.

        When the change or the save fails, memory goes back to what it held before. Otherwise the app would run on a
        value the user was told wasn't saved, and the next save of anything else would write it.

        Args:
            save: What writes the changed state: ``self._write_settings_file`` or ``self._save_setup_state``.
        """
        with self._lock:
            settings, setup_state = copy.deepcopy(self._settings), copy.deepcopy(self._setup_state)
            try:
                yield
                save()
            except Exception:
                self._settings, self._setup_state = settings, setup_state
                raise

    @contextmanager
    def _changing_settings(self) -> Iterator[None]:
        """``_undone_unless_saved`` for settings.json.

        The config cache is cleared after it: a failure there comes after the write, so memory must not be put back.
        """
        with self._lock:
            with self._undone_unless_saved(self._write_settings_file):
                yield
            _clear_config_cache()

    def set(self, key: str, value: Any) -> None:
        """Set a setting value and save."""
        with self._changing_settings():
            self._settings[key] = value

    @contextmanager
    def locked(self) -> Iterator["SettingsManager"]:
        """Hold the settings lock across a read-modify-write, so a concurrent writer can't lose the change.

        The lock is re-entrant, so ``get``/``set`` inside the block still work.

        Yields:
            This settings manager.
        """
        with self._lock:
            yield self

    def get_all(self) -> dict[str, Any]:
        """Get all settings."""
        with self._lock:
            return self._settings.copy()

    def update(self, settings: dict[str, Any]) -> None:
        """Update multiple settings at once.

        ``gpu_threads`` is special-cased: its value is distributed across
        enabled GPUs in ``gpu_config`` rather than stored as a raw int.
        The caller's dict is not modified.
        """
        with self._changing_settings():
            self._settings.update({k: v for k, v in settings.items() if k != "gpu_threads"})
            if "gpu_threads" in settings:
                _distribute_gpu_threads_into_dict(self._settings, int(settings["gpu_threads"]))

    def apply_changes(
        self,
        updates: dict[str, Any] | None = None,
        deletes: list[str] | None = None,
    ) -> None:
        """Apply a batch of updates and deletions atomically.

        Unlike ``update()``, no special-casing is applied — values are
        written directly.  Intended for migrations and bulk operations.

        Args:
            updates: Key/value pairs to set.
            deletes: Keys to remove.

        """
        with self._changing_settings():
            self._settings.update(updates or {})
            for key in deletes or []:
                self._settings.pop(key, None)

    @property
    def worker_groups(self) -> list[dict[str, Any]]:
        """Return an independent current group policy, including intentional zero capacity."""
        from ..worker_groups import effective_worker_groups

        with self._lock:
            return effective_worker_groups(self._settings)

    @property
    def worker_groups_revision(self) -> int:
        """Revision used to protect staged edits from concurrent quick scaling.

        A value edited by hand into something other than a whole number (``null``, ``"3"``) counts as 0.
        """
        revision = self.get("worker_groups_revision", 0)
        return revision if type(revision) is int else 0

    def update_worker_groups(self, groups: list[dict], expected_revision: int | None = None) -> int:
        """Validate and persist one policy atomically before any runtime reconciliation.

        Args:
            groups: Complete desired group list.
            expected_revision: Revision loaded by a staged editor, or None for a locked quick change.

        Returns:
            The newly persisted revision.

        Raises:
            WorkerGroupsConflict: The staged configuration is out of date.
            ValueError: Group policy is invalid.
        """
        from ..worker_groups import validate_worker_groups

        # Validated under the lock: a node removed between the check and the save would leave a member on it.
        with self._lock:
            nodes = {
                str(node["id"]): str(node.get("name") or node["id"])
                for node in self.get("nodes") or []
                if isinstance(node, dict) and node.get("id")
            }
            clean = validate_worker_groups(groups, nodes=nodes, strict_job_types=True)
            revision = self.worker_groups_revision
            if expected_revision is not None and expected_revision != revision:
                raise WorkerGroupsConflict("Worker groups changed elsewhere. Reload them before applying your edits.")
            self.apply_changes(updates={"worker_groups": clean, "worker_groups_revision": revision + 1})
            return revision + 1

    @property
    def nodes(self) -> list[dict[str, Any]]:
        """An independent copy of the configured nodes (keys included; mask before sending anywhere)."""
        with self._lock:
            raw = self._settings.get("nodes")
            return copy.deepcopy([n for n in raw if isinstance(n, dict)]) if isinstance(raw, list) else []

    @property
    def nodes_revision(self) -> int:
        """Revision of the ``nodes`` list; the node registry re-reads it when this moves.

        A value edited by hand into something other than a whole number (``null``, ``"3"``) counts as 0.
        """
        revision = self.get("nodes_revision", 0)
        return revision if type(revision) is int else 0

    def update_nodes(self, nodes: list[dict], expected_revision: int | None = None) -> int:
        """Validate and persist the whole node list atomically.

        Args:
            nodes: Complete desired node list (stored records, keys unmasked).
            expected_revision: Revision the editor loaded, or None for a read-modify-write under :meth:`locked`.

        Returns:
            The newly persisted revision.

        Raises:
            NodesConflict: The list changed since the editor loaded it.
            ValueError: A record is invalid.
        """
        from ..nodes.settings import validate_nodes

        with self._lock:
            clean, err = validate_nodes(nodes, saved=self.nodes)
            if clean is None:
                raise ValueError(err)
            revision = self.nodes_revision
            if expected_revision is not None and expected_revision != revision:
                raise NodesConflict("Nodes changed elsewhere. Reload them before applying your edits.")
            self.apply_changes(updates={"nodes": clean, "nodes_revision": revision + 1})
            return revision + 1

    # =========================================================================
    # Convenience properties (settings.json is the sole source)
    #
    # Plex-flavoured fields (plex_url / plex_token / plex_verify_ssl /
    # plex_config_folder / selected_libraries) are derived from the first
    # enabled Plex entry in ``media_servers`` when present, falling back to
    # the legacy top-level keys for installs that haven't been migrated yet.
    # See ``config.derive_legacy_plex_view`` for the projection rules.
    # =========================================================================

    def _plex_view(self) -> dict:
        """The flat ``plex_*`` view of the first enabled Plex entry in ``media_servers``, built on each call."""
        # Local import to avoid a config↔settings_manager import cycle.
        from ..config import derive_legacy_plex_view

        return derive_legacy_plex_view(self.get("media_servers") or [])

    @property
    def plex_url(self) -> str | None:
        """Plex server URL."""
        return self._plex_view().get("plex_url") or self.get("plex_url")

    @property
    def plex_token(self) -> str | None:
        """Plex authentication token."""
        return self._plex_view().get("plex_token") or self.get("plex_token")

    @plex_token.setter
    def plex_token(self, value: str) -> None:
        self.set("plex_token", value)

    @property
    def plex_config_folder(self) -> str | None:
        """Plex configuration folder path."""
        return self._plex_view().get("plex_config_folder") or self.get("plex_config_folder") or "/plex"

    @property
    def plex_verify_ssl(self) -> bool:
        """Whether to verify Plex server TLS certificates."""
        view = self._plex_view()
        if "plex_verify_ssl" in view:
            return bool(view["plex_verify_ssl"])
        val = self.get("plex_verify_ssl")
        if val is not None:
            return bool(val)
        return True

    @property
    def media_path(self) -> str | None:
        """Local media root path."""
        return self.get("media_path")

    @property
    def thumbnail_interval(self) -> int:
        """Seconds between thumbnail captures, by the rule that labels and extracts previews."""
        from ..config import DEFAULT_FRAME_INTERVAL, _global_frame_interval

        interval = _global_frame_interval(self.get)
        return interval if interval > 0 else DEFAULT_FRAME_INTERVAL

    @property
    def gpu_config(self) -> list[dict[str, Any]]:
        """Per-GPU configuration list.

        Each entry has: device, name, type, enabled, workers, ffmpeg_threads.
        Always returns a list (never ``None``).
        """
        val = self.get("gpu_config")
        if not isinstance(val, list):
            return []
        return [e for e in val if isinstance(e, dict)]

    @property
    def gpu_threads(self) -> int:
        """Peak configured GPU slots, independent of which groups are open now."""
        from ..worker_groups import configured_group_totals

        return configured_group_totals(self.worker_groups)[0]

    @property
    def cpu_threads(self) -> int:
        """Peak configured CPU slots, independent of which groups are open now."""
        from ..worker_groups import configured_group_totals

        return configured_group_totals(self.worker_groups)[1]

    @cpu_threads.setter
    def cpu_threads(self, value: int) -> None:
        self.set("cpu_threads", value)

    @property
    def thumbnail_quality(self) -> int:
        """Thumbnail quality (1-10, default 4)."""
        return int(self.get("thumbnail_quality") or 4)

    @property
    def tonemap_algorithm(self) -> str:
        """HDR-to-SDR tone mapping algorithm (default: hable)."""
        return str(self.get("tonemap_algorithm") or "hable").strip().lower()

    @property
    def selected_libraries(self) -> list[str]:
        """List of selected library IDs (Plex)."""
        view = self._plex_view()
        if view.get("selected_libraries"):
            return view["selected_libraries"]
        return self.get("selected_libraries", [])

    @property
    def processing_paused(self) -> bool:
        """Whether a manual or quiet-hours global hold pauses processing."""
        reasons = self.get("processing_pause_reasons")
        if isinstance(reasons, list):
            return bool(set(reasons) & _PAUSE_NAMES.keys())
        return bool(self.get("processing_paused", False))

    @processing_paused.setter
    def processing_paused(self, value: bool) -> None:
        self.set_processing_pause_reason("manual", bool(value))

    @property
    def processing_pause_reasons(self) -> list[str]:
        """Pause owners; resource availability is deliberately not a global pause."""
        reasons = self.get("processing_pause_reasons")
        if isinstance(reasons, list):
            return sorted(set(reasons) & _PAUSE_NAMES.keys())
        if self.get("processing_paused", False) and not self.processing_auto_paused:
            return ["manual"]
        return []

    def set_processing_pause_reason(self, reason: str, active: bool) -> bool:
        """Change only one owner's pause, returning whether effective pause changed.

        Writes nothing (no save, no backup) when the stored pause state already matches, since the quiet-hours
        recheck calls this every minute.
        """
        if reason not in _PAUSE_NAMES:
            raise ValueError("Unknown processing pause reason")
        with self._lock:
            previous = self.processing_paused
            reasons = set(self.processing_pause_reasons)
            if active:
                reasons.add(reason)
            else:
                reasons.discard(reason)
            new_reasons = sorted(reasons)
            if (
                self.get("processing_pause_reasons") == new_reasons
                and self.get("processing_paused") == bool(reasons)
                and AUTO_PAUSED_KEY not in self.get_all()
            ):
                return False
            self.apply_changes(
                updates={"processing_pause_reasons": new_reasons, "processing_paused": bool(reasons)},
                deletes=[AUTO_PAUSED_KEY],
            )
            changed = previous != bool(reasons)
            if changed or reasons:
                outcome = ("paused" if reasons else "resumed") if changed else "stays paused"
                cause = _PAUSE_NAMES[reason] if active else f"{_PAUSE_NAMES[reason]} ended"
                others = "".join(f"; {_PAUSE_NAMES[other]} is still on" for other in new_reasons if other != reason)
                logger.info("Processing {} ({}{})", outcome, cause, others)
            return changed

    @property
    def processing_auto_paused(self) -> bool:
        """True while the pause is the one a settings save made because no workers were configured."""
        return bool(self.get(AUTO_PAUSED_KEY, False))

    @property
    def dismissed_notifications(self) -> list[str]:
        """IDs of notifications the user has permanently dismissed.

        Keyed by stable notification ID (e.g. ``"vulkan_software_fallback"``)
        so the warning message can evolve between releases without
        un-suppressing the dismissal.  Session-only dismissals live in
        memory in the notifications module and are not persisted here.
        """
        val = self.get("dismissed_notifications", [])
        if not isinstance(val, list):
            return []
        return [str(entry) for entry in val if isinstance(entry, str)]

    def dismiss_notification_permanent(self, notification_id: str) -> None:
        """Append a notification ID to the persistent dismissal list.

        Idempotent: calling twice with the same ID is a no-op. The list is capped at
        ``MAX_DISMISSED_NOTIFICATIONS``; the oldest entries are dropped first.
        """
        with self._lock:
            current = list(self.dismissed_notifications)
            if notification_id not in current:
                current = current[-(MAX_DISMISSED_NOTIFICATIONS - 1) :]
                current.append(notification_id)
                self.set("dismissed_notifications", current)

    def reset_dismissed_notifications(self) -> None:
        """Clear all persistently-dismissed notifications."""
        with self._lock:
            if self._settings.get("dismissed_notifications"):
                self.set("dismissed_notifications", [])

    # =========================================================================
    # Configuration Status Methods
    # =========================================================================

    def is_configured(self, *, switched_off_too: bool = False) -> bool:
        """Check if the application is fully configured.

        Returns True when at least one media server is configured well
        enough to dispatch previews to:

        * Settings from before there was a server list: ``plex_url`` + ``plex_token`` set.
        * Otherwise: any enabled entry in ``media_servers``
          with a non-empty ``url`` and a vendor-appropriate auth shape:
          - Plex: ``auth.token``
          - Emby / Jellyfin: ``auth.api_key`` (api-key flow) OR
            ``auth.access_token`` (password / QuickConnect flow)

        Once ``media_servers`` exists the flat keys don't count: they can outlive a deleted server.

        Args:
            switched_off_too: Count servers that are switched off.
        """
        servers = self.get("media_servers")
        if servers is None:
            return bool(self.plex_url and self.plex_token)
        if not isinstance(servers, list):
            return False

        for entry in servers:
            if not isinstance(entry, dict):
                continue
            if entry.get("enabled") is False and not switched_off_too:
                continue
            url = (entry.get("url") or "").strip()
            if not url:
                continue
            stype = (entry.get("type") or "").lower()
            auth = entry.get("auth") or {}
            if stype == "plex" and (auth.get("token") or "").strip():
                return True
            if stype in ("emby", "jellyfin"):
                # Emby/Jellyfin support two auth flows — api-key (direct
                # paste) or password/QuickConnect (returns an access_token
                # + user_id at probe time). Either yields a usable
                # credential, so accept either.
                api_key = (auth.get("api_key") or "").strip()
                access_token = (auth.get("access_token") or "").strip()
                if api_key or access_token:
                    return True
        return False

    def is_plex_authenticated(self) -> bool:
        """Check if Plex authentication is configured."""
        return bool(self.plex_token)

    # =========================================================================
    # Client Identifier (for Plex OAuth)
    # =========================================================================

    def get_client_identifier(self) -> str:
        """Get or generate a unique client identifier.

        This ID is used for Plex OAuth and should be consistent
        across app restarts. Format: plex-preview-generator-<uuid>
        """
        with self._lock:
            if self._client_id:
                return self._client_id

            # Try to load from file
            if self.client_id_file.exists():
                try:
                    self._client_id = self.client_id_file.read_text().strip()
                    if self._client_id:
                        return self._client_id
                except Exception as e:
                    logger.warning(
                        "Could not read the saved client identifier from {} ({}: {}). "
                        "A new one will be generated: Plex will treat this as a fresh client "
                        "the next time you sign in.",
                        self.client_id_file,
                        type(e).__name__,
                        e,
                    )

            # Generate new ID
            self._client_id = f"plex-preview-generator-{uuid.uuid4()}"

            # Save to file
            try:
                self.config_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(str(self.client_id_file), self._client_id.encode("utf-8"))
                logger.info("Generated new client identifier: {}", self._client_id)
            except Exception as e:
                logger.warning(
                    "Could not save the new client identifier to {} ({}: {}). "
                    "It'll keep working for this session, but a new one will be generated on next start. "
                    "Check the config directory is writable (Docker: confirm volume mount permissions and PUID/PGID).",
                    self.client_id_file,
                    type(e).__name__,
                    e,
                )

            return self._client_id

    # =========================================================================
    # Setup Wizard State
    # =========================================================================

    def get_setup_state(self) -> dict[str, Any]:
        """Get the current setup wizard state."""
        with self._lock:
            return self._setup_state.copy()

    def set_setup_state(self, step: int, data: dict[str, Any]) -> None:
        """Save setup wizard progress.

        Args:
            step: Current step number (1-4)
            data: Step-specific data to save

        Raises:
            ValueError: ``step`` isn't a whole number, or ``data`` isn't an object. Kept, it would break every page
                until setup is finished.

        """
        state = {"step": step, "data": data}
        check_shape(self.setup_state_file.name, state)
        with self._undone_unless_saved(self._save_setup_state):
            self._setup_state = state

    def get_setup_step(self) -> int:
        """Get the current setup wizard step (1-4, or 0 if not started)."""
        with self._lock:
            return self._setup_state.get("step", 0)

    def clear_setup_state(self) -> None:
        """Clear setup wizard state (called when setup is complete)."""
        with self._lock:
            self._setup_state = {}
            if self.setup_state_file.exists():
                try:
                    self.setup_state_file.unlink()
                except Exception as e:
                    logger.warning(
                        "Could not delete the setup-state file at {} ({}: {}). "
                        "Setup is complete and the app will keep working: the leftover file is harmless and "
                        "will be ignored. If it bothers you, remove it manually from the config directory.",
                        self.setup_state_file,
                        type(e).__name__,
                        e,
                    )

    def complete_setup(self) -> None:
        """Mark setup as complete and clear setup state."""
        with self._lock:
            self.set("setup_complete", True)
            self.clear_setup_state()
            logger.info("Setup wizard completed")

    def is_setup_complete(self) -> bool:
        """Check if setup wizard has been completed.

        Returns True when:
        - The setup_complete flag was explicitly set (wizard finished, or saved at start-up), or
        - The wizard is not in progress and a server is set up (switched off or not), or the old ``plex_url`` +
          ``plex_token`` are stored.

        A partial wizard run (e.g. Step 2 saved plex_url/token but the user never finished) is not complete. False
        opens the app to anyone, so switching a server off must not be enough for it.
        """
        with self._lock:
            if self._load_failed:
                return True
            if self.get("setup_complete", False):
                return True
            if self._setup_state.get("step", 0) > 0:
                return False
            return self.is_configured(switched_off_too=True) or bool(self.get("plex_url") and self.get("plex_token"))


# Global instance
_settings_manager: SettingsManager | None = None
_settings_lock = threading.Lock()


def get_settings_manager(config_dir: str | None = None) -> SettingsManager:
    """Get the global settings manager instance.

    Thread-safe singleton. If config_dir is provided and different from
    current instance, creates a new instance with the new config_dir.
    """
    global _settings_manager
    with _settings_lock:
        if _settings_manager is None:
            _settings_manager = SettingsManager(config_dir)
        elif config_dir is not None and str(_settings_manager.config_dir) != config_dir:
            # Re-initialize with new config_dir
            _settings_manager = SettingsManager(config_dir)
    return _settings_manager


def reset_settings_manager() -> None:
    """Reset the global settings manager. Used for testing."""
    global _settings_manager
    with _settings_lock:
        _settings_manager = None


def peek_settings_manager() -> "SettingsManager | None":
    """Return the singleton without touching ``_settings_lock``.

    Returns ``None`` if the singleton hasn't been constructed yet. Callers
    invoked from inside ``SettingsManager.__init__`` (most importantly
    :func:`media_preview_generator.utils._backup_retention`, reached via
    ``_load`` → ``_repair_hand_written_nodes`` → ``_save``)
    cannot use :func:`get_settings_manager`: the outer caller holds the
    non-reentrant ``_settings_lock`` and re-acquiring would deadlock the
    app at start.

    Lock-free by design. CPython's GIL makes the pointer load atomic, so
    the caller observes either ``None`` or a fully-constructed instance —
    never a half-built one. Don't change this without re-reading the
    construction path in :func:`get_settings_manager`.
    """
    return _settings_manager


def saved_server(server_id: str) -> dict | None:
    """The saved ``media_servers`` entry with this id, or None."""
    servers = get_settings_manager().get("media_servers")
    if not isinstance(servers, list):
        return None
    return next((s for s in servers if isinstance(s, dict) and s.get("id") == server_id), None)


class ServerLabels(TypedDict, total=False):
    """The server columns of a job and of a webhook history entry."""

    server_id: str | None
    server_name: str | None
    server_type: str | None


def saved_server_labels(server_id: str | None) -> ServerLabels:
    """The server columns for a configured server id; empty when it names none."""
    entry = saved_server(server_id) if server_id else None
    if entry is None:
        return {}
    return {
        "server_id": entry.get("id"),
        "server_name": entry.get("name") or entry.get("id"),
        "server_type": (entry.get("type") or "").lower() or None,
    }
