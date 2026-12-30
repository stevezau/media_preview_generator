"""The FFmpeg filter chain: HDR or SDR, GPU scaling, rotated video and the DV5 chains."""

import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from media_preview_generator.processing import ffmpeg_runner
from media_preview_generator.processing.ffmpeg_exits import (
    CodecNotSupportedError,
)
from media_preview_generator.processing.filter_chain import (
    DV5_PATH_APPLE_VIDEOTOOLBOX,
    DV5_PATH_INTEL_OPENCL,
    DV5_PATH_LIBPLACEBO,
    DV5_PATH_NVIDIA_CUDA,
    DV5_PATH_VAAPI_VULKAN,
    build_dv5_vf,
    build_hdr10_zscale_chain,
)
from tests.helpers.ffprobe_through_run import ffprobe_through_run  # noqa: F401 - a fixture
from tests.helpers.scripted_ffmpeg import (
    FfmpegRun,
    _ffprobe_side_data,
    _safe_keyframe_probe,  # noqa: F401 - fixtures
    generate,
)
from tests.helpers.skips import needs_ffmpeg

pytestmark = pytest.mark.usefixtures("ffprobe_through_run")


class TestHdrVersusSdrFilterChain:
    """Each MediaInfo shape that decides HDR vs SDR must pick the right filter chain.

    MediaInfo only fills ``HDR_Format`` when the file carries HDR metadata
    (mastering display, HDR10+, Dolby Vision).  A PQ or HLG stream with no
    such metadata still needs tone mapping, or its thumbnails come out
    washed out.  BT.2020 primaries alone do not make a file HDR.

    The GPU variants of each chain are keyed only on the chosen path, which
    ``TestGpuScaleOptimisation`` already covers, so this matrix runs on CPU.
    """

    FPS = "fps=fps=0.2:round=up:start_time=0"
    SCALE = "scale=w=320:h=240:force_original_aspect_ratio=decrease"
    TONEMAP = (
        "zscale=t=linear:npl=100,format=gbrpf32le,"
        "zscale=p=bt709,tonemap=hable:desat=0,"
        "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
    )
    SDR_VF = f"{FPS},setparams=color_trc=bt709,{SCALE}"
    # The software tone map works on the thumbnail-sized frame; zscale refuses an odd width or height on 4:2:0.
    HDR_VF = f"{FPS},{SCALE}:force_divisible_by=2,{TONEMAP}"
    DV5_VF = build_dv5_vf(path_kind=DV5_PATH_LIBPLACEBO, tonemap_algorithm="hable", fps_value=0.2, base_scale=SCALE)

    @staticmethod
    def _first_vf(mock_config, temp_dir, *, hdr_format, transfer) -> str:
        return generate(
            mock_config, temp_dir, hdr_format=hdr_format, transfer=transfer, patches={"display_turn": None}
        ).vf

    @pytest.mark.parametrize(
        "hdr_format,transfer,primaries,expected",
        [
            pytest.param("SMPTE ST 2086, HDR10 compatible", "PQ", "BT.2020", "HDR", id="hdr10"),
            pytest.param(
                "SMPTE ST 2094 App 4, Version 1, HDR10+ Profile B compatible", "PQ", "BT.2020", "HDR", id="hdr10plus"
            ),
            # A Profile 5 tag on an HDR10 base (Falling for Christmas) has these same inputs, since the profile tag
            # is not one; its file-level guard is ``p5_hdr10_base`` in test_dv_routing_real_fields.py.
            pytest.param("Dolby Vision / SMPTE ST 2086", "PQ", "BT.2020", "HDR", id="dv-profile8"),
            # Profile 8.1 web release without the ST 2086 SEI (The Lion King, DSNP): plain "Dolby Vision", PQ base.
            pytest.param("Dolby Vision", "PQ", "BT.2020", "HDR", id="dv-profile8-no-st2086"),
            pytest.param("Dolby Vision", "HLG", "BT.2020", "HDR", id="dv-profile84-hlg"),
            # True Profile 5 (IPTPQc2) declares no transfer or primaries.
            pytest.param("Dolby Vision", None, None, "DV5", id="dv-profile5"),
            # Lab file: Cosmos Laundromat HDR (Netflix Open Content) — PQ, P3 primaries, no HDR metadata.
            pytest.param(None, "PQ", "Display P3", "HDR", id="pq-no-hdr-format-p3"),
            pytest.param(None, "PQ", "BT.2020", "HDR", id="pq-no-hdr-format"),
            pytest.param("None", "PQ", "BT.2020", "HDR", id="pq-hdr-format-none-string"),
            pytest.param(None, "HLG", "BT.2020", "HDR", id="hlg-no-hdr-format"),
            pytest.param(None, "BT.709", "BT.709", "SDR", id="sdr-bt709"),
            pytest.param(None, "BT.709", "BT.2020", "SDR", id="sdr-bt2020-primaries-bt709-transfer"),
            pytest.param(None, "BT.2020 (10-bit)", "BT.2020", "SDR", id="sdr-bt2020-primaries-bt2020-transfer"),
            pytest.param(None, None, None, "SDR", id="no-colour-metadata"),
        ],
    )
    def test_picks_filter_chain_when_track_metadata_is(
        self, hdr_format, transfer, primaries, expected, mock_config, tmp_path
    ) -> None:
        expected_vf = {"HDR": self.HDR_VF, "SDR": self.SDR_VF, "DV5": self.DV5_VF}[expected]

        vf = self._first_vf(mock_config, str(tmp_path), hdr_format=hdr_format, transfer=transfer)

        assert vf == expected_vf


class TestSdrTransferTag:
    """A video's frames can switch to a transfer tag FFmpeg's scaler refuses; SDR chains set it before the scale."""

    TAG = "setparams=color_trc=bt709"
    FPS = "fps=fps=0.2:round=up:start_time=0"
    DEVICES = [
        pytest.param(None, None, id="cpu"),
        pytest.param("NVIDIA", "cuda", id="cuda"),
        pytest.param("INTEL", "/dev/dri/renderD128", id="vaapi-intel"),
        pytest.param("AMD", "/dev/dri/renderD129", id="vaapi-amd"),
        pytest.param("APPLE", None, id="videotoolbox"),
    ]

    @pytest.mark.parametrize(("gpu", "device"), DEVICES)
    def test_sdr_chains_set_transfer_before_scale(self, tmp_path, mock_config, gpu, device):
        vf = generate(mock_config, str(tmp_path), gpu=gpu, device=device, hdr_format=None).vf

        assert vf.startswith(f"{self.FPS},{self.TAG},scale"), vf
        assert vf.count(self.TAG) == 1

    @pytest.mark.parametrize(("gpu", "device"), DEVICES)
    def test_the_dv_safe_retry_sets_it_too(self, gpu, device):
        settings = SimpleNamespace(gpu=gpu, turn=None, fps_filter=self.FPS, base_scale=CPU_SCALE)

        vf = ffmpeg_runner._assemble_vf(settings, device is not None, "sdr")

        assert vf.startswith(f"{self.FPS},{self.TAG},scale"), vf

    @pytest.mark.parametrize(("gpu", "device"), DEVICES)
    def test_hdr10_chains_never_set_it(self, tmp_path, mock_config, gpu, device):
        vf = generate(mock_config, str(tmp_path), gpu=gpu, device=device, hdr_format="SMPTE ST 2086").vf

        assert "setparams" not in vf, vf

    @pytest.mark.parametrize(
        "kind",
        [
            DV5_PATH_LIBPLACEBO,
            DV5_PATH_VAAPI_VULKAN,
            DV5_PATH_INTEL_OPENCL,
            DV5_PATH_NVIDIA_CUDA,
            DV5_PATH_APPLE_VIDEOTOOLBOX,
        ],
    )
    def test_dv5_chains_never_set_the_sdr_transfer(self, kind):
        vf = build_dv5_vf(path_kind=kind, tonemap_algorithm="hable", fps_value=0.2, base_scale=CPU_SCALE)

        assert "color_trc=bt709" not in vf


class TestSoftwareToneMapOrder:
    """Where the CPU scales (CPU workers, Apple GPUs), HDR frames are shrunk before the tone map, not after it."""

    FPS = "fps=fps=0.2:round=up:start_time=0"

    @pytest.mark.parametrize(("gpu", "device"), [(None, None), ("APPLE", None)], ids=["cpu", "apple"])
    def test_hdr_is_shrunk_to_even_dimensions_before_zscale(self, tmp_path, mock_config, gpu, device):
        vf = generate(mock_config, str(tmp_path), gpu=gpu, device=device, hdr_format="SMPTE ST 2086").vf

        assert vf.startswith(f"{self.FPS},{CPU_SCALE}:force_divisible_by=2,zscale=t=linear"), vf
        assert vf.endswith("format=yuv420p"), vf
        assert vf.count("scale=w=") == 1

    @needs_ffmpeg
    def test_a_letterboxed_hdr_frame_gets_through_zscale(self, tmp_path):
        """768x320 fits the box as 320x133, a height zscale refuses on 4:2:0 frames."""
        from PIL import Image

        ffmpeg = shutil.which("ffmpeg")
        filters = subprocess.run([ffmpeg, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=30)
        if " zscale " not in filters.stdout:
            pytest.skip("this ffmpeg has no zscale")
        settings = SimpleNamespace(
            gpu=None,
            turn=None,
            fps_filter="null",
            base_scale=CPU_SCALE,
            hdr10_zscale_chain=build_hdr10_zscale_chain("hable"),
        )
        out = tmp_path / "frame.jpg"
        source = (
            "testsrc2=size=768x320:rate=1:duration=1,format=yuv420p10le,"
            "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc:range=tv"
        )
        vf = ffmpeg_runner._assemble_vf(settings, False, "hdr10_zscale")

        subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i", source, "-vf", vf, "-frames:v", "1", str(out)],
            check=True,
            capture_output=True,
            timeout=60,
        )

        assert Image.open(out).size == (320, 134)


class TestGpuScaleOptimisation:
    """Issue #218: keep decoded frames on the GPU through downscale so
    per-worker RSS drops from ~1 GB to ~300 MB on 4K HDR10.
    """

    @staticmethod
    def _run(mock_config, temp_dir, *, gpu, gpu_device, hdr_fmt):
        ran = generate(mock_config, temp_dir, gpu=gpu, device=gpu_device, hdr_format=hdr_fmt)
        return ran.commands[0]

    def test_nvidia_sdr_uses_scale_cuda_with_hwaccel_output_format(self, tmp_path, mock_config):
        args = self._run(
            mock_config,
            str(tmp_path),
            gpu="NVIDIA",
            gpu_device="cuda",
            hdr_fmt=None,
        )
        assert "-hwaccel" in args
        assert args[args.index("-hwaccel") + 1] == "cuda"
        assert "-hwaccel_output_format" in args
        assert args[args.index("-hwaccel_output_format") + 1] == "cuda"
        vf = args[args.index("-vf") + 1]
        assert "scale_cuda=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "force_divisible_by=2" in vf, "Letterboxed 2.4:1 content needs even output dims or zscale rejects it"
        assert "format=nv12" in vf
        assert "hwdownload" in vf
        # The frame isn't scaled on the CPU as well.
        assert "scale=w=320" not in vf.replace("scale_cuda=w=320", "")
        # Decoder thread cap unchanged.
        assert "-threads:v" in args
        assert args[args.index("-threads:v") + 1] == "1"

    def test_nvidia_hdr10_downscales_on_gpu_before_zscale(self, tmp_path, mock_config):
        args = self._run(
            mock_config,
            str(tmp_path),
            gpu="NVIDIA",
            gpu_device="cuda",
            hdr_fmt="SMPTE ST 2086",
        )
        vf = args[args.index("-vf") + 1]
        # scale_cuda must appear BEFORE zscale so zscale tonemaps a
        # 320x240 frame, not a 4K one.
        scale_idx = vf.find("scale_cuda=")
        zscale_idx = vf.find("zscale=t=linear")
        assert scale_idx != -1 and zscale_idx != -1
        assert scale_idx < zscale_idx
        assert "format=p010le" in vf, "HDR10 path must keep 10-bit through GPU scale"
        assert "tonemap=hable" in vf

    def test_vaapi_sdr_uses_scale_vaapi_with_even_parity_safety(self, tmp_path, mock_config):
        args = self._run(
            mock_config,
            str(tmp_path),
            gpu="INTEL",
            gpu_device="/dev/dri/renderD128",
            hdr_fmt=None,
        )
        assert "-hwaccel" in args
        assert args[args.index("-hwaccel") + 1] == "vaapi"
        # Modern -hwaccel_device pairs with -hwaccel_output_format;
        # the deprecated -vaapi_device would break this pairing.
        assert "-hwaccel_device" in args
        assert args[args.index("-hwaccel_device") + 1] == "/dev/dri/renderD128"
        assert "-vaapi_device" not in args
        assert "-hwaccel_output_format" in args
        assert args[args.index("-hwaccel_output_format") + 1] == "vaapi"
        vf = args[args.index("-vf") + 1]
        assert "scale_vaapi=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "hwdownload" in vf
        # scale_vaapi lacks force_divisible_by; the CPU parity fix after
        # hwdownload snaps letterboxed odd heights (e.g. 320x133) to even.
        assert "scale=trunc(iw/2)*2:trunc(ih/2)*2" in vf

    def test_vaapi_hdr10_downscales_on_gpu_before_zscale(self, tmp_path, mock_config):
        args = self._run(
            mock_config,
            str(tmp_path),
            gpu="AMD",
            gpu_device="/dev/dri/renderD128",
            hdr_fmt="SMPTE ST 2086",
        )
        vf = args[args.index("-vf") + 1]
        scale_idx = vf.find("scale_vaapi=")
        parity_idx = vf.find("scale=trunc(iw/2)*2")
        zscale_idx = vf.find("zscale=t=linear")
        assert scale_idx != -1 and parity_idx != -1 and zscale_idx != -1
        # scale_vaapi (GPU) → hwdownload → parity-fix scale (CPU, tiny)
        # → zscale tonemap on the 320x240 frame.
        assert scale_idx < parity_idx < zscale_idx
        assert "format=p010le" in vf

    def test_cpu_path_retains_software_scale(self, tmp_path, mock_config):
        args = self._run(
            mock_config,
            str(tmp_path),
            gpu=None,
            gpu_device=None,
            hdr_fmt=None,
        )
        vf = args[args.index("-vf") + 1]
        # CPU path: plain libswscale scale — no GPU filters.
        assert "scale_cuda" not in vf
        assert "scale_vaapi" not in vf
        assert "hwdownload" not in vf
        assert "scale=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        # And no hwaccel_output_format leaked in.
        assert "-hwaccel_output_format" not in args


CPU_SCALE = "scale=w=320:h=240:force_original_aspect_ratio=decrease"


ONE = 65536  # 1.0 in a display matrix's 16.16 fixed point


def _matrix(a: int, b: int, c: int, d: int) -> tuple[int, ...]:
    """A display matrix as ffprobe prints it for ``ffmpeg -display_rotation/-display_hflip/-display_vflip``."""
    return (a, b, 0, c, d, 0, 0, 0, 1 << 30)


# Each display matrix ffmpeg writes (the same in MP4 and Matroska, measured with ffprobe 8.1), the filters FFmpeg's
# own autorotation puts in front of the CPU's filter graph for it, and the GPU's box: twice the thumbnail, as the frame
# is stored. ``-display_rotation`` is counter-clockwise.
TURNS = [
    pytest.param(_matrix(0, -ONE, ONE, 0), "transpose=cclock", "w=480:h=640", id="rotation-90"),
    pytest.param(_matrix(-ONE, 0, 0, -ONE), "hflip,vflip", "w=640:h=480", id="rotation-180"),
    pytest.param(_matrix(0, ONE, -ONE, 0), "transpose=clock", "w=480:h=640", id="rotation-270"),
    pytest.param(_matrix(-ONE, 0, 0, ONE), "hflip", "w=640:h=480", id="hflip"),
    # A lone vflip makes the filter before it write bottom-up, which hwdownload can't: the copy takes the download.
    pytest.param(_matrix(ONE, 0, 0, -ONE), "copy,vflip", "w=640:h=480", id="vflip"),
    pytest.param(_matrix(0, -ONE, -ONE, 0), "transpose=clock_flip", "w=480:h=640", id="rotation-90-hflip"),
    pytest.param(_matrix(0, ONE, ONE, 0), "transpose=cclock_flip", "w=480:h=640", id="rotation-270-hflip"),
]


# Where the class only has to see that a turn is applied: a quarter turn, and the vflip with its own filter.
_TWO_TURNS = [TURNS[0], TURNS[4]]


SURFACE_GPUS = [
    pytest.param("NVIDIA", "cuda", "scale_cuda", id="cuda"),
    pytest.param("INTEL", "/dev/dri/renderD128", "scale_vaapi", id="intel-vaapi"),
    pytest.param("AMD", "/dev/dri/renderD128", "scale_vaapi", id="amd-vaapi"),
]


class TestDisplayMatrixTurn:
    """The filters for a display matrix are the ones FFmpeg's autorotation picks: the angle, then the mirroring."""

    @pytest.mark.parametrize(("matrix", "turn", "box"), TURNS)
    def test_each_matrix_gets_ffmpegs_own_filters(self, matrix, turn, box):
        from media_preview_generator.media.display_rotation import rotation_filter

        assert rotation_filter(matrix) == turn

    @pytest.mark.parametrize(
        "matrix",
        [None, _matrix(ONE, 0, 0, ONE), (0,) * 9, (ONE, 0, 0), _matrix(46341, -46341, 46341, 46341)],
        ids=["none", "identity", "all-zero", "short", "45-degrees"],
    )
    def test_a_stream_shown_as_stored_or_at_an_angle_the_gpu_cant_mirror_gets_none(self, matrix):
        from media_preview_generator.media.display_rotation import rotation_filter

        assert rotation_filter(matrix) is None

    @pytest.mark.parametrize(("matrix", "turn", "box"), TURNS)
    def test_the_matrix_is_read_from_ffprobes_side_data(self, matrix, turn, box):
        from media_preview_generator.media.display_rotation import display_matrix

        assert display_matrix(json.loads(_ffprobe_side_data(matrix))["streams"][0]) == matrix

    @pytest.mark.parametrize(
        "stream",
        [
            {},
            {"side_data_list": None},
            {"side_data_list": 7},
            {"side_data_list": ["x", {"dv_profile": 5}]},
            {"side_data_list": [{"displaymatrix": "\n00000000: 1 2 x\n"}]},
            {"side_data_list": [{"displaymatrix": "\n00000000: 1 2 3\n"}]},
        ],
        ids=["no-side-data", "null", "number", "other-side-data", "not-numbers", "one-row"],
    )
    def test_a_stream_without_a_readable_matrix_has_none(self, stream):
        from media_preview_generator.media.display_rotation import display_matrix

        assert display_matrix(stream) is None

    def test_the_matrix_after_other_side_data_is_still_found(self):
        from media_preview_generator.media.display_rotation import display_matrix

        stream = json.loads(_ffprobe_side_data(_matrix(-ONE, 0, 0, ONE)))["streams"][0]
        stream["side_data_list"].insert(0, {"dv_profile": 8})
        assert display_matrix(stream) == _matrix(-ONE, 0, 0, ONE)


class TestDisplayTurn:
    """``media_details.display_turn``: one ffprobe of the first video stream's matrix, None when it can't say."""

    def test_asks_ffprobe_for_the_first_pictures_display_matrix_only(self):
        from media_preview_generator.processing.media_details import display_turn

        answer = _ffprobe_side_data(_matrix(0, -ONE, -ONE, 0))
        with patch("media_preview_generator.processing.media_details.ffprobe_output", return_value=answer) as ffprobe:
            assert display_turn("/m/v.mkv") == "transpose=clock_flip"
        assert ffprobe.call_args.args == (
            ["-select_streams", "V:0", "-show_entries", "stream_side_data=displaymatrix", "-of", "json"],
            "/m/v.mkv",
        )

    @pytest.mark.parametrize(
        "answer",
        [None, "not json", "[]", '{"streams": []}', '{"streams": ["x"]}'],
        ids=["no-answer", "not-json", "list", "no-video", "not-a-stream"],
    )
    def test_a_file_ffprobe_cant_read_is_taken_as_stored(self, answer):
        from media_preview_generator.processing.media_details import display_turn

        with patch("media_preview_generator.processing.media_details.ffprobe_output", return_value=answer):
            assert display_turn("/m/v.mkv") is None

    @needs_ffmpeg
    @pytest.mark.parametrize("container", ["mp4", "mkv"])
    @pytest.mark.parametrize(
        "display",
        [["-display_rotation", "90"], ["-display_rotation", "180"], ["-display_rotation", "270"], ["-display_hflip"],
         ["-display_vflip"], ["-display_rotation", "90", "-display_hflip"], ["-display_rotation", "270", "-display_hflip"]],
        ids=["90", "180", "270", "hflip", "vflip", "90-hflip", "270-hflip"],
    )  # fmt: skip
    def test_the_turn_read_from_the_file_is_the_one_ffmpeg_makes_itself(self, container, display, tmp_path):
        """Real files and FFmpeg: the filters read from the file, with FFmpeg's own turn off, give the CPU path's
        thumbnail, pixel for pixel and at its size, for MP4 and for Matroska (which MediaInfo reads no angle from)."""
        from PIL import Image, ImageChops

        from media_preview_generator.processing.media_details import display_turn

        ffmpeg = shutil.which("ffmpeg")
        stored = tmp_path / "stored.mp4"
        shown = tmp_path / f"shown.{container}"
        quiet = [ffmpeg, "-nostdin", "-loglevel", "error"]
        subprocess.run(
            [*quiet, "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=5:duration=1", "-c:v", "mpeg4", str(stored)],
            check=True,
            timeout=60,
        )
        subprocess.run([*quiet, *display, "-i", str(stored), "-c", "copy", str(shown)], check=True, timeout=60)
        turn = display_turn(str(shown))
        assert turn is not None
        theirs, ours = tmp_path / "ffmpeg.png", tmp_path / "ours.png"
        subprocess.run([*quiet, "-i", str(shown), "-frames:v", "1", "-vf", CPU_SCALE, str(theirs)], check=True)
        subprocess.run(
            [*quiet, "-noautorotate", "-i", str(shown), "-frames:v", "1", "-vf", f"{turn},{CPU_SCALE}", str(ours)],
            check=True,
        )

        with Image.open(theirs) as expected, Image.open(ours) as actual:
            assert actual.size == expected.size == ((135, 240) if "transpose" in turn else (320, 180))
            assert ImageChops.difference(actual.convert("RGB"), expected.convert("RGB")).getbbox() is None


class TestRotatedVideo:
    """FFmpeg turns and mirrors a stream's frames as its display matrix says only when they are in memory: the CPU's,
    and those of a GPU whose frames FFmpeg downloads (VideoToolbox). Frames that stay on the GPU (CUDA, VAAPI)
    are turned after their download and sized by the CPU's scale, so a portrait 16:9 video's thumbnails are 135x240
    there too."""

    @staticmethod
    def _command(mock_config, temp_dir, gpu, device, matrix, *, hdr_fmt=None, probes=None) -> list[str]:
        ran = generate(
            mock_config, temp_dir, gpu=gpu, device=device, hdr_format=hdr_fmt, matrix=matrix, turn_probes=probes
        )
        return ran.commands[0]

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    @pytest.mark.parametrize(("gpu", "device", "scaler"), SURFACE_GPUS)
    @pytest.mark.parametrize(("hdr_fmt", "fmt"), [(None, "nv12"), ("SMPTE ST 2086", "p010le")], ids=["sdr", "hdr10"])
    def test_frames_kept_on_the_gpu_are_turned_after_download_and_sized_as_on_the_cpu(
        self, tmp_path, mock_config, gpu, device, scaler, matrix, turn, box, hdr_fmt, fmt
    ):
        args = self._command(mock_config, str(tmp_path), gpu, device, matrix, hdr_fmt=hdr_fmt)
        vf = args[args.index("-vf") + 1]

        assert args[args.index("-hwaccel_output_format") + 1] in {"cuda", "vaapi"}
        assert f"{scaler}={box}:force_original_aspect_ratio=decrease" in vf
        assert vf.index(f"hwdownload,format={fmt}") < vf.index(turn)
        assert vf.endswith(f",{turn},{CPU_SCALE}"), vf
        if hdr_fmt:
            assert vf.index("tonemap=hable") < vf.index(turn), "tone mapped on the even-sized frame, then turned"

    @pytest.mark.parametrize(("matrix", "turn", "box"), TURNS)
    def test_on_cuda_the_turn_follows_the_download_directly(self, tmp_path, mock_config, matrix, turn, box):
        args = self._command(mock_config, str(tmp_path), "NVIDIA", "cuda", matrix)

        assert args[args.index("-vf") + 1] == (
            f"fps=fps=0.2:round=up:start_time=0,setparams=color_trc=bt709,scale_cuda={box}:"
            f"force_original_aspect_ratio=decrease:force_divisible_by=2:"
            f"format=nv12,hwdownload,format=nv12,{turn},{CPU_SCALE}"
        )

    @pytest.mark.parametrize(
        "matrix", [None, _matrix(ONE, 0, 0, ONE), _matrix(46341, -46341, 46341, 46341)], ids=["none", "identity", "45"]
    )
    @pytest.mark.parametrize(("gpu", "device", "scaler"), SURFACE_GPUS)
    def test_a_stream_shown_as_stored_keeps_its_gpu_scale(self, tmp_path, mock_config, gpu, device, scaler, matrix):
        args = self._command(mock_config, str(tmp_path), gpu, device, matrix)
        vf = args[args.index("-vf") + 1]

        assert f"{scaler}=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "transpose" not in vf and "flip" not in vf
        assert CPU_SCALE not in vf

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    @pytest.mark.parametrize(
        ("gpu", "device"),
        [(None, None), ("APPLE", None)],
        ids=["cpu", "videotoolbox"],
    )
    def test_frames_in_memory_are_left_to_ffmpegs_own_turn(self, tmp_path, mock_config, gpu, device, matrix, turn, box):
        args = self._command(mock_config, str(tmp_path), gpu, device, matrix)
        vf = args[args.index("-vf") + 1]

        assert "-hwaccel_output_format" not in args
        assert vf.endswith(f",{CPU_SCALE}") and turn not in vf, vf

    @pytest.mark.parametrize("gpu", [None, "APPLE"], ids=["cpu", "videotoolbox"])
    def test_a_worker_whose_frames_are_in_memory_doesnt_probe_the_turn(self, tmp_path, mock_config, gpu):
        probes: list[list[str]] = []
        self._command(mock_config, str(tmp_path), gpu, None, _matrix(0, -ONE, ONE, 0), probes=probes)

        assert probes == []

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    @pytest.mark.parametrize(
        ("gpu", "device", "download"),
        [("INTEL", "/dev/dri/renderD128", "hwdownload,format=nv12,format=yuv420p"),
         ("AMD", "/dev/dri/renderD128", "hwdownload,format=yuv420p")],
        ids=["intel-opencl", "amd-vulkan"],
    )  # fmt: skip
    def test_dolby_vision_profile_5_on_vaapi_is_turned_after_its_download(
        self, tmp_path, mock_config, gpu, device, download, matrix, turn, box
    ):
        args = self._command(mock_config, str(tmp_path), gpu, device, matrix, hdr_fmt="Dolby Vision")
        vf = args[args.index("-vf") + 1]

        assert vf.endswith(f"{download},{turn},{CPU_SCALE}"), vf

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    def test_dolby_vision_profile_5_on_nvidia_uploads_frames_ffmpeg_turned(
        self, tmp_path, mock_config, matrix, turn, box
    ):
        args = self._command(mock_config, str(tmp_path), "NVIDIA", "cuda", matrix, hdr_fmt="Dolby Vision")
        vf = args[args.index("-vf") + 1]

        assert "-hwaccel_output_format" not in args
        assert "hwupload" in vf and turn not in vf, vf

    @staticmethod
    def _retried_commands(mock_config, temp_dir, gpu, device, matrix, hdr_fmt) -> list[list[str]]:
        """Every FFmpeg command of a file whose every run fails with a tone-mapping error, through each retry tier to
        the CPU hand-off."""
        ran = generate(
            mock_config,
            temp_dir,
            gpu=gpu,
            device=device,
            hdr_format=hdr_fmt,
            matrix=matrix,
            runs=(FfmpegRun(1),),
            patches={"classify_dv_safe_retry_reason": "Tone mapping failed"},
        )
        assert isinstance(ran.result, CodecNotSupportedError)
        return ran.commands

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    @pytest.mark.parametrize(
        ("gpu", "device"), [("NVIDIA", "cuda"), ("INTEL", "/dev/dri/renderD128")], ids=["cuda", "vaapi"]
    )
    def test_the_dv_safe_retry_keeps_the_turn_once(self, tmp_path, mock_config, gpu, device, matrix, turn, box):
        commands = self._retried_commands(mock_config, str(tmp_path), gpu, device, matrix, "SMPTE ST 2086")
        retry_vf = commands[-1][commands[-1].index("-vf") + 1]

        assert len(commands) >= 2 and "tonemap" not in retry_vf
        assert retry_vf.endswith(f"hwdownload,format=nv12,{turn},{CPU_SCALE}") or retry_vf.endswith(
            f"hwdownload,format=nv12,scale=trunc(iw/2)*2:trunc(ih/2)*2,{turn},{CPU_SCALE}"
        ), retry_vf
        assert all(command[command.index("-vf") + 1].count(turn) == 1 for command in commands)

    @pytest.mark.parametrize(("matrix", "turn", "box"), _TWO_TURNS)
    def test_dolby_vision_profile_5s_software_retry_leaves_the_turn_to_ffmpeg(
        self, tmp_path, mock_config, matrix, turn, box
    ):
        commands = self._retried_commands(
            mock_config, str(tmp_path), "INTEL", "/dev/dri/renderD128", matrix, "Dolby Vision"
        )
        software = [command for command in commands if "-hwaccel" not in command]
        vfs = [command[command.index("-vf") + 1] for command in commands]

        assert len(software) == 1, "the software decode + libplacebo tier ran"
        software_vf = software[0][software[0].index("-vf") + 1]
        assert "libplacebo" in software_vf and turn not in software_vf, "its frames are in memory: FFmpeg turns them"
        assert vfs[0].endswith(f",{turn},{CPU_SCALE}"), "the OpenCL tier downloads surfaces and turns them"
        assert vfs[-1].endswith(f",{turn},{CPU_SCALE}") and "tonemap" not in vfs[-1], "the DV-safe tier too"


class TestBuildDV5Vf:
    """The exact filter chain of each DV5 path. ``fps`` comes first in all of them, so dropped frames are never
    tone-mapped (libplacebo ran out of Vulkan memory on NVIDIA Turing otherwise)."""

    _BASE_SCALE = "scale=w=320:h=240:force_original_aspect_ratio=decrease"

    @pytest.mark.parametrize(
        ("path_kind", "expected"),
        [
            pytest.param(
                DV5_PATH_INTEL_OPENCL,
                "fps=fps=0.5:round=up:start_time=0,"
                "setparams=color_primaries=bt2020:"
                "color_trc=smpte2084:colorspace=bt2020nc,"
                "hwmap=derive_device=opencl:mode=read,"
                "tonemap_opencl=format=nv12:p=bt709:t=bt709:"
                "m=bt709:tonemap=reinhard"
                ":desat=0:tradeoff=0,"
                f"hwdownload,format=nv12,format=yuv420p,{_BASE_SCALE}",
                id="intel_opencl",
            ),
            pytest.param(
                DV5_PATH_VAAPI_VULKAN,
                "fps=fps=0.5:round=up:start_time=0,"
                "hwmap=derive_device=vulkan,"
                "libplacebo=tonemapping=reinhard"
                ":format=yuv420p"
                ":contrast=1.3:saturation=1.3,"
                f"hwdownload,format=yuv420p,{_BASE_SCALE}",
                id="vaapi_vulkan",
            ),
            pytest.param(
                DV5_PATH_LIBPLACEBO,
                "fps=fps=0.5:round=up:start_time=0,"
                "hwupload,"
                "libplacebo=tonemapping=reinhard"
                ":format=yuv420p"
                ":contrast=1.3:saturation=1.3,"
                f"hwdownload,format=yuv420p,{_BASE_SCALE}",
                id="libplacebo_hwupload",
            ),
            pytest.param(
                DV5_PATH_NVIDIA_CUDA,
                "fps=fps=0.5:round=up:start_time=0,"
                "tonemap_cuda=format=nv12:p=bt709:t=bt709:m=bt709:tonemap=reinhard"
                ":desat=0:tradeoff=0:apply_dovi=1,"
                f"hwdownload,format=nv12,format=yuv420p,{_BASE_SCALE}",
                id="nvidia_cuda",
            ),
        ],
    )
    def test_chain_is_byte_identical(self, path_kind, expected):
        got = build_dv5_vf(
            path_kind=path_kind,
            tonemap_algorithm="reinhard",
            fps_value=0.5,
            base_scale=self._BASE_SCALE,
        )
        assert got == expected

    def test_nvidia_cuda_chain_turns_after_download_when_turn_given(self):
        # The caller puts the turn at the front of base_scale; it must land after hwdownload (CPU frames).
        got = build_dv5_vf(
            path_kind=DV5_PATH_NVIDIA_CUDA,
            tonemap_algorithm="hable",
            fps_value=0.5,
            base_scale=f"transpose=clock,{self._BASE_SCALE}",
        )
        assert got.endswith(f"hwdownload,format=nv12,format=yuv420p,transpose=clock,{self._BASE_SCALE}")
        assert got.index("tonemap_cuda=") < got.index("hwdownload") < got.index("transpose=clock")

    def test_unknown_path_kind_raises(self):
        with pytest.raises(ValueError, match="Unknown DV5 path_kind"):
            build_dv5_vf(
                path_kind="not_a_real_path",
                tonemap_algorithm="reinhard",
                fps_value=0.5,
                base_scale=self._BASE_SCALE,
            )
