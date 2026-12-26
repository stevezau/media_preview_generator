"""End-to-end coverage for non-trivial real video formats.

The basic synthetic clips in ``tests/integration/media/`` are 720p
H.264 / 1080p HEVC, both 8-bit. Real users push 4K HDR (BT.2020,
10-bit, PQ transfer) through the pipeline. This file verifies the
pipeline handles such content without crashing — the BIF lands and
parses cleanly.
"""

from __future__ import annotations

import pytest

from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from tests.integration.conftest import decode_bif


@pytest.mark.integration
class TestHdr4kRealVideo:
    """Real 4K HDR clip → tonemap → real BIF.

    Skipped when the test fixture isn't generated.
    """

    def test_4k_hdr_clip_produces_valid_bif(self, live_registry, media_root, live_config):
        canonical_path = media_root / "Movies" / "Test 4K HDR (2024)" / "Test 4K HDR (2024).mkv"
        if not canonical_path.exists():
            pytest.skip(
                f"4K HDR fixture not generated. Run: "
                f"ffmpeg -f lavfi -i testsrc2=size=3840x2160:rate=24:duration=15 "
                f"-c:v libx265 -pix_fmt yuv420p10le "
                f"-x265-params 'colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc' "
                f'"{canonical_path}"'
            )

        sidecar = canonical_path.parent / f"{canonical_path.stem}-320-5.bif"

        result = process_canonical_path(
            canonical_path=str(canonical_path),
            registry=live_registry,
            config=live_config,
            gpu=None,
            gpu_device_path=None,
        )
        assert result.status is MultiServerStatus.PUBLISHED, result.message
        published = next(p for p in result.publishers if p.status is PublisherStatus.PUBLISHED)
        assert published.adapter_name == "emby_sidecar"

        decoded = decode_bif(sidecar)
        # 15-second clip @ every 5s = ~3 frames.
        assert decoded["image_count"] >= 2, decoded
        assert decoded["interval_ms"] == 5000

        # The first frame should be a real JPEG of size > 0.
        assert decoded["size_bytes"] > 1024
