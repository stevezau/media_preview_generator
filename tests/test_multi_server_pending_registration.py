"""PUBLISHED_PENDING_REGISTRATION: Jellyfin with the Media Preview Bridge plugin hasn't indexed the file yet.

The preview is written but can't be registered without an item id, and the pending status is what makes the job
runner schedule a retry. Without the retry the scrubber stays blank until Jellyfin's nightly scan.

Covers Plex, Emby and Jellyfin with and without an item id, on both the publish and the already-current branch.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.output.base import BifBundle
from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
from media_preview_generator.output.plex_bundle import PlexBundleAdapter
from media_preview_generator.processing import multi_server as ms
from media_preview_generator.processing.multi_server import (
    PublisherStatus,
    _publish_one,
    _server_needs_item_registration,
)
from media_preview_generator.servers.base import ServerConfig, ServerType
from media_preview_generator.servers.emby import EmbyServer
from media_preview_generator.servers.jellyfin import JellyfinServer
from media_preview_generator.servers.plex import PlexServer

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bundle(tmp_path) -> BifBundle:
    return BifBundle(
        canonical_path=str(tmp_path / "Movie.mkv"),
        frame_dir=tmp_path / "frames",
        bif_path=None,
        frame_interval=10,
        width=320,
        height=180,
        frame_count=5,
    )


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


def _jelly():
    return JellyfinServer(
        ServerConfig(
            id="jelly-1",
            type=ServerType.JELLYFIN,
            name="JellyTest",
            enabled=True,
            url="http://jellyfin:8096",
            auth={"method": "quick_connect", "access_token": "tok", "user_id": "u"},
        )
    )


def _emby():
    return EmbyServer(
        ServerConfig(
            id="emby-1",
            type=ServerType.EMBY,
            name="EmbyTest",
            enabled=True,
            url="http://emby:8096",
            auth={"method": "api_key", "api_key": "k"},
        )
    )


def _plex():
    return PlexServer(
        ServerConfig(
            id="plex-1",
            type=ServerType.PLEX,
            name="PlexTest",
            enabled=True,
            url="http://plex:32400",
            auth={"token": "t"},
        )
    )


# ---------------------------------------------------------------------------
# _server_needs_item_registration discriminator
# ---------------------------------------------------------------------------


class TestServerNeedsItemRegistration:
    """Discriminator must mirror the resolver's no-lookup policy in
    ``_make_item_id_resolver`` — a server that the resolver hard-codes
    to ``None`` MUST NOT be classified as needing item-registration,
    otherwise its retry chain has no way to terminate.
    """

    def test_jellyfin_with_plugin_needs_item_registration(self):
        with patch.object(JellyfinServer, "plugin_installed", return_value=True):
            assert _server_needs_item_registration(_jelly()) is True

    def test_jellyfin_without_plugin_does_not_need_item_registration(self):
        """Without the Media Preview Bridge plugin the resolver returns
        ``None`` to avoid the 30s Pass-2 enumeration cost — so the chain
        could never resolve an id and would exhaust at attempt 5.
        """
        with patch.object(JellyfinServer, "plugin_installed", return_value=False):
            assert _server_needs_item_registration(_jelly()) is False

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
            patch.object(ms, "write_meta"),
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
        assert _server_needs_item_registration(_emby()) is False

    def test_plex_does_not_need_item_registration(self):
        # Plex inherits the base no-op _trigger_item_refresh.
        assert _server_needs_item_registration(_plex()) is False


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

        with patch.object(JellyfinServer, "trigger_refresh"):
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
                "media_preview_generator.processing.multi_server.outputs_fresh_for_source",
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
                "media_preview_generator.processing.multi_server.outputs_fresh_for_source",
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
            row = ms._already_current_result(client, _adapter(), "42", [out], str(tmp_path / "Movie.mkv"), deleted)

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
                "media_preview_generator.processing.multi_server.outputs_fresh_for_source",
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
        from media_preview_generator.processing.multi_server import (
            MultiServerStatus,
            process_canonical_path,
        )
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
                    "output": {"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 10},
                }
            ],
        )

        from unittest.mock import patch as _patch

        with (
            _patch.object(JellyfinServer, "trigger_refresh") as refresh_mock,
            _patch.object(JellyfinServer, "resolve_remote_path_to_item_id", return_value=None),
            # Plugin-installed Jellyfin is the only Jellyfin tier where the
            # resolver attempts a lookup → it's the only tier where the
            # discriminator returns True → PENDING is satisfiable here.
            _patch.object(JellyfinServer, "plugin_installed", return_value=True),
        ):
            mock_config.working_tmp_folder = str(tmp_path / "tmp")
            result = process_canonical_path(
                canonical_path=str(live_mkv),
                registry=registry,
                config=mock_config,
                schedule_retry_on_not_indexed=False,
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
                    "output": {"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 10},
                }
            ],
        )

        from unittest.mock import patch as _patch

        with (
            _patch.object(JellyfinServer, "trigger_refresh") as refresh_mock,
            _patch.object(
                JellyfinServer,
                "resolve_remote_path_to_item_id",
                return_value="resolved-item-id-42",
            ),
            # Pretend the plugin is installed so the resolver actually
            # calls resolve_remote_path_to_item_id (otherwise the
            # vendor-branching short-circuit returns None for Jellyfin
            # without plugin — see _make_item_id_resolver).
            _patch.object(JellyfinServer, "plugin_installed", return_value=True),
        ):
            mock_config.working_tmp_folder = str(tmp_path / "tmp")
            result = process_canonical_path(
                canonical_path=str(live_mkv),
                registry=registry,
                config=mock_config,
                schedule_retry_on_not_indexed=False,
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
        from media_preview_generator.processing.multi_server import _PUBLISHED_LIKE_STATUSES

        assert PublisherStatus.PUBLISHED in _PUBLISHED_LIKE_STATUSES
        assert PublisherStatus.PUBLISHED_PENDING_REGISTRATION in _PUBLISHED_LIKE_STATUSES
        # Other statuses must NOT be lumped in.
        assert PublisherStatus.SKIPPED_OUTPUT_EXISTS not in _PUBLISHED_LIKE_STATUSES
        assert PublisherStatus.SKIPPED_NOT_IN_LIBRARY not in _PUBLISHED_LIKE_STATUSES
        assert PublisherStatus.FAILED not in _PUBLISHED_LIKE_STATUSES


# ---------------------------------------------------------------------------
# Jellyfin re-reads a changed file before new tiles are written
# ---------------------------------------------------------------------------


class TestRefreshIfFileChangedBeforePublish:
    """Jellyfin's first refresh after a file changes deletes its trickplay, so it must run before the tiles land."""

    def test_jellyfin_with_item_id_is_asked_before_the_tiles_are_written(self, tmp_path):
        jelly = _jelly()
        adapter = _adapter()
        order = MagicMock()

        with (
            patch.object(JellyfinServer, "refresh_if_file_changed", order.catch_up),
            patch.object(JellyfinServer, "trigger_refresh", order.refresh),
        ):
            adapter.publish.side_effect = order.publish
            outcome = _publish_one(jelly, adapter, _bundle(tmp_path), item_id="42", skip_if_exists=False)

        assert outcome.status is PublisherStatus.PUBLISHED
        assert [c[0] for c in order.mock_calls] == ["catch_up", "publish", "refresh"]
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
            patch("media_preview_generator.processing.multi_server.outputs_fresh_for_source", return_value=True),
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
