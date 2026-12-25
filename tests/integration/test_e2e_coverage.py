"""Coverage scenarios that go beyond the headline three-server fan-out.

* TV show paths (``Show/Season X/SxxExx.mkv``) and the HEVC, VP9 and AV1 source codecs.
* Force-regenerate flag actually re-runs FFmpeg.
* Two Plex servers configured simultaneously (multi-instance support
  from issue #215 — schema supports it; this test proves it works).
"""

from __future__ import annotations

import pytest

from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from media_preview_generator.servers import ServerRegistry
from tests.integration.conftest import decode_bif, emby_server, movie_path, plex_server

_SOURCES = {
    "tv-episode": "TV Shows/Test Show/Season 01/Test Show - S01E01 - Pilot.mkv",
    "hevc": "Movies/Test Movie HEVC (2024)/Test Movie HEVC (2024).mkv",
    "vp9": "Movies/Test Movie VP9 (2024)/Test Movie VP9 (2024).mkv",
    "av1": "Movies/Test Movie AV1 (2024)/Test Movie AV1 (2024).mkv",
}


def _emby_registry(emby_credentials, media_root):
    return ServerRegistry.from_settings([emby_server(emby_credentials, media_root, folders=("Movies", "TV Shows"))])


@pytest.mark.integration
class TestSourceLayoutsAndCodecs:
    """``Show/Season X/SxxExx.mkv`` is the canonical Sonarr layout; each codec takes its own decode path."""

    @pytest.mark.parametrize("source", _SOURCES.values(), ids=_SOURCES.keys())
    def test_source_publishes_one_frame_per_interval(self, emby_credentials, media_root, live_config, source):
        canonical = media_root / source
        sidecar = canonical.parent / f"{canonical.stem}-320-5.bif"

        result = process_canonical_path(
            canonical_path=str(canonical),
            registry=_emby_registry(emby_credentials, media_root),
            config=live_config,
            gpu=None,
            gpu_device_path=None,
        )

        assert result.status is MultiServerStatus.PUBLISHED, result.message
        decoded = decode_bif(sidecar)
        assert decoded["interval_ms"] == 5000
        # A 30 s clip at one frame every 5 s: 0, 5, ... 30.
        assert decoded["image_count"] == 7


@pytest.mark.integration
class TestForceRegenerate:
    """``regenerate=True`` ignores the journal and re-runs FFmpeg."""

    def test_regenerate_runs_ffmpeg_even_with_fresh_outputs(
        self, emby_credentials, media_root, live_config, ffmpeg_calls
    ):
        from media_preview_generator.processing.frame_cache import reset_frame_cache

        canonical = str(movie_path(media_root))
        registry = _emby_registry(emby_credentials, media_root)

        def dispatch(**kwargs):
            return process_canonical_path(
                canonical_path=canonical,
                registry=registry,
                config=live_config,
                gpu=None,
                gpu_device_path=None,
                **kwargs,
            )

        # Initial publish stamps the journal.
        assert dispatch().status is MultiServerStatus.PUBLISHED
        assert len(ffmpeg_calls) == 1

        # Reset the singleton so the cache is "expired" — without
        # regenerate=True, the journal short-circuit would now skip FFmpeg.
        reset_frame_cache()

        assert dispatch(regenerate=True).status is MultiServerStatus.PUBLISHED
        assert len(ffmpeg_calls) == 2, "regenerate=True must bypass the journal short-circuit"


@pytest.mark.integration
@pytest.mark.real_plex_server
class TestTwoPlexServersSameMedia:
    """Two Plex servers in the registry, both configured for the same media.

    The schema supports ``len(media_servers) > 1`` and the path-centric
    pipeline naturally fans out. This test exists to lock in the
    multi-Plex case requested in issue #215.
    """

    def test_two_plex_both_publish(self, plex_credentials, media_root, plex_legacy_config, tmp_path):
        # Two Plex configs pointing at the same backing server (CI has
        # one Plex container) but with distinct ids and distinct
        # plex_config_folder mounts. The publisher fans out to both.
        folders = {server_id: tmp_path / server_id for server_id in ("plex-a", "plex-b")}
        for folder in folders.values():
            (folder / "Media" / "localhost").mkdir(parents=True)
        registry = ServerRegistry.from_settings(
            [
                plex_server(
                    plex_credentials,
                    media_root,
                    folder,
                    id=server_id,
                    name=server_id,
                    server_identity=f"{plex_credentials['PLEX_SERVER_ID']}-{server_id}",
                )
                for server_id, folder in folders.items()
            ]
        )

        result = process_canonical_path(
            canonical_path=str(movie_path(media_root)),
            registry=registry,
            config=plex_legacy_config,
            gpu=None,
            gpu_device_path=None,
        )

        assert result.status is MultiServerStatus.PUBLISHED, result.message
        published = {p.server_id: p for p in result.publishers if p.adapter_name == "plex_bundle"}
        assert set(published) == set(folders), list(published)
        for server_id, folder in folders.items():
            assert published[server_id].status is PublisherStatus.PUBLISHED
            # Each wrote into its own config folder.
            assert published[server_id].output_paths[0].is_relative_to(folder)
