"""What a file's result says when one of its servers gets no preview.

A write that fails, or a source that changes part-way, must not read as success because another server already had
its preview, and Plex's chapter thumbnails are still made while another server is failing.
"""

from __future__ import annotations

import errno
from unittest.mock import patch

import pytest
from loguru import logger

from media_preview_generator.output import EmbyBifAdapter
from media_preview_generator.processing import (
    chapters,
    preview_frames,
    preview_publish,
    publish_results,
    publish_server,
)
from media_preview_generator.processing import (
    multi_server as ms,
)
from media_preview_generator.processing.multi_server import process_canonical_path
from media_preview_generator.processing.publish_results import (
    MultiServerResult,
    MultiServerStatus,
    PublisherResult,
    PublisherStatus,
)
from media_preview_generator.servers import Library, ServerRegistry, ServerType
from tests.helpers.generate_images import generate_images_result
from tests.helpers.multi_server import populate_frames, seed_canonical_file, server_config


@pytest.fixture
def media(tmp_path):
    return seed_canonical_file(tmp_path / "movies", name="Movie.mkv")


def _registry(media, *types: ServerType, output: dict | None = None) -> ServerRegistry:
    libraries = [Library(id="1", name="Movies", remote_paths=(str(media.parent),), enabled=True)]
    registry = ServerRegistry.from_settings(
        [server_config(server_id=kind.value, server_type=kind, libraries=libraries, output=output) for kind in types]
    )
    if ServerType.JELLYFIN in types:
        # No server answers here, and an unanswered plugin check would leave the file waiting to be added.
        registry.get("jellyfin")._media_preview_bridge_installed = False
    return registry


def _generate(video_file, output_folder, *args, **kwargs):
    populate_frames(output_folder, count=3)
    return generate_images_result(3)


def _process(media, registry, config, **kwargs):
    with patch.object(preview_frames, "generate_images", side_effect=_generate):
        return process_canonical_path(str(media), registry, config, **kwargs)


def _row(server_id: str, status: PublisherStatus) -> PublisherResult:
    return PublisherResult(server_id=server_id, server_name=server_id, adapter_name="a", status=status)


EXISTS = PublisherStatus.SKIPPED_OUTPUT_EXISTS
FAILED = PublisherStatus.FAILED
WAITING = PublisherStatus.SKIPPED_NOT_IN_LIBRARY
WRITTEN = PublisherStatus.PUBLISHED


@pytest.mark.parametrize(
    ("statuses", "status", "message"),
    [
        ((EXISTS, FAILED), MultiServerStatus.FAILED, "Up to date on 1 server, failed on 1"),
        ((WAITING, FAILED), MultiServerStatus.FAILED, "Failed on 1 server, waiting for 1"),
        ((EXISTS, WAITING), MultiServerStatus.SKIPPED, "Up to date on 1 server, waiting for 1"),
        ((WRITTEN, FAILED), MultiServerStatus.PUBLISHED, "Published to 1 of 2 servers"),
        ((FAILED, FAILED), MultiServerStatus.FAILED, "Failed on 2 servers"),
        ((EXISTS, EXISTS), MultiServerStatus.SKIPPED, "Already up to date on 2 servers"),
    ],
)
def test_mixed_server_outcomes(media, mock_config, statuses, status, message):
    registry = _registry(media, ServerType.EMBY, ServerType.JELLYFIN)
    rows = [_row("emby", statuses[0]), _row("jellyfin", statuses[1])]

    with patch.object(preview_publish, "publish_one", side_effect=rows):
        result = _process(media, registry, mock_config)

    assert result.status is status
    assert result.message == message


def test_a_write_that_fails_beside_a_current_preview_fails_the_file(media, mock_config):
    registry = _registry(media, ServerType.EMBY, ServerType.JELLYFIN)
    # Without the plugin there is nothing to register, so Jellyfin's current preview needs no lookup.
    registry.get("jellyfin")._media_preview_bridge_installed = False
    first = _registry(media, ServerType.JELLYFIN)
    first.get("jellyfin")._media_preview_bridge_installed = False
    _process(media, first, mock_config)

    with patch.object(EmbyBifAdapter, "publish", side_effect=OSError(errno.EROFS, "Read-only file system")):
        result = _process(media, registry, mock_config)

    assert {p.server_id: p.status for p in result.publishers} == {"emby": FAILED, "jellyfin": EXISTS}
    assert result.status is MultiServerStatus.FAILED


def test_source_replaced_between_two_servers_keeps_both_rows(media, mock_config):
    registry = _registry(media, ServerType.EMBY, ServerType.JELLYFIN)
    publish_one = publish_server.publish_one

    def publish_then_replace(*args, **kwargs):
        row = publish_one(*args, **kwargs)
        media.write_bytes(b"a different, longer video")
        return row

    with patch.object(preview_publish, "publish_one", side_effect=publish_then_replace):
        result = _process(media, registry, mock_config)

    assert result.status is MultiServerStatus.FAILED
    assert [(p.server_id, p.status) for p in result.publishers] == [("emby", WRITTEN), ("jellyfin", FAILED)]
    assert result.publishers[1].message == result.message


@pytest.mark.parametrize(
    ("error", "level"), [(ValueError("no item id yet"), "INFO"), (KeyError("bug"), "WARNING")], ids=["expected", "bug"]
)
def test_an_output_path_that_cannot_be_worked_out_is_logged(media, mock_config, error, level):
    registry = _registry(media, ServerType.EMBY)
    records: list[tuple[str, str]] = []
    sink = logger.add(lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG")
    try:
        with (
            patch.object(EmbyBifAdapter, "compute_output_paths", side_effect=error),
            patch.object(preview_publish, "publish_one", return_value=_row("emby", FAILED)),
        ):
            _process(media, registry, mock_config)
    finally:
        logger.remove(sink)

    assert [lvl for lvl, msg in records if msg.startswith("Needs a new preview")] == [level]


@pytest.mark.parametrize(("source_changed", "chapters_made"), [(False, True), (True, False)])
def test_plex_chapter_thumbnails_after_a_failed_file(media, mock_config, source_changed, chapters_made):
    registry = _registry(
        media,
        ServerType.PLEX,
        output={"adapter": "plex_bundle", "plex_config_folder": "/cfg", "chapter_thumbnails": True},
    )
    message = publish_results.SOURCE_CHANGED_MESSAGE if source_changed else "Up to date on 1 server, failed on 1"
    previews = MultiServerResult(
        canonical_path=str(media),
        status=MultiServerStatus.FAILED,
        publishers=[_row("plex", EXISTS), _row("emby", FAILED)],
        message=message,
    )
    plan = chapters.ChapterPlan.__new__(chapters.ChapterPlan)
    made = chapters.ChapterOutcome("ready", 1, 1, "Chapter thumbnails ready")

    with (
        patch.object(ms, "process_canonical_path_previews", return_value=previews),
        patch.object(ms, "wait_for_plex_refresh", return_value=True),
        patch.object(chapters, "prepare_chapters", return_value=plan),
        patch.object(chapters, "chapter_work_needed", return_value=True),
        patch.object(chapters, "publish_chapters", return_value=made) as publish,
        patch.object(ms, "same_source", return_value=True),
    ):
        object.__setattr__(plan, "source_fingerprint", None)
        object.__setattr__(plan, "server", registry.get("plex"))
        object.__setattr__(plan, "target", None)
        object.__setattr__(plan, "outcome", chapters.ChapterOutcome("queued", total=1))
        result = process_canonical_path(str(media), registry, mock_config)

    assert publish.called is chapters_made
    assert result.status is MultiServerStatus.FAILED
    assert result.message == message
