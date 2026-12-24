"""How the shared audio runner fails, cancels, retries and starts a job, with a real job manager and dispatcher."""

from __future__ import annotations

from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.audio_jobs.kind import FAILED, FILE_NOT_FOUND, server_row
from media_preview_generator.job_kinds import ItemOutcome
from media_preview_generator.loudness import job
from media_preview_generator.servers.base import ServerConfig, ServerType
from media_preview_generator.web.jobs import Job

from .conftest import Lifecycle

TOKEN = "s3cr3tPlexTokenValue"


def _pending(lifecycle: Lifecycle, **config: object) -> Job:
    return lifecycle.manager.create_job(kind="loudness", config={"kind": "loudness", "source": "manual", **config})


def _plex(server_id: str, name: str) -> ServerConfig:
    return ServerConfig(
        id=server_id, name=name, type=ServerType.PLEX, enabled=True, url="http://plex.invalid", auth={}, libraries=[]
    )


def test_a_retrys_reason_counts_the_files_of_each_server_by_its_name(lifecycle: Lifecycle, monkeypatch) -> None:
    home, cabin = _plex("p1", "Home"), _plex("p2", "Cabin")
    both, one, ready = (lifecycle.add_file(name) for name in ("both.mkv", "one.mkv", "ready.mkv"))
    answers = {
        both: (job.WAITING, [server_row(home, job.WAITING, "Busy"), server_row(cabin, job.NOT_IN_LIBRARY)]),
        one: (FAILED, [server_row(home, job.WRITTEN), server_row(cabin, FAILED, "Timed out", retryable=True)]),
        ready: (job.UP_TO_DATE, [server_row(home, job.UP_TO_DATE), server_row(cabin, job.UP_TO_DATE)]),
    }

    def check(item, **kwargs) -> ItemOutcome:
        outcome, rows = answers[item.canonical_path]
        return ItemOutcome(outcome, "", publisher_rows=rows)

    monkeypatch.setattr(job, "check_item", check)

    parent = lifecycle.start([both, one, ready])

    (child,) = lifecycle.children(parent)
    assert sorted(child.config["file_paths"]) == sorted([both, one])
    assert child.config["retry_reason"]["pending_by_server"] == {"Home": 1, "Cabin": 2}


def test_large_counts_are_written_the_same_way_in_one_message() -> None:
    outcome = {job.WAITING: 12_345, FAILED: 23_456, FILE_NOT_FOUND: 34_567}

    _successes, reason = audio_runner._completion(outcome, [], job.LOUDNESS_KIND)

    assert reason == (
        "12,345 file(s) still waiting for Plex or the disk. Check the Files panel. "
        "23,456 file(s) failed. Check the Files panel. "
        "34,567 file(s) aren't on disk. Check the Files panel."
    )
