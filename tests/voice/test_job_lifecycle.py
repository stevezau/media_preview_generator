"""The voice activity job through real dispatch, the completion ledger and persisted job rows: cancel, resume, retry
and restart."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.jobs.dispatcher import JobDispatcher
from media_preview_generator.jobs.worker import WorkerPool
from media_preview_generator.loudness import job as shared
from media_preview_generator.loudness.resume import CompletionLedger
from media_preview_generator.markers import job_runner as shared_runner
from media_preview_generator.markers.publishers.base import Capability, PublishError
from media_preview_generator.output.plex_hash import calculate_plex_hash
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.registry import ServerRegistry
from media_preview_generator.voice import job
from media_preview_generator.web import jobs
from media_preview_generator.web.job_gate import JobGate
from media_preview_generator.web.jobs import Job, JobManager, JobStatus, is_user_visible_job
from tests.voice.conftest import execute, query


@dataclass
class Lifecycle:
    """A temporary Plex library and blobs database, a real job manager and dispatcher; only the audio analysis and
    Plex's API are simulated."""

    manager: JobManager
    dispatcher: JobDispatcher
    plex: SimpleNamespace
    media: Path
    settings: dict = field(default_factory=lambda: {"webhook_retry_count": 1, "webhook_retry_delay": 10})
    api_ready: bool = False
    analyses: list[tuple[str, int]] = field(default_factory=list)
    on_analysis: object = None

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

    def start(self, paths: list[str]) -> Job:
        parent = self.manager.create_job(
            library_name="Voice lifecycle",
            kind="voice",
            priority=2,
            config={"kind": "voice", "source": "manual", "file_paths": paths, "server_id": "plex"},
        )
        job.run_voice_job(parent.id)
        return parent

    def children(self, parent: Job) -> list[Job]:
        return [entry for entry in self.manager._jobs.values() if entry.config.get("parent_job_id") == parent.id]

    def retry(self, child: Job) -> None:
        self.manager.merge_job_config(child.id, {"retry_not_before": "2000-01-01T00:00:00+00:00"})
        job.run_voice_job(child.id)

    def ledger(self, job_id: str) -> Path:
        return Path(self.manager.config_dir) / "job_loudness_resume" / f"{job_id}.sqlite3"


@pytest.fixture
def lifecycle(plex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    media = tmp_path / "media"
    media.mkdir()
    manager = JobManager(config_dir=str(tmp_path))
    dispatcher = JobDispatcher(WorkerPool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    env = Lifecycle(manager, dispatcher, plex, media)
    plex.db.verify_parts = env.verify_parts
    config = SimpleNamespace(
        cpu_threads=1,
        gpu_threads=0,
        scan_workers=1,
        ffmpeg_path="ffmpeg",
        regenerate_thumbnails=False,
        server_id_filter=None,
    )
    cfg = ServerConfig(
        id="plex",
        name="Plex",
        type=ServerType.PLEX,
        enabled=True,
        url="http://plex.invalid",
        auth={},
        libraries=[Library(id="1", name="Movies", remote_paths=(str(media),), kind="movie", enabled=True)],
        voice={"enabled": True, "library_ids": None},
    )
    registry = ServerRegistry()
    registry._configs = {cfg.id: cfg}
    registry._servers = {cfg.id: MagicMock()}
    settings = SimpleNamespace(processing_paused=False, get=lambda key, default=None: env.settings.get(key, default))
    gate = JobGate()
    for module in (audio_runner, shared_runner):
        monkeypatch.setattr(module, "get_job_manager", lambda: manager)
        monkeypatch.setattr(module, "get_settings_manager", lambda: settings)
        monkeypatch.setattr(module, "get_job_gate", lambda: gate)
    monkeypatch.setattr(jobs, "get_job_manager", lambda: manager)
    monkeypatch.setattr(audio_runner, "load_config", lambda: config)
    monkeypatch.setattr(audio_runner, "_build_multi_server_registry", lambda: registry)
    monkeypatch.setattr(audio_runner, "fit_pool_to_settings", lambda *args: None)
    monkeypatch.setattr(audio_runner, "_build_selected_gpus", lambda *args, **kwargs: [])
    monkeypatch.setattr(audio_runner, "get_or_create_dispatcher", lambda *args: dispatcher)
    # Persist the real retry job, but advance its stored due time and run its runner explicitly in each test.
    monkeypatch.setattr(job, "start_voice_job_async", lambda *args, **kwargs: None)
    monkeypatch.setattr(job, "create_voice_db", lambda *args, **kwargs: plex.db)
    monkeypatch.setattr(job, "loudness_nice_level", lambda: 10)
    monkeypatch.setattr(job.analyze, "run", env.analyze)
    try:
        yield env
    finally:
        dispatcher.shutdown()
        manager.close()


@pytest.fixture
def crash_keeps_ledger(monkeypatch):
    """Tests that re-run a finished job to stand in for a crash: a real crash never reaches the ledger cleanup."""
    monkeypatch.setattr(audio_runner, "delete_ledger", lambda *args: None)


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
