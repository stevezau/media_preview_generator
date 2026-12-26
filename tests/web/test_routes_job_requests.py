"""What a job is created with: path mappings, library pairs, worker counts and reprocessing."""

# ruff: noqa: F811 - imported fixtures

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.job_kinds import JOB_KINDS
from media_preview_generator.jobs import admission
from tests.helpers.routes_app import _api_headers, app, client, make_job  # noqa: F401 - fixtures

SHARED_FLASK_APP = True


MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}


MODULE_APP_SETTINGS = {"setup_complete": True}


MODULE_APP_AUTH_TOKEN = "test-token-12345678"


# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


class TestJobConfigPathMappings:
    """Test start_job_async applies settings path_mappings and config_overrides correctly."""

    @pytest.fixture()
    def job_run(self, tmp_path):
        """Everything around ``run_processing`` stubbed; the job runs inline when it is created.

        ``configs`` collects the Config of each run. A test may set ``on_run`` to act inside the run.
        """
        config = MagicMock()
        config.tmp_folder = str(tmp_path)
        config.working_tmp_folder = str(tmp_path / "work")
        config.plex_url = "http://test"
        config.plex_token = "token"
        config.plex_library_ids = None
        run = SimpleNamespace(configs=[], on_run=None)

        def run_processing(config, *args, **kwargs):
            run.configs.append(config)
            return run.on_run(**kwargs) if run.on_run else {}

        with (
            patch("media_preview_generator.jobs.orchestrator.run_processing", side_effect=run_processing),
            patch("media_preview_generator.config.load_config", return_value=config),
            patch("media_preview_generator.processing.ffmpeg_output.verify_tmp_folder_health", return_value=(True, [])),
            patch("media_preview_generator.utils.setup_working_directory", return_value=str(tmp_path / "work")),
            patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]),
        ):
            yield run

    @pytest.mark.parametrize(("body", "pinned"), [({}, None), ({"server_id": "plex-2"}, "plex-2")])
    def test_start_job_loads_the_config_of_the_server_it_is_pinned_to(self, client, job_run, body, pinned):
        import media_preview_generator.config as config_module
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [{"id": "plex-2", "type": "plex", "name": "P", "enabled": True, "url": "http://x", "auth": {"token": "t"}}],
        )

        resp = client.post("/api/jobs", headers=_api_headers(), json=body)

        assert resp.status_code == 201
        assert len(job_run.configs) == 1
        config_module.load_config.assert_called_with(server_id=pinned)

    @pytest.mark.parametrize(("server_type", "kept"), [("plex", ["1"]), ("emby", None), ("jellyfin", None)])
    def test_a_job_pinned_to_emby_or_jellyfin_keeps_no_plex_library_filter(self, server_type, kept):
        """A job that names no libraries of its own, as an older schedule's doesn't."""
        from media_preview_generator.jobs.preview_config import apply_job_config

        settings = MagicMock()
        settings.get.return_value = [{"id": "s1", "type": server_type, "name": "S", "enabled": True}]
        config = MagicMock(plex_library_ids=["1"])

        apply_job_config(config, MagicMock(), {"server_id": "s1"}, settings)

        assert config.plex_library_ids == kept
        assert config.server_display_name == "S"

    def test_worker_callback_carries_the_cpu_fallback_state_to_the_workers_api(self, client, job_run):
        """Mid-job the Workers panel reads ``job_manager`` rows, not the dispatcher's dicts, so the fallback fields
        must reach them while the title is still set.
        """
        from media_preview_generator.web.jobs import get_job_manager

        other_job = get_job_manager().create_job(kind="loudness")
        get_job_manager().request_pause(other_job.id)
        seen: list[dict] = []

        def report_a_fallback(**kwargs):
            kwargs["worker_callback"](
                [
                    {
                        "worker_id": 1,
                        "worker_type": "GPU",
                        "worker_name": "GPU Worker 1 (Test GPU)",
                        "status": "processing",
                        "job_id": other_job.id,
                        "current_file": "/media/AV1 Clip 3.mkv",
                        "current_title": "AV1 Clip 3 (2019)",
                        "fallback_active": True,
                        "fallback_reason": "GPU processing failed (exit code 255)",
                        "fallback_title": "AV1 Clip 3 (2019)",
                    }
                ]
            )
            seen.extend(w.to_dict() for w in get_job_manager().get_worker_statuses())

        job_run.on_run = report_a_fallback

        resp = client.post("/api/jobs", headers=_api_headers(), json={})

        assert resp.status_code == 201
        assert len(seen) == 1, seen
        assert seen[0]["worker_name"] == "GPU Worker 1 (Test GPU)"
        assert seen[0]["fallback_active"] is True
        assert seen[0]["fallback_reason"] == "GPU processing failed (exit code 255)"
        assert seen[0]["fallback_title"] == "AV1 Clip 3 (2019)"
        assert seen[0]["job_id"] == other_job.id
        assert seen[0]["job_kind"] == "loudness"
        assert seen[0]["current_file"] == "/media/AV1 Clip 3.mkv"
        assert seen[0]["job_paused"] is True
        assert seen[0]["paused"] is False

    def test_start_job_library_ids_override_sets_plex_library_ids(self, client, job_run):
        """library_ids request field should filter by Plex section IDs."""
        resp = client.post("/api/jobs", headers=_api_headers(), json={"library_ids": ["1", "2"]})

        assert resp.status_code == 201
        (config,) = job_run.configs
        assert config.plex_library_ids == ["1", "2"]

    def test_start_job_libraries_override_sets_library_ids_by_server(self, client, job_run):
        """A multi-server job's ``libraries`` pairs reach the Config grouped per server, with no Plex id filter."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {"id": sid, "type": "plex", "name": sid, "enabled": True, "url": "http://x", "auth": {"token": "t"}}
                for sid in ("plex-1", "plex-2")
            ],
        )
        pairs = [
            {"server_id": "plex-1", "library_id": "1"},
            {"server_id": "plex-2", "library_id": "f1"},
            {"server_id": "plex-2", "library_id": "f2"},
        ]

        resp = client.post("/api/jobs", headers=_api_headers(), json={"libraries": pairs})

        assert resp.status_code == 201
        (config,) = job_run.configs
        assert config.library_ids_by_server == {"plex-1": ["1"], "plex-2": ["f1", "f2"]}
        assert config.plex_library_ids is None

    def test_start_job_selected_libraries_ids_map_to_id_scope(self, client, job_run):
        """selected_libraries values that are IDs should populate plex_library_ids."""
        resp = client.post("/api/jobs", headers=_api_headers(), json={"library_names": ["1", "2"]})

        assert resp.status_code == 201
        (config,) = job_run.configs
        assert config.plex_library_ids == ["1", "2"]


class TestReprocessJob:
    """Test /api/jobs/<id>/reprocess endpoint."""

    @pytest.fixture(autouse=True)
    def _no_job_left_in_flight(self):
        """A runner with its thread mocked out never takes its job off the in-flight list."""
        before = set(admission._inflight_jobs)
        yield
        admission._inflight_jobs.intersection_update(before)

    @pytest.mark.parametrize("kind", JOB_KINDS)
    @pytest.mark.parametrize("outcome", ["completed", "exhausted"])
    def test_explicit_head_rerun_dispatches_new_job_while_generic_resume_skips_head(self, client, kind, outcome):
        from media_preview_generator.jobs import start as preview_runner
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        jm = get_job_manager()
        get_settings_manager().processing_paused = False
        head = jm.create_job(kind=kind, config={"file_paths": ["/test/original.mkv"]})
        chain = dict(
            basename="Original",
            attempt=1,
            max_attempts=3,
            next_run_at=None,
            wait_seconds=None,
            originating_job_id=head.id,
        )
        jm.upsert_retry_chain_job(**chain, outcome="scheduled")
        child = jm.create_job(kind=kind, config={"is_retry": True, "parent_job_id": head.id})
        assert jm.request_pause(child.id)
        with (
            patch.object(admission, "threading") as threads,
        ):
            preview_runner.start_pending_jobs()
            threads.Thread.assert_not_called()
            jm.complete_job(child.id)
            jm.upsert_retry_chain_job(**chain, outcome=outcome)
            response = client.post(f"/api/jobs/{head.id}/reprocess", headers=_api_headers())
            assert response.status_code == 201
            new_id = response.get_json()["id"]
            new_job = jm.get_job(new_id)
            assert new_id != head.id
            assert new_job.kind == kind
            assert new_job.config["file_paths"] == ["/test/original.mkv"]
            assert "is_retry_chain" not in new_job.config
            threads.Thread.assert_called_once()
            assert threads.Thread.call_args.kwargs["name"] == f"run_job_{kind}_{new_id}"
            threads.Thread.return_value.start.assert_called_once()

    def test_reprocess_completed_job(self, client):
        """Re-run of a chain that gave up keeps the files and drops every key of the retry chain."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        # POST /api/jobs saves only its allow-listed keys, so a retry child is made the way the retry path makes one.
        job_id = jm.create_job(
            library_name="Movies",
            config={
                "is_retry": True,
                "retry_attempt": 2,
                "max_retries": 3,
                "parent_job_id": "phantom-parent",
                "webhook_paths": ["/data/movie.mkv"],
            },
        ).id
        # The one writer of the chain keys, so the job carries the set a real exhausted chain does.
        jm.upsert_retry_chain_job(
            basename="movie.mkv",
            attempt=3,
            max_attempts=3,
            next_run_at=None,
            wait_seconds=None,
            outcome="exhausted",
            originating_job_id=job_id,
            reason="Retry chain exhausted after 3 attempts",
        )

        with patch("media_preview_generator.web.routes.api_jobs.start_job_async"):
            resp = client.post(f"/api/jobs/{job_id}/reprocess", headers=_api_headers())

        assert resp.status_code == 201
        body = resp.get_json()
        assert body["id"] != job_id
        assert body["library_name"] == "Movies", body
        assert jm.get_job(body["id"]).config == {"webhook_paths": ["/data/movie.mkv"]}

    def test_reprocess_of_a_retry_child_takes_every_file_of_its_parent(self, client):
        """A retry child holds only the files still unresolved; its Re-run is of the whole original job."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        parent = jm.create_job(
            library_name="Season 1",
            config={
                "webhook_paths": ["/data/e01.mkv", "/data/e02.mkv"],
                "path_count": 2,
            },
        )
        child = jm.create_job(
            library_name="Retry: e02.mkv",
            config={"is_retry": True, "parent_job_id": parent.id, "webhook_paths": ["/data/e02.mkv"]},
        )
        jm.complete_job(child.id)

        with patch("media_preview_generator.web.routes.api_jobs.start_job_async"):
            resp = client.post(f"/api/jobs/{child.id}/reprocess", headers=_api_headers())

        assert resp.status_code == 201
        assert resp.get_json()["library_name"] == "Season 1"
        assert jm.get_job(resp.get_json()["id"]).config == {
            "webhook_paths": ["/data/e01.mkv", "/data/e02.mkv"],
            "path_count": 2,
        }

    def test_reprocess_while_paused_resumes_and_drains_pending(self, client, make_job):
        """Reprocess clears the global pause (user's intent to run). Since pause
        now survives restarts, clearing it must drain the whole PENDING backlog
        (boot-revived jobs), not only the reprocessed one — so reprocess routes
        through the shared resume helper, not a bare single-job start."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        job_id = make_job(library_name="Movies").id
        jm = get_job_manager()
        jm.complete_job(job_id)

        sm = get_settings_manager()
        sm.processing_paused = True
        with patch("media_preview_generator.jobs.start.start_pending_jobs") as mock_drain:
            resp = client.post(f"/api/jobs/{job_id}/reprocess", headers=_api_headers())
        assert resp.status_code == 201
        assert sm.processing_paused is False, "reprocess clears the global pause"
        mock_drain.assert_called_once_with()

    def test_reprocess_of_chain_head_completes_normally(self, client, make_job):
        """A Re-run of a retry-chain head must be able to complete: with ``is_retry_chain`` copied onto it,
        ``complete_job`` would leave it running for good (issue #242).
        """
        from media_preview_generator.web.job_models import JobStatus
        from media_preview_generator.web.jobs import get_job_manager

        old_id = make_job(library_name="The Neighborhood").id

        jm = get_job_manager()
        # Land the old job in the post-chain-exhaustion state through
        # the production API path (the only writer of ``is_retry_chain``).
        jm.upsert_retry_chain_job(
            basename="The Neighborhood",
            attempt=3,
            max_attempts=3,
            next_run_at=None,
            wait_seconds=None,
            outcome="exhausted",
            originating_job_id=old_id,
            reason="Retry chain exhausted after 3 attempts",
        )

        with patch("media_preview_generator.web.routes.api_jobs.start_job_async"):
            resp = client.post(f"/api/jobs/{old_id}/reprocess", headers=_api_headers())
        assert resp.status_code == 201
        new_id = resp.get_json()["id"]

        # The new run's lifecycle: start, find every output fresh, complete.
        jm.start_job(new_id)
        jm.complete_job(new_id)

        new_job = jm.get_job(new_id)
        assert new_job is not None
        assert new_job.status == JobStatus.COMPLETED, (
            f"reprocess of a chain head must reach COMPLETED, got {new_job.status} "
            f"(inherited is_retry_chain → stuck-RUNNING bug, issue #242)"
        )

    @pytest.mark.parametrize(
        "parent_config",
        [
            None,
            {"selected_libraries": ["1"], "server_id": "plex-1"},
            {"webhook_paths": ["/m/a.mkv"], "file_paths": ["/m/a.mkv"], "server_id": "emby-1"},
        ],
        ids=["parent-gone", "parent-of-a-library", "pinned-parent-with-files"],
    )
    @pytest.mark.parametrize("kind", JOB_KINDS)
    def test_reprocess_of_a_retry_saved_without_its_files_is_refused(self, client, kind, parent_config):
        """Nothing says what it was limited to: it would run every library, or its parent's files on every server."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        parent = jm.create_job(library_name="Movies", kind=kind, config=parent_config) if parent_config else None
        parent_id = parent.id if parent else "deleted"
        child = jm.create_job(kind=kind, config={"is_retry": True, "parent_job_id": parent_id})
        jm.complete_job(child.id)
        before = {job.id for job in jm.get_all_jobs()}

        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as start:
            resp = client.post(f"/api/jobs/{child.id}/reprocess", headers=_api_headers())

        assert resp.status_code == 409
        assert "without its files" in resp.get_json()["error"]
        assert {job.id for job in jm.get_all_jobs()} == before
        start.assert_not_called()

    def test_reprocess_of_a_retry_whose_long_file_list_is_stored_apart_is_accepted(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        config = {"is_retry": True, "parent_job_id": "deleted", "file_paths": [], "file_paths_ref": "a.json"}
        child = jm.create_job(kind="loudness", config=config)
        jm.complete_job(child.id)

        with patch("media_preview_generator.web.routes.api_jobs.start_job_async"):
            resp = client.post(f"/api/jobs/{child.id}/reprocess", headers=_api_headers())

        assert resp.status_code == 201
        assert jm.get_job(resp.get_json()["id"]).config["file_paths_ref"] == "a.json"

    @pytest.mark.parametrize("kind", JOB_KINDS)
    def test_reprocess_keeps_the_job_kind(self, client, kind):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        job = jm.create_job(library_name="Movies", kind=kind)
        jm.complete_job(job.id)
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as start:
            resp = client.post(f"/api/jobs/{job.id}/reprocess", headers=_api_headers())
        assert resp.status_code == 201
        new_id = resp.get_json()["id"]
        assert new_id != job.id
        assert resp.get_json()["kind"] == kind
        assert jm.get_job(new_id).kind == kind
        assert start.call_args.args[0] == new_id

    @pytest.mark.parametrize(
        "kept",
        [{"source": "sonarr", "follows_job_id": "prev-1"}, {"source": "season"}],
        ids=["webhook-follow-up", "season-job"],
    )
    def test_reprocess_of_a_sealed_intro_credits_follow_up_drops_the_seal(self, client, kept):
        from media_preview_generator.jobs.lifecycle import FILES_SEALED
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        config = {"file_paths": ["/data/tv/S01E01.mkv"], **kept, FILES_SEALED: True}
        job = jm.create_job(library_name="Intro & Credits · S01E01", kind="intro_credits", config=config)
        jm.complete_job(job.id)
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async"):
            resp = client.post(f"/api/jobs/{job.id}/reprocess", headers=_api_headers())
        assert resp.status_code == 201
        new_config = jm.get_job(resp.get_json()["id"]).config
        assert FILES_SEALED not in new_config
        assert new_config == {"file_paths": ["/data/tv/S01E01.mkv"], **kept}

    def test_reprocess_nonexistent_job(self, client):
        resp = client.post("/api/jobs/nonexistent/reprocess", headers=_api_headers())
        assert resp.status_code == 404

    def test_reprocess_running_job_rejected(self, client, make_job):
        job_id = make_job(started=True).id

        resp = client.post(f"/api/jobs/{job_id}/reprocess", headers=_api_headers())
        assert resp.status_code == 409
        # Pin error reason — bare 409 collides with any other 409 path.
        assert "running or pending" in resp.get_json()["error"]


class TestWorkerScalingValidation:
    """Test worker scaling edge cases and validation."""

    def test_add_workers_zero_count_rejected(self, client, make_job):
        job_id = make_job(started=True).id

        resp = client.post(
            f"/api/jobs/{job_id}/workers/add",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 0},
        )
        assert resp.status_code == 400
        # Pin reason — bare 400 collides with the worker_type / shape paths.
        assert "count must be greater than 0" in resp.get_json()["error"]

    def test_add_workers_invalid_type_rejected(self, client, make_job):
        job_id = make_job(started=True).id

        resp = client.post(
            f"/api/jobs/{job_id}/workers/add",
            headers=_api_headers(),
            json={"worker_type": "INVALID", "count": 1},
        )
        assert resp.status_code == 400
        assert "Invalid worker_type" in resp.get_json()["error"]

    def test_add_workers_no_pool_updates_saved_group(self, client, make_job):
        job_id = make_job(started=True).id

        resp = client.post(
            f"/api/jobs/{job_id}/workers/add",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 1},
        )
        assert resp.status_code == 200
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = get_settings_manager().worker_groups[0]
        assert group["enabled"] is True
        assert group["members"][0]["count"] == 2

    def test_remove_workers_zero_count_rejected(self, client, make_job):
        job_id = make_job(started=True).id

        resp = client.post(
            f"/api/jobs/{job_id}/workers/remove",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 0},
        )
        assert resp.status_code == 400
        assert "count must be greater than 0" in resp.get_json()["error"]

    def test_global_add_workers_invalid_type(self, client):
        resp = client.post(
            "/api/workers/add",
            headers=_api_headers(),
            json={"worker_type": "BADTYPE", "count": 1},
        )
        assert resp.status_code == 400
        assert "Invalid worker_type" in resp.get_json()["error"]

    def test_global_remove_workers_zero_count(self, client):
        resp = client.post(
            "/api/workers/remove",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 0},
        )
        assert resp.status_code == 400
        assert "count must be greater than 0" in resp.get_json()["error"]

    def test_add_workers_non_numeric_count_returns_400(self, client, make_job):
        """A count that isn't a number is a 400, not a 500."""
        job_id = make_job(started=True).id

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.set_active_worker_pool(job_id, MagicMock())

        resp = client.post(
            f"/api/jobs/{job_id}/workers/add",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": "abc"},
        )
        assert resp.status_code == 400, resp.get_data(as_text=True)
        assert "integer" in resp.get_json()["error"].lower()


class TestCreateJobLibraryPairs:
    """Library "1" on server A must not select library "1" on server B."""

    def _two_plex_servers(self):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {"id": sid, "type": "plex", "name": sid, "enabled": True, "url": "http://x", "auth": {"token": "t"}}
                for sid in ("plex-a", "plex-b")
            ],
        )

    def test_pairs_on_two_servers_create_one_unpinned_job_carrying_the_pairs(self, client):
        self._two_plex_servers()
        started = []
        with patch(
            "media_preview_generator.web.routes.api_jobs.start_job_async",
            side_effect=lambda job_id, overrides: started.append(overrides),
        ):
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={
                    "libraries": [
                        {"server_id": "plex-a", "library_id": "1"},
                        {"server_id": "plex-b", "library_id": "1"},
                        {"server_id": "plex-b", "library_id": "2"},
                        {"server_id": "plex-b", "library_id": "2"},
                    ]
                },
            )
        assert resp.status_code == 201
        assert "jobs" not in resp.get_json()
        assert len(started) == 1
        assert started[0]["libraries"] == [
            {"server_id": "plex-a", "library_id": "1"},
            {"server_id": "plex-b", "library_id": "1"},
            {"server_id": "plex-b", "library_id": "2"},
        ]
        assert "server_id" not in started[0]
        assert "selected_library_ids" not in started[0]
        job = resp.get_json()
        assert not job["server_id"]
        assert job["config"]["libraries"] == started[0]["libraries"]

    def test_pairs_on_one_server_stay_pinned(self, client):
        self._two_plex_servers()
        started = []
        with patch(
            "media_preview_generator.web.routes.api_jobs.start_job_async",
            side_effect=lambda job_id, overrides: started.append(overrides),
        ):
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={
                    "libraries": [
                        {"server_id": "plex-b", "library_id": "1"},
                        {"server_id": "plex-b", "library_id": "2"},
                    ]
                },
            )
        assert resp.status_code == 201
        assert len(started) == 1
        assert started[0]["server_id"] == "plex-b"
        assert started[0]["selected_library_ids"] == ["1", "2"]
        assert "libraries" not in started[0]

    @pytest.mark.parametrize("libraries", ["1", [{"server_id": "a"}], ["1"]])
    def test_malformed_pairs_are_a_400(self, client, libraries):
        resp = client.post("/api/jobs", headers=_api_headers(), json={"libraries": libraries})
        assert resp.status_code == 400

    def test_flat_library_ids_still_work(self, client):
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as start:
            resp = client.post("/api/jobs", headers=_api_headers(), json={"library_ids": ["3"]})
        assert resp.status_code == 201
        assert start.call_args[0][1]["selected_library_ids"] == ["3"]

    def test_unknown_server_in_pairs_is_a_400(self, client):
        resp = client.post(
            "/api/jobs", headers=_api_headers(), json={"libraries": [{"server_id": "nope", "library_id": "1"}]}
        )
        assert resp.status_code == 400
