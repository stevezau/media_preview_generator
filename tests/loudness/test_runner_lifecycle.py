"""How the shared audio runner fails, cancels, retries and starts a job, with a real job manager and dispatcher."""

from __future__ import annotations

import dataclasses
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator import shutdown
from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.audio_jobs.kind import FAILED, FILE_NOT_FOUND, server_row
from media_preview_generator.job_kinds import ItemOutcome
from media_preview_generator.jobs import admission
from media_preview_generator.jobs import lifecycle as job_lifecycle
from media_preview_generator.jobs.lifecycle import FILES_SEALED, SlotWait
from media_preview_generator.jobs.worker import is_job_thread_for
from media_preview_generator.loudness import job
from media_preview_generator.processing.file_waits import LEAVE_AFTER_S
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerConfig, ServerType
from media_preview_generator.web.job_models import RETRY_HELD_UNTIL, RETRY_WAIT_LEFT, Job, JobStatus
from tests.helpers.fake_clock import patch_wait_clock
from tests.helpers.waiting import wait_for

from .conftest import Lifecycle

TOKEN = "s3cr3tPlexTokenValue"


def _pending(lifecycle: Lifecycle, **config: object) -> Job:
    return lifecycle.manager.create_job(kind="loudness", config={"kind": "loudness", "source": "manual", **config})


def _plex(server_id: str, name: str) -> ServerConfig:
    return ServerConfig(
        id=server_id, name=name, type=ServerType.PLEX, enabled=True, url="http://plex.invalid", auth={}, libraries=[]
    )


def test_a_job_whose_setup_fails_is_settled_and_frees_its_thread(lifecycle: Lifecycle) -> None:
    lifecycle.settings["log_level"] = "LOUD"  # loguru refuses the job's log handler

    parent = lifecycle.start([lifecycle.add_file("a.mkv")])

    assert parent.status is JobStatus.FAILED
    assert "LOUD" in parent.error
    assert not is_job_thread_for(threading.get_ident(), parent.id)
    assert not [thread for thread in threading.enumerate() if thread.name == f"job-log-{parent.id[:8]}"]
    assert lifecycle.analyses == []


def test_a_retry_whose_setup_fails_settles_the_job_it_belongs_to(lifecycle: Lifecycle) -> None:
    parent = lifecycle.start([lifecycle.add_file("a.mkv")])
    (child,) = lifecycle.children(parent)
    lifecycle.settings["log_level"] = "LOUD"

    lifecycle.retry(child)

    assert child.status is JobStatus.FAILED
    assert parent.status is JobStatus.FAILED
    assert "LOUD" in parent.error


def test_a_missing_server_configuration_is_told_without_an_exception_name(lifecycle: Lifecycle, monkeypatch) -> None:
    monkeypatch.setattr(audio_runner, "build_multi_server_registry", lambda: None)

    parent = lifecycle.start([lifecycle.add_file("a.mkv")])

    assert parent.status is JobStatus.FAILED
    assert parent.error == "Couldn't load the media servers configuration"


def test_an_unexpected_error_puts_its_traceback_in_the_app_log_only_and_masks_the_token(
    lifecycle: Lifecycle, monkeypatch, loguru_caplog
) -> None:
    def broken() -> None:
        raise ValueError(f"bad reply from http://plex.invalid/?X-Plex-Token={TOKEN}")

    monkeypatch.setattr(audio_runner, "load_config", broken)

    parent = lifecycle.start([lifecycle.add_file("a.mkv")])

    (traceback_line,) = [r.getMessage() for r in loguru_caplog.records if "Traceback of" in r.getMessage()]
    assert parent.id in traceback_line
    assert "test_runner_lifecycle.py" in traceback_line and "in broken" in traceback_line
    job_log = "\n".join(lifecycle.manager.get_logs(parent.id))
    assert "failed: ValueError: bad reply" in job_log
    assert "Traceback" not in job_log
    assert TOKEN not in traceback_line + job_log + parent.error


@pytest.mark.parametrize("attempt", [0, 1], ids=["first try", "a retry"])
def test_a_retry_that_couldnt_be_queued_says_so_on_the_job(
    lifecycle: Lifecycle, monkeypatch, loguru_caplog, attempt: int
) -> None:
    lifecycle.settings["webhook_retry_count"] = 3
    path = lifecycle.add_file("waiting.mkv")
    parent = lifecycle.start([path]) if attempt else None

    def full(**kwargs: object) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(job, "create_loudness_job", full)
    if parent is None:
        parent = lifecycle.start([path])
    else:
        lifecycle.retry(lifecycle.children(parent)[0])

    assert parent.status is JobStatus.FAILED
    assert "Couldn't queue a retry for 1 file(s): OSError: no space left on device" in parent.error
    # Retries were still to come, so nothing ran out.
    assert "1 file(s) still waiting for Plex or the disk. Check the Files panel." in parent.error
    assert re.search(r"after \d+ retr", parent.error) is None
    assert any("Traceback of" in r.getMessage() and "in full" in r.getMessage() for r in loguru_caplog.records)


@pytest.mark.parametrize(
    ("step", "line"),
    [
        ("wait_for_retry_time", "WARNING - Job cancelled while waiting to start"),
        ("hold_pause_from_before_restart", "WARNING - Job cancelled while paused"),
        ("wait_for_capacity", "WARNING - Job cancelled while waiting to start"),
    ],
)
def test_a_job_cancelled_before_it_starts_says_what_it_was_waiting_for(
    lifecycle: Lifecycle, monkeypatch, step: str, line: str
) -> None:
    entry = _pending(lifecycle, file_paths=[lifecycle.add_file("a.mkv")])
    entry.paused = step == "hold_pause_from_before_restart"
    target = job_lifecycle if step == "wait_for_capacity" else audio_runner
    monkeypatch.setattr(target, step, lambda *args, **kwargs: False)

    job.run_loudness_job(entry.id)

    assert entry.status is JobStatus.CANCELLED
    logged = [text for text in lifecycle.manager.get_logs(entry.id) if "Job cancelled while" in text]
    assert len(logged) == 1 and logged[0].endswith(line)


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


def test_a_start_from_an_older_config_snapshot_keeps_files_that_joined_since(lifecycle: Lifecycle, monkeypatch) -> None:
    entry = _pending(lifecycle, file_paths=["/m/a.mkv"])
    snapshot = {**entry.config, "force_fire_now": True}
    lifecycle.manager.merge_job_config(entry.id, {"file_paths": ["/m/a.mkv", "/m/b.mkv"], FILES_SEALED: True})
    snapshot[FILES_SEALED] = False
    monkeypatch.setattr(admission, "_inflight_jobs", {entry.id})  # merge only: no thread
    merge = lifecycle.manager.merge_job_config
    locked: list[bool] = []
    monkeypatch.setattr(
        lifecycle.manager,
        "merge_job_config",
        lambda *args: (locked.append(audio_runner.WEBHOOK_JOIN_LOCK.locked()), merge(*args))[1],
    )

    audio_runner.start_kind_job_async(entry.id, job.LOUDNESS_KIND, snapshot)

    assert entry.config["file_paths"] == ["/m/a.mkv", "/m/b.mkv"]
    assert entry.config[FILES_SEALED] is True
    assert entry.config["force_fire_now"] is True
    assert locked == [True]


def test_a_start_from_an_older_config_snapshot_keeps_the_due_time_and_what_a_pause_left(
    lifecycle: Lifecycle, monkeypatch
) -> None:
    entry = _pending(lifecycle, file_paths=["/m/a.mkv"], retry_not_before="2026-10-06T01:02:00+00:00")
    snapshot = {**entry.config, RETRY_WAIT_LEFT: 90, RETRY_HELD_UNTIL: "2026-10-06T01:01:00+00:00"}
    moved = {"retry_not_before": "2026-10-06T01:10:00+00:00", RETRY_HELD_UNTIL: "2026-10-06T01:12:00+00:00"}
    lifecycle.manager.merge_job_config(entry.id, moved)
    monkeypatch.setattr(admission, "_inflight_jobs", {entry.id})  # merge only: no thread

    audio_runner.start_kind_job_async(entry.id, job.LOUDNESS_KIND, snapshot)

    assert {key: entry.config.get(key) for key in (*moved, RETRY_WAIT_LEFT)} == {**moved, RETRY_WAIT_LEFT: None}


def test_a_retry_started_during_a_pause_keeps_its_countdown(lifecycle: Lifecycle, monkeypatch) -> None:
    due = datetime.now(UTC) + timedelta(seconds=600)
    entry = _pending(lifecycle, file_paths=["/m/a.mkv"], retry_not_before=due.isoformat())
    monkeypatch.setattr(audio_runner, "get_settings_manager", lambda: SimpleNamespace(processing_paused=True))

    audio_runner.run_kind_job(entry.id, job.LOUDNESS_KIND)

    assert entry.status is JobStatus.PENDING
    assert entry.config[RETRY_WAIT_LEFT] == pytest.approx(600, abs=30)


def test_a_retry_waiting_for_its_slot_saves_its_jobs_row_only_when_the_count_changes(
    lifecycle: Lifecycle, monkeypatch
) -> None:
    parent = lifecycle.start([lifecycle.add_file("a.mkv")])
    (child,) = lifecycle.children(parent)
    states: list[int] = []
    save = lifecycle.manager.upsert_retry_chain_job

    def record(**kwargs: object) -> Job | None:
        if kwargs["outcome"] == "queued_for_slot":
            states.append(kwargs["wait_active"])
        return save(**kwargs)

    def acquire(**kwargs: object) -> bool:
        for busy in (3, 3, 2):  # the gate calls this every second
            kwargs["on_wait"](busy)
        return True

    monkeypatch.setattr(lifecycle.manager, "upsert_retry_chain_job", record)
    monkeypatch.setattr(job_lifecycle, "get_job_gate", lambda: MagicMock(acquire=acquire))

    lifecycle.retry(child)

    assert states == [3, 2]


def test_a_retry_that_waited_for_workers_again_says_it_waits_for_a_slot(lifecycle: Lifecycle, monkeypatch) -> None:
    """Waiting for workers puts its own text on the visible job, so the slot's is due again though its count is not
    new."""
    parent = lifecycle.start([lifecycle.add_file("a.mkv")])
    (child,) = lifecycle.children(parent)
    states: list[str] = []
    save = lifecycle.manager.upsert_retry_chain_job
    monkeypatch.setattr(
        lifecycle.manager,
        "upsert_retry_chain_job",
        lambda **kwargs: (states.append(kwargs["outcome"]), save(**kwargs))[1],
    )

    def take(*args: object, on_wait: Callable, before_gate: Callable, **kwargs: object) -> SlotWait:
        for _ in range(2):  # the workers close in between and open again
            before_gate()
            on_wait(3)
        return SlotWait.TAKEN

    monkeypatch.setattr(audio_runner, "take_start_slot", take)

    lifecycle.retry(child)

    assert states.count("queued_for_slot") == 2


@pytest.mark.parametrize("resumed", [True, False], ids=["resumed before its thread ended", "still paused"])
def test_a_job_that_stopped_for_pause_all_starts_again_only_if_already_resumed(
    lifecycle: Lifecycle, monkeypatch, resumed: bool
) -> None:
    entry = _pending(lifecycle, file_paths=["/m/a.mkv"])
    claimed: set[str] = set()
    monkeypatch.setattr(admission, "_inflight_jobs", claimed)
    settings = SimpleNamespace(processing_paused=True)
    monkeypatch.setattr(audio_runner, "get_settings_manager", lambda: settings)
    monkeypatch.setattr(job_lifecycle, "get_job_manager", lambda: lifecycle.manager)
    monkeypatch.setattr(job_lifecycle, "get_settings_manager", lambda: settings)
    monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda: settings)
    restarted: list[tuple[str, bool]] = []
    start = audio_runner.start_kind_job_async
    monkeypatch.setattr(
        audio_runner, "start_kind_job_async", lambda job_id, *_: restarted.append((job_id, job_id in claimed))
    )
    threads: list[Callable] = []
    monkeypatch.setattr(admission.threading, "Thread", lambda target, **_: threads.append(target) or MagicMock())
    spec = dataclasses.replace(
        job.LOUDNESS_KIND, run=lambda job_id: audio_runner.run_kind_job(job_id, job.LOUDNESS_KIND)
    )

    real_finish = admission.finish_admission

    def finish(*args: object) -> None:
        settings.processing_paused = not resumed  # the resume lands while the job is still claimed
        real_finish(*args)

    monkeypatch.setattr(admission, "finish_admission", finish)
    start(entry.id, spec)
    threads[0]()

    assert restarted == ([(entry.id, False)] if resumed else [])


@pytest.mark.parametrize("status", [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED])
def test_a_job_that_ended_while_parked_is_not_run_again(lifecycle: Lifecycle, status: JobStatus) -> None:
    entry = _pending(lifecycle, file_paths=[lifecycle.add_file("a.mkv")])
    entry.status = status

    job.run_loudness_job(entry.id)

    assert entry.status is status
    assert lifecycle.analyses == []


def test_a_retry_status_that_cant_be_saved_does_not_fail_the_job(lifecycle: Lifecycle, monkeypatch) -> None:
    monkeypatch.setattr(lifecycle.manager, "upsert_retry_chain_job", MagicMock(side_effect=OSError("disk full")))

    parent = lifecycle.start([lifecycle.add_file("waiting.mkv")])

    assert parent.status is not JobStatus.FAILED
    assert len(lifecycle.children(parent)) == 1


def test_an_empty_retry_a_stop_leaves_for_the_next_start_keeps_its_chain_open(
    lifecycle: Lifecycle, monkeypatch
) -> None:
    parent = lifecycle.start([lifecycle.add_file("waiting.mkv")])
    (retry,) = lifecycle.children(parent)
    monkeypatch.setattr(audio_runner, "build_items", lambda cfg, **kwargs: ([], [], {}))
    monkeypatch.setattr(shutdown, "_shutting_down", True)

    lifecycle.retry(retry)

    assert retry.status is JobStatus.RUNNING
    assert parent.status is JobStatus.RUNNING


@pytest.mark.parametrize("status", [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED])
def test_a_start_of_a_finished_job_runs_nothing(lifecycle: Lifecycle, monkeypatch, status: JobStatus) -> None:
    entry = _pending(lifecycle, file_paths=["/m/a.mkv"])
    entry.status = status
    thread = MagicMock()
    monkeypatch.setattr(admission.threading, "Thread", thread)
    claimed: set[str] = set()
    monkeypatch.setattr(admission, "_inflight_jobs", claimed)

    audio_runner.start_kind_job_async(entry.id, job.LOUDNESS_KIND)

    thread.assert_not_called()
    assert claimed == set()


@pytest.mark.parametrize("lifecycle", [2], indirect=True)
def test_two_jobs_on_one_file_analyse_it_once(lifecycle: Lifecycle, monkeypatch) -> None:
    lifecycle.api_ready = True
    path = lifecycle.add_file("a.mkv")
    started, release = threading.Event(), threading.Event()

    def blocked_popen(command: list[str], **kwargs: object) -> SimpleNamespace:
        # Only the analysis: a check starts processes too (plexapi's first import, ffmpeg -version), and job one
        # blocked there holds no lock and keeps the one checking thread from job two.
        if "-map" in command:
            started.set()
            assert release.wait(20)
        return lifecycle.popen(command, **kwargs)

    monkeypatch.setattr(job.analyze.subprocess, "Popen", blocked_popen)
    first = lifecycle.create([path])
    first_thread = lifecycle.run_in_thread(first.id)
    assert started.wait(20)
    second = lifecycle.create([path])
    second_thread = lifecycle.run_in_thread(second.id)
    lifecycle.wait_until_held(second.id)
    release.set()
    for thread in (first_thread, second_thread):
        thread.join(20)
        assert not thread.is_alive()

    assert lifecycle.analyses == [(path, 1)]
    assert first.status is JobStatus.COMPLETED, first.error
    assert second.status is JobStatus.COMPLETED, second.error
    assert {k: n for k, n in second.progress.outcome.items() if n} == {job.UP_TO_DATE: 1}


def _blocked_first_job(lifecycle: Lifecycle, monkeypatch) -> tuple[str, threading.Event, Job, threading.Thread]:
    """Job one blocked in its analysis of a file; setting the event lets it finish."""
    lifecycle.api_ready = True
    path = lifecycle.add_file("a.mkv")
    started, release = threading.Event(), threading.Event()

    def blocked_popen(command: list[str], **kwargs: object) -> SimpleNamespace:
        if "-map" in command:
            started.set()
            assert release.wait(20)
        return lifecycle.popen(command, **kwargs)

    monkeypatch.setattr(job.analyze.subprocess, "Popen", blocked_popen)
    first = lifecycle.create([path])
    thread = lifecycle.run_in_thread(first.id)
    assert started.wait(20)
    return path, release, first, thread


def _finish_first(lifecycle: Lifecycle, first: Job, release: threading.Event, thread: threading.Thread) -> None:
    lifecycle.manager.request_resume(first.id, only_paused_by_schedule=True)
    release.set()
    thread.join(20)
    assert not thread.is_alive()


def _assert_left_to_the_paused_job(lifecycle: Lifecycle, second: Job, path: str) -> None:
    assert second.status is JobStatus.COMPLETED, second.error
    assert second.error is None
    assert {k: n for k, n in second.progress.outcome.items() if n} == {job.LEFT_TO_JOB: 1}
    assert lifecycle.rows(second)[path]["reason"] == "Another job is analysing this file and is paused"
    assert lifecycle.children(second) == []
    log = lifecycle.manager.get_logs(second.id)
    assert len([line for line in log if "This job leaves the file to it" in line]) == 1, log


def test_a_job_leaves_a_file_to_the_paused_job_holding_it_without_a_worker(lifecycle: Lifecycle, monkeypatch) -> None:
    # One worker, and job one keeps it: job two can only end from the checking stage.
    path, release, first, thread = _blocked_first_job(lifecycle, monkeypatch)
    try:
        assert lifecycle.manager.request_pause(first.id, by_schedule=True)
        second = lifecycle.start([path])
        assert thread.is_alive()
        _assert_left_to_the_paused_job(lifecycle, second, path)
    finally:
        _finish_first(lifecycle, first, release, thread)
    assert first.status is JobStatus.COMPLETED, first.error
    assert lifecycle.analyses == [(path, 1)]


@pytest.mark.parametrize("lifecycle", [2], indirect=True)
def test_a_job_whose_worker_finds_the_holder_paused_leaves_the_file_to_it(lifecycle: Lifecycle, monkeypatch) -> None:
    at_the_lock, take_it = threading.Event(), threading.Event()
    real_try_hold = audio_runner._ANALYSING.try_hold
    calls: list[object] = []

    def try_hold(key, timeout):
        calls.append(key)
        # Job two's worker stops short of the lock, so job one is paused after job two's check let the file through.
        if len(calls) == 2:
            at_the_lock.set()
            assert take_it.wait(20)
        return real_try_hold(key, timeout)

    monkeypatch.setattr(audio_runner._ANALYSING, "try_hold", try_hold)
    path, release, first, thread = _blocked_first_job(lifecycle, monkeypatch)
    try:
        second = lifecycle.create([path])
        second_thread = lifecycle.run_in_thread(second.id)
        assert at_the_lock.wait(20)
        assert lifecycle.manager.request_pause(first.id, by_schedule=True)
        take_it.set()
        second_thread.join(20)
        assert not second_thread.is_alive()
        _assert_left_to_the_paused_job(lifecycle, second, path)
        assert not [line for line in lifecycle.manager.get_logs(second.id) if "checks it again" in line]
    finally:
        take_it.set()
        _finish_first(lifecycle, first, release, thread)
    assert lifecycle.analyses == [(path, 1)]


@pytest.mark.parametrize("lifecycle", [2], indirect=True)
def test_a_file_put_aside_is_given_up_once_the_holding_job_has_stayed_paused(lifecycle: Lifecycle, monkeypatch) -> None:
    clock = patch_wait_clock(monkeypatch, audio_runner)
    path, release, first, thread = _blocked_first_job(lifecycle, monkeypatch)
    try:
        second = lifecycle.create([path])
        second_thread = lifecycle.run_in_thread(second.id)
        lifecycle.wait_until_held(second.id)
        assert lifecycle.manager.request_pause(first.id, by_schedule=True)
        # The dispatch loop has seen the pause, and keeps the file until the delay is over.
        wait_for(lambda: clock.looks >= 3, timeout=20, what="the second job to look at the paused holder")
        assert second_thread.is_alive()
        assert lifecycle.dispatcher._trackers[second.id].held
        clock.advance(LEAVE_AFTER_S)
        second_thread.join(20)
        assert not second_thread.is_alive()
        assert thread.is_alive()
        _assert_left_to_the_paused_job(lifecycle, second, path)
    finally:
        _finish_first(lifecycle, first, release, thread)
    assert lifecycle.analyses == [(path, 1)]


@pytest.mark.parametrize("lifecycle", [2], indirect=True)
def test_a_file_stays_aside_while_the_holding_job_is_paused_by_hand(lifecycle: Lifecycle, monkeypatch) -> None:
    clock = patch_wait_clock(monkeypatch, audio_runner)
    path, release, first, thread = _blocked_first_job(lifecycle, monkeypatch)
    try:
        second = lifecycle.create([path])
        second_thread = lifecycle.run_in_thread(second.id)
        lifecycle.wait_until_held(second.id)
        # A pause by hand lets the running file finish, so the file is still on its way.
        assert lifecycle.manager.request_pause(first.id)
        tracker = lifecycle.dispatcher._trackers[second.id]
        ((_due, item),) = tracker.held
        wait = tracker.file_state(item.canonical_path).wait
        assert wait.ready() is False
        clock.advance(LEAVE_AFTER_S)
        assert wait.ready() is False
    finally:
        release.set()
    for running in (thread, second_thread):
        running.join(20)
        assert not running.is_alive()
    assert lifecycle.analyses == [(path, 1)]
    assert {k: n for k, n in second.progress.outcome.items() if n} == {job.UP_TO_DATE: 1}


def test_dropping_cached_reads_shows_what_another_job_recorded(lifecycle: Lifecycle) -> None:
    ctx = job.LoudnessContext(registry=MagicMock(), ffmpeg="ffmpeg")
    assert ctx.measured_records() == {}
    assert ctx.silent_keys() == frozenset()
    assert job.measured.record("plex", "abc", 1, "aac", fingerprint="f")
    assert job.silent.record("abc", 2, "aac")
    assert ctx.measured_records() == {}  # kept for the job until dropped
    assert ctx.silent_keys() == frozenset()

    ctx.forget_cached_reads()

    assert set(ctx.measured_records()) == {("plex", "abc", 1, "aac")}
    assert ctx.silent_keys() == {("abc", 2, "aac")}


def test_a_job_reads_each_of_its_records_again_once_another_job_finished_a_file(monkeypatch, tmp_path) -> None:
    reads: list[str] = []

    def reading(name: str, value: object):
        def read(*args: object) -> object:
            reads.append(name)
            return value

        return read

    monkeypatch.setattr(job.silent, "read_keys", reading("silent", frozenset()))
    monkeypatch.setattr(job.measured, "read_records", reading("measured", {}))
    monkeypatch.setattr(job.undecodable, "read_skipped_keys", reading("undecodable", frozenset()))
    monkeypatch.setattr(job.undecodable, "ffmpeg_identity", lambda _binary: "ffmpeg 8")

    def check_item(item, *, ctx) -> None:
        ctx.silent_keys()
        ctx.measured_records()
        ctx.undecodable_keys()

    monkeypatch.setattr(job, "check_item", check_item)
    monkeypatch.setattr(job, "process_item", lambda item, **kwargs: ItemOutcome(job.WRITTEN, ""))
    mine, other = (job.kind_handlers(job.LoudnessContext(registry=MagicMock(), ffmpeg="ffmpeg")) for _ in range(2))
    item = ProcessableItem(canonical_path=str(tmp_path / "a.mkv"), server_id="", title="a")
    mine.check_fn(item)
    mine.check_fn(item)
    assert sorted(reads) == ["measured", "silent", "undecodable"]

    other.process_fn(item)
    mine.check_fn(item)

    assert sorted(reads) == ["measured", "measured", "silent", "silent", "undecodable", "undecodable"]
