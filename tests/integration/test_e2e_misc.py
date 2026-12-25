"""Frame cache TTL expiry against the live Emby container.

Set a tiny TTL, then verify a second dispatch after the TTL window does re-run FFmpeg.
"""

from __future__ import annotations

import time

import pytest

from tests.integration.conftest import movie_path


@pytest.mark.integration
@pytest.mark.slow
class TestFrameCacheTtlExpiry:
    def test_cache_entry_evicts_after_ttl(self, live_registry, media_root, live_config, ffmpeg_calls, monkeypatch):
        """Set a 1-second TTL, dispatch twice with a sleep between → FFmpeg runs twice.

        This is the inverse of the concurrent-coalescing test: that
        proves "second-and-later within TTL hit cache"; this proves
        "after TTL, cache is gone and FFmpeg re-runs".

        Uses ``monkeypatch`` on ``_read_frame_reuse_setting`` — ``get_frame_cache()``
        now live-reads the settings on every call, so an explicit
        ``ttl_seconds=1`` kwarg at construction gets overwritten on the
        next call. Patching the settings reader is the only way to
        simulate a 1-second TTL end-to-end.
        """
        from media_preview_generator.processing import frame_cache as fc
        from media_preview_generator.processing.multi_server import MultiServerStatus, process_canonical_path

        monkeypatch.setattr(fc, "_read_frame_reuse_setting", lambda: (1, 2048))
        canonical = movie_path(media_root)
        sidecar = canonical.parent / f"{canonical.stem}-320-5.bif"

        def dispatch():
            return process_canonical_path(
                canonical_path=str(canonical),
                registry=live_registry,
                config=live_config,
                gpu=None,
                gpu_device_path=None,
            )

        first = dispatch()
        assert first.status is MultiServerStatus.PUBLISHED, first.message

        # Wait for TTL to expire.
        time.sleep(2)
        # Remove the published BIF so the second dispatch isn't short-circuited by skip-if-exists.
        sidecar.unlink()

        second = dispatch()
        assert second.status is MultiServerStatus.PUBLISHED, second.message
        assert len(ffmpeg_calls) == 2, f"expected 2 FFmpeg calls (TTL expired), got {len(ffmpeg_calls)}"
