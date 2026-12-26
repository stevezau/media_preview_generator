"""Settings migration and upgrade system.

Runs once on application startup to:

1. Seed settings.json from legacy environment variables (one-time).
2. Apply versioned schema migrations for settings structure changes.

After migration, settings.json is the single source of truth for all
application-level configuration.
"""

import copy
import filecmp
import glob
import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from loguru import logger

from . import utils
from .config import PREVIEW_WIDTH
from .config.limits import SETTING_INT_RANGES, VALID_LOG_LEVELS
from .config.paths import legacy_settings_to_path_mappings, path_mapping_counts_differ
from .config.validation import (
    VALID_TONEMAP_ALGORITHMS,
    get_setting,
    usable_gpu_config,
    validate_processing_thread_totals,
)
from .config.worker_split import split_workers
from .servers.legacy import legacy_plex_to_media_server
from .setting_values import UNREAD_OUTPUT_KEYS, WIZARD_SEED_KEYS, whole_number_setting
from .setting_values import int_setting as _int_setting
from .setting_values import list_setting as _list
from .setting_values import text_setting as _text

# -------------------------------------------------------------------------
# Schema version — bump when adding new migrations
# -------------------------------------------------------------------------
CURRENT_SCHEMA_VERSION = 28

#: A flag earlier dev builds of v16, v17, v18 and v20 wrote and nothing reads; v23 deletes it.
DECIDE_AGAIN_KEY = "_markers_decide_again"

#: The steps that couldn't finish, as {version number as text: attempts so far}. The version gate alone would forfeit
#: a step forever after one passing error (a locked jobstore, a read-only schedules.json), so the next start runs the
#: listed ones again.
_UNFINISHED_STEPS_KEY = "_unfinished_steps"

#: Where builds up to schema 26 counted v14's attempts; read so its pending retry isn't lost.
_V14_RETRY_KEY = "_v14_retry_attempts"

#: Give up after this many attempts. Each one rewrites settings.json and rotates a timestamped backup, so a file that
#: stays unreadable in a restart loop would push the user's own backups out of ``config_backup_keep`` (10).
_MAX_STEP_ATTEMPTS = 3

#: Set while an upgrade's steps run: the version it started at, the copy taken first and the card notes so far.
#: The next start of an upgrade that was cut off goes on with that copy and those notes.
_UPGRADE_IN_PROGRESS_KEY = "_upgrade_in_progress"


class _StepUnfinished(Exception):
    """A step couldn't do its work; the next start runs it again (up to :data:`_MAX_STEP_ATTEMPTS` times).

    Args:
        notes: What the step has to say about it, as a finishing step returns.
    """

    def __init__(self, notes: list[str] | None = None):
        super().__init__("migration step unfinished")
        self.notes = notes or []


# -------------------------------------------------------------------------
# Settings readers for migration steps
#
# A step runs before the app is up, so a value edited by hand into the wrong
# type must never raise: the app would not start at all.
# -------------------------------------------------------------------------
def _dict(value: Any) -> dict:
    """``value`` when it is an object, else an empty one."""
    return value if isinstance(value, dict) else {}


def stored_schema_version(sm) -> int:
    """The schema version settings.json is at: a number, or numeric text; 1 when missing or anything else."""
    return _int_setting(sm.get("_schema_version", 1), 1)


# -------------------------------------------------------------------------
# User-facing summary of each migration.
#
# The per-note strings each ``_migrate_to_vN`` returns are written for the
# loguru INFO line (goes to /logs and prod telemetry) — they reference
# internal keys, schema versions, and the precise bug a migration patches.
# Those are deliberately developer-y so an oncaller can diff settings.json
# against a log line. The user never needs to read them.
#
# The dashboard's "Settings migrated" notification reads the strings here
# instead. Keep entries one short sentence, plain English, no "vN:" prefix,
# no key names a user wouldn't recognise from the UI. Missing entries mean
# "this migration ran but has nothing user-visible to call out" — the
# notification still tells them the schema bumped and points at the
# backup; that's enough on its own.
# -------------------------------------------------------------------------
_USER_FACING_NOTES: dict[int, str] = {
    7: ("You can now add Jellyfin or Emby next to Plex on the Servers page. Your Plex setup is unchanged."),
    11: (
        "The frame cache is now on by default. When several files need the same frame, it is "
        "reused instead of extracted again, which saves time on large libraries. Change it under "
        "Settings → Processing options."
    ),
    12: (
        "Your Plex server's internal id was renamed to match Emby and Jellyfin. Existing Plex webhooks "
        "keep working. To move the URL on plex.tv to the new form, open the Servers page, Edit your Plex "
        "server, and click Re-register on the Webhook & Scanner tab. This is optional."
    ),
    13: (
        "Your Thumbnail interval setting now applies to every server. Some servers kept an old copy "
        "of the interval, or had none, so their previews drifted out of sync with playback. Existing "
        "previews are regenerated the next time a job runs."
    ),
    14: (
        "Your Recently Added schedules now follow the Incoming job priority setting (High by default), "
        "so newly imported media is processed ahead of a running full-library scan. Schedules set to "
        "Normal were changed, because the old dialog saved Normal even when you hadn't chosen it. If you "
        "did want Normal, set it again on the Automation page. Schedules set to High or Low were not "
        "changed."
    ),
    20: (
        "Intro & Credits no longer has a Needs review list. When it can't confirm an intro or credits from "
        "your own file, it writes nothing, and you can still add or adjust one in the Inspector. Files that "
        "were waiting there are checked again by your next Intro & Credits job, reusing saved answers."
    ),
    21: "Your worker counts are now worker groups. Your hours and pauses are kept.",
    22: "Worker groups can now include several devices. Your existing groups are unchanged.",
    23: "The Max concurrent jobs setting is gone. A job now starts as soon as a worker that handles it is free.",
    24: (
        "Your Plex helper is now a Plex database node on the Nodes page, which holds its address and key. "
        "It works as before."
    ),
    26: (
        "Previews now work for videos in Plex Photo libraries. Your Photo libraries are switched off: switch on Previews "
        "under Servers → Edit → Libraries."
    ),
}


class SchemaDowngradeError(RuntimeError):
    """Raised when settings.json was written by a newer binary than this one.

    We refuse to start in that case because allowing the load would mean
    silently dropping unknown fields on the next save — exactly the failure
    mode that wiped a user's job history during a tag-drift incident on
    feat/multi-media-server.
    """


# -------------------------------------------------------------------------
# Env-var-to-settings migration map
# -------------------------------------------------------------------------
# Each entry: (env_var_name, settings_key, type)
_ENV_MIGRATION_MAP = [
    ("PLEX_URL", "plex_url", str),
    ("PLEX_TOKEN", "plex_token", str),
    ("PLEX_CONFIG_FOLDER", "plex_config_folder", str),
    ("PLEX_VERIFY_SSL", "plex_verify_ssl", bool),
    ("PLEX_TIMEOUT", "plex_timeout", int),
    # Both seed thumbnail_interval; the first one set wins, so the current name goes first.
    ("THUMBNAIL_INTERVAL", "thumbnail_interval", int),
    ("PLEX_BIF_FRAME_INTERVAL", "thumbnail_interval", int),
    ("THUMBNAIL_QUALITY", "thumbnail_quality", int),
    ("TONEMAP_ALGORITHM", "tonemap_algorithm", str),
    ("CPU_THREADS", "cpu_threads", int),
    ("TMP_FOLDER", "tmp_folder", str),
    ("LOG_LEVEL", "log_level", str),
]

# Text settings that take one of a few values: how the variable's text is read, and what it may then be.
_ENV_CHOICES = {
    "tonemap_algorithm": (str.lower, VALID_TONEMAP_ALGORITHMS),
    "log_level": (str.upper, VALID_LOG_LEVELS),
}

# Removed variables with no effect at all: every start warns while one is still set.
_IGNORED_ENV_VARS = ["REGENERATE_THUMBNAILS", "SORT_BY", "NICE_LEVEL", "FALLBACK_CPU_THREADS"]

# Removed variables that still seed gpu_config on the first start (as PLEX_LIBRARIES seeds the libraries).
_SEEDED_GPU_ENV_VARS = ["GPU_SELECTION", "GPU_THREADS", "FFMPEG_THREADS"]


# =========================================================================
# Public entry point
# =========================================================================


def run_migrations(settings_manager, *, plex_server_id: str | None = None) -> None:
    """Run all pending migrations.

    Call once on application startup, before the web server starts
    serving requests.

    Args:
        settings_manager: A ``SettingsManager`` instance.
        plex_server_id: The id v7 gives the Plex server it builds from the legacy ``plex_*`` settings, in place of a
            new one: a restored legacy file's Plex server keeps the id it got at the first upgrade.

    """
    if getattr(settings_manager, "load_failed", False) is True:
        # Migrating empty defaults would overwrite the unreadable file the owner still needs to fix or restore.
        logger.error("Skipping start-up migrations: settings.json could not be read and is left untouched.")
        return
    # A brand-new install has no settings file yet: its schema steps build the defaults, they don't change anything
    # the user set, so no "Settings migrated" card is shown for them. An install set up with environment variables
    # alone has no file either, but the steps rewrite the setup seeded from them, so that one still gets the card.
    settings_file = getattr(settings_manager, "settings_file", None)
    no_settings_file = bool(settings_file) and not os.path.exists(str(settings_file))
    env_notes: list[str] = []
    seeded_from_env = _migrate_env_vars(settings_manager, env_notes)
    fresh_install = no_settings_file and not seeded_from_env
    _migrate_schema(
        settings_manager, announce=not fresh_install, plex_server_id=plex_server_id, earlier_notes=env_notes
    )
    _seed_last_seen_version_for_upgraders(settings_manager)


def _seed_last_seen_version_for_upgraders(sm) -> None:
    """Make the 'What's New' modal fire for users who upgraded from a build
    that pre-dates ``last_seen_version`` tracking (added in 3.5.0).

    The api_system whats-new endpoint silently sets ``last_seen_version`` to
    the current version on first call when the key is missing — correct for a
    *fresh* install, but wrong for a long-running deployment that just got
    upgraded over the top: the user gets no changelog despite a real version
    jump. Detect that case here (existing settings + missing key) and seed the
    sentinel ``"0.0.0"`` so the modal fires on next dashboard load.

    Idempotent: subsequent runs find ``last_seen_version`` set and no-op.
    """
    if sm.get("last_seen_version") is not None:
        return

    looks_like_upgrade = bool(sm.get("media_servers")) or bool(sm.get("setup_complete"))
    if not looks_like_upgrade:
        return

    sm.set("last_seen_version", "0.0.0")
    logger.info(
        "Detected upgrade from a pre-3.5.0 build (no last_seen_version recorded). "
        "Seeded sentinel '0.0.0' so the 'What's New' modal shows the full release "
        "history on next dashboard load."
    )


# =========================================================================
# Environment variable migration (one-time)
# =========================================================================


def _clamp_seeded(settings_key: str, value: int, source: str) -> int:
    """Clamp a number about to be saved into the range ``load_config`` accepts, logging when it had to.

    Args:
        settings_key: A key of :data:`SETTING_INT_RANGES`.
        value: The number the source asks for.
        source: Where it came from, for the log line.

    Returns:
        The number to save.
    """
    low, high = SETTING_INT_RANGES[settings_key]
    clamped = min(max(value, low), high)
    if clamped != value:
        logger.warning("{} is {}, outside {}-{}. Saved {} instead.", source, value, low, high, clamped)
    return clamped


def _seeded_value(env_name: str, settings_key: str, val_type: type, raw: str) -> Any:
    """The value to save for an environment variable set to ``raw``.

    Raises:
        ValueError: ``raw`` isn't a value the setting takes; the message says what it has to be.
    """
    if val_type is bool:
        return raw.lower() in ("true", "1", "yes")
    if val_type is int:
        try:
            number = int(raw)
        except ValueError:
            raise ValueError("a whole number") from None
        if settings_key in SETTING_INT_RANGES:
            return _clamp_seeded(settings_key, number, f"The {env_name} environment variable")
        return number
    if settings_key in _ENV_CHOICES:
        read, choices = _ENV_CHOICES[settings_key]
        value = read(raw)
        if value not in choices:
            raise ValueError(f"one of {', '.join(choices)}")
        return value
    return raw


def _migrate_env_vars(sm, notes: list[str] | None = None) -> bool:
    """Seed settings.json from environment variables.

    Only runs once.  After migration, settings.json is the sole source of
    truth.  Writes a
    ``_env_migrated`` flag into settings to prevent re-running.

    Also migrates legacy GPU env vars (GPU_THREADS, GPU_SELECTION,
    FFMPEG_THREADS) into the new ``gpu_config`` structure, and converts
    legacy path mapping env vars into the ``path_mappings`` list.

    Args:
        sm: The settings manager.
        notes: Gets what the upgrade card has to say about this step.

    Returns:
        True when at least one setting was seeded from the environment.
    """
    # A .env file counts as the environment here, and only here does the app read it for settings.
    load_dotenv()
    for env_name in _IGNORED_ENV_VARS:
        if os.environ.get(env_name):
            logger.warning(
                "Environment variable {} is deprecated and ignored. Use the Settings page in the web UI instead.",
                env_name,
            )
    if sm.get("_env_migrated"):
        return False

    updates: dict[str, Any] = {}
    migrated_keys: list[str] = []

    for env_name, settings_key, val_type in _ENV_MIGRATION_MAP:
        if sm.get(settings_key) is not None or settings_key in updates:
            continue
        raw = os.environ.get(env_name, "").strip()
        if not raw:
            continue
        try:
            updates[settings_key] = _seeded_value(env_name, settings_key, val_type, raw)
            migrated_keys.append(f"{env_name} -> {settings_key}")
        except ValueError as exc:
            logger.warning(
                "Could not import the {} environment variable (value {!r} isn't {}). "
                "Other settings migrated normally: only this one was skipped. "
                "Set the value in Settings instead, then remove the env var.",
                env_name,
                raw,
                exc,
            )

    copied: set[str] = set()  # the removed variables whose value this run saved
    if sm.get("gpu_config") is None:
        gpu_config = _build_gpu_config_from_env(notes)
        if gpu_config is not None:
            updates["gpu_config"] = gpu_config
            migrated_keys.append("GPU_THREADS/GPU_SELECTION/FFMPEG_THREADS -> gpu_config")
            if gpu_config:  # empty when no GPU was found: nothing of the variables was kept
                copied.update(_SEEDED_GPU_ENV_VARS)

    if sm.get("path_mappings") is None:
        path_mappings = _build_path_mappings_from_env()
        if path_mappings is not None:
            updates["path_mappings"] = path_mappings
            migrated_keys.append("PLEX_VIDEOS_PATH_MAPPING/PLEX_LOCAL_VIDEOS_PATH_MAPPING -> path_mappings")

    if sm.get("selected_libraries") is None:
        libs = os.environ.get("PLEX_LIBRARIES", "").strip()
        if libs:
            updates["selected_libraries"] = [s.strip() for s in libs.split(",") if s.strip()]
            migrated_keys.append("PLEX_LIBRARIES -> selected_libraries")
            copied.add("PLEX_LIBRARIES")

    updates["_env_migrated"] = True
    sm.apply_changes(updates=updates)

    if migrated_keys:
        logger.info("Migrated {} env var(s) into settings.json: {}", len(migrated_keys), ", ".join(migrated_keys))

    for env_name in (*_SEEDED_GPU_ENV_VARS, "PLEX_LIBRARIES"):
        if not os.environ.get(env_name):
            continue
        if env_name in copied:
            logger.warning("Environment variable {} was copied into settings.json and can be removed.", env_name)
        else:
            logger.warning(
                "Environment variable {} is deprecated and ignored. Use the Settings page in the web UI instead.",
                env_name,
            )
    return bool(migrated_keys)


# =========================================================================
# Schema migrations (versioned)
# =========================================================================


_PRE_UPGRADE_SUFFIX_RE = re.compile(r"\.pre-v([0-9]+)(?:\.[0-9]{8}-[0-9]{6})?\.bak")


def _pre_upgrade_copies(settings_file: str, from_schema: int | None = None) -> list[str]:
    """Return the copies :func:`_backup_settings_before_migrating` took of ``settings_file``.

    Args:
        settings_file: The live settings.json path.
        from_schema: Only the copies taken before migrating from this schema version; None for every version.

    Returns:
        Paths of ``{settings_file}.pre-v<N>.bak`` and ``{settings_file}.pre-v<N>.<YYYYMMDD-HHMMSS>.bak``.
    """
    copies = []
    for path in glob.glob(glob.escape(settings_file) + ".pre-v*.bak"):
        match = _PRE_UPGRADE_SUFFIX_RE.fullmatch(path[len(settings_file) :])
        if match and (from_schema is None or int(match.group(1)) == from_schema):
            copies.append(path)
    return sorted(copies)


def _newest_pre_upgrade_copy(settings_file: str) -> str:
    """Return the most recently written pre-upgrade copy of ``settings_file``, or "" when there is none."""
    copies = []
    for path in _pre_upgrade_copies(settings_file):
        try:
            copies.append((os.path.getmtime(path), path))
        except OSError:
            continue
    return max(copies)[1] if copies else ""


def _settings_digest(sm) -> str:
    """A digest of the settings without the upgrade's own progress record, which carries it."""
    settings = {key: value for key, value in sm.get_all().items() if key != _UPGRADE_IN_PROGRESS_KEY}
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()


def _backup_settings_before_migrating(sm, from_schema: int) -> str:
    """Copy settings.json to ``{settings_file}.pre-v{from_schema}.bak`` before any migration step saves over it.

    The name is not a timestamped one, so the save-time pruner never deletes it; ordinary saves would otherwise
    rotate the pre-upgrade copy out within minutes. When that name is taken by a copy holding other settings (the
    user rolled back, changed things on the older build and upgraded again), the copy is
    ``{settings_file}.pre-v{from_schema}.<YYYYMMDD-HHMMSS>.bak`` instead, which the pruner doesn't touch either.

    Args:
        sm: The settings manager about to be migrated.
        from_schema: The schema version the file is at now.

    Returns:
        The backup's path, or "" when there is no file yet or the copy failed (a migration never waits on it).
    """
    settings_file = getattr(sm, "settings_file", None)
    if not settings_file or not os.path.isfile(str(settings_file)):
        return ""
    settings_file = str(settings_file)
    bak_path = f"{settings_file}.pre-v{from_schema}.bak"
    # A retry boot finds the copy it took last time still matching the file, so it keeps naming that one. Any
    # existing copy is left alone: an earlier upgrade's copy is still the way back to before that upgrade.
    for existing in _pre_upgrade_copies(settings_file, from_schema):
        try:
            if filecmp.cmp(settings_file, existing, shallow=False):
                return existing
        except OSError:
            continue
    if os.path.isfile(bak_path):
        bak_path = f"{settings_file}.pre-v{from_schema}.{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}.bak"
    try:
        utils.copy_file_atomic(settings_file, bak_path)
        return bak_path
    except OSError as exc:
        logger.warning(
            "Could not back up {} before updating your settings to the current format ({}: {}). The update goes "
            "ahead; there will be no pre-update copy to roll back to. Check the config folder is writable and has "
            "free space.",
            settings_file,
            type(exc).__name__,
            exc,
        )
        return ""


class _CardNote(str):
    """A step's note that the upgrade card shows as it is, beside the log."""


# What a step lost because the GPU check didn't finish.
_OLD_GPU_SETTINGS_LOST = _CardNote(
    "The GPU check didn't finish during the upgrade, so your old GPU worker count wasn't carried over. Add a worker "
    "group for your GPU under Settings → Workers."
)
_NO_GROUP_FOR_GPU = _CardNote(
    "The GPU check didn't finish during the upgrade. A GPU that wasn't in your GPU settings has no worker group and "
    "won't be used. Add one under Settings → Workers."
)
_SCANNER_NOT_CARRIED_OVER = _CardNote(
    "Your old Recently Added scanner couldn't be turned into a schedule. The app tries again on its next starts; if "
    "it still isn't on the Automation page, add it there (Add schedule, Recently added scan)."
)


def _migrate_schema(
    sm, *, announce: bool = True, plex_server_id: str | None = None, earlier_notes: list[str] | None = None
) -> None:
    """Run incremental schema migrations on settings.

    Each migration is gated by ``_schema_version`` so it runs at most
    once. ``announce`` False (a brand-new install) leaves out the one-shot "Settings migrated" notice.
    ``plex_server_id`` is the id v7 gives the Plex server it builds (None: a new one). ``earlier_notes`` are the
    environment import's, for the same card.

    Migrations:
        v2 -- Per-GPU config (gpu_config).  If a flat ``gpu_threads``
              key exists without ``gpu_config``, detect GPUs and build
              the per-GPU structure.  Removes stale ``gpu_threads`` and
              ``ffmpeg_threads`` flat keys.
        v3, v17, v18 -- Need no settings change.
        v4 -- Converts the beta-era ``recently_added_*`` settings into
              real schedule entries and deletes the legacy keys.  Also
              removes the obsolete ``system_recently_added_scan``
              APScheduler job if it exists.
        v5 -- Removes the obsolete ``cpu_fallback_threads`` key.  The
              dedicated CPU-fallback worker pool has been replaced by
              in-place CPU retry inside the GPU worker.  If a legacy
              setting was larger than ``cpu_threads``, fold the value
              into ``cpu_threads`` so existing deployments keep the same
              CPU concurrency after the upgrade.
        v6 -- Strips stale ``{"device": "cuda", ...}`` entries from
              ``gpu_config``.  NVIDIA GPUs are now enumerated per-device
              as ``cuda:0``, ``cuda:1``, etc. (issue #221); any legacy
              generic ``cuda`` entries no longer match detected GPUs and
              would otherwise stay orphaned in settings.
        v7 -- Synthesizes a ``media_servers`` array from the legacy
              flat ``plex_*`` settings as part of the multi-media-server
              refactor.  Existing single-Plex deployments get one
              entry with a generated id so the new dispatcher has a
              server to route to.  The Plex Direct webhook keys
              (``plex_webhook_enabled`` / ``plex_webhook_public_url``)
              move onto that server's ``output`` and are dropped; the
              other legacy ``plex_*`` keys are kept (read-path
              compatibility).
        v8 -- Moves global ``path_mappings`` / ``exclude_paths`` into ``media_servers[0]``.
        v9 -- Dedupes per-server ``path_mappings`` and ``exclude_paths`` that v7 + v8 doubled.
        v10 -- Rewrites the Plex Direct webhook URL ``/plex`` to ``/incoming`` and drops per-server
               ``output.webhook_secret`` keys.
        v11 -- Seeds the ``frame_reuse`` block (enabled, ttl_minutes,
               max_cache_disk_mb) so cross-server webhook reuse is on
               by default. Tunable under Settings → Processing.
        v12 -- Renames the legacy ``plex-default`` server id to a generated UUID, in the settings and the files that
               name it.
        v13 -- Aligns per-server ``output.frame_interval`` with the global
               ``thumbnail_interval`` for upgraders whose Jellyfin/Emby
               entries pre-date the field or whose Plex entry drifted from
               a later UI change. PR #240 keeps them aligned going forward
               via a post-save hook; this one-shot heals already-affected
               installs without requiring the user to re-save settings.
               Issue #238.
        v14 -- Unpins Recently Added schedules that carry the old UI's
               unconditional ``priority: 2`` seed so they inherit the new
               ``incoming_job_priority`` setting. Issue #285.
        v15 -- Seeds Intro & Credits (markers) defaults, disabled per server.
        v16 -- Drops the removed ``markers.publish_when``.
        v19 -- Removes a zero-workers auto-pause flag the settings no longer match, so a later save can't resume the
               user's own pause.
        v20 -- Changes no setting; tells an install with Intro & Credits on that the Needs review list is gone.
        v21 -- Introduces authoritative worker groups (from ``cpu_threads``/``gpu_config`` when absent) and separately
               owned global pause reasons.
        v22 -- Gives every worker group a member list: each v21 group keeps its id, name, hours and becomes one group
               with one member ``m1`` (device, count, job types). The groups revision moves on by one.
        v23 -- Drops ``max_concurrent_jobs``: workers decide how much runs at once, and only job start-up is bounded.
        v24 -- Moves every Plex helper's address and key into a ``nodes`` record (Plex database role) and points the
               server's ``markers.plex.agent.node_id`` at it; the server keeps no copy of the old ``url``/``token``.
        v25 -- Seeds ``results_versions`` with every feature's current version, so no feature redoes a finished file on
               its own. Intro & Credits is offered a redo only when the markers store holds credit text or season
               audio answers an earlier version made.
        v26 -- Switches off Plex photo libraries: their Previews switch was saved on but did nothing, and an update
               must not start on thousands of videos.
        v27 -- Gives the Plex server the flat ``plex_token`` when Setup's sign-in saved the server without one.
        v28 -- Deletes settings nothing reads (``UNREAD_OUTPUT_KEYS`` on each server, ``media_path``, top-level
               ``plex_name`` and ``ffmpeg_threads``), keeps ``thumbnail_interval`` as the only interval, and deletes
               the flat single-server ``plex_*``, library and path settings.

    A step that raises :class:`_StepUnfinished` is run again on a later start.
    """
    current = stored_schema_version(sm)
    if current > CURRENT_SCHEMA_VERSION:
        # Refuse to boot when settings.json is newer than the binary.
        # Silent acceptance would drop unknown fields on the next save —
        # the exact failure mode that wiped jobs.json on tag-drift.
        settings_path = getattr(sm, "settings_file", None) or "settings.json"
        newest_copy = _newest_pre_upgrade_copy(str(settings_path))
        if newest_copy:
            upgrade_copy = f"the copy taken just before the latest upgrade is {newest_copy}"
        else:
            upgrade_copy = (
                f"the copy taken just before the upgrade is {settings_path}.pre-v<N>.bak, where N is the schema "
                f"version you upgraded from"
            )
        raise SchemaDowngradeError(
            f"Your settings file is newer than this app (schema v{current}, this app supports up to "
            f"v{CURRENT_SCHEMA_VERSION}). Refusing to start, because saving would drop settings this version "
            f"doesn't know. Update the app, or restore a settings.json from before the upgrade "
            f"({upgrade_copy}; the app's other backups sit next to it as {settings_path}.<timestamp>.bak) "
            f"and start the older app version that wrote it."
        )
    unfinished = _unfinished_steps(sm)
    retries = {version for version, attempts in unfinished.items() if attempts < _MAX_STEP_ATTEMPTS}
    if current == CURRENT_SCHEMA_VERSION and not retries:
        return

    interrupted = _dict(sm.get(_UPGRADE_IN_PROGRESS_KEY))
    bak_path = _text(interrupted.get("backup"))
    resuming = interrupted.get("from") == current and os.path.isfile(bak_path)
    earlier_path = _text(interrupted.get("earlier_backup")) if resuming else ""
    # A step that started and never finished may have half-written the settings, so they are no copy to go back to.
    # It stays true until the whole upgrade has run.
    half_done = interrupted.get("half_done") if resuming else None
    if not resuming:
        bak_path = _backup_settings_before_migrating(sm, current)
    elif not half_done and interrupted.get("settings") != _settings_digest(sm):
        # Changed since the upgrade was cut off (the user went back to the older build): copy that too, and keep the
        # first copy.
        changed_path = _backup_settings_before_migrating(sm, current)
        if changed_path and changed_path != bak_path:
            earlier_path = earlier_path or bak_path
            bak_path = changed_path
    copies = {"backup": bak_path, **({"earlier_backup": earlier_path} if earlier_path else {})}
    log_notes: list[str] = []
    user_notes: list[str] = _list(interrupted.get("notes")) if resuming else []

    def _add_notes(notes: list[str]) -> None:
        log_notes.extend(notes)
        user_notes.extend(note for note in notes if isinstance(note, _CardNote) and note not in user_notes)

    def _record_progress(running: int | None = None) -> None:
        if current < CURRENT_SCHEMA_VERSION and bak_path:
            record = {"from": current, **copies, "notes": list(user_notes), "settings": _settings_digest(sm)}
            if half_done or running:
                record["half_done"] = half_done or running
            if sm.get(_UPGRADE_IN_PROGRESS_KEY) != record:
                sm.set(_UPGRADE_IN_PROGRESS_KEY, record)

    _add_notes(earlier_notes or [])
    _record_progress()

    steps = (
        (2, _migrate_to_v2),
        (4, _migrate_to_v4),
        (5, _migrate_to_v5),
        (6, _migrate_to_v6),
        (7, partial(_migrate_to_v7, id_override=plex_server_id)),
        (8, _migrate_to_v8),
        (9, _migrate_to_v9),
        (10, _migrate_to_v10),
        (11, _migrate_to_v11),
        (12, _migrate_to_v12),
        (13, _migrate_to_v13),
        (14, _migrate_to_v14),
        (15, _migrate_to_v15),
        (16, _migrate_to_v16),
        (19, _migrate_to_v19),
        (20, _migrate_to_v20),
        (21, _migrate_to_v21),
        (22, _migrate_to_v22),
        (23, _migrate_to_v23),
        (24, _migrate_to_v24),
        (25, _migrate_to_v25),
        (26, _migrate_to_v26),
        (27, _migrate_to_v27),
        (28, _migrate_to_v28),
    )
    for version, step in steps:
        if version <= current and version not in retries:
            continue
        _record_progress(running=version)
        try:
            notes = step(sm)
        except _StepUnfinished as exc:
            unfinished[version] = unfinished.get(version, 0) + 1
            _add_notes(exc.notes)
        else:
            unfinished.pop(version, None)
            # A migration may run without producing notes (e.g., the user already has the new keys from a partial
            # upgrade). Don't emit a user-facing note then: the schema bump alone isn't worth a dashboard card.
            if notes and (msg := _USER_FACING_NOTES.get(version)) and msg not in user_notes:
                user_notes.append(msg)
            _add_notes(notes)
        _record_progress()

    updates: dict[str, Any] = {"_schema_version": CURRENT_SCHEMA_VERSION}
    deletes = [_UPGRADE_IN_PROGRESS_KEY, _V14_RETRY_KEY]
    if unfinished:
        updates[_UNFINISHED_STEPS_KEY] = {str(version): attempts for version, attempts in unfinished.items()}
    else:
        deletes.append(_UNFINISHED_STEPS_KEY)
    sm.apply_changes(updates=updates, deletes=deletes)

    if log_notes:
        logger.info("Settings schema migrated to v{}: {}", CURRENT_SCHEMA_VERSION, ", ".join(log_notes))
    # A version move with no notes still has to reach an unread card: left alone, it keeps naming the older
    # upgrade's copy as the way back (a fresh install's first-boot copy holds nothing) and the older "to".
    if announce and (log_notes or user_notes or current < CURRENT_SCHEMA_VERSION):
        # Drop a one-shot flag the dashboard's notification bell reads
        # so the user sees a single "we migrated your config" card on next
        # login. Dismissal removes the flag (see notifications.py).
        from .web.notifications import SCHEMA_MIGRATION_ID

        existing = _dict(sm.get("_pending_migration_notice"))
        # Older versions stored a permanent dismissal of this card, which would hide this new notice as well. They
        # also left the dismissed notice in place: the user has read it, so its notes don't go into the new card.
        dismissed = sm.get("dismissed_notifications")
        stale_dismissal = isinstance(dismissed, list) and SCHEMA_MIGRATION_ID in dismissed
        if stale_dismissal:
            existing = {}
        if not log_notes and not user_notes and not existing:
            return
        if stale_dismissal:
            sm.set("dismissed_notifications", [n for n in dismissed if n != SCHEMA_MIGRATION_ID])
        # The card always names this boot's snapshot, never an unread notice's older one: rolling back means
        # restoring the settings as this build found them (an older notice's copy can be from a fresh install's
        # first boot, holding nothing), and only the build that wrote them reads them as they are.
        # An existing notice's notes are unread, so merge into it rather than overwrite it —
        # regardless of whether this boot is a real version move or a retry-only boot.
        merged_notes = _list(existing.get("notes"))
        merged_notes.extend(note for note in user_notes if note not in merged_notes)
        if current == CURRENT_SCHEMA_VERSION:
            # Retry-only boot (the version gate was already closed; an unfinished
            # step got us here). A fresh header would claim "migrated
            # from schema v26 to v26"; where a notice already exists,
            # replacing it would also drop v12/v13 notes the user hadn't
            # opened the bell to read yet. Merge into it, and when the
            # original boot never wrote one (its step failed, so it
            # produced no notes), omit from/to entirely — the renderer drops
            # the sentence rather than printing "v? to v?".
            if existing:
                sm.set("_pending_migration_notice", {**existing, **copies, "notes": merged_notes})
            else:
                sm.set(
                    "_pending_migration_notice",
                    {
                        "at": datetime.now(UTC).isoformat(),
                        **copies,
                        "notes": merged_notes,
                    },
                )
        else:
            # Real version move. Keep the ORIGINAL "from" when an undismissed notice already
            # exists — the user hasn't opened the bell since whatever earlier version they were
            # actually on — and bump "to" to the version this boot reaches.
            sm.set(
                "_pending_migration_notice",
                {
                    "from": existing.get("from", current),
                    "to": CURRENT_SCHEMA_VERSION,
                    "at": datetime.now(UTC).isoformat(),
                    **copies,
                    "notes": merged_notes,
                },
            )


def _unfinished_steps(sm) -> dict[int, int]:
    """The steps an earlier start couldn't finish, as {version: attempts so far}."""
    stored = _dict(sm.get(_UNFINISHED_STEPS_KEY))
    steps = {int(version): _int_setting(count, 0) for version, count in stored.items() if str(version).isdecimal()}
    v14_attempts = _int_setting(sm.get(_V14_RETRY_KEY), 0)
    if v14_attempts > 0:
        steps.setdefault(14, v14_attempts)
    return {version: count for version, count in steps.items() if count > 0}


def _migrate_to_v2(sm) -> list:
    """Migrate flat gpu_threads/ffmpeg_threads to per-GPU gpu_config.

    Returns:
        List of human-readable descriptions of what was migrated.
    """
    notes: list[str] = []
    updates: dict[str, Any] = {}
    deletes: list[str] = []

    has_gpu_config = sm.get("gpu_config") is not None
    old_threads_val = sm.get("gpu_threads")

    if not has_gpu_config and old_threads_val is not None:
        try:
            old_threads = int(old_threads_val)
            old_ffmpeg = int(sm.get("ffmpeg_threads", 2))
        except (ValueError, TypeError, OverflowError):
            logger.warning(
                "Old GPU settings (gpu_threads={!r}, ffmpeg_threads={!r}) aren't valid numbers: "
                "they can't be migrated to the new per-GPU layout. Defaulting to 0 GPU workers + 2 ffmpeg threads. "
                "Open Settings → Processing options → GPU device tuning and configure your devices manually.",
                old_threads_val,
                sm.get("ffmpeg_threads"),
            )
            old_threads = 0
            old_ffmpeg = 2

        detected = _detect_gpus_for_upgrade(_OLD_GPU_SETTINGS_LOST)
        if detected is None and old_threads > 0:
            notes.append(_OLD_GPU_SETTINGS_LOST)

        if detected and old_threads > 0:
            count = len(detected)
            shares = split_workers(old_threads, count)
            updates["gpu_config"] = [
                _gpu_entry(gpu, enabled=True, workers=workers, ffmpeg_threads=old_ffmpeg)
                for gpu, workers in zip(detected, shares, strict=True)
            ]
            notes.append(f"gpu_threads={old_threads} -> gpu_config ({count} GPU(s), {shares[-1]}+ workers each)")

    for stale_key in ("gpu_threads", "ffmpeg_threads"):
        if sm.get(stale_key) is not None:
            deletes.append(stale_key)

    if deletes:
        notes.append(f"removed stale keys: {', '.join(deletes)}")

    if updates or deletes:
        sm.apply_changes(updates=updates, deletes=deletes)

    return notes


def _v4_scanner_name(entry: str | None) -> str:
    """The name v4 gives the Recently Added schedule it makes for a ``recently_added_libraries`` entry (None: every
    library)."""
    return "Recently Added Scanner" if entry is None else f"Recently Added Scanner: {entry}"


def _has_recently_added_schedule(schedules: list[dict], entry: str | None) -> bool:
    """Whether a Recently Added schedule already scans what v4 would make one for.

    A settings file from before v4 restored over an install that already ran it (Settings -> Backups, or copied back
    by hand) runs v4 again; the schedules it made the first time are still in schedules.json, maybe renamed or
    retimed since. For every library, any Recently Added schedule counts: the one v4 made may have been pointed at
    some libraries since, and Recently Added schedules only exist once v4 has run. For one library, a schedule for
    every library counts, and so does the one v4 made for it (by its name) pointed at other libraries since.

    Args:
        schedules: Every stored schedule.
        entry: A ``recently_added_libraries`` entry (a library id, or a name), or None for every library.
    """
    for schedule in schedules:
        if (schedule.get("config") or {}).get("job_type") != "recently_added":
            continue
        if entry is None:
            return True
        ids = {str(x.get("library_id") if isinstance(x, dict) else x) for x in schedule.get("library_ids") or []}
        if schedule.get("library_id"):
            ids.add(str(schedule["library_id"]))
        name = str(schedule.get("library_name") or "")
        if not ids and not name:
            return True
        legacy_name = f"Recently Added Scanner — {entry}"  # prose-ok: stored by older versions
        if schedule.get("name") in (_v4_scanner_name(entry), legacy_name):
            return True
        if (entry in ids) if entry.isdigit() else (name == entry):
            return True
    return False


def _migrate_to_v4(sm) -> list:
    """Convert legacy ``recently_added_*`` settings into schedule entries.

    The Recently Added scanner used to be a hidden APScheduler "system
    job" with its own settings keys.  It's now a standard schedule type
    — see ``scheduler.execute_scheduled_job`` for the dispatch branch.

    This migration:
      1. Reads the legacy ``recently_added_*`` keys.
      2. If the scanner was enabled, creates equivalent schedule(s)
         through the existing ``ScheduleManager`` — one per entry in
         ``recently_added_libraries``, or a single all-libraries
         schedule when that list is empty.
      3. Deletes all four legacy keys from settings, once the schedules exist.
      4. Best-effort removes the obsolete ``system_recently_added_scan``
         APScheduler job if it exists in the persistent jobstore.

    A schedule it would make that is already there (a restored settings file from before v4) is not made twice.

    Raises:
        _StepUnfinished: The schedules couldn't be made; the old keys are kept for the next start.
    """
    from apscheduler.jobstores.base import JobLookupError

    notes: list[str] = []
    legacy_keys = [
        "recently_added_enabled",
        "recently_added_interval_minutes",
        "recently_added_lookback_hours",
        "recently_added_libraries",
    ]
    # Nothing to do if none of the legacy keys exist (fresh install).
    if not any(sm.get(k) is not None for k in legacy_keys):
        return notes

    enabled = bool(sm.get("recently_added_enabled", False))
    interval = _int_setting(sm.get("recently_added_interval_minutes") or 15, 15, 5, 1440)
    lookback = _int_setting(sm.get("recently_added_lookback_hours") or 24, 24, 1, 720)
    raw_libs = sm.get("recently_added_libraries", None)
    library_entries: list[str] = []
    if isinstance(raw_libs, list):
        library_entries = [str(v).strip() for v in raw_libs if str(v).strip()]

    if enabled:
        try:
            from .web.scheduler import get_schedule_manager

            # Pass the settings manager's config dir explicitly so tests
            # (and any caller using a non-default CONFIG_DIR) end up with
            # a ScheduleManager writing to the right jobstore location.
            manager = get_schedule_manager(config_dir=str(sm.config_dir))
            existing = manager.get_all_schedules()
            if not library_entries and _has_recently_added_schedule(existing, None):
                notes.append("v4: the recently-added schedule is already there")
            elif not library_entries:
                schedule = manager.create_schedule(
                    name=_v4_scanner_name(None),
                    interval_minutes=interval,
                    library_id=None,
                    library_name="",
                    config={
                        "job_type": "recently_added",
                        "lookback_hours": lookback,
                    },
                    enabled=True,
                )
                notes.append(f"v4: created 1 recently-added schedule ({schedule['id']})")
            else:
                missing = [entry for entry in library_entries if not _has_recently_added_schedule(existing, entry)]
                for entry in missing:
                    schedule = manager.create_schedule(
                        name=_v4_scanner_name(entry),
                        interval_minutes=interval,
                        library_id=entry if entry.isdigit() else None,
                        library_name=entry if not entry.isdigit() else "",
                        config={
                            "job_type": "recently_added",
                            "lookback_hours": lookback,
                        },
                        enabled=True,
                    )
                if missing:
                    notes.append(f"v4: created {len(missing)} recently-added schedule(s) from legacy library override")
                if len(missing) < len(library_entries):
                    notes.append(f"v4: {len(library_entries) - len(missing)} recently-added schedule(s) already there")

            # Best-effort: remove the stale system job if it's still in
            # the persistent APScheduler jobstore.
            try:
                manager.scheduler.remove_job("system_recently_added_scan")
            except JobLookupError:
                pass
            except Exception as exc:
                logger.warning("Couldn't remove the old 'Recently Added' system job: {}", exc)
        except Exception as exc:
            logger.warning(
                "Could not migrate your old 'Recently Added' scanner settings into the new schedules system: {}. "
                "Your other settings are intact and the app will start normally. This is tried again on the next "
                "start; you can also add the scanner on the Automation page (Add schedule, Recently added scan).",
                exc,
            )
            raise _StepUnfinished([*notes, _SCANNER_NOT_CARRIED_OVER]) from exc

    sm.apply_changes(deletes=legacy_keys)
    notes.append(f"v4: removed {len(legacy_keys)} legacy recently_added_* keys")
    return notes


def _migrate_to_v5(sm) -> list:
    """Remove obsolete cpu_fallback_threads key; preserve concurrency intent.

    The dedicated CPU-fallback worker pool has been replaced by in-place
    CPU retry inside the GPU worker — when a GPU hits
    ``CodecNotSupportedError``, the same worker now runs a CPU pass on
    the same item rather than re-queuing to a separate pool.  To avoid
    silently reducing CPU capacity on upgrade, fold any legacy
    ``cpu_fallback_threads`` value into ``cpu_threads`` (using the
    larger of the two) before deleting the key.
    """
    notes: list[str] = []
    legacy_val = sm.get("cpu_fallback_threads")
    if legacy_val is None:
        return notes

    legacy_int = _int_setting(legacy_val, 0)

    updates: dict[str, Any] = {}
    if legacy_int > 0:
        current_cpu_int = _int_setting(sm.get("cpu_threads"), 1)
        if legacy_int > current_cpu_int:
            folded = _clamp_seeded("cpu_threads", legacy_int, "The old cpu_fallback_threads setting")
            updates["cpu_threads"] = folded
            notes.append(
                f"v5: folded cpu_fallback_threads={legacy_int} into cpu_threads={folded} (was {current_cpu_int})"
            )

    sm.apply_changes(updates=updates or None, deletes=["cpu_fallback_threads"])
    notes.append("v5: removed obsolete cpu_fallback_threads key")
    return notes


def _migrate_to_v6(sm) -> list:
    """Strip stale generic ``"cuda"`` gpu_config entries (issue #221).

    Prior to the per-device NVIDIA enumeration rewrite, NVIDIA GPUs were
    registered with a generic ``device: "cuda"`` string.  Multi-GPU
    hosts silently collapsed onto that single entry.  NVIDIA GPUs are
    now keyed by their nvidia-smi index (``cuda:0``, ``cuda:1``, ...),
    so any legacy ``"cuda"`` entry no longer matches a detected GPU and
    should be dropped so the UI repopulates cleanly on next re-scan.
    """
    notes: list[str] = []
    raw = sm.get("gpu_config")
    if not isinstance(raw, list):
        return notes

    kept = [e for e in raw if not (isinstance(e, dict) and e.get("device") == "cuda")]
    removed = len(raw) - len(kept)
    if removed == 0:
        return notes

    sm.set("gpu_config", kept)
    notes.append(f"v6: removed {removed} stale generic 'cuda' gpu_config entry(ies)")
    return notes


def _migrate_to_v7(sm, *, id_override: str | None = None) -> list:
    """Add a ``media_servers`` array synthesised from legacy ``plex_*`` keys.

    No-op when ``media_servers`` already exists. Legacy ``plex_*`` keys
    are *not* removed — the read path continues to honour them so
    existing single-Plex deployments keep working. The Plex Direct webhook
    keys (``plex_webhook_enabled`` / ``plex_webhook_public_url``) move onto
    the synthesised server's ``output`` and are dropped from the top level
    (also on a fresh install, which gets an empty ``media_servers``).

    Args:
        sm: The settings manager.
        id_override: The synthesised server's id (None: a new one).
    """
    notes: list[str] = []
    if sm.get("media_servers") is not None:
        return notes

    webhook_keys = [key for key in ("plex_webhook_public_url", "plex_webhook_enabled") if sm.get(key) is not None]
    entry = legacy_plex_to_media_server(sm, id_override=id_override)
    if entry is None:
        # Fresh install: write an empty list so callers can rely on the key
        # always being present.
        sm.apply_changes(updates={"media_servers": []}, deletes=webhook_keys)
        notes.append("v7: initialised empty media_servers array")
        return notes

    webhook_url = _text(sm.get("plex_webhook_public_url"))
    if webhook_url:
        entry["output"]["webhook_public_url"] = webhook_url
    sm.apply_changes(updates={"media_servers": [entry]}, deletes=webhook_keys)
    notes.append("v7: synthesised media_servers[0] from legacy plex_* settings")
    return notes


def _migrate_to_v8(sm) -> list:
    """Move global ``path_mappings`` / ``exclude_paths`` into ``media_servers[0]``.

    Readers and writers already prefer the per-server view. v8 completes the move on
    disk so the global keys can be removed entirely.

    Edge cases (every one identified in the pre-implementation audit):

    * **Nothing to migrate** — no global keys present → no-op.
    * **Empty ``media_servers``** — Plex-less install. Keep the global
      keys at the global level; warn so the user knows to assign them
      once they configure a server.
    * **Multiple ``media_servers``** — ambiguous which server should
      inherit the rules. Keep at global level; warn so the user
      reviews and assigns explicitly.
    * **Single server but not Plex** — Plex was deleted, only Emby
      remains. Apply the rules to that single non-Plex entry; same
      semantics regardless of vendor.
    * **Pre-v6 leftovers** — clean up
      ``plex_videos_path_mapping`` / ``plex_local_videos_path_mapping``
      keys at the same time (they're vestigial after v6).
    * **Atomicity** — every persistence step happens in a single
      ``apply_changes`` call, which uses ``atomic_json_save``. A
      mid-write crash leaves either the v7 file or the v8 file —
      never a partial state.
    * **Idempotency** — re-running on a v8 file is a no-op because
      ``_migrate_schema`` skips us when ``_schema_version >= 8``.
      Even without that guard, the two ``del`` semantics are safe to
      repeat.
    * **Schema bump rollback** — ``_migrate_schema`` bumps the version
      key only AFTER every per-version helper returns successfully (see
      the ``sm.set("_schema_version", CURRENT_SCHEMA_VERSION)`` call at
      the end of the chain); if v8 raises mid-migration, schema_version
      stays at 7 and the next startup retries from v8.
    """
    notes: list[str] = []
    global_path_mappings = _list(sm.get("path_mappings"))
    global_exclude_paths = _list(sm.get("exclude_paths"))

    # Pre-v6 fields that may still be hanging around — clean them up
    # regardless of whether there's a media_servers entry to migrate
    # them into. They're unused after v6.
    legacy_pre_v6_present = bool(sm.get("plex_videos_path_mapping")) or bool(sm.get("plex_local_videos_path_mapping"))

    if not global_path_mappings and not global_exclude_paths and not legacy_pre_v6_present:
        return notes

    media_servers = _list(sm.get("media_servers"))
    if len(media_servers) == 1 and not isinstance(media_servers[0], dict):
        media_servers = []

    if not media_servers and (global_path_mappings or global_exclude_paths):
        notes.append(
            "v8: keeping global path_mappings/exclude_paths at top level: no media_servers configured yet "
            "(the setup wizard offers them when it sets up Plex; for any other server, enter them in that server's "
            "settings on the Servers page)"
        )
        # Still clean up the pre-v6 keys.
        if legacy_pre_v6_present:
            sm.apply_changes(deletes=["plex_videos_path_mapping", "plex_local_videos_path_mapping"])
            notes.append("v8: cleaned up pre-v6 plex_videos_path_mapping/plex_local_videos_path_mapping keys")
        return notes

    if len(media_servers) > 1 and (global_path_mappings or global_exclude_paths):
        notes.append(
            f"v8: {len(media_servers)} servers configured: global path_mappings ({len(global_path_mappings)}) "
            f"and exclude_paths ({len(global_exclude_paths)}) kept at top level. "
            "Open the Servers page and assign each rule explicitly to its target server."
        )
        if legacy_pre_v6_present:
            sm.apply_changes(deletes=["plex_videos_path_mapping", "plex_local_videos_path_mapping"])
            notes.append("v8: cleaned up pre-v6 plex_videos_path_mapping/plex_local_videos_path_mapping keys")
        return notes

    # Exactly one server (any type — could be Plex or Emby/Jellyfin if
    # the user deleted Plex). Apply the rules to it.
    if media_servers:
        target = dict(media_servers[0])  # shallow copy so we don't mutate input
        existing_pm = _list(target.get("path_mappings"))
        existing_ep = _list(target.get("exclude_paths"))
        if global_path_mappings:
            target["path_mappings"] = existing_pm + list(global_path_mappings)
        if global_exclude_paths:
            target["exclude_paths"] = existing_ep + list(global_exclude_paths)
        media_servers[0] = target

        deletes = []
        if "path_mappings" in sm.get_all():
            deletes.append("path_mappings")
        if "exclude_paths" in sm.get_all():
            deletes.append("exclude_paths")
        if legacy_pre_v6_present:
            deletes.extend(["plex_videos_path_mapping", "plex_local_videos_path_mapping"])

        sm.apply_changes(updates={"media_servers": media_servers}, deletes=deletes)

        moved_parts = []
        if global_path_mappings:
            moved_parts.append(f"path_mappings ({len(global_path_mappings)})")
        if global_exclude_paths:
            moved_parts.append(f"exclude_paths ({len(global_exclude_paths)})")
        if moved_parts:
            notes.append(
                f"v8: moved global {' + '.join(moved_parts)} into media_servers[0] ({target.get('name') or target.get('id')})"
            )
        if legacy_pre_v6_present:
            notes.append("v8: cleaned up pre-v6 plex_videos_path_mapping/plex_local_videos_path_mapping keys")

    return notes


def _migrate_to_v9(sm) -> list:
    """Dedupe per-server ``path_mappings`` and ``exclude_paths``.

    The v7 + v8 chain shipped a double-copy bug: v7 populated the new
    ``media_servers[0].path_mappings`` from the legacy global list, then
    v8 appended the same global list again. Single-Plex installs that
    upgraded through both migrations end up with every row duplicated
    (and likewise for ``exclude_paths``).

    v9 walks every server entry and dedupes both lists in place,
    preserving the first occurrence of each row. For
    ``path_mappings`` the dedupe key is the (remote_prefix or legacy
    plex_prefix, local_prefix, sorted webhook_prefixes) triple — two rows
    with the same prefixes but different webhook aliases are kept distinct. For
    ``exclude_paths`` the key is the (value, type) pair.

    Idempotent (re-running on a clean v9 file is a no-op) and harmless
    when no duplicates exist (just rewrites the same list).
    """
    notes: list[str] = []
    media_servers = _list(sm.get("media_servers"))
    if not media_servers:
        return notes

    changed = False
    cleaned_servers: list[dict[str, Any]] = []
    pm_removed_total = 0
    ep_removed_total = 0

    for entry in media_servers:
        if not isinstance(entry, dict):
            cleaned_servers.append(entry)
            continue
        target = dict(entry)

        original_pm = _list(target.get("path_mappings"))
        if original_pm:
            seen_pm: set[tuple] = set()
            deduped_pm: list[dict[str, Any]] = []
            for row in original_pm:
                if not isinstance(row, dict):
                    deduped_pm.append(row)
                    continue
                key = (
                    str(row.get("remote_prefix") or row.get("plex_prefix") or "").strip(),
                    str(row.get("local_prefix") or "").strip(),
                    tuple(sorted([str(w).strip() for w in _list(row.get("webhook_prefixes"))])),
                )
                if key in seen_pm:
                    continue
                seen_pm.add(key)
                deduped_pm.append(row)
            if len(deduped_pm) != len(original_pm):
                target["path_mappings"] = deduped_pm
                pm_removed_total += len(original_pm) - len(deduped_pm)
                changed = True

        original_ep = _list(target.get("exclude_paths"))
        if original_ep:
            seen_ep: set[tuple] = set()
            deduped_ep: list[dict[str, Any]] = []
            for row in original_ep:
                if not isinstance(row, dict):
                    deduped_ep.append(row)
                    continue
                ep_key = (str(row.get("value") or "").strip(), str(row.get("type") or "path").strip())
                if ep_key in seen_ep:
                    continue
                seen_ep.add(ep_key)
                deduped_ep.append(row)
            if len(deduped_ep) != len(original_ep):
                target["exclude_paths"] = deduped_ep
                ep_removed_total += len(original_ep) - len(deduped_ep)
                changed = True

        cleaned_servers.append(target)

    if changed:
        sm.apply_changes(updates={"media_servers": cleaned_servers})
        parts = []
        if pm_removed_total:
            parts.append(f"{pm_removed_total} duplicate path_mapping row(s)")
        if ep_removed_total:
            parts.append(f"{ep_removed_total} duplicate exclude_path row(s)")
        notes.append(f"v9: removed {' + '.join(parts)} introduced by the v7+v8 double-copy bug")

    return notes


def _migrate_to_v10(sm) -> list:
    """Migrate Plex Direct webhook URL ``/plex`` → ``/incoming`` and clean up
    per-server ``output.webhook_secret`` keys.

    The Plex Direct registration helper now defaults to the unified
    ``/api/webhooks/incoming`` endpoint (vendor auto-detected by the
    router). Earlier installs saved ``output.webhook_public_url`` ending
    in ``/api/webhooks/plex``. The legacy endpoint still works (it stays
    mounted), but the canonical URL going forward is ``/incoming`` and
    new registrations should land there. Rewrite stored URLs in place so
    the Servers UI shows the canonical path; the user clicks Re-register
    once to push it to plex.tv (the registration helper itself removes
    the legacy entry from the account on the same call).

    Also drop any ``output.webhook_secret`` keys — the per-server secret
    feature was removed; every Plex server in a multi-Plex install now
    shares the global ``webhook_secret``. Leaving the keys in place is
    harmless (auth ignores them) but cleaner to remove.

    Idempotent.
    """
    notes: list[str] = []
    media_servers = _list(sm.get("media_servers"))
    if not media_servers:
        return notes

    LEGACY_SUFFIX = "/api/webhooks/plex"
    NEW_SUFFIX = "/api/webhooks/incoming"

    changed = False
    cleaned_servers: list[dict[str, Any]] = []
    urls_rewritten: list[str] = []
    secrets_removed = 0

    for entry in media_servers:
        if not isinstance(entry, dict) or not isinstance(entry.get("output") or {}, dict):
            cleaned_servers.append(entry)
            continue
        target = dict(entry)
        output = dict(target.get("output") or {})

        url = _text(output.get("webhook_public_url"))
        if url.endswith(LEGACY_SUFFIX):
            output["webhook_public_url"] = url[: -len(LEGACY_SUFFIX)] + NEW_SUFFIX
            urls_rewritten.append(target.get("name") or target.get("id") or "<unnamed>")
            changed = True

        if "webhook_secret" in output:
            output.pop("webhook_secret", None)
            secrets_removed += 1
            changed = True

        target["output"] = output
        cleaned_servers.append(target)

    if changed:
        sm.apply_changes(updates={"media_servers": cleaned_servers})
        parts = []
        if urls_rewritten:
            parts.append(
                f"rewrote {len(urls_rewritten)} Plex Direct webhook URL(s) "
                f"({', '.join(urls_rewritten)}) from /plex → /incoming: "
                "click Re-register on each Plex card so plex.tv stores the new URL"
            )
        if secrets_removed:
            parts.append(f"removed {secrets_removed} per-server webhook_secret key(s) (feature retired)")
        notes.append("v10: " + "; ".join(parts))

    return notes


def _migrate_to_v11(sm) -> list:
    """Seed the new ``frame_reuse`` settings block with sane defaults.

    Cross-server frame reuse went from a hardcoded 10-min cache TTL to a
    user-configurable block (``enabled``, ``ttl_minutes``,
    ``max_cache_disk_mb``). Defaults are tuned for the realistic
    multi-server adoption pattern: a Plex webhook arrives, then Jellyfin
    is added later that day, then a Jellyfin webhook for the same file
    arrives an hour later. The 1-hour TTL plus 2 GB disk cap means that
    second webhook reuses frames without re-running FFmpeg.

    Idempotent — does nothing if the block already exists.
    """
    if sm.get("frame_reuse") is not None:
        return []

    sm.apply_changes(
        updates={
            "frame_reuse": {
                "enabled": True,
                "ttl_minutes": 60,
                "max_cache_disk_mb": 2048,
            }
        }
    )
    return [
        "v11: seeded frame_reuse defaults (enabled, ttl=60min, max_disk=2GB): tunable under Settings → Processing options"
    ]


def _migrate_to_v12(sm) -> list:
    """Rename legacy ``plex-default`` server id to a generated UUID.

    The v7 migration and the Setup Wizard both hard-coded the id
    ``"plex-default"`` for the first/only Plex server. Every other
    server (Jellyfin, Emby, or a second Plex added through the UI)
    gets a ``uuid.uuid4().hex`` id from ``POST /api/servers``. The
    resulting per-server webhook URLs diverged in shape:

        Plex:     /api/webhooks/server/plex-default
        Jellyfin: /api/webhooks/server/<server id>

    This migration renames the slug to a UUID so every install ends up
    with consistently-shaped ids, and rewrites the runtime references
    that point at the old value.

    Surfaces rewritten:

    * ``settings.json`` ``media_servers[*].id``
    * ``jobs.db`` ``jobs.server_id`` (per-job server pin)
    * ``schedules.json`` schedule entries
    * ``webhook_history.json`` history entries
    * ``plex_bundle_cache_plex-default.json`` filename (cache stays
      bound to the same logical server under its new id)

    Deliberately NOT rewritten:

    * ``output.webhook_public_url`` — left pointing at the old URL so
      the Plex status probe's stored-URL fallback still finds the
      live registration on plex.tv. The user clicks Re-register
      (already required by the earlier path migration) to push the
      new URL upstream; the register handler rewrites the path with
      the new UUID at that point.

    Idempotent — a re-run with no ``plex-default`` entry is a no-op.
    """
    media_servers = _list(sm.get("media_servers"))
    plex_default_idx = next(
        (i for i, e in enumerate(media_servers) if isinstance(e, dict) and e.get("id") == "plex-default"),
        None,
    )
    if plex_default_idx is None:
        return []

    new_id = uuid.uuid4().hex
    entry = dict(media_servers[plex_default_idx])
    entry["id"] = new_id
    media_servers[plex_default_idx] = entry
    sm.update({"media_servers": media_servers})

    config_dir = getattr(sm, "config_dir", None)
    if config_dir is None:
        logger.warning("v12: settings manager has no config_dir; skipping runtime-file rewrites")
        return [f"v12: renamed legacy 'plex-default' → {new_id} in settings.json (runtime files not rewritten)"]

    config_dir = Path(config_dir)
    runtime_notes: list[str] = []

    jobs_db = config_dir / "jobs.db"
    if jobs_db.exists():
        try:
            # closing(): a connection's own "with" commits but leaves it open.
            with closing(sqlite3.connect(str(jobs_db))) as conn:
                cur = conn.execute(
                    "UPDATE jobs SET server_id = ? WHERE server_id = 'plex-default'",
                    (new_id,),
                )
                conn.commit()
                if cur.rowcount:
                    runtime_notes.append(f"jobs.db: rewrote {cur.rowcount} rows")
        except Exception as exc:
            logger.warning(
                "v12: jobs.db rewrite failed ({}). The new server id is in settings.json but historical "
                "jobs still reference 'plex-default' and will show 'unknown server' in the Jobs view. "
                "To fix them, run: "
                "sqlite3 {} \"UPDATE jobs SET server_id = '{}' WHERE server_id = 'plex-default'\"",
                exc,
                jobs_db,
                new_id,
            )

    schedules_file = config_dir / "schedules.json"
    if schedules_file.exists():
        try:
            with open(schedules_file) as fh:
                data = json.load(fh)
            n = 0
            # schedules.json stores a MAPPING of id -> record; iterating it
            # directly walked the keys and rewrote nothing. Latent since v12
            # shipped — fixed here so an install still below v12 migrates
            # correctly (already-migrated ones are past the gate).
            for sched in _iter_schedule_records(data):
                if sched.get("server_id") == "plex-default":
                    sched["server_id"] = new_id
                    n += 1
            if n:
                # Atomic + backup. This write was dead code while the
                # key-iteration bug above kept ``n`` at 0; fixing that made it
                # live, and a truncating open(..., "w") here would risk losing
                # every schedule to a disk-full mid-dump (see v14's note).
                from .utils import atomic_json_save_with_backup

                atomic_json_save_with_backup(str(schedules_file), data)
                runtime_notes.append(f"schedules.json: rewrote {n} entries")
        except Exception as exc:
            logger.warning(
                "v12: schedules.json rewrite failed ({}). Scheduled scans pinned to the old id won't fire.", exc
            )

    webhook_history = config_dir / "webhook_history.json"
    if webhook_history.exists():
        try:
            with open(webhook_history) as fh:
                history = json.load(fh)
            n = 0
            if isinstance(history, list):
                for h in history:
                    if isinstance(h, dict) and h.get("server_id") == "plex-default":
                        h["server_id"] = new_id
                        n += 1
            if n:
                from .utils import atomic_json_save_with_backup

                atomic_json_save_with_backup(str(webhook_history), history)
                runtime_notes.append(f"webhook_history.json: rewrote {n} entries")
        except Exception as exc:
            logger.warning(
                "v12: webhook_history.json rewrite failed ({}). Old entries display 'unknown server' but new ones are fine.",
                exc,
            )

    old_cache = config_dir / "plex_bundle_cache_plex-default.json"
    new_cache = config_dir / f"plex_bundle_cache_{new_id}.json"
    if old_cache.exists():
        try:
            old_cache.rename(new_cache)
            runtime_notes.append("plex_bundle_cache: renamed")
        except Exception as exc:
            logger.warning(
                "v12: plex_bundle_cache rename failed ({}). Cache will be regenerated on next scan: non-fatal.",
                exc,
            )

    detail = "; ".join(runtime_notes) if runtime_notes else "no runtime references to rewrite"
    return [f"v12: renamed legacy 'plex-default' → {new_id} ({detail})"]


def _migrate_to_v13(sm) -> list:
    """Align per-server ``output.frame_interval`` with the global ``thumbnail_interval``.

    Pre-fix builds initialised ``media_servers[i].output.frame_interval`` at
    server-create time and never updated it when the user later changed the
    global ``thumbnail_interval``. Additionally, Jellyfin/Emby entries added
    before this fix often had ``output.frame_interval`` missing entirely; the
    six read sites then fell back to a hardcoded ``10`` regardless of the
    user's chosen value, producing BIF previews whose declared multiplier
    disagreed with the FFmpeg extraction cadence (issue #238).

    This migration walks every server, writes ``output.frame_interval`` to
    match the current global, and reports how many entries it touched. PR
    #240's post-save propagation keeps the values aligned going forward; this
    one-shot heals everyone who upgraded with stale or missing values without
    requiring them to re-save settings.

    Idempotent — a re-run with already-aligned entries is a no-op (no notes).
    """
    global_interval = sm.get("thumbnail_interval") or sm.get("plex_bif_frame_interval")
    if not isinstance(global_interval, int) or global_interval <= 0:
        # No global to align to (very-old install with neither key set); leave
        # entries as-is so the read-side fallback to the documented default
        # picks up.
        return []

    media_servers = sm.get("media_servers") or []
    if not isinstance(media_servers, list):
        return []

    updated: list = []
    drift_count = 0
    for entry in media_servers:
        if isinstance(entry, dict) and isinstance(entry.get("output") or {}, dict):
            output = dict(entry.get("output") or {})
            if output.get("frame_interval") != global_interval:
                output["frame_interval"] = global_interval
                entry = {**entry, "output": output}
                drift_count += 1
        updated.append(entry)

    if drift_count:
        sm.update({"media_servers": updated})
        return [
            f"v13: aligned {drift_count} server(s) output.frame_interval to global thumbnail_interval={global_interval}"
        ]
    return []


def _iter_schedule_records(data) -> list:
    """Return the schedule records from ``schedules.json``, whatever its shape.

    ``ScheduleManager._save_schedules`` persists
    ``{"schedules": {<id>: <record>}}`` — a **mapping**, not a list, and
    ``_load_schedules`` reads it back with ``.items()``. Iterating
    ``data["schedules"]`` directly therefore walks the *keys* (plain
    strings), every ``isinstance(row, dict)`` guard fails, and the
    migration silently rewrites nothing. v12's ``server_id`` rewrite
    shipped with exactly that bug; this helper exists so no future
    migration repeats it.

    Legacy/hand-written files may still hold a list, so both are accepted.
    Records are returned by reference — mutate them and re-dump ``data``.
    """
    raw = data.get("schedules") if isinstance(data, dict) else None
    if isinstance(raw, dict):
        rows = list(raw.values())
    elif isinstance(raw, list):
        rows = raw
    else:
        return []
    return [row for row in rows if isinstance(row, dict)]


def _migrate_to_v14(sm) -> list:
    """Unpin Recently Added schedules still carrying the old ``priority: 2`` seed.

    Issue #285 added a global "Incoming job priority" (default High) that
    Recently Added sweeps inherit — but only when the schedule stores
    ``priority: null``. Every schedule written by a pre-#285 UI has an
    explicit ``2``, because the modal seeded ``'2'`` on open and posted
    ``parseInt(value, 10) || 2`` on save. There was no way to express "no
    pin", so a 2 recorded before this release carries no user intent: it
    is the absence of a choice, not a choice of Normal. Without this
    migration every existing install would have to hand-edit each sweep
    before the feature did anything for them.

    Deliberately narrow:

    * Only ``config.job_type == "recently_added"``. A full-library
      schedule runs at Normal whether pinned or not, so rewriting it
      would churn the file for no behaviour change — and would wrongly
      drop a pin the user might later rely on.
    * Only an exact ``2``. High (1) and Low (3) can only have come from
      a deliberate pick, so they survive untouched.
    * Runs once, gated on ``_schema_version``. Someone who re-pins a
      sweep to Normal *after* upgrading has made a real choice, and the
      next boot must not undo it.

    Idempotent — a re-run against already-unpinned schedules is a no-op
    (no notes).

    Raises:
        _StepUnfinished: schedules.json couldn't be read or written.
    """
    config_dir = getattr(sm, "config_dir", None)
    if not config_dir:
        return []
    schedules_file = Path(config_dir) / "schedules.json"
    if not schedules_file.exists():
        return []

    try:
        with open(schedules_file) as fh:
            data = json.load(fh)
    except Exception as exc:
        # Broad on purpose: _migrate_schema runs unguarded from create_app,
        # so anything escaping here aborts startup for a cosmetic rewrite.
        logger.error(
            "v14: could not read schedules.json ({}). Recently Added schedules keep their "
            "existing Normal priority: set Job Priority to 'Default (from Settings)' on each "
            "one if you want them to follow the Incoming job priority setting. Retried on "
            "the next start.",
            exc,
        )
        raise _StepUnfinished from exc

    unpinned = 0
    for sched in _iter_schedule_records(data):
        config = sched.get("config")
        job_type = config.get("job_type") if isinstance(config, dict) else None
        if job_type == "recently_added" and sched.get("priority") == 2:
            sched["priority"] = None
            unpinned += 1

    if not unpinned:
        return []

    try:
        # Atomic + backup, same as ScheduleManager._save_schedules. A plain
        # open(..., "w") truncates first, so a disk-full or container kill
        # mid-dump leaves a partial file and the next boot loads ZERO
        # schedules — losing every schedule to make a cosmetic priority edit.
        from .utils import atomic_json_save_with_backup

        atomic_json_save_with_backup(str(schedules_file), data)
    except Exception as exc:
        logger.error(
            "v14: could not write schedules.json ({}). Your Recently Added schedules were NOT "
            "changed and may not follow the Incoming job priority setting; a timestamped backup "
            "of the previous file sits next to it as schedules.json.<timestamp>.bak. This will "
            "be retried on the next start.",
            exc,
        )
        raise _StepUnfinished from exc

    return [f"v14: unpinned {unpinned} Recently Added schedule(s) so they inherit incoming_job_priority (#285)"]


def _migrate_to_v15(sm) -> list:
    """Seed the Intro & Credits global block and a disabled per-server block.

    The feature is off until enabled per server, so this migration is purely additive: it seeds
    ``markers`` (global detection settings) when absent, and adds a disabled ``markers`` block to
    any ``media_servers`` entry that doesn't already have one (e.g. added by an earlier partial
    upgrade or hand-edited settings.json). No ``_USER_FACING_NOTES[15]`` entry: no extra note, but the
    standard "Settings migrated" card still appears when this returns notes; Intro & Credits stays off
    everywhere until they turn it on.

    Idempotent — a re-run against an already-migrated install returns no notes.
    """
    from .markers.settings import DEFAULT_GLOBAL_MARKERS, default_server_markers

    notes: list[str] = []
    if not isinstance(sm.get("markers"), dict):
        sm.apply_changes(updates={"markers": copy.deepcopy(DEFAULT_GLOBAL_MARKERS)})
        notes.append("v15: seeded Intro & Credits defaults (off until enabled per server)")

    media_servers = sm.get("media_servers") or []
    if not isinstance(media_servers, list):
        return notes

    updated: list = []
    added = 0
    for entry in media_servers:
        if isinstance(entry, dict) and not isinstance(entry.get("markers"), dict):
            entry = {**entry, "markers": default_server_markers(str(entry.get("type") or "").lower())}
            added += 1
        updated.append(entry)
    if added:
        sm.update({"media_servers": updated})
        notes.append(f"v15: added a disabled Intro & Credits block to {added} server(s)")
    return notes


def _migrate_to_v16(sm) -> list:
    """Drop ``markers.publish_when``.

    The "Publish when" High/Medium choice is gone: every decision is made at Medium's rules,
    where one source that checks the file itself may decide alone. High was the
    default and almost nobody chose it, and it left most of a library in Needs review, so the stored key carries no
    choice worth keeping. A settings.json that still has it reads fine without this step (``validate_global`` drops
    it); the step only tidies it away.

    Runs once, gated on ``_schema_version``.

    Returns:
        A note when the stored rule was High: only then do decisions change. (Every block v15 seeded or a save wrote
        before this step has the key; one v15 seeds in the same boot doesn't, and gets no note.)
    """
    markers = sm.get("markers")
    if not isinstance(markers, dict) or "publish_when" not in markers:
        return []
    kept = {key: value for key, value in markers.items() if key != "publish_when"}
    sm.apply_changes(updates={"markers": kept})
    if markers["publish_when"] != "high":
        return []
    return ["v16: removed the Intro & Credits publish rule High; every file is decided at Medium's rules now"]


def _had_workers_before_groups(settings: dict[str, Any]) -> bool:
    """v19's "has workers" for a file without worker groups, counted as v19 has always counted it.

    Unlike the groups built from such a file, an enabled GPU with no saved count reads as none.
    """
    if "worker_groups" in settings:
        return validate_processing_thread_totals(settings)[0]
    gpu_config = usable_gpu_config(settings)
    if gpu_config:
        gpu = sum(_int_setting(e.get("workers", 0), 0) for e in gpu_config if e.get("enabled", True))
    else:
        gpu = get_setting(settings, "gpu_threads", 1, int)
    return bool(gpu) or bool(get_setting(settings, "cpu_threads", 1, int))


def _migrate_to_v19(sm) -> list:
    """Remove a zero-workers auto-pause flag the settings no longer match.

    Earlier releases paused processing on a settings save that left no workers and flagged the pause. The flag means
    "paused and no workers": one that doesn't match (a ``settings.json.bak`` restored next to a pause of the user's, or
    to no pause at all) is removed, because v21 lifts a flagged pause and must leave the user's own. "No workers" is
    ``_had_workers_before_groups``.

    A pause with no flag stays as it is: a flag inferred here would make v21 mistake the user's own pause for a proven
    auto-pause.

    Returns:
        A note when the flag was removed.
    """
    from .web.settings_manager import AUTO_PAUSED_KEY

    if sm.get(AUTO_PAUSED_KEY) is not True:
        return []
    if sm.processing_paused and not _had_workers_before_groups(sm.get_all()):
        return []
    sm.apply_changes(deletes=[AUTO_PAUSED_KEY])
    return ["v19: removed a no-workers auto-pause flag the settings no longer match"]


def _migrate_to_v20(sm) -> list:
    """Tell an install with Intro & Credits on that the Needs review list is gone.

    Needs review is gone: every marker type ends decided or with nothing found. Existing rows are decided again on
    the next manual or scheduled Intro & Credits job. Until then the old row reads as nothing found
    (``store_rows.decision_status``).

    Runs once, gated on ``_schema_version``.

    Returns:
        One note when a server has Intro & Credits turned on (only such an install can hold Needs review files):
        nothing in the settings changes, but a user-facing note only surfaces for a step that returns one
        (``_migrate_schema._run``), and the dashboard tells the user where their Needs review files went. No note
        otherwise (every install has a ``markers`` block since v15, so the block alone says nothing).
    """
    if not _intro_credits_on_any_server(sm):
        return []
    return [
        "v20: removed Needs review; run an Intro & Credits job, by hand or on a schedule, to decide those files again"
    ]


def _detect_gpus_for_upgrade(lost: str) -> list[dict] | None:
    """The app's detected GPUs; None, with ``lost`` as a warning, when the check doesn't finish twice."""
    try:
        from .gpu.cache import ensure_gpu_cache, gpu_check_problem, rescan_gpu_cache

        gpus = ensure_gpu_cache()
        if gpu_check_problem():  # the first try has often read a slow disk by now
            gpus = rescan_gpu_cache()
        problem = gpu_check_problem()
    except Exception as exc:
        gpus, problem = [], f"{type(exc).__name__}: {exc}"
    if problem:
        logger.warning("{} ({})", lost, problem)
        return None
    return gpus


def _migrate_to_v21(sm) -> list[str]:
    """Introduce authoritative worker groups and separately owned global pauses."""
    from .quiet_hours import migrate_quiet_hours
    from .web.scheduler import is_now_in_any_quiet_window
    from .worker_groups import groups_from_legacy, validate_worker_groups

    stored = sm.get_all()
    notes = ["v21: migrated worker groups and preserved independently owned pauses"]
    if "worker_groups" in stored:
        groups = validate_worker_groups(stored["worker_groups"])
    else:
        # Only a finished install ran on the old auto-include rule; a fresh one picks its GPUs in setup.
        detected = _detect_gpus_for_upgrade(_NO_GROUP_FOR_GPU) if stored.get("setup_complete") else []
        if detected is None:
            notes.append(_NO_GROUP_FOR_GPU)
        detected = [gpu for gpu in detected or [] if gpu.get("status") != "failed"]
        gpu_config = _list(stored.get("gpu_config"))
        groups = groups_from_legacy({**stored, "gpu_config": gpu_config}, detected)
        configured = {str(e["device"]) for e in gpu_config if isinstance(e, dict) and e.get("device")}
        added = sorted({str(g["device"]) for g in detected if g.get("device")} - configured)
        if added:
            notes.append(
                f"v21: added a 1-worker group for detected GPU(s) the old release also used: {', '.join(added)}"
            )
    reasons = stored.get("processing_pause_reasons")
    ambiguous_pause = reasons is None and stored.get("processing_paused") and not stored.get("processing_auto_paused")
    quiet_hours = migrate_quiet_hours(stored["quiet_hours"]) if "quiet_hours" in stored else None
    # 4.4.2 saved a quiet-hours pause as a bare processing_paused=True and the window end cleared any pause, so an
    # ambiguous pause inside an active window belongs to quiet hours; as "manual" it would never lift.
    quiet_hours_pause = bool(ambiguous_pause and quiet_hours and is_now_in_any_quiet_window(quiet_hours))
    if not isinstance(reasons, list):
        reasons = (["quiet_hours"] if quiet_hours_pause else ["manual"]) if ambiguous_pause else []
    reasons = sorted({"manual", "quiet_hours"} & {reason for reason in reasons if isinstance(reason, str)})
    updates: dict[str, Any] = {
        "worker_groups": groups,
        "worker_groups_revision": sm.worker_groups_revision,
        "processing_pause_reasons": reasons,
        "processing_paused": bool(reasons),
    }
    if quiet_hours is not None:
        updates["quiet_hours"] = quiet_hours
    if ambiguous_pause and not quiet_hours_pause:
        updates["processing_pause_preserved"] = True
    sm.apply_changes(updates=updates, deletes=["processing_auto_paused"])
    return notes


def _migrate_to_v22(sm) -> list[str]:
    """Give every worker group a member list: each v21 group becomes one group with one member.

    Ids, names, hours, counts and job types are kept, and each member is ``m1``, so live worker ownership and the
    dashboard are unchanged. The revision moves on so an editor left open across the upgrade reloads instead of
    saving the old shape over the new one.
    """
    from .worker_groups import validate_worker_groups

    stored = sm.get_all()
    saved = stored.get("worker_groups")
    # Member lists already (v21 just wrote them): validating its own output again would refuse a device whose only job
    # types this version doesn't know.
    if saved is None or all(isinstance(group, dict) and "members" in group for group in saved):
        return []
    groups = validate_worker_groups(saved)
    if groups == stored["worker_groups"]:
        return []
    sm.apply_changes(updates={"worker_groups": groups, "worker_groups_revision": sm.worker_groups_revision + 1})
    return ["v22: worker groups now hold devices; every existing group kept its device, count, jobs and hours"]


def _migrate_to_v23(sm) -> list[str]:
    """Delete ``max_concurrent_jobs``: the worker groups decide how much runs at once.

    A job now holds a fixed start-up slot only until its files are submitted, so the old cap has nothing to bound.
    Also drops the unread :data:`DECIDE_AGAIN_KEY` that earlier dev builds of v16-v20 left behind.
    """
    stored = sm.get_all()
    stale = [key for key in ("max_concurrent_jobs", DECIDE_AGAIN_KEY) if key in stored]
    if stale:
        sm.apply_changes(deletes=stale)
    if "max_concurrent_jobs" not in stale:
        return []
    return ["v23: removed the Max concurrent jobs setting; workers now decide how much runs at once"]


def _migrate_to_v24(sm) -> list[str]:
    """Move every Plex helper's address and key into a ``nodes`` record and point the server at it.

    ``markers.plex.agent`` was ``{"enabled", "url", "token"}`` per Plex server; it becomes ``{"enabled", "node_id"}``
    (the address and key now live only on the node record). Servers that share one helper (same address and key)
    share one node. The node is on when a switched-on server had the helper switched on, whatever Intro & Credits
    says: chapter thumbnails went through a switched-on helper with Intro & Credits off. A helper switched off
    everywhere, or used only by switched-off servers (never contacted before the upgrade), becomes a node turned off,
    so it is never checked or reported offline; the server keeps its helper switch for when it is switched on again.

    A helper that can't be moved keeps its own switch with ``"node_id": None``: an address with no key, or an address
    that isn't a valid http(s) one (logged). Switched on, its server is refused with "no node" until one is chosen;
    before the upgrade nothing was written through it either, and it never falls back to this app's own copy of the
    Plex database. A block with no address used this app's own copy before, so it gets ``"enabled": False``.

    Rolling back to a build from before nodes means restoring the settings it wrote: that build refuses a v24 file
    (``SchemaDowngradeError``), and the copy :func:`_backup_settings_before_migrating` takes before migrating
    (``settings.json.pre-v<N>.bak`` beside settings.json) still has the helper's address and key.

    Calling it twice changes nothing: a block that already has ``node_id`` keeps it (any ``url``/``token`` beside it
    is dropped), and a helper already on the nodes list (same address and key) is reused. Settings already at v24
    never run it again, so an install whose earlier build of this migration kept ``url``/``token`` beside
    ``node_id`` keeps them until it restores the backup taken before that upgrade (``settings.json.pre-v<N>.bak``)
    and upgrades again. 5.2.0 to 5.2.3 wrote v24 with this same step, which leaves no ``url``/``token``: only a dev
    build from before them could leave them beside ``node_id``.
    """
    from .nodes.settings import NAME_MAX_LEN, default_record, name_key, normalise_url, visible_name

    stored = sm.get_all()
    servers = stored.get("media_servers")
    if not isinstance(servers, list):
        return []
    nodes = copy.deepcopy([n for n in _list(stored.get("nodes")) if isinstance(n, dict)])
    by_address = {(normalise_url(n.get("url"))[0], str(n.get("key") or "")): n for n in nodes}
    names = {name_key(str(n.get("name") or "").strip()) for n in nodes}
    servers_out = copy.deepcopy(servers)
    changed = created = 0
    nodes_changed = False
    for entry in servers_out:
        if not isinstance(entry, dict) or str(entry.get("type") or "").lower() != "plex":
            continue
        markers = entry.get("markers")
        plex = markers.get("plex") if isinstance(markers, dict) else None
        agent = plex.get("agent") if isinstance(plex, dict) else None
        if not isinstance(agent, dict) or ("url" not in agent and "token" not in agent):
            continue
        changed += 1
        raw_url = agent.pop("url", None)
        token = str(agent.pop("token", None) or "").strip()
        if "node_id" in agent:
            continue
        enabled = bool(agent.get("enabled"))
        has_address = bool(str(raw_url or "").strip())
        url = normalise_url(raw_url)[0] if has_address else None
        if not (url and token):
            if has_address and url is None:
                logger.warning(
                    "The Plex helper address of {} isn't a valid http(s) address, so it wasn't moved to the Nodes "
                    "page. Add it there as a Plex database node and choose it in that server's Edit → Connection.",
                    str(entry.get("name") or "a Plex server"),
                )
            agent.update({"enabled": enabled and has_address, "node_id": None})
            continue
        node_on = enabled and bool(entry.get("enabled", True))
        node = by_address.get((url, token))
        if node is None:
            # A server's name takes any text; a node's name follows the Nodes page's rules, or every later save of
            # the node (the registry's record of the id the node reports included) is refused.
            name = _helper_node_name(visible_name(str(entry.get("name") or "")) or "Plex", names, NAME_MAX_LEN)
            names.add(name_key(name))
            node = default_record(name=name, url=url, key=token, enabled=node_on)
            nodes.append(node)
            by_address[(url, token)] = node
            created += 1
        elif node_on and not node.get("enabled"):
            node["enabled"] = nodes_changed = True
        agent.update({"enabled": enabled, "node_id": node["id"]})
    if not changed:
        return []
    updates: dict[str, Any] = {"media_servers": servers_out}
    if created or nodes_changed:
        updates["nodes"] = nodes
        updates["nodes_revision"] = sm.nodes_revision + 1
    sm.apply_changes(updates=updates)
    if not created:
        return []
    return [f"v24: moved {created} Plex helper(s) to the nodes list"]


def _helper_node_name(server_name: str, taken: set[str], limit: int) -> str:
    """``Plex helper (<server name>)``, numbered when taken, with the server name cut so it fits ``limit``.

    Args:
        server_name: The Plex server's name, with what a node's name can't hold taken out.
        taken: The names already used, as ``nodes.settings.name_key`` compares them.
        limit: The longest name a node may have.
    """
    from .nodes.settings import name_key

    suffix = 1
    while True:
        tail = f") {suffix}" if suffix > 1 else ")"
        room = limit - len("Plex helper (") - len(tail)
        short = server_name if len(server_name) <= room else server_name[: room - 1].rstrip() + "…"
        name = f"Plex helper ({short}{tail}"
        if name_key(name) not in taken:
            return name
        suffix += 1


def _intro_credits_on_any_server(sm) -> bool:
    """Whether a configured server has Intro & Credits turned on (``media_servers[].markers.enabled``)."""
    servers = sm.get("media_servers")
    if not isinstance(servers, list):
        return False
    return any(
        isinstance(entry, dict) and isinstance(entry.get("markers"), dict) and bool(entry["markers"].get("enabled"))
        for entry in servers
    )


# =========================================================================
# Helper: build gpu_config from legacy GPU env vars
# =========================================================================


def _gpu_entry(gpu: dict, *, enabled: bool, workers: int, ffmpeg_threads: int) -> dict[str, Any]:
    """A ``gpu_config`` entry for a detected GPU."""
    return {
        "device": gpu["device"],
        "name": gpu["name"],
        "type": gpu["type"],
        "enabled": enabled,
        "workers": workers,
        "ffmpeg_threads": ffmpeg_threads,
    }


def _build_gpu_config_from_env(notes: list[str] | None = None) -> list[dict[str, Any]] | None:
    """Build gpu_config list from legacy GPU env vars.

    Reads GPU_THREADS, GPU_SELECTION, and FFMPEG_THREADS from the
    environment and creates a gpu_config structure.  Returns None if
    no GPU env vars are set.  ``notes`` gets a line for the upgrade card
    when the GPUs couldn't be detected, so the worker count is lost.
    """
    gpu_threads_str = os.environ.get("GPU_THREADS", "").strip()
    gpu_selection_str = os.environ.get("GPU_SELECTION", "").strip()
    ffmpeg_threads_str = os.environ.get("FFMPEG_THREADS", "").strip()

    if not gpu_threads_str and not gpu_selection_str and not ffmpeg_threads_str:
        return None

    try:
        gpu_threads = int(gpu_threads_str) if gpu_threads_str else 1
        ffmpeg_threads = int(ffmpeg_threads_str) if ffmpeg_threads_str else 2
    except (ValueError, TypeError):
        logger.warning(
            "The legacy GPU_THREADS ({!r}) or FFMPEG_THREADS ({!r}) environment variable wasn't a valid number. "
            "Falling back to defaults (1 GPU worker, 2 ffmpeg threads). "
            "Open Settings → Processing options → GPU device tuning after startup and configure the values you actually want.",
            gpu_threads_str,
            ffmpeg_threads_str,
        )
        gpu_threads = 1
        ffmpeg_threads = 2
    ffmpeg_threads = _clamp_seeded("ffmpeg_threads", ffmpeg_threads, "The FFMPEG_THREADS environment variable")

    detected = _detect_gpus_for_upgrade(_OLD_GPU_SETTINGS_LOST)
    if detected is None and gpu_threads > 0 and notes is not None:
        notes.append(_OLD_GPU_SETTINGS_LOST)
    if not detected:
        return []

    if gpu_selection_str.lower() in ("all", ""):
        enabled_indices = set(range(len(detected)))
    else:
        try:
            enabled_indices = {int(x.strip()) for x in gpu_selection_str.split(",") if x.strip()}
        except ValueError:
            enabled_indices = set(range(len(detected)))

    enabled_indices &= set(range(len(detected)))
    if not enabled_indices:
        enabled_indices = set(range(len(detected)))

    shares = iter(split_workers(gpu_threads, len(enabled_indices)))
    gpu_config = []
    for i, gpu in enumerate(detected):
        is_enabled = i in enabled_indices
        workers = next(shares) if is_enabled else 0
        gpu_config.append(
            _gpu_entry(gpu, enabled=is_enabled and gpu_threads > 0, workers=workers, ffmpeg_threads=ffmpeg_threads)
        )

    return gpu_config


# =========================================================================
# Helper: build path_mappings from legacy env vars
# =========================================================================


def _build_path_mappings_from_env() -> list[dict[str, Any]] | None:
    """Build path_mappings list from legacy path mapping env vars.

    Returns None unless both variables are set. Seeding runs once, so a setup the variables can't express is warned
    about here.
    """
    plex_str = os.environ.get("PLEX_VIDEOS_PATH_MAPPING", "").strip()
    local_str = os.environ.get("PLEX_LOCAL_VIDEOS_PATH_MAPPING", "").strip()

    if not plex_str and not local_str:
        return None
    if not plex_str or not local_str:
        logger.warning(
            "Only one of PLEX_VIDEOS_PATH_MAPPING and PLEX_LOCAL_VIDEOS_PATH_MAPPING is set, so no path mapping was "
            "saved. Add it in the server's path mappings on the Servers page."
        )
        return None
    if path_mapping_counts_differ(plex_str, local_str):
        logger.warning(
            "PLEX_VIDEOS_PATH_MAPPING and PLEX_LOCAL_VIDEOS_PATH_MAPPING hold a different number of paths, so only "
            "the first of each was saved. Add the others in the server's path mappings on the Servers page."
        )
    return legacy_settings_to_path_mappings(plex_str, local_str) or None


def _migrate_to_v25(sm) -> list[str]:
    """Record each feature's current results version so an upgrade redoes nothing by itself.

    Every feature gets ``{"seen": <current version>, "since": <now>, "offer": None, "redone": None}`` in
    ``results_versions``. Intro & Credits is ``"pending"`` instead when markers.db (never created here) holds a credit
    text or season audio answer an earlier version made on a file with an unlocked marker of that type, so the
    user is offered a redo of just those. An unreadable or missing markers.db offers nothing. A fresh install has
    nothing to offer.

    An entry that is already readable is kept, so a retry boot or a second call changes nothing. Returns no notes:
    the offer reaches the user through its own bell card, not the "Settings migrated" card.
    """
    from .markers.store import markers_db_file
    from .markers.versions import count_files_with_older_answers
    from .results_versions.state import seed_missing_entries

    def _is_pending(feature: str) -> bool:
        if feature != "intro_credits":
            return False
        return bool(count_files_with_older_answers(markers_db_file(str(sm.config_dir))))

    seed_missing_entries(sm, _is_pending)
    return []


def _copy_signed_in_plex_token(sm, servers: list) -> bool:
    """Give the Plex server in ``servers`` the flat ``plex_token`` when it was saved with no token.

    "Sign in with Plex" in Setup saved the server without the token it had just signed in with. Only the first Plex
    entry (the one the flat keys stand for) can get it, never a new entry, and not one at another address than a flat
    ``plex_url`` names. Setup saves no flat address, so none means the token is this server's.

    Returns:
        True when the token was copied into ``servers``.
    """
    token = sm.get("plex_token")
    entry = next(
        (s for s in servers if isinstance(s, dict) and str(s.get("type") or "").strip().lower() == "plex"), None
    )
    if not token or not isinstance(token, str) or entry is None:
        return False
    auth = entry.get("auth") or {}
    url = _text(entry.get("url")).strip().rstrip("/")
    flat_url = _text(sm.get("plex_url")).strip().rstrip("/")
    if not isinstance(auth, dict) or auth.get("token") or not url or (flat_url and flat_url != url):
        return False
    entry["auth"] = {**auth, "method": "token", "token": token}
    logger.info("Saved the Plex sign-in token on the Plex server, which had none.")
    return True


def _migrate_to_v26(sm) -> list[str]:
    """Switch off Plex photo libraries, whose Previews switch did nothing until now.

    Plex servers were saved with them on, so leaving them on would start previews for every video in them.
    A library with no ``enabled`` value counts as on.
    """
    servers = copy.deepcopy(sm.get("media_servers"))
    if not isinstance(servers, list):
        return []
    switched = 0
    for server in servers:
        if not isinstance(server, dict) or str(server.get("type") or "").strip().lower() != "plex":
            continue
        libraries = server.get("libraries")
        for lib in libraries if isinstance(libraries, list) else []:
            if isinstance(lib, dict) and lib.get("kind") == "photo" and lib.get("enabled", True):
                lib["enabled"] = False
                switched += 1
    if not switched:
        return []
    sm.apply_changes(updates={"media_servers": servers})
    return [f"v26: switched off {switched} Plex photo library(ies)"]


def _migrate_to_v27(sm) -> list[str]:
    """Repair a Plex server saved without its sign-in token (:func:`_copy_signed_in_plex_token`).

    A step of its own so that installs already at schema 26 get it too.
    """
    servers = copy.deepcopy(sm.get("media_servers"))
    if not isinstance(servers, list) or not _copy_signed_in_plex_token(sm, servers):
        return []
    sm.apply_changes(updates={"media_servers": servers})
    return ["v27: saved the Plex sign-in token on the Plex server"]


def _migrate_to_v28(sm) -> list[str]:
    """Delete stored settings that nothing reads any more.

    From every server: ``output.width`` (previews are always ``PREVIEW_WIDTH`` pixels wide),
    ``output.webhook_enabled`` and ``output.frame_interval`` (every server uses ``thumbnail_interval``). From the top
    level: the flat single-server settings (``_delete_flat_plex_keys``), the old ``plex_bif_frame_interval``,
    ``media_path``, ``plex_name`` (the server's own ``name`` holds it) and ``ffmpeg_threads`` (each GPU has its own
    in ``gpu_config``).

    Saved jobs older versions wrote are converted to what this version reads (``_convert_old_job_rows``).

    Returns:
        A note for each change worth logging; a ``_CardNote`` is one the upgrade card shows.

    Raises:
        _StepUnfinished: The job database couldn't be changed.
    """
    notes: list[str] = []
    _delete_flat_plex_keys(sm, notes)
    _keep_one_interval(sm, notes)
    _drop_unread_server_settings(sm, notes)
    unread = [key for key in ("media_path", "plex_name", "ffmpeg_threads") if sm.get(key) is not None]
    if unread:
        sm.apply_changes(deletes=unread)
        notes.append(f"v28: removed unused settings ({', '.join(unread)})")
    _convert_old_job_rows(sm, notes)
    return notes


# Job sources that got another name.
_RENAMED_JOB_SOURCES = {"scheduled": "schedule"}
_CHAPTER_STATUS_BUCKETS = {"published_chapters_failed": "failed", "published_pending_chapters": "incomplete"}


def _convert_old_job_rows(sm, notes: list[str]) -> None:
    """Rewrite the saved jobs only older versions wrote, so nothing else has to read their shapes. No row is deleted.

    * A retry attempt flagged ``is_retry_attempt`` + ``parent_chain_id`` becomes a retry (``is_retry`` +
      ``parent_job_id``) of that job. One still pending or running is marked failed first: as a retry it would be
      started again. One whose job is gone stays as an ordinary finished job.
    * A paused job with no list of who paused it gets one.
    * A renamed job source gets its new name.
    * A server's chapter failures that were only counted by status get their ``chapter_counts``.

    Raises:
        _StepUnfinished: The database couldn't be read or written.
    """
    database = Path(sm.config_dir) / "jobs.db"
    if not database.exists():
        return
    changed = 0
    try:
        # closing(): a connection's own "with" commits but leaves it open.
        with closing(sqlite3.connect(str(database), timeout=30)) as conn, conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, status, paused, error, completed_at, config_json, publishers_json FROM jobs"
            ).fetchall()
            known = {row["id"] for row in rows}
            for row in rows:
                updates = _converted_job_row(dict(row), known)
                if updates:
                    columns = ", ".join(f"{column} = ?" for column in updates)
                    conn.execute(f"UPDATE jobs SET {columns} WHERE id = ?", (*updates.values(), row["id"]))
                    changed += 1
    except sqlite3.Error as exc:
        logger.warning(
            "Couldn't update the saved jobs in {} ({}: {}). Trying again at the next start.",
            database,
            type(exc).__name__,
            exc,
        )
        raise _StepUnfinished(notes) from exc
    if changed:
        notes.append(f"v28: converted {changed} saved job(s) an older version wrote")


def _json_or_none(blob: Any) -> Any:
    try:
        return json.loads(blob or "")
    except (TypeError, ValueError):
        return None


def _converted_job_row(row: dict, known_ids: set[str]) -> dict:
    """The columns of one ``jobs`` row to write; empty when the row is already current or can't be read."""
    updates: dict[str, Any] = {}
    status = row["status"]
    config = _json_or_none(row["config_json"])
    if isinstance(config, dict):
        before = dict(config)
        if "is_retry_attempt" in config or "parent_chain_id" in config:
            was_attempt = config.pop("is_retry_attempt", False)
            parent = config.pop("parent_chain_id", None)
            if was_attempt:
                if status in ("pending", "running"):
                    status = updates["status"] = "failed"
                    updates["error"] = "This retry was interrupted by a restart before the upgrade."
                    updates["completed_at"] = datetime.now(UTC).isoformat()
                    updates["paused"] = 0
                if isinstance(parent, str) and parent in known_ids:
                    config["is_retry"] = True
                    config["parent_job_id"] = parent
        if row["paused"] and status in ("pending", "running") and not isinstance(config.get("pause_reasons"), list):
            config["pause_reasons"] = ["schedule" if config.get("paused_by_schedule") else "manual"]
        source = config.get("source")
        if isinstance(source, str) and source in _RENAMED_JOB_SOURCES:
            config["source"] = _RENAMED_JOB_SOURCES[source]
        if config != before:
            updates["config_json"] = json.dumps(config)

    publishers = _json_or_none(row["publishers_json"])
    if isinstance(publishers, list):
        counted = False
        for publisher in publishers:
            if not isinstance(publisher, dict) or publisher.get("chapter_counts"):
                continue
            counts = publisher.get("counts")
            if not isinstance(counts, dict):
                continue
            buckets = {bucket: counts[key] for key, bucket in _CHAPTER_STATUS_BUCKETS.items() if counts.get(key)}
            if buckets:
                publisher["chapter_counts"] = buckets
                counted = True
        if counted:
            updates["publishers_json"] = json.dumps(publishers)
    return updates


# The single-server settings the ``media_servers`` entries replace.
_FLAT_PLEX_KEYS = ("plex_url", "plex_token", "plex_timeout", "selected_libraries", "plex_libraries", "plex_library_ids")

_RULES_NOT_ON_A_SERVER = _CardNote(
    "Folder mappings and excluded paths that were saved outside any server are gone; nothing used them. Add them to "
    "each server on the Servers page if you need them. The copy of settings.json taken before this upgrade still has "
    "them."
)
_SET_THE_PLEX_FOLDER = _CardNote(
    "The saved Plex config folder was for another address than your Plex server, so it wasn't copied to that server. "
    "Set it for that server on the Servers page."
)
_SIGN_IN_AGAIN = _CardNote(
    "The saved Plex sign-in was for another address than your Plex server, so it wasn't copied to that server. "
    "Sign in to Plex again for it on the Servers page."
)


def _delete_flat_plex_keys(sm, notes: list[str]) -> None:
    """Delete the top-level ``plex_*``, library and path settings.

    First, what only they say is saved where it is read now: a finished setup gets ``setup_complete`` (an install that
    stored a Plex address and token was finished, and without the flag losing them would leave the app open with no
    sign-in), the sign-in token goes onto a Plex server saved without one, and the Plex config folder and old webhook
    address go onto a Plex server that has none (the folder only when a saved Plex
    address is that server's). No server is created: with no Plex entry, the owner deleted it.

    Until setup is finished, an install with no Plex server keeps what its wizard still offers.
    """
    if not sm.get("setup_complete") and sm.get("plex_url") and sm.get("plex_token"):
        sm.apply_changes(updates={"setup_complete": True})

    servers = copy.deepcopy(sm.get("media_servers"))
    servers = servers if isinstance(servers, list) else []
    plex = next(
        (s for s in servers if isinstance(s, dict) and str(s.get("type") or "").strip().lower() == "plex"), None
    )
    changed = _copy_signed_in_plex_token(sm, servers)
    auth = (plex.get("auth") or {}) if plex is not None else {}
    saved_url = _text(sm.get("plex_url")).strip().rstrip("/")
    if (
        sm.get("plex_token")
        and saved_url
        and plex is not None
        and not (isinstance(auth, dict) and auth.get("token"))
        and _text(plex.get("url")).strip().rstrip("/") != saved_url
    ):
        notes.append(_SIGN_IN_AGAIN)
    folder = _text(sm.get("plex_config_folder"))
    if folder and plex is not None:
        output = plex.get("output")
        output = output if isinstance(output, dict) else {}
        if not output.get("plex_config_folder"):
            if saved_url and _text(plex.get("url")).strip().rstrip("/") != saved_url:
                notes.append(_SET_THE_PLEX_FOLDER)
            else:
                plex["output"] = {**output, "plex_config_folder": folder}
                changed = True
    webhook_url = _text(sm.get("plex_webhook_public_url"))
    if webhook_url and plex is not None:
        output = plex.get("output")
        output = output if isinstance(output, dict) else {}
        if not output.get("webhook_public_url"):
            plex["output"] = {**output, "webhook_public_url": webhook_url}
            changed = True
    if changed:
        sm.apply_changes(updates={"media_servers": servers})

    pair_keys = ("plex_videos_path_mapping", "plex_local_videos_path_mapping")
    paired = legacy_settings_to_path_mappings(*(_text(sm.get(key)) for key in pair_keys))
    if paired and not sm.get("path_mappings"):
        sm.apply_changes(updates={"path_mappings": paired})

    doomed = [*_FLAT_PLEX_KEYS, *pair_keys, "plex_webhook_public_url", "plex_webhook_enabled"]
    if plex is not None or sm.is_setup_complete():
        doomed += WIZARD_SEED_KEYS
        if any(
            row not in [kept for s in servers if isinstance(s, dict) for kept in _list(s.get(key))]
            for key in ("path_mappings", "exclude_paths")
            for row in _list(sm.get(key))
        ):
            notes.append(_RULES_NOT_ON_A_SERVER)
    doomed = [key for key in doomed if sm.get(key) is not None]
    if doomed:
        sm.apply_changes(deletes=doomed)
        notes.append(f"v28: removed the old single-server settings ({', '.join(doomed)})")


def _keep_one_interval(sm, notes: list[str]) -> None:
    """Move the old ``plex_bif_frame_interval`` into ``thumbnail_interval``.

    The old key only counts while ``thumbnail_interval`` holds no number, so it only moves then: what the install
    extracts at doesn't change.
    """
    old = sm.get("plex_bif_frame_interval")
    if old is None:
        return
    updates = {}
    if whole_number_setting(sm.get("thumbnail_interval")) is None and whole_number_setting(old) is not None:
        updates["thumbnail_interval"] = whole_number_setting(old)
        notes.append("v28: renamed plex_bif_frame_interval to thumbnail_interval")
    sm.apply_changes(updates=updates, deletes=["plex_bif_frame_interval"])


def _drop_unread_server_settings(sm, notes: list[str]) -> None:
    """Drop the ``output`` keys nothing reads (``UNREAD_OUTPUT_KEYS``) from every server."""
    servers = copy.deepcopy(sm.get("media_servers"))
    if not isinstance(servers, list):
        return
    found = False
    other_widths: set[str] = set()
    for server in servers:
        output = server.get("output") if isinstance(server, dict) else None
        if not isinstance(output, dict):
            continue
        width = output.get("width")
        if width and str(width).strip() != str(PREVIEW_WIDTH):
            other_widths.add(str(width))
        for key in UNREAD_OUTPUT_KEYS:
            if key in output:
                del output[key]
                found = True
    if not found:
        return
    sm.apply_changes(updates={"media_servers": servers})
    if other_widths:
        jellyfin = ""
        if any(isinstance(s, dict) and str(s.get("type") or "").strip().lower() == "jellyfin" for s in servers):
            jellyfin = (
                f" Jellyfin only shows them if its trickplay widths include {PREVIEW_WIDTH}: Setup Health on the "
                "Servers page checks that."
            )
        notes.append(
            _CardNote(
                f"The preview width setting (was {', '.join(sorted(other_widths))}) is gone; new previews are "
                f"{PREVIEW_WIDTH} pixels wide, so previews made at another width are made again. The old files stay "
                "beside your videos; you can delete them by hand." + jellyfin
            )
        )
