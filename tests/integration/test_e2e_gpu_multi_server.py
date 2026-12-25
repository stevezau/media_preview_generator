"""End-to-end test: GPU FFmpeg + multi-publisher fan-out.

The whole headline of this tool is GPU-accelerated thumbnail generation.
Every existing integration test runs CPU FFmpeg. This test exercises
the real GPU pipeline (NVENC/CUDA on the SSH host's NVIDIA TITAN RTX)
combined with the multi-server fan-out.

Marker-gated (``@pytest.mark.gpu``) so CI workers without NVIDIA hardware
skip cleanly. Run locally with::

    pytest -m gpu --no-cov -o addopts='' tests/integration/test_e2e_gpu_multi_server.py

What the test verifies:

* Real CUDA/NVENC FFmpeg invocation — the ``ffmpeg_calls`` fixture records
  the generate_images call args; we assert ``gpu`` was non-None
  (CPU path passes None).
* All three publishers (Emby + Plex + Jellyfin) land their format.
* Emby + Plex BIFs are byte-identical — confirms 1 FFmpeg pass fed
  both, even on the GPU path.
"""

from __future__ import annotations

import struct

import pytest

from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
from media_preview_generator.processing.multi_server import (
    MultiServerStatus,
    PublisherStatus,
    process_canonical_path,
)
from media_preview_generator.servers import ServerRegistry
from tests.integration.conftest import BIF_MAGIC, emby_server, jellyfin_server, movie_path, plex_server


def _has_nvidia_gpu() -> tuple[str, str] | None:
    """Return ``(gpu_type, gpu_device)`` for the first NVIDIA GPU, or None."""
    try:
        from media_preview_generator.gpu.detect import detect_all_gpus

        for gpu_type, gpu_device, _info in detect_all_gpus():
            if gpu_type == "NVIDIA":
                return gpu_type, gpu_device
    except Exception:
        return None
    return None


@pytest.fixture
def gpu_config(plex_legacy_config):
    plex_legacy_config.gpu_threads = 1
    plex_legacy_config.cpu_threads = 0
    return plex_legacy_config


@pytest.fixture
def gpu_three_server_registry(emby_credentials, plex_credentials, jellyfin_credentials, gpu_config, media_root):
    return ServerRegistry.from_settings(
        [
            emby_server(emby_credentials, media_root),
            plex_server(plex_credentials, media_root, gpu_config.plex_config_folder),
            jellyfin_server(jellyfin_credentials, media_root),
        ]
    )


@pytest.mark.integration
@pytest.mark.gpu
@pytest.mark.real_plex_server
@pytest.mark.real_gpu_detection
@pytest.mark.slow
class TestGpuMultiPublisher:
    """Real NVENC/CUDA FFmpeg + 3-server fan-out."""

    def test_gpu_pipeline_publishes_to_all_three_servers(
        self,
        gpu_three_server_registry,
        gpu_config,
        media_root,
        ffmpeg_calls,
    ):
        gpu = _has_nvidia_gpu()
        if gpu is None:
            pytest.skip("No NVIDIA GPU detected on this host")
        gpu_type, gpu_device = gpu

        canonical = movie_path(media_root)
        emby_sidecar = canonical.parent / f"{canonical.stem}-320-5.bif"
        trickplay_dir = JellyfinTrickplayAdapter.trickplay_dir(str(canonical))

        result = process_canonical_path(
            canonical_path=str(canonical),
            registry=gpu_three_server_registry,
            config=gpu_config,
            gpu=gpu_type,
            gpu_device_path=gpu_device,
        )

        assert result.status is MultiServerStatus.PUBLISHED, result.message

        publisher_statuses = {p.adapter_name: p.status for p in result.publishers}
        assert publisher_statuses == {
            "emby_sidecar": PublisherStatus.PUBLISHED,
            "plex_bundle": PublisherStatus.PUBLISHED,
            "jellyfin_trickplay": PublisherStatus.PUBLISHED,
        }, publisher_statuses

        # GPU was actually used — generate_images(media, tmp, gpu, gpu_device, ...) got the
        # GPU type + device path we passed in (not None).
        assert len(ffmpeg_calls) == 1, f"Expected exactly 1 FFmpeg pass across 3 publishers, got {len(ffmpeg_calls)}"
        assert ffmpeg_calls[0][2:4] == (gpu_type, gpu_device)

        # All three formats land.
        plex_publisher = next(p for p in result.publishers if p.adapter_name == "plex_bundle")
        plex_bif = plex_publisher.output_paths[0]

        assert emby_sidecar.read_bytes()[:8] == BIF_MAGIC
        assert plex_bif.read_bytes()[:8] == BIF_MAGIC
        assert (trickplay_dir / "320 - 10x10" / "0.jpg").exists()

        # Frame count agrees across Emby + Plex BIFs (both fed from
        # the same FFmpeg pass).
        emby_count = struct.unpack("<I", emby_sidecar.read_bytes()[12:16])[0]
        plex_count = struct.unpack("<I", plex_bif.read_bytes()[12:16])[0]
        assert emby_count == plex_count, (
            f"Frame count mismatch: emby={emby_count}, plex={plex_count} — different FFmpeg passes?"
        )
        # And in fact byte-identical.
        assert emby_sidecar.read_bytes() == plex_bif.read_bytes(), "Emby and Plex BIFs differ — multiple FFmpeg passes?"
