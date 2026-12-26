"""run_loudness_job's lifecycle (slot, completion, retry of files Plex hadn't added) and the webhook follow-up."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from media_preview_generator.audio_jobs import follow_ups
from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.jobs import admission, lifecycle
from media_preview_generator.loudness import job
from media_preview_generator.markers import job_runner as markers_runner
from media_preview_generator.processing.retry_queue import scaled_backoff_delay
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import Library
from media_preview_generator.web.job_gate import format_wait_message
from media_preview_generator.web.job_models import Job, JobStatus
from media_preview_generator.web.jobs import JobManager
from tests.helpers.pools import counted_pool
from tests.helpers.retry_slot_fakes import retry_slot_of


@pytest.fixture
def run(monkeypatch, tmp_path):
    """run_loudness_job with its collaborators faked; returns what they saw."""
    jm = MagicMock(spec=JobManager)
    jm.retry_slot = retry_slot_of(jm)
    # Instance attributes, which a class spec doesn't know.
    jm.config_dir = str(tmp_path)
    jm._storage = None
    jm.get_job.return_value = SimpleNamespace(
        id="j1",
        priority=3,
        paused=False,
        status=JobStatus.PENDING,
        progress=SimpleNamespace(outcome={}),
        publishers=[],
        config={"source": "sonarr", "file_paths": ["/m"]},
    )
    jm.is_cancellation_requested.return_value = False
    jm.is_pause_requested.return_value = False
    jm.get_running_jobs.return_value = []
    jm.get_file_results.return_value = []
    jm.set_job_outcome.side_effect = lambda job_id, counts: setattr(jm.get_job.return_value.progress, "outcome", counts)
    gate = MagicMock()
    gate.acquire.return_value = True
    seen = {"retries": [], "outcomes": {}, "publisher_rows": {}}
    callback = {}
    settings = {"log_level": "INFO", "webhook_retry_count": 3, "webhook_retry_delay": 30}

    def create_retry(**kwargs):
        seen["retries"].append(kwargs)
        return SimpleNamespace(id="retry-1", config={**kwargs, "retry_not_before": "2099-01-01T00:00:00+00:00"})

    def submit_items(**kwargs):
        seen["submitted"] = kwargs["items"]
        kwargs["callbacks"]["progress_callback"](1, 1, "Analysing a.mkv")
        # The dispatcher reports each file through the job's callback, then finishes.
        for path, outcome in seen["outcomes"].items():
            callback["fn"](path, outcome, "", "CPU 1", servers=seen["publisher_rows"].get(path))
        tracker = MagicMock(priority=3)
        tracker.wait.return_value = True
        counts = {}
        for outcome in seen["outcomes"].values():
            counts[outcome] = counts.get(outcome, 0) + 1
        tracker.get_result.return_value = {"outcome": counts, "cancelled": False}
        return tracker

    dispatcher = MagicMock()
    dispatcher.worker_pool._policies = {}
    dispatcher.submit_items.side_effect = submit_items
    items = [ProcessableItem(canonical_path=p, server_id="", title=p) for p in ("/m/a.mkv", "/m/b.mkv")]
    for name, value in {
        "get_job_manager": lambda: jm,
        "get_job_gate": lambda: gate,
        "get_settings_manager": lambda: SimpleNamespace(processing_paused=False, get=settings.get),
        "load_config": lambda: MagicMock(ffmpeg_path="ffmpeg"),
        "build_multi_server_registry": lambda: MagicMock(),
        "build_items": lambda cfg, **kw: (items, [], {}),
        "fit_pool_to_settings": lambda *args: None,
        "build_selected_gpus": lambda *a, **kw: [],
        "get_or_create_dispatcher": lambda config, gpus: dispatcher,
        "wait_for_retry_time": lambda *a, **kw: True,
        "wait_for_tracker": lambda *a, **kw: None,
        "set_file_result_callback": lambda fn, job_id: callback.__setitem__("fn", fn),
    }.items():
        monkeypatch.setattr(audio_runner, name, value)
        if name in ("get_job_manager", "get_job_gate", "get_settings_manager"):
            monkeypatch.setattr(lifecycle, name, value)
    monkeypatch.setattr(job, "create_loudness_job", create_retry)
    monkeypatch.setattr(job, "start_loudness_job_async", MagicMock())
    seen.update(jm=jm, gate=gate, dispatcher=dispatcher, settings=settings)
    return seen


def test_the_pool_is_fitted_to_the_saved_settings_once_it_is_registered(run, monkeypatch):
    # A GPU found, or a worker count saved, before the pool was registered had no pool to change.
    order = []
    pool = run["dispatcher"].worker_pool
    run["outcomes"] = {"/m/a.mkv": job.WRITTEN, "/m/b.mkv": job.WRITTEN}
    run["jm"].set_active_worker_pool.side_effect = lambda job_id, pool: order.append(("registered", pool))
    for name in ("get_settings_manager", "load_config"):  # the fixture makes a new one at each call
        monkeypatch.setattr(audio_runner, name, lambda value=getattr(audio_runner, name)(): value)
    monkeypatch.setattr(audio_runner, "fit_pool_to_settings", lambda *args: order.append(("fitted", *args)))
    job.run_loudness_job("j1")
    settings, config = audio_runner.get_settings_manager(), audio_runner.load_config()
    assert order == [("registered", pool), ("fitted", pool, settings, config)]


def test_completes_releases_the_slot_and_retries_files_plex_hadnt_added(run):
    run["outcomes"] = {"/m/a.mkv": job.WRITTEN, "/m/b.mkv": job.NOT_IN_LIBRARY}
    job.run_loudness_job("j1")
    run["jm"].complete_job.assert_called_once()
    run["gate"].release.assert_called_once_with()
    (retry,) = run["retries"]
    assert retry["file_paths"] == ["/m/b.mkv"] and retry["retry_attempt"] == 1
    # The job dialog says "Retried because Plex was still indexing" from this, not "files were missing on disk".
    assert retry["retry_reason"] == {"unresolved": 0, "stale_paths": 0, "pending_by_server": {"Plex": 1}}
    assert retry["retry_delay_s"] == scaled_backoff_delay(1, 30)


@pytest.mark.parametrize("bundled", [True, False])
def test_job_selects_loudness_binary_without_changing_preview_config(run, monkeypatch, bundled):
    config = SimpleNamespace(ffmpeg_path="/usr/lib/jellyfin-ffmpeg/ffmpeg")
    monkeypatch.setattr(audio_runner, "load_config", lambda: config)
    original_isfile = job.analyze.os.path.isfile
    original_access = job.analyze.os.access
    monkeypatch.setattr(
        job.analyze.os.path,
        "isfile",
        lambda path: bundled if path == job.analyze._BUNDLED_FFMPEG else original_isfile(path),
    )
    monkeypatch.setattr(
        job.analyze.os,
        "access",
        lambda path, mode: bundled if path == job.analyze._BUNDLED_FFMPEG else original_access(path, mode),
    )
    contexts = []
    original_context = job.LoudnessContext

    def capture_context(**kwargs):
        ctx = original_context(**kwargs)
        contexts.append(ctx)
        return ctx

    monkeypatch.setattr(job, "LoudnessContext", capture_context)
    job.run_loudness_job("j1")
    assert [ctx.ffmpeg for ctx in contexts] == [job.analyze._BUNDLED_FFMPEG if bundled else config.ffmpeg_path]
    assert config.ffmpeg_path == "/usr/lib/jellyfin-ffmpeg/ffmpeg"
    submitted = run["dispatcher"].submit_items.call_args.kwargs
    assert submitted["config"] is config
    assert submitted["kind"] == job.JOB_KIND_LOUDNESS


def test_a_voice_job_keeps_the_configured_ffmpeg_when_the_loudness_analyser_is_installed(run, monkeypatch):
    """The loudness analyser has no 24-bit PCM output, so a voice job given it fails on every file."""
    from media_preview_generator.voice import job as voice_job

    config = SimpleNamespace(ffmpeg_path="/usr/lib/jellyfin-ffmpeg/ffmpeg")
    monkeypatch.setattr(audio_runner, "load_config", lambda: config)
    monkeypatch.setattr(job.analyze.os.path, "isfile", lambda path: path == job.analyze._BUNDLED_FFMPEG)
    monkeypatch.setattr(job.analyze.os, "access", lambda path, mode: path == job.analyze._BUNDLED_FFMPEG)
    contexts = []
    original_context = voice_job.VoiceContext

    def capture_context(**kwargs):
        ctx = original_context(**kwargs)
        contexts.append(ctx)
        return ctx

    monkeypatch.setattr(voice_job, "VoiceContext", capture_context)
    voice_job.run_voice_job("j1")
    assert [ctx.ffmpeg for ctx in contexts] == ["/usr/lib/jellyfin-ffmpeg/ffmpeg"]
    assert run["dispatcher"].submit_items.call_args.kwargs["kind"] == voice_job.JOB_KIND_VOICE


def test_loudness_callback_preserves_shared_preview_chapter_progress(run, tmp_path, monkeypatch):
    from media_preview_generator.jobs.dispatcher import JobDispatcher

    emitted = []
    delivered = threading.Event()

    def capture(event, data, namespace):
        if event == "worker_update":
            assert namespace == "/jobs"
            emitted.append(data)
            delivered.set()

    manager = JobManager(str(tmp_path), socketio=SimpleNamespace(emit=capture))
    pool = counted_pool(cpu_workers=2, gpu_workers=0, selected_gpus=[])
    dispatcher = JobDispatcher(pool)
    preview_job = manager.create_job(kind="previews")
    audio_job = manager.create_job(kind="loudness")
    manager.start_job(preview_job.id)
    manager.start_job(audio_job.id)
    manager.request_pause(audio_job.id)
    for method in ("update_worker_status", "prune_worker_statuses", "emit_worker_statuses"):
        monkeypatch.setattr(run["jm"], method, getattr(manager, method))
    try:
        job.run_loudness_job("j1")
        callback = run["dispatcher"].submit_items.call_args.kwargs["callbacks"]["worker_callback"]
        worker = pool.snapshot_workers()[0]
        worker.is_busy = True
        worker.current_job_id = preview_job.id
        worker.media_file = "/media/preview.mkv"
        worker.current_task = worker.media_file
        audio_worker = pool.snapshot_workers()[1]
        audio_worker.is_busy = True
        audio_worker.current_job_id = audio_job.id
        audio_worker.media_file = "/media/audio.mkv"
        audio_worker.current_task = audio_worker.media_file
        audio_worker.media_title = "Audio movie"
        audio_worker.current_phase = "Loudness 1/1"
        worker.current_phase = "Chapter thumbnails for Plex…"
        for title, processed in (("Movie A", 2), ("Movie A", 3), ("Movie B", 0)):
            worker.media_title = title
            snapshot = {"stage": "extracting", "processed": processed, "total": 6, "ready": processed, "failed": 0}
            worker.chapter_progress = snapshot
            delivered.clear()
            callback(dispatcher.build_worker_statuses())
            assert delivered.wait(2)
            assert emitted[-1]["workers"][0]["current_title"] == title
            assert emitted[-1]["workers"][0]["chapter_progress"] == snapshot
            preview_row, audio_row = emitted[-1]["workers"]
            assert preview_row["job_id"] == preview_job.id and preview_row["job_kind"] == "previews"
            assert preview_row["current_file"] == "/media/preview.mkv" and not preview_row["paused"]
            assert audio_row["job_id"] == audio_job.id and audio_row["job_kind"] == "loudness"
            # Paused by hand: the job is paused but its running file isn't frozen (#452).
            assert audio_row["current_file"] == "/media/audio.mkv" and audio_row["job_paused"]
            assert not audio_row["paused"]
        worker.is_busy = False
        delivered.clear()
        callback(dispatcher.build_worker_statuses())
        assert delivered.wait(2)
        assert emitted[-1]["workers"][0]["chapter_progress"] is None
        assert emitted[-1]["workers"][0]["current_title"] == ""
        assert emitted[-1]["workers"][0]["job_id"] is None
        assert emitted[-1]["workers"][0]["job_kind"] is None
        assert emitted[-1]["workers"][0]["current_file"] == ""
    finally:
        for worker in pool.snapshot_workers():
            worker.is_busy = False
        pool.shutdown()
        manager.close()


def test_an_attempt_that_only_waits_and_queued_a_retry_completes_with_a_warning(run):
    run["outcomes"] = {"/m/b.mkv": job.NOT_IN_LIBRARY}
    job.run_loudness_job("j1")
    assert len(run["retries"]) == 1
    kwargs = run["jm"].complete_job.call_args.kwargs
    assert kwargs["error"] is None
    assert "1 file(s) still waiting for Plex or the disk" in kwargs["warning"]


def test_an_attempt_with_a_truly_failed_file_fails_even_with_a_retry_queued(run):
    run["outcomes"] = {"/m/a.mkv": job.FAILED, "/m/b.mkv": job.NOT_IN_LIBRARY}
    run["publisher_rows"] = {"/m/a.mkv": [{"server_id": "p", "status": job.FAILED, "retryable": True, "message": "x"}]}
    job.run_loudness_job("j1")
    assert len(run["retries"]) == 1
    kwargs = run["jm"].complete_job.call_args.kwargs
    assert kwargs["error"] and kwargs["warning"] is None


def test_a_missing_file_nothing_retries_fails_the_attempt_even_with_a_waiting_file_queued(run):
    run["jm"].get_job.return_value.config["source"] = "manual"
    run["outcomes"] = {"/m/a.mkv": job.NOT_IN_LIBRARY, "/m/b.mkv": job.FILE_NOT_FOUND}
    job.run_loudness_job("j1")
    assert len(run["retries"]) == 1
    assert run["retries"][0]["file_paths"] == ["/m/a.mkv"]
    kwargs = run["jm"].complete_job.call_args.kwargs
    assert kwargs["error"] and kwargs["warning"] is None


def test_a_last_retry_queues_no_more(run):
    run["jm"].get_job.return_value.config["retry_attempt"] = 3
    run["outcomes"] = {"/m/b.mkv": job.NOT_IN_LIBRARY}
    job.run_loudness_job("j1")
    assert run["retries"] == []
    run["gate"].release.assert_called_once()
    error = run["jm"].complete_job.call_args.kwargs["error"]
    assert error == "1 file(s) still waiting for Plex or the disk after 3 retries. Check the Files panel."


def test_a_job_cancelled_waiting_for_its_slot_holds_none(run):
    run["gate"].acquire.return_value = False
    job.run_loudness_job("j1")
    run["jm"].cancel_job.assert_called_once_with("j1")
    run["gate"].release.assert_not_called()


def test_a_retry_leaves_the_whole_jobs_file_counts_alone(run):
    attempt = run["jm"].get_job.return_value
    attempt.config.update(parent_job_id="head", retry_attempt=1)
    head_job = MagicMock(status=JobStatus.RUNNING)
    head_job.config = {}
    run["jm"].get_job.side_effect = lambda job_id: head_job if job_id == "head" else attempt

    job.run_loudness_job("j1")

    head = [c.kwargs for c in run["jm"].update_progress.call_args_list if c.args and c.args[0] == "head"]
    assert "Analysing a.mkv" in [kwargs.get("current_item") for kwargs in head]
    assert [kwargs for kwargs in head if "total_items" in kwargs] == []


def test_a_retry_wait_leaves_a_head_that_kept_its_counts_alone(run, monkeypatch):
    """The countdown shows on the whole job, but must not zero the counts the whole job counted itself."""
    jm = run["jm"]
    attempt = jm.get_job.return_value
    attempt.config.update(parent_job_id="head", retry_attempt=1, retry_not_before="2099-01-01T00:00:00+00:00")
    head_job = MagicMock(status=JobStatus.RUNNING)
    head_job.config = {}
    jm.get_job.side_effect = lambda job_id: head_job if job_id == "head" else attempt
    monkeypatch.setattr(audio_runner, "wait_for_retry_time", lifecycle.wait_for_retry_time)
    monkeypatch.setattr(markers_runner, "get_job_manager", lambda: jm)
    monkeypatch.setattr(lifecycle, "get_job_manager", lambda: jm)
    monkeypatch.setattr(markers_runner, "get_job_gate", lambda: MagicMock())
    monkeypatch.setattr(lifecycle, "get_job_gate", lambda: MagicMock())
    monkeypatch.setattr(markers_runner, "get_settings_manager", lambda: SimpleNamespace(processing_paused=False))
    monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: SimpleNamespace(processing_paused=False))
    monkeypatch.setattr(lifecycle, "is_force_fire_now_set", lambda *_: True)

    job.run_loudness_job("j1")

    head = [c.kwargs for c in jm.update_progress.call_args_list if c.args and c.args[0] == "head"]
    analysing = [kwargs.get("current_item") for kwargs in head].index("Analysing a.mkv")
    waiting = [kwargs for kwargs in head[:analysing] if "retry_eta" in kwargs]
    assert waiting[0]["retry_eta"] == "2099-01-01T00:00:00+00:00"
    counted = [kwargs for kwargs in head[:analysing] if {"percent", "processed_items", "total_items"} & kwargs.keys()]
    assert counted == []


def test_a_senders_missing_and_waiting_files_are_retried_and_dont_fail_the_job(run):
    run["outcomes"] = {"/m/a.mkv": job.FILE_NOT_FOUND, "/m/b.mkv": job.WAITING}
    job.run_loudness_job("j1")
    (retry,) = run["retries"]
    assert retry["file_paths"] == ["/m/a.mkv", "/m/b.mkv"]
    assert retry["retry_reason"] == {"unresolved": 0, "stale_paths": 1, "pending_by_server": {"Plex": 1}}
    assert run["jm"].upsert_retry_chain_job.call_args.kwargs["outcome"] == "scheduled"
    assert run["jm"].upsert_retry_chain_job.call_args.kwargs["originating_job_id"] == "j1"


def test_a_manual_jobs_missing_file_is_not_retried(run):
    run["jm"].get_job.return_value.config["source"] = "manual"
    run["outcomes"] = {"/m/a.mkv": job.FILE_NOT_FOUND}
    job.run_loudness_job("j1")
    assert run["retries"] == []
    assert run["jm"].complete_job.call_args.kwargs["error"] == "1 file(s) aren't on disk. Check the Files panel."


def test_failed_and_missing_files_are_counted_apart(run):
    run["jm"].get_job.return_value.config["source"] = "manual"
    run["outcomes"] = {"/m/a.mkv": job.FILE_NOT_FOUND, "/m/b.mkv": job.FAILED}
    job.run_loudness_job("j1")
    error = run["jm"].complete_job.call_args.kwargs["error"]
    assert error == "1 file(s) failed. Check the Files panel. 1 file(s) aren't on disk. Check the Files panel."


def test_a_revived_job_rechecks_files_finished_before_the_restart(run):
    run["jm"].get_file_results.return_value = [{"file": "/m/a.mkv", "outcome": job.WRITTEN}]
    run["outcomes"] = {"/m/a.mkv": job.UP_TO_DATE, "/m/b.mkv": job.WRITTEN}
    job.run_loudness_job("j1")
    assert [i.canonical_path for i in run["submitted"]] == ["/m/a.mkv", "/m/b.mkv"]
    assert run["jm"].set_job_outcome.call_args.args[1] == {job.UP_TO_DATE: 1, job.WRITTEN: 1}


# --- the runner's other ways out ----------------------------------------------------------------------------------


def test_a_job_gone_before_it_starts_does_nothing(run):
    run["jm"].get_job.return_value = None
    job.run_loudness_job("j1")
    run["jm"].start_job.assert_not_called()


def test_a_job_started_while_processing_is_paused_stays_pending(run, monkeypatch):
    monkeypatch.setattr(audio_runner, "get_settings_manager", lambda: MagicMock(processing_paused=True))
    job.run_loudness_job("j1")
    run["jm"].start_job.assert_not_called()
    run["gate"].acquire.assert_not_called()


@pytest.mark.parametrize("wait", ["wait_for_retry_time", "hold_pause_from_before_restart"])
def test_a_job_cancelled_while_it_waits_to_start_holds_no_slot(run, monkeypatch, wait):
    run["jm"].get_job.return_value.paused = True
    monkeypatch.setattr(audio_runner, "hold_pause_from_before_restart", lambda *a: True)
    monkeypatch.setattr(audio_runner, wait, lambda *a, **kw: False)
    job.run_loudness_job("j1")
    run["jm"].cancel_job.assert_called_once_with("j1")
    run["gate"].acquire.assert_not_called()


def test_a_file_that_joins_during_the_slot_wait_sends_the_job_back_to_waiting(run, monkeypatch):
    cfg = run["jm"].get_job.return_value.config
    cfg["webhook_files"] = True
    events = []

    def acquire(**_kwargs):
        events.append("acquire")
        if events.count("acquire") == 1:
            cfg["retry_not_before"] = "2099-01-01T00:00:00+00:00"
        return True

    def wait(job_id, job_cfg, cancel_check, **_kwargs):
        events.append("wait")
        cfg.pop("retry_not_before", None)
        return True

    run["gate"].acquire.side_effect = acquire
    run["gate"].release.side_effect = lambda: events.append("release")
    monkeypatch.setattr(audio_runner, "wait_for_retry_time", wait)
    job.run_loudness_job("j1")

    assert events[:5] == ["wait", "acquire", "release", "wait", "acquire"]


def test_waiting_for_a_slot_and_listing_files_show_on_the_job(run, monkeypatch):
    def acquire(**kwargs):
        kwargs["on_wait"](1)
        return True

    def build_items(cfg, **kwargs):
        kwargs["progress_callback"](1, 2, "Listing")
        return [ProcessableItem(canonical_path="/m/a.mkv", server_id="", title="a")], [], {}

    run["gate"].acquire.side_effect = acquire
    monkeypatch.setattr(audio_runner, "build_items", build_items)
    run["outcomes"] = {"/m/a.mkv": job.WRITTEN}
    job.run_loudness_job("j1")
    messages = [c.kwargs.get("current_item") for c in run["jm"].update_progress.call_args_list]
    assert "Listing" in messages
    assert format_wait_message(1) in messages
    # Once before asking for the slot, once more when told it has to wait.
    assert run["jm"].note_slot_wait.call_count == 2


def test_a_missing_server_configuration_fails_the_job(run, monkeypatch):
    monkeypatch.setattr(audio_runner, "build_multi_server_registry", lambda: None)
    job.run_loudness_job("j1")
    assert "media servers configuration" in run["jm"].complete_job.call_args.kwargs["error"]
    run["gate"].release.assert_called_once()


def test_a_job_cancelled_while_listing_its_files_submits_nothing(run):
    run["jm"].is_cancellation_requested.return_value = True
    job.run_loudness_job("j1")
    run["jm"].cancel_job.assert_called_once_with("j1")
    assert "submitted" not in run


def test_a_job_with_no_files_completes_with_a_warning(run, monkeypatch):
    monkeypatch.setattr(audio_runner, "build_items", lambda cfg, **kw: ([], ["Skipped Barn TV"], {}))
    job.run_loudness_job("j1")
    assert run["jm"].complete_job.call_args.kwargs["warning"] == "No files to check. Skipped Barn TV"


def test_a_priority_changed_while_submitting_reaches_the_dispatcher(run):
    run["jm"].get_job.return_value.priority = 1
    run["outcomes"] = {"/m/a.mkv": job.WRITTEN}
    job.run_loudness_job("j1")
    run["dispatcher"].update_job_priority.assert_called_once_with("j1", 1)


def test_an_error_fails_the_job_stops_its_files_and_still_cleans_up(run):
    run["dispatcher"].submit_items.side_effect = RuntimeError("boom")
    run["gate"].release.side_effect = RuntimeError("gate gone")
    run["jm"].get_running_jobs.side_effect = RuntimeError("jobs unreadable")
    job.run_loudness_job("j1")
    assert run["jm"].complete_job.call_args.kwargs["error"] == "RuntimeError: boom"
    run["dispatcher"].cancel_job.assert_called_once_with("j1")
    run["jm"].clear_active_worker_pool.assert_called_once_with("j1")


def test_an_error_stopping_the_jobs_files_still_fails_the_job_with_the_first_error(run):
    run["dispatcher"].submit_items.side_effect = RuntimeError("boom")
    run["dispatcher"].cancel_job.side_effect = RuntimeError("gone")
    job.run_loudness_job("j1")
    run["dispatcher"].cancel_job.assert_called_once_with("j1")
    assert run["jm"].complete_job.call_args.kwargs["error"] == "RuntimeError: boom"


def test_an_error_marking_the_job_failed_is_only_logged(run, monkeypatch):
    monkeypatch.setattr(audio_runner, "build_items", MagicMock(side_effect=RuntimeError("boom")))
    run["jm"].complete_job.side_effect = RuntimeError("store gone")
    job.run_loudness_job("j1")  # doesn't raise
    run["gate"].release.assert_called_once()


# --- starting and creating ------------------------------------------------------------------------------------------


def test_start_merges_changed_overrides_runs_once_and_skips_a_job_in_flight(monkeypatch):
    jm = MagicMock()
    jm.get_job.return_value = Job(id="j1", config={"priority_hint": 1}, kind="loudness")
    monkeypatch.setattr(audio_runner, "get_job_manager", lambda: jm)
    started = threading.Event()
    monkeypatch.setattr(job, "run_loudness_job", lambda job_id: started.set())
    admission._inflight_jobs.add("busy")
    try:
        job.start_loudness_job_async("busy")
        assert not started.wait(0.2)
    finally:
        admission._inflight_jobs.discard("busy")
    job.start_loudness_job_async("j1", {"priority_hint": 1, "server_id": "plex1"})
    jm.merge_job_config.assert_called_once_with("j1", {"server_id": "plex1"})
    assert started.wait(2)


def test_a_resumes_snapshot_brings_back_no_old_pause_wait_or_checkpoint(monkeypatch):
    jm = MagicMock()
    jm.get_job.return_value = Job(id="resumed", config={}, kind="loudness")
    monkeypatch.setattr(audio_runner, "get_job_manager", lambda: jm)
    started = threading.Event()
    monkeypatch.setattr(job, "run_loudness_job", lambda job_id: started.set())
    snapshot = {
        "pause_reasons": ["schedule"],
        "paused_by_schedule": True,
        "resource_wait": {"reason": "x"},
        "parked_checkpoint": "c1",
    }

    job.start_loudness_job_async("resumed", snapshot)

    assert started.wait(2)
    jm.merge_job_config.assert_not_called()


def test_a_thread_that_cant_start_raises_and_leaves_the_job_startable(monkeypatch):
    jm = MagicMock()
    jm.get_job.return_value = Job(id="unstarted", config={}, kind="loudness")
    monkeypatch.setattr(audio_runner, "get_job_manager", lambda: jm)
    started = threading.Event()
    monkeypatch.setattr(job, "run_loudness_job", lambda job_id: started.set())
    with patch.object(admission, "threading") as threading_module:
        threading_module.Thread.return_value.start.side_effect = RuntimeError("can't start new thread")
        with pytest.raises(RuntimeError, match="can't start new thread"):
            job.start_loudness_job_async("unstarted")
    assert "unstarted" not in admission._inflight_jobs

    job.start_loudness_job_async("unstarted")

    assert started.wait(2)


def test_create_stores_a_retrys_due_time_and_pin(monkeypatch):
    jm = MagicMock()
    monkeypatch.setattr(audio_runner, "get_job_manager", lambda: jm)
    monkeypatch.setattr(job, "start_loudness_job_async", lambda job_id: None)
    job.create_loudness_job(
        library_name="Retry", priority=3, source="sonarr", file_paths=["/m/a.mkv"], server_id="plex1",
        retry_attempt=2, retry_delay_s=60,
    )  # fmt: skip
    config = jm.create_job.call_args.kwargs["config"]
    assert config["server_id"] == "plex1" and config["retry_attempt"] == 2 and config["retry_not_before"]


def test_a_jobs_processing_order_reaches_its_file_listing(run, monkeypatch):
    run["jm"].get_job.return_value.config = {"source": "manual", "libraries": [], "sort_by": "random"}
    seen = {}
    monkeypatch.setattr(audio_runner, "build_items", lambda cfg, **kw: seen.update(kw) or ([], [], {}))
    job.run_loudness_job("j1")
    assert seen["sort_by"] == "random"


@pytest.mark.parametrize(("sort_by", "stored"), [("random", "random"), ("newest", "newest"), (None, None)])
def test_create_stores_the_processing_order_only_when_one_is_picked(monkeypatch, sort_by, stored):
    jm = MagicMock()
    monkeypatch.setattr(audio_runner, "get_job_manager", lambda: jm)
    monkeypatch.setattr(job, "start_loudness_job_async", lambda job_id: None)
    job.create_loudness_job(library_name="TV", priority=3, source="manual", sort_by=sort_by)
    assert jm.create_job.call_args.kwargs["config"].get("sort_by") == stored


def test_create_stores_scan_filters_and_the_schedule_that_made_it(monkeypatch):
    jm = MagicMock()
    monkeypatch.setattr(audio_runner, "get_job_manager", lambda: jm)
    monkeypatch.setattr(job, "start_loudness_job_async", lambda job_id: None)
    job.create_loudness_job(
        library_name="Scheduled", priority=3, source="schedule", parent_schedule_id="sched-1",
        scan_filters={"latest_seasons": 2, "movie_year_from": 2020, "server_id": "ignored"},
    )  # fmt: skip
    created = jm.create_job.call_args.kwargs
    assert created["parent_schedule_id"] == "sched-1"
    assert created["config"]["latest_seasons"] == 2 and created["config"]["movie_year_from"] == 2020
    assert "server_id" not in created["config"]


def test_a_job_cancelled_during_its_files_is_cancelled_not_completed(run):
    run["outcomes"] = {"/m/a.mkv": job.WRITTEN}
    submit = run["dispatcher"].submit_items.side_effect
    run["dispatcher"].submit_items.side_effect = lambda **kw: _cancelled(submit(**kw))
    job.run_loudness_job("j1")
    run["jm"].cancel_job.assert_called_once_with("j1")
    run["jm"].complete_job.assert_not_called()


def _cancelled(tracker):
    tracker.get_result.return_value = {**tracker.get_result.return_value, "cancelled": True}
    return tracker


def test_a_retry_that_cant_be_created_fails_the_unfinished_job(run, monkeypatch):
    monkeypatch.setattr(job, "create_loudness_job", MagicMock(side_effect=RuntimeError("store full")))
    run["outcomes"] = {"/m/b.mkv": job.NOT_IN_LIBRARY}
    job.run_loudness_job("j1")
    assert "1 file(s) still waiting for Plex or the disk" in run["jm"].complete_job.call_args.kwargs["error"]


def test_a_file_no_server_owns_any_more_by_the_worker_stage(monkeypatch):
    monkeypatch.setattr(job, "owners", lambda *a: [])
    ctx = job.LoudnessContext(registry=None, ffmpeg="ffmpeg")
    item = ProcessableItem(canonical_path="/m/a.mkv", server_id="", title="a")
    assert job.process_item(item, ctx=ctx).outcome_key == job.NO_OWNERS


# --- webhook follow-up ------------------------------------------------------------------------------------------


def _follow_up_plex(sid="plex-1", mappings=None):
    return job.ServerConfig(
        id=sid,
        name=sid,
        type=job.ServerType.PLEX,
        enabled=True,
        url="http://plex.invalid",
        auth={},
        path_mappings=mappings or [],
        loudness={"enabled": True},
        libraries=[Library("1", "Videos", ("/m",), kind="movie")],
    )


@pytest.fixture
def follow_up(monkeypatch):
    from media_preview_generator.markers import triggers

    plex = _follow_up_plex()
    monkeypatch.setattr(follow_ups, "saved_server_configs", lambda _entries: [plex])
    jm = MagicMock()
    jm.get_pending_jobs.return_value = []
    jm.get_running_jobs.return_value = []
    jm.get_job.return_value = SimpleNamespace(priority=1, library_name="Show S01E01")
    monkeypatch.setattr(follow_ups, "get_job_manager", lambda: jm)
    created = []
    monkeypatch.setattr(job, "create_loudness_job", lambda **kw: created.append(kw) or SimpleNamespace(id="ld-1"))
    return triggers, created


def test_follow_up_is_skipped_when_loudness_is_off_everywhere(follow_up, monkeypatch):
    triggers, created = follow_up
    monkeypatch.setattr("media_preview_generator.loudness.job.loudness_enabled_anywhere", lambda configs: False)
    follow_ups.submit_audio_follow_up(job.LOUDNESS_KIND, "p1", ["/m/a.mkv"], "sonarr", None)
    assert created == []


def test_follow_up_drops_a_known_non_plex_originator_pin_and_keeps_a_plex_pin(follow_up, monkeypatch):
    triggers, created = follow_up
    configs = [
        *follow_ups.saved_server_configs(None),
        SimpleNamespace(id="jellyfin-1", type=job.ServerType.JELLYFIN, enabled=True, path_mappings=[]),
    ]
    monkeypatch.setattr(follow_ups, "saved_server_configs", lambda _entries: configs)
    monkeypatch.setattr(
        "media_preview_generator.loudness.job.loudness_enabled_anywhere",
        lambda configs: any(c.id == "plex-1" for c in configs),
    )
    assert follow_ups.submit_audio_follow_up(job.LOUDNESS_KIND, "p1", ["/m/a.mkv"], "sonarr", "jellyfin-1") == ["ld-1"]
    assert follow_ups.submit_audio_follow_up(job.LOUDNESS_KIND, "p1", ["/m/a.mkv"], "sonarr", "plex-1") == ["ld-1"]
    assert [c["server_id"] for c in created] == [None, "plex-1"]
    assert created[0]["follows_job_id"] == "p1" and created[0]["file_paths"] == ["/m/a.mkv"]


@pytest.mark.parametrize(
    "pin,expected_pin,should_create",
    [
        ("plex-on", "plex-on", True),
        ("plex-off", None, False),
        ("plex-disabled", None, False),
        ("deleted-server", None, False),
        ("jellyfin", None, True),
        ("emby", None, True),
        (None, None, True),
    ],
)
def test_follow_up_never_broadens_an_explicit_plex_or_unknown_pin(
    follow_up, monkeypatch, pin, expected_pin, should_create
):
    triggers, created = follow_up
    configs = [
        job.ServerConfig(
            id=sid,
            name=sid,
            type=server_type,
            enabled=server_enabled,
            url="http://example.invalid",
            auth={},
            loudness={"enabled": loudness_enabled},
            libraries=[Library("1", "Videos", ("/m",), kind="movie")],
        )
        for sid, server_type, server_enabled, loudness_enabled in [
            ("plex-on", job.ServerType.PLEX, True, True),
            ("plex-off", job.ServerType.PLEX, True, False),
            ("plex-disabled", job.ServerType.PLEX, False, True),
            ("jellyfin", job.ServerType.JELLYFIN, True, False),
            ("emby", job.ServerType.EMBY, True, False),
        ]
    ]
    monkeypatch.setattr(follow_ups, "saved_server_configs", lambda _entries: configs)
    job_ids = follow_ups.submit_audio_follow_up(job.LOUDNESS_KIND, "p1", ["/m/a.mkv"], "sonarr", pin)
    assert job_ids == (["ld-1"] if should_create else [])
    if not should_create:
        assert created == []  # The enabled second Plex server cannot receive this pinned request.
    else:
        assert created == [
            {
                "library_name": "Plex loudness · Show S01E01",
                "priority": triggers.PRIORITY_NORMAL,
                "source": "sonarr",
                "file_paths": ["/m/a.mkv"],
                "follows_job_id": "p1",
                "server_id": expected_pin,
                "retry_delay_s": 0,
            }
        ]


def test_a_failing_loudness_job_never_costs_the_webhooks_intro_job(monkeypatch):
    from media_preview_generator.markers import triggers

    submit = MagicMock(return_value=["intro-job"])
    monkeypatch.setattr(triggers, "submit_follow_ups", submit)
    unreadable = MagicMock(side_effect=RuntimeError("settings unreadable"))
    monkeypatch.setattr(triggers, "_server_configs", unreadable)
    monkeypatch.setattr(follow_ups, "saved_server_configs", unreadable)
    assert triggers.submit_webhook_jobs(paths=["/m/a.mkv"], source="sonarr", pin=None) == ["intro-job"]
    assert submit.call_args.kwargs["preview_job_id"] is None
    assert submit.call_args.kwargs["delay_s"] == 0


def test_follow_up_runs_at_normal_and_skips_paths_already_queued_for_the_preview(follow_up, monkeypatch):
    triggers, created = follow_up
    monkeypatch.setattr("media_preview_generator.loudness.job.loudness_enabled_anywhere", lambda configs: True)
    assert follow_ups.submit_audio_follow_up(job.LOUDNESS_KIND, "p1", ["/m/a.mkv"], "sonarr", None) == ["ld-1"]
    assert created[0]["priority"] == triggers.PRIORITY_NORMAL  # never ahead of its High preview, nor below Normal
    assert created[0]["library_name"] == "Plex loudness · Show S01E01"
    earlier = SimpleNamespace(
        kind=job.JOB_KIND_LOUDNESS,
        started_at=None,
        config={"follows_job_id": "p1", "file_paths": ["/m/a.mkv"], "source": "sonarr"},
    )
    follow_ups.get_job_manager().get_all_jobs.return_value = [earlier]
    assert follow_ups.submit_audio_follow_up(job.LOUDNESS_KIND, "p1", ["/m/a.mkv", "/m/b.mkv"], "sonarr", None) == [
        "ld-1"
    ]
    assert created[1]["file_paths"] == ["/m/b.mkv"]
    follow_ups.submit_audio_follow_up(job.LOUDNESS_KIND, "p1", ["/m/a.mkv"], "sonarr", None)
    assert len(created) == 2


# Every pin and every state appears at least twice; the answer doesn't depend on how they pair up.
@pytest.mark.parametrize(
    ("existing_pin", "incoming_pin", "state"),
    [
        (None, None, "pending"),
        ("plex-1", "plex-1", "running"),
        ("plex-1", "plex-2", "revived"),
        ("plex-2", None, "pending"),
        (None, "plex-2", "running"),
    ],
)
def test_different_preview_always_gets_its_own_follow_up(follow_up, monkeypatch, existing_pin, incoming_pin, state):
    triggers, created = follow_up
    configs = [_follow_up_plex(sid) for sid in ("plex-1", "plex-2")]
    monkeypatch.setattr(follow_ups, "saved_server_configs", lambda _entries: configs)
    monkeypatch.setattr("media_preview_generator.loudness.job.loudness_enabled_anywhere", lambda configs: True)
    earlier = SimpleNamespace(
        kind=job.JOB_KIND_LOUDNESS,
        started_at=None if state == "pending" else "2026-10-04T00:00:00Z",
        config={
            "follows_job_id": "previous",
            "file_paths": ["/m/a.mkv"],
            "source": "sonarr",
            "server_id": existing_pin,
        },
    )
    jm = follow_ups.get_job_manager()
    getattr(jm, "get_running_jobs" if state == "running" else "get_pending_jobs").return_value = [earlier]
    jm.get_all_jobs.return_value = [earlier]
    assert follow_ups.submit_audio_follow_up(job.LOUDNESS_KIND, "p1", ["/m/a.mkv"], "sonarr", incoming_pin) == ["ld-1"]
    assert created == [
        {
            "library_name": "Plex loudness · Show S01E01",
            "priority": triggers.PRIORITY_NORMAL,
            "source": "sonarr",
            "file_paths": ["/m/a.mkv"],
            "follows_job_id": "p1",
            "server_id": incoming_pin,
            "retry_delay_s": 0,
        }
    ]


@pytest.mark.parametrize("existing_source", ["sonarr", "recently_added"])
def test_different_preview_preserves_mapped_sender_retries(follow_up, monkeypatch, existing_source):
    triggers, created = follow_up
    configs = [_follow_up_plex(mappings=[{"remote_prefix": "/remote", "local_prefix": "/m"}])]
    monkeypatch.setattr(follow_ups, "saved_server_configs", lambda _entries: configs)
    monkeypatch.setattr("media_preview_generator.loudness.job.loudness_enabled_anywhere", lambda configs: True)
    follow_ups.get_job_manager().get_all_jobs.return_value = [
        SimpleNamespace(
            kind=job.JOB_KIND_LOUDNESS,
            started_at=None,
            config={"follows_job_id": "previous", "file_paths": ["/remote/a.mkv"], "source": existing_source},
        )
    ]
    assert follow_ups.submit_audio_follow_up(job.LOUDNESS_KIND, "p1", ["/m/a.mkv"], "sonarr", "plex-1") == ["ld-1"]
    assert len(created) == 1
    assert created[0]["file_paths"] == ["/m/a.mkv"]
    assert created[0]["server_id"] == "plex-1"
    assert created[0]["source"] == "sonarr"


def test_marker_follow_up_cannot_cover_loudness(follow_up, monkeypatch):
    triggers, created = follow_up
    monkeypatch.setattr("media_preview_generator.loudness.job.loudness_enabled_anywhere", lambda configs: True)
    follow_ups.get_job_manager().get_pending_jobs.return_value = [
        SimpleNamespace(
            id="intro-1",
            kind=triggers.JOB_KIND_INTRO_CREDITS,
            started_at=None,
            config={"follows_job_id": "p1", "file_paths": ["/m/a.mkv"], "source": "sonarr"},
        )
    ]
    assert follow_ups.submit_audio_follow_up(job.LOUDNESS_KIND, "p1", ["/m/a.mkv"], "sonarr", None) == ["ld-1"]
    assert created[0]["file_paths"] == ["/m/a.mkv"]
    assert created[0]["follows_job_id"] == "p1"


# Every pin, attempt (the last one ends the retries) and pending kind appears at least twice.
@pytest.mark.parametrize(
    ("pin", "attempt", "pending"),
    [
        (None, 0, job.WAITING),
        ("plex-2", 3 - 1, job.NOT_IN_LIBRARY),
        (None, 3, "retryable_failure"),
        ("plex-2", 3, job.WAITING),
        ("plex-2", 0, "retryable_failure"),
        (None, 3 - 1, job.NOT_IN_LIBRARY),
    ],
)
def test_failed_file_keeps_pending_publisher_retries_scoped_and_bounded(run, pin, attempt, pending):
    config = run["jm"].get_job.return_value.config
    config.update(server_id=pin, retry_attempt=attempt, source="plex")
    rows = [
        {"server_id": "plex-1", "status": job.FAILED, "message": "permanent failure"},
        {"server_id": "plex-2", "status": pending, "message": "temporary failure"},
    ]
    if pending == "retryable_failure":
        rows = [{"server_id": "plex-2", "status": job.FAILED, "retryable": True, "message": "mixed track results"}]
    run["outcomes"] = {"/m/a.mkv": job.FAILED}
    run["publisher_rows"] = {"/m/a.mkv": rows}
    job.run_loudness_job("j1")
    assert run["jm"].set_job_outcome.call_args.args[1][job.FAILED] == 1
    run["jm"].record_file_result.assert_called_once_with(
        "j1", "/m/a.mkv", job.FAILED, "", "CPU 1", servers=rows, server_messages=True, uncapped=False
    )
    if attempt == 3:
        assert run["retries"] == []
        assert run["jm"].complete_job.call_args.kwargs["error"] == "1 file(s) failed. Check the Files panel."
    else:
        (retried,) = run["retries"]
        baseline = retried.pop("retry_baseline")
        assert baseline["outcome"] == {job.FAILED: 1}
        assert set(baseline["files"]) == {"/m/a.mkv"}
        assert baseline["files"]["/m/a.mkv"]["outcome"] == job.FAILED
        assert retried == {
            "library_name": "Retry: Plex loudness: 1 file(s)",
            "priority": 3,
            "source": "plex",
            "file_paths": ["/m/a.mkv"],
            "server_id": pin,
            "retry_attempt": attempt + 1,
            "retry_delay_s": scaled_backoff_delay(attempt + 1, 30),
            "parent_job_id": "j1",
            "max_retries": 3,
            "start": False,
            "retry_reason": {"unresolved": 0, "stale_paths": 0, "pending_by_server": {"Plex": 1}},
        }


def test_permanent_publisher_failures_do_not_create_retries(run):
    run["outcomes"] = {"/m/a.mkv": job.FAILED}
    run["publisher_rows"] = {"/m/a.mkv": [{"server_id": "plex-1", "status": job.FAILED}]}
    job.run_loudness_job("j1")
    assert run["retries"] == []


def test_a_failed_file_is_named_in_the_job_log(run, loguru_caplog):
    run["outcomes"] = {"/m/a.mkv": job.FAILED, "/m/b.mkv": job.WRITTEN}

    job.run_loudness_job("j1")

    failed_lines = [r.getMessage() for r in loguru_caplog.records if "Loudness of" in r.getMessage()]
    assert failed_lines == [f"Loudness of {job.display_name('/m/a.mkv')} failed: "]


def test_a_retry_whose_only_files_failed_is_left_for_revival_while_the_app_stops(run, monkeypatch):
    # The stop kills FFmpeg, so the file fails with nothing to retry: it is unfinished, not a result.
    ended = []
    monkeypatch.setattr(audio_runner, "is_shutting_down", lambda: True)
    monkeypatch.setattr(audio_runner, "_finish_chain", lambda *a, **kw: ended.append("end"))
    run["jm"].get_job.return_value.config.update(parent_job_id="head-1", is_retry=True, retry_attempt=3)
    run["outcomes"] = {"/m/a.mkv": job.FAILED}

    job.run_loudness_job("j1")

    run["jm"].leave_for_revive.assert_called_once_with("j1")
    run["jm"].complete_job.assert_not_called()
    assert ended == []


@pytest.mark.parametrize("attempt", [0, 3], ids=["retry-left", "retries-spent"])
@pytest.mark.parametrize("stopping", [False, True], ids=["running", "stopping"])
def test_a_success_with_a_server_still_waiting_is_left_for_revival_while_the_app_stops(
    run, monkeypatch, stopping, attempt
):
    # The file's own outcome is a success, so the job has no error or warning to keep it RUNNING on its own.
    ended = []
    monkeypatch.setattr(audio_runner, "is_shutting_down", lambda: stopping)
    monkeypatch.setattr(audio_runner, "_finish_chain", lambda *a, **kw: ended.append(kw.get("gave_up_after", "end")))
    run["jm"].get_job.return_value.config.update(parent_job_id="head-1", is_retry=True, retry_attempt=attempt)
    run["outcomes"] = {"/m/a.mkv": job.WRITTEN}
    run["publisher_rows"] = {"/m/a.mkv": [{"server_id": "plex-2", "status": job.WAITING, "message": "later"}]}

    job.run_loudness_job("j1")

    if stopping:
        run["jm"].leave_for_revive.assert_called_once_with("j1")
        run["jm"].complete_job.assert_not_called()
        assert run["retries"] == [] and ended == []
    else:
        run["jm"].leave_for_revive.assert_not_called()
        assert len(run["retries"]) == (1 if attempt == 0 else 0)
        # A queued retry keeps the chain open; the last attempt ends it and says how many retries it had.
        assert ended == ([] if attempt == 0 else [3])


@pytest.mark.parametrize("handler", ["check_fn", "process_fn"])
def test_handler_exception_clears_its_current_file(tmp_path, monkeypatch, handler: str) -> None:
    manager = JobManager(config_dir=str(tmp_path))
    entry = manager.create_job(kind="loudness", library_name="Failure cleanup")

    def fail(*args, **kwargs):
        assert entry.progress.current_files == ["/media/failure.mkv"]
        raise OSError("file vanished")

    monkeypatch.setattr(f"{job.__name__}.{'check_item' if handler == 'check_fn' else 'process_item'}", fail)

    def activity(path: str, started: bool) -> None:
        manager.update_progress(entry.id, **{"file_started" if started else "file_finished": path})

    handlers = job.kind_handlers(job.LoudnessContext(registry=Mock(), ffmpeg="ffmpeg"), active_files_callback=activity)
    try:
        with pytest.raises(OSError, match="file vanished"):
            getattr(handlers, handler)(ProcessableItem(canonical_path="/media/failure.mkv", server_id=""))
        assert entry.progress.current_files == []
    finally:
        manager.close()
