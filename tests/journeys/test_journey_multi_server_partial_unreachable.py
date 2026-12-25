"""Multi-server reliability under partial failure.

User journey: 3 servers configured (Plex + Emby + Jellyfin), all own the
same canonical_path. One server is down (network down, ConnectionError on
publish). Expected outcome:

  - The 2 healthy publishers succeed and write their outputs.
  - The 1 down publisher reports FAILED with a clear message.
  - The aggregate ``MultiServerStatus`` is ``PUBLISHED`` (not FAILED) —
    the run is a partial success, not a total failure.
  - The summary message reads "Published to 2 of 3 servers".

Why this matters: a regression that aborts the whole dispatch on the
first publisher exception would silently strand the user — they'd see
"FAILED" on a run where 2 out of 3 servers actually got their previews.
This test pins the per-publisher try/except contract of
``processing/multi_server.py`` ``_publish_one`` (each publisher's
compute_output_paths and publish are wrapped independently).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import MultiServerStatus, PublisherStatus
from media_preview_generator.servers import Library, ServerRegistry, ServerType
from media_preview_generator.servers.jellyfin import JellyfinServer
from tests.helpers.generate_images import generate_images_result
from tests.helpers.multi_server import populate_frames, seed_canonical_file, server_config

pytestmark = pytest.mark.journey


def test_one_publisher_unreachable_others_succeed_aggregate_is_published(mock_config, tmp_path):
    """The journey: 3 publishers configured, Emby is unreachable
    (ConnectionError on publish), Plex + Jellyfin succeed. Aggregate
    must be PUBLISHED (not FAILED) and individual publisher rows must
    correctly report their per-server outcome.

    Catches: regression that lets one publisher's exception bubble up
    and abort the whole dispatch (D-style "all-or-nothing" bug) — would
    silently lose preview generation for ALL servers when only one is
    actually down.
    """
    media_dir = tmp_path / "data" / "movies"
    media_file = seed_canonical_file(media_dir)
    media_root = str(media_dir)
    plex_config = str(tmp_path / "plex_config")
    (Path(plex_config) / "Media" / "localhost").mkdir(parents=True)

    # Three servers, all owning the same path. Plex + Jellyfin will
    # publish successfully; Emby's adapter will raise on publish.
    registry = ServerRegistry.from_settings(
        [
            server_config(
                server_id="plex-1",
                server_type=ServerType.PLEX,
                libraries=[Library(id="1", name="Movies", remote_paths=(media_root,), enabled=True)],
                output={
                    "adapter": "plex_bundle",
                    "plex_config_folder": plex_config,
                    "frame_interval": 10,
                },
            ),
            server_config(
                server_id="emby-down",
                server_type=ServerType.EMBY,
                libraries=[Library(id="2", name="Movies", remote_paths=(media_root,), enabled=True)],
            ),
            server_config(
                server_id="jelly-1",
                server_type=ServerType.JELLYFIN,
                libraries=[Library(id="3", name="Movies", remote_paths=(media_root,), enabled=True)],
            ),
        ],
    )

    def fake_generate_images(video_file, output_folder, *args, **kwargs):
        populate_frames(output_folder, 3)
        return generate_images_result(3)

    # Provide hint for Plex (so it doesn't hit /tree) and Jellyfin (so it
    # doesn't take the SKIPPED_NOT_IN_LIBRARY branch). No hint for Emby —
    # Emby sidecar doesn't need an item_id (pure path adapter).
    item_id_by_server = {"plex-1": "rk-1", "jelly-1": "jelly-id-1"}

    # Patch Emby's adapter publish to raise — simulates "Emby server is
    # down / disk full / permission error" mid-publish.
    from media_preview_generator.output.emby_sidecar import EmbyBifAdapter

    def fake_emby_publish(self, bundle, output_paths):
        raise requests.ConnectionError("Connection refused — Emby server unreachable")

    with (
        patch(
            "media_preview_generator.processing.preview_publish.generate_images",
            side_effect=fake_generate_images,
        ),
        patch.object(EmbyBifAdapter, "publish", autospec=True, side_effect=fake_emby_publish),
        # Jellyfin is the healthy one: it answers when told about its new preview.
        patch.object(JellyfinServer, "_request", return_value=MagicMock(status_code=204)),
    ):
        result = process_canonical_path(
            canonical_path=str(media_file),
            registry=registry,
            config=mock_config,
            item_id_by_server=item_id_by_server,
        )

    # Aggregate status: PUBLISHED (at least one publisher succeeded)
    assert result.status is MultiServerStatus.PUBLISHED, (
        f"Aggregate status must be PUBLISHED when ≥1 publisher succeeds; "
        f"got {result.status}. A FAILED here = the dispatcher aborted on Emby's "
        f"ConnectionError instead of isolating per-publisher failures."
    )

    # Per-publisher breakdown: 2 PUBLISHED + 1 FAILED, NOT 3 FAILED.
    statuses = {p.server_id: p.status for p in result.publishers}
    assert len(statuses) == 3, f"All 3 publishers must report; got {len(statuses)}: {statuses!r}"
    assert statuses["plex-1"] is PublisherStatus.PUBLISHED, (
        f"Plex must publish successfully despite Emby being down; got {statuses['plex-1']}"
    )
    assert statuses["jelly-1"] is PublisherStatus.PUBLISHED, (
        f"Jellyfin must publish successfully despite Emby being down; got {statuses['jelly-1']}"
    )
    assert statuses["emby-down"] is PublisherStatus.FAILED, (
        f"Emby must report FAILED (ConnectionError); got {statuses['emby-down']}"
    )

    # The Emby row must carry the cause, so a user reading its pill can tell why that server got nothing.
    emby_row = next(p for p in result.publishers if p.server_id == "emby-down")
    assert "Connection refused" in emby_row.message, emby_row.message
    assert result.message == "Published to 2 of 3 servers"


def test_all_publishers_fail_aggregate_is_failed(mock_config, tmp_path):
    """Mirror test for the bottom edge: when ALL publishers fail, aggregate
    rolls up to FAILED (not PUBLISHED). Without this assertion, a
    regression that always returned PUBLISHED would leave users thinking
    everything succeeded when nothing did.
    """
    media_dir = tmp_path / "data" / "movies"
    media_file = seed_canonical_file(media_dir)
    media_root = str(media_dir)

    registry = ServerRegistry.from_settings(
        [
            server_config(
                server_id="emby-1",
                server_type=ServerType.EMBY,
                libraries=[Library(id="1", name="Movies", remote_paths=(media_root,), enabled=True)],
            ),
            server_config(
                server_id="emby-2",
                server_type=ServerType.EMBY,
                libraries=[Library(id="2", name="Movies", remote_paths=(media_root,), enabled=True)],
            ),
        ],
    )

    def fake_generate_images(video_file, output_folder, *args, **kwargs):
        populate_frames(output_folder, 3)
        return generate_images_result(3)

    from media_preview_generator.output.emby_sidecar import EmbyBifAdapter

    def fake_publish_fails(self, bundle, output_paths):
        raise OSError("Disk full")

    with (
        patch(
            "media_preview_generator.processing.preview_publish.generate_images",
            side_effect=fake_generate_images,
        ),
        patch.object(EmbyBifAdapter, "publish", autospec=True, side_effect=fake_publish_fails),
    ):
        result = process_canonical_path(
            canonical_path=str(media_file),
            registry=registry,
            config=mock_config,
        )

    assert result.status is MultiServerStatus.FAILED, (
        f"Aggregate must be FAILED when all publishers fail; got {result.status}"
    )
    statuses = {p.server_id: p.status for p in result.publishers}
    assert all(s is PublisherStatus.FAILED for s in statuses.values()), (
        f"All publishers must report FAILED; got {statuses}"
    )
