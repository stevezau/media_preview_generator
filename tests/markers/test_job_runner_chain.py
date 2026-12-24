"""A job and its hidden retries, on a real job manager: how the one visible job ends, and what it counts.

The dispatcher is scripted: each run gives every file it lists the outcome the test says, as the pipeline would.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers import job_runner, triggers
from media_preview_generator.markers.models import MarkerType
from media_preview_generator.markers.outcomes import FILE_BUSY, NOT_IN_LIBRARY, PLEX_DB_BUSY, PLEX_PASS_UNKNOWN
from media_preview_generator.markers.source_counts import DecidedByTally
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.web.jobs import JobManager, JobStatus
from media_preview_generator.web.settings_manager import reset_settings_manager

PUBLISHED, WAITING, FAILED, MISSING = "markers_published", "markers_waiting", "failed", "skipped_file_not_found"


def server_row(status: str, code: str = "") -> dict:
    return {
        "server_id": "jf-1",
        "server_name": "Jellyfin",
        "server_type": "jellyfin",
        "status": status,
        "message": "",
        **({"reason_code": code} if code else {}),
    }


# What a run says about one file: its outcome and its servers' rows.
WRITTEN = (PUBLISHED, [server_row("markers_written")])
NOT_INDEXED = (WAITING, [server_row(WAITING, NOT_IN_LIBRARY)])
BUSY_FILE = (WAITING, [server_row(WAITING, FILE_BUSY)])
PLEX_PASS_UNCHECKED = (WAITING, [server_row(WAITING, PLEX_PASS_UNKNOWN)])
BUSY_DATABASE = (FAILED, [server_row(FAILED, PLEX_DB_BUSY)])
BROKEN = (FAILED, [])
NOT_FOUND = (MISSING, [])

CHAPTERS = {MarkerType.INTRO: "chapters"}
ONLINE = {MarkerType.INTRO: "theintrodb"}


class ScriptedDispatcher:
    """Finishes every submitted file at once with the outcome the test gave it."""

    def __init__(self, world):
        self.world = world
        self.worker_pool = MagicMock()
        self.cancelled = []

    def submit_items(self, *, job_id, items, carried_outcome=None, **_kwargs):
        world = self.world
        counts = Counter(carried_outcome or {})
        for item in items:
            path = item.canonical_path
            outcome, rows = world.files[path]
            if outcome not in (FAILED, MISSING) and rows != BUSY_FILE[1]:
                world.ctx.decided_by.add(world.groups.get(path, {}))
            counts[outcome] += 1
            world.callbacks[job_id](path, outcome, "", "Lookup", servers=rows)
        if world.during_run is not None:
            world.during_run(job_id)
        tracker = MagicMock(priority=2)
        tracker.wait.return_value = True
        tracker.get_result.return_value = {"cancelled": False, "outcome": dict(counts)}
        return tracker

    def update_job_priority(self, job_id, priority):
        pass

    def cancel_job(self, job_id):
        self.cancelled.append(job_id)


class World:
    """One app: its job manager, the files on its disks, and what the next run says about them."""

    def __init__(self, jm, settings):
        self.jm = jm
        self.settings = settings
        self.files: dict[str, tuple[str, list]] = {}
        self.groups: dict[str, dict[MarkerType, str]] = {}
        self.local: dict[str, str] = {}
        self.listing: list[str] = []
        self.listing_warnings: list[str] = []
        self.budget_warnings: list[str] = []
        self.callbacks: dict[str, object] = {}
        self.contexts: list = []
        self.during_run = None
        self.dispatcher = ScriptedDispatcher(self)

    @property
    def ctx(self):
        return self.contexts[-1]

    def build_context(self, **kwargs):
        ctx = MagicMock()
        ctx.force = kwargs["force"]
        ctx.decided_by = DecidedByTally()
        ctx.take_missing.return_value = 0
        ctx.busy_promised.return_value = set()
        ctx.summary_lines.return_value = []
        self.contexts.append(ctx)
        return ctx

    def build_items(self, cfg, **_kwargs):
        sent = {self.local.get(path, path): path for path in cfg.get("file_paths") or []}
        items = [ProcessableItem(canonical_path=path, server_id="") for path in sent or self.listing]
        return items, [] if sent else list(self.listing_warnings), sent

    def job(self, paths=(), **config):
        """A job of these files, or of a library listing them (no ``source`` sends its files then)."""
        config = {"source": "sonarr", "file_paths": list(paths), "libraries": [], **config}
        return self.jm.create_job(library_name="Show", config=config, kind="intro_credits")

    def run(self, job):
        job_runner.run_intro_credits_job(job.id)
        return self.jm.get_job(job.id)

    def retries(self, head) -> list:
        return [job for job in self.jm.get_all_jobs() if (job.config or {}).get("parent_job_id") == head.id]

    def run_retries(self, head):
        """Run each retry as it is queued until the chain queues no other."""
        done: set[str] = set()
        while left := [job for job in self.retries(head) if job.id not in done]:
            done.add(left[0].id)
            self.run(left[0])
        return self.jm.get_job(head.id)

    def outcome(self, job) -> dict[str, int]:
        return {key: count for key, count in (self.jm.get_job(job.id).progress.outcome or {}).items() if count}


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "settings"))
    reset_settings_manager()
    jm = JobManager(config_dir=str(tmp_path / "config"))
    values = {"log_level": "INFO", "webhook_retry_count": 3, "webhook_retry_delay": 30}
    settings = MagicMock(processing_paused=False)
    settings.get.side_effect = lambda key, default=None: values.get(key, default)
    world = World(jm, values)
    world.sm = settings
    gate = MagicMock()
    gate.acquire.return_value = True
    world.gate = gate
    registry = MagicMock()
    registry.configs.return_value = []
    for module in (job_runner, triggers):
        monkeypatch.setattr(module, "get_job_manager", lambda: jm)
    monkeypatch.setattr(job_runner, "get_settings_manager", lambda: settings)
    monkeypatch.setattr(job_runner, "get_job_gate", lambda: gate)
    monkeypatch.setattr(job_runner, "wait_for_capacity", lambda *a, **k: True)
    monkeypatch.setattr(job_runner, "runtime_capacity", lambda kind: {"open": 1})
    monkeypatch.setattr(job_runner, "admission_options", lambda *a, **k: {})
    monkeypatch.setattr(job_runner, "run_detector_checks", lambda ffmpeg: None)
    monkeypatch.setattr(job_runner, "load_config", lambda: SimpleNamespace(ffmpeg_path="ffmpeg"))
    monkeypatch.setattr(job_runner, "_build_multi_server_registry", lambda: registry)
    monkeypatch.setattr(job_runner, "build_context", world.build_context)
    monkeypatch.setattr(job_runner, "build_items", world.build_items)
    monkeypatch.setattr(job_runner, "SeasonReadAhead", MagicMock())
    monkeypatch.setattr(job_runner, "kind_handlers", MagicMock())
    monkeypatch.setattr(job_runner, "_start_dispatcher", lambda *a, **k: world.dispatcher)
    monkeypatch.setattr(job_runner, "budget_exhausted_warnings", lambda ctx: list(world.budget_warnings))
    monkeypatch.setattr(job_runner, "stored_groups", lambda store, path: world.groups.get(path, {}))
    monkeypatch.setattr(job_runner.share, "send_ready", lambda **kwargs: [])
    monkeypatch.setattr(
        job_runner, "set_file_result_callback", lambda fn, job_id: world.callbacks.__setitem__(job_id, fn)
    )
    world.started = MagicMock()
    monkeypatch.setattr(job_runner, "start_intro_credits_job_async", world.started)
    # A retry is always due: the tests of the wait move the clock themselves.
    monkeypatch.setattr(job_runner, "_utcnow", lambda: datetime.now(UTC) + timedelta(days=1))
    yield world
    jm.close()
    reset_settings_manager()


class TestForcedRetry:
    """A forced job's retry is forced only for a file its run never reached: another job was running it."""

    @pytest.mark.parametrize(
        ("result", "forced"),
        [(BUSY_FILE, True), (NOT_INDEXED, False), (PLEX_PASS_UNCHECKED, False), (BUSY_DATABASE, False)],
        ids=["busy-file", "not-indexed", "plex-pass", "busy-database"],
    )
    def test_by_what_the_file_waits_for(self, world, result, forced):
        world.files = {"/m/a.mkv": result}
        head = world.run(world.job(world.files, source="inspector", force=True))
        (retry,) = world.retries(head)
        assert bool(retry.config.get("force")) is forced
        world.run(retry)
        assert world.contexts[-1].force is forced

    def test_a_job_that_isnt_forced_never_forces_its_retry(self, world):
        world.files = {"/m/a.mkv": BUSY_FILE}
        head = world.run(world.job(world.files))
        assert not world.retries(head)[0].config.get("force")

    def test_a_busy_file_past_the_retrys_limit_forces_nothing(self, world, monkeypatch):
        monkeypatch.setattr(job_runner, "MAX_RETRY_FILES", 1)
        world.files = {"/m/a.mkv": NOT_INDEXED, "/m/b.mkv": BUSY_FILE}
        head = world.run(world.job(world.files, source="manual", force=True))
        (retry,) = world.retries(head)
        assert retry.config["file_paths"] == ["/m/a.mkv"] and not retry.config.get("force")


class TestRetryThatCannotStart:
    def test_the_created_retry_fails_and_the_job_counts_no_retry(self, world):
        world.started.side_effect = RuntimeError("can't start new thread")
        world.files = {"/m/a.mkv": NOT_FOUND}
        head = world.run(world.job(world.files))
        (retry,) = world.retries(head)
        assert (retry.status, retry.error) == (
            JobStatus.FAILED,
            "Couldn't start this job: RuntimeError: can't start new thread",
        )
        assert head.status is JobStatus.FAILED and "weren't found on disk" in head.error
        assert any("couldn't be started" in line for line in world.jm.get_logs(head.id))


class TestTheVisibleJobFollowsItsRetrysWait:
    @pytest.fixture
    def waiting(self, world):
        world.files = {**{f"/m/{n}.mkv": WRITTEN for n in range(4)}, "/m/b.mkv": NOT_INDEXED}
        head = world.run(world.job(world.files))
        world.jm.update_progress(head.id, percent=100, processed_items=5, total_items=5)
        return head, world.retries(head)[0]

    def test_a_pause_moves_its_countdown_and_its_own_counts_stay(self, world, waiting, monkeypatch):
        head, retry = waiting
        due = datetime.fromisoformat(retry.config["retry_not_before"])
        now = {"t": due - timedelta(seconds=60)}
        monkeypatch.setattr(job_runner, "_utcnow", lambda: now["t"])
        shown = []

        def fake_sleep(_seconds):
            progress = world.jm.get_job(head.id).progress
            shown.append((progress.retry_eta, progress.processed_items, progress.total_items))
            now["t"] += timedelta(seconds=30)
            world.sm.processing_paused = len(shown) == 1  # paused for the second 30 s

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=fake_sleep))
        world.run(retry)
        moved = (due + timedelta(seconds=30)).isoformat()
        assert shown == [(due.isoformat(), 5, 5), (due.isoformat(), 5, 5), (moved, 5, 5)]

    def test_it_says_its_retry_waits_for_a_start_up_slot(self, world, waiting, monkeypatch):
        head, retry = waiting
        seen = []

        def acquire(*, on_wait, **_kwargs):
            for busy in (3, 3, 2):  # the gate calls this every second
                on_wait(busy)
                shown = world.jm.get_job(head.id)
                seen.append((shown.status, shown.config["last_outcome"], shown.progress.current_item))
            return True

        world.gate.acquire.side_effect = acquire
        saves = MagicMock(side_effect=world.jm.upsert_retry_chain_job)
        monkeypatch.setattr(world.jm, "upsert_retry_chain_job", saves)
        world.run(retry)
        assert seen == [
            (JobStatus.PENDING, "queued_for_slot", job_runner.format_wait_message(busy)) for busy in (3, 3, 2)
        ]
        # Saving the job and telling every open Jobs page once per change, not once a second.
        assert [call.kwargs["wait_active"] for call in saves.call_args_list if "wait_active" in call.kwargs] == [3, 2]
