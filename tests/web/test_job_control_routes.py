"""The job routes that act on a job or on the queue: sign-in token, cancel, Retry now, Re-run, files and workers."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs import idle_workers
from media_preview_generator.jobs.dispatcher import JobDispatcher, reset_dispatcher
from media_preview_generator.web.auth import load_auth_config
from media_preview_generator.web.job_models import RETRY_STATE_CONFIG_KEYS, JobStatus
from media_preview_generator.web.jobs import get_job_manager
from media_preview_generator.web.routes import api_jobs
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.helpers.pools import counted_pool
from tests.helpers.sign_in import sign_in

SHARED_FLASK_APP = "signed_in"


@pytest.fixture
def client(shared_flask_app):
    client = shared_flask_app.test_client()
    sign_in(client)
    return client


@pytest.fixture
def started():
    """Every job the routes start, without starting a thread."""
    calls: list[tuple] = []
    record = MagicMock(side_effect=lambda *args: calls.append(args))
    with (
        patch.object(api_jobs, "start_job_async", record),
        patch("media_preview_generator.jobs.start.start_job_async", record),
    ):
        yield calls


def finished_job(config: dict | None = None):
    jm = get_job_manager()
    job = jm.create_job(library_name="Movies", config=config or {})
    jm.start_job(job.id)
    jm.complete_job(job.id)
    return jm.get_job(job.id)


class TestRegenerateToken:
    def test_the_new_token_is_answered_in_full_once(self, client, monkeypatch):
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        sign_in(client)  # with the token in auth.json, now the one in use

        response = client.post("/api/token/regenerate")

        assert response.status_code == 200
        assert response.get_json() == {"success": True, "token": load_auth_config()["token"]}
        assert response.headers["Cache-Control"] == "no-store"
        assert client.get("/api/jobs").status_code == 401
        signed_in = client.post("/api/auth/login", json={"token": response.get_json()["token"]})
        assert signed_in.status_code == 200

    def test_a_token_set_by_the_environment_is_refused_and_keeps_the_session(self, client, monkeypatch):
        monkeypatch.setenv("WEB_AUTH_TOKEN", "from-the-environment-1234")
        sign_in(client)

        response = client.post("/api/token/regenerate")

        assert response.status_code == 409
        assert "WEB_AUTH_TOKEN" in response.get_json()["error"]
        assert client.get("/api/jobs").status_code == 200


class TestCancel:
    def test_a_finished_job_is_left_alone(self, client):
        job = finished_job()
        jm = get_job_manager()
        logs = jm.get_logs(job.id)

        response = client.post(f"/api/jobs/{job.id}/cancel")

        assert response.status_code == 200
        assert response.get_json()["status"] == "completed"
        assert jm.get_logs(job.id) == logs
        assert not jm.is_cancellation_requested(job.id)

    def test_a_pending_job_is_cancelled_and_says_so_in_its_log(self, client):
        jm = get_job_manager()
        job = jm.create_job(library_name="Movies", config={})

        response = client.post(f"/api/jobs/{job.id}/cancel")

        assert response.get_json()["status"] == "cancelled"
        assert any("Cancellation requested by user" in line for line in jm.get_logs(job.id))

    def test_an_unknown_job_is_a_404(self, client):
        assert client.post("/api/jobs/nope/cancel").status_code == 404


def test_retry_now_sets_only_its_own_key_on_the_pending_retry(client):
    jm = get_job_manager()
    head = jm.create_job(library_name="Movies", config={"is_retry_chain": True})
    child = jm.create_job(library_name="Retry: Movies", config={"is_retry": True, "parent_job_id": head.id})

    with patch.object(jm, "merge_job_config", wraps=jm.merge_job_config) as merge:
        response = client.post(f"/api/jobs/{head.id}/retry-now")

    assert response.get_json() == {"fired": True, "job_id": head.id, "retry_job_id": child.id}
    merge.assert_called_once_with(child.id, {"force_fire_now": True})


class TestRerun:
    def test_state_of_the_old_run_is_not_carried_over(self, client, started):
        kept = {"webhook_paths": ["/media/a.mkv"], "verify": True, "results_versions_redo": "previews"}
        per_run = (
            *RETRY_STATE_CONFIG_KEYS,
            "chain_attempt",
            "force_fire_now",
            "regenerated_paths",
            "file_counts_from_retry",
            "check_servers_listing",
            "files_sealed",
            "slot_wait_since",
            "chapter_warning_dismissed",
            "webhook_debounce_pending",
            "webhook_fire_at",
        )
        job = finished_job({**{key: "old" for key in per_run if key != "parent_job_id"}, **kept})

        response = client.post(f"/api/jobs/{job.id}/reprocess")

        assert response.status_code == 201
        new_config = dict(get_job_manager().get_job(response.get_json()["id"]).config)
        new_config.pop("last_active_at", None)  # stamped by the manager on every new job
        assert new_config == kept

    def test_clears_pause_all_and_starts_the_job_with_the_queue(self, client, started):
        job = finished_job()
        get_settings_manager().processing_paused = True

        response = client.post(f"/api/jobs/{job.id}/reprocess")

        assert "processing_paused" not in response.get_json()
        assert not get_settings_manager().processing_paused
        assert [args[0] for args in started] == [response.get_json()["id"]]

    def test_prepares_the_waiting_jobs_before_it_opens_the_queue(self, client, started):
        job = finished_job()
        settings = get_settings_manager()
        settings.processing_paused = True
        held_while_preparing: list[bool] = []

        with patch(
            "media_preview_generator.jobs.admission.prepare_admissions",
            side_effect=lambda *_: held_while_preparing.append(settings.processing_paused),
        ):
            client.post(f"/api/jobs/{job.id}/reprocess")

        assert held_while_preparing[0] is True

    def test_says_when_a_pause_schedule_still_holds_the_job(self, client, started):
        job = finished_job()
        settings = get_settings_manager()
        settings.set_processing_pause_reason("quiet_hours", True)

        response = client.post(f"/api/jobs/{job.id}/reprocess")

        new_id = response.get_json()["id"]
        assert response.get_json()["processing_paused"] is True
        assert started == []
        assert settings.processing_pause_reasons == ["quiet_hours"]
        assert any("Pause schedule is holding" in line for line in get_job_manager().get_logs(new_id))


def test_truncation_markers_are_not_files(client):
    job = finished_job()
    rows = [
        {"file": "/media/a.mkv", "outcome": "generated"},
        {"file": "", "outcome": "truncated:generated"},
    ]
    with patch.object(get_job_manager(), "get_file_results", return_value=rows):
        body = client.get(f"/api/jobs/{job.id}/files").get_json()

    assert [row["file"] for row in body["files"]] == ["/media/a.mkv"]
    assert (body["total"], body["filtered_count"], body["count"]) == (1, 1, 1)
    assert body["list_truncated"] is True
    assert body["truncated_outcomes"] == ["generated"]


def test_a_damaged_retry_number_does_not_break_the_attempts_list(client):
    jm = get_job_manager()
    head = jm.create_job(library_name="Movies", config={"is_retry_chain": True, "retry_max_attempts": "many"})
    for attempt in ("x", 2):
        jm.create_job(
            library_name="Retry: Movies",
            config={"is_retry": True, "parent_job_id": head.id, "retry_attempt": attempt},
        )

    response = client.get(f"/api/jobs/{head.id}/attempts")

    assert response.status_code == 200
    assert response.get_json()["max_attempts"] == 0
    assert [row["retry_attempt"] for row in response.get_json()["attempts"]] == [0, 0, 2]


@pytest.mark.parametrize("count", ["Infinity", '"two"', "null"])
def test_a_worker_count_that_is_not_a_number_is_refused(client, count):
    response = client.post("/api/workers/add", data=f'{{"count": {count}}}', content_type="application/json")

    assert response.status_code == 400
    assert response.get_json()["error"].startswith("count must be an integer")


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/api/jobs"),
        ("post", "/api/jobs/manual"),
        ("post", "/api/jobs/{job}/reprocess"),
        ("post", "/api/jobs/{job}/retry-now"),
        ("post", "/api/jobs/{job}/fire-webhook-now"),
        ("post", "/api/jobs/{job}/resume"),
        ("post", "/api/processing/resume"),
        ("post", "/api/markers/jobs"),
        ("post", "/api/markers/reconcile"),
        ("post", "/api/markers/item/redetect"),
        ("post", "/api/markers/item/use-ours"),
        ("post", "/api/markers/item/forget"),
        ("post", "/api/markers/item/remove-server-markers"),
        ("post", "/api/markers/item/markers"),
        ("delete", "/api/markers/item/markers"),
        ("post", "/api/markers/season/publish"),
        ("post", "/api/loudness/jobs"),
        ("post", "/api/voice/jobs"),
        ("post", "/api/library-health/chapters-job"),
        ("post", "/api/results-versions/previews/redo"),
        ("post", "/api/schedules/x/run"),
        ("post", "/api/schedules/builtin/library_health/run"),
    ],
)
def test_routes_that_start_a_job_refuse_a_config_folder_that_cannot_be_written(client, started, method, path):
    job = finished_job()
    health = {"writable": False, "detail": "/config is read-only", "hint": "fix the mount"}

    with patch("media_preview_generator.web.config_health.probe_config_health", return_value=health):
        response = getattr(client, method)(path.format(job=job.id), json={})

    assert response.status_code == 503
    assert response.get_json()["error"] == "/config is read-only"
    assert started == []
    assert [j.id for j in get_job_manager().get_all_jobs() if j.status == JobStatus.PENDING] == []


@pytest.mark.parametrize(
    ("started_now", "status", "error"),
    [
        (None, 404, "Batch already fired"),
        (False, 500, "Couldn't start the job. Its log on the Dashboard says why."),
    ],
)
def test_start_now_says_whether_the_batch_was_gone_or_its_job_failed_to_start(client, started_now, status, error):
    job = get_job_manager().create_job(library_name="Sonarr: Show")

    with (
        patch("media_preview_generator.web.webhook_batching.find_pending_batch_key_for_job", return_value="sonarr"),
        patch("media_preview_generator.web.webhook_batching.fire_pending_batch_now", return_value=started_now),
    ):
        response = client.post(f"/api/jobs/{job.id}/fire-webhook-now")

    assert response.status_code == status
    assert response.get_json()["error"] == error


def test_every_job_source_has_a_name():
    from media_preview_generator.jobs.preview_config import RECENTLY_ADDED_JOB_SOURCE
    from media_preview_generator.jobs.sources import source_label
    from media_preview_generator.library_health.runner import CATCH_UP_SOURCE
    from media_preview_generator.markers import triggers
    from media_preview_generator.markers.job_runner import RECENTLY_ADDED_SOURCE
    from media_preview_generator.markers.reconcile import RECONCILE_SOURCE

    sources = {
        CATCH_UP_SOURCE,
        triggers._REDETECT_SOURCE,
        triggers._SEASON_PUBLISH_SOURCE,
        RECENTLY_ADDED_SOURCE,
        RECONCILE_SOURCE,
        RECENTLY_ADDED_JOB_SOURCE,
        "manual",
        "results_versions",
        "schedule",
        # Webhook senders (web/webhooks.py).
        "radarr",
        "sonarr",
        "sportarr",
        "tdarr",
        "plex",
        "emby",
        "jellyfin",
        "custom",
    }

    assert {source for source in sources if not source_label(source)} == set()


def test_idle_rows_are_named_and_numbered_like_the_live_pool(client):
    member = {"resource": "cpu", "device": None, "job_types": ["previews"]}
    settings = get_settings_manager()
    settings.update_worker_groups(
        [
            {
                "id": group_id,
                "name": group_id.title(),
                "enabled": True,
                "availability": {"mode": "always", "windows": []},
                "members": [{**member, "id": f"{group_id}-cpu", "count": count}],
            }
            for group_id, count in (("day", 2), ("night", 1))
        ]
    )
    reset_dispatcher()
    pool = counted_pool(cpu_workers=3, gpu_workers=0, selected_gpus=[])
    dispatcher = JobDispatcher(pool)
    try:
        live = [row["worker_name"] for row in dispatcher.build_worker_statuses()]
    finally:
        dispatcher.shutdown()
        reset_dispatcher()

    with patch.object(idle_workers, "ensure_gpu_cache", return_value=[]):
        idle = [row["worker_name"] for row in idle_workers.idle_worker_statuses()]

    assert idle == live == ["CPU Worker 1", "CPU Worker 2", "CPU Worker 3"]
