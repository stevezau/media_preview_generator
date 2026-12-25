"""Webhook job overrides carry the trigger source, the incoming priority and the retry policy.

The job runner only applies what ``start_job_async`` is handed, so ``source`` must be in the overrides as well as in
``job.config``: without it a retry-chain row shows the raw filename and no source pill.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

from media_preview_generator.web import webhook_batching
from media_preview_generator.web.webhook_batching import create_vendor_webhook_job

pytest_plugins = ["tests.helpers.webhook_fixtures"]
pytestmark = pytest.mark.usefixtures("clean_webhook_state", "no_early_scan", "previews_on_for_every_path")


@pytest.fixture
def captured_overrides(monkeypatch):
    """Patch ``start_job_async`` and capture every (job_id, overrides) call."""
    captured: list[dict] = []

    def fake_start(job_id, overrides):
        captured.append({"job_id": job_id, "overrides": dict(overrides or {})})

    # start_job_async is imported lazily inside the webhook helpers via
    # `from .routes import start_job_async`, so monkeypatch the source
    # module attribute (which the helpers will re-import on each call).
    monkeypatch.setattr(
        "media_preview_generator.web.routes.start_job_async",
        fake_start,
    )
    return captured


@pytest.fixture(autouse=True)
def _own_config_dir(tmp_path, monkeypatch):
    """Each test gets its own settings and jobs folder."""
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))


def _fire_debounced(source: str, path: str, before_fire=None) -> None:
    """Queue a batch and fire it without waiting for the deadline.

    ``before_fire`` runs between the two, while the batch is open and its timer has not fired.
    """
    with (
        patch.object(webhook_batching, "check_and_record_dedup", return_value=None),
        patch.object(threading, "Timer"),
    ):
        assert webhook_batching.schedule_webhook_job(source, "Some Show S01E01", path) is True
        if before_fire is not None:
            before_fire()
        webhook_batching.fire_pending_batch_now(webhook_batching._debounce_key(source))


class TestVendorWebhookJobCarriesSourceInOverrides:
    """``create_vendor_webhook_job`` is the delayed vendor-dispatch path
    (Plex / Emby / Jellyfin direct webhook receivers). It must put
    ``source`` in BOTH ``job.config`` (UI badge) AND the overrides
    dict (Config plumbing for retry-chain rows).
    """

    @pytest.mark.parametrize("source", ["plex", "emby", "jellyfin"])
    def test_source_appears_in_overrides_for_vendor_dispatch(self, source, captured_overrides):
        with patch("media_preview_generator.web.webhook_batching.check_and_record_dedup", return_value=None):
            job_id = create_vendor_webhook_job(
                source=source,
                title=f"Test {source.title()} Item",
                canonical_path="/data/Movies/Foo (2024)/Foo (2024).mkv",
                server_id=None,
            )
            assert job_id is not None
            assert webhook_batching.fire_pending_batch_now(webhook_batching.find_pending_batch_key_for_job(job_id))
        assert job_id, "Webhook job creation should not be deduped under a fresh state"
        assert captured_overrides, "create_vendor_webhook_job MUST hand the job to start_job_async"
        last = captured_overrides[-1]
        assert last["job_id"] == job_id
        assert last["overrides"].get("source") == source

    def test_source_also_persisted_on_job_config(self, captured_overrides):
        """The Job dataclass needs source for the queue-table badge.
        Both surfaces (config + overrides) must carry it."""
        from media_preview_generator.web.jobs import get_job_manager

        with patch("media_preview_generator.web.webhook_batching.check_and_record_dedup", return_value=None):
            job_id = create_vendor_webhook_job(
                source="plex",
                title="Test",
                canonical_path="/data/Movies/Bar (2024)/Bar (2024).mkv",
                server_id=None,
            )
        job = get_job_manager().get_job(job_id)
        assert job is not None
        assert (job.config or {}).get("source") == "plex"


class TestSchedulesWebhookJobCarriesSourceInOverrides:
    """``_schedule_webhook_job`` is the debounced-batch path
    (Sonarr / Radarr / Sportarr / Tdarr / custom webhooks). Same
    contract — source MUST appear in overrides.
    """

    @pytest.mark.parametrize("source", ["sonarr", "radarr", "sportarr", "custom"])
    def test_source_appears_in_overrides_for_debounced_dispatch(self, source, captured_overrides):
        _fire_debounced(source, "/data/TV Shows/World's Most Secret Hotels (2023)/Season 02/Episode 4.mkv")

        assert captured_overrides, "_schedule_webhook_job MUST hand the job to start_job_async"
        assert captured_overrides[-1]["overrides"].get("source") == source


class TestWebhookJobsUseIncomingPriority:
    """Issue #285 — both webhook-creation paths must stamp the configured
    "Incoming job priority" onto the Job they create.

    Without it the Job lands at Normal, ties with the running full scan on
    ``(priority, submission_order)``, and loses the tiebreak to the scan's
    earlier submission — the reporter's exact complaint. Both paths are
    covered because they build their ``create_job`` call independently;
    fixing one and forgetting the other leaves Sonarr/Radarr users (or
    Plex/Emby/Jellyfin users) still stuck behind the scan.
    """

    @pytest.mark.parametrize(
        ("configured", "expected"),
        [
            (None, 1),  # unset → High, the shipped default
            (1, 1),
            (2, 2),
            (3, 3),
            ("low", 3),  # label form, as a hand-edited settings.json might hold
        ],
    )
    def test_vendor_webhook_job_gets_configured_priority(self, configured, expected, captured_overrides):
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        if configured is not None:
            get_settings_manager().set("incoming_job_priority", configured)

        with patch("media_preview_generator.web.webhook_batching.check_and_record_dedup", return_value=None):
            job_id = create_vendor_webhook_job(
                source="plex",
                title="Test",
                canonical_path="/data/Movies/Baz (2024)/Baz (2024).mkv",
                server_id=None,
            )

        job = get_job_manager().get_job(job_id)
        assert job is not None
        assert job.priority == expected, (
            f"Vendor webhook job must be created at the configured incoming priority "
            f"({configured!r} → {expected}); got {job.priority}"
        )

    @pytest.mark.parametrize(
        ("configured", "expected"),
        [
            (None, 1),
            (2, 2),
            (3, 3),
        ],
    )
    def test_debounced_webhook_job_gets_configured_priority(self, configured, expected, captured_overrides):
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        if configured is not None:
            get_settings_manager().set("incoming_job_priority", configured)

        _fire_debounced("sonarr", "/data/TV Shows/Some Show/Season 01/S01E01.mkv")

        assert captured_overrides, "_schedule_webhook_job MUST hand the job to start_job_async"
        job = get_job_manager().get_job(captured_overrides[-1]["job_id"])
        assert job is not None
        assert job.priority == expected, (
            f"Debounced webhook job must be created at the configured incoming priority "
            f"({configured!r} → {expected}); got {job.priority}"
        )

    def test_deleted_batch_job_is_not_recreated(self, captured_overrides):
        """Deleting a queued job is final."""
        from media_preview_generator.web.jobs import get_job_manager

        def delete_the_batch_job():
            batch_job_id = webhook_batching._pending_batches[webhook_batching._debounce_key("sonarr")]["job_id"]
            assert get_job_manager().delete_job(batch_job_id) is True

        _fire_debounced(
            "sonarr",
            "/data/TV Shows/Some Show/Season 01/S01E02.mkv",
            before_fire=delete_the_batch_job,
        )

        assert not captured_overrides
        assert not get_job_manager().get_all_jobs()


class TestWebhookJobsUseTheGlobalRetryPolicy:
    """Both webhook paths hand the job the clamped retry policy (``retry_queue.retry_policy``), shared with the
    Intro & Credits retries so the bounds can't drift apart."""

    CASES = [
        ({}, (5, 30)),
        ({"webhook_retry_count": 5, "webhook_retry_delay": 120}, (5, 120)),
        ({"webhook_retry_count": 99, "webhook_retry_delay": 1}, (10, 10)),
        ({"webhook_retry_count": "junk", "webhook_retry_delay": "later"}, (5, 30)),  # hand-edited settings.json
    ]
    IDS = ["defaults", "in-range", "clamped", "unreadable"]

    @staticmethod
    def _configure(values):
        from media_preview_generator.web.settings_manager import get_settings_manager

        for key, value in values.items():
            get_settings_manager().set(key, value)

    @staticmethod
    def _retry(overrides):
        return overrides["webhook_retry_count"], overrides["webhook_retry_delay"]

    @pytest.mark.parametrize(("values", "expected"), CASES, ids=IDS)
    def test_vendor_webhook_job(self, values, expected, captured_overrides):
        self._configure(values)
        with patch("media_preview_generator.web.webhook_batching.check_and_record_dedup", return_value=None):
            queued_vendor_id = create_vendor_webhook_job(
                source="jellyfin", title="Test", canonical_path="/data/Movies/Q (2024)/Q (2024).mkv", server_id=None
            )
            assert queued_vendor_id is not None
            assert webhook_batching.fire_pending_batch_now(
                webhook_batching.find_pending_batch_key_for_job(queued_vendor_id)
            )
        assert self._retry(captured_overrides[-1]["overrides"]) == expected

    @pytest.mark.parametrize(("values", "expected"), CASES, ids=IDS)
    def test_debounced_webhook_job(self, values, expected, captured_overrides):
        self._configure(values)
        _fire_debounced("sonarr", "/data/TV Shows/Q/Season 01/Q - S01E01.mkv")
        assert self._retry(captured_overrides[-1]["overrides"]) == expected
