"""End-to-end integration tests against a live Emby container.

Verifies the multi-server stack against a real Emby Server (started by
``docker-compose.test.yml``):

* :class:`EmbyServer` connects, authenticates, lists libraries, and
  resolves item ids → paths against the live HTTP API.
* :class:`ServerRegistry.find_owning_servers` correctly identifies
  which configured server owns a given canonical path after applying
  per-server path mappings.
* :func:`process_canonical_path` publishes a Emby-flavoured sidecar BIF
  next to the source media (frame extraction replaced by synthetic frames).
* The post-publish refresh nudge reaches the server.

Run with::

    pytest -m integration --no-cov tests/integration/test_e2e_emby.py
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from media_preview_generator.processing.multi_server import (
    _PUBLISHED_LIKE_STATUSES,
    MultiServerStatus,
    PublisherStatus,
    process_canonical_path,
)
from tests.integration.conftest import movie_path


def _populate_synthetic_frames(directory: Path, count: int) -> None:
    """Write decodable JPGs that the Emby BIF packer accepts."""
    from PIL import Image

    directory.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (320, 180), (10, 20, 30))
    for i in range(count):
        img.save(directory / f"{i:05d}.jpg", "JPEG", quality=70)


@pytest.mark.integration
class TestEmbyConnection:
    def test_resolve_item_to_remote_path(self, live_registry):
        """Item-id → server-side path lookup works against the live API."""
        server = live_registry.get("emby-int-1")
        libraries = server.list_libraries()
        movies_lib = next(lib for lib in libraries if lib.name == "Movies")
        item = next(iter(server.list_items(movies_lib.id)))

        resolved = server.resolve_item_to_remote_path(item.id)
        assert resolved == item.remote_path


@pytest.mark.integration
class TestEmbyOwnershipResolution:
    def test_canonical_path_matches_emby_library(self, live_registry, media_root):
        """find_owning_servers translates remote_paths through path_mappings."""
        matches = live_registry.find_owning_servers(str(movie_path(media_root)))

        assert len(matches) == 1
        match = matches[0]
        assert match.server_id == "emby-int-1"
        assert match.library_name == "Movies"

    def test_path_outside_library_has_no_owners(self, live_registry, tmp_path):
        """A path under no enabled library matches no server (the
        permanent-skip case)."""
        canonical = str(tmp_path / "not-in-library.mkv")
        assert live_registry.find_owning_servers(canonical) == []


@pytest.mark.integration
class TestEmbyEndToEndPublish:
    """Full pipeline: extract frames (mocked) → publish sidecar BIF → verify."""

    def test_publishes_sidecar_bif_next_to_media(self, live_registry, media_root, live_config):
        """process_canonical_path lands an Emby sidecar BIF on disk
        next to the source media file the live Emby container saw."""
        canonical = movie_path(media_root)

        # Synthetic frames: skip FFmpeg (saves a second of test runtime
        # and keeps the assertion strict — the BIF that lands is purely
        # a function of these inputs). The result has generate_images' shape.
        def _fake_generate_images(media, tmp_path_, *_a, **_kw):
            _populate_synthetic_frames(Path(tmp_path_), count=5)
            return True, 5, False, 0.1, "120x", ""

        with patch(
            "media_preview_generator.processing.multi_server.generate_images",
            side_effect=_fake_generate_images,
        ):
            result = process_canonical_path(
                canonical_path=str(canonical),
                registry=live_registry,
                config=live_config,
            )

        assert result.status is MultiServerStatus.PUBLISHED, result.message
        assert sum(p.status in _PUBLISHED_LIKE_STATUSES for p in result.publishers) == 1

        # Sidecar exists at the documented location.
        sidecar = canonical.parent / f"{canonical.stem}-320-5.bif"
        assert sidecar.exists()
        # And the publisher result references it.
        published = next(p for p in result.publishers if p.status is PublisherStatus.PUBLISHED)
        assert any(str(sidecar) == str(p) for p in published.output_paths)


@pytest.mark.integration
class TestEmbyTriggerRefresh:
    def test_trigger_refresh_reaches_emby_for_the_mapped_path(self, live_registry, media_root, monkeypatch):
        """The post-publish refresh nudge succeeds against the live server for the Emby-side path."""
        server = live_registry.get("emby-int-1")

        # trigger_refresh swallows per-path failures, so record only the calls that returned normally.
        succeeded: list[str] = []
        original = server._trigger_path_refresh

        def _record(server_view_path: str) -> None:
            original(server_view_path)
            succeeded.append(server_view_path)

        monkeypatch.setattr(server, "_trigger_path_refresh", _record)
        server.trigger_refresh(item_id=None, remote_path=str(movie_path(media_root)))

        assert succeeded, "Emby rejected the refresh nudge (see the logged warning)"
        # The unmapped path is nudged too (multi-mount installs); what matters is that the mapped one landed.
        assert any(path.startswith("/em-media/Movies/") for path in succeeded), succeeded
