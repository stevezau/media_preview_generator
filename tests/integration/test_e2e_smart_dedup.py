"""End-to-end smart-dedup tests against live containers.

The journal feature exists for one specific real-world scenario:

* Sonarr finishes importing a file → fires its webhook ~immediately →
  we run FFmpeg, fan out to all servers.
* Plex's own scheduled library scan picks up the file ~30 minutes
  later → its webhook fires → we get the SAME canonical path again.
* The frame cache (1-hour TTL by default) has expired by then.
* But the outputs are still on disk.

Without the journal: we'd extract frames again (wasted FFmpeg work)
and the per-publisher skip-if-exists would then catch the no-op.

With the journal: the pre-FFmpeg short-circuit notices outputs exist
AND match the source's mtime+size, and skips frame extraction
entirely. Whole call takes milliseconds.

If the source file is REPLACED (Sonarr quality upgrade, manual swap),
the mtime+size mismatch forces a regenerate even though the outputs
still exist.
"""

from __future__ import annotations

import os
import time

import pytest

from media_preview_generator.output.journal import _meta_path_for
from media_preview_generator.processing.frame_cache import reset_frame_cache
from media_preview_generator.processing.multi_server import (
    MultiServerStatus,
    PublisherStatus,
    process_canonical_path,
)
from media_preview_generator.servers import ServerRegistry
from tests.integration.conftest import emby_server, movie_path, plex_server


@pytest.fixture
def dedup_registry(emby_credentials, plex_credentials, plex_legacy_config, media_root):
    return ServerRegistry.from_settings(
        [
            emby_server(emby_credentials, media_root),
            plex_server(plex_credentials, media_root, plex_legacy_config.plex_config_folder),
        ]
    )


@pytest.fixture
def emby_sidecar(media_root):
    canonical = movie_path(media_root)
    return canonical.parent / f"{canonical.stem}-320-5.bif"


@pytest.fixture
def dispatch(dedup_registry, plex_legacy_config, media_root):
    """Dispatch the H264 movie to Emby and Plex."""

    def run(**kwargs):
        return process_canonical_path(
            canonical_path=str(movie_path(media_root)),
            registry=dedup_registry,
            config=plex_legacy_config,
            gpu=None,
            gpu_device_path=None,
            **kwargs,
        )

    return run


@pytest.mark.integration
@pytest.mark.real_plex_server
class TestLateWebhookFollowsSonarr:
    """Sonarr → fan-out → cache TTL expires → Plex's late webhook arrives → no FFmpeg."""

    def test_late_webhook_skips_ffmpeg_when_outputs_match_source(self, dispatch, emby_sidecar, ffmpeg_calls):
        """Headline test for the smart-dedup feature.

        Simulates:
        1. Sonarr webhook fires → FFmpeg runs, .meta journals stamped.
        2. Time passes — frame cache TTL expires (we force-evict it).
        3. Plex's slow-arriving webhook fires for the same file →
           journal short-circuit kicks in → 0 FFmpeg calls.
        """
        first = dispatch()
        assert first.status is MultiServerStatus.PUBLISHED, first.message
        plex_bif = next(p for p in first.publishers if p.adapter_name == "plex_bundle").output_paths[0]
        assert _meta_path_for(emby_sidecar).exists(), "Emby BIF .meta should be stamped after publish"
        # Plex bundles are content-addressed and carry no .meta (output/journal.py).
        assert not _meta_path_for(plex_bif).exists(), "Plex bundle BIFs carry no .meta"
        assert len(ffmpeg_calls) == 1

        # Reset so the next call rebuilds the cache: equivalent to the TTL having expired in production.
        reset_frame_cache()

        second = dispatch()
        assert len(ffmpeg_calls) == 1, f"Pre-FFmpeg short-circuit didn't fire — FFmpeg ran {len(ffmpeg_calls)} times"
        assert second.status is MultiServerStatus.SKIPPED, second.message
        for p in second.publishers:
            assert p.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS, (
                f"{p.adapter_name}: expected SKIPPED_OUTPUT_EXISTS, got {p.status}"
            )


@pytest.mark.integration
@pytest.mark.real_plex_server
class TestSourceReplacedRegens:
    """Sonarr "quality upgrade" replaces the source → mtime+size mismatch → regen."""

    def test_replaced_source_forces_regen_even_when_outputs_exist(
        self, dispatch, emby_sidecar, media_root, ffmpeg_calls
    ):
        """The source-changed branch of the journal: fingerprint mismatch → regen."""
        source = movie_path(media_root)
        original_bytes = source.read_bytes()
        original_mtime = source.stat().st_mtime
        try:
            assert dispatch().status is MultiServerStatus.PUBLISHED
            assert _meta_path_for(emby_sidecar).exists()
            assert len(ffmpeg_calls) == 1

            # Simulate a Sonarr quality upgrade: size differs and mtime advances.
            with source.open("ab") as f:
                f.write(b"\x00" * 1024)
            time.sleep(1.1)  # ensure mtime granularity catches up
            source.touch()
            reset_frame_cache()

            second = dispatch()
            assert len(ffmpeg_calls) == 2, (
                f"Source replaced — FFmpeg should have re-run; saw {len(ffmpeg_calls)} call(s)"
            )
            assert second.status is MultiServerStatus.PUBLISHED, second.message
            for p in second.publishers:
                assert p.status is PublisherStatus.PUBLISHED, (
                    f"{p.adapter_name} did not re-publish despite source change: {p.status}"
                )
        finally:
            # Other tests share the fixture.
            source.write_bytes(original_bytes)
            os.utime(source, (original_mtime, original_mtime))


@pytest.mark.integration
@pytest.mark.real_plex_server
class TestRegenerateIgnoresJournal:
    """Force-regenerate ignores the journal and stamps it again."""

    def test_regenerate_runs_ffmpeg_even_when_journal_says_fresh(self, dispatch, emby_sidecar, ffmpeg_calls):
        assert dispatch().status is MultiServerStatus.PUBLISHED
        assert _meta_path_for(emby_sidecar).exists()
        assert len(ffmpeg_calls) == 1
        reset_frame_cache()

        second = dispatch(regenerate=True)

        assert len(ffmpeg_calls) == 2, "regenerate=True should bypass the journal short-circuit"
        assert second.status is MultiServerStatus.PUBLISHED
        assert _meta_path_for(emby_sidecar).exists()  # still stamped after re-publish
