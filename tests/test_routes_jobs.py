"""The jobs API: listing, creating, controlling and triggering jobs."""

# ruff: noqa: F811 - imported fixtures

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.job_kinds import JOB_KINDS
from tests.helpers import worker_groups as shapes
from tests.helpers.pools import counted_pool
from tests.helpers.routes_app import _api_headers, app, client, make_job  # noqa: F401 - fixtures

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _save_test_worker_group(resource="cpu", count=1):
    """Save one unambiguous group using the same validated policy as the UI."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    job_types = ["previews", "intro_credits"] if resource == "gpu" else ["previews", "intro_credits", "loudness"]
    device = "cuda:0" if resource == "gpu" else None
    group = shapes.group("test-group", shapes.member("m1", resource, device, count, job_types), name="Test workers")
    get_settings_manager().update_worker_groups([group])
    return group


SHARED_FLASK_APP = True


MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}


MODULE_APP_SETTINGS = {"setup_complete": True}


MODULE_APP_AUTH_TOKEN = "test-token-12345678"


# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


# ---------------------------------------------------------------------------
# Jobs API
# ---------------------------------------------------------------------------


class TestJobsAPI:
    """Test /api/jobs/* endpoints."""

    def test_get_jobs_requires_auth(self, client):
        resp = client.get("/api/jobs")
        assert resp.status_code == 401

    def test_get_jobs_empty(self, client):
        resp = client.get("/api/jobs", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["jobs"] == []
        assert data["total"] == 0
        assert data["page"] == 1
        assert data["per_page"] == 50
        assert data["pages"] == 1

    def test_create_job(self, client):
        """Test creating a job (mocking start_job_async to avoid real processing)."""
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async"):
            resp = client.post("/api/jobs", headers=_api_headers(), json={"library_name": "Movies"})
        assert resp.status_code == 201
        data = resp.get_json()
        assert data["status"] == "pending"
        # A non-empty string: None or "" would leave the job unaddressable.
        assert isinstance(data["id"], str) and data["id"], data
        assert data["library_name"] == "Movies"

    def test_create_job_library_ids_propagate_to_overrides(self, client):
        """library_ids array → selected_library_ids in overrides
        (replaces the legacy comma-joined library_id hack)."""
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as mock_start:
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={
                    "library_ids": ["1", "5", "9"],
                    "library_name": "3 Libraries",
                    "config": {},
                },
            )
        assert resp.status_code == 201
        # Job stored library_id=None for multi-library jobs (display field).
        assert resp.get_json()["library_id"] is None
        # Dispatcher gets the full ID list via selected_library_ids.
        overrides = mock_start.call_args[0][1]
        assert overrides["selected_library_ids"] == ["1", "5", "9"]

    def test_create_job_single_library_id_keeps_back_compat(self, client):
        """Single library_ids element keeps Job.library_id populated for the
        existing Jobs UI rendering."""
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async"):
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={"library_ids": ["42"], "library_name": "Movies"},
            )
        assert resp.status_code == 201
        assert resp.get_json()["library_id"] == "42"

    def test_create_job_infers_server_from_single_library_id(self, client):
        """When caller picks one library but no server, infer from library."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update(
            {
                "media_servers": [
                    {
                        "id": "plex-default",
                        "name": "My Plex",
                        "type": "plex",
                        "enabled": True,
                        "libraries": [{"id": "42", "name": "Movies", "enabled": True}],
                    }
                ]
            }
        )
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as mock_start:
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={"library_ids": ["42"], "library_name": "Movies"},
            )
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["server_id"] == "plex-default"
        assert body["server_name"] == "My Plex"
        assert body["server_type"] == "plex"
        # Inferred server_id also propagates into the dispatcher overrides
        # so the dispatcher pins to that server (no fan-out leak).
        overrides = mock_start.call_args[0][1]
        assert overrides.get("server_id") == "plex-default"

    def test_create_job_infers_server_when_all_libraries_from_same_server(self, client):
        """Several libraries that all belong to one server pin the job to it.

        Unpinned, a scan of three Plex libraries would also publish to Emby and Jellyfin.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update(
            {
                "media_servers": [
                    {
                        "id": "plex-default",
                        "name": "My Plex",
                        "type": "plex",
                        "enabled": True,
                        "libraries": [
                            {"id": "1", "name": "Movies", "enabled": True},
                            {"id": "2", "name": "TV", "enabled": True},
                            {"id": "12", "name": "Sports", "enabled": True},
                        ],
                    },
                    # Second server with DIFFERENT library IDs so a bug
                    # that accidentally picks "first server in list"
                    # would still pass the single-server test. This
                    # server MUST NOT be picked for the Plex-only selection.
                    {
                        "id": "emby-other",
                        "name": "Emby Other",
                        "type": "emby",
                        "enabled": True,
                        "libraries": [{"id": "e1", "name": "Movies", "enabled": True}],
                    },
                ]
            }
        )
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as mock_start:
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={"library_ids": ["1", "2", "12"], "library_name": "3 Libraries"},
            )
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["server_id"] == "plex-default", (
            f"All 3 library_ids belong to plex-default; Job.server_id must be pinned to it. "
            f"Got server_id={body['server_id']!r}."
        )
        assert body["server_type"] == "plex"
        overrides = mock_start.call_args[0][1]
        assert overrides.get("server_id") == "plex-default", (
            f"Inferred server_id must propagate into dispatcher overrides so "
            f"the publish fan-out is scoped to plex-default only — without this, "
            f"Emby and Jellyfin still receive bundles for every path they own "
            f"(the symptom users saw). "
            f"Got overrides={overrides!r}."
        )

    def test_create_job_stays_unpinned_when_libraries_span_servers(self, client):
        """Mixed-server selection legitimately needs peer-equal fan-out."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update(
            {
                "media_servers": [
                    {
                        "id": "plex-default",
                        "name": "My Plex",
                        "type": "plex",
                        "enabled": True,
                        "libraries": [{"id": "1", "name": "Movies", "enabled": True}],
                    },
                    {
                        "id": "emby-other",
                        "name": "My Emby",
                        "type": "emby",
                        "enabled": True,
                        "libraries": [{"id": "e1", "name": "TV", "enabled": True}],
                    },
                ]
            }
        )
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async"):
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={"library_ids": ["1", "e1"], "library_name": "Cross-server"},
            )
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["server_id"] is None, (
            f"Libraries spanning multiple servers must stay unpinned so the "
            f"dispatcher can legitimately fan across both. Got server_id={body['server_id']!r}."
        )
        assert body["server_type"] is None
        assert body["server_name"] is None

    def test_create_job_explicit_server_id_overrides_inference(self, client):
        """When the caller passes server_id explicitly, never re-infer it."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update(
            {
                "media_servers": [
                    {
                        "id": "plex-A",
                        "name": "Plex A",
                        "type": "plex",
                        "enabled": True,
                        "libraries": [{"id": "100", "name": "Movies", "enabled": True}],
                    },
                    {
                        "id": "plex-B",
                        "name": "Plex B",
                        "type": "plex",
                        "enabled": True,
                        "libraries": [{"id": "200", "name": "Movies", "enabled": True}],
                    },
                ]
            }
        )
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as mock_start:
            # Library 100 belongs to Plex-A but caller pinned to Plex-B
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={
                    "library_ids": ["100"],
                    "library_name": "Movies",
                    "server_id": "plex-B",
                },
            )
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["server_id"] == "plex-B", "Explicit server_id from caller must win over the library inference."
        # The stored server_id and the override the dispatcher pins the run with are set separately.
        overrides = mock_start.call_args[0][1]
        assert overrides.get("server_id") == "plex-B", overrides

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("plex_token", "evil-token"),
            ("plex_url", "http://evil.example"),
            ("plex_config_folder", "/tmp/evil"),
            ("ffmpeg_path", "/tmp/evil"),
            ("path_mappings", [{"plex_prefix": "/evil", "local_prefix": "/exfil"}]),
            ("webhook_paths", ["/etc/passwd"]),
        ],
    )
    def test_create_job_drops_a_config_key_outside_the_allow_list(self, client, key, value):
        """A caller can't swap credentials, mappings or binaries, or name files that skipped path validation.

        The saved config is checked too: restart revival and Re-run replay it.
        """
        from media_preview_generator.web.jobs import get_job_manager

        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as mock_start:
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={"library_name": "Movies", "config": {key: value, "sort_by": "oldest"}},
            )

        assert resp.status_code == 201
        job_id, overrides = mock_start.call_args.args
        assert job_id == resp.get_json()["id"]
        assert key not in overrides
        assert overrides["sort_by"] == "oldest"
        assert key not in get_job_manager().get_job(job_id).config

    def test_create_job_saves_regenerate_thumbnails_under_its_one_name(self, client):
        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as mock_start:
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={"library_name": "Movies", "config": {"regenerate_thumbnails": True}},
            )

        assert resp.status_code == 201
        _job_id, overrides = mock_start.call_args.args
        assert overrides["force_generate"] is True
        assert "regenerate_thumbnails" not in overrides

    def test_get_specific_job(self, client, make_job):
        job_id = make_job(library_name="TV").id
        resp = client.get(f"/api/jobs/{job_id}", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["id"] == job_id

    def test_get_nonexistent_job(self, client):
        resp = client.get("/api/jobs/nonexistent", headers=_api_headers())
        assert resp.status_code == 404

    def test_cancel_job(self, client, make_job):
        job_id = make_job().id
        resp = client.post(f"/api/jobs/{job_id}/cancel", headers=_api_headers())
        assert resp.status_code == 200
        assert client.get(f"/api/jobs/{job_id}", headers=_api_headers()).get_json()["status"] == "cancelled"
        logs_resp = client.get(f"/api/jobs/{job_id}/logs", headers=_api_headers())
        logs = logs_resp.get_json()["logs"]
        assert any("Cancellation requested by user" in line for line in logs)

    def test_complete_job_does_not_override_cancelled_status(self, client, make_job):
        job_id = make_job(started=True).id

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.request_cancellation(job_id)
        jm.cancel_job(job_id)
        jm.complete_job(job_id)

        resp = client.get(f"/api/jobs/{job_id}", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["status"] == "cancelled"

    def test_delete_job(self, client, make_job):
        job_id = make_job().id
        # Cancel first so it can be deleted (only non-running jobs)
        client.post(f"/api/jobs/{job_id}/cancel", headers=_api_headers())
        resp = client.delete(f"/api/jobs/{job_id}", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        assert client.get(f"/api/jobs/{job_id}", headers=_api_headers()).status_code == 404

    def test_delete_nonexistent_job(self, client):
        resp = client.delete("/api/jobs/nonexistent", headers=_api_headers())
        assert resp.status_code == 404

    def test_clear_jobs(self, client, make_job):
        # Seed three terminal jobs (cancelled), then clear and verify the
        # exact count came back — key-presence alone would let a regression
        # returning {"cleared": -1} or 0 pass silently.
        ids = [make_job().id for _ in range(3)]
        for jid in ids:
            client.post(f"/api/jobs/{jid}/cancel", headers=_api_headers())

        resp = client.post("/api/jobs/clear", headers=_api_headers())
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert body["cleared"] == 3, body
        # And the jobs are actually gone now.
        list_resp = client.get("/api/jobs", headers=_api_headers())
        assert list_resp.get_json()["total"] == 0

    def test_clear_jobs_with_status_filter(self, client, make_job):
        """Clearing ["cancelled"] removes only cancelled jobs and leaves other terminal jobs."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        ids = [make_job().id for _ in range(3)]
        completed_id, failed_id, cancelled_id = ids
        jm.start_job(completed_id)
        jm.complete_job(completed_id)
        jm.start_job(failed_id)
        jm.complete_job(failed_id, error="boom")
        jm.start_job(cancelled_id)
        jm.cancel_job(cancelled_id)

        resp = client.post(
            "/api/jobs/clear",
            headers=_api_headers(),
            json={"statuses": ["cancelled"]},
        )
        assert resp.status_code == 200
        assert resp.get_json()["cleared"] == 1
        remaining = {j["id"] for j in client.get("/api/jobs", headers=_api_headers()).get_json()["jobs"]}
        assert remaining == {completed_id, failed_id}

    def test_clear_jobs_empty_statuses_clears_all_terminal(self, client, make_job):
        """Empty body clears all terminal (completed/failed/cancelled) jobs.

        Seed jobs in completed + failed + cancelled + a running one;
        verify the three terminal jobs are cleared and the running one
        survives. Without the survivors check the test is identical to
        an endpoint that just truncates _jobs unconditionally.
        """
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        ids = [make_job().id for _ in range(4)]
        completed_id, failed_id, cancelled_id, running_id = ids
        jm.start_job(completed_id)
        jm.complete_job(completed_id)
        jm.start_job(failed_id)
        jm.complete_job(failed_id, error="boom")
        jm.start_job(cancelled_id)
        jm.cancel_job(cancelled_id)
        jm.start_job(running_id)  # left RUNNING

        resp = client.post("/api/jobs/clear", headers=_api_headers(), json={})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["cleared"] == 3, body
        # The running job survived; only the three terminal ones were removed.
        remaining = {j["id"] for j in client.get("/api/jobs", headers=_api_headers()).get_json()["jobs"]}
        assert remaining == {running_id}, remaining

    def test_get_jobs_pagination(self, client, make_job):
        """Pagination returns correct slices and metadata."""
        for _ in range(5):
            make_job()

        resp = client.get("/api/jobs?page=1&per_page=2", headers=_api_headers())
        data = resp.get_json()
        assert resp.status_code == 200
        assert len(data["jobs"]) == 2
        assert data["total"] == 5
        assert data["page"] == 1
        assert data["per_page"] == 2
        assert data["pages"] == 3

    def test_get_jobs_pagination_last_page(self, client, make_job):
        """Last page may have fewer items than per_page."""
        for _ in range(5):
            make_job()

        resp = client.get("/api/jobs?page=3&per_page=2", headers=_api_headers())
        data = resp.get_json()
        assert len(data["jobs"]) == 1
        assert data["page"] == 3

    def test_get_jobs_pagination_out_of_range(self, client):
        """A page past the last is empty but still reports the total."""
        from media_preview_generator.web.jobs import get_job_manager

        for _ in range(3):
            get_job_manager().create_job()

        resp = client.get("/api/jobs?page=99&per_page=10", headers=_api_headers())

        data = resp.get_json()
        assert resp.status_code == 200
        assert data["total"] == 3
        assert data["jobs"] == []
        assert data["page"] == 99

    def test_get_jobs_unpaginated(self, client, make_job):
        """page=0 returns all jobs without pagination."""
        for _ in range(3):
            make_job()

        resp = client.get("/api/jobs?page=0", headers=_api_headers())
        data = resp.get_json()
        assert resp.status_code == 200
        assert len(data["jobs"]) == 3
        assert data["page"] == 0
        assert data["pages"] == 1

    def test_get_jobs_sort_order(self, client):
        """Running first, then pending by priority and age, then finished jobs, the last to finish first."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        first_done, second_done, third_done = (jm.create_job() for _ in range(3))
        normal_old, low, high, normal_new = (jm.create_job(priority=priority) for priority in (2, 3, 1, 2))
        running = jm.create_job()
        jm.start_job(running.id)
        for job in (third_done, first_done, second_done):
            jm.start_job(job.id)
            jm.complete_job(job.id)

        resp = client.get("/api/jobs?page=0", headers=_api_headers())

        expected = [running, high, normal_old, normal_new, low, second_done, first_done, third_done]
        assert [j["id"] for j in resp.get_json()["jobs"]] == [job.id for job in expected]

    def test_get_job_stats(self, client, make_job):
        # The dashboard shows these numbers directly, so each must be 0 rather than None or missing.
        resp = client.get("/api/jobs/stats", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["total"] == 0
        assert data["pending"] == 0
        assert data["running"] == 0
        assert data["completed"] == 0
        assert data["failed"] == 0
        assert data["cancelled"] == 0

        # Seed one of each terminal state and re-check the per-status counters.
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        ids = [make_job().id for _ in range(3)]
        completed_id, failed_id, cancelled_id = ids
        jm.start_job(completed_id)
        jm.complete_job(completed_id)
        jm.start_job(failed_id)
        jm.complete_job(failed_id, error="boom")
        jm.start_job(cancelled_id)
        jm.cancel_job(cancelled_id)

        data2 = client.get("/api/jobs/stats", headers=_api_headers()).get_json()
        assert data2["total"] == 3
        assert data2["completed"] == 1
        assert data2["failed"] == 1
        assert data2["cancelled"] == 1
        assert data2["running"] == 0
        assert data2["pending"] == 0

    def test_get_worker_statuses(self, client):
        # With no running job and no worker pool, the route builds idle rows from the saved worker groups.
        _save_test_worker_group(count=3)

        resp = client.get("/api/jobs/workers", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert isinstance(data["workers"], list)
        assert len(data["workers"]) == 3, data
        # The dashboard reads these keys on every row; without ffmpeg_started a card shows "Working…".
        idle_contract_keys = {
            "worker_id",
            "worker_type",
            "worker_name",
            "status",
            "current_title",
            "progress_percent",
            "speed",
            "remaining_time",
            "fallback_active",
            "fallback_reason",
            "fallback_title",
            "ffmpeg_started",
            "current_phase",
        }
        for entry in data["workers"]:
            assert isinstance(entry, dict), entry
            missing = idle_contract_keys - entry.keys()
            assert not missing, (
                f"synth idle worker dropped {missing!r} — diverges from the dispatcher's "
                f"idle row shape and lets a regression slip through. entry={entry!r}"
            )
            assert isinstance(entry["worker_id"], int), entry
            assert entry["worker_type"] in {"GPU", "CPU"}, entry
            assert isinstance(entry["worker_name"], str) and entry["worker_name"], entry
            assert entry["status"] == "idle", entry
            assert entry["current_title"] == "", entry
            assert entry["progress_percent"] == 0, entry
            assert entry["speed"] == "0.0x", entry
            assert entry["ffmpeg_started"] is False, entry
            assert entry["current_phase"] == "", entry

    def test_workers_endpoint_returns_synth_idle_during_enumeration_phase(self, client):
        """A running job that is still listing files has no worker rows yet, and the Workers panel must not go blank.

        The idle rows count from 1, as the dispatcher's slots do, so the cards don't change key when real rows arrive.
        """
        from media_preview_generator.web.job_models import Job, JobStatus
        from media_preview_generator.web.jobs import get_job_manager

        _save_test_worker_group(count=3)

        jm = get_job_manager()
        jm.clear_worker_statuses()

        job = Job(id="job-enumerating", status=JobStatus.RUNNING, created_at="2026-05-14T00:00:00Z")
        with jm._lock:
            jm._jobs[job.id] = job
            jm._running_job_ids.add(job.id)
        try:
            resp = client.get("/api/jobs/workers", headers=_api_headers())
            workers = resp.get_json()["workers"]
        finally:
            with jm._lock:
                jm._jobs.pop(job.id, None)
                jm._running_job_ids.discard(job.id)

        assert [w["worker_id"] for w in workers] == [1, 2, 3], workers
        assert all(w["status"] == "idle" for w in workers), workers

    def test_synth_idle_workers_match_dispatcher_idle_shape(self, client):
        """Parity guard: ``_build_idle_workers_from_config`` (used before
        any pool exists) and ``JobDispatcher.build_worker_statuses``
        (used once the pool is created) MUST produce the same key set
        for an idle worker. Otherwise the row's key set silently changes
        the moment the first job runs, and any UI field bound to a key
        present in only one path flickers on/off across that boundary.
        """
        from media_preview_generator.jobs.dispatcher import JobDispatcher, reset_dispatcher
        from media_preview_generator.web.routes.api_jobs import _build_idle_workers_from_config

        _save_test_worker_group()

        synth = _build_idle_workers_from_config()
        assert synth, "Need at least one synthesised idle worker for parity check"
        synth_keys = set(synth[0].keys())

        reset_dispatcher()
        pool = counted_pool(cpu_workers=1, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)
        try:
            dispatch_idle = dispatcher.build_worker_statuses()
            assert dispatch_idle, "dispatcher idle row missing"
            dispatch_keys = set(dispatch_idle[0].keys())
        finally:
            dispatcher.shutdown()
            reset_dispatcher()

        assert synth_keys == dispatch_keys, (
            f"idle row shape diverges between paths.\n"
            f"  synth-only: {sorted(synth_keys - dispatch_keys)!r}\n"
            f"  dispatcher-only: {sorted(dispatch_keys - synth_keys)!r}"
        )

    def test_get_job_logs(self, client, make_job):
        job_id = make_job().id
        resp = client.get(f"/api/jobs/{job_id}/logs", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert "logs" in data
        assert "log_cleared_by_retention" in data
        assert data["log_cleared_by_retention"] is False

    def test_get_job_logs_returns_retention_flag_when_log_cleared(self, client, make_job, app):
        """When job exists but log file was removed by retention, API returns log_cleared_by_retention."""
        job_id = make_job(started=True).id
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.complete_job(job_id)
        # Remove in-memory logs and delete log file to simulate retention cleanup
        jm._delete_job_log_file(job_id)
        jm._job_logs.pop(job_id, None)
        resp = client.get(f"/api/jobs/{job_id}/logs", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["log_cleared_by_retention"] is True
        assert data["logs"] == ["Log file was cleared due to log retention policy."]

    @pytest.mark.parametrize("kind", JOB_KINDS)
    def test_pause_resume_job_matrix_by_kind(self, client, kind):
        """Every job kind has an independent manual pause."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.processing_paused = False
        jm = get_job_manager()
        job = jm.create_job(library_name="x", kind=kind)
        jm.start_job(job.id)

        resp = client.post(f"/api/jobs/{job.id}/pause", headers=_api_headers())
        assert resp.status_code == 200
        assert sm.processing_paused is False
        assert jm.is_pause_requested(job.id) is True
        assert resp.get_json()["paused"] is True

        resp = client.post(f"/api/jobs/{job.id}/resume", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["paused"] is False
        assert sm.processing_paused is False
        assert jm.is_pause_requested(job.id) is False

    def test_pause_pending_intro_credits_job_holds_it_before_admission(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        job = get_job_manager().create_job(library_name="x", kind="intro_credits")
        resp = client.post(f"/api/jobs/{job.id}/pause", headers=_api_headers())
        assert resp.status_code == 200
        assert get_job_manager().is_pause_requested(job.id)
        assert get_job_manager().get_job(job.id).status.value == "pending"

    def test_resume_pending_intro_credits_job_is_409(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        job = get_job_manager().create_job(library_name="x", kind="intro_credits")
        resp = client.post(f"/api/jobs/{job.id}/resume", headers=_api_headers())
        assert resp.status_code == 409

    def test_global_pause_preserves_all_per_job_pause_flags(self, client):
        """Pause all holds Intro & Credits jobs through the global flag; their per-job flag is the user's own."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.processing_paused = False
        jm = get_job_manager()
        prev = jm.create_job(library_name="p")
        ic = jm.create_job(library_name="ic", kind="intro_credits")
        jm.start_job(prev.id)
        jm.start_job(ic.id)
        resp = client.post("/api/processing/pause", headers=_api_headers())
        assert resp.status_code == 200
        assert sm.processing_paused is True
        assert jm.is_pause_requested(prev.id) is False
        assert jm.is_pause_requested(ic.id) is False
        assert jm.get_job(ic.id).paused is False

    @pytest.mark.parametrize("resume_via", ["global_resume", "preview_job_resume"])
    def test_global_resume_keeps_an_intro_credits_jobs_own_pause(self, client, resume_via):
        """Global and individual Resume only clear the pause each one owns."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        jm = get_job_manager()
        prev = jm.create_job(library_name="p")
        ic = jm.create_job(library_name="ic", kind="intro_credits")
        jm.start_job(prev.id)
        jm.start_job(ic.id)
        assert jm.request_pause(prev.id)
        assert jm.request_pause(ic.id)
        sm.processing_paused = True
        url = "/api/processing/resume" if resume_via == "global_resume" else f"/api/jobs/{prev.id}/resume"
        with patch("media_preview_generator.jobs.start.start_job_async"):
            resp = client.post(url, headers=_api_headers())
        assert resp.status_code == 200
        assert sm.processing_paused is (resume_via == "preview_job_resume")
        assert jm.is_pause_requested(prev.id) is (resume_via == "global_resume")
        assert jm.is_pause_requested(ic.id) is True
        assert jm.get_job(ic.id).paused is True

    def test_resume_intro_credits_job_while_global_pause_reports_processing_paused(self, client):
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        jm = get_job_manager()
        ic = jm.create_job(library_name="ic", kind="intro_credits")
        jm.start_job(ic.id)
        assert jm.request_pause(ic.id)
        sm.processing_paused = True
        resp = client.post(f"/api/jobs/{ic.id}/resume", headers=_api_headers())
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["id"] == ic.id and body["kind"] == "intro_credits"
        assert body["paused"] is False
        assert body["processing_paused"] is True
        assert sm.processing_paused is True
        assert jm.is_pause_requested(ic.id) is False

    def test_processing_state_get(self, client):
        """GET /api/processing/state reports the global pause, on and off."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.processing_paused = False
        resp = client.get("/api/processing/state", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["paused"] is False

        sm.processing_paused = True
        resp2 = client.get("/api/processing/state", headers=_api_headers())
        assert resp2.status_code == 200
        assert resp2.get_json()["paused"] is True

    def test_processing_pause_resume(self, client):
        """POST /api/processing/pause and resume set and return global state."""
        pause_resp = client.post("/api/processing/pause", headers=_api_headers())
        assert pause_resp.status_code == 200
        assert pause_resp.get_json()["paused"] is True

        state_resp = client.get("/api/processing/state", headers=_api_headers())
        assert state_resp.get_json()["paused"] is True

        resume_resp = client.post("/api/processing/resume", headers=_api_headers())
        assert resume_resp.status_code == 200
        assert resume_resp.get_json()["paused"] is False

        state_resp2 = client.get("/api/processing/state", headers=_api_headers())
        assert state_resp2.get_json()["paused"] is False

    def test_job_not_started_when_processing_paused(self, client):
        """When global processing is paused, new job remains pending (not started)."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().processing_paused = True
        create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        assert create_resp.status_code == 201
        job_id = create_resp.get_json()["id"]
        job_resp = client.get(f"/api/jobs/{job_id}", headers=_api_headers())
        assert job_resp.status_code == 200
        assert job_resp.get_json()["status"] == "pending"

    def test_scale_workers_add_remove(self, client, make_job):
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = _save_test_worker_group()
        job = make_job(started=True, library_name="x")
        with patch("media_preview_generator.jobs.group_settings.reconcile_group_settings") as reconcile:
            reconcile.return_value = None
            for action, expected in (("add", 3), ("remove", 1)):
                response = client.post(
                    f"/api/jobs/{job.id}/workers/{action}",
                    headers=_api_headers(),
                    json={"worker_type": "CPU", "count": 2},
                )
                assert response.status_code == 200
                assert response.get_json()["group_id"] == group["id"]
                assert get_settings_manager().worker_groups[0]["members"][0]["count"] == expected
            assert reconcile.call_count == 2
            assert all(call.args == (get_settings_manager(),) for call in reconcile.call_args_list)

    def test_scale_workers_remove_busy_workers_returns_scheduled_removal(self, client, make_job):
        """The route reports newly draining slots while saving the reduced group."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = _save_test_worker_group(resource="gpu", count=2)
        job = make_job(started=True, library_name="x")
        pool = MagicMock()
        pool.member_snapshots.side_effect = [
            [{"group_id": group["id"], "member_id": "m1", "finishing": 0}],
            [{"group_id": group["id"], "member_id": "m1", "finishing": 2}],
        ]
        with (
            patch("media_preview_generator.jobs.shared_pool.get_shared_worker_pool", return_value=pool),
            patch("media_preview_generator.jobs.group_settings.reconcile_group_settings", return_value=None),
        ):
            response = client.post(
                f"/api/jobs/{job.id}/workers/remove",
                headers=_api_headers(),
                json={"worker_type": "GPU", "count": 2},
            )
        assert response.status_code == 200
        data = response.get_json()
        assert (data["removed"], data["scheduled_removal"], data["unavailable"]) == (0, 2, 0)
        assert get_settings_manager().worker_groups[0]["enabled"] is False
        assert get_settings_manager().worker_groups[0]["members"][0]["count"] == 2

    def test_scale_workers_remove_returns_unavailable_when_fewer_workers_exist(self, client, make_job):
        """Asking to remove more workers than the group has removes what is there and reports the rest."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        _save_test_worker_group(count=1)
        job = make_job(started=True, library_name="x")

        resp = client.post(
            f"/api/jobs/{job.id}/workers/remove",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 2},
        )

        assert resp.status_code == 200
        data = resp.get_json()
        assert (data["removed"], data["scheduled_removal"], data["unavailable"]) == (1, 0, 1)
        group = get_settings_manager().worker_groups[0]
        assert group["enabled"] is False
        assert group["members"][0]["count"] == 1

    def test_workers_add_global_no_pool_updates_saved_group(self, client):
        """POST /api/workers/add persists the group even before a pool exists."""
        resp = client.post(
            "/api/workers/add",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 1},
        )
        assert resp.status_code == 200
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = get_settings_manager().worker_groups[0]
        assert group["enabled"] is True
        assert group["members"][0]["count"] == 2

    def test_workers_remove_global_no_pool_updates_saved_group(self, client):
        """POST /api/workers/remove persists the group even before a pool exists."""
        resp = client.post(
            "/api/workers/remove",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 1},
        )
        assert resp.status_code == 200
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = get_settings_manager().worker_groups[0]
        assert group["enabled"] is False
        assert group["members"][0]["count"] == 1

    def test_workers_add_global_success(self, client):
        """GPU scaling persists the chosen group and applies it to the shared pool."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = _save_test_worker_group(resource="gpu", count=1)
        with patch(
            "media_preview_generator.jobs.group_settings.reconcile_group_settings", return_value=None
        ) as reconcile:
            response = client.post("/api/workers/add", headers=_api_headers(), json={"worker_type": "GPU", "count": 2})
        assert response.status_code == 200
        assert response.get_json()["added"] == 2
        assert response.get_json()["group_id"] == group["id"]
        assert get_settings_manager().worker_groups[0]["members"][0]["count"] == 3
        reconcile.assert_called_once_with(get_settings_manager())

    def test_workers_remove_global_success(self, client):
        """CPU scaling persists the lower group count and requests reconciliation."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = _save_test_worker_group(count=3)
        with patch(
            "media_preview_generator.jobs.group_settings.reconcile_group_settings", return_value=None
        ) as reconcile:
            response = client.post(
                "/api/workers/remove", headers=_api_headers(), json={"worker_type": "CPU", "count": 1}
            )
        assert response.status_code == 200
        assert response.get_json()["removed"] == 1
        assert response.get_json()["group_id"] == group["id"]
        assert get_settings_manager().worker_groups[0]["members"][0]["count"] == 2
        assert get_settings_manager().cpu_threads == 2
        reconcile.assert_called_once_with(get_settings_manager())

    @pytest.mark.parametrize("query", ["offset=-1", "limit=-1", "last=-2", "limit=ten"])
    def test_job_logs_refuse_a_line_number_below_zero(self, client, make_job, query):
        job_id = make_job(library_name="x").id

        response = client.get(f"/api/jobs/{job_id}/logs?{query}", headers=_api_headers())

        assert response.status_code == 400
        assert response.get_json()["error"] == f"{query.split('=')[0]} must be a whole number of 0 or more"

    def test_job_logs_with_a_limit_of_zero_answer_the_line_count_alone(self, client, make_job):
        from media_preview_generator.web.jobs import get_job_manager

        job_id = make_job(library_name="x").id
        get_job_manager().add_log(job_id, "INFO - one line")

        body = client.get(f"/api/jobs/{job_id}/logs?limit=0", headers=_api_headers()).get_json()

        assert body["logs"] == []
        assert body["total_lines"] >= 1

    def test_job_logs_for_an_unknown_job_return_404(self, client):
        assert client.get("/api/jobs/nonexistent-job-id/logs", headers=_api_headers()).status_code == 404

    @pytest.mark.parametrize("path", ["/api/jobs/some-job-id/logs", "/api/jobs/workers"])
    def test_job_logs_and_workers_require_auth(self, client, path):
        assert client.get(path).status_code == 401


# ---------------------------------------------------------------------------
# Manual Trigger API
# ---------------------------------------------------------------------------


class TestManualTriggerAPI:
    """Test POST /api/jobs/manual endpoint."""

    def test_manual_trigger_valid_path(self, client, tmp_path):
        """Valid file path creates a job and returns 201."""
        test_file = tmp_path / "movie.mkv"
        test_file.touch()

        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as mock_start:
            with patch("media_preview_generator.web.routes.api_jobs.MEDIA_ROOT", str(tmp_path)):
                resp = client.post(
                    "/api/jobs/manual",
                    headers=_api_headers(),
                    json={"file_paths": [str(test_file)]},
                )
        assert resp.status_code == 201
        data = resp.get_json()
        assert "id" in data
        assert "Manual:" in data.get("library_name", "")
        mock_start.assert_called_once()
        config_overrides = mock_start.call_args[0][1]
        # A manual run must not force regeneration or add library filters unless asked.
        assert config_overrides["webhook_paths"] == [str(test_file)]
        # force_generate defaults to False unless caller passes regenerate=True
        assert config_overrides.get("force_generate", False) is False, (
            "manual trigger must NOT silently force regeneration"
        )

    def test_manual_trigger_with_force_regenerate_propagates(self, client, tmp_path):
        """force_regenerate=True reaches the dispatcher as force_generate=True."""
        test_file = tmp_path / "movie.mkv"
        test_file.touch()

        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as mock_start:
            with patch("media_preview_generator.web.routes.api_jobs.MEDIA_ROOT", str(tmp_path)):
                resp = client.post(
                    "/api/jobs/manual",
                    headers=_api_headers(),
                    json={"file_paths": [str(test_file)], "force_regenerate": True},
                )
        assert resp.status_code == 201
        mock_start.assert_called_once()
        config_overrides = mock_start.call_args[0][1]
        assert config_overrides.get("force_generate") is True, (
            f"force_regenerate=True must propagate as force_generate=True; got {config_overrides!r}"
        )

    def test_manual_trigger_no_paths(self, client):
        """Empty file_paths returns 400."""
        resp = client.post(
            "/api/jobs/manual",
            headers=_api_headers(),
            json={"file_paths": []},
        )
        assert resp.status_code == 400
        assert "required" in resp.get_json()["error"].lower()

    def test_manual_trigger_missing_body(self, client):
        """A request with no body at all is refused."""
        resp = client.post("/api/jobs/manual", headers=_api_headers())

        assert resp.status_code == 400

    def test_manual_trigger_path_outside_media_root(self, client, tmp_path):
        """Path traversal outside MEDIA_ROOT returns 400."""
        media_root = tmp_path / "media"
        media_root.mkdir()

        with patch("media_preview_generator.web.routes.api_jobs.start_job_async"):
            with patch("media_preview_generator.web.routes.api_jobs.MEDIA_ROOT", str(media_root)):
                resp = client.post(
                    "/api/jobs/manual",
                    headers=_api_headers(),
                    json={"file_paths": ["/etc/passwd"]},
                )
        assert resp.status_code == 400
        assert "outside" in resp.get_json()["error"].lower()

    def test_manual_trigger_requires_auth(self, client):
        """Unauthenticated request returns 401."""
        resp = client.post(
            "/api/jobs/manual",
            json={"file_paths": ["/media/test.mkv"]},
        )
        assert resp.status_code == 401

    def test_manual_trigger_multiple_paths(self, client, tmp_path):
        """Several files make one job, labelled with their count, that processes all of them."""
        f1 = tmp_path / "a.mkv"
        f2 = tmp_path / "b.mkv"
        f1.touch()
        f2.touch()

        with patch("media_preview_generator.web.routes.api_jobs.start_job_async") as mock_start:
            with patch("media_preview_generator.web.routes.api_jobs.MEDIA_ROOT", str(tmp_path)):
                resp = client.post(
                    "/api/jobs/manual",
                    headers=_api_headers(),
                    json={"file_paths": [str(f1), str(f2)]},
                )
        assert resp.status_code == 201
        data = resp.get_json()
        assert "2 files" in data.get("library_name", "")
        # Pin the dispatcher overrides shape — both files must appear in
        # webhook_paths in the order the caller supplied them.
        mock_start.assert_called_once()
        config_overrides = mock_start.call_args[0][1]
        assert config_overrides["webhook_paths"] == [str(f1), str(f2)], config_overrides


class TestQueueDiscoveryContracts:
    """Queue filters apply to the full visible set, before a page is selected."""

    def test_query_finds_off_page_jobs_with_filtered_totals_and_keeps_retry_children_hidden(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        manager = get_job_manager()
        for index in range(5):
            manager.create_job(library_name=f"Other library {index}")
        first = manager.create_job(library_name="Needle movies")
        second = manager.create_job(library_name="Needle episodes")
        child = manager.create_job(
            library_name="Needle hidden attempt", config={"is_retry": True, "parent_job_id": first.id}
        )
        default = client.get("/api/jobs?per_page=2", headers=_api_headers()).get_json()
        assert first.id not in {job["id"] for job in default["jobs"]}

        matched = client.get("/api/jobs?q=NEEDLE&per_page=1", headers=_api_headers()).get_json()
        assert matched["total"] == 2 and matched["pages"] == 2
        assert [job["id"] for job in matched["jobs"]] == [first.id]
        page_two = client.get("/api/jobs?q=needle&per_page=1&page=2", headers=_api_headers()).get_json()
        assert [job["id"] for job in page_two["jobs"]] == [second.id]
        all_attempts = client.get("/api/jobs?q=needle&include_retry_attempts=1", headers=_api_headers()).get_json()
        assert {job["id"] for job in all_attempts["jobs"]} == {first.id, second.id, child.id}
        assert client.get("/api/jobs/stats", headers=_api_headers()).get_json()["total"] == 7

    @pytest.mark.parametrize(
        ("kind", "source", "query"),
        [
            ("previews", "plex", "Plex Direct"),
            ("previews", "recently_added", "Recently Added"),
            ("previews", "scheduled_recently_added", "Scheduled scan"),
            ("previews", "inspector_season", "Inspector season"),
            ("intro_credits", "results_versions", "redo of older results"),
            ("intro_credits", "radarr", "Radarr import"),
            ("previews", "manual", "Previews"),
            ("intro_credits", "manual", "Intro & Credits"),
            ("loudness", "manual", "Plex loudness"),
        ],
    )
    def test_query_matches_visible_source_and_kind_labels(self, client, kind, source, query):
        from media_preview_generator.web.jobs import get_job_manager

        manager = get_job_manager()
        wanted = manager.create_job(kind=kind, config={"source": source})
        other_kind = "loudness" if kind == "previews" else "previews"
        manager.create_job(kind=other_kind, config={"source": "sonarr"})
        response = client.get("/api/jobs", query_string={"q": query}, headers=_api_headers())
        assert response.status_code == 200
        assert [job["id"] for job in response.get_json()["jobs"]] == [wanted.id]
        assert response.get_json()["total"] == 1

    def test_status_and_query_combine_without_changing_statistics(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        manager = get_job_manager()
        paused = manager.create_job(library_name="Movies")
        running = manager.create_job(library_name="Movies")
        complete = manager.create_job(library_name="Movies")
        manager.start_job(paused.id)
        manager.request_pause(paused.id)
        manager.start_job(running.id)
        manager.start_job(complete.id)
        manager.complete_job(complete.id)
        paused_rows = client.get("/api/jobs?q=movies&status=paused", headers=_api_headers()).get_json()
        assert [job["id"] for job in paused_rows["jobs"]] == [paused.id]
        running_rows = client.get("/api/jobs?q=movies&status=running", headers=_api_headers()).get_json()
        assert {job["id"] for job in running_rows["jobs"]} == {paused.id, running.id}
        assert running_rows["total"] == 2
        assert client.get("/api/jobs?status=nonsense", headers=_api_headers()).status_code == 400
        stats = client.get("/api/jobs/stats", headers=_api_headers()).get_json()
        assert stats["running"] == 2 and stats["completed"] == 1

    def test_worker_api_uses_actual_job_identity_and_live_pause_without_another_callback(self, client):
        from media_preview_generator.web.job_models import WorkerStatus
        from media_preview_generator.web.jobs import get_job_manager

        manager = get_job_manager()
        preview = manager.create_job(library_name="Movies", kind="previews")
        audio = manager.create_job(library_name="Audio", kind="loudness")
        manager.start_job(preview.id)
        manager.start_job(audio.id)
        for worker_id, job, path in [(1, preview, "/media/video.mkv"), (2, audio, "/media/audio.mkv")]:
            manager.update_worker_status(
                f"CPU_{worker_id}",
                WorkerStatus(worker_id=worker_id, status="processing", job_id=job.id, current_file=path),
            )
        manager.request_pause(audio.id)
        rows = client.get("/api/jobs/workers", headers=_api_headers()).get_json()["workers"]
        by_id = {row["job_id"]: row for row in rows}
        assert by_id[preview.id]["job_kind"] == "previews" and not by_id[preview.id]["paused"]
        # A pause by hand lets the running file finish (#452): the job is paused, the worker isn't frozen.
        assert by_id[audio.id]["job_kind"] == "loudness" and by_id[audio.id]["job_paused"]
        assert not by_id[audio.id]["paused"]
        assert by_id[audio.id]["current_file"] == "/media/audio.mkv"
        manager.request_pause(audio.id, by_schedule=True)
        manager.request_resume(audio.id)
        held = client.get("/api/jobs/workers", headers=_api_headers()).get_json()["workers"]
        assert next(row for row in held if row["job_id"] == audio.id)["paused"]
        manager.request_resume(audio.id, only_paused_by_schedule=True)
        resumed = client.get("/api/jobs/workers", headers=_api_headers()).get_json()["workers"]
        assert not next(row for row in resumed if row["job_id"] == audio.id)["paused"]
        # Updating an idle snapshot clears the former association without deleting the slot.
        manager.update_worker_status("CPU_2", WorkerStatus(worker_id=2, status="idle"))
        idle = client.get("/api/jobs/workers", headers=_api_headers()).get_json()["workers"]
        row = next(row for row in idle if row["worker_id"] == 2)
        assert row["job_id"] is None and row["job_kind"] is None and not row["paused"]
        assert row["current_file"] == ""
