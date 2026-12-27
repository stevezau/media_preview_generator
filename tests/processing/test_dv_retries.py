"""Dolby Vision filter paths and the retries when an HDR or DV filter chain fails."""

from unittest.mock import patch

import pytest

from media_preview_generator.gpu import VulkanProbeResult
from media_preview_generator.processing.ffmpeg_exits import (
    CancellationError,
    CodecNotSupportedError,
)
from media_preview_generator.processing.filter_chain import (
    DV5_PATH_APPLE_VIDEOTOOLBOX,
    DV5_PATH_INTEL_OPENCL,
    DV5_PATH_LIBPLACEBO,
    DV5_PATH_NVIDIA_CUDA,
    DV5_PATH_VAAPI_VULKAN,
    build_dv5_vf,
)
from tests.helpers.ffprobe_through_run import ffprobe_through_run  # noqa: F401 - a fixture
from tests.helpers.scripted_ffmpeg import (
    _HARDWARE_VULKAN,
    FfmpegRun,
    _after,
    _safe_keyframe_probe,  # noqa: F401 - fixtures
    generate,
)

pytestmark = pytest.mark.usefixtures("ffprobe_through_run")


class TestProactiveDVSkip:
    """Integration test verifying DV routing: Profile 5 -> libplacebo, Profile 7/8 -> zscale."""

    def _run_generate(
        self,
        hdr_format_str,
        video_filename,
        temp_dir,
        mock_config,
        gpu=None,
        gpu_device_path=None,
        vulkan_device_info=_HARDWARE_VULKAN,
        transfer_characteristics=None,
    ):
        """Run a file whose one FFmpeg run succeeds and return that run's arguments.

        ``transfer_characteristics`` defaults to ``None``, which is what a
        true Profile 5 stream declares; Profile 7/8 callers pass ``"PQ"``.

        ``gpu_device_path`` selects between the VAAPI interop DV5 path (a
        ``/dev/dri/renderD*`` path) and the software-decode one (``None``).
        """
        ran = generate(
            mock_config,
            temp_dir,
            gpu=gpu,
            device=gpu_device_path,
            video=video_filename,
            hdr_format=hdr_format_str,
            transfer=transfer_characteristics,
            vulkan=vulkan_device_info,
        )

        assert ran.result[0] is True
        (args,) = ran.commands
        return args

    def test_dv_profile5_on_intel_uses_opencl_tone_mapping(
        self,
        tmp_path,
        mock_config,
    ):
        """DV Profile 5 on an Intel host with a VAAPI render device
        uses VAAPI hardware decode + OpenCL tonemap_opencl via
        jellyfin-ffmpeg's DV-aware patch.

        Intel's VAAPI→Vulkan libplacebo path is broken upstream on
        Mesa ANV (libplacebo vkCreateImage returns VK_ERROR_OUT_OF_
        DEVICE_MEMORY).  Jellyfin-ffmpeg's tonemap_opencl reads DV RPU
        side-data correctly and produces correct colours at ~17x on
        Intel UHD 770.  See issue #212.
        """
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5.mkv",
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            gpu_device_path="/dev/dri/renderD128",
        )

        # Intel DV5 path initialises VAAPI on the render node and an
        # OpenCL context derived from that VAAPI device (ocl@va).
        init_indices = [i for i, a in enumerate(args) if a == "-init_hw_device"]
        assert len(init_indices) == 2, "Intel DV5 path must initialise VAAPI + derived OpenCL (2 devices)"
        assert args[init_indices[0] + 1] == "vaapi=va:/dev/dri/renderD128"
        assert args[init_indices[1] + 1] == "opencl=ocl@va"
        assert "-filter_hw_device" in args
        assert args[args.index("-filter_hw_device") + 1] == "ocl"

        # -hwaccel must be vaapi, output format kept on-device (vaapi),
        # device reference must match the named "va" VAAPI context.
        assert "-hwaccel" in args
        assert args[args.index("-hwaccel") + 1] == "vaapi"
        assert "-hwaccel_device" in args
        assert args[args.index("-hwaccel_device") + 1] == "va"
        assert "-hwaccel_output_format" in args
        assert args[args.index("-hwaccel_output_format") + 1] == "vaapi"

        # Hardware-decoded DV5, so -threads:v 1.
        assert "-threads:v" in args
        assert args[args.index("-threads:v") + 1] == "1"

        # Skip-frame stays disabled on DV5 because RPU side data has
        # inter-frame dependencies.
        assert "-skip_frame:v" not in args

        # Filter chain: fps first (drop frames BEFORE the expensive tonemap
        # step), then setparams to tag the base layer as BT.2020/PQ, then
        # hwmap to OpenCL and tonemap_opencl, then hwdownload for mjpeg.
        vf = args[args.index("-vf") + 1]
        assert "hwmap=derive_device=opencl:mode=read" in vf
        assert "tonemap_opencl=" in vf
        assert "hwmap=derive_device=vulkan" not in vf, (
            "Intel DV5 uses OpenCL, not Vulkan (libplacebo interop is broken)"
        )
        assert "libplacebo=" not in vf, "Intel DV5 path uses tonemap_opencl, not libplacebo"
        assert "hwupload" not in vf
        assert "hwdownload" in vf
        assert "zscale" not in vf
        # fps filter must come BEFORE hwmap — that's the 6x speed-up
        # (benchmarked 2.71x→17.3x on UHD 770).
        fps_pos = vf.find("fps=fps=")
        hwmap_pos = vf.find("hwmap=")
        assert 0 <= fps_pos < hwmap_pos, (
            "fps filter must run BEFORE hwmap so we drop frames at the VAAPI surface and don't waste tonemap cycles"
        )

    def test_generate_images_dv_profile5_amd_uses_vaapi_hwaccel(
        self,
        tmp_path,
        mock_config,
    ):
        """AMD on DV Profile 5 uses VAAPI decode + Vulkan libplacebo
        via the Jellyfin ``drm=dr → vaapi=va@dr → vulkan=vk@dr`` pattern.
        Intel takes a separate OpenCL tonemap path (see Intel test above)
        because Mesa ANV's Vulkan DMA-BUF import is broken for DV5 format
        modifiers.  AMD's Mesa RADV has working DMA-BUF interop so we
        keep the libplacebo path there.
        """
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5.mkv",
            str(tmp_path),
            mock_config,
            gpu="AMD",
            gpu_device_path="/dev/dri/renderD129",
        )

        # Same VAAPI + vk@va + hwmap structure as Intel, different node.
        init_indices = [i for i, a in enumerate(args) if a == "-init_hw_device"]
        assert len(init_indices) == 3
        assert args[init_indices[0] + 1] == "drm=dr:/dev/dri/renderD129"
        assert args[init_indices[1] + 1] == "vaapi=va@dr"
        assert args[init_indices[2] + 1] == "vulkan=vk@dr"
        assert "-hwaccel" in args and args[args.index("-hwaccel") + 1] == "vaapi"
        assert args[args.index("-hwaccel_output_format") + 1] == "vaapi"
        assert args[args.index("-threads:v") + 1] == "1"
        vf = args[args.index("-vf") + 1]
        assert "hwmap=derive_device=vulkan" in vf
        assert "libplacebo" in vf
        assert "hwupload" not in vf

    def test_generate_images_dv_profile5_non_dri_falls_back_to_sw_decode(
        self,
        tmp_path,
        mock_config,
    ):
        """DV Profile 5 on a Linux GPU without a /dev/dri render node
        (defensive edge case) falls back to software decode + the
        plain ``vulkan=vk`` libplacebo path with ``-threads:v 0`` so
        the HEVC decoder can still saturate CPU cores.
        """
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5.mkv",
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            gpu_device_path=None,
        )

        # No VAAPI hwaccel, vanilla vulkan=vk device init only.
        assert "-hwaccel" not in args
        init_indices = [i for i, a in enumerate(args) if a == "-init_hw_device"]
        assert len(init_indices) == 1
        assert args[init_indices[0] + 1] == "vulkan=vk"

        # Software decode path must uncap the video decoder threads.
        assert "-threads:v" in args
        assert args[args.index("-threads:v") + 1] == "0"

        # Filter chain falls back to hwupload (CPU frame → Vulkan).
        vf = args[args.index("-vf") + 1]
        assert "hwupload" in vf
        assert "hwmap=derive_device=vulkan" not in vf
        assert "libplacebo" in vf

    def test_generate_images_dv_profile5_software_vulkan_uses_dv_safe_filter(
        self,
        tmp_path,
        mock_config,
    ):
        """DV5 + software Vulkan drops libplacebo and uses the DV-safe filter.

        Regression guard for issue #213's latent bug: if Vulkan falls
        back to ``llvmpipe`` (e.g. because the container's NVIDIA GLVND
        config is missing), libplacebo would silently produce green
        thumbnails.  The pre-flight guard in ``generate_images`` checks
        ``get_vulkan_device_info().is_software`` and, when true,
        skips libplacebo entirely and falls through to a plain
        ``fps=...,scale=...`` filter chain with no tone mapping, whose
        thumbnails get a green and purple tint.
        """
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5_sw_vulkan.mkv",
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            vulkan_device_info=VulkanProbeResult(
                device="llvmpipe (LLVM 18.1.3, 256 bits) (software)", is_software=True
            ),
        )

        # The pre-flight guard must bypass libplacebo entirely — no
        # Vulkan init, no hwupload, no libplacebo filter.
        assert "-init_hw_device" not in args, "Software Vulkan must not initialise a Vulkan device for DV5"
        assert "-filter_hw_device" not in args
        vf = args[args.index("-vf") + 1]
        assert "libplacebo" not in vf, "Software Vulkan must not run libplacebo on DV5 (green overlay bug)"
        assert "hwupload" not in vf
        # Zscale is also wrong on DV5 (no HDR10 base layer) — the
        # fallback must use the plain fps+scale chain, same as the
        # DV-safe retry target.  On NVIDIA, fps is followed by
        # scale_cuda+hwdownload (issue #218 GPU-scale optimisation)
        # rather than a CPU scale.
        assert "zscale" not in vf
        assert "tonemap" not in vf
        assert "scale_cuda=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "hwdownload" in vf
        assert vf.startswith("fps=fps=")

    @pytest.mark.parametrize(
        ("node", "caps", "says", "doesnt_say"),
        [
            pytest.param(True, None, "set NVIDIA_DRIVER_CAPABILITIES=all", "--runtime=nvidia", id="node-caps-unset"),
            pytest.param(
                True,
                "all",
                "start it with the NVIDIA runtime (Docker Compose: runtime: nvidia; docker run: --runtime=nvidia",
                "set NVIDIA_DRIVER_CAPABILITIES",
                id="node-caps-all",
            ),
            pytest.param(False, "all", "See Notifications (the bell)", "NVIDIA_DRIVER_CAPABILITIES", id="app-caps-all"),
        ],
    )
    def test_a_dv5_file_without_vulkan_names_the_fix_its_container_still_needs(
        self,
        tmp_path,
        mock_config,
        monkeypatch,
        node,
        caps,
        says,
        doesnt_say,
    ):
        """On a node the file's own line is the only place the fix is said; it mustn't ask for a setting already
        made."""
        from loguru import logger

        if caps is None:
            monkeypatch.delenv("NVIDIA_DRIVER_CAPABILITIES", raising=False)
        else:
            monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", caps)
        # No NVIDIA driver mounted, whatever the test machine has: with one, the step depends on its graphics files.
        monkeypatch.setattr(
            "media_preview_generator.gpu.vulkan_probe._NVIDIA_SMI", "nvidia-smi-not-mounted-in-this-test"
        )
        monkeypatch.setattr("media_preview_generator.processing.generator.is_node_mode", lambda: node)
        messages: list[str] = []
        sink_id = logger.add(lambda msg: messages.append(str(msg)), level="WARNING", format="{message}")
        try:
            self._run_generate(
                "Dolby Vision",
                "/test/dv_profile5_sw_vulkan.mkv",
                str(tmp_path),
                mock_config,
                gpu="NVIDIA",
                vulkan_device_info=VulkanProbeResult(
                    device="llvmpipe (LLVM 18.1.3, 256 bits) (software)", is_software=True
                ),
            )
        finally:
            logger.remove(sink_id)

        hits = [m for m in messages if "needs a GPU with working Vulkan" in m]
        assert len(hits) == 1, messages
        assert says in hits[0]
        assert doesnt_say not in hits[0]

    def test_a_dv5_file_during_an_unfinished_vulkan_check_says_so(self, tmp_path, mock_config):
        from loguru import logger

        messages: list[str] = []
        sink_id = logger.add(lambda msg: messages.append(str(msg)), level="WARNING", format="{message}")
        try:
            self._run_generate(
                "Dolby Vision",
                "/test/dv_profile5_vulkan_unknown.mkv",
                str(tmp_path),
                mock_config,
                gpu="INTEL",
                vulkan_device_info=VulkanProbeResult(
                    device=None, is_software=False, failure="didn't answer within 30 seconds"
                ),
            )
        finally:
            logger.remove(sink_id)

        hits = [m for m in messages if "needs a GPU with working Vulkan" in m]
        assert len(hits) == 1, messages
        assert "The Vulkan check didn't finish: FFmpeg didn't answer within 30 seconds." in hits[0]
        assert "See Notifications" not in hits[0]

    def test_generate_images_dv_profile5_no_vulkan_device_uses_dv_safe_filter(
        self,
        tmp_path,
        mock_config,
    ):
        """DV5 + no Vulkan device at all also falls back to DV-safe filter.

        Same guard as the software-Vulkan case but with ``device=None``
        instead of a software rasteriser string.  Both mean "libplacebo
        is not usable" and must route to the fps+scale chain.
        """
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5_no_vulkan.mkv",
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            vulkan_device_info=VulkanProbeResult(device=None, is_software=False),
        )

        assert "-init_hw_device" not in args
        vf = args[args.index("-vf") + 1]
        assert "libplacebo" not in vf
        assert "hwupload" not in vf
        assert "zscale" not in vf
        assert vf.startswith("fps=fps=")

    @pytest.mark.parametrize(
        "vulkan",
        [
            VulkanProbeResult(device=None, is_software=False),
            VulkanProbeResult(device="llvmpipe", is_software=True),
            VulkanProbeResult(device=None, is_software=False, failure="gave no answer"),
        ],
        ids=["no-vulkan", "software-vulkan", "unfinished-check"],
    )
    def test_intel_opencl_needs_no_vulkan(self, tmp_path, mock_config, vulkan):
        """The Intel path is VAAPI decode and tonemap_opencl: it opens no Vulkan device."""
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5.mkv",
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            gpu_device_path="/dev/dri/renderD128",
            vulkan_device_info=vulkan,
        )

        assert "tonemap_opencl" in args[args.index("-vf") + 1]

    def test_generate_images_dv_profile5_cpu_skips_hwaccel(
        self,
        tmp_path,
        mock_config,
    ):
        """DV Profile 5 with no GPU configured stays on software decode."""
        args = self._run_generate(
            "Dolby Vision",
            "/test/dv_profile5_cpu.mkv",
            str(tmp_path),
            mock_config,
            gpu=None,
        )

        assert "-init_hw_device" in args
        assert "-hwaccel" not in args
        assert "-threads:v" not in args
        assert "-skip_frame:v" not in args
        vf = args[args.index("-vf") + 1]
        assert "libplacebo" in vf

    @pytest.mark.parametrize(
        ("hdr_format", "filename"),
        [
            pytest.param("Dolby Vision / SMPTE ST 2086", "/test/dv_profile8_hdr10.mkv", id="profile8_hdr10"),
            # The Severance scenario from #178.
            pytest.param("Dolby Vision / SMPTE ST 2094 App 4", "/test/dv_hdr10plus.mkv", id="hdr10plus"),
        ],
    )
    def test_generate_images_dv_with_hdr10_base_layer_uses_zscale(self, tmp_path, mock_config, hdr_format, filename):
        """DV Profile 8 (HDR10 fallback) and DV + HDR10+ use zscale/tonemap on the HDR10 base layer."""
        args = self._run_generate(hdr_format, filename, str(tmp_path), mock_config, transfer_characteristics="PQ")

        # Profile 7/8 uses the HDR10 base layer, so no libplacebo is needed.
        assert "-init_hw_device" not in args
        vf = args[args.index("-vf") + 1]
        assert "zscale" in vf
        assert "tonemap" in vf
        assert "libplacebo" not in vf

    def test_dv_profile8_with_gpu_uses_cuda_and_zscale(
        self,
        tmp_path,
        mock_config,
    ):
        """DV Profile 8 on GPU uses CUDA hwaccel + zscale (reads HDR10 base layer)."""
        args = self._run_generate(
            "Dolby Vision / SMPTE ST 2086",
            "/test/dv_gpu.mkv",
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            transfer_characteristics="PQ",
        )

        # Profile 7/8 with HDR10 fallback — standard path with GPU decode
        assert "-hwaccel" in args
        assert args[args.index("-hwaccel") + 1] == "cuda"
        assert "-init_hw_device" not in args

        # HW decode is active so the video-thread cap must still be present
        # (prevents decoder thread oversubscription across GPU workers).
        assert "-threads:v" in args
        assert args[args.index("-threads:v") + 1] == "1"

        vf = args[args.index("-vf") + 1]
        assert "zscale" in vf
        assert "tonemap" in vf
        assert "libplacebo" not in vf


class TestLibplaceboFallback:
    """Test that libplacebo failure triggers the DV-safe retry with basic fps+scale."""

    def test_generate_images_dv_profile5_libplacebo_failure_falls_back(self, tmp_path, mock_config):
        """When libplacebo FFmpeg call fails, retry with basic fps+scale chain."""
        ran = generate(mock_config, str(tmp_path), hdr_format="Dolby Vision", runs=(FfmpegRun(1), FfmpegRun()))

        assert ran.result[:2] == (True, 1)
        first, second = ran.commands
        assert _after(first, "-init_hw_device") == "vulkan=vk"
        assert "-filter_hw_device" in first
        assert "libplacebo" in _after(first, "-vf")
        # The DV-safe retry is a basic fps+scale, with no Vulkan.
        assert "-init_hw_device" not in second
        assert "-filter_hw_device" not in second
        vf = _after(second, "-vf")
        assert "libplacebo" not in vf
        assert "zscale" not in vf
        assert "fps=" in vf
        assert "scale=w=320:h=240:force_original_aspect_ratio=decrease" in vf


class TestDV5NvidiaTonemapCuda:
    """DV Profile 5 path selection on NVIDIA by whether FFmpeg has ``tonemap_cuda`` with ``apply_dovi``, and the
    retries after a failed tonemap_cuda run."""

    _SCALE = "scale=w=320:h=240:force_original_aspect_ratio=decrease"
    _HW_VULKAN = VulkanProbeResult(device="NVIDIA GeForce RTX 3080 (discrete) (0x2206)", is_software=False)
    _DOZEN = VulkanProbeResult(device="Microsoft Direct3D12 (NVIDIA GeForce RTX 3080)", is_software=False)
    _SW_VULKAN = VulkanProbeResult(device="llvmpipe (LLVM 18.1.3, 256 bits) (software)", is_software=True)
    _NO_VULKAN = VulkanProbeResult(device=None, is_software=False)

    def _vf(self, kind: str, turn: str | None = None) -> str:
        return build_dv5_vf(
            path_kind=kind,
            tonemap_algorithm="hable",
            fps_value=0.2,
            base_scale=f"{turn},{self._SCALE}" if turn else self._SCALE,
        )

    def _run(
        self,
        temp_dir,
        mock_config,
        *,
        gpu: str | None,
        device: str | None,
        vulkan: VulkanProbeResult,
        tonemap_cuda: bool,
        tonemap_videotoolbox: bool = False,
        returncodes: tuple[int, ...] = (0,),
        turn: str | None = None,
        cancel_after_first_run: bool = False,
        generator_patches: dict[str, object] | None = None,
        writes_thumbnails: bool = True,
        stderr_by_run: tuple[str, ...] = (),
    ):
        """Run ``generate_images`` on a DV5 file; each FFmpeg run exits with the next code in ``returncodes`` and
        writes one thumbnail when it exits 0, none otherwise.

        Args:
            writes_thumbnails: False makes every run write nothing, even one that exits 0.
            stderr_by_run: The stderr text each FFmpeg run writes, by run; runs past its end write none.

        Returns:
            (success, or the exception generate_images raised; list of (argv, Popen kwargs) per FFmpeg run; log
            messages; tonemap_cuda probe mock)
        """
        runs = tuple(
            FfmpegRun(
                rc,
                stderr_by_run[i] if i < len(stderr_by_run) else "",
                frames=None if writes_thumbnails else 0,
            )
            for i, rc in enumerate(returncodes)
        )
        ran = generate(
            mock_config,
            temp_dir,
            gpu=gpu,
            device=device,
            video="/test/dv5.mkv",
            hdr_format="Dolby Vision",
            vulkan=vulkan,
            tonemap_cuda=tonemap_cuda,
            tonemap_videotoolbox=tonemap_videotoolbox,
            runs=runs,
            cancel_after_runs=1 if cancel_after_first_run else None,
            patches={"thumbnails_lost_their_colour": False, "display_turn": turn, **(generator_patches or {})},
        )
        result = ran.result if isinstance(ran.result, Exception) else ran.result[0]
        calls = list(zip(ran.commands, ran.popen_kwargs, strict=True))
        return result, calls, ran.messages, ran.tonemap_cuda_probe

    # --- path selection --------------------------------------------------------------------------------------------

    @pytest.mark.parametrize(
        "vulkan",
        [_HW_VULKAN, _DOZEN, _SW_VULKAN, _NO_VULKAN],
        ids=["hardware_vulkan", "dozen", "software_vulkan", "no_vulkan"],
    )
    def test_nvidia_uses_tonemap_cuda_when_ffmpeg_has_it(self, tmp_path, mock_config, vulkan):
        success, runs, messages, probe = self._run(
            str(tmp_path), mock_config, gpu="NVIDIA", device="cuda:0", vulkan=vulkan, tonemap_cuda=True
        )

        assert success is True
        assert len(runs) == 1
        args, kwargs = runs[0]
        assert _after(args, "-hwaccel") == "cuda"
        assert _after(args, "-hwaccel_device") == "0"
        assert _after(args, "-hwaccel_output_format") == "cuda"
        assert args.index("-hwaccel") < args.index("-i")
        assert _after(args, "-threads:v") == "1"
        assert "-init_hw_device" not in args
        assert "-filter_hw_device" not in args
        assert "-skip_frame:v" not in args
        assert _after(args, "-vf") == self._vf(DV5_PATH_NVIDIA_CUDA)
        assert kwargs["env"] is None
        probe.assert_called_once_with()
        assert any("Using CUDA tone mapping" in m for m in messages)
        assert not any("No working Vulkan device" in m for m in messages)

    def test_nvidia_keeps_its_gpu_index_on_tonemap_cuda(self, tmp_path, mock_config):
        _, runs, _, _ = self._run(
            str(tmp_path), mock_config, gpu="NVIDIA", device="cuda:1", vulkan=self._NO_VULKAN, tonemap_cuda=True
        )

        args = runs[0][0]
        assert _after(args, "-hwaccel_device") == "1"
        assert _after(args, "-hwaccel_output_format") == "cuda"

    def test_nvidia_turns_frames_after_download_on_tonemap_cuda(self, tmp_path, mock_config):
        _, runs, _, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            turn="transpose=clock",
        )

        assert _after(runs[0][0], "-vf") == self._vf(DV5_PATH_NVIDIA_CUDA, turn="transpose=clock")

    @pytest.mark.parametrize("turn", [None, "transpose=clock"], ids=["upright", "turned"])
    def test_nvidia_uses_libplacebo_when_ffmpeg_lacks_tonemap_cuda(self, tmp_path, mock_config, turn):
        success, runs, messages, probe = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=False,
            turn=turn,
        )

        assert success is True
        assert len(runs) == 1
        args, _ = runs[0]
        assert _after(args, "-hwaccel") == "cuda"
        assert "-skip_frame:v" not in args, "Dolby Vision metadata depends on the frames between keyframes"
        assert "-hwaccel_output_format" not in args
        assert _after(args, "-init_hw_device") == "vulkan=vk"
        assert _after(args, "-filter_hw_device") == "vk"
        # FFmpeg turns the downloaded frames before hwupload, so the chain carries no turn of its own.
        assert _after(args, "-vf") == self._vf(DV5_PATH_LIBPLACEBO)
        probe.assert_called_once_with()
        assert any("Using libplacebo tone mapping" in m for m in messages)

    @pytest.mark.parametrize("vulkan", [_SW_VULKAN, _NO_VULKAN], ids=["software_vulkan", "no_vulkan"])
    def test_nvidia_warns_and_skips_tone_mapping_when_no_tonemap_cuda_and_no_vulkan(
        self, tmp_path, mock_config, vulkan
    ):
        success, runs, messages, _ = self._run(
            str(tmp_path), mock_config, gpu="NVIDIA", device="cuda:0", vulkan=vulkan, tonemap_cuda=False
        )

        assert success is True
        assert len(runs) == 1
        args, _ = runs[0]
        assert "-init_hw_device" not in args
        vf = _after(args, "-vf")
        assert "tonemap_cuda" not in vf
        assert "libplacebo" not in vf
        assert vf.startswith("fps=fps=")
        assert any("No working Vulkan device" in m for m in messages)

    @pytest.mark.parametrize(
        ("gpu", "device", "kind", "tone_mapper"),
        [
            ("INTEL", "/dev/dri/renderD128", DV5_PATH_INTEL_OPENCL, "OpenCL"),
            ("AMD", "/dev/dri/renderD129", DV5_PATH_VAAPI_VULKAN, "libplacebo"),
            (None, None, DV5_PATH_LIBPLACEBO, "libplacebo"),
        ],
        ids=["intel", "amd", "cpu"],
    )
    def test_other_workers_ignore_tonemap_cuda(self, tmp_path, mock_config, gpu, device, kind, tone_mapper):
        _, runs, messages, probe = self._run(
            str(tmp_path), mock_config, gpu=gpu, device=device, vulkan=self._HW_VULKAN, tonemap_cuda=True
        )

        args = runs[0][0]
        assert _after(args, "-vf") == self._vf(kind)
        assert "-init_hw_device" in args
        probe.assert_not_called()
        assert [m.rstrip("\n") for m in messages if "tone mapping." in m] == [
            "INFO - Dolby Vision profile 5 detected for /test/dv5.mkv (HDR format: Dolby Vision, transfer: None). "
            f"Using {tone_mapper} tone mapping."
        ]

    def test_an_amd_gpu_still_warns_without_vulkan_when_ffmpeg_has_tonemap_cuda(self, tmp_path, mock_config):
        _, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="AMD",
            device="/dev/dri/renderD129",
            vulkan=self._NO_VULKAN,
            tonemap_cuda=True,
        )

        assert "-init_hw_device" not in runs[0][0]
        assert any("No working Vulkan device" in m for m in messages)

    # --- retries after a failed tonemap_cuda run -------------------------------------------------------------------

    @pytest.mark.parametrize("turn", [None, "transpose=clock"], ids=["upright", "turned"])
    def test_failed_tonemap_cuda_retries_on_libplacebo_when_vulkan_is_hardware(self, tmp_path, mock_config, turn):
        success, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:1",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 0),
            turn=turn,
        )

        assert success is True
        assert len(runs) == 2
        first, _ = runs[0]
        assert _after(first, "-vf") == self._vf(DV5_PATH_NVIDIA_CUDA, turn=turn)
        retry, _ = runs[1]
        # The NVIDIA libplacebo chain: CUDA decode into system memory, uploaded to a Vulkan device.
        assert _after(retry, "-hwaccel") == "cuda"
        assert _after(retry, "-hwaccel_device") == "1"
        assert "-hwaccel_output_format" not in retry
        assert _after(retry, "-init_hw_device") == "vulkan=vk"
        assert _after(retry, "-filter_hw_device") == "vk"
        assert _after(retry, "-threads:v") == "1"
        assert "-skip_frame:v" not in retry
        assert _after(retry, "-vf") == self._vf(DV5_PATH_LIBPLACEBO)
        assert "hwupload" in _after(retry, "-vf")
        assert any("CUDA tone mapping failed" in m and m.startswith("WARNING - ") for m in messages)
        assert any("(libplacebo retry)" in m for m in messages)

    @pytest.mark.parametrize("vulkan", [_SW_VULKAN, _NO_VULKAN], ids=["software_vulkan", "no_vulkan"])
    def test_failed_tonemap_cuda_goes_to_dv_safe_retry_without_hardware_vulkan(self, tmp_path, mock_config, vulkan):
        success, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=vulkan,
            tonemap_cuda=True,
            returncodes=(1, 0),
        )

        assert success is True
        assert len(runs) == 2
        retry, _ = runs[1]
        assert "-init_hw_device" not in retry
        vf = _after(retry, "-vf")
        assert "tonemap_cuda" not in vf
        assert "libplacebo" not in vf
        assert vf.startswith("fps=fps=0.2:round=up:start_time=0,setparams=color_trc=bt709,scale_cuda=")
        assert not any("CUDA tone mapping failed" in m for m in messages)
        assert any(m.startswith("WARNING - CUDA tone mapping error for /test/dv5.mkv. Retrying") for m in messages)

    def test_failed_libplacebo_retry_goes_to_dv_safe_retry(self, tmp_path, mock_config):
        success, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 1, 0),
        )

        assert success is True
        assert [_after(args, "-vf") for args, _ in runs[:2]] == [
            self._vf(DV5_PATH_NVIDIA_CUDA),
            self._vf(DV5_PATH_LIBPLACEBO),
        ]
        dv_safe, _ = runs[2]
        assert "-init_hw_device" not in dv_safe
        assert "libplacebo" not in _after(dv_safe, "-vf")
        assert any(m.startswith("WARNING - libplacebo tone mapping error for /test/dv5.mkv") for m in messages)

    def test_the_libplacebo_retry_stderr_reaches_the_dv_safe_retry(self, tmp_path, mock_config):
        _, _, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 1, 0),
            stderr_by_run=("cuda run line\n", "libplacebo run line\n"),
        )

        excerpts = [m.rstrip("\n") for m in messages if m.startswith("DEBUG - FFmpeg stderr excerpt")]
        # The CUDA run's excerpt, then the DV-safe retry's, which holds the libplacebo retry's line too.
        assert excerpts == [
            "DEBUG - FFmpeg stderr excerpt (last 5 lines): cuda run line",
            "DEBUG - FFmpeg stderr excerpt (last 5 lines): cuda run line\nlibplacebo run line",
        ]

    def test_a_libplacebo_retry_that_writes_nothing_says_so_in_the_failure(self, tmp_path, mock_config):
        result, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 0),
            writes_thumbnails=False,
        )

        assert result is False
        assert [_after(args, "-vf") for args, _ in runs] == [
            self._vf(DV5_PATH_NVIDIA_CUDA),
            self._vf(DV5_PATH_LIBPLACEBO),
        ]
        assert any(
            m.startswith("ERROR - FFmpeg produced no preview frames for /test/dv5.mkv: 0 images after libplacebo retry")
            for m in messages
        )

    def test_a_sw_libplacebo_retry_that_writes_nothing_says_so_in_the_failure(self, tmp_path, mock_config):
        result, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            device="/dev/dri/renderD128",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=False,
            returncodes=(1, 0),
            writes_thumbnails=False,
        )

        assert result is False
        assert [_after(args, "-vf") for args, _ in runs] == [
            self._vf(DV5_PATH_INTEL_OPENCL),
            self._vf(DV5_PATH_LIBPLACEBO),
        ]
        assert any(
            m.startswith(
                "ERROR - FFmpeg produced no preview frames for /test/dv5.mkv: 0 images after sw libplacebo retry"
            )
            for m in messages
        )

    def test_a_failed_opencl_run_without_hardware_vulkan_skips_libplacebo(self, tmp_path, mock_config):
        """libplacebo on a software rasteriser exits 0 with green thumbnails."""
        _, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            device="/dev/dri/renderD128",
            vulkan=VulkanProbeResult(device="llvmpipe", is_software=True),
            tonemap_cuda=False,
            returncodes=(1, 0),
        )

        filters = [_after(args, "-vf") for args, _ in runs]
        assert filters[0] == self._vf(DV5_PATH_INTEL_OPENCL)
        assert len(filters) == 2
        assert "libplacebo" not in filters[1]
        assert any(m.startswith("WARNING - OpenCL tone mapping error for /test/dv5.mkv") for m in messages)

    @pytest.mark.parametrize(
        ("stderr", "names_the_conflict"),
        [("Failed to get number of OpenCL platforms: -1001.\n", False), ("No matching devices found.\n", True)],
        ids=["other-error", "no-opencl-device"],
    )
    def test_the_software_retry_says_what_the_gpu_run_said(self, tmp_path, mock_config, stderr, names_the_conflict):
        _, _, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="INTEL",
            device="/dev/dri/renderD128",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=False,
            returncodes=(1, 0),
            stderr_by_run=(stderr, ""),
        )

        (warning,) = [m for m in messages if "Using the CPU with software tone mapping" in m]
        assert "(OpenCL) failed" in warning
        assert ("container runtime" in warning) is names_the_conflict
        assert names_the_conflict or stderr.strip() in warning

    def test_videotoolbox_chain_tone_maps_on_the_gpu_then_scales_on_the_cpu(self):
        """This chain, run on an M2 Max on a 4K Profile 5 sample, exited 0 with each of the six tone-mapping
        algorithms, with correct colours for hable. It scales after the download as the CUDA chain does (only one frame
        per interval gets past fps)."""
        assert build_dv5_vf(DV5_PATH_APPLE_VIDEOTOOLBOX, "bt2390", 0.2, "SCALE") == (
            "fps=fps=0.2:round=up:start_time=0,"
            "tonemap_videotoolbox=format=nv12:p=bt709:t=bt709:m=bt709:tonemap=bt2390:apply_dovi=1,"
            "hwdownload,format=nv12,format=yuv420p,SCALE"
        )

    def test_apple_dv5_tone_maps_with_videotoolbox_and_needs_no_vulkan(self, tmp_path, mock_config):
        success, runs, messages, _ = self._run(
            str(tmp_path), mock_config, gpu="APPLE", device=None, vulkan=self._NO_VULKAN, tonemap_cuda=False,
            tonemap_videotoolbox=True,
        )  # fmt: skip

        assert success is True
        assert len(runs) == 1
        args = runs[0][0]
        assert _after(args, "-hwaccel") == "videotoolbox"
        assert _after(args, "-hwaccel_output_format") == "videotoolbox_vld"
        assert args.index("-hwaccel") < args.index("-i")
        assert "-init_hw_device" not in args
        assert "-filter_hw_device" not in args
        assert "-skip_frame:v" not in args
        assert _after(args, "-vf") == self._vf(DV5_PATH_APPLE_VIDEOTOOLBOX)
        assert any("Using VideoToolbox tone mapping" in m for m in messages)
        assert not any("green and purple" in m for m in messages)

    def test_apple_dv5_turns_the_frames_after_their_download(self, tmp_path, mock_config):
        success, runs, _, _ = self._run(
            str(tmp_path), mock_config, gpu="APPLE", device=None, vulkan=self._NO_VULKAN, tonemap_cuda=False,
            tonemap_videotoolbox=True, turn="transpose=1",
        )  # fmt: skip

        assert success is True
        assert _after(runs[0][0], "-vf") == self._vf(DV5_PATH_APPLE_VIDEOTOOLBOX, "transpose=1")

    @pytest.mark.parametrize("vulkan", ["_HW_VULKAN", "_NO_VULKAN"])
    def test_apple_dv5_fails_and_says_to_rerun_the_installer_when_ffmpeg_lacks_the_filter(
        self, tmp_path, mock_config, vulkan
    ):
        success, runs, messages, _ = self._run(
            str(tmp_path), mock_config, gpu="APPLE", device=None, vulkan=getattr(self, vulkan), tonemap_cuda=False,
            tonemap_videotoolbox=False,
        )  # fmt: skip

        assert success is False
        assert runs == []
        errors = [m for m in messages if m.startswith("ERROR - ")]
        assert len(errors) == 1
        assert "/test/dv5.mkv" in errors[0]
        assert "tonemap_videotoolbox" in errors[0]
        assert "install-worker.sh" in errors[0]

    @pytest.mark.parametrize("vulkan", ["_HW_VULKAN", "_SW_VULKAN", "_NO_VULKAN"])
    def test_a_cpu_worker_on_a_mac_fails_profile_5_and_says_to_use_the_gpu(self, tmp_path, mock_config, vulkan):
        with patch("media_preview_generator.utils.is_macos", return_value=True):
            success, runs, messages, _ = self._run(
                str(tmp_path), mock_config, gpu=None, device=None, vulkan=getattr(self, vulkan), tonemap_cuda=False,
                tonemap_videotoolbox=True,
            )  # fmt: skip

        assert success is False
        assert runs == []
        errors = [m for m in messages if m.startswith("ERROR - ")]
        assert len(errors) == 1
        assert "/test/dv5.mkv" in errors[0]
        assert "Settings → Workers" in errors[0]
        assert not any("green and purple" in m or "Vulkan" in m for m in messages)

    def test_a_cpu_worker_off_a_mac_keeps_the_no_vulkan_path(self, tmp_path, mock_config):
        with patch("media_preview_generator.utils.is_macos", return_value=False):
            success, runs, messages, _ = self._run(
                str(tmp_path), mock_config, gpu=None, device=None, vulkan=self._NO_VULKAN, tonemap_cuda=False
            )

        assert success is True
        assert len(runs) == 1
        assert any("green and purple" in m for m in messages)

    def test_a_failed_videotoolbox_run_has_no_libplacebo_retry(self, tmp_path, mock_config):
        success, runs, messages, _ = self._run(
            str(tmp_path), mock_config, gpu="APPLE", device=None, vulkan=self._HW_VULKAN, tonemap_cuda=False,
            tonemap_videotoolbox=True, returncodes=(1, 0),
            stderr_by_run=("[Parsed_tonemap_videotoolbox_1] Failed to create Metal pipeline\nConversion failed!",),
        )  # fmt: skip

        assert len(runs) == 2
        retry = runs[1][0]
        # The retry keeps VideoToolbox decoding and drops the tone map: a plain fps and scale chain.
        assert _after(retry, "-hwaccel") == "videotoolbox"
        assert (
            _after(retry, "-vf")
            == "fps=fps=0.2:round=up:start_time=0,setparams=color_trc=bt709,scale=w=320:h=240:force_original_aspect_ratio=decrease"
        )
        assert "libplacebo" not in _after(retry, "-vf")
        assert "tonemap_videotoolbox" not in _after(retry, "-vf")
        assert "-init_hw_device" not in retry
        assert not any("libplacebo" in m for m in messages if m.startswith("WARNING - "))

    @pytest.mark.parametrize(
        "generator_patches",
        [
            {"was_interrupted": True},
            {"video_has_no_decoder": True},
            {"video_input_unreadable": True},
        ],
        ids=["stalled_or_stopped", "no_decoder", "input_unreadable"],
    )
    def test_failed_tonemap_cuda_gets_no_libplacebo_retry_when_another_chain_cant_help(
        self, tmp_path, mock_config, generator_patches
    ):
        result, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 0),
            generator_patches=generator_patches,
        )

        assert result is not True
        assert len(runs) == 1
        assert _after(runs[0][0], "-vf") == self._vf(DV5_PATH_NVIDIA_CUDA)
        assert not any("CUDA tone mapping failed" in m for m in messages)

    def test_cancel_before_the_libplacebo_retry_stops_the_file(self, tmp_path, mock_config):
        result, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 0),
            cancel_after_first_run=True,
        )

        assert isinstance(result, CancellationError)
        assert len(runs) == 1
        assert not any("CUDA tone mapping failed" in m for m in messages)

    def test_every_tier_failing_hands_the_file_to_another_gpu_or_the_cpu(self, tmp_path, mock_config):
        result, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=True,
            returncodes=(1, 1, 1),
        )

        assert isinstance(result, CodecNotSupportedError)
        assert [_after(args, "-vf") for args, _ in runs[:2]] == [
            self._vf(DV5_PATH_NVIDIA_CUDA),
            self._vf(DV5_PATH_LIBPLACEBO),
        ]
        assert len(runs) == 3
        assert "libplacebo" not in _after(runs[2][0], "-vf")
        assert any(
            m.startswith("WARNING - CUDA tone mapping failed") and "check the NVIDIA driver" in m for m in messages
        )

    def test_failed_libplacebo_first_run_has_no_libplacebo_retry(self, tmp_path, mock_config):
        """Without tonemap_cuda the first run already is the libplacebo chain: a failure goes straight to DV-safe."""
        _, runs, messages, _ = self._run(
            str(tmp_path),
            mock_config,
            gpu="NVIDIA",
            device="cuda:0",
            vulkan=self._HW_VULKAN,
            tonemap_cuda=False,
            returncodes=(1, 0),
        )

        assert len(runs) == 2
        assert "libplacebo" not in _after(runs[1][0], "-vf")
        assert any(m.startswith("WARNING - libplacebo tone mapping error") for m in messages)


_ZSCALE_ERROR = "[Parsed_zscale_1 @ 0x55eb] Generic error in an external library\n"


class TestZscaleErrorRetry:
    """Test that zscale colorspace errors trigger the DV-safe retry path."""

    def test_generate_images_zscale_error_triggers_dv_safe_retry(self, tmp_path, mock_config):
        """Bracketed zscale error in stderr triggers DV-safe retry (fps+scale)."""
        failed = FfmpegRun(187, _ZSCALE_ERROR)

        ran = generate(mock_config, str(tmp_path), gpu="NVIDIA", hdr_format="HDR10", runs=(failed, failed, FfmpegRun()))

        assert ran.result[:2] == (True, 1)
        assert len(ran.commands) == 3
        # NVIDIA DV-safe retry keeps scale_cuda + hwdownload (issue #218).
        vf = _after(ran.commands[2], "-vf")
        assert "scale_cuda=w=320:h=240:force_original_aspect_ratio=decrease" in vf
        assert "hwdownload" in vf
        assert "zscale" not in vf
        assert "tonemap" not in vf


class TestDVSafeRetryGpuFailure:
    """A DV-safe retry that fails on the GPU too hands the file on."""

    def test_generate_images_dv_safe_retry_gpu_failure_raises_codec_error(self, tmp_path, mock_config):
        ran = generate(
            mock_config, str(tmp_path), gpu="NVIDIA", hdr_format="HDR10", runs=(FfmpegRun(187, _ZSCALE_ERROR),)
        )

        assert isinstance(ran.result, CodecNotSupportedError)
        assert len(ran.commands) == 3
