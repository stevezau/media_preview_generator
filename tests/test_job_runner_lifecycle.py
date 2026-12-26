"""The preview job runner from ``start_job_async`` down to the Config that ``run_processing`` receives.

The autouse shim in ``conftest`` runs a job's thread inline, so a started job has finished when the call returns.
"""

from __future__ import annotations

import json
import os
import shutil
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from media_preview_generator.jobs import preview_retry, preview_run, preview_wait
from media_preview_generator.jobs.run_result import RunResult
from media_preview_generator.jobs.start import start_job_async
from media_preview_generator.web.app import create_app, run_scheduled_job
from media_preview_generator.web.job_gate import reset_job_gate
from media_preview_generator.web.job_models import JobStatus
from media_preview_generator.web.jobs import get_job_manager
from media_preview_generator.web.settings_manager import get_settings_manager

RUN = "media_preview_generator.jobs.orchestrator.run_processing"
_SERVERS = [
    {
        "id": "plex-1",
        "type": "plex",
        "name": "Plex Main",
        "enabled": True,
        "url": "http://plex:32400",
        "auth": {"token": "tok"},
        "libraries": [
            {"id": "1", "name": "Movies", "enabled": True},
            {"id": "2", "name": "TV Shows", "enabled": True},
            {"id": "3", "name": "Anime", "enabled": True},
        ],
    },
    {
        "id": "plex-off",
        "type": "plex",
        "name": "Plex Off",
        "enabled": False,
        "url": "http://plex-off:32400",
        "auth": {"token": "tok"},
        "libraries": [],
    },
    {
        "id": "emby-1",
        "type": "emby",
        "name": "Emby Spare",
        "enabled": True,
        "url": "http://emby:8096",
        "auth": {"method": "api_key", "api_key": "k"},
        "libraries": [{"id": "9", "name": "Movies", "enabled": True}],
        "output": {"adapter": "emby_sidecar"},
    },
]


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setattr("media_preview_generator.jobs.group_runtime.admission_capacity", lambda kind: None)
    reset_job_gate()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    plex_folder = tmp_path / "plex_cfg"
    (plex_folder / "Media" / "localhost").mkdir(parents=True)
    servers = json.loads(json.dumps(_SERVERS))
    for server in servers[:2]:
        server["output"] = {"adapter": "plex_bundle", "plex_config_folder": str(plex_folder)}
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "setup_complete": True,
                "webhook_retry_count": 3,
                "webhook_retry_delay": 30,
                "tmp_folder": str(tmp_path / "tmp"),
                "media_servers": servers,
            }
        )
    )
    (config_dir / "auth.json").write_text(json.dumps({"token": "test-token-12345678"}))
    monkeypatch.setenv("WEB_AUTH_TOKEN", "test-token-12345678")
    monkeypatch.setenv("CONFIG_DIR", str(config_dir))
    flask_app = create_app(config_dir=str(config_dir))
    with flask_app.app_context():
        yield flask_app
    reset_job_gate()


@contextmanager
def _processing(run):
    """Replace ``run_processing`` and shrink the retry backoff to a second."""
    with ExitStack() as stack:
        stack.enter_context(patch(RUN, side_effect=run))
        stack.enter_context(patch("media_preview_generator.processing.retry_queue.BACKOFF_SCHEDULE", [1, 1, 1, 1, 1]))
        stack.enter_context(patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]))
        yield


def _start(overrides: dict | None = None, run=None, **job_fields):
    """Create a preview job, run it, and return it with the Configs ``run_processing`` was given."""
    configs = []

    def capture(config, *args, **kwargs):
        configs.append(config)
        return run(config, *args, **kwargs) if run else RunResult(outcome={"generated": 1})

    job = get_job_manager().create_job(library_name="x", config=dict(overrides or {}), **job_fields)
    with _processing(capture):
        start_job_async(job.id, dict(overrides) if overrides else None)
    return get_job_manager().get_job(job.id), configs


@pytest.fixture()
def warnings():
    lines: list[str] = []
    handler = logger.add(lines.append, level="WARNING", format="{message}")
    yield lines
    logger.remove(handler)


class TestLibraryScope:
    @pytest.mark.parametrize(
        ("overrides", "ids", "by_server"),
        [
            # A schedule with two libraries: the empty list run_scheduled_job adds comes last.
            ({"selected_library_ids": ["1", "3"], "selected_libraries": []}, ["1", "3"], None),
            ({"selected_libraries": [], "selected_library_ids": ["1", "3"]}, ["1", "3"], None),
            ({"selected_libraries": ["2"]}, ["2"], None),
            ({"selected_libraries": []}, None, None),
            (
                {"libraries": [{"server_id": "plex-1", "library_id": "1"}], "selected_libraries": []},
                None,
                {"plex-1": ["1"]},
            ),
        ],
    )
    def test_the_job_is_limited_to_its_picks_whatever_the_key_order(self, app, overrides, ids, by_server):
        _, configs = _start(overrides)

        assert configs[0].plex_library_ids == ids
        assert configs[0].library_ids_by_server == by_server

    def test_a_schedule_of_two_libraries_scans_those_two(self, app):
        configs = []
        with _processing(lambda config, *a, **k: configs.append(config) or {}):
            run_scheduled_job(
                library_id=None,
                library_name="2 Libraries",
                config={"selected_library_ids": ["1", "3"]},
                server_id="plex-1",
            )

        assert [c.plex_library_ids for c in configs] == [["1", "3"]]

    @pytest.mark.parametrize(
        ("pin", "by_server"),
        [(None, {"plex-1": ["1"], "emby-1": ["9"]}), ("plex-1", {"plex-1": ["1"]}), ("emby-1", {"emby-1": ["9"]})],
    )
    def test_a_library_named_by_the_api_is_scanned_on_the_servers_that_have_it(self, app, pin, by_server):
        overrides = {"selected_libraries": ["movies"]} | ({"server_id": pin} if pin else {})

        _, configs = _start(overrides)

        assert configs[0].library_ids_by_server == by_server
        assert configs[0].plex_library_ids is None

    def test_a_saved_id_that_looks_like_a_name_is_still_found(self, app):
        servers = get_settings_manager().get("media_servers")
        servers[0]["libraries"].append({"id": "lib-x", "name": "Docs", "enabled": True})
        get_settings_manager().set("media_servers", servers)

        _, configs = _start({"selected_libraries": ["lib-x"]})

        assert configs[0].library_ids_by_server == {"plex-1": ["lib-x"]}

    def test_a_name_no_server_has_fails_the_job_instead_of_scanning_everything(self, app):
        job, configs = _start({"selected_libraries": ["Movies", "Nope"]})

        assert configs == []
        assert job.status == JobStatus.FAILED
        assert "No library named 'nope'" in job.error

    def test_a_webhook_job_keeps_its_files_when_the_saved_selection_is_a_name(self, app):
        job, configs = _start({"selected_libraries": ["Nope"], "webhook_paths": ["/m/a.mkv"]})

        assert configs[0].webhook_paths == ["/m/a.mkv"]
        assert configs[0].library_ids_by_server is None
        assert job.status == JobStatus.COMPLETED


class TestPinnedServer:
    @pytest.mark.parametrize(
        ("pin", "name", "warns"),
        [
            ("plex-1", "Plex Main", False),
            ("emby-1", "Emby Spare", False),
            ("plex-off", "Plex Off", True),
            ("gone", "Plex Main", True),
        ],
    )
    def test_the_pinned_server_names_the_job_and_a_missing_one_warns(self, app, warnings, pin, name, warns):
        _, configs = _start({"server_id": pin})

        assert configs[0].server_display_name == name
        assert any("isn't set up or is turned off" in line for line in warnings) is warns


class TestStartFailures:
    def test_an_invalid_config_fails_the_job_with_the_reasons(self, app):
        from media_preview_generator.config import ConfigValidationError

        with patch("media_preview_generator.config.load_config", side_effect=ConfigValidationError(["a", "b"])):
            job, configs = _start()

        assert configs == []
        assert job.status == JobStatus.FAILED
        assert job.error == "Configuration validation failed: a; b"

    def test_an_invalid_config_fails_the_job_without_waiting_for_a_worker(self, app):
        from media_preview_generator.config import ConfigValidationError

        no_worker = MagicMock(return_value=False)
        with (
            patch("media_preview_generator.config.load_config", side_effect=ConfigValidationError(["a"])),
            patch("media_preview_generator.jobs.lifecycle.wait_for_capacity", no_worker),
        ):
            job, _ = _start()

        assert job.status == JobStatus.FAILED
        no_worker.assert_not_called()

    def test_a_job_pinned_to_a_healthy_server_runs_when_the_first_plex_entry_is_invalid(self, app):
        servers = get_settings_manager().get("media_servers")
        broken = {**servers[0], "id": "plex-broken", "auth": {}}
        get_settings_manager().set("media_servers", [broken, *servers])

        job, configs = _start({"server_id": "plex-1"}, server_id="plex-1")

        assert job.status == JobStatus.COMPLETED, job.error
        assert len(configs) == 1

    def test_an_unhealthy_temp_folder_fails_the_job_logs_why_and_leaves_no_folder(self, app, tmp_path):
        with patch(
            "media_preview_generator.processing.ffmpeg_output.verify_tmp_folder_health",
            return_value=(False, ["disk full"]),
        ):
            job, configs = _start()

        assert configs == []
        assert job.status == JobStatus.FAILED
        assert job.error.startswith("Working temp folder is not healthy: ")
        log = get_job_manager().get_logs(job.id)
        assert sum("disk full" in line for line in log) == 1, log
        assert os.listdir(tmp_path / "tmp") == []

    def test_a_gpu_detection_error_leaves_no_temp_folder(self, app, tmp_path):
        with patch.object(preview_run, "build_selected_gpus", side_effect=RuntimeError("no gpu")):
            job, _ = _start()

        assert job.status == JobStatus.FAILED
        assert os.listdir(tmp_path / "tmp") == []

    def test_a_finished_job_leaves_no_temp_folder(self, app, tmp_path):
        seen = []

        def run(config, *args, **kwargs):
            seen.append(os.path.isdir(config.working_tmp_folder))
            return RunResult(outcome={"generated": 1})

        _start(run=run)

        assert seen == [True]
        assert os.listdir(tmp_path / "tmp") == []

    def test_a_job_whose_processing_raises_leaves_no_temp_folder(self, app, tmp_path):
        def run(config, *args, **kwargs):
            open(os.path.join(config.working_tmp_folder, "00001.jpg"), "w").close()
            raise ConnectionError("fail")

        job, _ = _start(run=run)

        assert job.status == JobStatus.FAILED
        assert os.listdir(tmp_path / "tmp") == []

    def test_a_temp_folder_that_cant_be_deleted_is_warned_about(self, app, warnings):
        with patch.object(shutil, "rmtree", side_effect=OSError("perm denied")):
            job, _ = _start()

        assert job.status == JobStatus.COMPLETED
        assert any("Could not clean up the working temp folder" in line and "perm denied" in line for line in warnings)

    def test_a_run_that_could_not_go_ahead_fails_with_the_reason_it_gives(self, app):
        reason = "Couldn't process this webhook: its file list was lost. Send the webhook again."
        refused = RunResult(outcome={"generated": 0}, error="webhook_paths_missing", warning=reason)

        job, _ = _start(run=lambda *a, **k: refused)

        assert (job.status, job.error) == (JobStatus.FAILED, reason)

    def test_settings_saved_while_the_job_waits_are_the_ones_it_runs_with(self, app):
        def save_during_the_wait(*args, **kwargs):
            get_settings_manager().set("thumbnail_quality", 9)
            return True

        with patch("media_preview_generator.jobs.lifecycle.wait_for_capacity", side_effect=save_during_the_wait):
            _, configs = _start()

        assert configs[0].thumbnail_quality == 9


class TestRetryChain:
    def _chain(self):
        jm = get_job_manager()
        head = jm.create_job(library_name="Movies", config={})
        jm.upsert_retry_chain_job(
            basename="Movies",
            attempt=1,
            max_attempts=3,
            next_run_at=datetime.now(UTC).isoformat(),
            wait_seconds=0,
            outcome="scheduled",
            originating_job_id=head.id,
        )
        overrides = {"webhook_paths": ["/m/a.mkv"]}
        child_config = {"is_retry": True, "parent_job_id": head.id, "retry_attempt": 1, "max_retries": 3, **overrides}
        # Due already: the countdown is covered by its own test.
        child_config["scheduled_at"] = datetime.now(UTC).isoformat()
        return head, jm.create_job(library_name="Retry: Movies", config=child_config), overrides

    @staticmethod
    def _raise(*args, **kwargs):
        raise RuntimeError("boom")

    @pytest.mark.parametrize("failure", ["raises", "returns_none", "invalid_config"])
    def test_a_retry_that_fails_outright_finishes_the_chain_head(self, app, failure):
        from media_preview_generator.config import ConfigValidationError

        head, child, overrides = self._chain()
        run = {"raises": self._raise, "returns_none": lambda *a, **k: None, "invalid_config": None}[failure]

        with _processing(run or (lambda *a, **k: RunResult())), ExitStack() as stack:
            if failure == "invalid_config":
                stack.enter_context(
                    patch("media_preview_generator.config.load_config", side_effect=ConfigValidationError(["bad"]))
                )
            start_job_async(child.id, overrides)

        jm = get_job_manager()
        assert jm.get_job(child.id).status == JobStatus.FAILED
        assert jm.get_job(head.id).status == JobStatus.FAILED
        assert jm.get_job(head.id).error.startswith("A retry of this job failed: ")

    def test_cancelling_the_retry_cancels_the_chain_head(self, app):
        head, child, overrides = self._chain()

        def cancelled(*args, **kwargs):
            get_job_manager().cancel_job(child.id)
            return RunResult()

        with _processing(cancelled):
            start_job_async(child.id, overrides)

        jm = get_job_manager()
        assert jm.get_job(child.id).status == JobStatus.CANCELLED
        assert jm.get_job(head.id).status == JobStatus.CANCELLED

    @pytest.mark.parametrize("ending", ["fails", "leaves-nothing-to-retry"])
    def test_a_head_with_another_retry_still_waiting_is_left_alone(self, app, ending):
        head, child, overrides = self._chain()
        get_job_manager().create_job(library_name="Retry", config={"is_retry": True, "parent_job_id": head.id})

        with _processing(self._raise if ending == "fails" else lambda *a, **k: RunResult(outcome={"generated": 1})):
            start_job_async(child.id, overrides)

        assert get_job_manager().get_job(child.id).status in (JobStatus.FAILED, JobStatus.COMPLETED)
        assert get_job_manager().get_job(head.id).status not in (JobStatus.FAILED, JobStatus.COMPLETED)

    def test_a_pause_moves_the_saved_due_time_of_a_waiting_retry(self, app, monkeypatch):
        head, child, overrides = self._chain()
        jm = get_job_manager()
        due = datetime.now(UTC) + timedelta(seconds=60)
        jm.merge_job_config(child.id, {"scheduled_at": due.isoformat()})
        settings = get_settings_manager()
        sleeps: list[float] = []
        clock_ahead = [timedelta()]

        def sleep(seconds):
            sleeps.append(seconds)
            # Paused after the first countdown step; an hour passes in the paused poll; cancelled after the resume.
            if len(sleeps) == 1:
                settings.processing_paused = True
            elif len(sleeps) == 2:
                clock_ahead[0] = timedelta(hours=1)
                settings.processing_paused = False
            else:
                jm.request_cancellation(child.id)

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + clock_ahead[0]

        monkeypatch.setattr("time.sleep", sleep)
        monkeypatch.setattr(preview_wait, "datetime", _Clock)

        with _processing(lambda *a, **k: {}):
            start_job_async(child.id, overrides)

        saved = datetime.fromisoformat(jm.get_job(child.id).config["scheduled_at"])
        assert timedelta(hours=1) <= saved - due < timedelta(hours=1, seconds=5)


class TestResumeMissedWhileStarting:
    def test_a_job_resumed_before_its_skipped_thread_ended_still_runs(self, app):
        settings = get_settings_manager()
        settings.processing_paused = True
        jm = get_job_manager()
        real_merge = jm.merge_job_config

        def resume_during_the_early_return(job_id, updates, **kwargs):
            # The resume lands while the job is still in flight, so its own start call would have been skipped.
            settings.processing_paused = False
            return real_merge(job_id, updates, **kwargs)

        with patch.object(jm, "merge_job_config", side_effect=resume_during_the_early_return):
            job, configs = _start()

        assert len(configs) == 1
        assert job.status == JobStatus.COMPLETED

    def test_a_job_that_is_still_paused_stays_pending(self, app):
        get_settings_manager().processing_paused = True

        job, configs = _start()

        assert configs == []
        assert job.status == JobStatus.PENDING


@pytest.mark.parametrize(
    ("job_config", "settings", "expected"),
    [
        ({}, {}, (5, 30)),
        ({"webhook_retry_count": 50, "webhook_retry_delay": 5}, {}, (10, 10)),
        ({"webhook_retry_count": "many", "webhook_retry_delay": "soon"}, {}, (5, 30)),
        ({"webhook_retry_count": None}, {"webhook_retry_count": 50}, (10, 30)),
        ({"webhook_retry_count": 0}, {"webhook_retry_count": 4, "webhook_retry_delay": 60}, (0, 60)),
    ],
)
def test_a_jobs_own_retry_values_have_the_same_limits_as_the_global_ones(job_config, settings, expected):
    assert preview_retry._job_retry_budget(job_config, settings) == expected


def test_a_redo_whose_scan_couldnt_list_a_library_stays_unfinished_after_a_clean_retry(app, monkeypatch):
    from media_preview_generator.results_versions import actions

    marked: list[str] = []
    monkeypatch.setattr(actions.state, "mark_redone", marked.append)
    monkeypatch.setattr(actions.registry, "record_store", MagicMock())
    runs = iter(
        [
            RunResult(
                outcome={"generated": 1},
                warning="Couldn't list Movies",
                webhook_resolution={"unresolved_paths": ["/m/a.mkv"]},
            ),
            RunResult(outcome={"generated": 1}, webhook_resolution={"unresolved_paths": []}),
        ]
    )
    head, configs = _start(
        {actions.REDO_MARKER: "previews", "webhook_paths": ["/m/a.mkv"]}, run=lambda *a, **k: next(runs)
    )

    assert len(configs) == 2
    assert get_job_manager().get_job(head.id).status == JobStatus.COMPLETED
    assert marked == []


class TestParkedRun:
    def test_a_job_parked_for_lack_of_workers_runs_again_from_its_checkpoint(self, app):
        from media_preview_generator.jobs.parking import JobParked

        jm = get_job_manager()
        checkpoint = {"bookkeeping": {"failures": []}}
        passes = []

        def run(config, *args, **kwargs):
            passes.append((kwargs["continuation"], jm.get_job(kwargs["job_id"]).status))
            if kwargs["continuation"] is None:
                kwargs["tracker_wait"](MagicMock(), MagicMock())
            return RunResult(outcome={"generated": 1})

        def park(dispatcher, tracker, manager, job_id, kind, bookkeeping):
            assert (kind, bookkeeping()) == ("previews", {"failures": []})
            manager.park_job(job_id, "checkpoint.json", "No workers are open")
            raise JobParked()

        with (
            patch("media_preview_generator.jobs.parking.park_if_unavailable", side_effect=park),
            patch("media_preview_generator.jobs.checkpoints.read_checkpoint", return_value=checkpoint) as read,
        ):
            job, _ = _start(run=run)

        assert passes == [(None, JobStatus.RUNNING), (checkpoint, JobStatus.RUNNING)]
        read.assert_called_once_with(jm.config_dir, job.id, "checkpoint.json")
        assert job.status == JobStatus.COMPLETED
        assert "resource_wait" not in job.config


class TestAConfigThatBreaksWhileTheJobWaits:
    def test_the_job_fails_without_running(self, app):
        from media_preview_generator.config import ConfigValidationError, load_config

        loads = []

        def break_after_the_first(*args, **kwargs):
            loads.append(1)
            if len(loads) > 1:
                raise ConfigValidationError(["broke meanwhile"])
            return load_config(*args, **kwargs)

        with patch("media_preview_generator.config.load_config", side_effect=break_after_the_first):
            job, configs = _start()

        assert (job.status, configs) == (JobStatus.FAILED, [])
        assert job.error == "Configuration validation failed: broke meanwhile"


class TestAChainRowThatCannotBeSaved:
    """The retry itself still happens; only the head's chip is lost, and the log says which state."""

    def test_the_first_retry_is_still_queued(self, app, warnings):
        def unresolved(config, *args, **kwargs):
            if config.webhook_paths == ["/m/a.mkv"] and len(get_job_manager().get_all_jobs()) == 1:
                return RunResult(webhook_resolution={"unresolved_paths": ["/m/a.mkv"], "total_paths": 1})
            return RunResult(outcome={"generated": 1})

        with patch.object(get_job_manager(), "upsert_retry_chain_job", side_effect=OSError("disk full")):
            job, configs = _start({"webhook_paths": ["/m/a.mkv"]}, run=unresolved)

        assert len(configs) == 2
        logged = "".join(warnings)
        for state in ("scheduled", "running", "completed"):
            assert f"upsert_retry_chain_job({state}) failed for parent {job.id}: OSError: disk full" in logged
