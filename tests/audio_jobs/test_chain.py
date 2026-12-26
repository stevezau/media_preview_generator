"""Retry accounting survives capped history, source relocation and another process."""

import dataclasses
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import chain, inputs
from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.jobs import lifecycle
from media_preview_generator.loudness import job
from media_preview_generator.markers import job_runner as shared
from media_preview_generator.web.jobs import JobManager


@pytest.mark.parametrize("running", [False, True])
def test_cancel_chain_clears_live_countdowns_on_parent_and_child(tmp_path, running):
    manager = JobManager(config_dir=str(tmp_path))
    head = manager.create_job(kind="loudness", config={"is_retry_chain": True})
    child = manager.create_job(kind="loudness", config={"is_retry": True, "parent_job_id": head.id})
    for item in [head, child]:
        if running:
            manager.start_job(item.id)
        manager.set_job_outcome(item.id, {job.WAITING: 1})
        manager.update_progress(
            item.id, retry_eta="2099-01-01T00:00:00+00:00", retry_wait_total=30, current_item="Retry"
        )
    manager.cancel_job(head.id)
    reloaded = JobManager(config_dir=str(tmp_path))
    for item in [head, child]:
        persisted = reloaded.get_job(item.id)
        assert persisted.status.value == "cancelled"
        assert persisted.progress.retry_eta is None and persisted.progress.retry_wait_total is None
        assert persisted.progress.current_item == ""
        assert persisted.progress.outcome == {job.WAITING: 1}


def test_reloaded_retry_replaces_missing_sender_once_without_losing_unlisted_successes(tmp_path):
    manager = JobManager(config_dir=str(tmp_path))
    head = manager.create_job(kind="loudness")
    manager.set_job_outcome(head.id, {job.WRITTEN: 10000, job.FILE_NOT_FOUND: 1})
    publisher = {"server_id": "plex", "server_name": "Plex", "server_type": "plex", "counts": {job.WRITTEN: 10000}}
    manager.set_publishers(head.id, [publisher])
    baseline = chain.snapshot(
        head, {"/sender/new.mkv": chain.previous_result("/old/missing.mkv", job.FILE_NOT_FOUND, [])}
    )
    retry = manager.create_job(
        kind="loudness",
        config={
            "retry_baseline": baseline,
            "retry_sender_paths": {"/new/mount/new.mkv": "/sender/new.mkv"},
        },
    )
    manager.record_file_result(
        retry.id,
        "/new/mount/new.mkv",
        job.UP_TO_DATE,
        servers=[{"server_id": "plex", "server_name": "Plex", "server_type": "plex", "status": job.UP_TO_DATE}],
    )
    # A row outside this attempt's bounded source snapshot cannot affect the chain's totals.
    manager.record_file_result(retry.id, "/unrelated/file.mkv", job.FAILED)
    reloaded = JobManager(config_dir=str(tmp_path))
    cfg = reloaded.get_job(retry.id).config
    for _ in range(2):
        outcome = audio_runner._recount_chain(reloaded, head.id, cfg, retry.id)
        assert outcome == {job.WRITTEN: 10000, job.UP_TO_DATE: 1}
        assert reloaded.get_job(head.id).publishers == [
            {**publisher, "counts": {job.WRITTEN: 10000, job.UP_TO_DATE: 1}}
        ]
    assert cfg["retry_baseline"] == baseline
    assert baseline["outcome"] == {job.WRITTEN: 10000, job.FILE_NOT_FOUND: 1}


def test_retry_countdown_after_global_pause_is_mirrored_to_visible_head(monkeypatch):
    now = datetime(2026, 10, 4, tzinfo=UTC)
    clock = [now]
    settings = SimpleNamespace(processing_paused=True)
    manager = MagicMock()
    manager.get_job.return_value = None
    monkeypatch.setattr(shared, "get_job_manager", lambda: manager)
    monkeypatch.setattr(lifecycle, "get_job_manager", lambda: manager)
    monkeypatch.setattr(shared, "get_settings_manager", lambda: settings)
    monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: settings)
    monkeypatch.setattr(lifecycle, "_utcnow", lambda: clock[0])
    monkeypatch.setattr(lifecycle, "is_force_fire_now_set", lambda *_: False)

    def advance(_seconds):
        clock[0] += timedelta(seconds=1)
        settings.processing_paused = False

    monkeypatch.setattr(shared.time, "sleep", advance)
    due = now + timedelta(seconds=2)
    assert lifecycle.wait_for_retry_time(
        "child",
        {"retry_not_before": due.isoformat(), "retry_delay": 60},
        lambda: False,
        mirror=lambda **kwargs: manager.update_progress("head", **kwargs),
    )
    child = [call.kwargs for call in manager.update_progress.call_args_list if call.args == ("child",)]
    head = [call.kwargs for call in manager.update_progress.call_args_list if call.args == ("head",)]
    assert head == child
    assert head[0]["retry_wait_total"] == 60  # the configured delay, not the 2 s still left
    assert [row["retry_eta"] for row in head] == [due.isoformat(), (due + timedelta(seconds=1)).isoformat(), None]


def test_retry_now_clears_the_countdown_on_the_job_and_its_mirror(monkeypatch):
    manager = MagicMock()
    manager.get_job.return_value = None
    monkeypatch.setattr(shared, "get_job_manager", lambda: manager)
    monkeypatch.setattr(lifecycle, "get_job_manager", lambda: manager)
    monkeypatch.setattr(shared, "get_job_gate", lambda: MagicMock())
    monkeypatch.setattr(lifecycle, "get_job_gate", lambda: MagicMock())
    monkeypatch.setattr(shared, "get_settings_manager", lambda: SimpleNamespace(processing_paused=False))
    monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: SimpleNamespace(processing_paused=False))
    monkeypatch.setattr(lifecycle, "is_force_fire_now_set", lambda *_: True)
    due = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    mirrored = []

    assert lifecycle.wait_for_retry_time(
        "child", {"retry_not_before": due}, lambda: False, mirror=lambda **kwargs: mirrored.append(kwargs)
    )

    child = [call.kwargs for call in manager.update_progress.call_args_list if call.args == ("child",)]
    assert [row["retry_eta"] for row in child] == [due, None]
    assert [row["retry_eta"] for row in mirrored] == [due, None]


def test_a_saved_retry_time_without_a_zone_is_waited_for_as_utc(monkeypatch):
    now = datetime(2026, 10, 4, tzinfo=UTC)
    clock = [now]
    manager = MagicMock()
    manager.get_job.return_value = None
    monkeypatch.setattr(shared, "get_job_manager", lambda: manager)
    monkeypatch.setattr(lifecycle, "get_job_manager", lambda: manager)
    monkeypatch.setattr(shared, "get_job_gate", lambda: MagicMock())
    monkeypatch.setattr(lifecycle, "get_job_gate", lambda: MagicMock())
    monkeypatch.setattr(shared, "get_settings_manager", lambda: SimpleNamespace(processing_paused=False))
    monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: SimpleNamespace(processing_paused=False))
    monkeypatch.setattr(lifecycle, "_utcnow", lambda: clock[0])
    monkeypatch.setattr(lifecycle, "is_force_fire_now_set", lambda *_: False)
    monkeypatch.setattr(shared.time, "sleep", lambda _s: clock.__setitem__(0, clock[0] + timedelta(seconds=1)))

    assert lifecycle.wait_for_retry_time("child", {"retry_not_before": "2026-10-04T00:00:02"}, lambda: False)

    assert clock[0] == now + timedelta(seconds=2)


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ({job.FILE_NOT_FOUND: 1}, "1 file(s) aren't on disk after 5 retries. Check the Files panel."),
        (
            {job.NOT_IN_LIBRARY: 1},
            "1 file(s) still waiting for Plex or the disk after 5 retries. Check the Files panel.",
        ),
    ],
    ids=["missing", "waiting"],
)
def test_exhausted_retries_say_one_sentence_per_state(outcome, expected):
    successes, reason = audio_runner._completion(outcome, [], job.LOUDNESS_KIND, gave_up_after=5)

    assert successes == 0
    assert reason == expected


def test_one_retry_is_singular_and_no_retries_add_nothing():
    _, one = audio_runner._completion({job.FILE_NOT_FOUND: 1}, [], job.LOUDNESS_KIND, gave_up_after=1)
    _, none = audio_runner._completion({job.FILE_NOT_FOUND: 1}, [], job.LOUDNESS_KIND)

    assert one == "1 file(s) aren't on disk after 1 retry. Check the Files panel."
    assert none == "1 file(s) aren't on disk. Check the Files panel."


def _parent_and_spec(monkeypatch, tmp_path, created):
    manager = JobManager(config_dir=str(tmp_path))
    parent = manager.create_job(kind="loudness")
    monkeypatch.setattr(audio_runner, "get_job_manager", lambda: manager)
    monkeypatch.setattr(audio_runner, "retry_policy", lambda _sm: (3, 10))
    monkeypatch.setattr(audio_runner, "set_chain_state", lambda *a, **k: None)

    def create(**kw):
        child = manager.create_job(
            kind="loudness",
            config={"is_retry": True, "parent_job_id": kw["parent_job_id"], "retry_attempt": kw["retry_attempt"]},
        )
        created.append(child)
        return child

    # A start that does nothing: the real one would run the retry on a thread that outlives the test.
    return parent, dataclasses.replace(job.LOUDNESS_KIND, create=create, start=lambda _job_id: None)


def test_duplicate_retry_returns_only_the_paths_the_existing_one_covers(monkeypatch, tmp_path):
    created = []
    parent, spec = _parent_and_spec(monkeypatch, tmp_path, created)
    manager = audio_runner.get_job_manager()
    manager.create_job(
        kind="loudness",
        config={"is_retry": True, "parent_job_id": parent.id, "retry_attempt": 1, "file_paths": ["/m/a.mkv"]},
    )

    queued = audio_runner._queue_retry(parent, {"source": "manual"}, ["/m/a.mkv", "/m/b.mkv"], {}, spec=spec)

    assert queued == ["/m/a.mkv"]
    assert created == []


def test_retry_for_another_attempt_is_still_created(monkeypatch, tmp_path):
    created = []
    parent, spec = _parent_and_spec(monkeypatch, tmp_path, created)
    audio_runner.get_job_manager().create_job(
        kind="loudness", config={"is_retry": True, "parent_job_id": parent.id, "retry_attempt": 2}
    )

    queued = audio_runner._queue_retry(parent, {"source": "manual"}, ["/m/a.mkv"], {}, spec=spec)

    assert queued == ["/m/a.mkv"]
    assert len(created) == 1


def test_duplicate_of_a_large_retry_counts_as_queued(monkeypatch, tmp_path):
    """A list too long for the job's config is saved beside it, leaving ``file_paths`` there empty."""
    monkeypatch.setattr(inputs, "INLINE_FILE_LIMIT", 1)
    created = []
    parent, spec = _parent_and_spec(monkeypatch, tmp_path, created)
    paths = ["/m/a.mkv", "/m/b.mkv"]
    existing = audio_runner.get_job_manager().create_job(
        kind="loudness",
        config={"is_retry": True, "parent_job_id": parent.id, "retry_attempt": 1, "file_paths": paths},
    )
    assert existing.config["file_paths"] == []

    queued = audio_runner._queue_retry(parent, {"source": "manual"}, paths, {}, spec=spec)

    assert queued == paths
    assert created == []
