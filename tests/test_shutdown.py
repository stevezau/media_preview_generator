"""A stop kills FFmpeg along with the app: previews interrupted by it stay RUNNING for startup revival."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator import shutdown
from media_preview_generator.jobs.worker import Worker
from media_preview_generator.processing import set_file_result_callback
from media_preview_generator.processing.generator import ProcessingResult, _notify_file_result, record_failure
from media_preview_generator.web.app import create_app
from media_preview_generator.web.jobs import JobManager, JobStatus
from media_preview_generator.web.settings_manager import reset_settings_manager
from tests.conftest import _ms, _pi

JOB_ID = "job-1"


@pytest.fixture
def file_results():
    """Collects the rows job ``JOB_ID``'s file-result callback is given."""
    rows = []
    set_file_result_callback(lambda path, outcome, reason, worker, servers: rows.append((path, outcome)), job_id=JOB_ID)
    yield rows
    set_file_result_callback(None, job_id=JOB_ID)


def _run_preview_worker(process_side_effect) -> Worker:
    worker = Worker(0, "CPU")
    with patch(
        "media_preview_generator.processing.multi_server.process_canonical_path", side_effect=process_side_effect
    ):
        worker.assign_task(_pi("/m/a.mkv", title="A", media_type="movie"), MagicMock(), MagicMock(), job_id=JOB_ID)
        worker.current_thread.join(timeout=5)
    return worker


class TestPreviewFileKilledByTheStop:
    def test_failed_file_is_not_recorded_while_shutting_down(self, file_results):
        def ffmpeg_killed(*args, **kwargs):
            shutdown.request_shutdown()
            return _ms("failed")

        _run_preview_worker(ffmpeg_killed)

        assert file_results == []

    def test_failed_file_is_recorded_when_not_shutting_down(self, file_results):
        _run_preview_worker(lambda *args, **kwargs: _ms("failed"))

        assert [outcome for _path, outcome in file_results] == ["failed"]

    def test_other_outcomes_are_still_recorded_while_shutting_down(self, file_results):
        shutdown.request_shutdown()

        _run_preview_worker(lambda *args, **kwargs: _ms("generated"))

        assert [outcome for _path, outcome in file_results] == ["generated"]


class TestCompletionWhileShuttingDown:
    @pytest.mark.parametrize("kwargs", [{"error": "1 file(s) failed"}, {"warning": "1 file(s) failed"}])
    def test_failed_or_warned_job_stays_running_and_is_revived(self, tmp_path, kwargs):
        jm = JobManager(config_dir=str(tmp_path))
        job = jm.create_job(library_name="Movies", config={})
        jm.start_job(job.id)
        shutdown.request_shutdown()

        jm.complete_job(job.id, **kwargs)

        assert (job.status, job.completed_at, job.error) == (JobStatus.RUNNING, None, None)
        jm.close()
        shutdown._shutting_down = False
        restored = JobManager(config_dir=str(tmp_path))
        try:
            assert [entry.id for entry in restored.requeue_interrupted_jobs()] == [job.id]
        finally:
            restored.close()

    def test_job_that_finished_cleanly_is_completed_while_shutting_down(self, tmp_path):
        jm = JobManager(config_dir=str(tmp_path))
        job = jm.create_job(library_name="Movies", config={})
        jm.start_job(job.id)
        shutdown.request_shutdown()

        jm.complete_job(job.id)

        assert job.status is JobStatus.COMPLETED
        jm.close()

    def test_failed_job_is_failed_when_not_shutting_down(self, tmp_path):
        jm = JobManager(config_dir=str(tmp_path))
        job = jm.create_job(library_name="Movies", config={})
        jm.start_job(job.id)

        jm.complete_job(job.id, error="1 file(s) failed")

        assert (job.status, job.error) == (JobStatus.FAILED, "1 file(s) failed")
        jm.close()


@pytest.fixture
def app(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    plex_cfg = tmp_path / "plex_cfg"
    (plex_cfg / "Media" / "localhost").mkdir(parents=True)
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "setup_complete": True,
                "media_servers": [
                    {
                        "id": "plex-1",
                        "type": "plex",
                        "name": "Plex Main",
                        "enabled": True,
                        "url": "http://plex:32400",
                        "auth": {"token": "tok"},
                        "libraries": [{"id": "1", "name": "Movies", "enabled": True}],
                        "output": {"adapter": "plex_bundle", "plex_config_folder": str(plex_cfg)},
                    }
                ],
            }
        )
    )
    monkeypatch.setenv("CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("WEB_AUTH_TOKEN", "test-token-12345678")
    reset_settings_manager()
    import media_preview_generator.web.jobs as jobs_mod

    with jobs_mod._job_lock:
        jobs_mod._job_manager = None
    yield create_app(config_dir=str(config_dir))
    reset_settings_manager()
    with jobs_mod._job_lock:
        if jobs_mod._job_manager is not None:
            jobs_mod._job_manager.close()
        jobs_mod._job_manager = None


class TestPreviewJobRunnerWhileShuttingDown:
    @pytest.mark.real_job_async
    def test_job_whose_files_were_killed_by_the_stop_stays_running_and_is_revived(self, app):
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.routes import job_runner
        from media_preview_generator.web.routes.job_runner import _start_job_async

        ran = []

        def stopped_mid_file(config, selected_gpus, **kwargs):
            shutdown.request_shutdown()  # the stop signal reaches the app; the file's FFmpeg exits with it
            record_failure("/m/a.mkv", 255, "ffmpeg exited 255: received signal 15", "CPU")
            _notify_file_result("/m/a.mkv", ProcessingResult.FAILED, "ffmpeg exited 255", "CPU")
            ran.append(True)
            return {"outcome": {"failed": 1}}

        with (
            app.app_context(),
            patch("media_preview_generator.jobs.orchestrator.run_processing", side_effect=stopped_mid_file),
        ):
            jm = get_job_manager()
            job = jm.create_job(library_name="Movies", config={"webhook_retry_count": 2})
            _start_job_async(job.id, None)
            # Taking the id out of the in-flight set is the runner's last step, after it has handled the result.
            deadline = time.monotonic() + 10
            while job.id in job_runner._inflight_jobs and time.monotonic() < deadline:
                time.sleep(0.02)
            assert job.id not in job_runner._inflight_jobs, "the runner did not finish"

            assert ran
            assert jm.get_file_results(job.id) == []
            assert (job.status, job.completed_at, job.error) == (JobStatus.RUNNING, None, None)
            assert [other.id for other in jm.get_all_jobs()] == [job.id]  # no retry job spawned
            jm.close()
            shutdown._shutting_down = False
            restored = JobManager(config_dir=jm.config_dir)
            try:
                assert [revived.id for revived in restored.requeue_interrupted_jobs()] == [job.id]
            finally:
                restored.close()


class TestShutdownHooks:
    @pytest.fixture(autouse=True)
    def _own_stop_steps(self, monkeypatch):
        """Each test gets its own stop steps and waker: a SIGTERM raised here never runs the steps other tests' apps
        registered in this process."""
        monkeypatch.setattr(shutdown, "_callbacks", [])
        monkeypatch.setattr(shutdown, "_callbacks_ran", False)
        monkeypatch.setattr(shutdown, "_wake_fd", None)
        monkeypatch.setattr(shutdown, "_exit_hook_registered", True)
        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
        before = set(threading.enumerate())
        yield
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        if shutdown._wake_fd is not None:
            os.close(shutdown._wake_fd)  # its thread reads the end of the pipe and stops
        for thread in set(threading.enumerate()) - before:
            if thread.name == "shutdown-hooks":
                thread.join(5)

    def test_sigterm_sets_the_flag_then_runs_the_previous_handler(self):
        calls = []
        signal.signal(signal.SIGTERM, lambda signum, frame: calls.append(signum))
        with patch("media_preview_generator.shutdown.atexit.register"):
            shutdown.install_shutdown_hooks()
        assert not shutdown.is_shutting_down()

        signal.raise_signal(signal.SIGTERM)

        assert shutdown.is_shutting_down()
        assert calls == [signal.SIGTERM]

    def test_sigterm_keeps_restarting_interrupted_syscalls(self):
        with (
            patch("media_preview_generator.shutdown.atexit.register"),
            patch.object(shutdown.signal, "siginterrupt") as siginterrupt,
        ):
            shutdown.install_shutdown_hooks()
        siginterrupt.assert_any_call(signal.SIGTERM, False)

    def test_sigterm_with_the_default_action_still_ends_the_process(self):
        code = (
            "import signal, sys\n"
            "from media_preview_generator import shutdown\n"
            "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
            "shutdown.install_shutdown_hooks()\n"
            "signal.raise_signal(signal.SIGTERM)\n"
            "sys.exit(0)\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=30)

        assert result.returncode == -signal.SIGTERM

    def test_sigterm_runs_the_stop_steps_at_once_in_order_on_their_own_thread_and_only_once(self):
        ran: list[tuple[str, bool]] = []
        done = threading.Event()
        signal.signal(signal.SIGTERM, lambda signum, frame: None)  # gunicorn's: its worker only stops taking requests
        with patch("media_preview_generator.shutdown.atexit.register"):
            shutdown.install_shutdown_hooks()
        shutdown.on_shutdown(lambda: ran.append(("scheduler", threading.current_thread() is threading.main_thread())))
        shutdown.on_shutdown(lambda: 1 / 0)  # a step that fails stops none of the next
        shutdown.on_shutdown(lambda: ran.append(("node tasks", threading.current_thread() is threading.main_thread())))
        shutdown.on_shutdown(done.set)

        signal.raise_signal(signal.SIGTERM)

        assert done.wait(5)
        shutdown.run_shutdown_callbacks()  # the exit hook, once the process exits
        assert ran == [("scheduler", False), ("node tasks", False)]

    def test_the_stop_steps_run_once_when_the_process_exits_without_a_signal(self, tmp_path):
        marker = tmp_path / "stopped"
        code = (
            "from media_preview_generator import shutdown\n"
            "shutdown.install_shutdown_hooks()\n"
            f"shutdown.on_shutdown(lambda: open({str(marker)!r}, 'a').write('ran\\n'))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, timeout=30, cwd=Path(__file__).resolve().parents[1]
        )

        assert result.returncode == 0, result.stderr
        assert marker.read_text() == "ran\n"

    def test_off_the_main_thread_only_the_exit_hook_is_registered(self):
        handlers = [signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)]
        with patch("media_preview_generator.shutdown.atexit.register") as register:
            thread = threading.Thread(target=shutdown.install_shutdown_hooks)
            thread.start()
            thread.join(5)

        register.assert_called_once_with(shutdown.request_shutdown)
        assert [signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)] == handlers
        assert shutdown._wake_fd is None

    def test_the_stop_steps_run_while_the_process_waits_to_exit(self, tmp_path):
        """gunicorn's worker waits for a browser tab's websocket before it exits, and s6 kills it a few seconds after
        its SIGTERM: exit hooks never run, so the steps run from the signal."""
        marker = tmp_path / "stopped"
        code = (
            "import signal, time\n"
            "from media_preview_generator import shutdown\n"
            "signal.signal(signal.SIGTERM, lambda signum, frame: None)\n"
            "shutdown.install_shutdown_hooks()\n"
            f"shutdown.on_shutdown(lambda: open({str(marker)!r}, 'w').close())\n"
            "print('ready', flush=True)\n"
            "while True:\n"
            "    time.sleep(0.05)\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, cwd=Path(__file__).resolve().parents[1]
        )
        try:
            assert child.stdout.readline() == "ready\n"
            child.send_signal(signal.SIGTERM)
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert marker.exists()
            assert child.poll() is None  # still waiting to exit, as gunicorn's worker does
        finally:
            child.kill()
            child.wait(10)

    def test_an_app_made_again_in_one_process_replaces_the_stop_steps_of_the_one_before(
        self, tmp_path, mock_auth_config
    ):
        """Every app the tests make registered its scheduler's and nodes' stop steps again: a stop ran each app's
        steps, so a SIGTERM stopped every scheduler the process had ever made, and none of them was ever freed."""
        create_app(config_dir=str(tmp_path))
        first = list(shutdown._callbacks)
        create_app(config_dir=str(tmp_path))

        assert first and len(shutdown._callbacks) == len(first)

    def test_a_step_registered_again_under_its_name_takes_the_old_ones_place(self):
        ran: list[str] = []
        shutdown.on_shutdown(lambda: ran.append("old scheduler"), name="scheduler")
        shutdown.on_shutdown(lambda: ran.append("unnamed"))
        shutdown.on_shutdown(lambda: ran.append("another unnamed"))
        shutdown.on_shutdown(lambda: ran.append("new scheduler"), name="scheduler")

        shutdown.run_shutdown_callbacks()

        assert ran == ["new scheduler", "unnamed", "another unnamed"]
