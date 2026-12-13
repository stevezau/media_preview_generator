"""The result message names where a cut-short file ends, so the cut shows in the job's file list."""

import pytest

from media_preview_generator.processing.multi_server import MultiServerResult, MultiServerStatus, with_cut_short_note
from tests.helpers.multi_server import emby_registry, populate_frames, seed_canonical_file

NOTE = "The file looks cut short at {clock}; the preview covers only that part."


class TestCutShortMessage:
    @pytest.mark.parametrize(
        ("cut_short_s", "clock"),
        [(632.1, "10:32"), (3725.9, "1:02:05")],
    )
    def test_message_names_the_cut(self, cut_short_s, clock):
        message = with_cut_short_note("Published to 1 server", MultiServerStatus.PUBLISHED, cut_short_s)

        assert message == f"Published to 1 server. {NOTE.format(clock=clock)}"

    def test_note_stands_alone_when_there_is_no_message(self):
        message = with_cut_short_note("", MultiServerStatus.PUBLISHED, 632.1)

        assert message == NOTE.format(clock="10:32")

    def test_complete_file_keeps_the_message(self):
        assert (
            with_cut_short_note("Published to 1 server", MultiServerStatus.PUBLISHED, None) == "Published to 1 server"
        )

    @pytest.mark.parametrize("status", [s for s in MultiServerStatus if s is not MultiServerStatus.PUBLISHED])
    def test_only_a_published_preview_gets_the_note(self, status):
        assert with_cut_short_note("Failed on 1 server", status, 632.1) == "Failed on 1 server"

    def test_result_carries_it_and_defaults_to_none(self):
        result = MultiServerResult(canonical_path="/x.mkv", status=MultiServerStatus.PUBLISHED)

        assert result.cut_short_s is None


@pytest.fixture
def config(mock_config, tmp_path):
    mock_config.working_tmp_folder = str(tmp_path / "tmp")
    mock_config.plex_bif_frame_interval = 6
    return mock_config


def _run(config, tmp_path, extract, *, node=None):
    from unittest.mock import patch

    from media_preview_generator.nodes.executor import placed_on
    from media_preview_generator.processing.multi_server import process_canonical_path

    media_file = seed_canonical_file(tmp_path / "data" / "movies" / "Test (2024)")
    # A placed worker's extraction goes to its node through ``remote_ops``, not to the local generator.
    target = "remote_ops.generate_images" if node else "generate_images"
    with (
        patch(f"media_preview_generator.processing.multi_server.{target}", side_effect=extract),
        placed_on(node),
    ):
        return process_canonical_path(canonical_path=str(media_file), registry=emby_registry(tmp_path), config=config)


@pytest.mark.parametrize("cut", [True, False])
def test_local_extraction_carries_the_cut_into_the_result(config, tmp_path, cut):
    def extract(video_file, output_folder, *args, cut_short_callback=None, **kwargs):
        populate_frames(output_folder, count=3)
        if cut:
            cut_short_callback(632.1)
        return (True, 3, False, 1.0, "1.0x", None)

    result = _run(config, tmp_path, extract)

    assert result.status is MultiServerStatus.PUBLISHED
    assert result.cut_short_s == (632.1 if cut else None)
    assert ("cut short at 10:32" in result.message) is cut


def test_a_node_run_gets_no_callback_and_no_note(config, tmp_path):
    """A node's extraction doesn't report where the file ends, so the result says nothing of it."""
    from media_preview_generator.nodes.executor import Placement

    seen: list[dict] = []

    def extract(video_file, output_folder, *args, **kwargs):
        seen.append(kwargs)
        populate_frames(output_folder, count=3)
        return (True, 3, False, 1.0, "1.0x", None)

    result = _run(config, tmp_path, extract, node=Placement("node-1", "Node"))

    assert result.status is MultiServerStatus.PUBLISHED
    assert "cut_short_callback" not in seen[0]
    assert result.cut_short_s is None
    assert "cut short" not in result.message
