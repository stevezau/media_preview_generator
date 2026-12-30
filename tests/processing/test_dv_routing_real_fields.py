"""Dolby Vision routing driven by the MediaInfo fields real library files carry.

Every row except ``p84_hlg`` and ``hdr10`` is copied from a real media file, as read by libmediainfo
24.12; ``read_media_info`` gives the same fields from 26.12 (``test_media_details.py``).  Those two are
synthetic: MediaInfo's shape for formats no surveyed file had.  MediaInfo keeps the profile tag in
``HDR_Format_Profile``; ``hdr_format`` never contains ``dvhe.05``.  The composite text
``"Dolby Vision, Version 1.0, dvhe.05.06, BL+RPU"`` is what MediaInfo prints for humans, not what the app reads.

The routing rule under test: the transfer the video declares decides.  PQ or HLG is HDR.  Dolby Vision that declares
no transfer takes the Profile 5 path.  Dolby Vision that declares another transfer (BT.709) is SDR, processed with no
tone mapping.  An ``SMPTE ST 2086`` entry only means HDR10 metadata is present, so it must not decide.
"""

from unittest.mock import MagicMock, mock_open, patch

import pytest

from media_preview_generator.gpu import VulkanProbeResult
from media_preview_generator.processing import ffmpeg_runner
from media_preview_generator.processing.filter_chain import DV5_PATH_LIBPLACEBO, build_dv5_vf
from media_preview_generator.processing.generator import generate_images
from tests.helpers.dv_rows import DV5, HDR, REAL_ROWS, Row

HW_VULKAN = VulkanProbeResult(device="Quadro P5000 (discrete) (0x1bb0)", is_software=False)
SW_VULKAN = VulkanProbeResult(device="llvmpipe (LLVM 18.1.3, 256 bits) (software) (0x0)", is_software=True)

FPS = "fps=fps=0.2:round=up:start_time=0"
SCALE = "scale=w=320:h=240:force_original_aspect_ratio=decrease"
TONEMAP = (
    "zscale=t=linear:npl=100,format=gbrpf32le,"
    "zscale=p=bt709,tonemap=hable:desat=0,"
    "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
)
SDR_VF = f"{FPS},setparams=color_trc=bt709,{SCALE}"
HDR_VF = f"{FPS},{SCALE}:force_divisible_by=2,{TONEMAP}"
DV5_VF = build_dv5_vf(path_kind=DV5_PATH_LIBPLACEBO, tonemap_algorithm="hable", fps_value=0.2, base_scale=SCALE)


def _run(row: Row, temp_dir: str, mock_config: MagicMock, vulkan: VulkanProbeResult) -> tuple[list[str], dict]:
    """Run ``generate_images`` on CPU and return the first FFmpeg argv and the kwargs of the runner factory."""
    track = MagicMock(
        hdr_format=row.hdr_format,
        hdr_format_profile=row.hdr_format_profile,
        hdr_format_compatibility=row.hdr_format_compatibility,
        transfer_characteristics=row.transfer_characteristics,
        frame_rate="23.976",
    )
    info = MagicMock()
    info.video_tracks = [track]

    proc = MagicMock()
    proc.poll.side_effect = [None, 0]
    proc.returncode = 0

    def fake_glob(pattern: str) -> list[str]:
        if "img*.jpg" in pattern:
            return [f"{temp_dir}/img-000001.jpg"]
        if pattern.endswith("*.jpg"):
            return [f"{temp_dir}/0000000000.jpg"]
        return []

    with (
        patch("media_preview_generator.processing.media_details.MediaInfo") as mi,
        patch("subprocess.Popen", return_value=proc) as popen,
        patch("subprocess.run", return_value=MagicMock(returncode=0)),
        patch("media_preview_generator.processing.generator.os.rename"),
        patch("media_preview_generator.processing.generator.os.remove"),
        patch("os.path.exists", return_value=True),
        patch("builtins.open", new_callable=mock_open),
        patch("time.sleep"),
        patch("media_preview_generator.processing.generator.glob.glob", side_effect=fake_glob),
        patch("media_preview_generator.processing.ffmpeg_exits._detect_codec_error", return_value=False),
        # Keyframes every second: the keyframe-only fast path stays on unless the route forbids it.
        patch("media_preview_generator.processing.generator.probe_max_keyframe_gap", return_value=1.0),
        patch("media_preview_generator.gpu.vulkan_probe.get_vulkan_device_info", return_value=vulkan),
        patch.object(ffmpeg_runner, "create_ffmpeg_runner", wraps=ffmpeg_runner.create_ffmpeg_runner) as runner,
    ):
        mi.parse.return_value = info
        success, *_ = generate_images("/test/video.mkv", temp_dir, None, None, mock_config)
    assert success is True
    runner.assert_called_once()
    return popen.call_args_list[0][0][0], runner.call_args.kwargs


class TestDvRoutingOnRealMediaInfoFields:
    @pytest.mark.parametrize("row", REAL_ROWS)
    def test_route_when_hardware_vulkan(self, row: Row, tmp_path, mock_config: MagicMock) -> None:
        args, runner_kwargs = _run(row, str(tmp_path), mock_config, HW_VULKAN)
        vf = args[args.index("-vf") + 1]

        if row.route == DV5:
            assert runner_kwargs["path_kind"] == DV5_PATH_LIBPLACEBO
            assert runner_kwargs["libplacebo_vf"] == DV5_VF
            assert vf == DV5_VF
            assert "-skip_frame:v" not in args
        else:
            assert runner_kwargs["path_kind"] == ("hdr10_zscale" if row.route == HDR else "sdr")
            assert runner_kwargs["libplacebo_vf"] is None
            assert vf == (HDR_VF if row.route == HDR else SDR_VF)
            assert args[args.index("-skip_frame:v") + 1] == "nokey"

    @pytest.mark.parametrize("row", REAL_ROWS)
    def test_route_when_software_vulkan(self, row: Row, tmp_path, mock_config: MagicMock) -> None:
        # No hardware Vulkan: a true Profile 5 gets the untonemapped DV-safe chain; anything with an HDR10 or HLG
        # base must still be tone mapped, or its thumbnails come out grey and washed out.
        args, runner_kwargs = _run(row, str(tmp_path), mock_config, SW_VULKAN)
        vf = args[args.index("-vf") + 1]

        assert runner_kwargs["libplacebo_vf"] is None
        if row.route == DV5:
            assert runner_kwargs["path_kind"] == "sdr"
            assert vf == SDR_VF
            # Never keyframe-only. This chain doesn't read the Dolby Vision data, so noref costs it nothing.
            assert args[args.index("-skip_frame:v") + 1] == "noref"
        else:
            assert runner_kwargs["path_kind"] == ("hdr10_zscale" if row.route == HDR else "sdr")
            assert vf == (HDR_VF if row.route == HDR else SDR_VF)
            assert args[args.index("-skip_frame:v") + 1] == "nokey"
