"""Telling HDR and Dolby Vision files from SDR ones."""

import json
import os
import shutil
import xml.etree.ElementTree as ET
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from media_preview_generator.processing.failures import failure_scope
from media_preview_generator.processing.generator import generate_images
from media_preview_generator.processing.hdr_detection import dynamic_range, is_hdr_transfer
from media_preview_generator.processing.hdr_detection import is_dolby_vision as _is_dolby_vision
from media_preview_generator.processing.keyframes import video_duration_seconds
from media_preview_generator.processing.media_details import _video_details_from_ffprobe, read_media_info
from tests.helpers.ffprobe_through_run import ffprobe_through_run  # noqa: F401 - a fixture
from tests.helpers.scripted_ffmpeg import _safe_keyframe_probe  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("ffprobe_through_run")


class TestDetailsMediaInfoCantRead:
    """A tag MediaInfo writes into its XML as it is (U+FFFF in a title) makes pymediainfo raise ``ParseError``; FFmpeg
    reads the file fine, so it gets its thumbnails without the details rather than failing."""

    def test_the_file_gets_its_thumbnails_and_one_warning_naming_it(
        self, video_mediainfo_cant_read, mock_config, tmp_path
    ):
        mock_config.ffmpeg_path = shutil.which("ffmpeg")
        mock_config.thumbnail_interval = 1
        warnings: list[str] = []
        sink = logger.add(lambda m: warnings.append(m.record["message"]), level="WARNING")
        try:
            with failure_scope("mediainfo-cant-read"):
                success, image_count, *_ = generate_images(
                    video_mediainfo_cant_read, str(tmp_path / "frames"), None, None, mock_config
                )
        finally:
            logger.remove(sink)
        assert success and image_count >= 3
        assert len(os.listdir(tmp_path / "frames")) == image_count
        assert len(warnings) == 1 and video_mediainfo_cant_read in warnings[0], warnings


class TestDetailsMediaInfoCantReadKeepsHdr:
    """When MediaInfo's answer can't be read, ffprobe still tells an HDR file from an SDR one."""

    def test_hdr10_clip_is_still_seen_as_hdr(self, hdr10_video_mediainfo_cant_read):
        track = read_media_info(hdr10_video_mediainfo_cant_read).video_tracks[0]
        assert is_hdr_transfer(track.transfer_characteristics)

    def test_hdr10_clip_gets_the_tone_mapping_path(self, hdr10_video_mediainfo_cant_read, mock_config, tmp_path):
        mock_config.ffmpeg_path = shutil.which("ffmpeg")
        mock_config.thumbnail_interval = 1
        infos: list[str] = []
        sink = logger.add(lambda m: infos.append(m.record["message"]), level="INFO")
        try:
            with failure_scope("mediainfo-cant-read-hdr"):
                success, *_ = generate_images(
                    hdr10_video_mediainfo_cant_read, str(tmp_path / "frames"), None, None, mock_config
                )
        finally:
            logger.remove(sink)
        assert success
        assert any("HDR transfer detected" in m for m in infos), infos

    @pytest.mark.parametrize(
        "side_data,expected",
        [
            pytest.param(
                [{"dv_profile": 5, "dv_bl_signal_compatibility_id": 0}],
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.05"},
                id="dv-p5",
            ),
            pytest.param(
                [{"dv_profile": 8, "dv_bl_signal_compatibility_id": 1}],
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08", "Transfer_characteristics": "PQ"},
                id="dv-p8-hdr10-base",
            ),
        ],
    )
    def test_side_data_is_mapped_to_mediainfo_fields(self, side_data, expected):
        stream = json.dumps({"streams": [{"color_transfer": "unknown", "side_data_list": side_data}]})
        with patch("media_preview_generator.processing.media_details.ffprobe_output", return_value=stream):
            assert _video_details_from_ffprobe("x.mkv") == expected

    @pytest.mark.parametrize(
        "color_transfer,compat_id,expected",
        [
            pytest.param(
                "bt709",
                1,
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08", "Transfer_characteristics": "BT.709"},
                id="sdr-curve-beats-compat-id",
            ),
            pytest.param(
                "smpte2084",
                0,
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08", "Transfer_characteristics": "PQ"},
                id="pq",
            ),
            pytest.param(
                "bt2020-10",
                4,
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08", "Transfer_characteristics": "HLG"},
                id="curve-not-in-table-is-undeclared",
            ),
            pytest.param(
                "unspecified",
                0,
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08"},
                id="p5-unspecified",
            ),
            pytest.param(None, 0, {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08"}, id="p5-absent"),
            pytest.param(
                None,
                1,
                {"HDR_format": "Dolby Vision", "HDR_Format_Profile": "dvhe.08", "Transfer_characteristics": "PQ"},
                id="p81-absent",
            ),
        ],
    )
    def test_the_streams_declared_transfer_beats_the_dv_compatibility_id(self, color_transfer, compat_id, expected):
        stream = {"side_data_list": [{"dv_profile": 8, "dv_bl_signal_compatibility_id": compat_id}]}
        if color_transfer is not None:
            stream["color_transfer"] = color_transfer
        with patch(
            "media_preview_generator.processing.media_details.ffprobe_output",
            return_value=json.dumps({"streams": [stream]}),
        ):
            assert _video_details_from_ffprobe("x.mkv") == expected

    @pytest.mark.parametrize(
        "ffprobe_name,mediainfo_name",
        [
            ("smpte170m", "BT.601"),
            ("bt470m", "BT.470 System M"),
            ("bt470bg", "BT.470 System B/G"),
            ("smpte240m", "SMPTE 240M"),
            ("iec61966-2-1", "sRGB/sYCC"),
        ],
    )
    def test_other_sdr_curves_use_mediainfos_names(self, ffprobe_name, mediainfo_name):
        stream = {"color_transfer": ffprobe_name}
        with patch(
            "media_preview_generator.processing.media_details.ffprobe_output",
            return_value=json.dumps({"streams": [stream]}),
        ):
            assert _video_details_from_ffprobe("x.mkv") == {"Transfer_characteristics": mediainfo_name}

    def test_an_av1_stream_gets_an_av1_profile_tag(self):
        stream = {"codec_name": "av1", "side_data_list": [{"dv_profile": 10, "dv_bl_signal_compatibility_id": 0}]}
        with patch(
            "media_preview_generator.processing.media_details.ffprobe_output",
            return_value=json.dumps({"streams": [stream]}),
        ):
            assert _video_details_from_ffprobe("x.mkv") == {
                "HDR_format": "Dolby Vision",
                "HDR_Format_Profile": "dav1.10",
            }

    @pytest.mark.parametrize(
        ("stream", "container", "expected"),
        [
            ({"duration": "1500.040000"}, {"duration": "1560.0"}, "1500040"),
            # Matroska states a length only for the whole file.
            ({}, {"duration": "7200.5"}, "7200500"),
            ({"duration": "N/A"}, {}, None),
            ({}, {}, None),
        ],
        ids=["the-streams-own", "the-containers", "not-a-number", "none"],
    )
    def test_the_length_is_kept_in_milliseconds(self, stream, container, expected):
        answer = json.dumps({"streams": [stream], "format": container})
        with patch("media_preview_generator.processing.media_details.ffprobe_output", return_value=answer):
            assert _video_details_from_ffprobe("x.mkv").get("Duration") == expected

    def test_a_real_file_keeps_its_length(self, hdr10_video_mediainfo_cant_read):
        """Without it the keyframe probe reads the whole file and a cut-short file isn't noticed."""
        length_s = video_duration_seconds(read_media_info(hdr10_video_mediainfo_cant_read))

        assert length_s == pytest.approx(4.0, abs=0.1)

    def test_the_profile_tag_reaches_the_video_track(self):
        stream = {"color_transfer": "bt709", "side_data_list": [{"dv_profile": 8, "dv_bl_signal_compatibility_id": 1}]}
        with (
            patch("media_preview_generator.processing.media_details.MediaInfo.parse", side_effect=ET.ParseError),
            patch(
                "media_preview_generator.processing.media_details.ffprobe_output",
                return_value=json.dumps({"streams": [stream]}),
            ),
        ):
            track = read_media_info("x.mkv").video_tracks[0]
        assert (track.hdr_format, track.hdr_format_profile, track.transfer_characteristics) == (
            "Dolby Vision",
            "dvhe.08",
            "BT.709",
        )

    def test_a_file_ffprobe_cant_read_is_one_track_with_no_details(self):
        with patch("media_preview_generator.processing.media_details.ffprobe_output", return_value=None):
            assert _video_details_from_ffprobe("x.mkv") == {}


class TestDynamicRange:
    """The one classifier every decision site shares.

    Field triples are real ``(hdr_format, hdr_format_profile, transfer_characteristics)`` values from libmediainfo
    24.12.  Dolby Vision is SDR only when the video declares an SDR curve and the profile tag isn't Profile 5.
    """

    @pytest.mark.parametrize(
        "hdr_format,profile,transfer,expected",
        [
            # True Profile 5 (IPTPQc2): the stream declares no transfer.
            pytest.param("Dolby Vision", "dvhe.05", None, "dv_profile5", id="p5"),
            pytest.param("Dolby Vision / Dolby Vision", "dvhe.05 / dvhe.05", None, "dv_profile5", id="p5-listed-twice"),
            pytest.param("Dolby Vision", "dvhe.08", None, "dv_profile5", id="dv-no-transfer"),
            pytest.param("Dolby Vision", None, "", "dv_profile5", id="dv-empty-transfer"),
            pytest.param("Dolby Vision", None, "None", "dv_profile5", id="dv-none-string-transfer"),
            pytest.param("Dolby Vision", None, "Unspecified", "dv_profile5", id="dv-unspecified"),
            pytest.param("Dolby Vision", None, " unspecified ", "dv_profile5", id="dv-unspecified-padded-lowercase"),
            # PQ or HLG is HDR whatever the profile says: a Profile 5 tag on an HDR10 base is tone mapped.
            pytest.param("Dolby Vision", "dvhe.08", "PQ", "hdr", id="p8-no-st2086"),
            pytest.param("Dolby Vision / SMPTE ST 2086", "dvhe.05 / ", "PQ", "hdr", id="p5-tag-hdr10-base"),
            pytest.param("Dolby Vision / SMPTE ST 2094 App 4", "dvhe.08 / ", "PQ", "hdr", id="p8-hdr10plus"),
            pytest.param("Dolby Vision", "dvhe.08", "HLG", "hdr", id="p84-hlg"),
            pytest.param("Dolby Vision / SMPTE ST 2086", "dvhe.07 / ", "PQ", "hdr", id="p7"),
            pytest.param("Dolby Vision", "dvhe.08", "SMPTE ST 2084", "hdr", id="standard-name"),
            pytest.param("SMPTE ST 2086", None, "PQ", "hdr", id="hdr10"),
            pytest.param(None, None, "HLG", "hdr", id="hlg-no-hdr-format"),
            pytest.param(None, None, "PQ", "hdr", id="pq-no-hdr-format"),
            # Dolby Vision on an SDR curve with a non-5 profile.
            pytest.param("Dolby Vision", "dvhe.08", "BT.709", "sdr", id="dv-record-on-bt709"),
            pytest.param("Dolby Vision", "dvhe.08 / ", "BT.709", "sdr", id="dv-profile-trailing-separator"),
            pytest.param("Dolby Vision", "dvhe.08", "BT.601", "sdr", id="dv-bt601"),
            pytest.param("Dolby Vision", "dvh1.08", " bt.709 ", "sdr", id="dv-padded-lowercase-curve"),
            # Either signal missing or disagreeing keeps the Profile 5 path.
            pytest.param("Dolby Vision", "dvhe.05", "BT.709", "dv_profile5", id="p5-tag-bt709"),
            pytest.param("Dolby Vision", "dvh1.05", "BT.709", "dv_profile5", id="p5-dvh1-bt709"),
            pytest.param("Dolby Vision", "dvhe.05.06", "BT.709", "dv_profile5", id="p5-tag-with-level"),
            pytest.param("Dolby Vision", "dav1.10.09", "BT.709", "dv_profile5", id="av1-10-tag-with-level"),
            pytest.param("Dolby Vision", "dvhe.08.06", "BT.709", "sdr", id="p8-tag-with-level"),
            pytest.param("Dolby Vision", None, "BT.709", "dv_profile5", id="no-profile-bt709"),
            pytest.param("Dolby Vision", "", "BT.709", "dv_profile5", id="empty-profile-bt709"),
            pytest.param("Dolby Vision", " / ", "BT.709", "dv_profile5", id="blank-profile-bt709"),
            pytest.param("Dolby Vision", "dav1.10", "BT.709", "dv_profile5", id="av1-10-bt709"),
            pytest.param("Dolby Vision", "dvhe.08 / dvhe.05", "BT.709", "dv_profile5", id="second-tag-p5"),
            pytest.param("Dolby Vision", "dvhe.08", "BT.2020 (10-bit)", "dv_profile5", id="not-an-sdr-curve"),
            # Not Dolby Vision.
            pytest.param("SMPTE ST 2086", None, None, "hdr", id="other-format-no-transfer"),
            pytest.param("SMPTE ST 2086", None, "BT.709", "hdr", id="other-format-sdr-transfer"),
            pytest.param("SMPTE ST 2094 App 4", None, "PQ", "hdr", id="hdr10plus"),
            pytest.param(None, None, "BT.709", "sdr", id="sdr"),
            pytest.param(None, None, None, "sdr", id="nothing"),
            pytest.param("None", None, None, "sdr", id="none-string-format"),
            pytest.param("", None, "", "sdr", id="empty"),
        ],
    )
    def test_classification(self, hdr_format, profile, transfer, expected) -> None:
        assert dynamic_range(hdr_format, profile, transfer) == expected

    def test_a_profile_that_is_not_a_string_counts_as_absent(self) -> None:
        assert dynamic_range("Dolby Vision", MagicMock(), "BT.709") == "dv_profile5"


class TestIsDolbyVision:
    """Test _is_dolby_vision detection for all DV content."""

    @pytest.mark.parametrize(
        "hdr_format,expected",
        [
            # DV Profile 5 (no backward compat)
            ("Dolby Vision, Version 1.0, dvhe.05.06, BL+EL+RPU", True),
            # DV Profile 8 with HDR10 compat
            (
                "Dolby Vision, Version 1.0, dvhe.08.06, BL+RPU, HDR10 compatible / SMPTE ST 2086",
                True,
            ),
            # DV Profile 7 with HDR10 compat
            ("Dolby Vision / HDR10 / SMPTE ST 2086", True),
            # DV with HLG compat
            ("Dolby Vision, HLG compatible", True),
            # DV + HDR10+
            (
                "Dolby Vision, Version 1.0, dvhe.08.06, BL+RPU, HDR10 compatible / SMPTE ST 2094 App 4",
                True,
            ),
            # Plain HDR10 (no DV) → False
            ("HDR10", False),
            ("SMPTE ST 2086, HDR10 compatible / SMPTE ST 2094 App 4", False),
            # Plain HLG → False
            ("HLG", False),
            # None / empty → False
            (None, False),
            ("None", False),
            ("", False),
        ],
    )
    def test_detection(self, hdr_format: str, expected: bool) -> None:
        """_is_dolby_vision correctly identifies any DV content."""
        assert _is_dolby_vision(hdr_format) is expected


class TestIsHdrTransfer:
    """is_hdr_transfer classifies MediaInfo's transfer_characteristics value."""

    @pytest.mark.parametrize(
        "transfer,expected",
        [
            ("PQ", True),
            ("HLG", True),
            # The standards' own names for the same two curves.
            ("SMPTE ST 2084", True),
            ("ARIB STD-B67", True),
            (" pq ", True),
            ("BT.709", False),
            ("BT.601", False),
            # BT.2020's own transfer is an SDR gamma curve, not HDR.
            ("BT.2020 (10-bit)", False),
            ("BT.2020 (12-bit)", False),
            ("Linear", False),
            (None, False),
            ("", False),
        ],
    )
    def test_detection(self, transfer: str | None, expected: bool) -> None:
        assert is_hdr_transfer(transfer) is expected
