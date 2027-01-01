"""What the loudness and voice activity retry-lifecycle tests share: a real job manager and dispatcher running one Plex
server's audio job. Each feature's ``Lifecycle`` adds its library's storage and its stand-in for the analysis."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import ClassVar

import pytest

from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.jobs import group_runtime
from media_preview_generator.jobs.dispatcher import JobDispatcher
from media_preview_generator.markers import job_runner as shared_runner
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.registry import ServerRegistry
from media_preview_generator.web import jobs
from media_preview_generator.web.job_gate import JobGate
from media_preview_generator.web.job_models import Job
from media_preview_generator.web.jobs import JobManager
from tests.helpers.pools import counted_groups, counted_pool
from tests.helpers.waiting import wait_for


@dataclass(kw_only=True)
class AudioLifecycle:
    """One Plex library of temporary files, processed by ``kind``'s real job."""

    kind: ClassVar[str]
    library_name: ClassVar[str]

    manager: JobManager
    dispatcher: JobDispatcher
    media: Path
    settings: dict = field(default_factory=lambda: {"webhook_retry_count": 1, "webhook_retry_delay": 10})
    api_ready: bool = False
    analyses: list[tuple[str, int]] = field(default_factory=list)

    def run_job(self, job_id: str) -> None:
        raise NotImplementedError

    def create(self, paths: list[str]) -> Job:
        return self.manager.create_job(
            library_name=self.library_name,
            kind=self.kind,
            priority=2,
            config={"kind": self.kind, "source": "manual", "file_paths": paths, "server_id": "plex"},
        )

    def run_in_thread(self, job_id: str) -> threading.Thread:
        thread = threading.Thread(target=self.run_job, args=(job_id,), daemon=True)
        thread.start()
        return thread

    def wait_until_held(self, job_id: str) -> None:
        """Wait until the job keeps a file aside, off its workers."""

        def held() -> bool:
            tracker = self.dispatcher._trackers.get(job_id)
            return tracker is not None and bool(tracker.held)

        wait_for(held, what="the second job to keep the file aside")

    def start(self, paths: list[str]) -> Job:
        parent = self.create(paths)
        self.run_job(parent.id)
        return parent

    def children(self, parent: Job) -> list[Job]:
        return [entry for entry in self.manager._jobs.values() if entry.config.get("parent_job_id") == parent.id]

    def retry(self, child: Job) -> None:
        self.manager.merge_job_config(child.id, {"retry_not_before": "2000-01-01T00:00:00+00:00"})
        self.run_job(child.id)


@contextmanager
def lifecycle_env(
    env_type: type[AudioLifecycle],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cpu_workers: int = 1,
    **own_fields: object,
) -> Iterator[AudioLifecycle]:
    """An ``env_type`` with an empty media folder, its job manager and a dispatcher of ``cpu_workers`` CPU workers."""
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    media = tmp_path / "media"
    media.mkdir()
    manager = JobManager(config_dir=str(tmp_path))
    # The dispatcher resizes its pool to the saved worker groups, so they have to say the same.
    groups = counted_groups(cpu_workers=cpu_workers)
    monkeypatch.setattr(group_runtime, "current_group_policy", lambda config=None: (groups, None))
    dispatcher = JobDispatcher(counted_pool(cpu_workers=cpu_workers, gpu_workers=0, selected_gpus=[]))
    try:
        yield env_type(manager=manager, dispatcher=dispatcher, media=media, **own_fields)
    finally:
        dispatcher.shutdown()
        manager.close()


def wire_audio_job(
    env: AudioLifecycle, monkeypatch: pytest.MonkeyPatch, job: ModuleType, server: object, **server_settings: object
) -> SimpleNamespace:
    """Point the job runner at ``env`` and its one Plex ``server``; returns the app settings the runner reads."""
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
        libraries=[Library(id="1", name="Movies", remote_paths=(str(env.media),), kind="movie", enabled=True)],
        **server_settings,
    )
    registry = ServerRegistry()
    registry._configs = {cfg.id: cfg}
    registry._servers = {cfg.id: server}
    settings = SimpleNamespace(processing_paused=False, get=lambda key, default=None: env.settings.get(key, default))
    gate = JobGate()
    for module in (audio_runner, shared_runner):
        monkeypatch.setattr(module, "get_job_manager", lambda: env.manager)
        monkeypatch.setattr(module, "get_settings_manager", lambda: settings)
        monkeypatch.setattr(module, "get_job_gate", lambda: gate)
    monkeypatch.setattr(jobs, "get_job_manager", lambda: env.manager)
    monkeypatch.setattr(audio_runner, "load_config", lambda: config)
    monkeypatch.setattr(audio_runner, "build_multi_server_registry", lambda: registry)
    monkeypatch.setattr(audio_runner, "fit_pool_to_settings", lambda *args: None)
    monkeypatch.setattr(audio_runner, "build_selected_gpus", lambda *args, **kwargs: [])
    monkeypatch.setattr(audio_runner, "get_or_create_dispatcher", lambda *args: env.dispatcher)
    # Persist the real retry job, but advance its stored due time and run its runner explicitly in each test.
    monkeypatch.setattr(job, f"start_{env.kind}_job_async", lambda *args, **kwargs: None)
    return settings


@pytest.fixture
def crash_keeps_ledger(monkeypatch):
    """Tests that re-run a finished job to stand in for a crash: a real crash never reaches the ledger cleanup."""
    monkeypatch.setattr(audio_runner, "delete_ledger", lambda *args: None)
