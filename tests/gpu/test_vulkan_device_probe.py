"""The libplacebo Vulkan device probe: which device it picks and what it caches."""

import json
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.gpu import (
    get_vulkan_device_info,
)
from tests.helpers.gpu_host import _no_host_commands  # noqa: F401 - fixtures


class TestProbeVulkanDevice:
    """Unit tests for the libplacebo Vulkan device probe (DV5 green-bug detector)."""

    @pytest.fixture(autouse=True)
    def _no_host_libglx_nvidia(self, monkeypatch):
        """Strategy 2d looks for libGLX_nvidia on disk; a test box with an NVIDIA driver must not change these tests."""
        from media_preview_generator.gpu import vulkan_probe

        monkeypatch.setattr(vulkan_probe, "_LIBGLX_NVIDIA_GLOBS", ())

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_parses_intel_hardware_device(self, mock_run, _mock_vk):
        from media_preview_generator.gpu.vulkan_probe import _probe_vulkan_device

        mock_run.return_value = MagicMock(
            returncode=0,
            stderr=(
                "[Vulkan @ 0x7f00] Supported layers:\n"
                "[Vulkan @ 0x7f00] GPU listing:\n"
                "[Vulkan @ 0x7f00]     0: Intel(R) Graphics (RPL-S) (integrated) (0xa780)\n"
                "[Vulkan @ 0x7f00]     1: llvmpipe (LLVM 18.1.3, 256 bits) (software) (0x0)\n"
                "[Vulkan @ 0x7f00] Device 0 selected: Intel(R) Graphics (RPL-S) (integrated) (0xa780)\n"
            ),
        )
        assert _probe_vulkan_device() == "Intel(R) Graphics (RPL-S) (integrated) (0xa780)"

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_parses_llvmpipe_software_device(self, mock_run, _mock_vk):
        from media_preview_generator.gpu.vulkan_probe import _probe_vulkan_device

        mock_run.return_value = MagicMock(
            returncode=0,
            stderr=(
                "[Vulkan @ 0x7f00] GPU listing:\n"
                "[Vulkan @ 0x7f00]     0: llvmpipe (LLVM 18.1.3, 256 bits) (software) (0x0)\n"
                "[Vulkan @ 0x7f00] Device 0 selected: llvmpipe (LLVM 18.1.3, 256 bits) (software) (0x0)\n"
            ),
        )
        assert _probe_vulkan_device() == "llvmpipe (LLVM 18.1.3, 256 bits) (software) (0x0)"

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=False,
    )
    def test_no_vulkan_support_returns_none(self, _mock_vk):
        from media_preview_generator.gpu.vulkan_probe import _probe_vulkan_device

        # Must not invoke subprocess when Vulkan hwaccel is absent.
        with patch("media_preview_generator.subprocesses.bounded_process.run_bounded") as mock_run:
            assert _probe_vulkan_device() is None
            mock_run.assert_not_called()

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_subprocess_timeout_is_no_answer(self, mock_run, _mock_vk):
        import subprocess as _sp

        from media_preview_generator.gpu.ffmpeg_capabilities import FFmpegNoAnswerError
        from media_preview_generator.gpu.vulkan_probe import _probe_vulkan_device

        mock_run.side_effect = _sp.TimeoutExpired(cmd=["ffmpeg"], timeout=10)
        with pytest.raises(FFmpegNoAnswerError, match="didn't answer within 10 seconds"):
            _probe_vulkan_device()

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_stderr_without_device_line_returns_none(self, mock_run, _mock_vk):
        from media_preview_generator.gpu.vulkan_probe import _probe_vulkan_device

        mock_run.return_value = MagicMock(
            returncode=1,
            stderr="ffmpeg error: no Vulkan driver available\n",
        )
        assert _probe_vulkan_device() is None

    # --- Layer 3 multi-strategy probe tests ---------------------------------

    @staticmethod
    def _stderr_with_device(device_name: str) -> str:
        return f"[Vulkan @ 0x7f00] Device 0 selected: {device_name}\n"

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_2_egl_vendor_override_succeeds(self, mock_run, mock_find_icd, mock_find_egl, _mock_vk):
        """Strategy 1 returns llvmpipe, Strategy 2 forces
        __EGL_VENDOR_LIBRARY_FILENAMES → subprocess picks up NVIDIA →
        env override is cached and the NVIDIA device is returned. The
        VK_DRIVER_FILES fallback (Strategy 2b) does NOT fire.
        """
        from media_preview_generator.gpu import (
            get_vulkan_env_overrides,
        )

        mock_find_egl.return_value = "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        mock_find_icd.return_value = "/etc/vulkan/icd.d/nvidia_icd.json"
        mock_run.side_effect = [
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (LLVM 18.1.3, 256 bits) (software) (0x0)"),
            ),
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("NVIDIA TITAN RTX (discrete) (0x1e02)"),
            ),
        ]

        device = get_vulkan_device_info().device
        assert device == "NVIDIA TITAN RTX (discrete) (0x1e02)"
        # Two probes fired: Strategy 1 + Strategy 2. Strategy 2b and 3
        # did NOT fire because Strategy 2 succeeded.
        assert mock_run.call_count == 2
        strategy_2_call = mock_run.call_args_list[1]
        env_arg = strategy_2_call.kwargs.get("env") or {}
        assert env_arg.get("__EGL_VENDOR_LIBRARY_FILENAMES") == "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        # Strategy 2 does NOT set VK_DRIVER_FILES — it's a gentler fix
        # that still lets the loader enumerate other ICDs for Mesa
        # fallback on dual-GPU hosts.
        assert "VK_DRIVER_FILES" not in env_arg
        assert get_vulkan_env_overrides() == {
            "__EGL_VENDOR_LIBRARY_FILENAMES": ("/usr/share/glvnd/egl_vendor.d/10_nvidia.json")
        }

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_2b_vk_driver_files_fallback_when_egl_retry_fails(
        self, mock_run, mock_find_icd, mock_find_egl, _mock_vk
    ):
        """Strategy 1 fails, Strategy 2 (EGL vendor override) also
        fails, Strategy 2b (VK_DRIVER_FILES + EGL) succeeds → cached
        env override carries BOTH keys."""
        from media_preview_generator.gpu import (
            get_vulkan_env_overrides,
        )

        mock_find_egl.return_value = "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        mock_find_icd.return_value = "/etc/vulkan/icd.d/nvidia_icd.json"
        mock_run.side_effect = [
            # Strategy 1: llvmpipe
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
            # Strategy 2: still llvmpipe
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
            # Strategy 2b: success
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("NVIDIA GeForce RTX 4090 (discrete)"),
            ),
        ]

        device = get_vulkan_device_info().device
        assert device == "NVIDIA GeForce RTX 4090 (discrete)"
        assert mock_run.call_count == 3
        strategy_2b_call = mock_run.call_args_list[2]
        env_arg = strategy_2b_call.kwargs.get("env") or {}
        assert env_arg.get("VK_DRIVER_FILES") == "/etc/vulkan/icd.d/nvidia_icd.json"
        assert env_arg.get("__EGL_VENDOR_LIBRARY_FILENAMES") == "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        assert get_vulkan_env_overrides() == {
            "VK_DRIVER_FILES": "/etc/vulkan/icd.d/nvidia_icd.json",
            "__EGL_VENDOR_LIBRARY_FILENAMES": ("/usr/share/glvnd/egl_vendor.d/10_nvidia.json"),
        }

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_libegl_nvidia")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_2c_synthesises_vendor_json_when_missing_but_libegl_present(
        self,
        mock_run,
        mock_find_icd,
        mock_find_egl,
        mock_find_libegl,
        _mock_vk,
        tmp_path,
    ):
        """Strategy 2c: no GLVND vendor JSON on disk but libEGL_nvidia.so.0
        IS present → synthesise a JSON into a tempfile, point
        ``__EGL_VENDOR_LIBRARY_FILENAMES`` at it, re-probe, and cache
        the env override on success.

        This is the in-container fix for users whose
        ``nvidia-container-toolkit`` mounts the NVIDIA libraries but
        omits the three-line GLVND vendor config that routes libEGL
        lookups at NVIDIA.  Per NVIDIA's own minimum Dockerfile
        guidance (forums.developer.nvidia.com thread 242883), a bare
        ``libEGL_nvidia.so.0`` ``library_path`` is sufficient.
        """
        from media_preview_generator.gpu import (
            get_vulkan_env_overrides,
        )

        mock_find_egl.return_value = None  # no GLVND vendor JSON on disk
        mock_find_icd.return_value = "/etc/vulkan/icd.d/nvidia_icd.json"
        mock_find_libegl.return_value = "/usr/lib/x86_64-linux-gnu/libEGL_nvidia.so.580.119.02"

        mock_run.side_effect = [
            # Strategy 1: llvmpipe (no vendor JSON on disk → NVIDIA ICD
            # init fails internally and loader falls back to llvmpipe)
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
            # Strategy 2c: probe with the synthesised vendor JSON →
            # NVIDIA ICD init succeeds and the loader returns the real
            # Quadro.
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("Quadro P4000 (discrete) (0x1bb1)"),
            ),
        ]

        # Point the tempfile root at pytest's tmp_path for cleanliness.
        with patch(
            "media_preview_generator.utils.tempfile.gettempdir",
            return_value=str(tmp_path),
        ):
            device = get_vulkan_device_info().device

        assert device == "Quadro P4000 (discrete) (0x1bb1)"

        # Strategy 1 ran, Strategy 2 was skipped (no vendor on disk),
        # Strategy 2c synthesised + re-probed.  Total subprocess runs: 2.
        assert mock_run.call_count == 2

        # Synthesised JSON must exist and have the exact three-line
        # payload NVIDIA's own minimum Dockerfile uses.
        synth_path = tmp_path / "plex_previews_nvidia_egl_vendor.json"
        assert synth_path.exists()
        payload = json.loads(synth_path.read_text())
        assert payload == {
            "file_format_version": "1.0.0",
            "ICD": {"library_path": "libEGL_nvidia.so.0"},
        }

        # Strategy 2c probe was invoked with the synthesised path as
        # __EGL_VENDOR_LIBRARY_FILENAMES.
        strategy_2c_call = mock_run.call_args_list[1]
        env_arg = strategy_2c_call.kwargs.get("env") or {}
        assert env_arg.get("__EGL_VENDOR_LIBRARY_FILENAMES") == str(synth_path)
        assert "VK_DRIVER_FILES" not in env_arg

        # Env override is cached so ``get_vulkan_env_overrides()``
        # propagates it into the real FFmpeg subprocess on the
        # libplacebo DV5 path.
        assert get_vulkan_env_overrides() == {
            "__EGL_VENDOR_LIBRARY_FILENAMES": str(synth_path),
        }

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_libegl_nvidia")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_2c_writes_vendor_json_to_a_nodes_temp_folder(
        self,
        mock_run,
        mock_find_icd,
        mock_find_egl,
        mock_find_libegl,
        _mock_vk,
        tmp_path,
        monkeypatch,
    ):
        """A node run read-only has no writable system temp: the vendor JSON goes to its NODE_TEMP_DIR instead."""
        from media_preview_generator.gpu import get_vulkan_env_overrides

        node_temp = tmp_path / "node-temp"
        node_temp.mkdir()
        monkeypatch.setenv("MODE", "node")
        monkeypatch.setenv("NODE_TEMP_DIR", str(node_temp))
        mock_find_egl.return_value = None
        mock_find_icd.return_value = "/etc/vulkan/icd.d/nvidia_icd.json"
        mock_find_libegl.return_value = "/usr/lib/x86_64-linux-gnu/libEGL_nvidia.so.580.119.02"
        llvmpipe = MagicMock(returncode=0, stderr=self._stderr_with_device("llvmpipe (software) (0x0)"))
        quadro = MagicMock(returncode=0, stderr=self._stderr_with_device("Quadro P4000 (discrete) (0x1bb1)"))
        # Strategy 1 lands on llvmpipe; only a probe that got the vendor JSON finds the Quadro.
        mock_run.side_effect = lambda *_a, **kw: (
            quadro
            if (kw.get("env") or {}).get("__EGL_VENDOR_LIBRARY_FILENAMES", "").startswith(str(node_temp))
            else llvmpipe
        )

        with patch("tempfile.gettempdir", return_value=str(tmp_path / "no-such-system-temp")):
            device = get_vulkan_device_info().device

        synth_path = node_temp / "plex_previews_nvidia_egl_vendor.json"
        assert device == "Quadro P4000 (discrete) (0x1bb1)"
        assert synth_path.exists()
        assert get_vulkan_env_overrides() == {"__EGL_VENDOR_LIBRARY_FILENAMES": str(synth_path)}

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_libegl_nvidia")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_2c_skipped_when_libegl_nvidia_missing(
        self, mock_run, mock_find_icd, mock_find_egl, mock_find_libegl, _mock_vk
    ):
        """Strategy 2c must not fabricate a vendor JSON when
        ``libEGL_nvidia.so.0`` is absent — the synthesised file would
        point at a non-existent library.  Falls through to Strategy 2b.
        """

        mock_find_egl.return_value = None
        mock_find_icd.return_value = "/etc/vulkan/icd.d/nvidia_icd.json"
        mock_find_libegl.return_value = None  # the critical gate

        mock_run.side_effect = [
            # Strategy 1: llvmpipe
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
            # Strategy 2b (VK_DRIVER_FILES): also fails
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
            # Strategy 3: diagnostic capture
            MagicMock(
                returncode=0,
                stderr="[Vulkan Loader] Diagnostic capture\n" + self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
        ]

        device = get_vulkan_device_info().device
        assert device == "llvmpipe (software) (0x0)"
        # Strategy 2 skipped (no vendor JSON), Strategy 2c skipped (no
        # libEGL_nvidia target), Strategy 2b runs, Strategy 3 captures.
        # Total: Strategy 1 + 2b + 3 = 3 calls.
        assert mock_run.call_count == 3

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_libegl_nvidia")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_2c_skipped_when_vendor_json_already_present(
        self, mock_run, mock_find_icd, mock_find_egl, mock_find_libegl, _mock_vk
    ):
        """Strategy 2c must not synthesise a file when the real GLVND
        vendor JSON is already on disk — Strategy 2 handles that case.
        """

        mock_find_egl.return_value = "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        mock_find_icd.return_value = "/etc/vulkan/icd.d/nvidia_icd.json"
        mock_find_libegl.return_value = "/usr/lib/x86_64-linux-gnu/libEGL_nvidia.so.0"

        mock_run.side_effect = [
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("NVIDIA RTX A4000 (discrete)"),
            ),
        ]

        device = get_vulkan_device_info().device
        assert device == "NVIDIA RTX A4000 (discrete)"
        # Strategy 1 + Strategy 2 (real vendor JSON succeeds) = 2 calls.
        # Strategy 2c is gated on ``nvidia_egl_vendor is None`` and
        # must not invoke ``find_libegl_nvidia``.
        assert mock_run.call_count == 2
        mock_find_libegl.assert_not_called()

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_libegl_nvidia")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_all_retries_skipped_when_nothing_to_retry(
        self, mock_run, mock_find_icd, mock_find_egl, mock_find_libegl, _mock_vk
    ):
        """No NVIDIA ICD JSON, no EGL vendor JSON, no libEGL_nvidia →
        Strategies 2, 2c, and 2b are all skipped → Strategy 3 runs a
        VK_LOADER_DEBUG=all capture → only two subprocess calls
        (Strategy 1 + Strategy 3).
        """
        from media_preview_generator.gpu import (
            get_vulkan_env_overrides,
        )

        mock_find_egl.return_value = None
        mock_find_icd.return_value = None
        # Strategy 2c gate: no libEGL_nvidia on the host means
        # synthesising a vendor JSON would point at a non-existent
        # library, so 2c correctly no-ops.
        mock_find_libegl.return_value = None
        mock_run.side_effect = [
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
            MagicMock(
                returncode=0,
                stderr=(
                    "[Vulkan Loader] Searching ICDs in /etc/vulkan/icd.d/\n"
                    "[Vulkan Loader] No ICDs found\n" + self._stderr_with_device("llvmpipe (software) (0x0)")
                ),
            ),
        ]

        device = get_vulkan_device_info().device
        assert device == "llvmpipe (software) (0x0)"
        assert mock_run.call_count == 2
        assert get_vulkan_env_overrides() == {}

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe._find_libglx_nvidia")
    @patch("media_preview_generator.gpu.vulkan_probe.find_libegl_nvidia")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_2d_writes_the_icd_json_when_only_the_driver_library_arrived(
        self, mock_run, mock_find_icd, mock_find_egl, mock_find_libegl, mock_find_libglx, _mock_vk, tmp_path
    ):
        """Issue #419: --gpus all without the NVIDIA runtime brings libGLX_nvidia (NVIDIA's Vulkan driver) but no
        nvidia_icd.json. Verified on a real container: the EGL vendor JSON alone (2c) still gets llvmpipe; the ICD
        JSON plus the EGL vendor JSON together get the GPU. The probe writes both and keeps them for FFmpeg."""
        from media_preview_generator.gpu import get_vulkan_env_overrides

        mock_find_icd.return_value = None
        mock_find_egl.return_value = None
        mock_find_libegl.return_value = "/usr/lib/x86_64-linux-gnu/libEGL_nvidia.so.0"
        mock_find_libglx.return_value = "/usr/lib/x86_64-linux-gnu/libGLX_nvidia.so.0"
        mock_run.side_effect = [
            MagicMock(returncode=0, stderr=self._stderr_with_device("llvmpipe (software) (0x0)")),
            MagicMock(returncode=0, stderr=self._stderr_with_device("llvmpipe (software) (0x0)")),
            MagicMock(returncode=0, stderr=self._stderr_with_device("Quadro P5000 (discrete) (0x1bb0)")),
        ]

        with patch("media_preview_generator.utils.tempfile.gettempdir", return_value=str(tmp_path)):
            device = get_vulkan_device_info().device

        assert device == "Quadro P5000 (discrete) (0x1bb0)"
        assert mock_run.call_count == 3
        icd_path = tmp_path / "plex_previews_nvidia_icd.json"
        vendor_path = tmp_path / "plex_previews_nvidia_egl_vendor.json"
        assert json.loads(icd_path.read_text()) == {
            "file_format_version": "1.0.1",
            "ICD": {"library_path": "libGLX_nvidia.so.0", "api_version": "1.3.0"},
        }
        expected_env = {"VK_DRIVER_FILES": str(icd_path), "__EGL_VENDOR_LIBRARY_FILENAMES": str(vendor_path)}
        env_arg = mock_run.call_args_list[2].kwargs.get("env") or {}
        assert {key: env_arg.get(key) for key in expected_env} == expected_env
        assert get_vulkan_env_overrides() == expected_env

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe._find_libglx_nvidia")
    @patch("media_preview_generator.gpu.vulkan_probe.find_libegl_nvidia")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_2d_failing_leaves_no_override_and_the_capture_uses_its_files(
        self, mock_run, mock_find_icd, mock_find_egl, mock_find_libegl, mock_find_libglx, _mock_vk, tmp_path
    ):
        """A written ICD JSON that still gets software Vulkan isn't kept for FFmpeg, and the diagnostic capture runs
        with it so the bundle shows why NVIDIA's driver refused."""
        from media_preview_generator.gpu import get_vulkan_env_overrides

        mock_find_icd.return_value = None
        mock_find_egl.return_value = "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        mock_find_libegl.return_value = None
        mock_find_libglx.return_value = "/usr/lib/libGLX_nvidia.so.0"
        software = MagicMock(returncode=0, stderr=self._stderr_with_device("llvmpipe (software) (0x0)"))
        mock_run.side_effect = [software, software, software, software]

        with patch("media_preview_generator.utils.tempfile.gettempdir", return_value=str(tmp_path)):
            device = get_vulkan_device_info().device

        assert device == "llvmpipe (software) (0x0)"
        # Strategy 1, 2 (real vendor JSON), 2d, 3.
        assert mock_run.call_count == 4
        assert get_vulkan_env_overrides() == {}
        env_2d = mock_run.call_args_list[2].kwargs.get("env") or {}
        assert env_2d.get("__EGL_VENDOR_LIBRARY_FILENAMES") == "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        capture_env = mock_run.call_args_list[3].kwargs.get("env") or {}
        assert capture_env.get("VK_DRIVER_FILES") == str(tmp_path / "plex_previews_nvidia_icd.json")
        assert capture_env.get("VK_LOADER_DEBUG") == "all"

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe._find_libglx_nvidia")
    @patch("media_preview_generator.gpu.vulkan_probe.find_libegl_nvidia", return_value=None)
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json", return_value=None)
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    @pytest.mark.parametrize(
        ("icd", "libglx"),
        [
            pytest.param("/etc/vulkan/icd.d/nvidia_icd.json", "/usr/lib/libGLX_nvidia.so.0", id="real-icd-present"),
            pytest.param(None, None, id="no-driver-library"),
        ],
    )
    def test_strategy_2d_writes_nothing_when_it_isnt_needed_or_cant_help(
        self, mock_run, mock_find_icd, _egl, _libegl, mock_find_libglx, _mock_vk, icd, libglx, tmp_path
    ):
        """A real nvidia_icd.json is used as it is (Strategy 2b), and without libGLX_nvidia there's no driver for a
        written JSON to point at."""
        from media_preview_generator.gpu.vulkan_probe import _probe_vulkan_device

        mock_find_icd.return_value = icd
        mock_find_libglx.return_value = libglx
        mock_run.return_value = MagicMock(returncode=0, stderr=self._stderr_with_device("llvmpipe (software) (0x0)"))

        with patch("media_preview_generator.utils.tempfile.gettempdir", return_value=str(tmp_path)):
            _probe_vulkan_device()

        assert not (tmp_path / "plex_previews_nvidia_icd.json").exists()
        assert all("plex_previews_nvidia_icd.json" not in str(c.kwargs.get("env")) for c in mock_run.call_args_list)

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_3_diagnostic_capture_populates_debug_buffer(
        self, mock_run, mock_find_icd, mock_find_egl, _mock_vk
    ):
        """Strategy 1, 2, and 2b all fail → Strategy 3 captures the
        VK_LOADER_DEBUG=all stderr into the module-level debug buffer
        that ``/api/system/vulkan/debug`` exposes.
        """
        # Use the public entry point `get_vulkan_device_info` so the
        # cache flag is set correctly and the auto-trigger in
        # `get_vulkan_debug_buffer` does not re-probe.
        from media_preview_generator.gpu import (
            get_vulkan_debug_buffer,
            get_vulkan_device_info,
        )

        mock_find_egl.return_value = "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        mock_find_icd.return_value = "/etc/vulkan/icd.d/nvidia_icd.json"
        diagnostic_stderr = (
            "[Vulkan Loader] VK_LOADER_DEBUG=all\n"
            "[Vulkan Loader] Scanning /etc/vulkan/icd.d/nvidia_icd.json\n"
            "[Vulkan Loader] ERROR: libnvidia-glvkspirv.so: cannot open shared object file\n"
            "[Vulkan Loader] Skipping ICD\n" + self._stderr_with_device("llvmpipe (software) (0x0)")
        )
        mock_run.side_effect = [
            # Strategy 1: software
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
            # Strategy 2: still software
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
            # Strategy 2b: still software
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
            # Strategy 3: diagnostic capture
            MagicMock(returncode=0, stderr=diagnostic_stderr),
        ]

        get_vulkan_device_info()
        assert mock_run.call_count == 4
        strategy_3_call = mock_run.call_args_list[3]
        env_arg = strategy_3_call.kwargs.get("env") or {}
        assert env_arg.get("VK_LOADER_DEBUG") == "all"
        assert env_arg.get("VK_DRIVER_FILES") == "/etc/vulkan/icd.d/nvidia_icd.json"
        assert env_arg.get("__EGL_VENDOR_LIBRARY_FILENAMES") == "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        buf = get_vulkan_debug_buffer()
        assert "libnvidia-glvkspirv.so: cannot open" in buf
        assert "VK_LOADER_DEBUG=all" in buf

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_vulkan_env_overrides_auto_triggers_probe(self, mock_run, mock_find_icd, mock_find_egl, _mock_vk):
        """Calling get_vulkan_env_overrides() before the probe has run
        must trigger the probe synchronously so that workers on the
        libplacebo DV5 path don't see an empty override dict just
        because no HTTP endpoint has warmed the cache yet.

        This is the regression guard for the startup-timing bug where
        the Plex scheduler revived a pending job before the first
        /api/system/vulkan poll fired.
        """
        from media_preview_generator.gpu import get_vulkan_env_overrides
        from media_preview_generator.gpu.vulkan_probe import _VULKAN_DEVICE_PROBED

        # Sanity: nothing has probed yet.
        assert _VULKAN_DEVICE_PROBED is False

        mock_find_egl.return_value = "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        mock_find_icd.return_value = "/etc/vulkan/icd.d/nvidia_icd.json"
        mock_run.side_effect = [
            # Strategy 1: llvmpipe
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("llvmpipe (software) (0x0)"),
            ),
            # Strategy 2: NVIDIA via EGL override
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("NVIDIA TITAN RTX (discrete)"),
            ),
        ]

        # First call: no probe has run. The accessor must trigger one.
        overrides = get_vulkan_env_overrides()
        assert overrides == {"__EGL_VENDOR_LIBRARY_FILENAMES": ("/usr/share/glvnd/egl_vendor.d/10_nvidia.json")}
        assert mock_run.call_count == 2  # Strategy 1 + Strategy 2

        # Second call: cached. Must NOT re-probe.
        overrides_again = get_vulkan_env_overrides()
        assert overrides_again == overrides
        assert mock_run.call_count == 2  # unchanged

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_1_success_does_not_touch_debug_buffer_or_overrides(
        self, mock_run, mock_find_icd, mock_find_egl, _mock_vk
    ):
        """Happy path: Strategy 1 returns a real hardware device → no
        retries, no diagnostic capture, no env override."""
        from media_preview_generator.gpu import (
            get_vulkan_debug_buffer,
            get_vulkan_env_overrides,
        )

        mock_run.return_value = MagicMock(
            returncode=0,
            stderr=self._stderr_with_device("NVIDIA GeForce RTX 4090 (discrete) (0x2684)"),
        )

        device = get_vulkan_device_info().device
        assert device == "NVIDIA GeForce RTX 4090 (discrete) (0x2684)"
        assert mock_run.call_count == 1
        # File-discovery helpers must NOT be called on the happy path.
        mock_find_egl.assert_not_called()
        mock_find_icd.assert_not_called()
        assert get_vulkan_env_overrides() == {}
        assert get_vulkan_debug_buffer() == ""

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_1_intel_with_nvidia_icd_falls_through_to_retries(
        self, mock_run, mock_find_icd, mock_find_egl, _mock_vk
    ):
        """Dual-GPU host (Intel iGPU + NVIDIA dGPU) under --runtime=nvidia:
        strategy 1 picks Intel ANV by default, but NVIDIA ICD is present on
        disk.  The probe must fall through to strategy 2/2b rather than
        accepting Intel, otherwise NVIDIA-worker DV5 jobs run libplacebo
        on the Intel iGPU (cross-GPU shuffle, ~40% speed hit, steals Intel
        worker cycles).
        """
        from media_preview_generator.gpu import (
            get_vulkan_env_overrides,
        )

        mock_find_egl.return_value = "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        mock_find_icd.return_value = "/etc/vulkan/icd.d/nvidia_icd.json"
        mock_run.side_effect = [
            # Strategy 1: Intel ANV (hardware, non-NVIDIA)
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("Intel(R) Graphics (RPL-S) (integrated) (0xa780)"),
            ),
            # Strategy 2: __EGL_VENDOR_LIBRARY_FILENAMES — still Intel
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("Intel(R) Graphics (RPL-S) (integrated) (0xa780)"),
            ),
            # Strategy 2b: VK_DRIVER_FILES + EGL together → NVIDIA wins
            MagicMock(
                returncode=0,
                stderr=self._stderr_with_device("NVIDIA TITAN RTX (discrete) (0x1e02)"),
            ),
        ]

        device = get_vulkan_device_info().device
        assert device == "NVIDIA TITAN RTX (discrete) (0x1e02)"
        # Strategies 1, 2, and 2b all fired (3 probes).
        assert mock_run.call_count == 3
        # Final env overrides must carry BOTH keys — this is the combo
        # that actually works on the user's container; EGL alone returns
        # Intel, VK_DRIVER_FILES alone returns VK_ERROR_INCOMPATIBLE_DRIVER.
        assert get_vulkan_env_overrides() == {
            "VK_DRIVER_FILES": "/etc/vulkan/icd.d/nvidia_icd.json",
            "__EGL_VENDOR_LIBRARY_FILENAMES": ("/usr/share/glvnd/egl_vendor.d/10_nvidia.json"),
        }

    @patch(
        "media_preview_generator.gpu.vulkan_probe.is_hwaccel_available",
        return_value=True,
    )
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_egl_vendor_json")
    @patch("media_preview_generator.gpu.vulkan_probe.find_nvidia_icd_json")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_strategy_1_intel_without_nvidia_icd_accepts_intel(self, mock_run, mock_find_icd, mock_find_egl, _mock_vk):
        """Intel-only host (no NVIDIA anywhere): strategy 1 returns Intel
        and short-circuits.  NVIDIA-specific retries must NOT fire — the
        user has no NVIDIA GPU to route to."""
        from media_preview_generator.gpu import (
            get_vulkan_env_overrides,
        )

        mock_find_icd.return_value = None  # no NVIDIA ICD on this host
        mock_run.return_value = MagicMock(
            returncode=0,
            stderr=self._stderr_with_device("Intel(R) Graphics (RPL-S) (integrated) (0xa780)"),
        )

        device = get_vulkan_device_info().device
        assert device == "Intel(R) Graphics (RPL-S) (integrated) (0xa780)"
        assert mock_run.call_count == 1
        # The EGL helper should NOT be called — we short-circuit once we
        # know there's no NVIDIA ICD to route to.
        mock_find_egl.assert_not_called()
        assert get_vulkan_env_overrides() == {}


class TestGetVulkanDeviceInfo:
    """Unit tests for get_vulkan_device_info() — the cached info builder."""

    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_intel_hardware_is_not_software(self, mock_probe):
        from media_preview_generator.gpu import get_vulkan_device_info

        mock_probe.return_value = "Intel(R) Graphics (RPL-S) (integrated) (0xa780)"
        info = get_vulkan_device_info()
        assert info.device.startswith("Intel(R) Graphics")
        assert info.is_software is False

    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_llvmpipe_is_software(self, mock_probe):
        from media_preview_generator.gpu import get_vulkan_device_info

        mock_probe.return_value = "llvmpipe (LLVM 18.1.3, 256 bits) (software) (0x0)"
        info = get_vulkan_device_info()
        assert "llvmpipe" in info.device
        assert info.is_software is True

    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_lavapipe_is_software(self, mock_probe):
        from media_preview_generator.gpu import get_vulkan_device_info

        mock_probe.return_value = "lavapipe (whatever) (software)"
        info = get_vulkan_device_info()
        assert info.is_software is True

    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_none_device_not_software(self, mock_probe):
        from media_preview_generator.gpu import get_vulkan_device_info

        mock_probe.return_value = None
        info = get_vulkan_device_info()
        assert info.device is None
        assert info.is_software is False

    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_probe_is_called_once_and_cached(self, mock_probe):
        from media_preview_generator.gpu import get_vulkan_device_info

        mock_probe.return_value = "Intel(R) Graphics"
        get_vulkan_device_info()
        get_vulkan_device_info()
        get_vulkan_device_info()
        assert mock_probe.call_count == 1


class TestIsNvidiaVulkanDevice:
    """Tests for is_nvidia_vulkan_device vendor-prefix rejection."""

    @pytest.mark.parametrize(
        "device,expected",
        [
            # Real NVIDIA device names from various driver versions.
            ("NVIDIA GeForce RTX 4090 (discrete)", True),
            ("NVIDIA TITAN RTX", True),
            ("GeForce RTX 3080", True),
            ("Quadro P4000", True),
            ("Tesla T4", True),
            # Intel: name-based brand hint ("titan") must NOT overrule the
            # Intel vendor prefix.  Guards against a hypothetical future
            # Intel SKU colliding with the NVIDIA "titan" brand hint.
            ("Intel(R) Graphics (RPL-S) (integrated) (0xa780)", False),
            ("Intel Arc A380 Graphics", False),
            ("Intel Titan Extreme (hypothetical)", False),
            # AMD driver prefix blocks name-based misclassification.
            ("AMD Radeon RX 7900 XTX (discrete)", False),
            ("AMD Radeon TITAN XT Ultra (hypothetical)", False),
            # Software rasterisers.
            ("llvmpipe (LLVM 18.1.3, 256 bits) (software) (0x0)", False),
            ("lavapipe (software)", False),
            # Empty/None.
            ("", False),
            (None, False),
        ],
    )
    def test_classification(self, device, expected):
        from media_preview_generator.gpu.vulkan_probe import is_nvidia_vulkan_device

        assert is_nvidia_vulkan_device(device) is expected


class TestVulkanProbeConcurrentFirstCalls:
    """Workers that hit the DV5 path together must share one probe."""

    def test_concurrent_first_calls_run_the_probe_once(self):
        import threading
        import time

        from media_preview_generator.gpu import vulkan_probe

        vulkan_probe._reset_vulkan_device_cache()
        runs = []

        def slow_probe():
            runs.append(1)
            time.sleep(0.05)
            return "Intel UHD"

        with patch.object(vulkan_probe, "_probe_vulkan_device", side_effect=slow_probe):
            threads = [threading.Thread(target=vulkan_probe.get_vulkan_device_info) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        vulkan_probe._reset_vulkan_device_cache()
        assert len(runs) == 1
