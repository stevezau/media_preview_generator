"""Webhook → debounce → JobManager → run_processing.

Drives the full chain on real production wiring, with a real ``threading.Timer``. Mocks ONLY:
  - the configured delay (0 s, which the app raises to its 1 s minimum)
  - ``run_processing`` at the orchestrator boundary

Everything in between (HTTP route → ``authenticate_webhook`` →
``_schedule_webhook_job`` → ``threading.Timer`` → ``_execute_webhook_job``
→ ``JobManager.create_job`` → ``start_job_async`` → ``run_processing``)
runs unmocked.

Cases: one POST makes one job; repeated POSTs for the same path still make one (``_check_and_record_dedup``);
a disabled webhook makes none; the fire-now routes answer 404 when no batch is waiting. Delays, batch merging and
fire-now itself are covered with a controlled clock in test_journey_webhook_delay.py.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

pytest_plugins = ["tests.helpers.webhook_fixtures"]
pytestmark = [pytest.mark.journey, pytest.mark.usefixtures("previews_on_for_every_path", "no_early_scan")]


def _settings_with_debounce(debounce_seconds: int, plex_config_folder: str) -> dict:
    return {
        "setup_complete": True,
        "webhook_enabled": True,
        "webhook_delay": debounce_seconds,
        "webhook_retry_count": 3,
        "webhook_retry_delay": 30,
        "media_servers": [
            {
                "id": "plex-1",
                "type": "plex",
                "name": "Plex Main",
                "enabled": True,
                "url": "http://plex:32400",
                "auth": {"token": "tok"},
                "libraries": [{"id": "1", "name": "TV", "enabled": True}],
                "output": {"adapter": "plex_bundle", "plex_config_folder": plex_config_folder},
            }
        ],
    }


@pytest.fixture()
def app_immediate(make_journey_app, plex_config_folder):
    """App with the shortest delay: the timer fires after the 1 s minimum."""
    return make_journey_app(_settings_with_debounce(0, plex_config_folder))


@pytest.fixture()
def app_debounced(make_journey_app, plex_config_folder):
    """App with a 60 s delay, so a queued batch stays pending for the whole test."""
    return make_journey_app(_settings_with_debounce(60, plex_config_folder))


# A webhook's job runs on a Timer thread one second after the POST (webhooks.py clamps the delay to at least 1 s), so
# every wait here is for that timer plus an inline run_job. The budget is liveness slack only: a passing run returns as
# soon as the event is set.
_RUN_WAIT_S = 10.0


def _auth_headers():
    return {"X-Auth-Token": "test-token-12345678"}


# ---------------------------------------------------------------------------
# Case 1: single Sonarr POST → exactly 1 job → orchestrator invoked
# ---------------------------------------------------------------------------


class TestSingleWebhookProducesOneJob:
    def test_single_sonarr_post_creates_one_job_and_invokes_run_processing(self, app_immediate):
        from media_preview_generator.web.jobs import get_job_manager

        run_calls: list[dict] = []
        run_event = threading.Event()

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_calls.append(
                {
                    "webhook_paths": list(getattr(config, "webhook_paths", []) or []),
                    "job_id": kwargs.get("job_id"),
                }
            )
            run_event.set()
            return {"outcome": {"generated": 1}}

        client = app_immediate.test_client()
        with (
            app_immediate.app_context(),
            patch(
                "media_preview_generator.jobs.orchestrator.run_processing",
                side_effect=fake_run_processing,
            ),
        ):
            response = client.post(
                "/api/webhooks/sonarr",
                json={
                    "eventType": "Download",
                    "series": {"title": "Show A"},
                    "episodes": [{"seasonNumber": 1, "episodeNumber": 5}],
                    "episodeFile": {"path": "/data/tv/Show A/S01E05.mkv"},
                },
                headers=_auth_headers(),
            )
            assert response.status_code == 202
            assert run_event.wait(timeout=_RUN_WAIT_S), "run_processing was never invoked end-to-end"

        # Exactly one Job — the debounce → batch → create_job chain ran
        # exactly once. A regression that double-fires (e.g. two Timers
        # for one batch) would explode the queue on every Sonarr import.
        all_jobs = get_job_manager().get_all_jobs()
        assert len(all_jobs) == 1, (
            f"Single webhook POST must produce exactly 1 Job; got {len(all_jobs)}. "
            f"Job summaries: {[(j.id, j.library_name) for j in all_jobs]}"
        )

        # run_processing got the exact path from the webhook — pinned via
        # the orchestrator's Config.webhook_paths attribute set by
        # start_job_async's overrides loop.
        assert len(run_calls) == 1, f"run_processing must be invoked exactly once per Job; got {len(run_calls)}"
        assert run_calls[0]["webhook_paths"] == ["/data/tv/Show A/S01E05.mkv"], (
            f"Webhook path must reach run_processing as Config.webhook_paths verbatim; "
            f"got {run_calls[0]['webhook_paths']!r}"
        )
        assert all_jobs[0].library_name == "Show A S01E05"
        assert all_jobs[0].config.get("source") == "sonarr"
        assert run_calls[0]["job_id"] == all_jobs[0].id, (
            f"run_processing must be called with the Job ID from JobManager; "
            f"got job_id={run_calls[0]['job_id']!r} but Job is {all_jobs[0].id!r}"
        )


# ---------------------------------------------------------------------------
# Case 2: three POSTs same path → 1 job (dedup wins)
# ---------------------------------------------------------------------------


class TestDuplicateWebhooksDedupToOneJob:
    def test_three_identical_sonarr_posts_collapse_to_single_job(self, app_immediate):
        """Plex re-fires library.new on metadata refresh; Sonarr re-fires
        when the user clicks 'Refresh Episode Info'. A regression that
        loses dedup creates 3+ duplicate Jobs per imported file — the
        Job queue UI would fill with redundant work.

        Pin: the SECOND and THIRD POSTs return 200 (deduped) and only
        the FIRST POST creates a Job. ``_recent_dispatches`` is the
        guard, ``_check_and_record_dedup`` is the function."""
        from media_preview_generator.web.jobs import get_job_manager

        run_event = threading.Event()
        run_count = {"n": 0}

        def fake_run_processing(config, selected_gpus, **kwargs):
            run_count["n"] += 1
            run_event.set()
            return {"outcome": {"generated": 1}}

        payload = {
            "eventType": "Download",
            "series": {"title": "Show B"},
            "episodes": [{"seasonNumber": 1, "episodeNumber": 5}],
            "episodeFile": {"path": "/data/tv/Show B/S01E05.mkv"},
        }
        client = app_immediate.test_client()
        with (
            app_immediate.app_context(),
            patch(
                "media_preview_generator.jobs.orchestrator.run_processing",
                side_effect=fake_run_processing,
            ),
        ):
            r1 = client.post("/api/webhooks/sonarr", json=payload, headers=_auth_headers())
            r2 = client.post("/api/webhooks/sonarr", json=payload, headers=_auth_headers())
            r3 = client.post("/api/webhooks/sonarr", json=payload, headers=_auth_headers())
            assert run_event.wait(timeout=_RUN_WAIT_S), "First webhook never produced a Job"

        # First should queue (202); subsequent identical POSTs deduped (200).
        assert r1.status_code == 202, f"First identical POST must queue (202); got {r1.status_code}"
        assert r2.status_code == 200, (
            f"Second identical POST must dedup (200); got {r2.status_code}. "
            f"Without dedup, repeated Sonarr/Plex events fan out into duplicate Jobs."
        )
        assert r3.status_code == 200, f"Third identical POST must dedup (200); got {r3.status_code}"

        all_jobs = get_job_manager().get_all_jobs()
        assert len(all_jobs) == 1, (
            f"Three identical webhooks must collapse to exactly 1 Job (dedup); got {len(all_jobs)}. "
            f"Jobs: {[(j.id, j.library_name) for j in all_jobs]}"
        )
        assert run_count["n"] == 1, (
            f"run_processing must be invoked exactly once for the deduped batch; got {run_count['n']}"
        )


# ---------------------------------------------------------------------------
# Case 3: a disabled webhook queues nothing
# ---------------------------------------------------------------------------


class TestDisabledWebhookQueuesNothing:
    def test_disabled_webhook_creates_no_job(self, app_immediate):
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager
        from media_preview_generator.web.webhooks import _pending_batches, _pending_timers

        get_settings_manager().set("webhook_enabled", False)

        response = app_immediate.test_client().post(
            "/api/webhooks/sonarr",
            json={
                "eventType": "Download",
                "series": {"title": "The Show"},
                "episodes": [{"seasonNumber": 1, "episodeNumber": 5}],
                "episodeFile": {"path": "/data/tv/x.mkv"},
            },
            headers=_auth_headers(),
        )

        # The job is created as the batch opens, during the request, so there is nothing to wait for.
        assert get_job_manager().get_all_jobs() == []
        assert not _pending_batches
        assert not _pending_timers
        assert response.status_code == 200  # accepted but no-op


# ---------------------------------------------------------------------------
# Case 4: fire-now with no batch waiting
# ---------------------------------------------------------------------------


class TestFireNowWithoutABatch:
    """The dashboard refreshes its row on 404: by batch key, by job id, and for a job whose batch already fired."""

    def test_fire_now_unknown_key_returns_404(self, app_debounced):
        client = app_debounced.test_client()
        with app_debounced.app_context():
            r = client.post("/api/webhooks/pending/no-such-key/fire-now", headers=_auth_headers())
        assert r.status_code == 404, r.get_data(as_text=True)

    def test_unknown_job_id_returns_404(self, app_debounced):
        client = app_debounced.test_client()
        with app_debounced.app_context():
            r = client.post("/api/jobs/no-such-job-id/fire-webhook-now", headers=_auth_headers())
        assert r.status_code == 404, r.get_data(as_text=True)

    def test_job_without_pending_batch_returns_404(self, app_debounced):
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.webhooks import reset_webhook_debounce

        client = app_debounced.test_client()
        with app_debounced.app_context():
            r = client.post(
                "/api/webhooks/sonarr",
                json={
                    "eventType": "Download",
                    "series": {"title": "Show G"},
                    "episodes": [{"seasonNumber": 1, "episodeNumber": 1}],
                    "episodeFile": {"path": "/data/tv/Show G/S01E01.mkv"},
                },
                headers=_auth_headers(),
            )
            assert r.status_code == 202
            (job,) = get_job_manager().get_all_jobs()

            reset_webhook_debounce()  # the batch is gone, as after it fired or a restart
            r2 = client.post(f"/api/jobs/{job.id}/fire-webhook-now", headers=_auth_headers())

        assert r2.status_code == 404, r2.get_data(as_text=True)
