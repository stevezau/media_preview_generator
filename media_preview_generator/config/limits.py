"""The values settings may take, shared by the first-start seeding and ``load_config``."""

from .validation import MAX_CPU_THREADS

# Each range is what ``validation`` accepts for that setting; a value outside it stops every job from starting.
SETTING_INT_RANGES: dict[str, tuple[int, int]] = {
    "thumbnail_interval": (1, 60),
    "thumbnail_quality": (1, 10),
    "plex_timeout": (10, 3600),
    "cpu_threads": (0, MAX_CPU_THREADS),
    "ffmpeg_threads": (0, 32),
}

VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
