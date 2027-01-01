"""The voice activity job through real dispatch, the completion ledger and persisted job rows: cancel, resume, retry
and restart."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.audio_jobs.ledger import CompletionLedger
from media_preview_generator.jobs import lifecycle as lifecycle_mod
from media_preview_generator.loudness import job as shared
from media_preview_generator.markers import job_runner as shared_runner
from media_preview_generator.output.plex_hash import calculate_plex_hash
from media_preview_generator.plex_db.errors import Capability, PublishError
from media_preview_generator.processing.file_waits import LEAVE_AFTER_S
from media_preview_generator.voice import job
from media_preview_generator.web import jobs
from media_preview_generator.web.job_models import JobStatus, is_user_visible_job
from media_preview_generator.web.jobs import JobManager
from tests.audio_jobs import lifecycle as audio_lifecycle
from tests.audio_jobs.lifecycle import AudioLifecycle, lifecycle_env, wire_audio_job
from tests.helpers.fake_clock import patch_wait_clock
from tests.helpers.waiting import wait_for
from tests.voice.conftest import execute, query
from tests.voice.job_env import _cfg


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
def lifecycle(request, plex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``indirect`` parametrising sets the number of CPU workers (one by default)."""
    cpu_workers = getattr(request, "param", 1)
    with lifecycle_env(Lifecycle, tmp_path, monkeypatch, cpu_workers=cpu_workers, plex=plex) as env:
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


def _two_jobs_one_file(lifecycle, first_error: Exception | None = None):
    """Job one blocked in its analysis and job two holding the same file; returns both with their threads."""
    lifecycle.api_ready = True
    path = lifecycle.add_file("a.mkv")
    started, release = threading.Event(), threading.Event()

    def on_analysis() -> None:
        if len(lifecycle.analyses) > 1:
            return
        started.set()
        assert release.wait(20)
        if first_error:
            raise first_error

    lifecycle.on_analysis = on_analysis
    first = lifecycle.create([path])
    first_thread = lifecycle.run_in_thread(first.id)
    assert started.wait(20)
    second = lifecycle.create([path])
    second_thread = lifecycle.run_in_thread(second.id)
    lifecycle.wait_until_held(second.id)
    return path, release, (first, first_thread), (second, second_thread)


def _join(thread: threading.Thread) -> None:
    thread.join(20)
    assert not thread.is_alive()


def _outcome(entry) -> dict[str, int]:
    return {key: count for key, count in entry.progress.outcome.items() if count}


@pytest.mark.parametrize("lifecycle", [2], indirect=True)
def test_two_jobs_on_one_file_analyse_it_once(lifecycle):
    path, release, (first, first_thread), (second, second_thread) = _two_jobs_one_file(lifecycle)
    release.set()
    _join(first_thread)
    _join(second_thread)
    assert lifecycle.analyses == [(path, 1)]
    assert first.status is JobStatus.COMPLETED, first.error
    assert second.status is JobStatus.COMPLETED, second.error
    assert _outcome(first) == {job.WRITTEN: 1}
    assert _outcome(second) == {job.UP_TO_DATE: 1}


def test_a_job_that_checked_before_the_other_finished_does_not_analyse_again(lifecycle, monkeypatch):
    lifecycle.api_ready = True
    path = lifecycle.add_file("a.mkv")
    at_the_lock, take_it = threading.Event(), threading.Event()
    real_try_hold = audio_runner._ANALYSING.try_hold

    def try_hold(key, timeout):
        # Job one's worker stops short of the file's lock, so job two's check sees the file free and reads Plex.
        if not at_the_lock.is_set():
            at_the_lock.set()
            assert take_it.wait(20)
        return real_try_hold(key, timeout)

    monkeypatch.setattr(audio_runner._ANALYSING, "try_hold", try_hold)
    first = lifecycle.create([path])
    first_thread = lifecycle.run_in_thread(first.id)
    assert at_the_lock.wait(20)
    second = lifecycle.create([path])
    second_thread = lifecycle.run_in_thread(second.id)

    def checked_and_queued() -> bool:
        tracker = lifecycle.dispatcher._trackers.get(second.id)
        return tracker is not None and bool(tracker.item_queue) and not tracker.active_checks

    try:
        wait_for(checked_and_queued, what="the second job to queue the file for the one worker")
        assert lifecycle.analyses == []
    finally:
        take_it.set()
    _join(first_thread)
    _join(second_thread)
    assert lifecycle.analyses == [(path, 1)]
    assert first.status is JobStatus.COMPLETED, first.error
    assert second.status is JobStatus.COMPLETED, second.error
    assert _outcome(second) == {job.UP_TO_DATE: 1}


@pytest.mark.parametrize("lifecycle", [2], indirect=True)
def test_a_held_file_is_left_to_the_first_job_once_its_schedule_stops_it(lifecycle, monkeypatch):
    clock = patch_wait_clock(monkeypatch, audio_runner)
    path, release, (first, first_thread), (second, second_thread) = _two_jobs_one_file(lifecycle)
    try:
        assert lifecycle.manager.request_pause(first.id, by_schedule=True)
        # The dispatch loop has seen the pause, and keeps the file until the delay is over.
        wait_for(lambda: clock.looks >= 3, timeout=20, what="the second job to look at the paused holder")
        assert second_thread.is_alive()
        clock.advance(LEAVE_AFTER_S)
        _join(second_thread)
        assert first_thread.is_alive()
        assert second.status is JobStatus.COMPLETED, second.error
        assert second.error is None
        assert _outcome(second) == {job.LEFT_TO_JOB: 1}
        (row,) = lifecycle.manager.get_file_results(second.id)
        assert (row["outcome"], row["reason"]) == (job.LEFT_TO_JOB, "Another job is analysing this file and is paused")
        assert not [j for j in lifecycle.manager._jobs.values() if j.config.get("parent_job_id") == second.id]
        log = lifecycle.manager.get_logs(second.id)
        assert len([line for line in log if "This job leaves the file to it" in line]) == 1, log
    finally:
        lifecycle.manager.request_resume(first.id, only_paused_by_schedule=True)
        release.set()
    _join(first_thread)
    assert first.status is JobStatus.COMPLETED, first.error
    assert lifecycle.analyses == [(path, 1)]


@pytest.mark.parametrize("lifecycle", [2], indirect=True)
def test_a_cancelled_job_with_a_held_file_ends(lifecycle):
    path, release, (first, first_thread), (second, second_thread) = _two_jobs_one_file(lifecycle)
    try:
        lifecycle.manager.request_cancellation(second.id)
        _join(second_thread)
        assert second.status is JobStatus.CANCELLED
        assert first_thread.is_alive()
    finally:
        release.set()
    _join(first_thread)
    assert first.status is JobStatus.COMPLETED, first.error
    assert lifecycle.analyses == [(path, 1)]


@pytest.mark.parametrize("lifecycle", [2], indirect=True)
def test_a_held_file_is_analysed_when_the_first_job_fails(lifecycle):
    error = job.analyze.VoiceError("boom")
    path, release, (first, first_thread), (second, second_thread) = _two_jobs_one_file(lifecycle, error)
    release.set()
    _join(first_thread)
    _join(second_thread)
    assert lifecycle.analyses == [(path, 1), (path, 1)]
    assert first.status is JobStatus.FAILED
    assert second.status is JobStatus.COMPLETED, second.error
    assert _outcome(second) == {job.WRITTEN: 1}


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
        lifecycle.manager._sweep_ledgers()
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


def test_a_voice_retry_wait_keeps_the_heads_counts(lifecycle, monkeypatch):
    path = lifecycle.add_file("waiting.mkv")
    parent = lifecycle.start([path])
    (child,) = lifecycle.children(parent)
    lifecycle.manager.update_progress(parent.id, total_items=7)
    lifecycle.manager.merge_job_config(child.id, {"retry_not_before": "2099-01-01T00:00:00+00:00"})
    monkeypatch.setattr(lifecycle_mod, "is_force_fire_now_set", lambda *_: True)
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
    assert "total_items" not in countdown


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
        assert [entry.id for entry in restored.consume_interrupted_retry_chains()] == [parent.id]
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


def test_dropping_cached_reads_shows_what_another_job_recorded(lifecycle):
    ctx = job.VoiceContext(registry=MagicMock(), ffmpeg="ffmpeg")
    cfg = _cfg("plex")
    assert ctx.records() == {}
    assert ctx.blob_ids(cfg) == frozenset()
    assert job.written.record("plex", "abc", "sha")
    execute(
        lifecycle.plex.blobs,
        "INSERT INTO blobs (blob, linked_type, linked_id, blob_type) VALUES (x'00', 'media_part', 7, 8)",
    )
    assert ctx.records() == {}  # kept for the job until dropped
    assert ctx.blob_ids(cfg) == frozenset()

    ctx.forget_cached_reads()

    assert set(ctx.records()) == {("plex", "abc")}
    assert ctx.blob_ids(cfg) == {7}
