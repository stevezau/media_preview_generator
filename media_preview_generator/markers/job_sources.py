"""Where a job came from (its config's ``source``): what the job log calls it, and whether its files were just reported.

One table for every source the app creates jobs with, so a new one gets its words and its retry rules together.
"""

from __future__ import annotations

from typing import NamedTuple

# The follow-up of a scheduled Recently Added scan (``jobs.orchestrator._queue_intro_credits_follow_ups``).
RECENTLY_ADDED_SOURCE = "recently_added"


class JobSource(NamedTuple):
    """One source of jobs.

    Attributes:
        words: What the job log calls it.
        reports_files: Whether its jobs list files a sender reported just now (an import, a server's webhook). Such a
            file can still be on its way to this app's disks, and was perhaps just replaced: missing from disk it gets
            a retry, replaced it gets a later check. A file the user picked or a listing found gets neither.
    """

    words: str
    reports_files: bool


JOB_SOURCES: dict[str, JobSource] = {
    "radarr": JobSource("Radarr import", True),
    "sonarr": JobSource("Sonarr import", True),
    "sportarr": JobSource("Sportarr import", True),
    "tdarr": JobSource("Tdarr", True),
    "plex": JobSource("Plex webhook", True),
    "emby": JobSource("Emby webhook", True),
    "jellyfin": JobSource("Jellyfin webhook", True),
    "custom": JobSource("custom webhook", True),
    "webhook": JobSource("webhook", True),
    RECENTLY_ADDED_SOURCE: JobSource("Recently Added scan", False),
    # The preview job of such a scan; the loudness and voice activity jobs it starts keep its source.
    "scheduled_recently_added": JobSource("Recently Added scan", False),
    "manual": JobSource("manual run", False),
    "inspector": JobSource("Preview Inspector", False),
    "inspector_season": JobSource("Season view", False),
    "schedule": JobSource("schedule", False),
    # Its files' old items were confirmed gone by a server; they still get their not-in-library retries.
    "reconcile": JobSource("Check servers", False),
    "results_versions": JobSource("redo of older results", False),
    "library_health": JobSource("Library Health", False),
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
