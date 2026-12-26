"""The colours of a Dolby Vision Profile 5 file, read from real files with the installed MediaInfo."""

from pathlib import Path

import pytest

from media_preview_generator.processing.hdr_detection import track_dynamic_range
from media_preview_generator.processing.media_details import read_media_info

CLIPS = Path(__file__).parents[1] / "fixtures" / "media"


@pytest.mark.parametrize(
    ("clip", "transfer", "matrix", "primaries", "kind"),
    [
        ("dv_profile5_undeclared.mkv", None, None, None, "dv_profile5"),
        ("dv_profile5_declares_ipt.mkv", "PQ", "IPT-PQ-C2", "BT.2020", "dv_profile5"),
        ("dv_profile5_declares_pq.mkv", "PQ", "BT.2020 non-constant", "BT.2020", "hdr"),
    ],
)
def test_a_profile_5_file_keeps_the_colours_its_video_declares(clip, transfer, matrix, primaries, kind):
    """MediaInfo 26.12 answers PQ for all three; on the HDR10 path the first two come out green and purple."""
    (track,) = read_media_info(str(CLIPS / clip)).video_tracks

    assert track.hdr_format_profile == "dvhe.05"
    assert (track.transfer_characteristics, track.matrix_coefficients, track.color_primaries) == (
        transfer,
        matrix,
        primaries,
    )
    assert track_dynamic_range(track) == kind


def test_a_file_without_a_profile_5_record_keeps_what_mediainfo_says():
    (track,) = read_media_info(str(CLIPS / "hdr10_tiny.mkv")).video_tracks

    assert track.transfer_characteristics == "PQ"
    assert track.matrix_coefficients == "BT.2020 non-constant"
    assert track_dynamic_range(track) == "hdr"
