"""Configuration validation — the ``_validate_*`` helpers called from
:func:`config.load_config`.

Each validator checks one concern (Plex connection, processing params,
thread totals, on-disk paths) and either returns a bool or raises
:class:`ConfigValidationError` with an explanatory message. Keeping
them separate from :class:`Config` makes the rules auditable in
isolation and lets the web-UI validator on the Settings page reuse
them without dragging in the rest of the config loader.
"""

import os
from typing import Any

from loguru import logger


class ConfigValidationError(Exception):
    """Raised when configuration validation fails.

    Args:
        errors: List of human-readable validation error strings.

    """

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


VALID_TONEMAP_ALGORITHMS = ("reinhard", "mobius", "hable", "clip", "gamma", "linear")

# Highest CPU worker count load_config accepts; the web routes that save cpu_threads enforce the same limit.
MAX_CPU_THREADS = 64
MAX_GPU_THREADS = 64


def _validate_plex_config(
    plex_url: str,
    plex_token: str,
    plex_config_folder: str,
    missing_params: list,
    validation_errors: list,
) -> None:
    """Validate Plex server configuration parameters.

    Args:
        plex_url: Plex server URL
        plex_token: Plex authentication token
        plex_config_folder: Path to Plex config folder
        missing_params: List to append missing parameter errors
        validation_errors: List to append validation errors

    """
    # Check basic required parameters first
    if not plex_url:
        missing_params.append("The Plex URL is required. Enter it on the Servers page, Connection tab.")
    elif not plex_url.startswith(("http://", "https://")):
        validation_errors.append(f"The Plex URL must start with http:// or https:// (it is {plex_url}).")

    if not plex_token:
        missing_params.append("The Plex token is required. Enter it on the Servers page, Connection tab.")

    # Check PLEX_CONFIG_FOLDER
    if not plex_config_folder or plex_config_folder == "/path_to/plex/Library/Application Support/Plex Media Server":
        missing_params.append("The Plex config folder is required. Enter it on the Servers page, Connection tab.")
    else:
        # Path is provided, validate it
        if not os.path.exists(plex_config_folder):
            # Enhanced debugging for path issues
            debug_info = []
            debug_info.append(f"The Plex config folder ({plex_config_folder}) does not exist")

            # Walk back to find existing parent directories
            current_path = plex_config_folder
            found_existing = False
            while current_path and current_path != "/" and current_path != os.path.dirname(current_path):
                parent_path = os.path.dirname(current_path)
                if os.path.exists(parent_path):
                    if not found_existing:
                        debug_info.append(f"The path exists up to this folder: {parent_path}")
                        found_existing = True
                    try:
                        contents = os.listdir(parent_path)
                        debug_info.append(f"Contents of {parent_path}:")
                        if contents:
                            for item in sorted(contents)[:10]:  # Show first 10 items
                                item_path = os.path.join(parent_path, item)
                                item_type = "DIR" if os.path.isdir(item_path) else "FILE"
                                debug_info.append(f"  {item_type}: {item}")
                            if len(contents) > 10:
                                debug_info.append(f"  ... and {len(contents) - 10} more items")
                        else:
                            debug_info.append("  (empty directory)")
                    except PermissionError:
                        debug_info.append(f"  Permission denied reading {parent_path}")
                    break
                current_path = parent_path

            if not found_existing:
                debug_info.append("None of its parent folders exist")

            # Show current working directory and environment
            debug_info.append(f"Current working directory: {os.getcwd()}")
            debug_info.append(f"User: {os.getenv('USER', 'unknown')}")

            validation_errors.append("\n".join(debug_info))
        else:
            # Config folder exists, validate it contains Plex server structure
            try:
                config_contents = os.listdir(plex_config_folder)
                found_folders = [
                    item for item in config_contents if os.path.isdir(os.path.join(plex_config_folder, item))
                ]

                # Check for essential Plex server folders (only require Media)
                essential_folders = ["Media"]
                found_essential = [folder for folder in essential_folders if folder in found_folders]

                if len(found_essential) < len(essential_folders):  # Need all essential folders
                    debug_info = []
                    debug_info.append("The Plex config folder exists but does not look like a Plex Media Server folder")
                    debug_info.append("Check that you mounted the right Plex folder.")
                    debug_info.append("Expected a Media folder inside it")
                    debug_info.append(f"Found: {sorted(found_folders)}")
                    debug_info.append(f"Missing: {sorted([f for f in essential_folders if f not in found_folders])}")
                    debug_info.append(
                        "Point it at the folder that contains Media, for example "
                        "/config/plex/Library/Application Support/Plex Media Server"
                    )
                    validation_errors.append("\n".join(debug_info))
                else:
                    # Config folder looks good, now check Media/localhost
                    media_path = os.path.join(plex_config_folder, "Media")
                    localhost_path = os.path.join(media_path, "localhost")

                    if not os.path.exists(media_path):
                        validation_errors.append(f"The Plex config folder has no Media folder: {media_path}")
                    elif not os.path.exists(localhost_path):
                        validation_errors.append(
                            f"The Plex config folder has no Media/localhost folder: {localhost_path}"
                        )
                    else:
                        # localhost folder exists, validate it contains Plex database structure
                        try:
                            localhost_contents = os.listdir(localhost_path)
                            found_localhost_folders = [
                                item for item in localhost_contents if os.path.isdir(os.path.join(localhost_path, item))
                            ]

                            # Check for either hex directories (0-f) or standard Plex folders
                            hex_folders = [
                                item for item in localhost_contents if len(item) == 1 and item in "0123456789abcdef"
                            ]
                            standard_folders = [
                                "Metadata",
                                "Cache",
                                "Plug-ins",
                                "Logs",
                                "Plug-in Support",
                            ]
                            found_standard = [
                                folder for folder in standard_folders if folder in found_localhost_folders
                            ]

                            # A single hex shard or one standard subfolder is enough
                            # to call this a real Plex Media/localhost dir. Fresh
                            # installs with one scanned library legitimately have
                            # only a handful of shards; the rest populate as
                            # previews are generated. The previous "need 10+"
                            # threshold spammed ERROR on every healthy fresh setup.
                            has_hex_structure = len(hex_folders) >= 1
                            has_standard_structure = len(found_standard) >= 1

                            if not has_hex_structure and not has_standard_structure:
                                # Downgraded from error to warning. A legitimately
                                # fresh Plex install has an empty Media/localhost
                                # until the first preview lands; the bundle adapter
                                # creates dirs on demand. Hard-failing here also
                                # blocked Emby/Jellyfin-only jobs on Plex+E/J
                                # installs (the validator runs on every load_config
                                # regardless of which servers the job targets).
                                logger.warning(
                                    "Media/localhost is empty in the Plex config folder at {}. "
                                    "If this Plex has been in use, check the path. If it is a new Plex, or "
                                    "you only use Emby or Jellyfin, nothing is wrong: this app creates the "
                                    "folders it needs.",
                                    localhost_path,
                                )
                        except PermissionError:
                            validation_errors.append(f"Permission denied reading {localhost_path}")
            except PermissionError:
                validation_errors.append(f"Permission denied reading the Plex config folder: {plex_config_folder}")


def _validate_processing_config(
    plex_bif_frame_interval: int,
    thumbnail_quality: int,
    plex_timeout: int,
    tonemap_algorithm: str,
    validation_errors: list,
) -> None:
    """Validate processing configuration parameters.

    Args:
        plex_bif_frame_interval: Frame interval in seconds
        thumbnail_quality: Thumbnail quality (1-10)
        plex_timeout: Plex API timeout in seconds
        tonemap_algorithm: HDR-to-SDR tone mapping algorithm name
        validation_errors: List to append validation errors

    """
    if plex_bif_frame_interval < 1 or plex_bif_frame_interval > 60:
        validation_errors.append(
            f"The preview interval must be between 1 and 60 seconds (it is {plex_bif_frame_interval})."
        )

    if thumbnail_quality < 1 or thumbnail_quality > 10:
        validation_errors.append(f"The thumbnail quality must be between 1 and 10 (it is {thumbnail_quality}).")

    if plex_timeout < 10 or plex_timeout > 3600:
        validation_errors.append(f"The Plex timeout must be between 10 and 3600 seconds (it is {plex_timeout}).")

    if tonemap_algorithm not in VALID_TONEMAP_ALGORITHMS:
        validation_errors.append(
            f"The tone mapping algorithm must be one of {', '.join(VALID_TONEMAP_ALGORITHMS)} (it is {tonemap_algorithm})."
        )


def _validate_thread_config(
    gpu_threads: int,
    cpu_threads: int,
    ffmpeg_threads: int,
    validation_errors: list,
) -> tuple[bool, str]:
    """Validate thread configuration parameters.

    Args:
        gpu_threads: Total GPU worker threads (sum across enabled GPUs).
        cpu_threads: Number of CPU worker threads.
        ffmpeg_threads: Default CPU usage limit per FFmpeg process for
            GPU jobs (0 = no limit).
        validation_errors: List to append validation errors.

    Returns:
        Tuple of ``(no_workers, message)`` — ``True`` when both CPU and GPU
        totals are 0 (caller decides how to handle), ``False`` otherwise.

    """
    if gpu_threads < 0 or gpu_threads > MAX_GPU_THREADS:
        validation_errors.append(f"GPU workers must be between 0 and {MAX_GPU_THREADS} (it is {gpu_threads}).")

    if cpu_threads < 0 or cpu_threads > MAX_CPU_THREADS:
        validation_errors.append(f"CPU workers must be between 0 and {MAX_CPU_THREADS} (it is {cpu_threads}).")

    if ffmpeg_threads < 0 or ffmpeg_threads > 32:
        validation_errors.append(f"FFmpeg threads must be between 0 and 32 (it is {ffmpeg_threads}).")

    if cpu_threads == 0 and gpu_threads == 0:
        return (
            True,
            "CPU workers and GPU workers are both 0.",
        )

    return False, ""


def get_setting(ui_settings: dict[str, Any], settings_key: str, env_key: str, default: Any, value_type: type = str):
    """Read a setting from ``settings.json``, falling back to the env var, then ``default``.

    Args:
        ui_settings: Settings dict (e.g. merged ``settings.json`` content).
        settings_key: Key in ``ui_settings``.
        env_key: Environment variable consulted when the key is missing or empty.
        default: Value when neither source has a usable value.
        value_type: ``str``, ``int`` or ``bool``.

    Returns:
        The value converted to ``value_type``, or ``default`` when it cannot be converted.
    """
    if settings_key in ui_settings and ui_settings[settings_key] not in (None, ""):
        val = ui_settings[settings_key]
        if value_type is bool:
            return bool(val)
        if value_type is int:
            try:
                return int(val)
            except (ValueError, TypeError):
                return default
        return str(val) if val else default

    env_value = os.environ.get(env_key, "")
    if env_value:
        if value_type is bool:
            return env_value.strip().lower() in ("true", "1", "yes")
        if value_type is int:
            try:
                return int(env_value)
            except (ValueError, TypeError):
                return default
        return env_value

    return default


def usable_gpu_config(ui_settings: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the per-GPU config entries that name a device (anything else is dropped)."""
    gpu_config = ui_settings.get("gpu_config", [])
    if not isinstance(gpu_config, list):
        return []
    return [entry for entry in gpu_config if isinstance(entry, dict) and entry.get("device")]


def gpu_worker_total(gpu_config: list[dict[str, Any]]) -> int:
    """Sum the workers of the enabled GPUs in ``gpu_config``."""
    return sum(entry.get("workers", 0) for entry in gpu_config if entry.get("enabled", True))


def thread_totals_from_ui_settings(ui_settings: dict[str, Any]) -> tuple[int, int]:
    """Compute ``gpu_threads`` and ``cpu_threads`` like ``load_config``.

    Uses the same precedence as ``load_config`` (settings.json, then env, then defaults).

    Args:
        ui_settings: Settings dict (e.g. merged ``settings.json`` content).

    Returns:
        Tuple of ``(gpu_threads, cpu_threads)``.

    """
    if "worker_groups" in ui_settings:
        from ..worker_groups import configured_group_totals, validate_worker_groups

        return configured_group_totals(validate_worker_groups(ui_settings["worker_groups"]))

    gpu_config = usable_gpu_config(ui_settings)
    if gpu_config:
        gpu_threads = gpu_worker_total(gpu_config)
    else:
        gpu_threads = get_setting(ui_settings, "gpu_threads", "GPU_THREADS", 1, int)

    cpu_threads = get_setting(ui_settings, "cpu_threads", "CPU_THREADS", 1, int)
    return gpu_threads, cpu_threads


def node_worker_total(ui_settings: dict[str, Any]) -> int:
    """How many workers the saved worker groups put on nodes at their weekly peak (0 without worker groups).

    They aren't in ``thread_totals_from_ui_settings`` (that sizes this app's own pool), but they run jobs.

    Args:
        ui_settings: Settings dict (e.g. merged ``settings.json`` content).
    """
    if "worker_groups" not in ui_settings:
        return 0
    from ..worker_groups import configured_node_totals, validate_worker_groups

    totals = configured_node_totals(validate_worker_groups(ui_settings["worker_groups"]))
    return sum(gpu + cpu for gpu, cpu in totals.values())


def validate_processing_thread_totals(ui_settings: dict[str, Any]) -> tuple[bool, str]:
    """Check whether settings have any processing workers configured, here or on a node.

    Args:
        ui_settings: Full or merged settings dict.

    Returns:
        ``(True, "")`` when at least one worker type is > 0, or
        ``(False, warning_message)`` when both CPU and GPU totals are 0.

    """
    gpu_t, cpu_t = thread_totals_from_ui_settings(ui_settings)
    if cpu_t == 0 and gpu_t == 0 and not node_worker_total(ui_settings):
        return (
            False,
            "No workers configured: jobs will remain pending until GPU or CPU workers are added.",
        )
    return True, ""


def _validate_paths(tmp_folder: str, validation_errors: list) -> tuple[bool, bool]:
    """Validate path configuration and create tmp folder if needed.

    Args:
        tmp_folder: Temporary folder path
        validation_errors: List to append validation errors

    Returns:
        tuple: (tmp_folder_created_by_us, success) - whether we created the folder and if validation passed

    """
    tmp_folder_created_by_us = False

    # Handle tmp_folder: create if missing
    if not os.path.exists(tmp_folder):
        # Create the directory
        try:
            os.makedirs(tmp_folder, exist_ok=True)
            tmp_folder_created_by_us = True
            logger.debug("Created TMP_FOLDER: {}", tmp_folder)
        except OSError as e:
            validation_errors.append(f"Couldn't create the temp folder ({tmp_folder}): {e}")
            return tmp_folder_created_by_us, False

    # Validate tmp_folder is writable
    if os.path.exists(tmp_folder) and not os.access(tmp_folder, os.W_OK):
        validation_errors.append(f"The temp folder ({tmp_folder}) is not writable.")
        validation_errors.append("Make it writable by the user set in PUID and PGID.")

    # Check available disk space in tmp_folder
    if os.path.exists(tmp_folder):
        try:
            statvfs = os.statvfs(tmp_folder)
            free_space_gb = (statvfs.f_frsize * statvfs.f_bavail) / (1024**3)
            if free_space_gb < 1:  # Less than 1GB
                validation_errors.append(f"The temp folder has less than 1 GB free ({free_space_gb:.1f} GB available).")
        except (OSError, AttributeError):
            # AttributeError: os.statvfs doesn't exist on Windows
            # OSError: Cannot access the folder for other reasons
            logger.debug("Cannot check disk space for TMP_FOLDER ({}) - skipping disk space check", tmp_folder)

    return tmp_folder_created_by_us, True
