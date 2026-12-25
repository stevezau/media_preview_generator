"""What started a job: the names of a job's saved ``source``, for the Jobs queue, the job dialog and the search."""

# Retired sources stay while job history can still hold them.
_SOURCE_LABELS = {
    "radarr": "Radarr",
    "sonarr": "Sonarr",
    "sportarr": "Sportarr",
    "tdarr": "Tdarr",
    "plex": "Plex Direct",
    "emby": "Emby webhook",
    "jellyfin": "Jellyfin webhook",
    "custom": "Custom webhook",
    "scheduled": "Scheduled",
    "schedule": "Scheduled",
    "recently_added": "Recently added",
    "scheduled_recently_added": "Scheduled scan",
    "manual": "Manual",
    "inspector": "Inspector",
    "inspector_season": "Inspector season",
    "reconcile": "Check servers",
    "results_versions": "Redo older results",
    "theintrodb_recheck": "TheIntroDB recheck",
    "version_rerun": "App update",
    "library_health": "Library Health",
    "retry": "Retry",
    "verify": "Check",
}


def source_label(source: object) -> str:
    """The name of a job's saved ``source``.

    Args:
        source: The stored value.

    Returns:
        The name, or "" for a value this app doesn't name.
    """
    return _SOURCE_LABELS.get(str(source or "").strip().lower(), "")
