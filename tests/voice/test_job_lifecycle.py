"""The voice activity job through real dispatch, the completion ledger and persisted job rows: cancel, resume, retry
and restart."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.loudness import job as shared
from media_preview_generator.loudness.resume import CompletionLedger
from media_preview_generator.markers import job_runner as shared_runner
from media_preview_generator.markers.publishers.base import Capability, PublishError
from media_preview_generator.output.plex_hash import calculate_plex_hash
from media_preview_generator.voice import job
from media_preview_generator.web import jobs
from media_preview_generator.web.jobs import JobManager, JobStatus, is_user_visible_job
from tests.audio_jobs import lifecycle as audio_lifecycle
from tests.audio_jobs.lifecycle import AudioLifecycle, lifecycle_env, wire_audio_job
from tests.voice.conftest import execute, query


@dataclass(kw_only=True)
class Lifecycle(AudioLifecycle):
    """A temporary Plex library and blobs database; only the audio analysis and Plex's API are simulated."""

    kind: ClassVar[str] = "voice"
    library_name: ClassVar[str] = "Voice lifecycle"

    plex: SimpleNamespace
    on_analysis: object = None

    def run_job(self, job_id: str) -> None:
        job.run_voice_job(job_id)

    def add_file(self, name: str) -> str:
        path = self.media / name
        path.write_bytes(name.encode())
        item_id = query(self.plex.lib, "SELECT COALESCE(MAX(id), 0) + 100 FROM metadata_items")[0][0]
        execute(
            self.plex.lib, "INSERT INTO metadata_items (id, metadata_type, title) VALUES (?, 1, ?)", (item_id, name)
        )
        execute(
            self.plex.lib,
            "INSERT INTO media_items (id, metadata_item_id, duration, library_section_id) VALUES (?, ?, 10500, 1)",
            (item_id, item_id),
        )
        execute(
            self.plex.lib,
            "INSERT INTO media_parts (id, media_item_id, file, hash, size) VALUES (?, ?, ?, ?, ?)",
            (item_id, item_id, str(path), calculate_plex_hash(str(path)), path.stat().st_size),
        )
        execute(
            self.plex.lib,
            'INSERT INTO media_streams (id, stream_type_id, "index", codec, language, media_part_id, media_item_id) '
            "VALUES (?, 2, 1, 'aac', 'en', ?, ?)",
            (item_id * 10, item_id, item_id),
        )
        return str(path)

    def analyze(self, ffmpeg, path, index, n_seconds, **kwargs):
        self.analyses.append((path, index))
        if callable(self.on_analysis):
            self.on_analysis()
        return [second % 2 == 0 for second in range(n_seconds)]

    def verify_parts(self, parts):
        if not self.api_ready:
            raise PublishError("Plex doesn't show the voice activity yet", state=Capability.UNREACHABLE)

    def ledger(self, job_id: str) -> Path:
        return Path(self.manager.config_dir) / "job_loudness_resume" / f"{job_id}.sqlite3"


@pytest.fixture
def lifecycle(plex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with lifecycle_env(Lifecycle, tmp_path, monkeypatch, plex=plex) as env:
        plex.db.verify_parts = env.verify_parts
        wire_audio_job(env, monkeypatch, job, MagicMock(), voice={"enabled": True, "library_ids": None})
        monkeypatch.setattr(job, "create_voice_db", lambda *args, **kwargs: plex.db)
        monkeypatch.setattr(job, "loudness_nice_level", lambda: 10)
        monkeypatch.setattr(job.analyze, "run", env.analyze)
        yield env


crash_keeps_ledger = audio_lifecycle.crash_keeps_ledger


def test_job_writes_each_file_and_removes_its_ledger(lifecycle):
    paths = [lifecycle.add_file("a.mkv"), lifecycle.add_file("b.mkv")]
    lifecycle.api_ready = True
    parent = lifecycle.start(paths)
    assert parent.status is JobStatus.COMPLETED, parent.error
    assert {key: count for key, count in parent.progress.outcome.items() if count} == {job.WRITTEN: 2}
    assert sorted(lifecycle.analyses) == sorted((path, 1) for path in paths)
    assert not lifecycle.ledger(parent.id).exists()
    assert len(query(lifecycle.plex.blobs, "SELECT id FROM blobs")) == 2


def test_a_crashed_job_resumes_from_its_ledger_without_analysing_finished_files_again(crash_keeps_ledger, lifecycle):
    lifecycle.api_ready = True
    paths = [lifecycle.add_file("a.mkv"), lifecycle.add_file("b.mkv")]
    parent = lifecycle.start(paths)
    assert lifecycle.ledger(parent.id).exists()
    # A job stopped by a crash is revived: every file the ledger holds is carried, none is analysed again.
    parent.status = JobStatus.PENDING
    parent.completed_at = None
    job.run_voice_job(parent.id)
    assert parent.status is JobStatus.COMPLETED
    assert {key: count for key, count in parent.progress.outcome.items() if count} == {job.WRITTEN: 2}
    assert len(lifecycle.analyses) == 2


def test_a_resumed_job_analyses_again_a_file_whose_voice_activity_was_cleared(crash_keeps_ledger, lifecycle):
    lifecycle.api_ready = True
    path = lifecycle.add_file("a.mkv")
    parent = lifecycle.start([path])
    execute(lifecycle.plex.blobs, "DELETE FROM blobs")
    parent.status = JobStatus.PENDING
    parent.completed_at = None
    job.run_voice_job(parent.id)
    assert parent.status is JobStatus.COMPLETED
    assert lifecycle.analyses == [(path, 1), (path, 1)]


def test_cancelling_a_running_job_removes_its_ledger(lifecycle):
    lifecycle.api_ready = True
    paths = [lifecycle.add_file("a.mkv"), lifecycle.add_file("b.mkv")]
    parent = lifecycle.manager.create_job(
        kind="voice", config={"kind": "voice", "source": "manual", "file_paths": paths, "server_id": "plex"}
    )
    lifecycle.on_analysis = lambda: lifecycle.manager.request_cancellation(parent.id)
    job.run_voice_job(parent.id)
    assert parent.status is JobStatus.CANCELLED
    assert not lifecycle.ledger(parent.id).exists()


def test_retention_sweep_keeps_the_ledger_of_a_voice_job_that_can_still_resume(lifecycle):
    live = lifecycle.manager.create_job(kind="voice", config={"kind": "voice", "source": "manual"})
    done = lifecycle.manager.create_job(kind="voice", config={"kind": "voice", "source": "manual"})
    live.status = JobStatus.RUNNING
    done.status = JobStatus.COMPLETED
    for entry in (live, done):
        CompletionLedger(
            lifecycle.manager.config_dir, entry.id, success=job.VOICE_KIND.success_keys, up_to_date=job.UP_TO_DATE
        ).close()
        for suffix in ("", "-wal"):
            path = Path(f"{lifecycle.ledger(entry.id)}{suffix}")
            if path.exists():
                os.utime(path, (time.time() - 7200, time.time() - 7200))
    with lifecycle.manager._lock:
        lifecycle.manager._sweep_loudness_ledgers()
    assert lifecycle.ledger(live.id).exists()
    assert not lifecycle.ledger(done.id).exists()


def test_retry_chain_uses_voice_create(lifecycle, monkeypatch):
    created = []
    real = job.create_voice_job
    monkeypatch.setattr(job, "create_voice_job", lambda **kwargs: created.append(kwargs) or real(**kwargs))
    monkeypatch.setattr(
        shared, "create_loudness_job", lambda **kwargs: pytest.fail("a voice retry made a loudness job")
    )
    path = lifecycle.add_file("waiting.mkv")
    parent = lifecycle.start([path])
    assert parent.status is JobStatus.PENDING
    assert parent.config["is_retry_chain"] is True
    (child,) = lifecycle.children(parent)
    assert child.kind == "voice"
    assert child.config["kind"] == "voice"
    assert child.config["is_retry"] is True
    assert child.config["file_paths"] == [path]
    assert child.config["server_id"] == "plex"
    assert child.config["retry_attempt"] == 1
    assert not is_user_visible_job(child)
    assert len(created) == 1 and created[0]["library_name"].startswith("Retry: Plex voice activity")
    rows = {row["file"]: row for row in lifecycle.manager.get_file_results(parent.id, dedup_by_path=True)}
    assert rows[path]["outcome"] == job.WAITING
    # Plex shows it on the retry: the chain completes with the file written, nothing analysed again.
    lifecycle.api_ready = True
    lifecycle.retry(child)
    assert parent.status is JobStatus.COMPLETED
    assert parent.progress.outcome.get(job.WAITING, 0) == 0
    assert parent.progress.outcome[job.UP_TO_DATE] == 1
    assert lifecycle.analyses == [(path, 1)]


@pytest.mark.parametrize("head_counted", [True, False], ids=["head counted its files", "head has no counts"])
def test_a_voice_retry_wait_keeps_the_heads_counts(lifecycle, monkeypatch, head_counted):
    path = lifecycle.add_file("waiting.mkv")
    parent = lifecycle.start([path])
    (child,) = lifecycle.children(parent)
    lifecycle.manager.update_progress(parent.id, total_items=7 if head_counted else 0)
    if not head_counted:
        lifecycle.manager.merge_job_config(parent.id, {"file_counts_from_retry": True})
    lifecycle.manager.merge_job_config(child.id, {"retry_not_before": "2099-01-01T00:00:00+00:00"})
    monkeypatch.setattr(shared_runner, "_is_force_fire_now_set", lambda *_: True)
    writes = []
    real = lifecycle.manager.update_progress

    def spy(job_id, **kwargs):
        if job_id == parent.id:
            writes.append(kwargs)
        return real(job_id, **kwargs)

    monkeypatch.setattr(lifecycle.manager, "update_progress", spy)
    lifecycle.api_ready = True
    job.run_voice_job(child.id)
    waiting = next(i for i, kwargs in enumerate(writes) if kwargs.get("retry_eta"))
    countdown = writes[waiting]
    assert countdown["retry_wait_total"] > 0
    head_was_zeroed = "total_items" in countdown
    assert head_was_zeroed is not head_counted


def test_restart_revives(lifecycle, monkeypatch):
    path = lifecycle.add_file("waiting.mkv")
    parent = lifecycle.start([path])
    (child,) = lifecycle.children(parent)
    lifecycle.manager.close()
    restored = JobManager(config_dir=lifecycle.manager.config_dir)
    try:
        revived = restored.requeue_interrupted_jobs()
        assert [entry.id for entry in revived] == [child.id]
        assert revived[0].kind == "voice"
        assert [entry.id for entry in restored.interrupted_retry_chains()] == [parent.id]
        lifecycle.manager = restored
        for module in (audio_runner, shared_runner, jobs):
            monkeypatch.setattr(module, "get_job_manager", lambda: restored)
        lifecycle.api_ready = True
        lifecycle.retry(restored.get_job(child.id))
        finished = restored.get_job(parent.id)
        assert finished.status is JobStatus.COMPLETED
        assert finished.error is None
        assert finished.progress.outcome[job.UP_TO_DATE] == 1
    finally:
        restored.close()
