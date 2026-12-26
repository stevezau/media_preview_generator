"""Tests for trigger_refresh(deleted_paths=...) — Jellyfin / Emby / Plex.

When Radarr/Sonarr's Download webhook is an upgrade, the deletedFiles[]
list flows into trigger_refresh as ``deleted_paths``. Each path fans out
through ``_trigger_path_deleted`` so the server drops its stale library
entry instead of waiting for filesystem-monitor / scheduled-scan to
notice the deletion.

Boundary kwargs assertion (per .claude/rules/testing.md): inspect the
exact body POSTed for each deleted candidate so a regression that drops
the ``UpdateType:"Deleted"`` field would fail the test.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.servers.base import ServerNoAnswerError
from media_preview_generator.servers.emby import EmbyServer
from media_preview_generator.servers.jellyfin import JellyfinServer
from tests.helpers.media_servers import emby_server, jellyfin_server, plex_server

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


_jelly = jellyfin_server
_emby = emby_server
_plex = plex_server


def _ok():
    """A 2xx response that .raise_for_status() won't blow up on."""
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.status_code = 204
    resp.text = ""
    return resp


# ---------------------------------------------------------------------------
# Jellyfin
# ---------------------------------------------------------------------------


class TestJellyfinDeletedPaths:
    def test_posts_UpdateType_Deleted_to_Library_Media_Updated(self):
        jelly = _jelly()
        with patch.object(JellyfinServer, "_request", return_value=_ok()) as req:
            jelly.trigger_refresh(
                item_id=None,
                remote_path=None,
                deleted_paths=["/movies/X/OLD.mkv"],
            )

        # Exactly one POST: the deletion nudge.
        assert req.call_count == 1
        call = req.call_args_list[0]
        assert call.args == ("POST", "/Library/Media/Updated")
        body = call.kwargs.get("json_body") or {}
        assert body == {"Updates": [{"Path": "/movies/X/OLD.mkv", "UpdateType": "Deleted"}]}

    def test_combines_with_remote_path_refresh(self):
        """new path → 'Created' nudge; old path → 'Deleted' nudge — both fire."""
        jelly = _jelly()
        with patch.object(JellyfinServer, "_request", return_value=_ok()) as req:
            jelly.trigger_refresh(
                item_id=None,
                remote_path="/movies/X/NEW.mkv",
                deleted_paths=["/movies/X/OLD.mkv"],
            )

        assert req.call_count == 2
        # Order: remote_path scan first, then deletion nudge.
        first_body = req.call_args_list[0].kwargs.get("json_body") or {}
        second_body = req.call_args_list[1].kwargs.get("json_body") or {}
        assert first_body["Updates"][0]["UpdateType"] == "Created"
        assert first_body["Updates"][0]["Path"] == "/movies/X/NEW.mkv"
        assert second_body["Updates"][0]["UpdateType"] == "Deleted"
        assert second_body["Updates"][0]["Path"] == "/movies/X/OLD.mkv"

    def test_multiple_deleted_paths_fan_out(self):
        jelly = _jelly()
        with patch.object(JellyfinServer, "_request", return_value=_ok()) as req:
            jelly.trigger_refresh(
                item_id=None,
                remote_path=None,
                deleted_paths=["/x/A.mkv", "/x/B.mkv"],
            )

        assert req.call_count == 2
        assert req.call_args_list[0].kwargs["json_body"]["Updates"][0]["Path"] == "/x/A.mkv"
        assert req.call_args_list[1].kwargs["json_body"]["Updates"][0]["Path"] == "/x/B.mkv"

    def test_empty_deleted_paths_is_noop(self):
        jelly = _jelly()
        with patch.object(JellyfinServer, "_request", return_value=_ok()) as req:
            jelly.trigger_refresh(item_id=None, remote_path=None, deleted_paths=[])
        assert req.call_count == 0

    def test_none_deleted_paths_is_noop(self):
        jelly = _jelly()
        with patch.object(JellyfinServer, "_request", return_value=_ok()) as req:
            jelly.trigger_refresh(item_id=None, remote_path=None, deleted_paths=None)
        assert req.call_count == 0

    def test_failure_on_one_deletion_doesnt_block_others(self):
        """A single 5xx on path A doesn't suppress the nudge for path B."""
        jelly = _jelly()
        good = _ok()
        bad = MagicMock()
        bad.raise_for_status.side_effect = RuntimeError("transient 503")
        bad.status_code = 503
        bad.text = "boom"

        # First call (path A) fails, second (path B) succeeds.
        with patch.object(JellyfinServer, "_request", side_effect=[bad, good]) as req:
            jelly.trigger_refresh(
                item_id=None,
                remote_path=None,
                deleted_paths=["/x/A.mkv", "/x/B.mkv"],
            )
        assert req.call_count == 2  # B was attempted despite A's failure


class TestDeletedPathNotificationDedup:
    """A webhook batch hands the job-wide deletedFiles[] list to every imported item, so without this each deletion
    would be announced once per file (hundreds of thousands of POSTs on a large batch). The adapter is rebuilt per
    job, so each path is announced at most once across a job's items."""

    def test_same_paths_announced_once_across_repeated_calls(self):
        jelly = _jelly()
        with patch.object(JellyfinServer, "_request", return_value=_ok()) as req:
            # Simulate 3 imported items each forwarding the same job-wide list.
            for _ in range(3):
                jelly.trigger_refresh(item_id=None, remote_path=None, deleted_paths=["/x/A.mkv", "/x/B.mkv"])
        # 2 unique paths → 2 POSTs total, NOT 6.
        assert req.call_count == 2
        posted = sorted(c.kwargs["json_body"]["Updates"][0]["Path"] for c in req.call_args_list)
        assert posted == ["/x/A.mkv", "/x/B.mkv"]

    def test_dedup_is_per_adapter_instance_not_global(self):
        """The guard must be job-scoped, not a global suppression that would
        stop a *later* job from re-announcing the same path. Two fresh adapters
        (two job-runs) each announce once → 2 total, not 1."""
        with patch.object(EmbyServer, "_request", return_value=_ok()) as req:
            _emby().trigger_refresh(item_id=None, remote_path=None, deleted_paths=["/x/A.mkv"])
            _emby().trigger_refresh(item_id=None, remote_path=None, deleted_paths=["/x/A.mkv"])
        assert req.call_count == 2


# ---------------------------------------------------------------------------
# Emby
# ---------------------------------------------------------------------------


class TestEmbyDeletedPaths:
    def test_posts_UpdateType_Deleted(self):
        emby = _emby()
        with patch.object(EmbyServer, "_request", return_value=_ok()) as req:
            emby.trigger_refresh(
                item_id=None,
                remote_path=None,
                deleted_paths=["/movies/X/OLD.mkv"],
            )

        assert req.call_count == 1
        assert req.call_args_list[0].args == ("POST", "/Library/Media/Updated")
        body = req.call_args_list[0].kwargs.get("json_body") or {}
        assert body == {"Updates": [{"Path": "/movies/X/OLD.mkv", "UpdateType": "Deleted"}]}


# ---------------------------------------------------------------------------
# A file that is still on disk
# ---------------------------------------------------------------------------


def _announced(request: MagicMock) -> list[str]:
    return [c.kwargs["json_body"]["Updates"][0]["Path"] for c in request.call_args_list]


@pytest.mark.parametrize("build", [_emby, _jelly], ids=["emby", "jellyfin"])
class TestLiveFilesAreNeverReportedDeleted:
    """Sonarr and Radarr list an overwritten file in deletedFiles for an in-place upgrade. Reporting it deleted could
    drop the library entry of a file that is there."""

    def test_a_path_that_still_exists_sends_nothing(self, build, tmp_path):
        live = tmp_path / "a.mkv"
        live.write_bytes(b"new content")
        server = build()
        with patch.object(type(server), "_request", return_value=_ok()) as req:
            server.trigger_refresh(item_id=None, remote_path=None, deleted_paths=[str(live)])

        req.assert_not_called()

    def test_a_mapped_path_that_exists_is_skipped_and_the_others_are_announced(self, build, tmp_path):
        live = tmp_path / "mount1" / "a.mkv"
        live.parent.mkdir()
        live.write_bytes(b"x")
        old = str(tmp_path / "gone" / "a.mkv")
        server = build()
        server._config.path_mappings = [
            {"remote_prefix": str(tmp_path / mount), "local_prefix": str(tmp_path / "gone")}
            for mount in ("mount1", "mount2")
        ]
        with patch.object(type(server), "_request", return_value=_ok()) as req:
            server.trigger_refresh(item_id=None, remote_path=None, deleted_paths=[old])

        announced = _announced(req)
        assert str(tmp_path / "mount2" / "a.mkv") in announced
        assert str(live) not in announced


# ---------------------------------------------------------------------------
# Plex
# ---------------------------------------------------------------------------


class TestPlexDeletedPaths:
    def test_only_the_new_path_is_scanned(self):
        """Plex has no deletion request: scanning the new path's folder is enough."""
        with patch("media_preview_generator.servers.plex_client.trigger_plex_partial_scan") as scan:
            _plex().trigger_refresh(item_id=None, remote_path="/movies/X/NEW.mkv", deleted_paths=["/movies/X/OLD.mkv"])

        scan.assert_called_once()
        assert scan.call_args.kwargs["unresolved_paths"] == ["/movies/X/NEW.mkv"]


def test_a_jellyfin_silent_a_moment_ago_is_sent_no_deletion_and_keeps_it_for_later():
    """Nothing is sent, and the path isn't marked as announced, so a later file of the job can still report it."""
    jelly = _jelly()
    with patch.object(JellyfinServer, "_request", side_effect=requests.Timeout("slow")):
        with pytest.raises(ServerNoAnswerError):
            jelly._trigger_path_refresh("/movies/X/OTHER.mkv")

    with patch.object(JellyfinServer, "_request", return_value=_ok()) as req:
        jelly.trigger_refresh(item_id=None, remote_path="/movies/X/NEW.mkv", deleted_paths=["/movies/X/OLD.mkv"])
        req.assert_not_called()

        jelly.forget_silence()
        jelly.trigger_refresh(item_id=None, remote_path=None, deleted_paths=["/movies/X/OLD.mkv"])

    assert req.call_args.kwargs["json_body"] == {"Updates": [{"Path": "/movies/X/OLD.mkv", "UpdateType": "Deleted"}]}
