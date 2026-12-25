"""PUBLISHED_PENDING_REGISTRATION: Jellyfin with the Media Preview Bridge plugin hasn't indexed the file yet.

The preview is written but can't be registered without an item id, and the pending status is what makes the job
runner schedule a retry. Without the retry the scrubber stays blank until Jellyfin's nightly scan.

Covers Plex, Emby and Jellyfin with and without an item id, on both the publish and the already-current branch.
"""

from __future__ import annotations

import shutil
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from PIL import Image

from media_preview_generator.output.base import BifBundle
from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
from media_preview_generator.output.plex_bundle import PlexBundleAdapter
from media_preview_generator.processing import multi_server as ms
from media_preview_generator.processing import preview_publish, publish_results
from media_preview_generator.processing.preview_publish import _publish_one
from media_preview_generator.processing.publish_results import PublisherStatus
from media_preview_generator.servers import ServerRegistry
from media_preview_generator.servers import jellyfin as jellyfin_module
from media_preview_generator.servers.base import ServerNoAnswerError
from media_preview_generator.servers.emby import EmbyServer
from media_preview_generator.servers.jellyfin import JellyfinServer
from media_preview_generator.servers.plex import PlexServer
from tests.helpers.generate_images import generate_images_result
from tests.helpers.media_servers import emby_server, jellyfin_server, plex_server
from tests.helpers.multi_server import make_bif_bundle

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bundle(tmp_path) -> BifBundle:
    return make_bif_bundle(tmp_path / "Movie.mkv", tmp_path / "frames")


def _adapter(
    *, name: str = "jellyfin_trickplay", needs_meta: bool = False, content_addressed: bool = False
) -> MagicMock:
    """Mock adapter that successfully publishes. Only Plex's bundle is content-addressed."""
    a = MagicMock()
    a.name = name
    a.content_addressed = content_addressed
    a.needs_server_metadata.return_value = needs_meta
    a.compute_output_paths.return_value = []  # empty list = no skip-if-exists check
    a.publish.return_value = None
    return a


_jelly = partial(jellyfin_server, name="JellyTest")
_emby = partial(emby_server, name="EmbyTest")
_plex = partial(plex_server, name="PlexTest", token="t")


# ---------------------------------------------------------------------------
# Which servers register published output under an item id
# ---------------------------------------------------------------------------


class TestServerLooksUpItemId:
    """A server that isn't asked for an item id MUST NOT be left waiting for a registration, otherwise its retry
    chain has no way to terminate.
    """

    def test_jellyfin_with_plugin_needs_item_registration(self):
        with patch.object(JellyfinServer, "plugin_installed", return_value=True):
            assert _jelly().looks_up_item_id() is True

    def test_jellyfin_without_plugin_does_not_need_item_registration(self):
        """Without the Media Preview Bridge plugin the resolver returns
        ``None`` to avoid the 30s Pass-2 enumeration cost — so the chain
        could never resolve an id and would exhaust at attempt 5.
        """
        with patch.object(JellyfinServer, "plugin_installed", return_value=False):
            assert _jelly().looks_up_item_id() is False

    @pytest.mark.parametrize(
        ("ping", "needed"),
        [
            ({"side_effect": requests.ConnectionError("restarting")}, True),
            ({"return_value": MagicMock(status_code=503)}, True),
            ({"return_value": MagicMock(status_code=404)}, False),
        ],
        ids=["unreachable", "starting-up", "no-plugin"],
    )
    def test_an_unanswered_plugin_ping_leaves_the_file_waiting_for_registration(self, tmp_path, ping, needed):
        """Only a definite "not installed" publishes without an item id for good: nothing else would add the preview."""
        adapter = _adapter()
        adapter.compute_output_paths.return_value = [tmp_path / "Movie.trickplay" / "320 - 10x10" / "0.jpg"]

        with (
            patch.object(JellyfinServer, "_request", **ping),
            patch.object(JellyfinServer, "trigger_refresh"),
            patch.object(preview_publish, "write_meta"),
        ):
            outcome = _publish_one(_jelly(), adapter, _bundle(tmp_path), item_id=None, skip_if_exists=False)

        expected = PublisherStatus.PUBLISHED_PENDING_REGISTRATION if needed else PublisherStatus.PUBLISHED
        assert outcome.status is expected

    def test_emby_does_not_need_item_registration(self):
        """Emby's resolver hard-codes ``None`` (Sonarr/Radarr never
        carry Emby ids and the lookup is slow). Without this fix every
        chain involving Emby would exhaust at attempt 5 because the
        ``any(... PENDING_REGISTRATION ...)`` continuation condition
        was permanently true. The path-based ``/Library/Media/Updated``
        partial scan IS the registration mechanism for Emby and it
        ran successfully during publish.
        """
        assert _emby().looks_up_item_id() is False

    def test_plex_does_not_need_item_registration(self):
        # Plex inherits the base no-op _trigger_item_refresh.
        assert _plex().looks_up_item_id() is False


# ---------------------------------------------------------------------------
# Publish-success branch
# ---------------------------------------------------------------------------


class TestPublishSuccessReturnsPending:
    def test_jellyfin_publish_with_item_id_None_returns_PENDING(self, tmp_path):
        """Tiles on disk, item_id=None, plugin INSTALLED → PENDING.

        Plugin-installed Jellyfin is the one server tier where the
        resolver will actually try to look up an id on the next retry
        — so PENDING is satisfiable.
        """
        jelly = _jelly()
        adapter = _adapter()

        with (
            patch.object(JellyfinServer, "plugin_installed", return_value=True),
            patch.object(JellyfinServer, "trigger_refresh") as refresh,
        ):
            outcome = _publish_one(
                jelly,
                adapter,
                _bundle(tmp_path),
                item_id=None,
                skip_if_exists=False,
            )

        assert outcome.status is PublisherStatus.PUBLISHED_PENDING_REGISTRATION
        # tiles WERE written (publish was called).
        adapter.publish.assert_called_once()
        # trigger_refresh was called with item_id=None (the path-based
        # nudge fires; the per-item registration is skipped inside
        # trigger_refresh because item_id is None).
        refresh.assert_called_once()
        # Boundary kwargs assertion per .claude/rules/testing.md.
        call = refresh.call_args
        assert call.kwargs["item_id"] is None
        assert call.kwargs["remote_path"] == str(tmp_path / "Movie.mkv")
        assert call.kwargs.get("deleted_paths") is None

    def test_jellyfin_publish_with_item_id_returns_PUBLISHED(self, tmp_path):
        """Item id known at publish time → PUBLISHED, no PENDING."""
        jelly = _jelly()
        adapter = _adapter()

        with (
            patch.object(JellyfinServer, "register_preview", return_value=True),
            patch.object(JellyfinServer, "trigger_refresh"),
        ):
            outcome = _publish_one(
                jelly,
                adapter,
                _bundle(tmp_path),
                item_id="42",
                skip_if_exists=False,
            )

        assert outcome.status is PublisherStatus.PUBLISHED

    def test_emby_publish_with_item_id_None_returns_PUBLISHED(self, tmp_path):
        """Emby's resolver hard-codes ``None``, so PENDING here would be
        unsatisfiable: every retry would re-resolve to None, the chain
        would exhaust at attempt 5. The path-based ``/Library/Media/Updated`` partial
        scan IS the registration mechanism for Emby and ran during
        publish — return PUBLISHED, not PENDING.
        """
        emby = _emby()
        adapter = _adapter(name="emby_sidecar")

        with patch.object(EmbyServer, "trigger_refresh") as refresh:
            outcome = _publish_one(
                emby,
                adapter,
                _bundle(tmp_path),
                item_id=None,
                skip_if_exists=False,
            )

        assert outcome.status is PublisherStatus.PUBLISHED
        # The path-based scan nudge must still fire: it is how Emby learns about the new BIF.
        refresh.assert_called_once()
        assert refresh.call_args.kwargs["item_id"] is None
        assert refresh.call_args.kwargs["remote_path"] == str(tmp_path / "Movie.mkv")

    def test_off_media_jellyfin_without_item_id_is_not_in_library_and_asks_for_a_scan(self, tmp_path):
        """Off-media trickplay lives under the item's id, so without one there is nowhere to write it."""
        adapter = JellyfinTrickplayAdapter(save_with_media=False, jellyfin_config_folder=str(tmp_path / "jf"))

        with patch.object(JellyfinServer, "trigger_refresh") as refresh:
            outcome = _publish_one(_jelly(), adapter, _bundle(tmp_path), item_id=None, skip_if_exists=False)

        assert outcome.status is PublisherStatus.SKIPPED_NOT_IN_LIBRARY
        refresh.assert_called_once_with(item_id=None, remote_path=str(tmp_path / "Movie.mkv"))

    def test_deleted_paths_forwarded_to_trigger_refresh(self, tmp_path):
        """When _publish_one is called with deleted_paths, trigger_refresh
        receives them (so the deleted-path nudge fires for the right paths)."""
        jelly = _jelly()
        adapter = _adapter()

        with patch.object(JellyfinServer, "trigger_refresh") as refresh:
            _publish_one(
                jelly,
                adapter,
                _bundle(tmp_path),
                item_id="42",
                skip_if_exists=False,
                deleted_paths=["/x/old.mkv"],
            )

        call = refresh.call_args
        assert call.kwargs["deleted_paths"] == ["/x/old.mkv"]


# ---------------------------------------------------------------------------
# Skip-if-exists branch (the retry path)
# ---------------------------------------------------------------------------


class TestSkipIfExistsBranchPromotesPending:
    def test_skip_if_exists_with_item_id_None_returns_PENDING_for_jellyfin_with_plugin(self, tmp_path):
        """Outputs already on disk + item_id None + plugin INSTALLED →
        PENDING (retry's id-resolution can satisfy it)."""
        jelly = _jelly()
        # Real output path so outputs_fresh_for_source can decide skip.
        out = tmp_path / "Movie.trickplay" / "320 - 10x10" / "0.jpg"
        out.parent.mkdir(parents=True)
        out.write_bytes(b"\xff\xd8\xff")
        adapter = _adapter()
        adapter.compute_output_paths.return_value = [out]

        # Force the freshness check positive (mocked .meta would normally
        # gate this; for the test we just patch it).
        with (
            patch(
                "media_preview_generator.processing.preview_sources.outputs_fresh_for_source",
                return_value=True,
            ),
            patch.object(JellyfinServer, "plugin_installed", return_value=True),
            patch.object(JellyfinServer, "trigger_refresh") as refresh,
        ):
            outcome = _publish_one(
                jelly,
                adapter,
                _bundle(tmp_path),
                item_id=None,
                skip_if_exists=True,
            )

        assert outcome.status is PublisherStatus.PUBLISHED_PENDING_REGISTRATION
        # publish() must NOT have been called (output already exists).
        adapter.publish.assert_not_called()
        # trigger_refresh fired so the path-based nudge happened (the
        # critical bit — without it the retry would never promote).
        refresh.assert_called_once()

    def test_a_lookup_that_failed_is_not_reported_as_not_indexed_yet(self, tmp_path):
        out = tmp_path / "Movie.trickplay" / "320 - 10x10" / "0.jpg"
        out.parent.mkdir(parents=True)
        out.write_bytes(b"\xff\xd8\xff")
        adapter = _adapter()
        adapter.compute_output_paths.return_value = [out]

        with (
            patch("media_preview_generator.processing.preview_sources.outputs_fresh_for_source", return_value=True),
            patch.object(JellyfinServer, "plugin_installed", return_value=True),
            patch.object(JellyfinServer, "trigger_refresh"),
        ):
            outcome = _publish_one(
                _jelly(), adapter, _bundle(tmp_path), item_id=None, skip_if_exists=True, lookup_error="refused"
            )

        assert outcome.status is PublisherStatus.PUBLISHED_PENDING_REGISTRATION
        assert outcome.message == (
            "JellyTest already has this preview but couldn't be asked for the file (refused). It will be retried."
        )

    def test_skip_if_exists_with_item_id_None_returns_SKIPPED_OUTPUT_EXISTS_for_emby(self, tmp_path):
        """Emby's resolver hard-codes ``None`` so PENDING here would be
        unsatisfiable (retry would re-resolve to None and the chain
        would exhaust at attempt 5). The path-based scan ran during
        the original publish, so SKIPPED_OUTPUT_EXISTS is the right
        terminal state — there's nothing useful left for a retry to do.
        """
        emby = _emby()
        out = tmp_path / "Movie-320-10.bif"
        out.write_bytes(b"BIF")
        adapter = _adapter(name="emby_sidecar")
        adapter.compute_output_paths.return_value = [out]

        with (
            patch(
                "media_preview_generator.processing.preview_sources.outputs_fresh_for_source",
                return_value=True,
            ),
            patch.object(EmbyServer, "trigger_refresh") as refresh,
        ):
            outcome = _publish_one(
                emby,
                adapter,
                _bundle(tmp_path),
                item_id=None,
                skip_if_exists=True,
            )

        assert outcome.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        adapter.publish.assert_not_called()
        # Nothing was written, so Emby has nothing new to read: a full scan sends it no request per current file.
        refresh.assert_not_called()

    @pytest.mark.parametrize(
        ("server", "plugin", "deleted", "asked"),
        [
            (_emby, False, None, 0),
            (_emby, False, ["/old/Movie.mkv"], 1),
            (_jelly, False, None, 0),
            (_jelly, False, ["/old/Movie.mkv"], 1),
            (_jelly, True, None, 1),
        ],
        ids=["emby", "emby-replaced", "jellyfin", "jellyfin-replaced", "jellyfin-plugin"],
    )
    def test_which_servers_hear_about_a_current_preview(self, tmp_path, server, plugin, deleted, asked):
        """Both routes to "already current" (all servers fresh, or only this one) build the row and decide on the
        request here."""
        client = server()
        out = tmp_path / "Movie-320-10.bif"
        out.write_bytes(b"BIF")

        with (
            patch.object(JellyfinServer, "plugin_installed", return_value=plugin),
            patch.object(type(client), "trigger_refresh") as refresh,
        ):
            row = preview_publish._already_current_result(
                client, _adapter(), "42", [out], str(tmp_path / "Movie.mkv"), deleted
            )

        assert refresh.call_count == asked
        assert row.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        assert row.frame_source == "output_existed"

    def test_skip_if_exists_with_resolved_item_id_returns_SKIPPED_OUTPUT_EXISTS(self, tmp_path):
        """On a retry where the item id now resolves: skip-if-exists fires
        trigger_refresh(item_id=...) so the registration completes, then
        returns SKIPPED_OUTPUT_EXISTS (no further retry needed)."""
        jelly = _jelly()
        out = tmp_path / "Movie.trickplay" / "320 - 10x10" / "0.jpg"
        out.parent.mkdir(parents=True)
        out.write_bytes(b"\xff\xd8\xff")
        adapter = _adapter()
        adapter.compute_output_paths.return_value = [out]

        with (
            patch(
                "media_preview_generator.processing.preview_sources.outputs_fresh_for_source",
                return_value=True,
            ),
            patch.object(JellyfinServer, "plugin_installed", return_value=True),
            patch.object(JellyfinServer, "trigger_refresh") as refresh,
        ):
            outcome = _publish_one(
                jelly,
                adapter,
                _bundle(tmp_path),
                item_id="42",  # resolved this time
                skip_if_exists=True,
            )

        assert outcome.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        # trigger_refresh was called WITH the resolved item_id, so the
        # plugin-bridge + /Items/{id}/Refresh endpoints fire and the
        # tiles get registered.
        refresh.assert_called_once()
        call = refresh.call_args
        assert call.kwargs["item_id"] == "42", (
            "On retry promotion, trigger_refresh MUST receive the resolved item_id "
            "so the per-item registration calls fire — without this, tiles stay "
            "un-registered until the next library scan."
        )

    def test_skip_if_exists_for_plex_without_item_id_returns_SKIPPED_not_PENDING(self, tmp_path):
        """Plex has no per-item registration, so a current preview needs no retry."""
        out = tmp_path / "Movie.bif"
        out.write_bytes(b"BIF")
        adapter = PlexBundleAdapter(plex_config_folder=str(tmp_path / "plex"), frame_interval=10)

        with (
            patch.object(PlexBundleAdapter, "compute_output_paths", return_value=[out]),
            patch.object(PlexServer, "unshown_item", return_value=None) as unshown,
        ):
            outcome = _publish_one(_plex(), adapter, _bundle(tmp_path), item_id=None, skip_if_exists=True)

        assert outcome.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        unshown.assert_called_once_with(str(tmp_path / "Movie.mkv"), None)


# ---------------------------------------------------------------------------
# The all-current fast path
# ---------------------------------------------------------------------------


class TestAllFreshFastPathRegistrationRetry:
    """When every preview is current, ``process_canonical_path`` builds the rows itself: they must still report
    pending for an unindexed file and register it once the id resolves, or the retry chain ends unregistered."""

    def test_fast_path_returns_PENDING_for_jellyfin_with_unresolved_item_id(self, tmp_path, mock_config):
        """All-fresh fast path with Jellyfin + item_id=None → PENDING (not SKIPPED).

        End-to-end via process_canonical_path so the real fast-path
        code path is exercised.
        """
        from media_preview_generator.output.journal import write_meta
        from media_preview_generator.processing.multi_server import process_canonical_path
        from media_preview_generator.processing.publish_results import MultiServerStatus
        from media_preview_generator.servers import ServerRegistry
        from media_preview_generator.servers.jellyfin import JellyfinServer

        media_dir = tmp_path / "Movie (2024)"
        media_dir.mkdir()
        live_mkv = media_dir / "Movie (2024) -REL.mkv"
        live_mkv.write_bytes(b"fake")
        # Pre-existing trickplay tile + journal so outputs_fresh_for_source returns True.
        sheet = media_dir / "Movie (2024) -REL.trickplay" / "320 - 10x10" / "0.jpg"
        sheet.parent.mkdir(parents=True)
        sheet.write_bytes(b"\xff\xd8\xff")
        write_meta([sheet], str(live_mkv), publisher="jellyfin_trickplay")

        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "JellyTest",
                    "enabled": True,
                    "url": "http://jelly:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": [str(tmp_path)],
                            "enabled": True,
                        }
                    ],
                    "exclude_paths": [],
                    "output": {"adapter": "jellyfin_trickplay", "frame_interval": 10},
                }
            ],
        )

        from unittest.mock import patch as _patch

        with (
            _patch.object(JellyfinServer, "trigger_refresh") as refresh_mock,
            _patch.object(JellyfinServer, "find_item_id", return_value=None),
            # Plugin-installed Jellyfin is the only Jellyfin tier where the
            # resolver attempts a lookup → it's the only tier where the
            # discriminator returns True → PENDING is satisfiable here.
            _patch.object(JellyfinServer, "plugin_installed", return_value=True),
        ):
            result = process_canonical_path(
                canonical_path=str(live_mkv),
                registry=registry,
                config=mock_config,
            )

        # Aggregate status reflects PENDING (treated as published-shaped).
        assert result.status is MultiServerStatus.PUBLISHED
        # Per-publisher: PENDING, NOT SKIPPED_OUTPUT_EXISTS.
        assert len(result.publishers) == 1
        assert result.publishers[0].status is PublisherStatus.PUBLISHED_PENDING_REGISTRATION, (
            "Fast path with item_id=None on a registration-tier server MUST return "
            "PENDING_REGISTRATION so the retry queue re-arms — not SKIPPED_OUTPUT_EXISTS, "
            "which would silently mark the retry chain complete while the trickplay row "
            "never gets registered with Jellyfin."
        )
        # trigger_refresh fired so the registration call chain runs
        # (item_id may resolve on a future retry; this attempt was None).
        refresh_mock.assert_called_once()
        call = refresh_mock.call_args
        assert call.kwargs["item_id"] is None
        assert call.kwargs["remote_path"] == str(live_mkv)

    def test_fast_path_promotes_to_PUBLISHED_when_item_id_now_resolves(self, tmp_path, mock_config):
        """On a follow-up retry where item_id NOW resolves, fast path
        fires trigger_refresh with the resolved id (so the plugin-bridge
        + /Items/{id}/Refresh actually run) and returns SKIPPED_OUTPUT_EXISTS
        (no further retry needed)."""
        from media_preview_generator.output.journal import write_meta
        from media_preview_generator.processing.multi_server import (
            process_canonical_path,
        )
        from media_preview_generator.servers import ServerRegistry
        from media_preview_generator.servers.jellyfin import JellyfinServer

        media_dir = tmp_path / "Movie (2024)"
        media_dir.mkdir()
        live_mkv = media_dir / "Movie (2024).mkv"
        live_mkv.write_bytes(b"fake")
        sheet = media_dir / "Movie (2024).trickplay" / "320 - 10x10" / "0.jpg"
        sheet.parent.mkdir(parents=True)
        sheet.write_bytes(b"\xff\xd8\xff")
        write_meta([sheet], str(live_mkv), publisher="jellyfin_trickplay")

        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "JellyTest",
                    "enabled": True,
                    "url": "http://jelly:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": [str(tmp_path)],
                            "enabled": True,
                        }
                    ],
                    "exclude_paths": [],
                    "output": {"adapter": "jellyfin_trickplay", "frame_interval": 10},
                }
            ],
        )

        from unittest.mock import patch as _patch

        with (
            _patch.object(JellyfinServer, "trigger_refresh") as refresh_mock,
            _patch.object(
                JellyfinServer,
                "find_item_id",
                return_value="resolved-item-id-42",
            ),
            # Pretend the plugin is installed so the resolver actually
            # calls find_item_id (otherwise the
            # vendor-branching short-circuit returns None for Jellyfin
            # without plugin — see _make_item_id_resolver).
            _patch(
                "media_preview_generator.servers.jellyfin.JellyfinServer.plugin_installed",
                return_value=True,
            ),
        ):
            result = process_canonical_path(
                canonical_path=str(live_mkv),
                registry=registry,
                config=mock_config,
            )

        assert result.publishers[0].status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        # Critical: trigger_refresh fired WITH the resolved item_id so
        # the plugin-bridge + /Items/{id}/Refresh registration completes.
        refresh_mock.assert_called_once()
        call = refresh_mock.call_args
        assert call.kwargs["item_id"] == "resolved-item-id-42", (
            "Fast path on retry promotion MUST forward the resolved item_id to "
            "trigger_refresh — without this, the plugin-bridge / /Items/{id}/Refresh "
            "calls never fire and Jellyfin's library row stays un-registered."
        )


class TestPendingRegistrationCountsAsPublished:
    """The PublishersResult counters and aggregate MultiServerStatus
    treat PENDING_REGISTRATION the same as PUBLISHED so the file-level
    outcome shows ``Generated`` and the per-server ``published`` count
    isn't artificially zero on the first attempt.
    """

    def test_published_like_constant_includes_pending(self):
        from media_preview_generator.processing.publish_results import PUBLISHED_LIKE_STATUSES

        assert PublisherStatus.PUBLISHED in PUBLISHED_LIKE_STATUSES
        assert PublisherStatus.PUBLISHED_PENDING_REGISTRATION in PUBLISHED_LIKE_STATUSES
        # Other statuses must NOT be lumped in.
        assert PublisherStatus.SKIPPED_OUTPUT_EXISTS not in PUBLISHED_LIKE_STATUSES
        assert PublisherStatus.SKIPPED_NOT_IN_LIBRARY not in PUBLISHED_LIKE_STATUSES
        assert PublisherStatus.FAILED not in PUBLISHED_LIKE_STATUSES


# ---------------------------------------------------------------------------
# Jellyfin re-reads a changed file before new tiles are written
# ---------------------------------------------------------------------------


class TestRefreshIfFileChangedBeforePublish:
    """Jellyfin's first refresh after a file changes deletes its trickplay, so it must run before the tiles land."""

    def test_jellyfin_with_item_id_is_asked_before_the_tiles_are_written(self, tmp_path):
        jelly = _jelly()
        adapter = _adapter()
        order = MagicMock()
        order.register.return_value = True

        with (
            patch.object(JellyfinServer, "refresh_if_file_changed", order.catch_up),
            patch.object(JellyfinServer, "register_preview", order.register),
            patch.object(JellyfinServer, "trigger_refresh", order.refresh),
        ):
            adapter.publish.side_effect = order.publish
            outcome = _publish_one(jelly, adapter, _bundle(tmp_path), item_id="42", skip_if_exists=False)

        assert outcome.status is PublisherStatus.PUBLISHED
        assert [c[0] for c in order.mock_calls] == ["catch_up", "publish", "register", "refresh"]
        assert order.catch_up.call_args.args == ("42", str(tmp_path / "Movie.mkv"))

    def test_jellyfin_without_item_id_is_not_asked(self, tmp_path):
        with (
            patch.object(JellyfinServer, "plugin_installed", return_value=True),
            patch.object(JellyfinServer, "refresh_if_file_changed") as catch_up,
            patch.object(JellyfinServer, "trigger_refresh"),
        ):
            _publish_one(_jelly(), _adapter(), _bundle(tmp_path), item_id=None, skip_if_exists=False)

        catch_up.assert_not_called()

    def test_nothing_is_asked_when_the_existing_preview_is_kept(self, tmp_path):
        out = tmp_path / "Movie.trickplay" / "320 - 10x10" / "0.jpg"
        out.parent.mkdir(parents=True)
        out.write_bytes(b"\xff\xd8\xff")
        adapter = _adapter()
        adapter.compute_output_paths.return_value = [out]

        with (
            patch("media_preview_generator.processing.preview_sources.outputs_fresh_for_source", return_value=True),
            patch.object(JellyfinServer, "refresh_if_file_changed") as catch_up,
            patch.object(JellyfinServer, "trigger_refresh"),
        ):
            outcome = _publish_one(_jelly(), adapter, _bundle(tmp_path), item_id="42", skip_if_exists=True)

        assert outcome.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        catch_up.assert_not_called()

    def test_emby_and_plex_inherit_the_no_op(self):
        from media_preview_generator.servers.base import MediaServer

        assert EmbyServer.refresh_if_file_changed is MediaServer.refresh_if_file_changed
        assert PlexServer.refresh_if_file_changed is MediaServer.refresh_if_file_changed


class TestOneSlowRequest:
    """One Jellyfin request got no answer a moment ago."""

    NUDGE = ("POST", "/Library/Media/Updated")
    REGISTER = ("POST", "/MediaPreviewBridge/Trickplay/abc")

    @staticmethod
    def _silent_jelly() -> JellyfinServer:
        """A server with the plugin known to be installed, inside the window after an unanswered request."""
        jelly = _jelly()
        jelly._media_preview_bridge_installed = True
        with patch.object(JellyfinServer, "_request", side_effect=requests.Timeout("slow")):
            with pytest.raises(ServerNoAnswerError):
                jelly._uncached_resolve_remote_path_to_item_id("/tv/other.mkv")
        return jelly

    def _publish(self, tmp_path, **request) -> tuple[publish_results.PublisherResult, list[tuple[str, str]]]:
        jelly = self._silent_jelly()
        adapter = _adapter()
        adapter.compute_output_paths.return_value = [tmp_path / "Movie.trickplay" / "320 - 10x10" / "0.jpg"]
        with patch.object(JellyfinServer, "_request", **request) as sent, patch.object(preview_publish, "write_meta"):
            outcome = _publish_one(jelly, adapter, _bundle(tmp_path), item_id="abc", skip_if_exists=False)
        return outcome, [call.args for call in sent.call_args_list]

    def test_a_new_preview_is_still_announced_and_registered(self, tmp_path):
        outcome, sent = self._publish(tmp_path, return_value=MagicMock(status_code=204))

        assert outcome.status is PublisherStatus.PUBLISHED
        assert self.NUDGE in sent and self.REGISTER in sent

    def test_a_new_preview_the_server_did_not_answer_about_waits_for_a_retry(self, tmp_path):
        outcome, sent = self._publish(tmp_path, side_effect=requests.Timeout("still slow"))

        assert outcome.status is PublisherStatus.PUBLISHED_PENDING_REGISTRATION
        assert self.REGISTER in sent and self.NUDGE in sent

    def test_a_current_file_is_not_swept_into_a_retry(self, tmp_path):
        jelly = self._silent_jelly()
        with patch.object(JellyfinServer, "_request") as sent:
            outcome = preview_publish._already_current_result(
                jelly, _adapter(), None, [], str(tmp_path / "Movie.mkv"), None, lookup_error="Timeout: slow"
            )

        assert outcome.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        sent.assert_not_called()


class _FakeJellyfin:
    """A Jellyfin with the plugin, behind the two calls every request to it goes through.

    ``state`` is "up", "down" (nothing listens) or "starting" (503 on everything). A path in ``slow`` times out.
    """

    REGISTER = "/MediaPreviewBridge/Trickplay/"

    def __init__(self) -> None:
        self.state = "up"
        self.slow: set[str] = set()
        self.broken: set[str] = set()
        self.sent: list[str] = []
        self.registered: list[str] = []
        self.on_refresh = lambda: None

    def request(self, method: str, path: str, **kwargs) -> MagicMock:
        self.sent.append(path)
        wanted = str((kwargs.get("params") or {}).get("path") or "")
        if self.state == "down":
            raise requests.ConnectionError("refused")
        if path in self.slow or wanted in self.slow:
            raise requests.Timeout("slow")
        if "RefreshIfChanged" in path:
            self.on_refresh()
        response = MagicMock(status_code=503 if self.state == "starting" else 500 if path in self.broken else 200)
        response.json.return_value = {"ok": True, "version": "1", "itemId": f"id-{Path(wanted).stem}"}
        if response.status_code >= 500:
            response.raise_for_status.side_effect = requests.HTTPError("503")
        elif path.startswith(self.REGISTER):
            response.status_code = 204
            self.registered.append(path.removeprefix(self.REGISTER))
        return response

    @contextmanager
    def answering(self):
        with (
            patch.object(JellyfinServer, "_request", side_effect=self.request),
            patch.object(JellyfinServer, "_probe", side_effect=lambda path, **kw: self.request("GET", path)),
        ):
            yield self


def _one_sheet(_video, output_folder, *_args, **_kwargs):
    Image.new("RGB", (320, 240)).save(Path(output_folder) / "00000.jpg")
    return generate_images_result(1)


def _jellyfins(folders: list[str], *ids: str, path_mappings: list[dict] | None = None) -> ServerRegistry:
    return ServerRegistry.from_settings(
        [
            {
                "id": server_id,
                "type": "jellyfin",
                "name": server_id,
                "enabled": True,
                "url": "http://jelly:8096" if len(ids) == 1 else f"http://{server_id}:8096",
                "auth": {"method": "api_key", "api_key": "k"},
                "libraries": [{"id": "1", "name": "Movies", "remote_paths": folders, "enabled": True}],
                "path_mappings": path_mappings or [],
                "output": {"adapter": "jellyfin_trickplay", "frame_interval": 10},
            }
            for server_id in ids
        ]
    )


class TestWaitingForJellyfinToRegister:
    """A new preview is added to Jellyfin by whichever attempt first reaches it, and waits until then."""

    @pytest.fixture
    def library(self, tmp_path, mock_config, monkeypatch):
        """One registry and config for a job's attempts; ``run(name)`` processes a file of it."""

        monkeypatch.setattr(preview_publish, "generate_images", _one_sheet)
        registry = _jellyfins([str(tmp_path)], "jelly-1")

        def run(name: str, *, waiting: bool = False, **kwargs):
            path = tmp_path / f"{name}.mkv"
            if not path.exists():
                path.write_bytes(name.encode())
            mock_config.retry_owed = {str(path): {"jelly-1": "published_pending_registration"}} if waiting else {}
            result = ms.process_canonical_path(str(path), registry, mock_config, **kwargs)
            (row,) = result.publishers
            return row

        run.server = registry.get("jelly-1")
        run.folder = tmp_path
        return run

    @pytest.mark.parametrize("state", ["down", "starting"])
    @pytest.mark.parametrize("known_id", [True, False], ids=["id-known", "id-unknown"])
    def test_a_new_preview_waits_through_every_attempt_and_is_registered_by_the_first_that_reaches(
        self, library, state, known_id
    ):
        jellyfin = _FakeJellyfin()
        hints = {"item_id_by_server": {"jelly-1": "id-a"}} if known_id else {}
        with jellyfin.answering():
            jellyfin.state = state
            first = library("a", **hints)
            library.server.forget_silence()
            second = library("a", waiting=True, **hints)
            jellyfin.state = "up"
            library.server.forget_silence()
            third = library("a", waiting=True, **hints)

        assert first.status is PublisherStatus.PUBLISHED_PENDING_REGISTRATION
        assert second.status is PublisherStatus.PUBLISHED_PENDING_REGISTRATION
        assert third.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        assert jellyfin.registered == ["id-a"]

    def test_a_deletion_notice_that_times_out_doesnt_lose_the_registration(self, library, tmp_path):
        jellyfin = _FakeJellyfin()
        jellyfin.slow.add("/Library/Media/Updated")
        with jellyfin.answering():
            row = library("a", deleted_paths=[str(tmp_path / "old.mkv")])

        assert row.status is PublisherStatus.PUBLISHED
        assert jellyfin.registered == ["id-a"]

    @pytest.mark.parametrize("waiting", [False, True], ids=["new-preview", "retry-of-a-waiting-one"])
    def test_one_slow_request_for_one_file_doesnt_change_another_files_result(self, library, tmp_path, waiting):
        jellyfin = _FakeJellyfin()
        with jellyfin.answering():
            if waiting:
                jellyfin.state = "starting"
                library("b")
                jellyfin.state = "up"
                library.server.forget_silence()
            jellyfin.slow.add(str(tmp_path / "a.mkv"))
            library("a")
            row = library("b", waiting=waiting)

        assert row.status in {PublisherStatus.PUBLISHED, PublisherStatus.SKIPPED_OUTPUT_EXISTS}
        assert jellyfin.registered == ["id-b"]

    def test_a_waiting_file_found_on_another_disk_keeps_waiting(self, mock_config, tmp_path, monkeypatch):
        monkeypatch.setattr(preview_publish, "generate_images", _one_sheet)
        old, new = tmp_path / "disk1", tmp_path / "disk2"
        old.mkdir()
        new.mkdir()
        (new / "a.mkv").write_bytes(b"a")
        maps = [{"remote_prefix": "/data", "local_prefix": str(disk)} for disk in (old, new)]
        registry = _jellyfins(["/data"], "jelly-1", path_mappings=maps)
        listed = str(old / "a.mkv")
        jellyfin = _FakeJellyfin()
        jellyfin.state = "down"

        with jellyfin.answering():
            ms.process_canonical_path(listed, registry, mock_config)
            registry.get("jelly-1").forget_silence()
            mock_config.retry_owed = {listed: {"jelly-1": "published_pending_registration"}}
            retry = ms.process_canonical_path(listed, registry, mock_config)

        assert [row.status for row in retry.publishers] == [PublisherStatus.PUBLISHED_PENDING_REGISTRATION]

    def test_a_server_that_already_has_the_preview_registered_doesnt_start_waiting(
        self, mock_config, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(preview_publish, "generate_images", _one_sheet)
        path = tmp_path / "a.mkv"
        path.write_bytes(b"a")
        registry = _jellyfins([str(tmp_path)], "jelly-a", "jelly-b")
        down: set[str] = set()
        jellyfin = _FakeJellyfin()

        def request(server, method, url, **kwargs):
            if server.id in down:
                raise requests.ConnectionError("refused")
            return jellyfin.request(method, url, **kwargs)

        with patch.object(JellyfinServer, "_request", autospec=True, side_effect=request):
            down.add("jelly-a")
            ms.process_canonical_path(str(path), registry, mock_config)
            down.clear()
            down.add("jelly-b")
            registry.get("jelly-a").forget_silence()
            mock_config.retry_owed = {str(path): {"jelly-a": "published_pending_registration"}}
            retry = ms.process_canonical_path(str(path), registry, mock_config)

        assert {row.server_id: row.status for row in retry.publishers} == {
            "jelly-a": PublisherStatus.SKIPPED_OUTPUT_EXISTS,
            "jelly-b": PublisherStatus.SKIPPED_OUTPUT_EXISTS,
        }

    def test_tiles_jellyfin_drops_for_a_replaced_file_are_made_again_before_they_are_registered(self, library):
        """On its first refresh of a file replaced under the same name, Jellyfin deletes the item's trickplay."""
        jellyfin = _FakeJellyfin()
        jellyfin.state = "down"
        with jellyfin.answering():
            library("a", item_id_by_server={"jelly-1": "id-a"})
            jellyfin.state = "up"
            library.server.forget_silence()
            tiles = library.folder / "a.trickplay"
            jellyfin.on_refresh = lambda: shutil.rmtree(tiles, ignore_errors=True)
            row = library("a", waiting=True, item_id_by_server={"jelly-1": "id-a"})

        assert row.status is PublisherStatus.PUBLISHED
        assert [path for path in jellyfin.sent if "RefreshIfChanged" in path or "/Trickplay/" in path][-2:] == [
            "/MediaPreviewBridge/RefreshIfChanged/id-a",
            "/MediaPreviewBridge/Trickplay/id-a",
        ]
        assert any(tiles.rglob("*.jpg"))

    def test_a_server_error_from_the_plugin_isnt_reported_as_no_answer(self, library):
        jellyfin = _FakeJellyfin()
        jellyfin.broken.add(_FakeJellyfin.REGISTER + "id-a")

        with jellyfin.answering():
            row = library("a")
            again = library("a", waiting=True)

        assert row.status is PublisherStatus.PUBLISHED_PENDING_REGISTRATION
        assert "couldn't add it" in row.message and "answer" not in row.message
        assert "couldn't add it" in again.message and "answer" not in again.message


class TestAHungJellyfin:
    """A Jellyfin that accepts connections and never answers, behind the HTTP session."""

    @pytest.fixture
    def hung(self, mock_config, tmp_path, monkeypatch):
        monkeypatch.setattr(preview_publish, "generate_images", _one_sheet)
        clock = [1000.0]
        monkeypatch.setattr(jellyfin_module, "_monotonic", lambda: clock[0])
        registry = _jellyfins([str(tmp_path)], "jelly-1")
        jellyfin = _FakeJellyfin()
        asked: list[str] = []

        def request(method, url, **kwargs):
            asked.append(url)
            if jellyfin.state == "hung":
                raise requests.ReadTimeout("hung")
            return jellyfin.request(method, url.removeprefix("http://jelly:8096"), params=kwargs.get("params"))

        session = MagicMock()
        session.request.side_effect = request
        monkeypatch.setattr(JellyfinServer, "_get_session", lambda _server: session)

        def run(name: str, *, waiting: bool = False):
            path = tmp_path / f"{name}.mkv"
            if not path.exists():
                path.write_bytes(name.encode())
            mock_config.retry_owed = {str(path): {"jelly-1": "published_pending_registration"}} if waiting else {}
            clock[0] += 1
            (row,) = ms.process_canonical_path(str(path), registry, mock_config).publishers
            return row

        return SimpleNamespace(run=run, jellyfin=jellyfin, asked=asked, clock=clock)

    def test_waiting_files_stay_waiting_without_being_asked_about(self, hung):
        hung.run("a")  # the plugin is known to be there
        hung.jellyfin.state = "hung"
        for name in ("b", "c"):
            hung.run(name)
        hung.asked.clear()

        rows = [hung.run(name, waiting=True) for name in ("b", "c", "d")]

        assert [row.status for row in rows] == [PublisherStatus.PUBLISHED_PENDING_REGISTRATION] * 3
        assert hung.asked == []

    def test_new_previews_are_saved_and_wait_without_being_asked_about(self, hung):
        hung.run("a")
        hung.jellyfin.state = "hung"
        hung.asked.clear()

        rows = [hung.run(name) for name in ("b", "c", "d", "e")]

        assert [row.status for row in rows] == [PublisherStatus.PUBLISHED_PENDING_REGISTRATION] * 4
        assert len(hung.asked) == 2

    def test_it_is_asked_again_after_a_while(self, hung):
        hung.run("a")
        hung.jellyfin.state = "hung"
        hung.run("b")
        hung.run("c")
        hung.jellyfin.state = "up"
        hung.clock[0] += 60

        row = hung.run("b", waiting=True)

        assert row.status is PublisherStatus.SKIPPED_OUTPUT_EXISTS
        assert hung.jellyfin.registered == ["id-a", "id-b"]
