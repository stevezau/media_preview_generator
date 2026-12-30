"""Full end-to-end integration tests — real FFmpeg, real webhooks.

``test_e2e_emby.py`` replaces ``generate_images`` so it runs in milliseconds. This file does not: it runs
real FFmpeg against the synthetic test fixtures and checks the files that come out.

One test per server type follows the whole chain:

    path webhook
      → /api/webhooks/... on the real Flask app
      → debounce timer → Job → job runner → CPU worker
      → process_canonical_path → FFmpeg
      → publisher → file on disk

Run with::

    pytest -m integration -n 0 --no-cov tests/integration/test_e2e_full_pipeline.py
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from tests.integration.conftest import (
    decode_bif,
    emby_server,
    find_movie,
    jellyfin_server,
    movie_path,
    plex_server,
)
from tests.journeys.webhook_client import (
    assert_webhook_queued,
    post_webhook,
)


@pytest.mark.integration
class TestRealFFmpegPipeline:
    """No mocks at the FFmpeg boundary."""

    @pytest.mark.parametrize("codec", ["H264", "HEVC"])
    def test_real_ffmpeg_produces_a_valid_bif(self, live_registry, media_root, live_config, codec):
        canonical = movie_path(media_root, codec)

        result = process_canonical_path(
            canonical_path=str(canonical),
            registry=live_registry,
            config=live_config,
            # Force CPU; the test runner may not have a GPU.
            gpu=None,
            gpu_device_path=None,
        )

        assert result.status is MultiServerStatus.PUBLISHED, f"{result.status}: {result.message}"
        assert result.frame_count > 0, "FFmpeg produced 0 frames"
        assert [p.status for p in result.publishers] == [PublisherStatus.PUBLISHED]
        decoded = decode_bif(canonical.parent / f"{canonical.stem}-320-5.bif")
        # Synthetic clip is 30s, frame interval 5s → ~6 frames; FFmpeg's
        # actual output count varies slightly with codec/seek precision.
        assert 4 <= decoded["image_count"] <= 8, decoded
        assert decoded["interval_ms"] == 5000
        assert decoded["size_bytes"] > 1024, "BIF suspiciously small; JPEGs should be sizable"


def _wait_for_job(job_id: str, timeout_s: float = 180):
    """The job once it has finished, however it finished."""
    from media_preview_generator.web.job_models import JobStatus
    from media_preview_generator.web.jobs import get_job_manager

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        job = get_job_manager().get_job(job_id)
        if job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
            return job
        time.sleep(0.2)
    raise AssertionError(f"job {job_id} did not finish within {timeout_s}s: {job.status}")


@pytest.fixture
def run_webhook_job(make_webhook_app):
    """Post a path webhook to an app with these servers, run its Job on one CPU worker and wait for it.

    Returns the finished Job and each server's status for the file, by server id.
    """

    def run(servers: list[dict], canonical: Path, url: str = "/api/webhooks/incoming"):
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        app = make_webhook_app(*servers)
        settings = get_settings_manager()
        settings.set("webhook_delay", 0)
        settings.set("cpu_threads", 1)
        settings.set("gpu_config", [])

        response = post_webhook(app, {"path": str(canonical), "trigger": "file_added"}, url=url)
        assert response.status_code == 202, response.get_data(as_text=True)
        job = _wait_for_job(response.get_json()["job_id"])

        [row] = get_job_manager().get_file_results(job.id)
        assert row["file"] == str(canonical), row
        return job, {server["id"]: server["status"] for server in row["servers"]}

    return run


@pytest.mark.integration
class TestWebhookToPublishedFile:
    """The whole chain, one live server type at a time."""

    def test_emby_gets_its_sidecar(self, emby_credentials, media_root, run_webhook_job):
        from media_preview_generator.web.job_models import JobStatus

        canonical = movie_path(media_root)

        job, statuses = run_webhook_job([emby_server(emby_credentials, media_root)], canonical)

        assert job.status is JobStatus.COMPLETED, job.error
        assert statuses == {"emby-int-1": "published"}
        assert decode_bif(canonical.parent / f"{canonical.stem}-320-5.bif")["interval_ms"] == 5000

    def test_per_server_url_publishes_to_that_server_only(
        self, emby_credentials, jellyfin_credentials, media_root, run_webhook_job
    ):
        """Emby and Jellyfin both own the file; the Job from Jellyfin's URL must keep that pin."""
        from media_preview_generator.web.job_models import JobStatus

        canonical = movie_path(media_root)
        servers = [emby_server(emby_credentials, media_root), jellyfin_server(jellyfin_credentials, media_root)]

        job, statuses = run_webhook_job(servers, canonical, url="/api/webhooks/server/jf-int-1")

        assert job.status is JobStatus.COMPLETED, job.error
        assert statuses == {"jf-int-1": "published"}
        assert (JellyfinTrickplayAdapter.trickplay_dir(str(canonical)) / "320 - 10x10" / "0.jpg").exists()
        assert not (canonical.parent / f"{canonical.stem}-320-5.bif").exists()

    @pytest.mark.real_plex_server
    def test_plex_gets_its_bundle(self, plex_credentials, media_root, tmp_path, run_webhook_job):
        from media_preview_generator.web.job_models import JobStatus

        plex_config = tmp_path / "plex_config"
        # The Job refuses a Plex config folder without Plex's Media folder.
        (plex_config / "Media" / "localhost").mkdir(parents=True)

        job, statuses = run_webhook_job(
            [plex_server(plex_credentials, media_root, plex_config)], movie_path(media_root)
        )

        assert job.status is JobStatus.COMPLETED, job.error
        assert statuses == {"plex-int-1": "published"}
        [bundle_bif] = plex_config.rglob("index-sd.bif")
        assert decode_bif(bundle_bif)["interval_ms"] == 5000


@pytest.mark.integration
class TestEmbyWebhookByItemId:
    def test_emby_native_webhook_resolves_item_id_and_queues_a_job(
        self, emby_credentials, media_root, make_webhook_app
    ):
        """An Emby-shaped webhook (with ItemId, no path) is resolved to a path and queued as a Job.

        The router calls back to Emby to translate item id → path, which
        exercises the item-id-only webhook flow against a real Emby server.
        """
        app = make_webhook_app(emby_server(emby_credentials, media_root))
        movie = find_movie(emby_credentials["EMBY_URL"], emby_credentials["EMBY_ACCESS_TOKEN"], "H264")

        response = post_webhook(
            app,
            {
                # Emby Webhooks-plugin shape (Plex-format-compatible).
                "Event": "library.new",
                "Item": {"Id": movie["Id"]},
                "Server": {"Id": emby_credentials["EMBY_SERVER_ID"]},
            },
        )

        assert_webhook_queued(response, "emby", movie["Path"].replace("/em-media", str(media_root), 1), sent_path=False)
