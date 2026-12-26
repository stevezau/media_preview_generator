"""Finding GPUs and naming them: render nodes, lspci, Apple and NVIDIA."""

import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.gpu import (
    detect,
    detect_all_gpus,
    enumeration,
    ffmpeg_capabilities,
    get_gpu_name,
    pci,
)
from media_preview_generator.gpu.enumeration import get_gpu_devices
from media_preview_generator.subprocesses import bounded_process
from tests.helpers.gpu_host import _no_host_commands  # noqa: F401 - fixtures


class TestGetGPUDevices:
    """Test GPU device enumeration."""

    @pytest.mark.parametrize(
        ("nodes", "mounted", "expected"),
        [
            pytest.param(
                {"card0": "renderD129", "card1": "renderD128"},
                {"/dev/dri/renderD128", "/dev/dri/renderD129"},
                [("card0", "/dev/dri/renderD129"), ("card1", "/dev/dri/renderD128")],
                id="each-card-gets-its-own-node",
            ),
            pytest.param(
                {"card0": "renderD129", "card1": "renderD128"},
                {"/dev/dri/renderD128"},
                [("card1", "/dev/dri/renderD128")],
                id="node-not-mounted-in-the-container",
            ),
            pytest.param(
                {"card0": None, "card1": "renderD128"},
                {"/dev/dri/renderD128"},
                [("card1", "/dev/dri/renderD128")],
                id="card-without-a-render-node",
            ),
        ],
    )
    def test_get_gpu_devices(self, monkeypatch, nodes, mounted, expected):
        """Cards are matched to the render node on the same device; connector entries are not cards."""
        sysfs = "/sys/class/drm"
        devices = {f"{sysfs}/{card}/device": f"/sys/devices/{card}" for card in nodes}
        devices |= {f"{sysfs}/{node}/device": f"/sys/devices/{card}" for card, node in nodes.items() if node}
        entries = ["card0-HDMI-A-1", *nodes, *sorted(node for node in nodes.values() if node)]
        monkeypatch.setattr(enumeration.platform, "system", lambda: "Linux")
        monkeypatch.setattr(enumeration.os.path, "exists", lambda path: path == sysfs or path in mounted)
        monkeypatch.setattr(enumeration.os, "listdir", lambda path: entries)
        monkeypatch.setattr(enumeration.os.path, "realpath", lambda path: devices[path])
        monkeypatch.setattr(enumeration.os.path, "islink", lambda path: True)
        monkeypatch.setattr(enumeration.os, "readlink", lambda path: "../../../bus/pci/drivers/amdgpu")

        assert get_gpu_devices() == [(card, node, "amdgpu") for card, node in expected]

    @patch("media_preview_generator.gpu.detect.os.path.exists")
    def test_get_gpu_devices_no_drm(self, mock_exists):
        """Test when /sys/class/drm doesn't exist."""
        mock_exists.return_value = False

        devices = get_gpu_devices()

        # Should return empty list
        assert devices == []


class TestGetGPUName:
    """Test GPU name retrieval."""

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_gpu_name_nvidia(self, mock_run):
        """Test getting NVIDIA GPU name from nvidia-smi."""
        mock_run.return_value = MagicMock(returncode=0, stdout="NVIDIA GeForce RTX 3080\n")

        name = get_gpu_name("NVIDIA", "cuda")

        assert "RTX 3080" in name

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_gpu_name_nvidia_failure(self, mock_run):
        """Test fallback when nvidia-smi fails."""
        mock_run.return_value = MagicMock(returncode=1)

        name = get_gpu_name("NVIDIA", "cuda")

        assert "NVIDIA" in name
        assert "GPU" in name

    @patch("media_preview_generator.gpu.enumeration.drm_pci_bus_id", return_value="0000:00:02.0")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_gpu_name_intel_vaapi(self, mock_run, _mock_address):
        """Test getting Intel GPU name for VAAPI."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="00:02.0 VGA compatible controller: Intel Corporation UHD Graphics 770\n",
        )

        name = get_gpu_name("INTEL", "/dev/dri/renderD128")

        assert name == "Intel Corporation UHD Graphics 770"

    @patch("media_preview_generator.gpu.enumeration.drm_pci_bus_id", return_value="0000:01:00.0")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_gpu_name_amd_vaapi(self, mock_run, _mock_address):
        """Test getting AMD GPU name from lspci."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="01:00.0 VGA compatible controller: Advanced Micro Devices [AMD/ATI] Navi 21 [Radeon RX 6800/6800 XT]\n",
        )

        name = get_gpu_name("AMD", "/dev/dri/renderD128")

        assert name == "Advanced Micro Devices [AMD/ATI] Navi 21 [Radeon RX 6800/6800 XT]"

    @pytest.mark.parametrize("bus", ["06", "0a", "c1"])
    @pytest.mark.parametrize("vendor", ["AMD", "INTEL"])
    def test_names_the_gpu_itself_not_the_bridge_above_it(self, tmp_path, monkeypatch, vendor, bus):
        address = f"0000:{bus}:00.0"
        device = tmp_path / "devices" / "pci0000:00" / "0000:00:01.1" / address
        device.mkdir(parents=True)
        node = tmp_path / "drm" / "renderD128"
        node.mkdir(parents=True)
        (node / "device").symlink_to(device)
        monkeypatch.setattr(pci, "SYSFS_DRM", str(tmp_path / "drm"))
        names = {address: "The card's own name", "0000:00:01.1": "GPP Bridge"}

        def lspci(cmd, **_):
            assert cmd[:2] == ["lspci", "-s"]
            return MagicMock(returncode=0, stdout=f"{cmd[2][5:]} VGA compatible controller: {names[cmd[2]]}\n")

        monkeypatch.setattr(bounded_process, "run_bounded", lspci)

        assert get_gpu_name(vendor, "/dev/dri/renderD128") == "The card's own name"

    @pytest.mark.parametrize(
        ("vendor", "expected"),
        [("AMD", "Advanced Micro Devices, Inc. [AMD/ATI] Navi 31"), ("INTEL", "Intel Corporation DG2 [Arc A380]")],
    )
    def test_without_an_address_the_first_display_device_of_the_vendor_names_it(self, monkeypatch, vendor, expected):
        listing = (
            "0000:00:00.0 Host bridge: Advanced Micro Devices, Inc. [AMD] Root Complex\n"
            "0000:00:02.0 Display controller: Intel Corporation DG2 [Arc A380]\n"
            "0000:c1:00.0 3D controller: Advanced Micro Devices, Inc. [AMD/ATI] Navi 31\n"
        )
        monkeypatch.setattr(bounded_process, "run_bounded", lambda *a, **k: MagicMock(returncode=0, stdout=listing))
        monkeypatch.setattr(enumeration, "drm_pci_bus_id", lambda node: None)

        assert get_gpu_name(vendor, "/dev/dri/renderD128") == expected


class TestAppleGPU:
    """Test Apple GPU detection functions."""

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_apple_gpu_name_success(self, mock_run):
        """Test getting Apple GPU name successfully."""
        from media_preview_generator.gpu.enumeration import _get_apple_gpu_name

        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="Graphics/Displays:\n\n  Chipset Model: Apple M1 Pro\n  Type: GPU",
        )

        result = _get_apple_gpu_name()
        assert result == "Apple M1 Pro"

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_apple_gpu_name_error(self, mock_run):
        """Test getting Apple GPU name with error."""
        from media_preview_generator.gpu.enumeration import _get_apple_gpu_name

        mock_run.side_effect = Exception("Command failed")

        result = _get_apple_gpu_name()
        assert "Apple" in result  # Should return fallback

    @patch("platform.machine")
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_get_apple_gpu_name_arm64_fallback(self, mock_run, mock_machine):
        """Test getting Apple GPU name with ARM64 fallback."""
        from media_preview_generator.gpu.enumeration import _get_apple_gpu_name

        mock_run.return_value = MagicMock(returncode=0, stdout="No chipset info")
        mock_machine.return_value = "arm64"

        result = _get_apple_gpu_name()
        assert result == "Apple Silicon GPU"


class TestLspciGPUDetection:
    """Test lspci GPU detection."""

    @pytest.mark.parametrize(
        ("run", "expected"),
        [
            (
                {
                    "return_value": MagicMock(
                        returncode=0,
                        stdout="00:02.0 VGA compatible controller: Advanced Micro Devices [AMD/ATI] Radeon RX 6800 XT",
                    )
                },
                "AMD",
            ),
            (
                {
                    "return_value": MagicMock(
                        returncode=0, stdout="00:02.0 Display controller: Intel Corporation UHD Graphics 630"
                    )
                },
                "INTEL",
            ),
            (
                {
                    "return_value": MagicMock(
                        returncode=0, stdout="01:00.0 VGA compatible controller: NVIDIA Corporation GeForce RTX 3080"
                    )
                },
                "NVIDIA",
            ),
            ({"return_value": MagicMock(returncode=0, stdout="00:02.0 Display controller: ARM Mali GPU")}, "ARM"),
            ({"return_value": MagicMock(returncode=1)}, "UNKNOWN"),
            ({"return_value": MagicMock(returncode=0, stdout="")}, "UNKNOWN"),
            ({"return_value": MagicMock(returncode=0, stdout="00:1f.3 Audio device: Intel Corporation")}, "UNKNOWN"),
            (
                {
                    "return_value": MagicMock(
                        returncode=0, stdout="00:02.0 VGA compatible controller: Matrox Corporation"
                    )
                },
                "UNKNOWN",
            ),
            ({"side_effect": FileNotFoundError()}, "UNKNOWN"),
            ({"side_effect": subprocess.TimeoutExpired("lspci", 5)}, "UNKNOWN"),
            ({"side_effect": Exception("Unexpected error")}, "UNKNOWN"),
        ],
        ids=[
            "amd",
            "intel",
            "nvidia",
            "arm",
            "command_failure",
            "empty_output",
            "audio_device_only",
            "unrecognized_vendor",
            "lspci_not_installed",
            "timeout",
            "unexpected_exception",
        ],
    )
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_detect_gpu_type_from_lspci(self, mock_run, run, expected):
        from media_preview_generator.gpu.enumeration import detect_gpu_type_from_lspci

        mock_run.configure_mock(**run)

        assert detect_gpu_type_from_lspci() == expected


class TestParseLspciGPUName:
    """Test parsing lspci GPU names.

    The class is split into two halves:
      * ``test_parse_lspci_gpu_name_*_falls_back_when_lspci_fails`` — exercise
        the rc=1 fallback branch (returns ``"<TYPE> GPU"``).
      * ``test_parse_lspci_gpu_name_*_extracts_model`` — exercise the actual
        parser (rc=0 with a realistic ``lspci`` line) so a regression in the
        ``parts = line.split(":")`` / ``parts[2].strip()`` parser is caught.
    """

    # ---- fallback branch (rc=1) ----

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_parse_lspci_gpu_name_nvidia_falls_back_when_lspci_fails(self, mock_run):
        from media_preview_generator.gpu.enumeration import _parse_lspci_gpu_name

        mock_run.return_value = MagicMock(returncode=1)

        result = _parse_lspci_gpu_name("NVIDIA")
        assert result == "NVIDIA GPU"

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_parse_lspci_gpu_name_amd_falls_back_when_lspci_fails(self, mock_run):
        from media_preview_generator.gpu.enumeration import _parse_lspci_gpu_name

        mock_run.return_value = MagicMock(returncode=1)

        result = _parse_lspci_gpu_name("AMD")
        assert result == "AMD GPU"

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_parse_lspci_gpu_name_intel_falls_back_when_lspci_fails(self, mock_run):
        from media_preview_generator.gpu.enumeration import _parse_lspci_gpu_name

        mock_run.return_value = MagicMock(returncode=1)

        result = _parse_lspci_gpu_name("INTEL")
        assert result == "INTEL GPU"

    # ---- positive parse branch (rc=0 + realistic lspci stdout) ----
    #
    # The SUT in ``enumeration.py`` splits each line on ":",
    # filters for "VGA" + the vendor token, and returns ``parts[2].strip()``.
    # For a line like ``"01:00.0 VGA compatible controller: Advanced Micro
    # Devices [AMD/ATI] Radeon RX 6800"`` the split yields four parts:
    #   parts[0] = "01"
    #   parts[1] = "00.0 VGA compatible controller"
    #   parts[2] = " Advanced Micro Devices [AMD/ATI] Radeon RX 6800"
    # so the returned model is the trimmed parts[2].

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_parse_lspci_gpu_name_amd_extracts_model(self, mock_run):
        """rc=0 + realistic AMD VGA line → parser returns the model substring."""
        from media_preview_generator.gpu.enumeration import _parse_lspci_gpu_name

        lspci_stdout = (
            "00:02.0 Host bridge: Intel Corp. Skylake [no match]\n"
            "01:00.0 VGA compatible controller: Advanced Micro Devices [AMD/ATI] Radeon RX 6800\n"
            "02:00.0 Audio device: AMD HDMI Audio [no VGA, must be skipped]\n"
        )
        mock_run.return_value = MagicMock(returncode=0, stdout=lspci_stdout)

        result = _parse_lspci_gpu_name("AMD")
        # Must be the parsed model string, not the fallback "AMD GPU".
        assert result != "AMD GPU", f"parser fell through to fallback; got {result!r}"
        assert "Radeon RX 6800" in result, f"expected RX 6800 model in {result!r}"
        assert "AMD/ATI" in result, f"expected vendor token in {result!r}"

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_parse_lspci_gpu_name_intel_extracts_model(self, mock_run):
        """rc=0 + realistic Intel VGA line → parser returns the model substring."""
        from media_preview_generator.gpu.enumeration import _parse_lspci_gpu_name

        lspci_stdout = (
            "00:00.0 Host bridge: Intel Corp. 8th Gen Core [no match]\n"
            "00:02.0 VGA compatible controller: Intel Corporation UHD Graphics 630 (rev 02)\n"
        )
        mock_run.return_value = MagicMock(returncode=0, stdout=lspci_stdout)

        result = _parse_lspci_gpu_name("INTEL")
        assert result != "INTEL GPU", f"parser fell through to fallback; got {result!r}"
        assert "UHD Graphics 630" in result, f"expected UHD model in {result!r}"

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_parse_lspci_gpu_name_no_matching_vendor_falls_back(self, mock_run):
        """rc=0 but no VGA line matches the requested vendor → fallback string."""
        from media_preview_generator.gpu.enumeration import _parse_lspci_gpu_name

        # Asking for AMD but only an Intel VGA line exists.
        lspci_stdout = "00:02.0 VGA compatible controller: Intel Corporation UHD Graphics 630\n"
        mock_run.return_value = MagicMock(returncode=0, stdout=lspci_stdout)

        result = _parse_lspci_gpu_name("AMD")
        assert result == "AMD GPU"


class TestGPUVendorFromDriver:
    """Test driver-to-vendor mapping."""

    def test_known_drivers(self):
        from media_preview_generator.gpu.enumeration import get_gpu_vendor_from_driver

        with patch(
            "media_preview_generator.gpu.enumeration.detect_gpu_type_from_lspci",
            return_value="UNKNOWN",
        ):
            assert get_gpu_vendor_from_driver("nvidia") == "NVIDIA"
            assert get_gpu_vendor_from_driver("amdgpu") == "AMD"
            assert get_gpu_vendor_from_driver("i915") == "INTEL"

    @patch("media_preview_generator.gpu.enumeration.is_wsl2", return_value=False)
    @patch("media_preview_generator.gpu.enumeration.detect_gpu_type_from_lspci")
    def test_unknown_driver_uses_lspci(self, mock_lspci, _mock_wsl):
        from media_preview_generator.gpu.enumeration import get_gpu_vendor_from_driver

        mock_lspci.return_value = "AMD"
        assert get_gpu_vendor_from_driver("somedriver") == "AMD"


class TestCheckDeviceAccess:
    """Test device access checking."""

    @patch("os.access", return_value=True)
    @patch("os.path.exists", return_value=True)
    def test_accessible_device(self, _mock_exists, _mock_access):
        from media_preview_generator.gpu.detect import _check_device_access

        ok, reason = _check_device_access("/dev/dri/renderD128")
        assert ok is True
        assert reason == "accessible"

    @patch("os.path.exists", return_value=False)
    def test_nonexistent_device(self, _mock_exists):
        from media_preview_generator.gpu.detect import _check_device_access

        ok, reason = _check_device_access("/dev/dri/renderD999")
        assert ok is False
        assert reason == "not_found"


class TestNvidiaWithoutRenderNodes:
    """nvidia-smi finds NVIDIA cards where /dev/dri has nothing: WSL2, and the NVIDIA container runtime."""

    CARD = {"index": "0", "name": "NVIDIA GeForce RTX 5080", "uuid": "GPU-abc"}

    @pytest.fixture
    def host(self, monkeypatch):
        state = SimpleNamespace(hwaccels=["cuda", "vaapi"], cards=[self.CARD], cuda_works=True, wsl2=False, smi_calls=0)

        def smi():
            state.smi_calls += 1
            return state.cards

        monkeypatch.setattr(detect.platform, "system", lambda: "Linux")
        monkeypatch.setattr(detect, "get_gpu_devices", lambda: [])
        monkeypatch.setattr(detect, "scan_dev_dri_render_devices", lambda: [])
        monkeypatch.setattr(detect, "nvidia_gpu_without_driver", lambda: False)
        monkeypatch.setattr(detect, "is_wsl2", lambda: state.wsl2)
        monkeypatch.setattr(ffmpeg_capabilities, "get_ffmpeg_hwaccels", lambda: state.hwaccels)
        monkeypatch.setattr(detect, "enumerate_nvidia_gpus_via_smi", smi)
        monkeypatch.setattr(detect, "_test_hwaccel_functionality", lambda *a, **k: state.cuda_works)
        return state

    def test_a_working_card_is_listed_on_its_cuda_index(self, host):
        assert detect_all_gpus() == [
            (
                "NVIDIA",
                "cuda:0",
                {
                    "name": "NVIDIA GeForce RTX 5080",
                    "acceleration": "CUDA",
                    "device_path": "cuda:0",
                    "render_device": None,
                    "card": "nvidia-0",
                    "driver": "nvidia",
                    "uuid": "GPU-abc",
                    "status": "ok",
                },
            )
        ]

    def test_a_card_that_fails_its_cuda_test_is_a_failed_row_that_says_what_to_do(self, host):
        # nvidia-smi works but the container is missing the 'video' driver capability, so NVDEC can't start.
        host.cuda_works = False

        ((vendor, device, info),) = detect_all_gpus()

        assert (vendor, device, info["status"]) == ("NVIDIA", "cuda:0", "failed")
        assert "NVIDIA_DRIVER_CAPABILITIES=all" in info["error_detail"]

    def test_nvidia_smi_is_not_asked_when_ffmpeg_has_no_cuda(self, host):
        host.hwaccels = ["vaapi"]

        assert detect_all_gpus() == []
        assert host.smi_calls == 0

    def test_nothing_is_listed_when_nvidia_smi_lists_no_card(self, host):
        host.cards = []

        assert detect_all_gpus() == []

    @pytest.mark.parametrize("wsl2", [True, False], ids=["wsl2", "linux"])
    def test_the_wsl2_advice_is_logged_only_under_wsl2(self, host, loguru_caplog, wsl2):
        host.wsl2 = wsl2

        detect_all_gpus()

        assert any("WSL2 detected" in r.getMessage() for r in loguru_caplog.records) is wsl2


class TestRenderNodeFallback:
    """Containers with /dev/dri passed in but no /sys/class/drm."""

    @patch("media_preview_generator.gpu.detect.is_macos", return_value=False)
    @patch("platform.system", return_value="Linux")
    @patch("media_preview_generator.gpu.detect.get_gpu_devices", return_value=[])
    @patch("media_preview_generator.gpu.detect.is_wsl2", return_value=False)
    @patch(
        "media_preview_generator.gpu.ffmpeg_capabilities.get_ffmpeg_hwaccels",
        return_value=["vaapi"],
    )
    @patch(
        "media_preview_generator.gpu.detect.scan_dev_dri_render_devices",
        return_value=["/dev/dri/renderD128"],
    )
    @patch(
        "media_preview_generator.gpu.detect.detect_gpu_type_from_lspci",
        return_value="INTEL",
    )
    @patch(
        "media_preview_generator.gpu.detect._test_hwaccel_functionality",
        return_value=True,
    )
    @patch(
        "media_preview_generator.gpu.detect.get_gpu_name",
        return_value="Intel Arc A770",
    )
    def test_container_no_sysfs_vaapi_detected(
        self,
        _mock_name,
        _mock_test,
        _mock_lspci,
        _mock_scan,
        _mock_hwaccels,
        _mock_wsl2,
        _mock_devices,
        _mock_platform,
        _mock_macos,
    ):
        """Container with /dev/dri passthrough but no sysfs -> VAAPI GPU detected."""
        gpus = detect_all_gpus()
        assert len(gpus) == 1
        vendor, device, info = gpus[0]
        assert vendor == "INTEL"
        assert device == "/dev/dri/renderD128"
        assert info["acceleration"] == "VAAPI"
        assert info["name"] == "Intel Arc A770"

    @patch("media_preview_generator.gpu.detect.is_macos", return_value=False)
    @patch("platform.system", return_value="Linux")
    @patch("media_preview_generator.gpu.detect.get_gpu_devices", return_value=[])
    @patch("media_preview_generator.gpu.detect.is_wsl2", return_value=False)
    @patch(
        "media_preview_generator.gpu.ffmpeg_capabilities.get_ffmpeg_hwaccels",
        return_value=["vaapi"],
    )
    @patch(
        "media_preview_generator.gpu.detect.scan_dev_dri_render_devices",
        return_value=["/dev/dri/renderD128"],
    )
    @patch(
        "media_preview_generator.gpu.detect.detect_gpu_type_from_lspci",
        return_value="UNKNOWN",
    )
    @patch(
        "media_preview_generator.gpu.detect._test_hwaccel_functionality",
        return_value=True,
    )
    def test_container_no_sysfs_unknown_vendor(
        self,
        _mock_test,
        _mock_lspci,
        _mock_scan,
        _mock_hwaccels,
        _mock_wsl2,
        _mock_devices,
        _mock_platform,
        _mock_macos,
    ):
        """Container fallback with unknown vendor -> GPU detected with generic name."""
        gpus = detect_all_gpus()
        assert len(gpus) == 1
        vendor, device, info = gpus[0]
        assert vendor == "UNKNOWN"
        assert device == "/dev/dri/renderD128"
        assert info["acceleration"] == "VAAPI"
        assert info["name"] == "GPU"

    @patch("media_preview_generator.gpu.detect.is_macos", return_value=False)
    @patch("platform.system", return_value="Linux")
    @patch("media_preview_generator.gpu.detect.get_gpu_devices", return_value=[])
    @patch("media_preview_generator.gpu.detect.is_wsl2", return_value=False)
    @patch(
        "media_preview_generator.gpu.ffmpeg_capabilities.get_ffmpeg_hwaccels",
        return_value=["vaapi"],
    )
    @patch(
        "media_preview_generator.gpu.detect.scan_dev_dri_render_devices",
        return_value=["/dev/dri/renderD128"],
    )
    @patch(
        "media_preview_generator.gpu.detect.detect_gpu_type_from_lspci",
        return_value="INTEL",
    )
    @patch(
        "media_preview_generator.gpu.detect._test_hwaccel_functionality",
        return_value=False,
    )
    def test_container_no_sysfs_vaapi_fails(
        self,
        _mock_test,
        _mock_lspci,
        _mock_scan,
        _mock_hwaccels,
        _mock_wsl2,
        _mock_devices,
        _mock_platform,
        _mock_macos,
    ):
        """Container with render device but VAAPI test fails -> failed GPU entry."""
        gpus = detect_all_gpus()
        assert len(gpus) == 1
        _vendor, device, info = gpus[0]
        assert device == "/dev/dri/renderD128"
        assert info["status"] == "failed"
        assert info["acceleration"] == "VAAPI"

    @patch("media_preview_generator.gpu.detect.is_macos", return_value=False)
    @patch("platform.system", return_value="Linux")
    @patch("media_preview_generator.gpu.detect.get_gpu_devices", return_value=[])
    @patch("media_preview_generator.gpu.detect.is_wsl2", return_value=False)
    @patch(
        "media_preview_generator.gpu.ffmpeg_capabilities.get_ffmpeg_hwaccels",
        return_value=["vaapi"],
    )
    @patch(
        "media_preview_generator.gpu.detect.scan_dev_dri_render_devices",
        return_value=["/dev/dri/renderD128", "/dev/dri/renderD129"],
    )
    @patch(
        "media_preview_generator.gpu.detect.detect_gpu_type_from_lspci",
        return_value="INTEL",
    )
    @patch(
        "media_preview_generator.gpu.detect._test_hwaccel_functionality",
        return_value=True,
    )
    @patch(
        "media_preview_generator.gpu.detect.get_gpu_name",
        return_value="Intel Arc A770",
    )
    def test_container_no_sysfs_multiple_render_devices(
        self,
        _mock_name,
        _mock_test,
        _mock_lspci,
        _mock_scan,
        _mock_hwaccels,
        _mock_wsl2,
        _mock_devices,
        _mock_platform,
        _mock_macos,
    ):
        """Container with multiple render devices -> all working ones detected."""
        gpus = detect_all_gpus()
        assert len(gpus) == 2
        assert gpus[0][1] == "/dev/dri/renderD128"
        assert gpus[1][1] == "/dev/dri/renderD129"
        for _, _, info in gpus:
            assert info["acceleration"] == "VAAPI"


class TestEnumerateNvidiaGpusViaSmi:
    """Test per-GPU nvidia-smi enumeration used by the primary NVIDIA path."""

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_multi_gpu_parsed(self, mock_run):
        from media_preview_generator.gpu.enumeration import enumerate_nvidia_gpus_via_smi

        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=(
                "0, NVIDIA GeForce RTX 3090, GPU-11111111-2222-3333-4444-555555555555\n"
                "1, NVIDIA GeForce RTX 3090, GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n"
            ),
        )

        gpus = enumerate_nvidia_gpus_via_smi()

        assert len(gpus) == 2
        assert gpus[0]["index"] == "0"
        assert gpus[0]["name"] == "NVIDIA GeForce RTX 3090"
        assert gpus[0]["uuid"].startswith("GPU-11111111")
        assert gpus[1]["index"] == "1"
        assert gpus[1]["uuid"].startswith("GPU-aaaaaaaa")

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_single_gpu_parsed(self, mock_run):
        from media_preview_generator.gpu.enumeration import enumerate_nvidia_gpus_via_smi

        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="0, NVIDIA GeForce RTX 3080, GPU-abcdef\n",
        )

        gpus = enumerate_nvidia_gpus_via_smi()
        assert len(gpus) == 1
        assert gpus[0]["index"] == "0"
        assert gpus[0]["name"] == "NVIDIA GeForce RTX 3080"

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_uuid_missing_is_tolerated(self, mock_run):
        from media_preview_generator.gpu.enumeration import enumerate_nvidia_gpus_via_smi

        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="0, NVIDIA GeForce RTX 3080\n",
        )

        gpus = enumerate_nvidia_gpus_via_smi()
        assert len(gpus) == 1
        assert gpus[0]["uuid"] == ""

    @pytest.mark.parametrize(
        "run",
        [
            {"return_value": MagicMock(returncode=0, stdout="")},
            {"return_value": MagicMock(returncode=1, stderr="error", stdout="")},
            {"side_effect": FileNotFoundError()},
            {"side_effect": subprocess.TimeoutExpired("nvidia-smi", 5)},
            {"side_effect": RuntimeError("boom")},
        ],
        ids=["empty_output", "nonzero_return_code", "not_installed", "timeout", "unexpected_exception"],
    )
    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_no_gpus_when_smi_gives_nothing_usable(self, mock_run, run):
        from media_preview_generator.gpu.enumeration import enumerate_nvidia_gpus_via_smi

        mock_run.configure_mock(**run)
        assert enumerate_nvidia_gpus_via_smi() == []

    @patch("media_preview_generator.subprocesses.bounded_process.run_bounded")
    def test_delegation_from_detect_nvidia(self, mock_run):
        """detect_nvidia_via_nvidia_smi still returns NVIDIA/UNKNOWN for legacy callers."""
        from media_preview_generator.gpu.enumeration import detect_nvidia_via_nvidia_smi

        mock_run.return_value = MagicMock(returncode=0, stdout="0, RTX 3080, GPU-xyz\n")
        assert detect_nvidia_via_nvidia_smi() == "NVIDIA"

        mock_run.return_value = MagicMock(returncode=0, stdout="")
        assert detect_nvidia_via_nvidia_smi() == "UNKNOWN"


class TestDetectLinuxGpusMultiNvidia:
    """Multi-NVIDIA paths in _detect_linux_gpus (issue #221)."""

    @patch("media_preview_generator.gpu.detect.get_gpu_devices")
    @patch("media_preview_generator.gpu.detect._test_hwaccel_functionality")
    @patch("media_preview_generator.gpu.detect.enumerate_nvidia_gpus_via_smi")
    @patch("media_preview_generator.gpu.detect.is_hwaccel_available")
    @patch("media_preview_generator.gpu.detect.is_wsl2")
    def test_two_nvidia_gpus_both_pass(self, mock_wsl2, mock_avail, mock_enum, mock_hwtest, mock_devices):
        """Two NVIDIA GPUs reported by nvidia-smi → two cuda:N entries."""
        from media_preview_generator.gpu.detect import _detect_linux_gpus

        mock_wsl2.return_value = False
        mock_avail.side_effect = lambda h: h == "cuda"
        mock_enum.return_value = [
            {"index": "0", "name": "NVIDIA GeForce RTX 3090", "uuid": "GPU-A"},
            {"index": "1", "name": "NVIDIA GeForce RTX 3090", "uuid": "GPU-B"},
        ]
        mock_hwtest.return_value = True
        mock_devices.return_value = []

        gpus = _detect_linux_gpus()

        ok_gpus = [g for g in gpus if g[2].get("status") == "ok"]
        assert len(ok_gpus) == 2
        devices = {g[1] for g in ok_gpus}
        assert devices == {"cuda:0", "cuda:1"}
        uuids = {g[2]["uuid"] for g in ok_gpus}
        assert uuids == {"GPU-A", "GPU-B"}
        for g in ok_gpus:
            assert g[0] == "NVIDIA"
            assert g[2]["acceleration"] == "CUDA"
            assert g[2]["driver"] == "nvidia"
        # Each test should have been invoked with a cuda_device_index kwarg
        idx_values = sorted(
            call.kwargs.get("cuda_device_index")
            for call in mock_hwtest.call_args_list
            if call.args and call.args[0] == "cuda"
        )
        assert idx_values == ["0", "1"]

    @patch("media_preview_generator.gpu.detect.get_gpu_devices")
    @patch("media_preview_generator.gpu.detect._test_hwaccel_functionality")
    @patch("media_preview_generator.gpu.detect.enumerate_nvidia_gpus_via_smi")
    @patch("media_preview_generator.gpu.detect.is_hwaccel_available")
    @patch("media_preview_generator.gpu.detect.is_wsl2")
    def test_two_nvidia_gpus_one_fails(self, mock_wsl2, mock_avail, mock_enum, mock_hwtest, mock_devices):
        """One GPU passes, the other fails CUDA test → one ok + one failed entry."""
        from media_preview_generator.gpu.detect import _detect_linux_gpus

        mock_wsl2.return_value = False
        mock_avail.side_effect = lambda h: h == "cuda"
        mock_enum.return_value = [
            {"index": "0", "name": "RTX 3090", "uuid": "A"},
            {"index": "1", "name": "RTX 3090", "uuid": "B"},
        ]

        def hwtest(hw, device_path=None, cuda_device_index=None):
            return hw == "cuda" and cuda_device_index == "0"

        mock_hwtest.side_effect = hwtest
        mock_devices.return_value = []

        gpus = _detect_linux_gpus()

        assert [(vendor, device, info["status"]) for vendor, device, info in gpus] == [
            ("NVIDIA", "cuda:0", "ok"),
            ("NVIDIA", "cuda:1", "failed"),
        ]

    @patch("media_preview_generator.gpu.detect._test_acceleration_method")
    @patch("media_preview_generator.gpu.detect.get_gpu_vendor_from_driver")
    @patch("media_preview_generator.gpu.detect.get_gpu_devices")
    @patch("media_preview_generator.gpu.detect._test_hwaccel_functionality")
    @patch("media_preview_generator.gpu.detect.enumerate_nvidia_gpus_via_smi")
    @patch("media_preview_generator.gpu.detect.is_hwaccel_available")
    @patch("media_preview_generator.gpu.detect.is_wsl2")
    @patch("media_preview_generator.gpu.detect.get_gpu_name")
    def test_nvidia_via_smi_plus_amd_via_drm(
        self,
        mock_name,
        mock_wsl2,
        mock_avail,
        mock_enum,
        mock_hwtest,
        mock_devices,
        mock_vendor,
        mock_accel,
    ):
        """NVIDIA enumerated via nvidia-smi and AMD via DRM — both register, no duplicate."""
        from media_preview_generator.gpu.detect import _detect_linux_gpus

        mock_wsl2.return_value = False
        mock_avail.side_effect = lambda h: h in ("cuda", "vaapi")
        mock_enum.return_value = [{"index": "0", "name": "RTX 3080", "uuid": "N"}]
        mock_hwtest.return_value = True
        mock_accel.return_value = True
        mock_name.return_value = "AMD Radeon"
        mock_devices.return_value = [
            ("card0", "/dev/dri/renderD128", "amdgpu"),
        ]
        mock_vendor.return_value = "AMD"

        gpus = _detect_linux_gpus()

        nvidia = [g for g in gpus if g[0] == "NVIDIA"]
        amd = [g for g in gpus if g[0] == "AMD"]
        assert len(nvidia) == 1
        assert nvidia[0][1] == "cuda:0"
        assert len(amd) == 1
        assert amd[0][1] == "/dev/dri/renderD128"

    @patch("media_preview_generator.gpu.detect._test_acceleration_method")
    @patch("media_preview_generator.gpu.detect.get_gpu_vendor_from_driver")
    @patch("media_preview_generator.gpu.detect.get_gpu_devices")
    @patch("media_preview_generator.gpu.detect._test_hwaccel_functionality")
    @patch("media_preview_generator.gpu.detect.enumerate_nvidia_gpus_via_smi")
    @patch("media_preview_generator.gpu.detect.is_hwaccel_available")
    @patch("media_preview_generator.gpu.detect.is_wsl2")
    def test_drm_nvidia_skipped_when_smi_primary_registered(
        self,
        mock_wsl2,
        mock_avail,
        mock_enum,
        mock_hwtest,
        mock_devices,
        mock_vendor,
        mock_accel,
    ):
        """DRM-enumerated NVIDIA device is skipped when nvidia-smi already claimed it."""
        from media_preview_generator.gpu.detect import _detect_linux_gpus

        mock_wsl2.return_value = False
        mock_avail.side_effect = lambda h: h == "cuda"
        mock_enum.return_value = [{"index": "0", "name": "RTX 3080", "uuid": "N"}]
        mock_hwtest.return_value = True
        # _test_acceleration_method should NOT be called for NVIDIA here —
        # the primary path already registered it.  Return True to make the
        # test explicit: if it were wrongly reached we'd get a duplicate.
        mock_accel.return_value = True
        mock_devices.return_value = [("card0", "/dev/dri/renderD128", "nvidia")]
        mock_vendor.return_value = "NVIDIA"

        gpus = _detect_linux_gpus()

        nvidia = [g for g in gpus if g[0] == "NVIDIA"]
        assert len(nvidia) == 1
        assert nvidia[0][1] == "cuda:0"
