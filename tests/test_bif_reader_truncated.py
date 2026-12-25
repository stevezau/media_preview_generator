"""A BIF cut short in its image data raises instead of handing out short or empty frames."""

import os
import struct
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from media_preview_generator.bif_reader import read_bif_frame, read_bif_metadata, unpack_bif_to_jpegs
from media_preview_generator.output.journal import write_meta
from media_preview_generator.processing.frame_cache import reset_frame_cache
from media_preview_generator.processing.multi_server import PublisherStatus, process_canonical_path
from media_preview_generator.servers import Library, ServerRegistry, ServerType
from tests.conftest import write_bif
from tests.helpers.multi_server import populate_frames, seed_canonical_file, server_config

FRAMES = 4


@pytest.fixture
def bif(tmp_path) -> str:
    return write_bif(tmp_path / "in.bif", frames=FRAMES)


# In the middle of a frame, and exactly at a frame's start (that frame is empty, not short).
@pytest.mark.parametrize("bytes_into_the_frame", [5, 0], ids=["short_frame", "empty_frame"])
class TestFrameDataCutShort:
    CUT_FRAME = 2

    @pytest.fixture
    def cut_bif(self, bif, bytes_into_the_frame) -> str:
        os.truncate(bif, read_bif_metadata(bif).frame_offsets[self.CUT_FRAME] + bytes_into_the_frame)
        return bif

    def test_read_bif_frame_serves_the_whole_frames_and_raises_for_the_others(self, cut_bif):
        assert read_bif_frame(cut_bif, self.CUT_FRAME - 1).startswith(b"\xff\xd8\xff")
        for index in range(self.CUT_FRAME, FRAMES):
            with pytest.raises(ValueError, match=f"frame {index} is cut short"):
                read_bif_frame(cut_bif, index)

    def test_unpack_refuses_the_file_before_writing_a_frame(self, cut_bif, tmp_path):
        out = tmp_path / "frames"
        out.mkdir()

        with pytest.raises(ValueError, match="bad index table"):
            unpack_bif_to_jpegs(cut_bif, str(out))

        assert os.listdir(out) == []

    def test_metadata_still_reads(self, cut_bif):
        """``delete_preview`` takes a ValueError here for "Plex made this preview itself" and refuses to delete it."""
        assert read_bif_metadata(cut_bif).frame_count == FRAMES


@pytest.mark.parametrize(
    ("field_at", "value"),
    [(8, 1), (64 + 8, 0), (64 + 8 + 4, 20)],
    ids=["unknown-version", "timestamp-not-after-the-last", "offset-inside-the-index"],
)
def test_unpack_refuses_an_index_that_does_not_add_up(bif, tmp_path, field_at, value):
    """A frame copied to another server from an index like this would be another frame, or no image at all."""
    with open(bif, "r+b") as f:
        f.seek(field_at)
        f.write(struct.pack("<I", value))
    out = tmp_path / "frames"
    out.mkdir()

    with pytest.raises(ValueError, match="bad index table"):
        unpack_bif_to_jpegs(bif, str(out))

    assert os.listdir(out) == []
    assert read_bif_metadata(bif).frame_count == FRAMES


@pytest.mark.parametrize("size", [0, -1])
def test_read_bif_frame_raises_when_the_index_gives_the_frame_no_bytes(bif, size):
    """A size of -1 would read to the end of the file, and 0 would serve an empty image."""
    first_offset = read_bif_metadata(bif).frame_offsets[0]
    second_entry_offset_field = 64 + 8 + 4  # the header, the first index entry, the second entry's timestamp
    with open(bif, "r+b") as f:
        f.seek(second_entry_offset_field)
        f.write(struct.pack("<I", first_offset + size))

    with pytest.raises(ValueError, match="frame 0 is cut short"):
        read_bif_frame(bif, 0)


def test_reuse_falls_back_to_ffmpeg_when_the_other_servers_bif_is_cut_short(mock_config, tmp_path):
    reset_frame_cache()
    mock_config.working_tmp_folder = mock_config.tmp_folder = str(tmp_path / "tmp")
    mock_config.plex_bif_frame_interval = 10
    media_root = tmp_path / "movies"
    media_file = seed_canonical_file(media_root / "Cut (2024)", name="Cut (2024).mkv")
    os.utime(media_file, (1_700_000_000, 1_700_000_000))
    emby_bif = Path(write_bif(media_file.parent / "Cut (2024)-320-10.bif", frames=FRAMES))
    os.truncate(emby_bif, read_bif_metadata(str(emby_bif)).frame_offsets[2] + 5)
    write_meta([emby_bif], str(media_file), publisher="emby_sidecar")
    library = Library(id="1", name="Movies", remote_paths=(str(media_root),), enabled=True)
    registry = ServerRegistry.from_settings(
        [
            server_config(
                server_id="emby-1",
                server_type=ServerType.EMBY,
                libraries=[library],
                output={"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
            ),
            server_config(
                server_id="jelly-1",
                server_type=ServerType.JELLYFIN,
                libraries=[library],
                output={"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 10},
            ),
        ]
    )

    def fake_generate_images(video_file, output_folder, *args, **kwargs):
        populate_frames(output_folder, count=5)
        return (True, 5, "h264", 1.0, 30.0, None)

    try:
        with patch(
            "media_preview_generator.processing.multi_server.generate_images", side_effect=fake_generate_images
        ) as ffmpeg:
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config,
                item_id_by_server={"jelly-1": "jf-item-id"},
            )
    finally:
        reset_frame_cache()

    assert ffmpeg.call_count == 1
    statuses = {p.server_id: p.status for p in result.publishers}
    assert statuses["jelly-1"] in (PublisherStatus.PUBLISHED, PublisherStatus.PUBLISHED_PENDING_REGISTRATION)
    sheet = next((media_file.parent / "Cut (2024).trickplay").rglob("0.jpg"))
    Image.open(BytesIO(sheet.read_bytes())).verify()
