"""What one Intro & Credits job does while it runs."""

import logging
import os
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from media_preview_generator.gpu import cache
from media_preview_generator.job_kinds import JOB_KIND_INTRO_CREDITS
from media_preview_generator.jobs import admission, group_runtime, lifecycle
from media_preview_generator.jobs import start as preview_runner
from media_preview_generator.marker_types import FileIdentity, MarkerType, Source
from media_preview_generator.markers import job_runner
from media_preview_generator.markers.source_counts import DecidedByTally
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.web.job_models import JobStatus
from tests.helpers.pools import counted_pool
from tests.markers.fakes import (
    job_item,
)


class TestRun:
    def _run(self, items=None, warnings=None):
        from media_preview_generator.markers import reconcile

        items = [job_item()] if items is None else items
        listing = reconcile.CheckServersListing(list(items), list(warnings or []))
        with (
            patch.object(job_runner, "build_items", return_value=(items, warnings or [], {})) as build,
            patch.object(reconcile, "check_servers_listing", return_value=listing) as self.listing,
        ):
            job_runner.run_intro_credits_job("j1")
        return build

    def test_submits_items_with_kind_handlers_and_job_priority_then_completes(self, env):
        items = [job_item("/m/a.mkv"), job_item("/m/b.mkv")]
        build = self._run(items, ["Couldn't list X"])

        assert build.call_args.args == (env.job.config,)
        assert build.call_args.kwargs["registry"] is env.registry
        assert build.call_args.kwargs["enabled"] is job_runner.markers_on
        assert build.call_args.kwargs["libraries"] is job_runner.marker_libraries
        assert build.call_args.kwargs["label"] == "Intro & Credits"
        env.get_dispatcher.assert_called_once_with(env.config, env.gpus)
        kwargs = env.dispatcher.submit_items.call_args.kwargs
        assert kwargs["job_id"] == "j1" and kwargs["items"] == items
        assert kwargs["config"] is env.config and kwargs["registry"] is env.registry
        assert kwargs["kind"] == JOB_KIND_INTRO_CREDITS and kwargs["handlers"] is env.handlers
        assert kwargs["priority"] == 3
        assert kwargs["carried_outcome"] == {}
        assert set(kwargs["callbacks"]) == {"progress_callback", "worker_callback", "cancel_check", "pause_check"}
        env.kind_handlers.assert_called_once_with(env.ctx)
        ctx_kwargs = env.build_context.call_args.kwargs
        assert ctx_kwargs["registry"] is env.registry and ctx_kwargs["config"] is env.config
        assert ctx_kwargs["force"] is False
        env.gate.acquire.assert_called_once()
        assert env.gate.acquire.call_args.kwargs["priority"] == 3
        env.jm.start_job.assert_called_once_with("j1")
        env.jm.set_job_outcome.assert_called_once_with("j1", {"markers_published": 1})
        env.jm.complete_job.assert_called_once_with("j1", warning="Couldn't list X")
        env.gate.release.assert_called_once_with()

    def test_the_detector_checks_run_before_the_job_takes_a_gate_slot(self, env, monkeypatch):
        # The first job of a process pays for them (ffmpeg listing its muxers, up to 30 s of the text detection
        # check): a job that holds a slot meanwhile keeps another job out for nothing. build_context, after the gate,
        # reads the answers each check keeps for the process.
        order = []
        checks = MagicMock(side_effect=lambda ffmpeg_path: order.append(("checks", ffmpeg_path)))
        monkeypatch.setattr(job_runner, "run_detector_checks", checks)
        env.gate.acquire.side_effect = lambda **kw: order.append("gate") or True
        env.build_context.side_effect = lambda **kw: order.append("context") or env.ctx
        self._run()
        assert order == [("checks", None), "gate", "context"]

    def test_a_job_waiting_for_its_slot_is_seen_waiting_as_it_starts_and_on_every_wait_tick(self, env):
        # A restart ages a job waiting for a slot by the downtime only (JobManager.note_slot_wait, throttled there):
        # the runner says so as it starts waiting and on each tick of the wait.
        order = []
        env.jm.note_slot_wait.side_effect = lambda job_id: order.append(("seen", job_id))

        def acquire(*, on_wait, **kwargs):
            order.append("gate")
            on_wait(3)
            return True

        env.gate.acquire.side_effect = acquire
        self._run()
        assert order == [("seen", "j1"), "gate", ("seen", "j1")]

    def test_a_job_cancelled_while_waiting_for_its_slot_has_still_only_run_the_checks(self, env, monkeypatch):
        checks = MagicMock()
        monkeypatch.setattr(job_runner, "run_detector_checks", checks)
        env.gate.acquire.return_value = False
        self._run()
        checks.assert_called_once_with(None)
        env.build_context.assert_not_called()
        env.jm.cancel_job.assert_called_once_with("j1")

    @pytest.mark.parametrize(
        ("all_paused", "job_paused", "by_schedule", "frozen"),
        [
            (True, False, False, True),  # Pause all, quiet hours
            (False, True, True, True),  # the job's schedule's stop time
            (False, True, False, False),  # the job paused by hand: its running file finishes
            (True, True, False, True),  # paused by hand while everything is paused too
            (False, False, False, False),
        ],
        ids=["pause-all", "schedule-stop-time", "job-paused-by-hand", "both", "running"],
    )
    def test_what_freezes_a_running_files_ffmpeg(self, env, all_paused, job_paused, by_schedule, frozen):
        from media_preview_generator.web.job_models import PAUSED_BY_SCHEDULE

        self._run()
        freeze_check = env.ctx.freeze_check
        env.sm.processing_paused = all_paused
        env.jm.is_pause_requested.return_value = job_paused
        env.job.paused = job_paused
        env.job.config = {**env.job.config, **({PAUSED_BY_SCHEDULE: True} if by_schedule else {})}
        assert freeze_check() is frozen

    def test_each_gpus_decode_check_starts_in_the_background_when_the_pool_is_built(self, env, monkeypatch):
        env.ctx.local_detectors = (
            SimpleNamespace(source=Source.SEASON_AUDIO),
            SimpleNamespace(source=Source.CREDITS_TEXT),
        )
        order = []
        env.get_dispatcher.side_effect = lambda *a: order.append("pool") or env.dispatcher
        started = MagicMock(side_effect=lambda gpus, ffmpeg: order.append(("checks", list(gpus), ffmpeg)) or [])
        monkeypatch.setattr(job_runner.decode_check, "start_checks", started)
        env.dispatcher.submit_items.side_effect = lambda **kw: order.append("submit") or env.tracker
        self._run()
        assert order == ["pool", ("checks", [("nvidia", "/dev/nvidia0")], "/usr/bin/ffmpeg"), "submit"]

    def test_a_job_without_credit_text_detection_starts_no_decode_check(self, env, monkeypatch):
        env.ctx.local_detectors = (SimpleNamespace(source=Source.SEASON_AUDIO),)
        started = MagicMock(return_value=[])
        monkeypatch.setattr(job_runner.decode_check, "start_checks", started)
        self._run()
        started.assert_not_called()

    def test_the_shared_worker_pool_is_the_running_jobs_pool(self, env):
        # POST /api/jobs/<id>/workers/add and /remove act on the running job's pool; with only Intro & Credits jobs
        # running nothing else registers one, and those routes would answer 409.
        order = []
        env.jm.set_active_worker_pool.side_effect = lambda job_id, pool: order.append(("pool", job_id, pool))
        env.dispatcher.submit_items.side_effect = lambda **kw: order.append("submit") or env.tracker
        self._run()
        assert order == [("pool", "j1", env.dispatcher.worker_pool), "submit"]

    def test_the_shared_pool_is_fitted_to_the_saved_groups_before_items_go_in(self, env, monkeypatch):
        # The job's config was read before the files were listed; groups saved in between, while no pool existed
        # yet, only reach the pool here. It runs after the pool is registered, so a save that lands later finds the
        # pool itself.
        order = []
        monkeypatch.setattr(group_runtime, "refresh_worker_groups", lambda pool, *a, **k: order.append(("fit", pool)))
        env.jm.set_active_worker_pool.side_effect = lambda job_id, pool: order.append("pool")
        env.dispatcher.submit_items.side_effect = lambda **kw: order.append("submit") or env.tracker
        self._run()
        assert order == ["pool", ("fit", env.dispatcher.worker_pool), "submit"]

    def test_the_saved_groups_and_gpu_config_are_read_and_applied_under_the_settings_lock(self, env, monkeypatch):
        # Read and applied under the lock, so a save landing in between isn't undone. Detection never runs under the
        # lock; its list is read again afterwards, for GPUs that a late check found in between.
        order = []
        late = [{"type": "nvidia", "device": "/dev/nvidia0"}]
        lists = [[], late, late]

        def ensure_gpu_cache():
            order.append("detect")
            return lists.pop(0)

        def build_selected_gpus(settings, detected=None):
            order.append(("gpus read", detected))
            return env.gpus

        monkeypatch.setattr(cache, "ensure_gpu_cache", ensure_gpu_cache)
        monkeypatch.setattr(group_runtime, "build_selected_gpus", build_selected_gpus)
        monkeypatch.setattr(
            group_runtime,
            "refresh_worker_groups",
            lambda pool, config, selected, **k: order.append(("fit", selected)),
        )
        env.sm.locked.return_value.__enter__.side_effect = lambda *a: order.append("lock")
        env.sm.locked.return_value.__exit__.side_effect = lambda *a: order.append("unlock")
        self._run()
        fitted = [("fit", env.gpus), "unlock", "detect"]
        assert env.get_dispatcher.call_args.args == (env.config, env.gpus)
        assert order == ["detect", "lock", ("gpus read", []), *fitted, "lock", ("gpus read", late), *fitted]

    @pytest.mark.parametrize(("force", "expected"), [(True, True), (False, False), (None, False), ("", False)])
    def test_force_from_job_config_reaches_the_pipeline_context(self, env, force, expected):
        env.job.config = {"libraries": [], "force": force}
        self._run()
        assert env.build_context.call_args.kwargs["force"] is expected

    def test_the_files_a_run_marked_missing_are_one_line_of_the_jobs_log(self, env, loguru_caplog):
        env.ctx.take_missing.return_value = 3
        self._run()
        assert "3 files are missing from disk; they're left out of Intro & Credits jobs until they come back" in (
            loguru_caplog.text
        )

    def test_nothing_marked_missing_logs_no_line(self, env, loguru_caplog):
        self._run()
        assert "missing from disk" not in loguru_caplog.text

    def test_no_warnings_completes_cleanly(self, env):
        self._run()
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    @pytest.mark.parametrize(
        ("config", "items", "swept"),
        [
            ({}, None, True),
            ({"reconcile": True}, None, True),
            ({}, [], True),
            ({"retry_attempt": 1, "file_paths": ["/m/a.mkv"]}, None, False),
            ({"verify": True, "file_paths": ["/m/a.mkv"]}, None, False),
        ],
        ids=["library", "check-servers", "no-files", "retry", "verify"],
    )
    def test_a_job_sweeps_the_fingerprint_cache_when_it_ends_unless_it_follows_another(self, env, config, items, swept):
        env.job.config = {"libraries": [], **config}
        server_configs = [MagicMock(name="plex-config")]
        env.registry.configs.return_value = server_configs
        with patch.object(job_runner, "start_fingerprint_sweep", return_value=True) as sweep:
            self._run(items)
        # The job's server configs give the deleted-file sweep that runs first its disk roots.
        assert sweep.call_args_list == ([call(env.ctx.store, configs=server_configs)] if swept else [])
        assert env.jm.complete_job.call_count == 1

    def test_the_cleanup_starts_after_the_slot_is_back_and_outside_the_jobs_log(self, env):
        from media_preview_generator.jobs.worker import is_job_thread_for

        seen = []
        sweep = MagicMock(
            side_effect=lambda store, **_kw: seen.append(
                (env.gate.release.called, is_job_thread_for(threading.get_ident(), "j1"))
            )
        )
        with patch.object(job_runner, "start_fingerprint_sweep", sweep):
            self._run()
        assert seen == [(True, False)]

    def test_a_cancelled_job_starts_no_sweep(self, env):
        env.tracker.get_result.return_value = {**env.tracker.get_result.return_value, "cancelled": True}
        with patch.object(job_runner, "start_fingerprint_sweep") as sweep:
            self._run()
        env.jm.cancel_job.assert_called_once_with("j1")
        sweep.assert_not_called()

    def test_a_sweep_that_cant_start_leaves_the_completed_job_alone(self, env):
        with patch.object(job_runner, "start_fingerprint_sweep", side_effect=RuntimeError("can't start new thread")):
            self._run()
        env.jm.complete_job.assert_called_once_with("j1", warning=None)
        env.gate.release.assert_called_once_with()

    def test_a_sweep_blocked_on_the_file_system_holds_neither_the_job_nor_its_slot(self, env, tmp_path, monkeypatch):
        from media_preview_generator.markers.audio import fingerprint as fpmod

        monkeypatch.setattr(job_runner, "start_fingerprint_sweep", fpmod.start_fingerprint_sweep)
        monkeypatch.setattr(fpmod, "_sweep_started_at", None)
        monkeypatch.setattr(fpmod, "SWEEP_MIN_GAP_S", 0.0)  # only the running sweep can keep a second one out
        store = MarkerStore(str(tmp_path / "markers.db"))
        env.ctx.store = store
        media = tmp_path / "Season 01" / "S01E01.mkv"
        media.parent.mkdir()
        media.write_bytes(b"x")
        rec = store.upsert_file(FileIdentity(str(media), 1, 1), duration_ms=300_000, season_key=None, is_movie=False)
        store.set_fingerprint(rec.id, size=1, mtime_ns=1, window="intro", start_s=0.0, length_s=105.0, algorithm=1,
                              points=b"")  # fmt: skip
        entered, unblock, real_stat = threading.Event(), threading.Event(), os.stat

        def stat(path, *args, **kwargs):  # a hard-mounted share that stalls: no error, no answer
            if str(path) == str(media):
                entered.set()
                unblock.wait(10)
            return real_stat(path, *args, **kwargs)

        sweeping_at_release = []
        env.gate.release.side_effect = lambda: sweeping_at_release.append(fpmod._SWEEP_LOCK.locked())
        try:
            with (
                patch.object(fpmod.os, "stat", side_effect=stat),
                patch.object(store, "fingerprint_checks", wraps=store.fingerprint_checks) as listed,
            ):
                self._run()
                assert entered.wait(5) and fpmod._SWEEP_LOCK.locked()  # the sweep is stuck in os.stat; the job returned
                env.jm.complete_job.assert_called_once_with("j1", warning=None)
                assert sweeping_at_release == [False]  # the slot was given back before the sweep started
                self._run()  # the next job completes too, and starts no second sweep
                assert env.jm.complete_job.call_count == 2 and sweeping_at_release == [False, True]
                assert listed.call_count == 1
                unblock.set()
                assert fpmod._SWEEP_LOCK.acquire(timeout=5)
                fpmod._SWEEP_LOCK.release()
        finally:
            unblock.set()
            store.close()

    @pytest.mark.parametrize(
        ("outcome", "warnings", "expected"),
        [
            ({"markers_published": 2, "failed": 0}, [], {"warning": None}),
            ({"markers_published": 2, "failed": 0}, ["Couldn't list X"], {"warning": "Couldn't list X"}),
            ({"markers_published": 2, "markers_none": 1, "failed": 1}, [], {"warning": "1 file(s) failed"}),
            (
                {"markers_up_to_date": 1, "failed": 2},
                ["Couldn't list X"],
                {"warning": "2 file(s) failed | Couldn't list X"},
            ),
            ({"markers_published": 0, "failed": 3}, [], {"error": "All 3 file(s) failed. See the Files panel."}),
            (
                {"markers_published": 0, "failed": 3},
                ["Couldn't list X"],
                {"error": "All 3 file(s) failed. See the Files panel. | Couldn't list X"},
            ),
            ({"markers_published": 0, "failed": 0}, [], {"warning": None}),
            # The preview runner's rule (classify_job_completion's all_not_found): a job whose files are all missing
            # from disk, with no retry waiting for them, is red, not green.
            (
                {"skipped_file_not_found": 3},
                [],
                {"error": "All 3 file(s) weren't found on disk. See each file's reason in the Files panel."},
            ),
            (
                {"skipped_file_not_found": 2, "failed": 1},
                ["Couldn't list X"],
                {"error": "All 3 file(s) failed or weren't found on disk. See the Files panel. | Couldn't list X"},
            ),
            # One file found is a job that did something: the missing ones are its rows, as before.
            ({"skipped_file_not_found": 2, "markers_up_to_date": 1}, [], {"warning": None}),
        ],
        ids=[
            "none-failed",
            "none-failed-warnings",
            "some-failed",
            "some-failed-warnings",
            "all-failed",
            "all-failed-warnings",
            "nothing-counted",
            "all-missing",
            "all-missing-or-failed",
            "some-missing",
        ],
    )
    def test_completion_is_red_when_every_file_failed_and_amber_when_some_did(self, env, outcome, warnings, expected):
        env.tracker.get_result.return_value = {**env.tracker.get_result.return_value, "outcome": outcome}
        self._run([job_item("/m/a.mkv"), job_item("/m/b.mkv"), job_item("/m/c.mkv")], warnings)
        env.jm.complete_job.assert_called_once_with("j1", **expected)
        env.jm.set_job_outcome.assert_called_once_with("j1", outcome)

    def test_pipeline_priority_follows_live_priority_changes(self, env):
        self._run()
        priority = env.build_context.call_args.kwargs["priority"]
        assert callable(priority) and priority() == 3
        env.job.priority = 1  # the user raises the running job to High
        assert priority() == 1

    def test_priority_changed_while_submitting_is_applied_to_the_tracker(self, env):
        def submit(**kwargs):
            env.job.priority = 1  # route updates the job before this tracker is registered
            return env.tracker

        env.dispatcher.submit_items.side_effect = submit
        self._run()
        env.dispatcher.update_job_priority.assert_called_once_with("j1", 1)

    def test_unchanged_priority_is_not_pushed_again(self, env):
        self._run()
        env.dispatcher.update_job_priority.assert_not_called()

    def test_gate_is_acquired_at_the_priority_in_force_when_the_job_starts(self, env):
        env.job.priority = 1
        self._run()
        assert env.gate.acquire.call_args.kwargs["priority"] == 1
        env.gate.release.assert_called_once_with()
        assert env.dispatcher.submit_items.call_args.kwargs["priority"] == 1

    def test_pause_check_honours_slot_job_and_global_pause(self, env):
        seen = {}

        def during_wait(timeout=None):
            pause_check = env.dispatcher.submit_items.call_args.kwargs["callbacks"]["pause_check"]
            for job_flag, global_flag in ((False, False), (True, False), (False, True), (True, True)):
                env.jm.is_pause_requested.return_value = job_flag
                env.sm.processing_paused = global_flag
                seen[(job_flag, global_flag)] = pause_check()
            env.jm.is_pause_requested.return_value = False
            env.sm.processing_paused = False
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        assert seen == {(False, False): False, (True, False): True, (False, True): True, (True, True): True}

    def test_callbacks_report_progress_and_workers_to_the_job(self, env):
        def during_wait(timeout=None):
            callbacks = env.dispatcher.submit_items.call_args.kwargs["callbacks"]
            callbacks["progress_callback"](1, 4, "Looking up markers…")
            callbacks["worker_callback"](
                [
                    {
                        "worker_id": 0,
                        "worker_type": "GPU",
                        "worker_name": "GPU 0",
                        "status": "busy",
                        "current_title": "Intro & Credits · a.mkv",
                        "remaining_time": 90,
                        "current_phase": "Reading chapters…",
                    }
                ]
            )
            assert callbacks["cancel_check"]() is False
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        env.jm.update_progress.assert_any_call(
            "j1", percent=25.0, processed_items=1, total_items=4, current_item="Looking up markers…"
        )
        key, status = env.jm.update_worker_status.call_args.args
        assert key == "GPU_0" and status.current_phase == "Reading chapters…" and status.eta
        env.jm.prune_worker_statuses.assert_called_once_with({"GPU_0"})
        env.jm.emit_worker_statuses.assert_called_once()

    def test_worker_callback_carries_the_cpu_fallback_state(self, env):
        def during_wait(timeout=None):
            env.dispatcher.submit_items.call_args.kwargs["callbacks"]["worker_callback"](
                [
                    {
                        "worker_id": 0,
                        "worker_type": "GPU",
                        "worker_name": "GPU 0",
                        "status": "idle",
                        "current_title": "",
                        "fallback_active": True,
                        "fallback_reason": "GPU processing failed (exit code 255)",
                        "fallback_title": "Intro & Credits · a.mkv",
                    }
                ]
            )
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        _key, status = env.jm.update_worker_status.call_args.args
        assert status.fallback_active is True
        assert status.fallback_reason == "GPU processing failed (exit code 255)"
        assert status.fallback_title == "Intro & Credits · a.mkv"

    def test_marker_callback_preserves_other_jobs_chapter_progress_through_socket(self, env, tmp_path, monkeypatch):
        from media_preview_generator.jobs.dispatcher import JobDispatcher
        from media_preview_generator.web.jobs import JobManager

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
        for method in ("update_worker_status", "prune_worker_statuses", "emit_worker_statuses"):
            monkeypatch.setattr(env.jm, method, getattr(manager, method))
        preview, marker = pool.snapshot_workers()
        preview.is_busy = marker.is_busy = True
        preview.current_job_id = "preview-job"
        marker.current_job_id = "j1"
        preview.current_task = "/media/movie-a.mkv"
        marker.current_task = "/media/episode.mkv"
        marker.media_title = "Episode"
        marker.current_phase = "Fingerprinting audio…"

        def during_wait(timeout=None):
            callback = env.dispatcher.submit_items.call_args.kwargs["callbacks"]["worker_callback"]
            for title, processed, total, stage in (
                ("Movie A", 2, 6, "extracting"),
                ("Movie A", 4, 6, "extracting"),
                ("Movie B", 0, 0, "preparing"),
                ("Movie B", 1, 3, "extracting"),
            ):
                preview.media_title = title
                preview.current_task = f"/media/{title.lower().replace(' ', '-')}.mkv"
                preview.current_phase = "Chapter thumbnails for Plex…"
                snapshot = {"stage": stage, "processed": processed, "total": total, "ready": processed, "failed": 0}
                preview.chapter_progress = snapshot
                delivered.clear()
                callback(dispatcher.build_worker_statuses())
                assert delivered.wait(2), "Worker update never reached the SocketIO emitter"
                rows = emitted[-1]["workers"]
                assert rows[0]["current_title"] == title
                assert rows[0]["chapter_progress"] == snapshot
                assert rows[0]["ffmpeg_started"] is False
                assert rows[1]["current_phase"] == "Fingerprinting audio…"
                assert rows[1]["chapter_progress"] is None
                assert manager.get_worker_statuses()[0].to_dict()["chapter_progress"] == snapshot
            preview.is_busy = False
            delivered.clear()
            callback(dispatcher.build_worker_statuses())
            assert delivered.wait(2)
            assert emitted[-1]["workers"][0]["chapter_progress"] is None
            assert emitted[-1]["workers"][0]["current_title"] == ""
            return True

        env.tracker.wait.side_effect = during_wait
        try:
            self._run()
            assert len(emitted) == 5
        finally:
            preview.is_busy = marker.is_busy = False
            pool.shutdown()
            manager.close()

    def test_file_results_are_recorded_on_this_job(self, env):
        with patch.object(job_runner, "set_file_result_callback") as set_cb:
            self._run()
        callback = set_cb.call_args_list[0].args[0]
        assert set_cb.call_args_list[0].kwargs == {"job_id": "j1"}
        callback("/m/a.mkv", "markers_published", "1 marker(s)", "Lookup", servers=[{"id": "jf-1"}])
        env.jm.record_file_result.assert_called_once_with(
            "j1",
            "/m/a.mkv",
            "markers_published",
            "1 marker(s)",
            "Lookup",
            servers=[{"id": "jf-1"}],
            server_messages=True,
        )

    def test_each_file_result_updates_the_jobs_decided_by_counts(self, env):
        env.ctx.decided_by = DecidedByTally()
        with patch.object(job_runner, "set_file_result_callback") as set_cb:
            self._run()
        callback = set_cb.call_args_list[0].args[0]
        # The pipeline counts a file before its result reaches the job.
        env.ctx.decided_by.add({MarkerType.CREDITS: "credits_text"})
        env.jm.set_marker_sources.reset_mock()

        callback("/m/a.mkv", "markers_published", "", "Lookup", servers=[])

        env.jm.set_marker_sources.assert_called_once_with("j1", {"credits": {"credits_text": 1}})

    def test_the_finished_job_stores_the_final_counts_after_every_file(self, env):
        # Worker threads store their snapshots in any order, so the last per-file one may be stale.
        env.ctx.decided_by = DecidedByTally()
        env.tracker.get_result.side_effect = lambda: (
            env.ctx.decided_by.add({MarkerType.INTRO: "chapters"}),
            {"completed": 1, "failed": 0, "total": 1, "cancelled": False, "outcome": {"markers_published": 1}},
        )[1]

        self._run()

        assert env.jm.set_marker_sources.call_args_list[-1] == call("j1", {"intro": {"chapters": 1}})
        stored_at = env.jm.method_calls.index(call.set_marker_sources("j1", {"intro": {"chapters": 1}}))
        completed_at = next(i for i, c in enumerate(env.jm.method_calls) if c[0] == "complete_job")
        assert stored_at < completed_at

    def test_the_slot_is_given_back_once_the_files_are_submitted_and_a_pause_never_touches_the_gate(
        self, env, monkeypatch
    ):
        from media_preview_generator.web.job_gate import JobGate

        gate = JobGate()
        monkeypatch.setattr(job_runner, "get_job_gate", lambda: gate)
        monkeypatch.setattr(lifecycle, "get_job_gate", lambda: gate)
        state = {"paused": False}
        env.jm.is_pause_requested.side_effect = lambda jid: state["paused"]
        steps = []

        def during_wait(timeout=None):
            pause_check = env.dispatcher.submit_items.call_args.kwargs["callbacks"]["pause_check"]
            steps.append(len(steps))
            assert gate.snapshot()[0] == 0, "start-up is over: no slot is held while the files run"
            if len(steps) == 1:
                state["paused"] = True
                assert pause_check() is True
                return False
            state["paused"] = False
            assert pause_check() is False
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        assert steps == [0, 1]
        assert gate.snapshot()[0] == 0
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    def test_cancel_while_paused_waits_for_the_dispatcher_without_retaking_a_slot(self, env):
        state = {"paused": False}
        env.jm.is_pause_requested.side_effect = lambda jid: state["paused"]
        calls = []

        def during_wait(timeout=None):
            calls.append(len(calls))
            if len(calls) == 1:
                state["paused"] = True
                return False
            if len(calls) == 2:
                # Cancelling clears the job's pause flag (JobManager.cancel_job).
                env.jm.is_cancellation_requested.return_value = True
                state["paused"] = False
                return False
            env.tracker.get_result.return_value = {**env.tracker.get_result.return_value, "cancelled": True}
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        env.gate.acquire.assert_called_once()
        env.gate.release.assert_called_once_with()
        env.jm.complete_job.assert_not_called()

    def test_a_job_with_a_follows_label_never_waits_for_the_job_it_names(self, env, monkeypatch):
        from media_preview_generator.web.job_models import JobStatus

        env.job.config = {"follows_job_id": "prev-1"}
        preview = MagicMock(status=JobStatus.RUNNING, progress=SimpleNamespace(retry_eta=None))
        env.jm.get_job.side_effect = lambda jid: preview if jid == "prev-1" else env.job
        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=MagicMock(side_effect=AssertionError("waited"))))
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=MagicMock(side_effect=AssertionError("waited"))))
        self._run()
        env.dispatcher.submit_items.assert_called_once()
        env.jm.complete_job.assert_called_once_with("j1", warning=None)

    @pytest.mark.parametrize("others_running", [True, False])
    def test_teardown_clears_per_job_state(self, env, others_running):
        env.jm.get_running_jobs.return_value = [MagicMock()] if others_running else []
        with (
            patch.object(job_runner, "set_file_result_callback") as set_cb,
            patch.object(lifecycle, "set_file_result_callback", set_cb),
            patch.object(job_runner, "clear_failures") as clear_failures,
        ):
            self._run()
        env.jm.clear_pause_flag.assert_called_once_with("j1")
        env.jm.clear_cancellation_flag.assert_called_once_with("j1")
        env.jm.clear_active_worker_pool.assert_called_once_with("j1")
        assert set_cb.call_args_list[-1].args == (None,) and set_cb.call_args_list[-1].kwargs == {"job_id": "j1"}
        clear_failures.assert_called_once()
        assert env.jm.clear_worker_statuses.called is (not others_running)

    def test_job_failure_bucket_is_cleared_when_the_job_ends(self, env):
        from media_preview_generator.processing.failures import failure_scope, get_failures, record_failure

        with failure_scope("j1"):
            record_failure("/m/a.mkv", 1, "left over from this job")
        self._run()
        with failure_scope("j1"):
            assert get_failures() == []

    def test_teardown_unregisters_the_job_thread(self, env):
        with (
            patch.object(job_runner, "register_job_thread") as register,
            patch.object(job_runner, "unregister_job_thread") as unregister,
        ):
            self._run()
        register.assert_called_once_with("j1")
        unregister.assert_called_once_with()

    @pytest.mark.parametrize("warnings", [[], ["Couldn't list JF-1: TimeoutError: slow"]])
    def test_nothing_to_do_completes_with_warning_and_never_submits(self, env, warnings):
        self._run([], warnings)
        env.dispatcher.submit_items.assert_not_called()
        warning = env.jm.complete_job.call_args.kwargs["warning"]
        assert "no files" in warning.lower()
        assert all(w in warning for w in warnings)
        env.gate.release.assert_called_once_with()

    @pytest.mark.parametrize(
        ("warnings", "expected"),
        [([], None), (["Skipped PLEX-1: Plex is stopped", "Couldn't read what 2 item(s) show on JF-1"],
                      "Skipped PLEX-1: Plex is stopped | Couldn't read what 2 item(s) show on JF-1")],
        ids=["clean", "with-warnings"],
    )  # fmt: skip
    def test_check_servers_with_nothing_drifted_completes_at_once_with_a_log_line(self, env, warnings, expected):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        self._run([], warnings)
        env.dispatcher.submit_items.assert_not_called()
        env.jm.add_log.assert_any_call("j1", "INFO - Every server checked still shows what this app published")
        env.jm.complete_job.assert_called_once_with("j1", warning=expected)

    @pytest.mark.parametrize(("config", "recheck"), [({"reconcile": True}, True), ({"libraries": []}, False)])
    def test_only_check_servers_asks_servers_again_for_their_own_markers(self, env, config, recheck):
        env.job.config = config
        build = self._run()
        assert env.build_context.call_args.kwargs["recheck_empty_server_markers"] is recheck
        assert (self.listing.called, build.called) == (recheck, not recheck)

    def test_check_servers_keeps_its_listing_on_the_job_for_a_run_revived_after_a_restart(self, env):
        from media_preview_generator.markers import reconcile

        env.job.config = {"reconcile": True, "source": "reconcile"}
        self._run([job_item("/m/a.mkv"), job_item("/m/b.mkv")], ["Couldn't check X"])
        # Kept whole while the job runs, so a revived run checks these files without reading every server back again.
        # Taken off again once the job has ended (only a revive needs it).
        order = [c for c in env.jm.mock_calls if c[0] in ("merge_job_config", "complete_job")]
        assert order == [
            call.merge_job_config(
                "j1",
                {
                    reconcile.LISTING_CONFIG_KEY: {
                        "files": ["/m/a.mkv", "/m/b.mkv"],
                        "warnings": ["Couldn't check X"],
                        "drifted": {},
                        "rechecks": {},
                        "retries": {},
                        "listed_at": None,
                    }
                },
            ),
            call.complete_job("j1", warning="Couldn't check X"),
            call.merge_job_config("j1", {}, remove=(reconcile.LISTING_CONFIG_KEY,)),
        ]

    def test_a_revived_check_servers_job_checks_the_files_its_first_run_listed(self, env):
        from media_preview_generator.markers import reconcile

        stored = reconcile.CheckServersListing(
            [job_item("/m/a.mkv"), job_item("/m/b.mkv")], ["Couldn't check X"], {"/m/a.mkv": frozenset({("jf-1", "x")})}
        ).to_config()
        env.job.config = {"reconcile": True, "source": "reconcile", reconcile.LISTING_CONFIG_KEY: stored}
        with (
            patch.object(job_runner, "build_items") as build,
            patch.object(reconcile, "check_servers_listing") as listing,
        ):
            job_runner.run_intro_credits_job("j1")
        listing.assert_not_called()
        build.assert_not_called()
        env.jm.merge_job_config.assert_called_once_with("j1", {}, remove=(reconcile.LISTING_CONFIG_KEY,))
        submitted = env.dispatcher.submit_items.call_args.kwargs["items"]
        assert [(i.canonical_path, i.server_id, i.item_id_by_server, i.title) for i in submitted] == [
            ("/m/a.mkv", "", {}, "a.mkv"),
            ("/m/b.mkv", "", {}, "b.mkv"),
        ]
        env.jm.complete_job.assert_called_once_with("j1", warning="Couldn't check X")

    @pytest.mark.parametrize("ends", ["cancelled-waiting-for-a-slot", "servers-config-unloadable"])
    def test_a_revived_check_servers_job_that_ends_before_its_listing_is_read_drops_it(self, env, monkeypatch, ends):
        from media_preview_generator.markers import reconcile

        stored = reconcile.CheckServersListing([job_item("/m/a.mkv")], []).to_config()
        env.job.config = {"reconcile": True, "source": "reconcile", reconcile.LISTING_CONFIG_KEY: stored}
        if ends == "cancelled-waiting-for-a-slot":
            env.gate.acquire.return_value = False
        else:
            monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: None)
        self._run()
        env.dispatcher.submit_items.assert_not_called()
        env.jm.merge_job_config.assert_called_once_with("j1", {}, remove=(reconcile.LISTING_CONFIG_KEY,))

    def test_a_revived_check_servers_job_whose_listing_is_unusable_lists_again_and_says_so(self, env, loguru_caplog):
        from media_preview_generator.markers import reconcile

        env.job.config = {"reconcile": True, "source": "reconcile", reconcile.LISTING_CONFIG_KEY: {"files": "?"}}
        self._run([job_item("/m/b.mkv")])
        lines = [r.getMessage() for r in loguru_caplog.records if r.levelno >= logging.WARNING]
        assert self.listing.called
        assert env.dispatcher.submit_items.call_args.kwargs["items"] == [job_item("/m/b.mkv")]
        assert any("couldn't read the files" in line.lower() and "listing them again" in line for line in lines)
        # The new listing replaces it, and goes when the job ends.
        empty = {"drifted": {}, "rechecks": {}, "retries": {}, "listed_at": None}
        assert [c for c in env.jm.mock_calls if c[0] == "merge_job_config"] == [
            call.merge_job_config(
                "j1", {reconcile.LISTING_CONFIG_KEY: {"files": ["/m/b.mkv"], "warnings": [], **empty}}
            ),
            call.merge_job_config("j1", {}, remove=(reconcile.LISTING_CONFIG_KEY,)),
        ]

    def test_a_check_servers_run_cancelled_during_its_read_back_keeps_no_listing(self, env):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        env.jm.is_cancellation_requested.return_value = True
        self._run()
        assert self.listing.called  # the read-back ran and was cut short
        env.jm.merge_job_config.assert_not_called()
        env.jm.cancel_job.assert_called_once_with("j1")

    def test_check_servers_lists_its_files_with_the_jobs_store_capability_cache_and_cancel(self, env, monkeypatch):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        self._run()
        kwargs = self.listing.call_args.kwargs
        assert set(kwargs) == {"registry", "store", "max_files", "capability", "cancel_check", "progress_callback"}
        assert (kwargs["registry"], kwargs["store"], kwargs["max_files"]) == (env.registry, env.ctx.store, 500)
        cached = MagicMock(return_value="report")
        monkeypatch.setattr(job_runner, "cached_capability", cached)
        assert kwargs["capability"]("cfg", "pub") == "report"
        cached.assert_called_once_with(env.ctx, "cfg", "pub")
        assert kwargs["cancel_check"]() is False
        env.jm.is_cancellation_requested.return_value = True
        assert kwargs["cancel_check"]() is True

    def test_a_pause_during_the_read_back_waits_for_resume(self, env, monkeypatch):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        paused = iter([True, True, False])
        sleeps = []
        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=sleeps.append))
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=sleeps.append))
        seen = []

        def listing(**kwargs):
            env.jm.is_pause_requested.side_effect = lambda job_id: next(paused, False)
            seen.append(kwargs["cancel_check"]())
            seen.append(env.gate.release.call_count)  # still inside the listing, after the pause was waited out
            from media_preview_generator.markers import reconcile

            return reconcile.CheckServersListing([], [])

        from media_preview_generator.markers import reconcile

        with patch.object(reconcile, "check_servers_listing", side_effect=listing):
            job_runner.run_intro_credits_job("j1")
        assert seen == [False, 1], "the start-up slot was given back while the listing waited out the pause"
        assert len(sleeps) == 2  # one wait tick per paused answer
        env.gate.acquire.assert_called_once()
        env.gate.release.assert_called_once_with()

    def test_the_pause_wait_calls_on_pause_before_each_sleep_and_not_when_running(self, env, monkeypatch):
        env.jm.is_pause_requested.return_value = True
        calls = []

        def sleep(_seconds):
            env.jm.is_pause_requested.return_value = False

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=sleep))
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=sleep))
        check = job_runner._cancel_check_waiting_out_pause(
            job_id="j1", cancel_check=lambda: False, on_pause=lambda: calls.append("paused")
        )
        assert check() is False
        assert calls == ["paused"]
        assert check() is False
        assert calls == ["paused"]

    def test_all_processing_paused_waits_during_the_read_back_without_the_slot(self, env, monkeypatch):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            env.sm.processing_paused = False  # resumed

        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=sleep))
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=sleep))
        from media_preview_generator.markers import reconcile

        answers = []

        def listing(**kwargs):
            env.sm.processing_paused = True
            answers.append((kwargs["cancel_check"](), env.gate.release.called))
            return reconcile.CheckServersListing([], [])

        with patch.object(reconcile, "check_servers_listing", side_effect=listing):
            job_runner.run_intro_credits_job("j1")
        assert answers == [(False, True)]  # waited, and gave the start-up slot back for the wait
        assert len(sleeps) == 1

    def test_a_cancel_while_paused_during_the_read_back_ends_the_wait(self, env, monkeypatch):
        env.job.config = {"reconcile": True, "source": "reconcile"}
        cancels = iter([False, False, True])
        monkeypatch.setattr(job_runner, "time", SimpleNamespace(sleep=lambda s: None))
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=lambda s: None))
        from media_preview_generator.markers import reconcile

        answers = []

        def listing(**kwargs):
            env.jm.is_pause_requested.return_value = True
            env.jm.is_cancellation_requested.side_effect = lambda job_id: next(cancels, True)
            answers.append(kwargs["cancel_check"]())
            return reconcile.CheckServersListing([], [])

        with patch.object(reconcile, "check_servers_listing", side_effect=listing):
            job_runner.run_intro_credits_job("j1")
        assert answers == [True]
        env.jm.cancel_job.assert_called_once_with("j1")
        env.gate.release.assert_called_once_with()
        env.gate.acquire.assert_called_once()

    def test_cancel_during_enumeration_cancels_without_submitting(self, env):
        def build(cfg, **kwargs):
            env.jm.is_cancellation_requested.return_value = True
            return [job_item()], [], {}

        with patch.object(job_runner, "build_items", side_effect=build):
            job_runner.run_intro_credits_job("j1")
        env.dispatcher.submit_items.assert_not_called()
        env.jm.cancel_job.assert_called_once_with("j1")
        env.jm.complete_job.assert_not_called()

    def test_missing_job_does_nothing(self, env):
        env.jm.get_job.return_value = None
        job_runner.run_intro_credits_job("j1")
        env.gate.acquire.assert_not_called()
        env.jm.complete_job.assert_not_called()

    def test_paused_processing_leaves_job_pending(self, env):
        env.sm.processing_paused = True
        job_runner.run_intro_credits_job("j1")
        env.gate.acquire.assert_not_called()
        env.jm.start_job.assert_not_called()
        env.jm.clear_pause_flag.assert_not_called()

    @pytest.mark.parametrize("resumed", [True, False], ids=["resumed before its thread ended", "still paused"])
    def test_a_job_that_stopped_for_pause_all_starts_again_only_if_already_resumed(self, env, monkeypatch, resumed):
        claimed, threads, restarted = set(), [], []
        env.sm.processing_paused = True
        env.job.status = JobStatus.PENDING
        monkeypatch.setattr(admission, "_inflight_jobs", claimed)
        monkeypatch.setattr(admission, "claim_admission", MagicMock())

        def finish(*args):
            env.sm.processing_paused = not resumed  # the resume lands while the job is still claimed

        monkeypatch.setattr(admission, "finish_admission", finish)
        monkeypatch.setattr(admission.threading, "Thread", lambda target, **_: threads.append(target) or MagicMock())
        monkeypatch.setattr(preview_runner, "get_job_manager", lambda: env.jm)
        monkeypatch.setattr(lifecycle, "get_job_manager", lambda: env.jm)
        monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: env.sm)
        start = job_runner.start_intro_credits_job_async
        monkeypatch.setattr(
            job_runner, "start_intro_credits_job_async", lambda job_id, _: restarted.append(job_id in claimed)
        )

        start("j1")
        threads[0]()

        assert restarted == ([False] if resumed else [])

    def test_cancel_while_waiting_for_gate(self, env):
        env.gate.acquire.return_value = False
        job_runner.run_intro_credits_job("j1")
        env.jm.cancel_job.assert_called_once_with("j1")
        env.jm.start_job.assert_not_called()
        env.gate.release.assert_not_called()

    @pytest.mark.parametrize("closed_by", ["job-pause", "pause-all", "group-closed"])
    def test_a_slot_granted_to_a_job_that_may_no_longer_start_is_given_back(self, env, monkeypatch, closed_by):
        capacity = {"open": 1}
        monkeypatch.setattr(lifecycle, "runtime_capacity", lambda kind: capacity)

        def set_blocked(blocked):
            if closed_by == "job-pause":
                env.jm.is_pause_requested.return_value = blocked
            elif closed_by == "pause-all":
                env.sm.processing_paused = blocked
            else:
                capacity["open"] = 0 if blocked else 1

        order = []

        def acquire(**kwargs):
            order.append("acquire")
            if order.count("acquire") == 1:
                set_blocked(True)  # lands while the job waits in the gate's queue
            return True

        def wait_for_capacity(*args):
            if "release" in order:
                set_blocked(False)
            return True

        env.gate.acquire.side_effect = acquire
        env.gate.release.side_effect = lambda: order.append("release")
        monkeypatch.setattr(lifecycle, "wait_for_capacity", wait_for_capacity)
        env.jm.start_job.side_effect = lambda job_id: order.append("start")
        env.dispatcher.submit_items.side_effect = lambda **kw: order.append("submit") or env.tracker

        self._run()

        assert order[:4] == ["acquire", "release", "acquire", "start"]
        assert order.count("submit") == 1

    def test_gate_cancel_check_reads_this_jobs_cancel_flag(self, env):
        def acquire(priority, cancel_check, on_wait=None, *, kind, on_resource_wait):
            assert kind == "intro_credits"
            assert callable(on_resource_wait)
            on_wait(3)
            env.jm.is_cancellation_requested.side_effect = lambda jid: jid == "j1"
            return not cancel_check()

        env.gate.acquire.side_effect = acquire
        job_runner.run_intro_credits_job("j1")
        env.jm.update_progress.assert_any_call(
            "j1",
            current_item="Queued: waiting to start (3 of 3 jobs starting up)",
        )
        env.jm.cancel_job.assert_called_once_with("j1")

    @pytest.mark.parametrize(("tracker_cancelled", "cancel_requested"), [(True, True), (True, False), (False, True)])
    def test_cancelled_job_is_not_marked_complete(self, env, tracker_cancelled, cancel_requested):
        def during_wait(timeout=None):
            # (False, True): the user cancelled as the last item finished.
            env.jm.is_cancellation_requested.return_value = cancel_requested
            env.tracker.get_result.return_value = {
                **env.tracker.get_result.return_value,
                "cancelled": tracker_cancelled,
            }
            return True

        env.tracker.wait.side_effect = during_wait
        self._run()
        env.jm.complete_job.assert_not_called()
        env.jm.cancel_job.assert_called_once_with("j1")
        env.jm.set_job_outcome.assert_called_once_with("j1", {"markers_published": 1})
        env.gate.release.assert_called_once_with()

    def test_registry_unavailable_fails_the_job(self, env, monkeypatch):
        monkeypatch.setattr(job_runner, "build_multi_server_registry", lambda: None)
        self._run()
        assert "media servers" in env.jm.complete_job.call_args.kwargs["error"]
        env.dispatcher.submit_items.assert_not_called()
        env.gate.release.assert_called_once_with()

    def test_crash_marks_job_failed_and_releases_gate(self, env):
        with patch.object(job_runner, "build_items", side_effect=RuntimeError("enumeration exploded")):
            job_runner.run_intro_credits_job("j1")
        env.jm.complete_job.assert_called_once_with("j1", error="RuntimeError: enumeration exploded")
        env.gate.release.assert_called_once_with()
        env.jm.clear_pause_flag.assert_called_once_with("j1")
        env.dispatcher.cancel_job.assert_not_called()  # nothing was submitted

    def test_crash_after_submitting_stops_the_jobs_remaining_checks(self, env):
        # Without this the tracker keeps publishing files for a job already marked failed, with no slot held.
        order = []
        env.tracker.wait.side_effect = RuntimeError("wait exploded")
        env.dispatcher.cancel_job.side_effect = lambda jid: order.append(("cancel", jid))
        env.jm.complete_job.side_effect = lambda jid, **kw: order.append(("complete", jid, kw))
        self._run()
        assert order == [("cancel", "j1"), ("complete", "j1", {"error": "RuntimeError: wait exploded"})]
        env.gate.release.assert_called_once_with()

    def test_crash_while_stopping_the_tracker_still_marks_the_job_failed(self, env):
        env.tracker.wait.side_effect = RuntimeError("wait exploded")
        env.dispatcher.cancel_job.side_effect = RuntimeError("dispatcher gone")
        self._run()
        env.jm.complete_job.assert_called_once_with("j1", error="RuntimeError: wait exploded")

    def test_a_crash_whose_text_carries_a_token_leaks_it_neither_to_the_job_nor_to_the_log(self, env):
        from loguru import logger

        url = "http://plex:32400/library/sections/1/all?X-Plex-Token=s3cr3t-t0ken&type=4"
        lines: list[str] = []
        handler = logger.add(lambda m: lines.append(m), level="DEBUG", format="{message}\n{exception}")
        try:
            with patch.object(job_runner, "build_items", side_effect=ConnectionError(f"Max retries exceeded: {url}")):
                job_runner.run_intro_credits_job("j1")
        finally:
            logger.remove(handler)
        error = env.jm.complete_job.call_args.kwargs["error"]
        assert error == (
            "ConnectionError: Max retries exceeded: http://plex:32400/library/sections/1/all?X-Plex-Token=****&type=4"
        )
        logged = "".join(lines)
        assert "s3cr3t" not in logged and "s3cr3t" not in str(env.jm.add_log.call_args_list)
        # The traceback still reaches the app log (redacted), but not the job's own log.
        assert "Traceback" in logged and "X-Plex-Token=****" in logged
        job_log = [c.args[1] for c in env.jm.add_log.call_args_list]
        assert f"ERROR - Intro & Credits job j1 failed: {error}" in job_log
        assert not any("Traceback" in line for line in job_log)
