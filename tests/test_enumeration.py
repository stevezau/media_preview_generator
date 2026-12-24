"""``gpu.enumeration``: render nodes, vendors and names read from the host."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from media_preview_generator.gpu import enumeration


class TestScanDevDri:
    @pytest.fixture
    def dev_dri(self, tmp_path, monkeypatch):
        """``/dev/dri`` moved to a temp folder that doesn't exist yet."""
        folder = tmp_path / "dri"
        monkeypatch.setattr(enumeration, "_DEV_DRI", str(folder))
        return folder

    def test_lists_only_render_nodes_in_order(self, dev_dri):
        dev_dri.mkdir()
        for name in ("renderD129", "card0", "renderD128", "by-path"):
            (dev_dri / name).touch()

        assert enumeration._scan_dev_dri_render_devices() == [
            str(dev_dri / "renderD128"),
            str(dev_dri / "renderD129"),
        ]

    def test_is_empty_without_the_folder(self, dev_dri):
        assert enumeration._scan_dev_dri_render_devices() == []


class TestVendorOfAnUnknownDriver:
    @pytest.mark.parametrize(
        ("wsl2", "smi", "vendor"),
        [(True, "NVIDIA", "NVIDIA"), (True, "UNKNOWN", "UNKNOWN"), (False, "NVIDIA", "UNKNOWN")],
        ids=["wsl2_with_nvidia_smi", "wsl2_without_nvidia_smi", "linux"],
    )
    def test_nvidia_smi_is_believed_only_under_wsl2(self, monkeypatch, wsl2, smi, vendor):
        # WSL2 has no PCI bus for lspci to read; anywhere else an unidentified card beside an NVIDIA one isn't NVIDIA.
        monkeypatch.setattr(enumeration, "_detect_gpu_type_from_lspci", lambda: "UNKNOWN")
        monkeypatch.setattr(enumeration, "_is_wsl2", lambda: wsl2)
        monkeypatch.setattr(enumeration, "_detect_nvidia_via_nvidia_smi", lambda: smi)

        assert enumeration._get_gpu_vendor_from_driver("mystery") == vendor


class TestCudaNumbersCardsAsNvidiaSmiDoes:
    """``cuda:1`` is nvidia-smi's card 1, so FFmpeg's CUDA has to count in the same order."""

    @pytest.mark.parametrize("inherited", [None, "FASTEST_FIRST"], ids=["unset", "set_by_the_container"])
    # What the app and a worker node load while they build their Flask app, before any job.
    @pytest.mark.parametrize("loaded", ["web.routes", "nodes.server.info"])
    def test_in_every_process_the_app_or_a_node_starts(self, loaded, inherited):
        env = {key: value for key, value in os.environ.items() if key != "CUDA_DEVICE_ORDER"}
        if inherited:
            env["CUDA_DEVICE_ORDER"] = inherited
        # FFmpeg is started with the parent's environment, so a child that prints its own stands in for it.
        child = "import os; print(os.environ.get('CUDA_DEVICE_ORDER'))"
        script = (
            f"import subprocess, sys, media_preview_generator.{loaded}\n"
            f"subprocess.run([sys.executable, '-c', {child!r}], check=True)"
        )

        result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)

        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["PCI_BUS_ID"]
