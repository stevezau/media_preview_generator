"""The values settings may take: shared by ``load_config``, the Settings save, the first-start seeding and the
readers that hold a stored number to its range."""

from ..worker_groups import MAX_CPU_WORKERS, MAX_GPU_WORKERS

# Highest worker counts load_config accepts, which the web routes that save them enforce too: what worker groups allow.
MAX_CPU_THREADS = MAX_CPU_WORKERS
MAX_GPU_THREADS = MAX_GPU_WORKERS

# Seconds a media server's requests wait when its entry holds no timeout of its own: every new server starts with it.
DEFAULT_SERVER_TIMEOUT = 30

# The limits of every whole-number setting. A save is refused outside them, seeding clamps into them, and a stored
# value outside them is shown and read inside them (or, for those ``load_config`` checks, stops jobs from starting).
SETTING_INT_RANGES: dict[str, tuple[int, int]] = {
    "cpu_threads": (0, MAX_CPU_THREADS),
    "gpu_threads": (0, MAX_GPU_THREADS),
    "scan_workers": (0, 256),  # 0 = Auto
    "ffmpeg_threads": (0, 32),
    "thumbnail_interval": (1, 60),
    "thumbnail_quality": (1, 10),
    "plex_timeout": (10, 3600),
    "loudness_nice_level": (0, 19),
    "log_retention_count": (1, 50),
    "job_history_days": (1, 365),
    "webhook_delay": (1, 3600),  # as the ?delay= parameter of the webhooks
    "webhook_retry_count": (0, 10),
    "webhook_retry_delay": (10, 300),
    "requeue_max_age_minutes": (5, 1440),
    "config_backup_keep": (1, 100),
    "config_backup_max_age_days": (0, 365),
}

VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
