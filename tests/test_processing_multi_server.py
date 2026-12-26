"""Which servers own a file, and how one run publishes to each of them."""

from __future__ import annotations

import errno
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from media_preview_generator.output import JellyfinTrickplayAdapter, adapter_for_server
from media_preview_generator.processing.ffmpeg_exits import (
    CancellationError,
)
from media_preview_generator.processing.frame_cache import get_frame_cache
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from media_preview_generator.servers import (
    Library,
    PlexServer,
    ServerConfig,
    ServerRegistry,
    ServerType,
)
from media_preview_generator.servers.emby import EmbyServer
from tests.helpers.generate_images import generate_images_result
from tests.helpers.multi_server import plex_config_folder
from tests.helpers.multi_server import populate_frames as _populate_frames
from tests.helpers.multi_server import seed_canonical_file as _seed_canonical_file
from tests.helpers.multi_server import server_config as _server_config
from tests.helpers.process_file import _fake_extract


class TestNoOwners:
    def test_returns_no_owners_when_no_server_covers_path(self, mock_config):
        registry = ServerRegistry()
        result = process_canonical_path(
            canonical_path="/data/movies/Foo.mkv",
            registry=registry,
            config=mock_config,
        )
        assert result.status is MultiServerStatus.NO_OWNERS
        assert result.publishers == []


class TestPerServerExcludePaths:
    """Per-server exclude_paths filtering — one server skips, others publish.

    The dispatcher consults each owning server's ``exclude_paths`` list
    before adding it to the publishers fan-out. A user can have very
    different exclusion rules per server (skip /Trailers/ on Jellyfin
    only, etc.).
    """

    def test_excluded_server_is_filtered_out(self, mock_config, tmp_path):
        # Two servers both own the path; only one excludes it.
        media_dir = tmp_path / "movies" / "Trailer (2024)"
        media_file = _seed_canonical_file(media_dir)

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(tmp_path / "movies"),), enabled=True)],
                    exclude_paths=[{"value": str(media_file), "type": "path"}],
                ),
                _server_config(
                    server_id="jellyfin-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[Library(id="2", name="Movies", remote_paths=(str(tmp_path / "movies"),), enabled=True)],
                ),
            ],
        )

        with patch(
            "media_preview_generator.processing.preview_frames.generate_images",
            side_effect=_fake_extract(5),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
            )
        # Emby was excluded; only Jellyfin should appear in the publishers list.
        published_server_ids = [p.server_id for p in result.publishers]
        assert "emby-1" not in published_server_ids
        assert "jellyfin-1" in published_server_ids

    def test_no_servers_remain_after_exclusion_returns_no_owners(self, mock_config, tmp_path):
        media_file = tmp_path / "movies" / "OnlyExcluded.mkv"
        media_file.parent.mkdir(parents=True)
        media_file.write_bytes(b"fake")

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(tmp_path / "movies"),), enabled=True)],
                    exclude_paths=[{"value": str(media_file), "type": "path"}],
                ),
            ],
        )
        result = process_canonical_path(
            canonical_path=str(media_file),
            registry=registry,
            config=mock_config,
        )
        # Every owning server excluded the path → no publishers, NO_OWNERS.
        assert result.status is MultiServerStatus.NO_OWNERS


class TestPublisherOrder:
    """The order servers are published in, logged in and tried for a preview to reuse is the configured one."""

    def test_matched_and_hinted_servers_come_in_configured_order(self, tmp_path):
        from media_preview_generator.processing.preview_publish import resolve_publishers

        holds_it = [Library(id="1", name="Movies", remote_paths=(str(tmp_path / "movies"),), enabled=True)]
        elsewhere = [Library(id="1", name="Movies", remote_paths=("/elsewhere",), enabled=True)]
        # Enough servers that a set's order can't match by luck; every other one is known only from the caller's hint.
        ids = [f"server-{n}" for n in range(12)]
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id=server_id,
                    server_type=ServerType.EMBY if n % 3 else ServerType.JELLYFIN,
                    libraries=elsewhere if n % 2 else holds_it,
                )
                for n, server_id in enumerate(ids)
            ]
        )

        publishers = resolve_publishers(
            str(tmp_path / "movies" / "Movie (2024)" / "Movie (2024).mkv"),
            registry,
            item_id_by_server={**{server_id: "7" for server_id in reversed(ids[1::2])}, "deleted-server": "9"},
        )

        assert [server.id for server, _adapter, _hint in publishers] == ids
        assert [hint for _server, _adapter, hint in publishers] == [None, "7"] * 6


class TestSinglePublisher:
    def test_emby_publisher_runs_one_ffmpeg_pass(self, mock_config, tmp_path):
        media_dir = tmp_path / "data" / "movies" / "Test (2024)"
        media_file = _seed_canonical_file(media_dir)

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[
                        Library(
                            id="1",
                            name="Movies",
                            remote_paths=(str(tmp_path / "data" / "movies"),),
                            enabled=True,
                        )
                    ],
                    output={"adapter": "emby_sidecar"},
                )
            ],
        )

        # Mock FFmpeg frame generation: drop synthetic frames into the tmp dir.

        with patch(
            "media_preview_generator.processing.preview_frames.generate_images",
            side_effect=_fake_extract(5),
        ) as gen:
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
            )

        assert result.status is MultiServerStatus.PUBLISHED
        assert result.frame_count == 5
        assert len(result.publishers) == 1
        assert result.publishers[0].status is PublisherStatus.PUBLISHED
        # Exactly one FFmpeg pass — the cornerstone of the multi-server design.
        assert gen.call_count == 1

        # Sidecar BIF appeared next to the media.
        sidecar = media_dir / "Test (2024)-320-10.bif"
        assert sidecar.exists()

    def test_the_workers_choices_reach_generate_images(self, mock_config, tmp_path):
        """GPU, device, thread cap, cancel, pause and progress must reach the FFmpeg call, not just this function."""
        media_dir = tmp_path / "data" / "movies" / "Test (2024)"
        media_file = _seed_canonical_file(media_dir)
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[
                        Library(id="1", name="Movies", remote_paths=(str(tmp_path / "data" / "movies"),), enabled=True)
                    ],
                    output={"adapter": "emby_sidecar"},
                )
            ],
        )

        def progress(*_args, **_kwargs):
            pass

        def cancel():
            return False

        def pause():
            return False

        with patch(
            "media_preview_generator.processing.preview_frames.generate_images", side_effect=_fake_extract(5)
        ) as gen:
            process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
                gpu="NVIDIA",
                gpu_device_path="cuda:0",
                ffmpeg_threads_override=3,
                progress_callback=progress,
                cancel_check=cancel,
                pause_check=pause,
            )

        assert gen.call_args.args[2:6] == ("NVIDIA", "cuda:0", mock_config, progress)
        assert gen.call_args.kwargs["ffmpeg_threads_override"] == 3
        assert gen.call_args.kwargs["cancel_check"] is cancel
        assert gen.call_args.kwargs["pause_check"] is pause


class TestMultiPublisherFanOut:
    def test_one_pass_feeds_emby_and_jellyfin(self, mock_config, tmp_path):
        media_dir = tmp_path / "data" / "movies" / "Test (2024)"
        media_file = _seed_canonical_file(media_dir)
        media_root = str(tmp_path / "data" / "movies")

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "emby_sidecar"},
                ),
                _server_config(
                    server_id="jelly-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[Library(id="9", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "jellyfin_trickplay"},
                ),
            ],
        )
        registry.get("jelly-1")._media_preview_bridge_installed = False

        with patch(
            "media_preview_generator.processing.preview_frames.generate_images",
            side_effect=_fake_extract(12),
        ) as gen:
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
                item_id_by_server={"jelly-1": "jf-item-id"},
            )

        # One pass, two publishers, both succeed.
        assert gen.call_count == 1
        assert result.status is MultiServerStatus.PUBLISHED
        assert len(result.publishers) == 2
        statuses = {p.server_id: p.status for p in result.publishers}
        assert statuses["emby-1"] is PublisherStatus.PUBLISHED
        assert statuses["jelly-1"] is PublisherStatus.PUBLISHED

        # Both formats landed on disk in the layouts each vendor expects.
        assert (media_dir / "Test (2024)-320-10.bif").exists()
        assert (media_dir / "Test (2024).trickplay" / "320 - 10x10" / "0.jpg").exists()


class TestCancelledWhileAnotherJobHasTheFile:
    def test_cancel_while_waiting_for_the_lock_leaves_the_other_job_holding_it(self, mock_config, tmp_path):
        media_file = _seed_canonical_file(tmp_path / "movies", name="Movie.mkv")
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_file.parent),), enabled=True)],
                )
            ]
        )
        lock = get_frame_cache(base_dir=os.path.join(mock_config.tmp_folder, "frame_cache"))
        other_job = lock.generation_lock(str(media_file))
        other_job.acquire()
        try:
            with patch("media_preview_generator.processing.preview_frames.generate_images") as generate:
                with pytest.raises(CancellationError):
                    process_canonical_path(
                        canonical_path=str(media_file),
                        registry=registry,
                        config=mock_config,
                        cancel_check=lambda: True,
                    )
            assert generate.call_count == 0
            assert other_job.locked()
        finally:
            other_job.release()


class TestJellyfinWithoutItemLookup:
    """Default Jellyfin sidecar publishing does not require a server item ID.

    Path-based refresh follows publication without a reverse lookup. An item
    lookup remains necessary for Jellyfin's separate off-media output layout.
    """

    def test_jellyfin_publishes_without_item_id_lookup(self, mock_config, tmp_path):
        """Media-adjacent Jellyfin publishes with ``item_id=None`` (the common case: Sonarr and Radarr never send
        Jellyfin item ids). ``resolve_remote_path_to_item_id`` must not be called: without the Media Preview Bridge
        plugin that lookup costs about 30 s and activation doesn't need the id. Only the off-media layout needs one.
        """
        from media_preview_generator.servers._embyish import EmbyApiClient
        from media_preview_generator.servers.jellyfin import JellyfinServer

        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir)

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="jellyfin-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[
                        Library(
                            id="1",
                            name="Movies",
                            remote_paths=(str(media_dir),),
                            enabled=True,
                        )
                    ],
                    output={"adapter": "jellyfin_trickplay"},
                )
            ],
        )
        registry.get("jellyfin-1")._media_preview_bridge_installed = False

        refresh_calls: list[tuple[str | None, str | None]] = []

        def fake_trigger_refresh(self, *, item_id, remote_path, deleted_paths=None):
            refresh_calls.append((item_id, remote_path))

        with (
            patch.object(EmbyApiClient, "find_item_id") as lookup_mock,
            patch.object(JellyfinServer, "trigger_refresh", autospec=True, side_effect=fake_trigger_refresh),
            patch(
                "media_preview_generator.processing.preview_frames.generate_images",
                side_effect=_fake_extract(3),
            ),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
            )

        # Jellyfin published without needing an item_id lookup.
        assert len(result.publishers) == 1
        assert result.publishers[0].status is PublisherStatus.PUBLISHED
        assert result.status is MultiServerStatus.PUBLISHED

        # Critical dispatcher-change assertion: the expensive Pass-2
        # reverse-lookup was never called: without the plugin it costs about 30 s per file.
        lookup_mock.assert_not_called()

        # Refresh nudge still fired (path-based since no item_id).
        assert refresh_calls, "trigger_refresh was never called post-publish"
        assert refresh_calls[0][0] is None  # no item_id → path-based nudge
        assert refresh_calls[0][1] == str(media_file)

    def test_jellyfin_missing_item_id_still_publishes(self, mock_config, tmp_path):
        media_dir = tmp_path / "data" / "movies" / "Test"
        media_file = _seed_canonical_file(media_dir)
        media_root = str(tmp_path / "data" / "movies")

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(media_root,), enabled=True)],
                ),
                _server_config(
                    server_id="jelly-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[Library(id="9", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "jellyfin_trickplay"},
                ),
            ],
        )
        registry.get("jelly-1")._media_preview_bridge_installed = False

        with patch(
            "media_preview_generator.processing.preview_frames.generate_images",
            side_effect=_fake_extract(3),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
            )

        assert result.status is MultiServerStatus.PUBLISHED
        statuses = {p.server_id: p.status for p in result.publishers}
        assert statuses["emby-1"] is PublisherStatus.PUBLISHED
        assert statuses["jelly-1"] is PublisherStatus.PUBLISHED


class TestPartialSuccessRetryIdempotency:
    """When one publisher succeeds and another fails, a second dispatch of the same path must not re-run FFmpeg or
    re-publish for the one that succeeded."""

    def test_retry_publishes_only_the_failed_server(self, mock_config, tmp_path):
        media_dir = tmp_path / "data" / "movies" / "PartialRetry (2024)"
        media_file = _seed_canonical_file(media_dir)
        media_root = str(tmp_path / "data" / "movies")
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "emby_sidecar"},
                ),
                _server_config(
                    server_id="jelly-1",
                    server_type=ServerType.JELLYFIN,
                    libraries=[Library(id="2", name="Movies", remote_paths=(media_root,), enabled=True)],
                    output={"adapter": "jellyfin_trickplay"},
                ),
            ],
        )
        registry.get("jelly-1")._media_preview_bridge_installed = False
        real_publish = JellyfinTrickplayAdapter.publish
        attempts: list[int] = []

        def fail_once(adapter, *args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise OSError(28, "No space left on device")
            return real_publish(adapter, *args, **kwargs)

        with (
            patch(
                "media_preview_generator.processing.preview_frames.generate_images", side_effect=_fake_extract(4)
            ) as gen,
            patch.object(JellyfinTrickplayAdapter, "publish", autospec=True, side_effect=fail_once),
            patch("media_preview_generator.servers.jellyfin.JellyfinServer.trigger_refresh", return_value=None),
        ):
            first = process_canonical_path(canonical_path=str(media_file), registry=registry, config=mock_config)
            sidecar = media_dir / "Test (2024)-320-10.bif"
            emby_bytes = sidecar.read_bytes()
            second = process_canonical_path(canonical_path=str(media_file), registry=registry, config=mock_config)

        assert {p.server_id: p.status for p in first.publishers} == {
            "emby-1": PublisherStatus.PUBLISHED,
            "jelly-1": PublisherStatus.FAILED,
        }
        assert {p.server_id: p.status for p in second.publishers} == {
            "emby-1": PublisherStatus.SKIPPED_OUTPUT_EXISTS,
            "jelly-1": PublisherStatus.PUBLISHED,
        }
        assert sidecar.read_bytes() == emby_bytes
        assert (media_dir / "Test (2024).trickplay" / "320 - 10x10" / "0.jpg").exists()
        assert gen.call_count == 1


class TestPublisherFailureModes:
    """Disk-full / EACCES scenarios — verify graceful PublisherStatus.FAILED."""

    @pytest.mark.parametrize(
        ("code", "text"),
        [(errno.EACCES, "Permission denied"), (errno.ENOSPC, "No space left on device")],
        ids=["permission-denied", "disk-full"],
    )
    def test_oserror_during_publish_returns_failed(self, mock_config, tmp_path, code, text):
        """An OSError while writing the .bif is that publisher's failure, not an uncaught exception in the worker."""
        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir)

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_dir),), enabled=True)],
                )
            ],
        )

        with (
            patch(
                "media_preview_generator.processing.preview_frames.generate_images",
                side_effect=_fake_extract(3),
            ),
            patch(
                "media_preview_generator.processing.bif_writer.generate_bif",
                side_effect=OSError(code, text, "/data/movies/Test (2024)-320-10.bif"),
            ),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
            )

        # Aggregate status is FAILED because every publisher failed.
        assert result.status is MultiServerStatus.FAILED
        assert result.publishers[0].status is PublisherStatus.FAILED
        assert text in result.publishers[0].message

    def test_compute_output_paths_oserror_returns_failed(self, mock_config, tmp_path):
        """An OSError raised during ``compute_output_paths`` (e.g. by a
        Plex bundle adapter unable to query the API for the bundle hash)
        also produces FAILED, not an unhandled exception."""
        media_dir = tmp_path / "data" / "movies"
        media_file = _seed_canonical_file(media_dir)

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_dir),), enabled=True)],
                )
            ],
        )

        from media_preview_generator.output.emby_sidecar import EmbyBifAdapter

        # Patching the instance method by class works because the
        # adapter is constructed by adapter_for_server every dispatch.
        with (
            patch(
                "media_preview_generator.processing.preview_frames.generate_images",
                side_effect=_fake_extract(3),
            ),
            patch.object(
                EmbyBifAdapter,
                "compute_output_paths",
                side_effect=OSError("EIO simulated"),
            ),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
            )

        assert result.status is MultiServerStatus.FAILED
        assert result.publishers[0].status is PublisherStatus.FAILED


class TestAdapterFactory:
    @pytest.mark.parametrize(
        ("server_type", "output", "adapter_name"),
        [
            (ServerType.PLEX, {"plex_config_folder": "/cfg"}, "plex_bundle"),
            (ServerType.EMBY, {}, "emby_sidecar"),
            (ServerType.JELLYFIN, {}, "jellyfin_trickplay"),
        ],
        ids=["plex", "emby", "jellyfin"],
    )
    def test_picks_default_per_server_type(self, server_type, output, adapter_name):
        cfg = ServerConfig(id="s", type=server_type, name="S", enabled=True, url="x", auth={}, output=output)
        adapter = adapter_for_server(cfg)
        assert adapter is not None
        assert adapter.name == adapter_name

    def test_unknown_adapter_returns_none(self):
        cfg = ServerConfig(
            id="x",
            type=ServerType.PLEX,
            name="x",
            enabled=True,
            url="x",
            auth={},
            output={"adapter": "completely_made_up"},
        )
        assert adapter_for_server(cfg) is None

    def test_plex_without_config_folder_says_so(self):
        from media_preview_generator.output import BifBundle

        cfg = ServerConfig(
            id="p",
            type=ServerType.PLEX,
            name="P",
            enabled=True,
            url="x",
            auth={},
            output={"adapter": "plex_bundle"},  # missing plex_config_folder
        )
        adapter = adapter_for_server(cfg)

        assert "isn't set" in adapter.destination_problem(None)
        with pytest.raises(ValueError, match="isn't set"):
            adapter.compute_output_paths(BifBundle.for_lookup("/m/foo.mkv"), None, None)

    def test_jellyfin_defaults_to_media_adjacent(self):
        """A Jellyfin server with no off-media settings stays media-adjacent —
        the default behaviour every existing deployment relies on."""
        cfg = ServerConfig(id="j", type=ServerType.JELLYFIN, name="J", enabled=True, url="x", auth={}, output={})
        adapter = adapter_for_server(cfg)
        assert adapter is not None
        assert adapter.name == "jellyfin_trickplay"
        assert adapter.needs_server_metadata() is False

    def test_jellyfin_off_media_wired_from_output(self):
        """``output.save_with_media=false`` + ``jellyfin_config_folder`` flow
        through to the adapter so it publishes into the config dir and needs
        the item GUID first."""
        cfg = ServerConfig(
            id="j",
            type=ServerType.JELLYFIN,
            name="J",
            enabled=True,
            url="x",
            auth={},
            output={
                "save_with_media": False,
                "jellyfin_config_folder": "/jellyfin-config",
            },
        )
        adapter = adapter_for_server(cfg)
        assert adapter is not None
        assert adapter.needs_server_metadata() is True
        sheet0 = adapter.offmedia_sheet_dir(
            "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d", trickplay_root="data/trickplay", width=320
        )
        assert str(sheet0).startswith("/jellyfin-config/data/trickplay/a1/")


class TestSummariseResults:
    """Friendly per-result message text used as the file's Details column."""

    def _result(self, status, msg=""):
        from media_preview_generator.processing.publish_results import PublisherResult

        return PublisherResult(server_id="s", server_name="S", adapter_name="a", status=status, message=msg)

    def test_published_one_server_says_published_to_1(self):
        from media_preview_generator.processing.publish_results import summarise_results

        results = [self._result(PublisherStatus.PUBLISHED)]
        assert summarise_results(results, MultiServerStatus.PUBLISHED) == "Published to 1 server"

    def test_published_two_servers_uses_plural(self):
        from media_preview_generator.processing.publish_results import summarise_results

        results = [self._result(PublisherStatus.PUBLISHED), self._result(PublisherStatus.PUBLISHED)]
        assert summarise_results(results, MultiServerStatus.PUBLISHED) == "Published to 2 servers"

    def test_partial_published_shows_n_of_m(self):
        from media_preview_generator.processing.publish_results import summarise_results

        results = [self._result(PublisherStatus.PUBLISHED), self._result(PublisherStatus.FAILED)]
        assert summarise_results(results, MultiServerStatus.PUBLISHED) == "Published to 1 of 2 servers"

    def test_skipped_outputs_existed_uses_friendly_phrase(self):
        from media_preview_generator.processing.publish_results import summarise_results

        results = [self._result(PublisherStatus.SKIPPED_OUTPUT_EXISTS)]
        assert summarise_results(results, MultiServerStatus.SKIPPED) == "Already up to date on 1 server"

    def test_skipped_not_indexed_phrasing(self):
        """The message points at the media server's own scan and analysis, not at "indexing": Plex may already know the
        file and only not have analysed it."""
        from media_preview_generator.processing.publish_results import summarise_results

        results = [self._result(PublisherStatus.SKIPPED_NOT_IN_LIBRARY)]
        msg = summarise_results(results, MultiServerStatus.SKIPPED_NOT_INDEXED)
        assert msg == "Waiting for 1 server to scan and analyse the file"

    def test_failed_names_the_count(self):
        from media_preview_generator.processing.publish_results import summarise_results

        results = [self._result(PublisherStatus.FAILED)]
        assert summarise_results(results, MultiServerStatus.FAILED) == "Failed on 1 server"


class TestItemIdLookupMissIsNotAWarning:
    """A server that hasn't indexed a file yet is the expected state right after an import: every lookup of every
    attempt hits it, which flooded the log with WARNING lines. The lookup says so at INFO; the
    line that ends a retry chain is the one that warns."""

    @staticmethod
    def _lookup(found: str | None) -> list[tuple[str, str]]:
        from media_preview_generator.processing.preview_publish import _resolve_item_id_for

        server = MagicMock()
        server.name = "Plex"
        server.find_item_id.return_value = found
        records: list[tuple[str, str]] = []
        sink = logger.add(lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG")
        try:
            assert _resolve_item_id_for(server, "/data/tv/Show/Show - S01E01.mkv", None) == found
        finally:
            logger.remove(sink)
        server.find_item_id.assert_called_once_with("/data/tv/Show/Show - S01E01.mkv")
        return records

    def test_miss_is_logged_at_info_not_warning(self):
        records = self._lookup(None)

        assert [level for level, _ in records if level not in ("INFO", "DEBUG")] == []
        misses = [(level, message) for level, message in records if "not found on Plex" in message]
        assert len(misses) == 1
        level, message = misses[0]
        assert level == "INFO"
        assert message.startswith("'Show - S01E01.mkv' not found on Plex (")
        assert message.endswith("Indexing may be delayed.")

    def test_hit_logs_no_miss_line(self):
        records = self._lookup("12345")

        assert [message for _, message in records if "not found on" in message] == []
        assert [level for level, _ in records if level not in ("INFO", "DEBUG")] == []


def _jellyfin_with_plugin(server_id: str) -> MagicMock:
    """A Jellyfin server with the Media Preview Bridge plugin: the only kind that is asked for an item id."""
    server = MagicMock()
    server.id = server_id
    server.name = server_id
    server.type = ServerType.JELLYFIN
    server.plugin_installed.return_value = True
    server.looks_up_item_id.return_value = True
    return server


class TestItemIdLookupPolicy:
    @pytest.mark.parametrize(
        ("server_type", "plugin", "hint", "expected", "looked_up"),
        [
            (ServerType.PLEX, None, None, None, False),
            (ServerType.EMBY, None, None, None, False),
            (ServerType.JELLYFIN, False, None, None, False),
            (ServerType.JELLYFIN, True, None, "item-42", True),
            # The ping got no answer: the file may still need registering, so it is looked up.
            (ServerType.JELLYFIN, None, None, "item-42", True),
            (ServerType.PLEX, None, "7", "7", False),
            (ServerType.EMBY, None, "7", "7", False),
            (ServerType.JELLYFIN, False, "7", "7", False),
        ],
        ids=[
            "plex",
            "emby",
            "jellyfin",
            "jellyfin-plugin",
            "jellyfin-plugin-unknown",
            "plex-hint",
            "emby-hint",
            "jellyfin-hint",
        ],
    )
    def test_only_jellyfin_with_the_plugin_is_asked(self, server_type, plugin, hint, expected, looked_up):
        from media_preview_generator.processing import preview_publish
        from media_preview_generator.servers import EmbyServer, JellyfinServer

        cls = {ServerType.PLEX: PlexServer, ServerType.EMBY: EmbyServer, ServerType.JELLYFIN: JellyfinServer}
        server = cls[server_type](
            ServerConfig(id="s-1", type=server_type, name="Server", enabled=True, url="", auth={})
        )
        if server_type is ServerType.JELLYFIN:
            server.plugin_installed = MagicMock(return_value=plugin)
        with patch.object(preview_publish, "_resolve_item_id_for", return_value="item-42") as lookup:
            resolved = preview_publish._make_item_id_resolver("/data/movies/x.mkv")(server, hint=hint)

        assert resolved == expected
        assert lookup.called is looked_up


class TestItemIdResolverMemoisation:
    """``_make_item_id_resolver`` caches per server for one dispatch: the freshness probe, the regenerate cleanup, the
    BIF-reuse probe and the publish loop all ask, and a Jellyfin lookup is a network round trip."""

    def test_same_server_queried_repeatedly_hits_backend_once(self):
        from media_preview_generator.processing import preview_publish

        with patch.object(preview_publish, "_resolve_item_id_for", return_value="item-42") as backend:
            resolve = preview_publish._make_item_id_resolver("/data/movies/x.mkv")
            server = _jellyfin_with_plugin("jelly-1")

            results = [resolve(server, hint=None) for _ in range(5)]

        assert results == ["item-42"] * 5
        assert backend.call_count == 1

    def test_different_servers_each_query_their_own_backend(self):
        from media_preview_generator.processing import preview_publish

        # A different id per server, so a cache shared between servers shows up as the wrong id.
        per_server = {"jelly-1": "j-1", "jelly-2": "j-2", "jelly-3": "j-3"}
        with patch.object(
            preview_publish,
            "_resolve_item_id_for",
            side_effect=lambda server, _path, _hint, _errors: per_server[server.id],
        ) as backend:
            resolve = preview_publish._make_item_id_resolver("/data/movies/x.mkv")

            results = [resolve(_jellyfin_with_plugin(sid), hint=None) for sid in per_server]

        assert results == ["j-1", "j-2", "j-3"]
        assert backend.call_count == 3

    def test_cache_remembers_none_for_not_in_library(self):
        """ "Not in this library" is a normal answer (Plex has the file, Jellyfin doesn't) and isn't asked twice."""
        from media_preview_generator.processing import preview_publish

        with patch.object(preview_publish, "_resolve_item_id_for", return_value=None) as backend:
            resolve = preview_publish._make_item_id_resolver("/data/movies/not_on_this_server.mkv")
            server = _jellyfin_with_plugin("jelly-1")

            results = [resolve(server, hint=None) for _ in range(4)]

        assert results == [None, None, None, None]
        assert backend.call_count == 1

    def test_cache_is_per_dispatch_not_global(self):
        """A second dispatch asks again, so an answer from before a library scan can't stick."""
        from media_preview_generator.processing import preview_publish

        with patch.object(preview_publish, "_resolve_item_id_for", return_value=None) as backend:
            server = _jellyfin_with_plugin("jelly-1")
            preview_publish._make_item_id_resolver("/data/movies/x.mkv")(server, hint=None)
            preview_publish._make_item_id_resolver("/data/movies/x.mkv")(server, hint=None)

        assert backend.call_count == 2


class TestPlexLocalPublishing:
    @pytest.mark.parametrize("regenerate", [False, True])
    @pytest.mark.parametrize("check_only", [False, True])
    @pytest.mark.parametrize("item_hint", [None, "42"])
    def test_unindexed_file_needs_no_plex_calls(
        self, mock_config, tmp_path, monkeypatch, regenerate, check_only, item_hint, queued_plex_refresh
    ):
        import requests

        from media_preview_generator.output.plex_bundle import PlexBundleAdapter
        from media_preview_generator.output.plex_hash import calculate_plex_hash

        media_file = _seed_canonical_file(tmp_path / "media")
        destination = plex_config_folder(tmp_path / "plex")
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="plex-1",
                    server_type=ServerType.PLEX,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_file.parent),), enabled=True)],
                    output={"adapter": "plex_bundle", "plex_config_folder": str(destination)},
                )
            ]
        )
        requests_made = []

        def reject_request(*args, **kwargs):
            requests_made.append((args, kwargs))
            raise requests.ConnectionError("Plex offline")

        monkeypatch.setattr(requests.sessions.Session, "request", reject_request)

        def extract(video_file, output_folder, *args, **kwargs):
            assert video_file == str(media_file)
            _populate_frames(output_folder, count=3)
            return generate_images_result(3)

        with patch(
            "media_preview_generator.processing.preview_frames.generate_images", side_effect=extract
        ) as generate:
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
                regenerate=regenerate,
                check_only=check_only,
                item_id_by_server={"plex-1": item_hint} if item_hint else None,
            )
        expected = PlexBundleAdapter.bundle_bif_path(str(destination), calculate_plex_hash(str(media_file)))
        assert requests_made == []
        if check_only:
            assert result.status is MultiServerStatus.NEEDS_GENERATION
            assert not expected.exists()
            generate.assert_not_called()
            queued_plex_refresh.assert_not_called()
        else:
            plex = registry.get("plex-1")
            queued_plex_refresh.assert_called_once_with(plex, str(media_file), item_hint, library_id="1")
            assert result.status is MultiServerStatus.PUBLISHED
            assert result.publishers[0].status is PublisherStatus.PUBLISHED
            assert result.publishers[0].output_paths == [expected]
            assert result.publishers[0].plex_refresh_requested is True
            assert expected.is_file()
            assert not list(expected.parent.glob("*.meta")), "a Plex bundle carries no note"
            assert generate.call_args.args[0] == str(media_file)
            assert generate.call_args.args[4] is mock_config

            def rerun(*, check_only_run: bool):
                queued_plex_refresh.reset_mock()
                with patch("media_preview_generator.processing.preview_frames.generate_images") as again:
                    outcome = process_canonical_path(
                        canonical_path=str(media_file),
                        registry=registry,
                        config=mock_config,
                        check_only=check_only_run,
                        item_id_by_server={"plex-1": item_hint} if item_hint else None,
                    )
                again.assert_not_called()
                assert outcome.status is MultiServerStatus.SKIPPED
                return outcome

            # The BIF is skipped with no note on disk; Plex is asked to analyze only when it shows no previews.
            for check_only_run in (True, False):
                with patch.object(PlexServer, "unshown_item", return_value="77") as unshown:
                    outcome = rerun(check_only_run=check_only_run)
                unshown.assert_called_once_with(str(media_file), item_hint)
                queued_plex_refresh.assert_called_once_with(plex, str(media_file), "77", library_id="1", quiet=True)
                assert outcome.publishers[0].plex_refresh_requested is True
                with patch.object(PlexServer, "unshown_item", return_value=None):
                    outcome = rerun(check_only_run=check_only_run)
                queued_plex_refresh.assert_not_called()
                assert outcome.publishers[0].plex_refresh_requested is False
                # A file already queued for, or given, an Analyze since the app started isn't asked about again.
                with (
                    patch(
                        "media_preview_generator.processing.publish_server.plex_refresh_asked", return_value=True
                    ) as asked,
                    patch.object(PlexServer, "unshown_item", return_value="77") as unshown,
                ):
                    outcome = rerun(check_only_run=check_only_run)
                unshown.assert_called_once_with(str(media_file), item_hint)
                asked.assert_called_once_with("plex-1", str(media_file), "77")
                queued_plex_refresh.assert_not_called()
                assert outcome.publishers[0].plex_refresh_requested is False

    def test_source_replaced_during_extraction_is_not_published(self, mock_config, tmp_path):
        from media_preview_generator.processing.frame_cache import get_frame_cache

        media_file = _seed_canonical_file(tmp_path / "media")
        destination = plex_config_folder(tmp_path / "plex")
        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="plex-1",
                    server_type=ServerType.PLEX,
                    libraries=[Library(id="1", name="Movies", remote_paths=(str(media_file.parent),), enabled=True)],
                    output={"adapter": "plex_bundle", "plex_config_folder": str(destination)},
                )
            ]
        )

        def extract(video_file, output_folder, *args, **kwargs):
            _populate_frames(output_folder, count=3)
            media_file.write_bytes(b"replacement video contents")
            return generate_images_result(3)

        with patch("media_preview_generator.processing.preview_frames.generate_images", side_effect=extract):
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
            )
        assert result.status is MultiServerStatus.FAILED
        assert "Source file changed" in result.message
        assert not list(destination.rglob("*.bif"))
        from media_preview_generator.processing.preview_sources import frame_extraction_key

        assert get_frame_cache().get(str(media_file), extraction_key=frame_extraction_key(mock_config)) is None


class TestOnARemoteNode:
    """A worker placed on a node gets its frames from the node; publishing still happens here."""

    @staticmethod
    def _registry(tmp_path: Path) -> ServerRegistry:
        movies = str(tmp_path / "data" / "movies")
        return ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="emby-1",
                    server_type=ServerType.EMBY,
                    libraries=[Library(id="1", name="Movies", remote_paths=(movies,), enabled=True)],
                    output={"adapter": "emby_sidecar"},
                )
            ],
        )

    def test_frames_come_from_the_node_and_the_bif_is_published_here(self, mock_config, tmp_path):
        from media_preview_generator.nodes import protocol, remote_ops
        from media_preview_generator.nodes.executor import Placement, placed_on

        media_dir = tmp_path / "data" / "movies" / "Test (2024)"
        media_file = _seed_canonical_file(media_dir)
        calls = []

        def run_on_node(op, app_path, params, *, gpu, artifact_to, **kwargs):
            calls.append((op, app_path, gpu))
            _populate_frames(artifact_to, count=5)
            return {"generate_images": [True, 5, False, 1.0, "1.0x", None], "failures": [], "slow_path": False}

        with (
            patch.object(remote_ops, "run_on_node", side_effect=run_on_node),
            patch("media_preview_generator.processing.preview_frames.generate_images") as local,
            placed_on(Placement("n1", "NAS")),
        ):
            result = process_canonical_path(
                canonical_path=str(media_file), registry=self._registry(tmp_path), config=mock_config
            )

        assert result.status is MultiServerStatus.PUBLISHED
        assert result.frame_count == 5
        local.assert_not_called()
        assert calls == [(protocol.OP_PREVIEW_FRAMES, str(media_file), None)]
        assert (media_dir / "Test (2024)-320-10.bif").exists()

    @pytest.mark.parametrize("not_visible", [False, True], ids=["node-gone", "file-not-visible"])
    def test_a_node_handing_the_file_back_reaches_the_worker_instead_of_failing_it(
        self, mock_config, tmp_path, not_visible
    ):
        from media_preview_generator.nodes import remote_ops
        from media_preview_generator.nodes.executor import (
            FileNotVisibleError,
            NodeUnavailableError,
            Placement,
            placed_on,
        )

        media_file = _seed_canonical_file(tmp_path / "data" / "movies" / "Test (2024)")
        exc = (
            FileNotVisibleError("n1", "NAS", "missing", "not under any mapping")
            if not_visible
            else NodeUnavailableError("n1", "NAS", "NAS stopped answering")
        )

        with (
            patch.object(remote_ops, "run_on_node", side_effect=exc),
            placed_on(Placement("n1", "NAS")),
            pytest.raises(type(exc)),
        ):
            process_canonical_path(
                canonical_path=str(media_file), registry=self._registry(tmp_path), config=mock_config
            )


def test_a_full_plex_queue_holds_a_new_previews_refresh_for_the_scheduler(monkeypatch):
    from media_preview_generator.processing import multi_server, plex_held_rereads, publish_server

    plex = SimpleNamespace(id="plex-1", name="Plex", type=multi_server.ServerType.PLEX)
    monkeypatch.setattr(publish_server, "_plex_library_id", lambda *_a: "7")
    monkeypatch.setattr(publish_server, "_log_held_refresh", lambda *_a: None)
    monkeypatch.setattr(publish_server, "enqueue_plex_refresh", lambda *_a, **_k: False)
    hold = MagicMock()
    monkeypatch.setattr(plex_held_rereads, "hold", hold)

    assert publish_server._refresh_after_publish(plex, "42", "/media/a.mkv", None, new_output=True) is True

    hold.assert_called_once_with("plex-1", "/media/a.mkv", item_id="42", library_id="7")


@pytest.mark.parametrize(
    ("held", "queued", "window_closed"),
    [(False, True, False), (False, False, False), (True, True, False), (False, True, True), (False, False, True)],
)
def test_a_catch_up_refresh_respects_the_hold_and_is_held_when_the_queue_is_full(
    monkeypatch, loguru_caplog, held, queued, window_closed
):
    """A file already waiting for Plex's maintenance window isn't asked about again, but its chapters still wait for
    that Analyze; a catch-up the full queue turns away is held too, or a folder of copies stays unshown."""
    from media_preview_generator.processing import multi_server, plex_held_rereads, publish_server

    plex = SimpleNamespace(
        id="plex-1", name="Plex", type=multi_server.ServerType.PLEX, unshown_item=MagicMock(return_value="42")
    )
    monkeypatch.setattr(publish_server, "_plex_library_id", lambda *_a: "7")
    monkeypatch.setattr(publish_server, "plex_refresh_asked", lambda *_a: False)
    monkeypatch.setattr(plex_held_rereads, "is_held", MagicMock(return_value=held))
    enqueue = MagicMock(return_value=queued)
    monkeypatch.setattr(publish_server, "enqueue_plex_refresh", enqueue)
    hold = MagicMock()
    monkeypatch.setattr(plex_held_rereads, "hold", hold)
    log_held = MagicMock(return_value=window_closed)
    monkeypatch.setattr(publish_server, "_log_held_refresh", log_held)

    requested = publish_server._refresh_after_publish(plex, None, "/media/a.mkv", None)

    plex_held_rereads.is_held.assert_called_once_with("plex-1", "/media/a.mkv")
    asking = [r for r in loguru_caplog.records if "asking it to re-read the file" in r.getMessage()]
    if held:
        enqueue.assert_not_called()
    else:
        enqueue.assert_called_once_with(plex, "/media/a.mkv", "42", library_id="7", quiet=True)
    # A re-read that waits for the window says so instead of claiming Plex is being asked now.
    assert len(asking) == (1 if queued and not held and not window_closed else 0)
    assert requested is True
    if queued or held:
        hold.assert_not_called()
    else:
        hold.assert_called_once_with("plex-1", "/media/a.mkv", item_id="42", library_id="7")
    # A file turned away also says when it is the maintenance window it waits for.
    assert log_held.call_count == (0 if held else 1)


@pytest.mark.parametrize("requested", [True, False], ids=["asked", "not-asked"])
def test_the_not_in_library_message_says_whether_a_scan_was_requested(tmp_path, requested):
    from media_preview_generator.output import BifBundle
    from media_preview_generator.processing.publish_server import publish_one

    server = MagicMock()
    server.name = "Jelly"
    server.trigger_refresh.return_value = requested
    adapter = MagicMock()
    adapter.needs_server_metadata.return_value = True
    bundle = BifBundle.for_lookup(str(tmp_path / "Film.mkv"))

    result = publish_one(server, adapter, bundle, None, skip_if_exists=True)

    assert result.status is PublisherStatus.SKIPPED_NOT_IN_LIBRARY
    assert ("A scan was requested" in result.message) is requested
    assert "will be retried" in result.message


class TestAServersUnusableFolderFailsOnlyThatServer:
    """A missing or unmounted preview folder fails its own server; nothing is built inside an empty mount point."""

    @staticmethod
    def _registry(tmp_path, *outputs):
        libraries = [Library(id="1", name="Movies", remote_paths=(str(tmp_path / "media"),), enabled=True)]
        return ServerRegistry.from_settings(
            [
                _server_config(server_id=f"s{index}", server_type=server_type, libraries=libraries, output=output)
                for index, (server_type, output) in enumerate(outputs)
            ]
        )

    def test_the_other_server_still_gets_its_preview(self, mock_config, tmp_path):
        media_file = _seed_canonical_file(tmp_path / "media")
        empty_mount = tmp_path / "plexcfg"
        empty_mount.mkdir()
        registry = self._registry(
            tmp_path,
            (ServerType.PLEX, {"adapter": "plex_bundle", "plex_config_folder": str(empty_mount)}),
            (ServerType.EMBY, {"adapter": "emby_sidecar"}),
        )
        with (
            patch("media_preview_generator.processing.preview_frames.generate_images", side_effect=_fake_extract()),
            patch.object(EmbyServer, "trigger_refresh"),
        ):
            result = process_canonical_path(str(media_file), registry, mock_config)

        rows = {row.server_id: row for row in result.publishers}
        assert rows["s0"].status is PublisherStatus.FAILED
        assert "no Media/localhost folder" in rows["s0"].message
        assert rows["s1"].status is PublisherStatus.PUBLISHED
        assert "s0: The Plex config folder" in result.message
        assert list(empty_mount.iterdir()) == []

    def test_a_current_preview_elsewhere_does_not_hide_it(self, mock_config, tmp_path):
        media_file = _seed_canonical_file(tmp_path / "media")
        (tmp_path / "media" / "Test (2024)-320-10.bif").write_bytes(b"current")
        registry = self._registry(
            tmp_path,
            (ServerType.PLEX, {"adapter": "plex_bundle", "plex_config_folder": ""}),
            (ServerType.EMBY, {"adapter": "emby_sidecar"}),
        )
        with patch.object(EmbyServer, "trigger_refresh"):
            result = process_canonical_path(str(media_file), registry, mock_config)

        assert result.status is MultiServerStatus.FAILED
        rows = {row.server_id: row.status for row in result.publishers}
        assert rows == {"s0": PublisherStatus.FAILED, "s1": PublisherStatus.SKIPPED_OUTPUT_EXISTS}
        assert "isn't set" in result.message

    @pytest.mark.parametrize(
        ("server_type", "output"),
        [
            (ServerType.PLEX, {"adapter": "plex_bundle", "plex_config_folder": "{empty}"}),
            (
                ServerType.JELLYFIN,
                {"adapter": "jellyfin_trickplay", "save_with_media": False, "jellyfin_config_folder": "{empty}"},
            ),
        ],
        ids=["plex", "off-media-jellyfin"],
    )
    def test_no_ffmpeg_when_no_server_can_take_the_preview(self, mock_config, tmp_path, server_type, output):
        media_file = _seed_canonical_file(tmp_path / "media")
        empty_mount = tmp_path / "config"
        empty_mount.mkdir()
        output = {key: str(empty_mount) if value == "{empty}" else value for key, value in output.items()}
        with patch("media_preview_generator.processing.preview_frames.generate_images") as extract:
            result = process_canonical_path(
                str(media_file), self._registry(tmp_path, (server_type, output)), mock_config
            )

        extract.assert_not_called()
        assert result.status is MultiServerStatus.FAILED
        assert [row.status for row in result.publishers] == [PublisherStatus.FAILED]
        assert list(empty_mount.iterdir()) == []
