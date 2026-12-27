"""Regression checks found while auditing production loudness backlogs."""

import sqlite3
from contextlib import closing
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest

from media_preview_generator.jobs.ledger import ledger_path
from media_preview_generator.loudness import job
from media_preview_generator.web.job_models import JobStatus

from .conftest import Lifecycle


def test_unreadable_retry_input_preserves_full_parent_totals(lifecycle: Lifecycle) -> None:
    manager = lifecycle.manager
    head = manager.create_job(kind="loudness", config={"is_retry_chain": True})
    totals = {job.WRITTEN: 10000, job.WAITING: 501}
    manager.set_job_outcome(head.id, totals)
    manager.record_file_result(head.id, "/media/one-visible-success.mkv", job.WRITTEN)
    paths = [f"/media/waiting-{index}.mkv" for index in range(501)]
    baseline = {
        "outcome": totals,
        "publishers": [],
        "files": {path: {"file": path, "outcome": job.WAITING, "servers": []} for path in paths},
    }
    child = job.create_loudness_job(
        library_name="Retry",
        priority=2,
        source="manual",
        file_paths=paths,
        parent_job_id=head.id,
        retry_attempt=1,
        max_retries=1,
        retry_baseline=baseline,
    )
    (Path(manager.config_dir) / "loudness_inputs" / child.config["file_paths_ref"]).unlink()

    job.run_loudness_job(child.id)

    assert child.status is JobStatus.FAILED
    assert head.progress.outcome == totals
    assert head.error and "501" in head.error
    assert lifecycle.analyses == []


def test_restart_keeps_publishers_for_files_finished_before_interruption(
    crash_keeps_ledger, lifecycle: Lifecycle
) -> None:
    lifecycle.api_ready = True
    first = lifecycle.add_file("first.mkv")
    second = lifecycle.add_file("second.mkv")
    lifecycle.corrupt.add((second, 1))
    parent = lifecycle.start([first, second])
    # Resume keeps the original selection and first file's durable provenance.
    lifecycle.corrupt.clear()
    parent.status = JobStatus.PENDING
    parent.completed_at = None

    job.run_loudness_job(parent.id)

    assert parent.status is JobStatus.COMPLETED
    assert parent.progress.outcome[job.WRITTEN] == 2
    assert not parent.progress.outcome[job.UP_TO_DATE]
    assert sum(parent.publishers[0]["counts"].values()) == 2
    assert lifecycle.analyses == [(first, 1), (second, 1), (second, 1)]


def test_restart_rechecks_a_finished_path_replaced_before_resume(crash_keeps_ledger, lifecycle: Lifecycle) -> None:
    lifecycle.api_ready = True
    path = lifecycle.add_file("replaced.mkv")
    unfinished = lifecycle.add_file("unfinished.mkv")
    lifecycle.corrupt.add((unfinished, 1))
    parent = lifecycle.start([path, unfinished])
    assert parent.progress.outcome[job.WRITTEN] == 1
    # The re-run below has something to distrust only while the ledger holds the finished path.
    with closing(sqlite3.connect(ledger_path(lifecycle.manager.config_dir, parent.id))) as conn:
        assert (path,) in conn.execute("SELECT path FROM completions").fetchall()
    lifecycle.corrupt.clear()
    lifecycle.media.joinpath("replaced.mkv").write_bytes(b"a new source Plex has not indexed")
    parent.status = JobStatus.PENDING
    parent.completed_at = None

    job.run_loudness_job(parent.id)

    assert parent.status is JobStatus.PENDING
    assert parent.progress.outcome.get(job.WAITING) == 1
    assert parent.progress.outcome.get(job.WRITTEN) == 1
    assert lifecycle.children(parent)


@pytest.mark.parametrize("native_complete", [False, True], ids=["new-analysis", "existing-native"])
def test_source_replaced_during_api_verification_is_not_reported_complete(
    lifecycle: Lifecycle,
    monkeypatch: pytest.MonkeyPatch,
    native_complete: bool,
) -> None:
    lifecycle.api_ready = True
    path = lifecycle.add_file("changing.mkv")
    if native_complete:
        lifecycle.start([path])
    original = lifecycle.query

    def query(endpoint: str) -> Element:
        response = original(endpoint)
        if endpoint.startswith("/library/metadata/"):
            lifecycle.media.joinpath("changing.mkv").write_bytes(b"source replaced during Plex response")
        return response

    monkeypatch.setattr(lifecycle, "query", query)
    parent = lifecycle.start([path])

    assert parent.status is JobStatus.PENDING
    assert parent.progress.outcome[job.WAITING] == 1
    assert len(lifecycle.children(parent)) == 1
