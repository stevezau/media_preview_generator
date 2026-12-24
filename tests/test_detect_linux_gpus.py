"""``_detect_linux_gpus``: which GPUs it lists, under which device, and what the row of a GPU that fails says."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from media_preview_generator.gpu import detect
from media_preview_generator.gpu.enumeration import DRIVER_VENDOR_MAP

NODE = "/dev/dri/renderD128"
RTX_3090 = {"index": "0", "name": "NVIDIA GeForce RTX 3090", "uuid": "GPU-A"}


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
