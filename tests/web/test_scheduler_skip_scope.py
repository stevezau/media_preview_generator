"""Each rule that makes a job cover less than a whole library keeps the schedule tick running."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.web import scheduler
from media_preview_generator.web.job_models import JobStatus

_INTRO = {"source": "manual"}
_TWO_SERVERS = [{"server_id": "plex-1", "library_id": "1"}, {"server_id": "plex-2", "library_id": "2"}]


def _covering(kind, config):
    return SimpleNamespace(
        id="d5d8ef03aaaa",
        kind=kind,
        status=JobStatus.RUNNING,
        paused=False,
        parent_schedule_id="",
        library_id=None,
        library_name="All Libraries",
        server_id=None,
        config=config,
    )


def _find(monkeypatch, job):
    job_manager = MagicMock()
    job_manager.get_all_jobs.return_value = [job]
    monkeypatch.setattr("media_preview_generator.web.jobs.get_job_manager", lambda: job_manager)
    return scheduler._find_covering_scan(job.kind, "plex-1", ["1"], schedule_id="s1")


@pytest.mark.parametrize(("kind", "base"), [("previews", {}), ("intro_credits", _INTRO)])
def test_a_whole_library_job_covers(monkeypatch, kind, base):
    job = _covering(kind, dict(base))

    assert _find(monkeypatch, job) is job


@pytest.mark.parametrize(
    ("kind", "config"),
    [
        ("previews", {"source": "recently_added"}),
        ("previews", {"job_type": "recently_added"}),
        ("previews", {"is_retry": True}),
        ("previews", {"is_retry_chain": True}),
        ("previews", {"webhook_paths": ["/m/a.mkv"]}),
        ("previews", {"added_filter": "last_days"}),
        ("previews", {"added_last_days": 7}),
        ("previews", {"added_from": "2026-01-01"}),
        ("previews", {"added_to": "2026-01-01"}),
        ("previews", {"latest_seasons": 1}),
        ("previews", {"movie_year_from": 2000}),
        ("previews", {"movie_year_to": 2000}),
        ("previews", {"libraries": _TWO_SERVERS}),
        ("intro_credits", {**_INTRO, "file_paths": ["/m/a.mkv"]}),
        ("intro_credits", {**_INTRO, "reconcile": True}),
        ("intro_credits", {**_INTRO, "verify": True}),
        ("intro_credits", {**_INTRO, "follows_job_id": "j1"}),
        ("intro_credits", {**_INTRO, "added_filter": "last_days"}),
        ("intro_credits", {**_INTRO, "libraries": _TWO_SERVERS}),
        ("intro_credits", {**_INTRO, "is_retry": True}),
        ("intro_credits", {**_INTRO, "webhook_paths": ["/m/a.mkv"]}),
        ("intro_credits", {"source": "sonarr"}),
    ],
)
def test_a_job_covering_part_of_a_library_does_not(monkeypatch, kind, config):
    assert _find(monkeypatch, _covering(kind, config)) is None
