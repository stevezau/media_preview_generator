"""Where a job came from (its config's ``source``): its name in the web UI and the job log, and who listed its files.

One table for every source, so a new one gets its badge, its words and its retry rules together.
"""

from __future__ import annotations

from typing import NamedTuple

# The follow-up of a scheduled Recently Added scan (``jobs.orchestrator._queue_follow_ups``).
RECENTLY_ADDED_SOURCE = "recently_added"


class JobSource(NamedTuple):
    """One source of jobs.

    Attributes:
        label: The name the Jobs queue, the job dialog and the search show.
        words: What the job log calls it.
        reports_files: Whether its jobs list files a sender reported just now (an import, a server's webhook). Such a
            file can still be on its way to this app's disks, and was perhaps just replaced: missing from disk it gets
            a retry, replaced it gets a later check. A file the user picked or a listing found gets neither.
    """

    label: str
    words: str
    reports_files: bool


JOB_SOURCES: dict[str, JobSource] = {
    "radarr": JobSource("Radarr", "Radarr import", True),
    "sonarr": JobSource("Sonarr", "Sonarr import", True),
    "sportarr": JobSource("Sportarr", "Sportarr import", True),
    "tdarr": JobSource("Tdarr", "Tdarr", True),
    "plex": JobSource("Plex Direct", "Plex webhook", True),
    "emby": JobSource("Emby webhook", "Emby webhook", True),
    "jellyfin": JobSource("Jellyfin webhook", "Jellyfin webhook", True),
    "custom": JobSource("Custom webhook", "custom webhook", True),
    "webhook": JobSource("Webhook", "webhook", True),
    # What a retry or a later check is saved with when the job it follows had no source, so these answer as none does.
    "retry": JobSource("Retry", "retry", True),
    "verify": JobSource("Check", "check", True),
    RECENTLY_ADDED_SOURCE: JobSource("Recently added", "Recently Added scan", False),
    # The preview job of such a scan; the loudness and voice activity jobs it starts keep its source.
    "scheduled_recently_added": JobSource("Scheduled scan", "Recently Added scan", False),
    "manual": JobSource("Manual", "manual run", False),
    "inspector": JobSource("Inspector", "Preview Inspector", False),
    "inspector_season": JobSource("Inspector season", "Season view", False),
    "schedule": JobSource("Scheduled", "schedule", False),
    # Its files' old items were confirmed gone by a server; they still get their not-in-library retries.
    "reconcile": JobSource("Check servers", "Check servers", False),
    "results_versions": JobSource("Redo older results", "redo of older results", False),
    "library_health": JobSource("Library Health", "Library Health", False),
    # Retired: kept while job history can still hold them.
    "scheduled": JobSource("Scheduled", "schedule", False),
    "theintrodb_recheck": JobSource("TheIntroDB recheck", "TheIntroDB recheck", False),
    "version_rerun": JobSource("App update", "app update", False),
}


def sent_by_a_sender(source: object) -> bool:
    """Whether a job of this source lists files a sender just reported (``JobSource.reports_files``).

    A retry keeps its job's source, so it gets the same answer.

    Args:
        source: The job's ``source``.

    Returns:
        True for a sender's files. A source that isn't in the table counts as a sender: a needless retry costs less
        than an import that never gets one.
    """
    known = JOB_SOURCES.get(source) if isinstance(source, str) else None
    return known is None or known.reports_files


def source_words(source: str) -> str:
    """What the job log calls a source.

    Args:
        source: The job's ``source``.

    Returns:
        Its words; the source itself when it isn't in the table, "" when there is none.
    """
    known = JOB_SOURCES.get(source)
    return known.words if known else source


def source_label(source: object) -> str:
    """The name the web UI shows for a job's saved ``source``.

    Args:
        source: The stored value.

    Returns:
        The name, or "" for a value this app doesn't name.
    """
    known = JOB_SOURCES.get(str(source or "").strip().lower())
    return known.label if known else ""
