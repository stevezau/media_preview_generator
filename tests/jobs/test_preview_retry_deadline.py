"""Preview retry backoff survives restarts without renewing its saved deadline."""

import threading
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from media_preview_generator.jobs import preview_wait, start
from media_preview_generator.jobs.run_result import RunResult
from media_preview_generator.web.jobs import get_job_manager

NOW = datetime(2026, 10, 6, 1, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("saved", "seconds"),
    [
        ("2026-10-06T00:59:00+00:00", -60),
        ("2026-10-06T01:00:00+00:00", 0),
        ("2026-10-06T01:00:03.200000+00:00", 3.2),
        ("2026-10-06T12:00:03.200000+11:00", 3.2),
        ("2026-10-06T01:00:03", 3),
        (None, 300),
        ("", 300),
        ("invalid", 300),
        (123, 300),
    ],
)
def test_saved_deadline_is_utc_and_does_not_restart_the_original_delay(saved, seconds):
    due = preview_wait._preview_retry_deadline({"scheduled_at": saved, "retry_delay": 300}, NOW)
    assert due == NOW + timedelta(seconds=seconds)
    assert due.tzinfo is UTC


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz else NOW.replace(tzinfo=None)


@pytest.mark.parametrize(
    ("saved", "expected_sleeps", "expected_wait"),
    [
        ("2026-10-06T00:59:00+00:00", [], 0),
        ("2026-10-06T01:00:00+00:00", [], 0),
        ("2026-10-06T01:00:03.200000+00:00", [2, 2], 4),
        (None, [2, 2, 1], 5),
        ("invalid", [2, 2, 1], 5),
    ],
)
def test_real_preview_runner_waits_only_remaining_time_and_persists_deadline(
    job_runner_app,
    monkeypatch,
    saved,
    expected_sleeps,
    expected_wait,
):
    manager = get_job_manager()
    entry = manager.create_job(
        config={
            "is_retry": True,
            "webhook_paths": ["/m/a.mkv"],
            "retry_delay": 5,
            "scheduled_at": saved,
            "server_id": "plex-1",
            "force_generate": True,
        }
    )
    sleeps = []
    test_thread = threading.get_ident()
    actual_sleep = time.sleep
    persisted = []
    progress = []
    original_progress = manager.update_progress

    def update(job_id, **kwargs):
        progress.append(kwargs)
        return original_progress(job_id, **kwargs)

    def sleep(seconds):
        if threading.get_ident() != test_thread or seconds < 0.5:
            return actual_sleep(seconds)
        sleeps.append(seconds)
        persisted.append(dict(manager.get_job(entry.id).config))

    monkeypatch.setattr(preview_wait, "datetime", FrozenDateTime)
    monkeypatch.setattr(manager, "update_progress", update)
    with (
        job_runner_app.app_context(),
        patch("time.sleep", side_effect=sleep),
        patch(
            "media_preview_generator.jobs.orchestrator.run_processing", return_value=RunResult(outcome={"generated": 1})
        ) as run,
    ):
        start.start_job_async(entry.id, entry.config)
    assert run.call_count == 1, entry.error
    assert run.call_args.kwargs["job_id"] == entry.id
    assert run.call_args.kwargs["priority"] == entry.priority
    assert run.call_args.args[0].server_id_filter == "plex-1"
    assert run.call_args.args[0].regenerate_thumbnails is True
    assert sleeps == expected_sleeps
    assert next(row["retry_wait_total"] for row in progress if row.get("retry_wait_total") is not None) == expected_wait
    due = preview_wait._preview_retry_deadline(entry.config, NOW)
    assert entry.config["scheduled_at"] == due.isoformat()
    assert all(row["scheduled_at"] == due.isoformat() for row in persisted)
    assert preview_wait._preview_retry_deadline(entry.config, NOW + timedelta(seconds=2)) == due


@pytest.mark.parametrize("action", ["cancel", "fire-now", "pause"])
def test_retry_countdown_preserves_cancel_fire_now_and_global_pause(job_runner_app, monkeypatch, action):
    from media_preview_generator.web.job_models import JobStatus
    from media_preview_generator.web.settings_manager import get_settings_manager

    manager = get_job_manager()
    settings = get_settings_manager()
    entry = manager.create_job(
        config={
            "is_retry": True,
            "webhook_paths": ["/m/a.mkv"],
            "retry_delay": 300,
            "scheduled_at": (NOW + timedelta(seconds=6)).isoformat(),
        }
    )
    sleeps = []
    test_thread = threading.get_ident()
    actual_sleep = time.sleep

    def sleep(seconds):
        if threading.get_ident() != test_thread or seconds < 0.5:
            return actual_sleep(seconds)
        sleeps.append(seconds)
        if len(sleeps) == 1:
            if action == "cancel":
                manager.request_cancellation(entry.id)
                manager.cancel_job(entry.id)
            elif action == "fire-now":
                manager.merge_job_config(entry.id, {"force_fire_now": True})
            else:
                settings.processing_paused = True
        elif action == "pause" and seconds == 0.5:
            settings.processing_paused = False

    monkeypatch.setattr(preview_wait, "datetime", FrozenDateTime)
    with (
        job_runner_app.app_context(),
        patch("time.sleep", side_effect=sleep),
        patch(
            "media_preview_generator.jobs.orchestrator.run_processing", return_value=RunResult(outcome={"generated": 1})
        ) as run,
    ):
        start.start_job_async(entry.id, entry.config)
    assert sleeps == ([2, 0.5, 2, 2] if action == "pause" else [2])
    assert run.call_count == (0 if action == "cancel" else 1)
    if action != "cancel":
        assert run.call_args.kwargs["job_id"] == entry.id
        assert run.call_args.kwargs["priority"] == entry.priority
    if action == "cancel":
        assert entry.status is JobStatus.CANCELLED
    assert entry.config["scheduled_at"] == (NOW + timedelta(seconds=6)).isoformat()
    assert not settings.processing_paused


def _waiting_chain(manager, scheduled_at: datetime):
    """A chain head counting down to ``scheduled_at``, and its hidden retry job."""
    head = manager.create_job(library_name="Movies", config={})
    manager.upsert_retry_chain_job(
        attempt=1,
        max_attempts=3,
        next_run_at=scheduled_at.isoformat(),
        wait_seconds=6,
        outcome="scheduled",
        originating_job_id=head.id,
    )
    child = manager.create_job(
        config={
            "is_retry": True,
            "webhook_paths": ["/m/a.mkv"],
            "parent_job_id": head.id,
            "retry_attempt": 1,
            "max_retries": 3,
            "scheduled_at": scheduled_at.isoformat(),
        }
    )
    return head, child


def test_a_pause_that_moves_the_retry_moves_the_visible_jobs_countdown(job_runner_app, monkeypatch):
    from media_preview_generator.web.settings_manager import get_settings_manager

    manager = get_job_manager()
    settings = get_settings_manager()
    head, entry = _waiting_chain(manager, NOW + timedelta(seconds=6))
    clock = [NOW]
    head_etas = []
    test_thread = threading.get_ident()
    actual_sleep = time.sleep

    class Ticking(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0] if tz else clock[0].replace(tzinfo=None)

    def sleep(seconds):
        if threading.get_ident() != test_thread or seconds < 0.5:
            return actual_sleep(seconds)
        clock[0] += timedelta(seconds=seconds)
        head_etas.append(head.progress.retry_eta)
        if len(head_etas) == 1:
            settings.processing_paused = True
        elif len(head_etas) == 5:  # four half-second polls while paused
            settings.processing_paused = False

    monkeypatch.setattr(preview_wait, "datetime", Ticking)
    with (
        job_runner_app.app_context(),
        patch("time.sleep", side_effect=sleep),
        patch(
            "media_preview_generator.jobs.orchestrator.run_processing", return_value=RunResult(outcome={"generated": 1})
        ),
    ):
        start.start_job_async(entry.id, entry.config)

    assert head_etas[-1] == (NOW + timedelta(seconds=8)).isoformat()
    assert head_etas[-1] == entry.config["scheduled_at"]


def test_a_due_retry_waiting_to_start_says_so_on_the_visible_job(job_runner_app, monkeypatch):
    from media_preview_generator.web.job_gate import format_wait_message, get_job_gate
    from media_preview_generator.web.job_models import JobStatus

    manager = get_job_manager()
    head, entry = _waiting_chain(manager, NOW - timedelta(seconds=1))
    gate = get_job_gate()
    acquire = gate.acquire
    seen = []
    queued = []
    upsert = manager.upsert_retry_chain_job

    def spy(**kwargs):
        if kwargs["outcome"] == "queued_for_slot":
            queued.append(kwargs["originating_job_id"])
        return upsert(**kwargs)

    def busy_then_free(**kwargs):
        kwargs["on_wait"](2)
        kwargs["on_wait"](2)
        seen.append((head.status, head.progress.current_item, head.progress.retry_eta))
        return acquire(**kwargs)

    monkeypatch.setattr(preview_wait, "datetime", FrozenDateTime)
    monkeypatch.setattr(manager, "upsert_retry_chain_job", spy)
    monkeypatch.setattr(gate, "acquire", busy_then_free)
    with (
        job_runner_app.app_context(),
        patch(
            "media_preview_generator.jobs.orchestrator.run_processing", return_value=RunResult(outcome={"generated": 1})
        ),
    ):
        start.start_job_async(entry.id, entry.config)

    assert seen == [(JobStatus.PENDING, format_wait_message(2), None)]
    assert queued == [head.id]
