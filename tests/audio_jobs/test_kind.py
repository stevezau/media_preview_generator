"""What every audio job's context says about a Plex server's database state."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from media_preview_generator.audio_jobs.kind import PlexAudioContext
from media_preview_generator.markers.publishers.base import Capability


class _Context(PlexAudioContext):
    def _create_db(self, cfg):
        db = MagicMock()
        db.file_checks.return_value = SimpleNamespace(state=Capability.NEEDS_LOCAL_DB, message="no", details={})
        return db


def test_a_server_not_checked_yet_is_unreachable():
    assert _Context(registry=None, ffmpeg="ffmpeg").state("plex-1") is Capability.UNREACHABLE


def test_the_state_is_what_the_servers_last_check_found():
    ctx = _Context(registry=None, ffmpeg="ffmpeg")
    cfg = SimpleNamespace(id="plex-1", name="Plex")

    ctx.db(cfg)

    assert ctx.state("plex-1") is Capability.NEEDS_LOCAL_DB
    assert ctx.state("plex-2") is Capability.UNREACHABLE
