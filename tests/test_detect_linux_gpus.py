"""``_detect_linux_gpus``: which GPUs it lists, under which device, and what the row of a GPU that fails says."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from media_preview_generator.gpu import detect, enumeration
from media_preview_generator.gpu.enumeration import DRIVER_VENDOR_MAP

NODE = "/dev/dri/renderD128"
REAL_DECODE_TEST = detect._test_hwaccel_functionality
# Taken at import: the suite stubs detection for every test.
REAL_DETECT_ALL = detect.detect_all_gpus
RTX_3090 = {"index": "0", "name": "NVIDIA GeForce RTX 3090", "uuid": "GPU-A"}
RTX_3060 = {"index": "1", "name": "NVIDIA GeForce RTX 3060", "uuid": "GPU-B"}


def test_every_vendor_a_driver_maps_to_has_an_acceleration_method():
    assert set(DRIVER_VENDOR_MAP.values()) <= set(detect.GPU_ACCELERATION_MAP)


@pytest.fixture
def host(monkeypatch):
    """A Linux host in plain values: every part of it detection reads. FFmpeg's decode test passes for ``works``."""
    state = SimpleNamespace(
        cards=[],
        smi=[],
        smi_confirms_later=False,
        hwaccels={"cuda", "vaapi"},
        wsl2=False,
        works=set(),
        tested=[],
    )

    def decode_test(hwaccel, device_path=None, cuda_device_index=None):
        device = f"cuda:{cuda_device_index}" if cuda_device_index else device_path or hwaccel
        state.tested.append(device)
        return device in state.works

    monkeypatch.setattr(detect, "_get_gpu_devices", lambda: state.cards)
    monkeypatch.setattr(detect, "_scan_dev_dri_render_devices", lambda: [])
    monkeypatch.setattr(detect, "_enumerate_nvidia_gpus_via_smi", lambda: state.smi)
    monkeypatch.setattr(
        detect,
        "_detect_nvidia_via_nvidia_smi",
        lambda: "NVIDIA" if state.smi or state.smi_confirms_later else "UNKNOWN",
    )
    monkeypatch.setattr(detect, "_is_hwaccel_available", lambda hwaccel: hwaccel in state.hwaccels)
    monkeypatch.setattr(detect, "_is_wsl2", lambda: state.wsl2)
    monkeypatch.setattr(detect, "_test_hwaccel_functionality", decode_test)
    monkeypatch.setattr(detect, "_get_gpu_vendor_from_driver", lambda driver: DRIVER_VENDOR_MAP.get(driver, "UNKNOWN"))
    monkeypatch.setattr(detect, "get_gpu_name", lambda vendor, device: f"{vendor} on {device}")
    monkeypatch.setattr(detect, "nvidia_gpu_without_driver", lambda: False)
    return state


def _rows(gpus):
    return [(gpu_type, device, info["status"]) for gpu_type, device, info in gpus]


class TestACardWithAnUnknownDriver:
    """A card whose driver and lspci line name no vendor: only CUDA working makes it a GPU, and then an NVIDIA one."""

    @pytest.mark.parametrize("wsl2", [False, True], ids=["linux", "wsl2"])
    @pytest.mark.parametrize("smi_confirms", [False, True], ids=["no_smi", "smi_confirms"])
    def test_is_skipped_untested_without_cuda_in_ffmpeg(self, host, wsl2, smi_confirms):
        host.cards = [("card0", NODE, "mystery")]
        host.hwaccels = {"vaapi"}
        host.wsl2, host.smi_confirms_later = wsl2, smi_confirms
        host.works = {"cuda", NODE}

        assert detect._detect_linux_gpus() == []
        assert host.tested == []

    @pytest.mark.parametrize(
        ("smi_confirms", "wsl2", "works", "expected"),
        [
            pytest.param(True, False, True, [("NVIDIA", "cuda", "ok")], id="smi-works"),
            pytest.param(True, False, False, [("NVIDIA", "cuda", "failed")], id="smi-fails"),
            pytest.param(True, True, True, [("NVIDIA", "cuda", "ok")], id="smi-wsl2-works"),
            pytest.param(True, True, False, [("NVIDIA", "cuda", "failed")], id="smi-wsl2-fails"),
            # WSL2 may hide nvidia-smi, so CUDA itself is tried.
            pytest.param(False, True, True, [("NVIDIA", "cuda", "ok")], id="no_smi-wsl2-works"),
            pytest.param(False, True, False, [], id="no_smi-wsl2-fails"),
            pytest.param(False, False, True, [], id="no_smi-works"),
            pytest.param(False, False, False, [], id="no_smi-fails"),
        ],
    )
    def test_is_nvidia_only_when_smi_or_a_wsl2_cuda_test_says_so(self, host, smi_confirms, wsl2, works, expected):
        # nvidia-smi gave no list at first, for example a timeout on a cold start, so no card is registered by index.
        host.cards = [("card0", NODE, "mystery")]
        host.smi_confirms_later, host.wsl2 = smi_confirms, wsl2
        host.works = {"cuda"} if works else set()

        gpus = detect._detect_linux_gpus()

        assert _rows(gpus) == expected
        if not smi_confirms and not wsl2:
            assert host.tested == []

    def test_beside_a_listed_nvidia_card_adds_no_second_row(self, host):
        host.cards = [("card0", NODE, "mystery")]
        host.smi = [RTX_3090]
        host.works = {"cuda", "cuda:0"}

        assert _rows(detect._detect_linux_gpus()) == [("NVIDIA", "cuda:0", "ok")]
        assert host.tested == ["cuda:0"]


class TestAFailedCard:
    @pytest.mark.parametrize(("driver", "vendor"), [("i915", "INTEL"), ("amdgpu", "AMD")])
    def test_has_a_row_that_says_what_failed_and_what_to_do(self, host, driver, vendor, monkeypatch):
        monkeypatch.setattr(detect, "_check_device_access", lambda path: (True, "accessible"))
        host.cards = [("card0", NODE, driver)]

        ((gpu_type, device, info),) = detect._detect_linux_gpus()

        assert (gpu_type, device) == (vendor, NODE)
        detail = info.pop("error_detail")
        assert info == {
            "name": f"{vendor} on {NODE}",
            "acceleration": "VAAPI",
            "device_path": NODE,
            "render_device": NODE,
            "card": "card0",
            "driver": driver,
            "status": "failed",
            "error": f"VAAPI test failed on {NODE} (device accessible)",
        }
        assert f"vainfo --display drm --device {NODE}" in detail

    def test_does_not_hide_the_card_beside_it(self, host):
        host.cards = [("card0", NODE, "i915"), ("card1", "/dev/dri/renderD129", "amdgpu")]
        host.works = {"/dev/dri/renderD129"}

        assert _rows(detect._detect_linux_gpus()) == [
            ("INTEL", NODE, "failed"),
            ("AMD", "/dev/dri/renderD129", "ok"),
        ]


class TestAFailedNvidiaCard:
    @pytest.mark.parametrize("works", [set(), {"cuda:0"}], ids=["all_fail", "one_fails"])
    @pytest.mark.parametrize(
        "cards",
        [[], [("card0", NODE, "nvidia"), ("card1", "/dev/dri/renderD129", "nvidia")]],
        ids=["no_drm", "drm"],
    )
    def test_keeps_the_index_nvidia_smi_gave_it(self, host, cards, works):
        # The DRM cards are the same two, so they add nothing, whether or not a card works.
        host.smi, host.cards, host.works = [RTX_3090, RTX_3060], cards, works

        gpus = detect._detect_linux_gpus()

        assert _rows(gpus) == [
            ("NVIDIA", "cuda:0", "ok" if works else "failed"),
            ("NVIDIA", "cuda:1", "failed"),
        ]
        assert host.tested == ["cuda:0", "cuda:1"]
        detail = gpus[1][2].pop("error_detail")
        assert detect.NVIDIA_DRIVER_MISSING_FIX in detail
        assert gpus[1][2] == {
            "name": "NVIDIA GeForce RTX 3060",
            "acceleration": "CUDA",
            "device_path": "cuda:1",
            "render_device": None,
            "card": "nvidia-1",
            "driver": "nvidia",
            "uuid": "GPU-B",
            "status": "failed",
            "error": "CUDA acceleration test failed",
        }

    def test_leaves_an_intel_card_beside_it_working(self, host):
        host.smi, host.cards, host.works = [RTX_3090], [("card0", NODE, "i915")], {NODE}

        assert _rows(detect._detect_linux_gpus()) == [("NVIDIA", "cuda:0", "failed"), ("INTEL", NODE, "ok")]

    def test_says_why_in_the_log(self, host, loguru_caplog):
        host.smi = [RTX_3090]

        ((_, _, info),) = detect._detect_linux_gpus()

        (warning,) = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
        assert warning.startswith("NVIDIA GPU 0 (NVIDIA GeForce RTX 3090): CUDA acceleration test failed.")
        assert info["error_detail"] in warning


def test_a_render_node_the_app_may_not_open_is_listed_as_failed(host, tmp_path, monkeypatch):
    (tmp_path / "renderD128").touch()
    node = str(tmp_path / "renderD128")
    monkeypatch.setattr(enumeration, "_DEV_DRI", str(tmp_path))
    monkeypatch.setattr(detect, "_scan_dev_dri_render_devices", enumeration._scan_dev_dri_render_devices)
    monkeypatch.setattr(detect, "_test_hwaccel_functionality", REAL_DECODE_TEST)
    monkeypatch.setattr(detect, "_detect_gpu_type_from_lspci", lambda: "INTEL")
    monkeypatch.setattr(detect.os, "access", lambda *_: False)

    ((vendor, device, info),) = detect._detect_linux_gpus()

    assert (vendor, device, info["status"]) == ("INTEL", node, "failed")
    assert info["error"] == f"VAAPI device {node} permission denied"


def test_the_completion_line_counts_only_working_gpus(monkeypatch, loguru_caplog):
    gpus = [("APPLE", "videotoolbox", {}), ("INTEL", NODE, {"status": "failed"}), ("AMD", NODE, {"status": "ok"})]
    monkeypatch.setattr(detect.platform, "system", lambda: "Linux")
    monkeypatch.setattr(detect, "_log_system_info", lambda: None)
    monkeypatch.setattr(detect, "_detect_linux_gpus", lambda: gpus)
    loguru_caplog.set_level("DEBUG")

    assert REAL_DETECT_ALL() == gpus

    assert any("Found 2 working GPU(s)" in r.getMessage() for r in loguru_caplog.records)
