"""Why Vulkan falls back to software, and the warning the web UI builds from it."""

from unittest.mock import patch

import pytest

from tests.helpers.gpu_host import _no_host_commands  # noqa: F401 - fixtures
from tests.helpers.vulkan_diag import nvidia_diagnosis


class TestGetVulkanInfoAPI:
    """Unit tests for get_vulkan_info() in api_system (the HTML warning builder)."""

    def setup_method(self):
        from media_preview_generator.gpu.cache import _gpu_cache

        # Force-populate the shared GPU cache with an empty list so
        # ensure_gpu_cache() inside get_vulkan_info() skips real
        # hardware detection.  Individual tests override this via
        # _set_gpus() to exercise specific branches.
        _gpu_cache["result"] = []

    def teardown_method(self):
        from media_preview_generator.gpu.cache import _gpu_cache

        # Leave the cache in the default "not yet detected" state so
        # unrelated tests that follow behave like a fresh process.
        _gpu_cache["result"] = None

    @staticmethod
    def _set_gpus(gpus):
        from media_preview_generator.gpu.cache import _gpu_cache

        _gpu_cache["result"] = gpus

    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_hardware_device_returns_no_warning(self, mock_probe):
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        mock_probe.return_value = "Intel(R) Graphics (RPL-S)"
        info = get_vulkan_info()
        assert info["device"].startswith("Intel(R) Graphics")
        assert "warning" not in info

    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_llvmpipe_returns_warning_with_fix_instructions(self, mock_probe):
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        mock_probe.return_value = "llvmpipe (software)"
        # setup_method sets an empty GPU cache → Case E (no GPU detected);
        # that branch still contains the shared-header plain-English
        # summary and the generic /dev/dri forwarding hint.
        info = get_vulkan_info()
        assert "warning" in info
        warning = info["warning"]
        assert "Dolby Vision Profile 5" in warning
        # No hardware Vulkan → DV5 thumbnails skip tone mapping: normal brightness, wrong colours.
        assert "green and purple" in warning
        assert "/dev/dri" in warning

    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_no_vulkan_returns_no_warning(self, mock_probe):
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        mock_probe.return_value = None
        info = get_vulkan_info()
        assert info["device"] is None
        assert "warning" not in info

    # --- GPU-aware branches -------------------------------------------------

    # --- Case A (pure NVIDIA) diagnostic dispatch --------------------------
    #
    # Case A now splits into four sub-cases based on what
    # diagnose_vulkan_environment() returns. Each test mocks the
    # diagnostic helper to target one sub-case deterministically.

    @patch("media_preview_generator.gpu.vulkan_diagnosis.diagnose_vulkan_environment")
    @patch("media_preview_generator.web.routes.api_vulkan.glob.glob")
    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_case_a1_missing_graphics_capability(self, mock_probe, mock_glob, mock_diag):
        """Case A1: NVIDIA-only + NVIDIA_DRIVER_CAPABILITIES missing 'graphics'
        → warning names the specific env var and gives the fix.
        """
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        mock_probe.return_value = "llvmpipe (software)"
        mock_glob.return_value = []
        mock_diag.return_value = nvidia_diagnosis(nvidia_capabilities_has_graphics=False)
        self._set_gpus(
            [
                {
                    "type": "NVIDIA",
                    "device": "/dev/nvidia0",
                    "name": "NVIDIA GeForce RTX 3080",
                }
            ]
        )

        warning = get_vulkan_info()["warning"]
        assert "NVIDIA GeForce RTX 3080" in warning
        # Case A1 specifically names the missing capability and the fix.
        assert "graphics" in warning
        assert "NVIDIA_DRIVER_CAPABILITIES" in warning
        assert "NVIDIA_DRIVER_CAPABILITIES=all" in warning
        # Must NOT trigger the other sub-cases.
        assert "diagnostic bundle" not in warning
        assert "nvidia-container-toolkit#1559" not in warning
        assert "already forwarded" not in warning

    @patch("media_preview_generator.gpu.vulkan_diagnosis.diagnose_vulkan_environment")
    @patch("media_preview_generator.web.routes.api_vulkan.glob.glob")
    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_case_a2_graphics_set_but_icd_json_missing(self, mock_probe, mock_glob, mock_diag):
        """Case A2: 'graphics' capability is set but the NVIDIA ICD JSON
        is missing → blame the driver 570–579 regression or CDI mode.
        """
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        mock_probe.return_value = "llvmpipe (software)"
        mock_glob.return_value = []
        mock_diag.return_value = nvidia_diagnosis(nvidia_icd_json_path=None, nvidia_driver_version="572.56")
        self._set_gpus(
            [
                {
                    "type": "NVIDIA",
                    "device": "/dev/nvidia0",
                    "name": "NVIDIA TITAN RTX",
                }
            ]
        )

        warning = get_vulkan_info()["warning"]
        assert "NVIDIA TITAN RTX" in warning
        # Case A2 cites the specific driver regression and the issue link.
        assert "nvidia-container-toolkit#1041" in warning
        assert "570" in warning
        assert "572.56" in warning  # echoes the detected driver version back

    @patch("media_preview_generator.gpu.vulkan_diagnosis.diagnose_vulkan_environment")
    @patch("media_preview_generator.web.routes.api_vulkan.glob.glob")
    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_case_a3_icd_present_but_libnvidia_glvkspirv_missing(self, mock_probe, mock_glob, mock_diag):
        """Case A3: ICD JSON is present but libnvidia-glvkspirv.so is not
        → blame the CDI manifest bug and point at legacy-mode workaround.
        """
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        mock_probe.return_value = "llvmpipe (software)"
        mock_glob.return_value = []
        mock_diag.return_value = nvidia_diagnosis(libnvidia_glvkspirv_found=False)
        self._set_gpus(
            [
                {
                    "type": "NVIDIA",
                    "device": "/dev/nvidia0",
                    "name": "NVIDIA GeForce RTX 4090",
                }
            ]
        )

        warning = get_vulkan_info()["warning"]
        assert "NVIDIA GeForce RTX 4090" in warning
        assert "libnvidia-glvkspirv" in warning
        assert "nvidia-container-toolkit#1559" in warning
        assert "legacy" in warning  # points at mode = "legacy" workaround

    @patch("media_preview_generator.gpu.vulkan_diagnosis.diagnose_vulkan_environment")
    @patch("media_preview_generator.web.routes.api_vulkan.glob.glob")
    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_case_a4_all_checks_pass_but_loader_still_rejected(self, mock_probe, mock_glob, mock_diag):
        """Case A4: all the usual NVIDIA container requirements are
        satisfied but Vulkan still fell back to software → tell the
        user to file an issue with the diagnostic bundle.
        """
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        mock_probe.return_value = "llvmpipe (software)"
        mock_glob.return_value = []
        mock_diag.return_value = nvidia_diagnosis()
        self._set_gpus(
            [
                {
                    "type": "NVIDIA",
                    "device": "/dev/nvidia0",
                    "name": "NVIDIA Quadro P2000",
                }
            ]
        )

        warning = get_vulkan_info()["warning"]
        assert "NVIDIA Quadro P2000" in warning
        assert "diagnostic bundle" in warning
        assert "/api/system/vulkan/debug" in warning

    @patch("media_preview_generator.gpu.vulkan_diagnosis.diagnose_vulkan_environment")
    @patch("media_preview_generator.web.routes.api_vulkan.glob.glob")
    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_pure_nvidia_with_dri_mapped_still_dispatches_into_case_a(self, mock_probe, mock_glob, mock_diag):
        """Regression guard: pure-NVIDIA host with /dev/dri already
        forwarded should STILL go through the Case A dispatch, not fall
        through to the Intel/AMD case (for hosts whose Mesa setup is
        broken). Mounting /dev/dri on a Mesa-less host does nothing —
        the fix has to come from the NVIDIA side.
        """
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        mock_probe.return_value = "llvmpipe (software)"
        mock_glob.return_value = ["/dev/dri/renderD128"]  # IS mapped
        mock_diag.return_value = nvidia_diagnosis(nvidia_capabilities_has_graphics=False)
        self._set_gpus(
            [
                {
                    "type": "NVIDIA",
                    "device": "/dev/nvidia0",
                    "name": "NVIDIA TITAN RTX",
                }
            ]
        )

        warning = get_vulkan_info()["warning"]
        # Should hit A1 (missing graphics), not the Intel/AMD case.
        assert "NVIDIA TITAN RTX" in warning
        assert "NVIDIA_DRIVER_CAPABILITIES" in warning
        assert "already forwarded" not in warning  # Intel/AMD text
        assert "vainfo" not in warning  # Intel/AMD text

    @patch("media_preview_generator.web.routes.api_vulkan.glob.glob")
    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_intel_with_dri_mapped_points_at_drivers_or_perms(self, mock_probe, mock_glob):
        """Intel host with /dev/dri already forwarded but
        rendering still fell back → diagnose host drivers or render-node
        permissions rather than repeating the mount instructions.
        """
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        mock_probe.return_value = "llvmpipe (software)"
        mock_glob.return_value = ["/dev/dri/renderD128"]
        self._set_gpus(
            [
                {
                    "type": "INTEL",
                    "device": "/dev/dri/renderD128",
                    "name": "Intel UHD Graphics 630",
                }
            ]
        )

        warning = get_vulkan_info()["warning"]
        assert "Intel UHD Graphics 630" in warning
        assert "already forwarded" in warning
        assert "vainfo" in warning
        assert "permissions" in warning
        # Already mounted — must not re-recommend mounting.
        assert "Docker Compose:" not in warning

    @patch("media_preview_generator.web.routes.api_vulkan.glob.glob")
    @patch("media_preview_generator.gpu.vulkan_probe._probe_vulkan_device")
    def test_no_gpu_detected_explains_missing_hardware(self, mock_probe, mock_glob):
        """Case E: Vulkan is llvmpipe and no GPU is detected at all →
        explain that no hardware is visible to the container and give
        per-vendor forwarding hints.
        """
        from media_preview_generator.gpu.vulkan_diagnosis import get_vulkan_info

        mock_probe.return_value = "llvmpipe (software)"
        mock_glob.return_value = []
        self._set_gpus([])

        warning = get_vulkan_info()["warning"]
        assert "No GPU detected" in warning
        assert "--runtime=nvidia" in warning
        assert "/dev/dri" in warning


class TestDiagnoseVulkanEnvironment:
    """Unit tests for diagnose_vulkan_environment() — the Layer-4 helper
    that reads ``os.environ`` and the filesystem to power the Case A
    dispatch and the ``/api/system/vulkan/debug`` endpoint."""

    def _diag(self):
        from media_preview_generator.gpu.vulkan_diagnosis import diagnose_vulkan_environment

        return diagnose_vulkan_environment()

    @pytest.mark.parametrize(
        ("capabilities", "has_graphics"),
        [
            ("all", True),
            ("compute,video,utility,graphics", True),
            ("compute,video,utility", False),
            (None, False),
        ],
        ids=["all", "explicit", "common_default_without_graphics", "env_unset"],
    )
    def test_graphics_capability_follows_the_env_var(self, monkeypatch, capabilities, has_graphics):
        if capabilities is None:
            monkeypatch.delenv("NVIDIA_DRIVER_CAPABILITIES", raising=False)
        else:
            monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", capabilities)
        diag = self._diag()
        assert diag["nvidia_capabilities_has_graphics"] is has_graphics
        assert diag["nvidia_capabilities"] == capabilities

    @patch("media_preview_generator.gpu.vulkan_check.os.path.exists")
    def test_nvidia_icd_json_found_at_etc_path(self, mock_exists, monkeypatch):
        monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", "all")
        # Return True only for the /etc/ path, False elsewhere.
        mock_exists.side_effect = lambda p: p == "/etc/vulkan/icd.d/nvidia_icd.json"
        diag = self._diag()
        assert diag["nvidia_icd_json_path"] == "/etc/vulkan/icd.d/nvidia_icd.json"

    @patch("media_preview_generator.gpu.vulkan_check.os.path.exists")
    def test_nvidia_icd_json_found_at_usr_share_path(self, mock_exists, monkeypatch):
        monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", "all")
        mock_exists.side_effect = lambda p: p == "/usr/share/vulkan/icd.d/nvidia_icd.json"
        diag = self._diag()
        assert diag["nvidia_icd_json_path"] == "/usr/share/vulkan/icd.d/nvidia_icd.json"

    @patch("media_preview_generator.gpu.vulkan_check.os.path.exists")
    def test_nvidia_icd_json_absent_returns_none(self, mock_exists, monkeypatch):
        monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", "all")
        mock_exists.return_value = False
        diag = self._diag()
        assert diag["nvidia_icd_json_path"] is None
        assert diag["nvidia_drm_loaded"] is False

    @patch("media_preview_generator.gpu.vulkan_check.glob.glob")
    def test_libnvidia_glvkspirv_found_when_any_glob_matches(self, mock_glob, monkeypatch):
        monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", "all")
        # Make the first glob path return a match, others empty.
        mock_glob.side_effect = lambda p: (
            ["/usr/lib/x86_64-linux-gnu/libnvidia-glvkspirv.so.580.0.0"] if "x86_64" in p else []
        )
        assert self._diag()["libnvidia_glvkspirv_found"] is True

    @patch("media_preview_generator.gpu.vulkan_check.glob.glob")
    def test_libnvidia_glvkspirv_missing_when_all_globs_empty(self, mock_glob, monkeypatch):
        monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", "all")
        mock_glob.return_value = []
        assert self._diag()["libnvidia_glvkspirv_found"] is False

    @patch("media_preview_generator.gpu.vulkan_check.glob.glob")
    def test_libegl_nvidia_found_when_any_glob_matches(self, mock_glob, monkeypatch):
        """Strategy 2c gate: ``libEGL_nvidia.so.0`` present in the
        container must be reflected in the diagnostic dict so the
        debug bundle can tell users why Strategy 2c did or didn't run.
        """
        monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", "all")
        mock_glob.side_effect = lambda p: (
            ["/usr/lib/x86_64-linux-gnu/libEGL_nvidia.so.580.119.02"] if "libEGL_nvidia" in p else []
        )
        diag = self._diag()
        assert diag["libegl_nvidia_found"] is True

    @patch("media_preview_generator.gpu.vulkan_check.glob.glob")
    def test_libegl_nvidia_missing_when_all_globs_empty(self, mock_glob, monkeypatch):
        monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", "all")
        mock_glob.return_value = []
        assert self._diag()["libegl_nvidia_found"] is False

    @patch("media_preview_generator.gpu.vulkan_check.os.path.exists")
    def test_nvidia_egl_vendor_json_path_found_at_usr_share(self, mock_exists, monkeypatch):
        """Strategy 2c informational field: the GLVND vendor JSON path
        if present at either standard location, or None otherwise.
        """
        monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", "all")
        mock_exists.side_effect = lambda p: p == "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"
        diag = self._diag()
        assert diag["nvidia_egl_vendor_json_path"] == "/usr/share/glvnd/egl_vendor.d/10_nvidia.json"

    @patch("media_preview_generator.gpu.vulkan_check.os.path.exists")
    def test_nvidia_egl_vendor_json_path_absent_returns_none(self, mock_exists, monkeypatch):
        monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", "all")
        mock_exists.return_value = False
        diag = self._diag()
        assert diag["nvidia_egl_vendor_json_path"] is None

    @patch("media_preview_generator.gpu.vulkan_check.os.path.exists")
    def test_nvidia_driver_version_parsed_from_proc(self, mock_exists, monkeypatch, tmp_path):
        monkeypatch.setenv("NVIDIA_DRIVER_CAPABILITIES", "all")
        mock_exists.side_effect = lambda p: (
            p
            in (
                "/proc/driver/nvidia",
                "/proc/driver/nvidia/version",
            )
        )
        # Point the open() inside diagnose_vulkan_environment at a real
        # temp file whose content looks like a real NVRM version line.
        proc_file = tmp_path / "nvidia_version"
        proc_file.write_text(
            "NVRM version: NVIDIA UNIX x86_64 Kernel Module  570.133.07  "
            "Thu Mar 20 14:50:40 UTC 2025\n"
            "GCC version:  gcc (Debian 12.2.0-14) 12.2.0\n"
        )

        original_open = open

        def fake_open(path, *args, **kwargs):
            if path == "/proc/driver/nvidia/version":
                return original_open(proc_file, *args, **kwargs)
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(
            "media_preview_generator.gpu.vulkan_check.open",
            fake_open,
            raising=False,
        )
        diag = self._diag()
        assert diag["nvidia_drm_loaded"] is True
        assert diag["nvidia_driver_version"] == "570.133.07"
