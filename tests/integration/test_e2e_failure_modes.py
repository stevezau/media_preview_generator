"""End-to-end failure-mode tests against live filesystem semantics.

A sidecar folder that can't be written and a source file that can't be read become a clean FAILED result,
not a crash. The unit tests in ``tests/processing/test_multi_server.py::TestPublisherFailureModes`` mock the
underlying I/O; these do the real chmod.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from media_preview_generator.servers import ServerRegistry
from tests.helpers.skips import posix_not_root
from tests.integration.conftest import emby_server, movie_path

pytestmark = [
    pytest.mark.integration,
    posix_not_root,
]


@pytest.fixture
def movie_copy(media_root: Path, tmp_path: Path):
    """A copy of the movie in its own library root; modes are restored so ``tmp_path`` can be removed."""
    source = movie_path(media_root)
    target = movie_path(tmp_path / "copy")
    target.parent.mkdir(parents=True)
    shutil.copyfile(source, target)
    yield target
    target.parent.chmod(0o755)
    target.chmod(0o644)


def _dispatch(emby_credentials, local_root: Path, canonical: Path, config):
    return process_canonical_path(
        canonical_path=str(canonical),
        registry=ServerRegistry.from_settings([emby_server(emby_credentials, local_root)]),
        config=config,
        gpu=None,
        gpu_device_path=None,
    )


class TestReadOnlyMediaDir:
    """A read-only media directory → publisher returns FAILED, no crash."""

    def test_eacces_on_sidecar_write_returns_failed(self, emby_credentials, movie_copy, tmp_path, live_config):
        movie_copy.parent.chmod(0o555)

        result = _dispatch(emby_credentials, tmp_path / "copy", movie_copy, live_config)

        assert result.status is MultiServerStatus.FAILED, result.message
        assert result.publishers[0].status is PublisherStatus.FAILED
        sidecar = movie_copy.parent / f"{movie_copy.stem}-320-5.bif"
        assert not sidecar.exists(), "publisher left a partial output despite EACCES"


class TestUnreadableSourceFile:
    """Source file is mode 000 — generate_images can't open it."""

    def test_unreadable_source_returns_failed(self, emby_credentials, movie_copy, tmp_path, live_config):
        """Different from "source missing": the file is there and FFmpeg can't open it."""
        movie_copy.chmod(0o000)

        result = _dispatch(emby_credentials, tmp_path / "copy", movie_copy, live_config)

        assert result.status is MultiServerStatus.FAILED, result.message
        assert result.message.startswith("Frame generation failed"), result.message
