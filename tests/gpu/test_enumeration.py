"""``gpu.enumeration``: render nodes, vendors and names read from the host."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from media_preview_generator.gpu import enumeration
from media_preview_generator.subprocesses import bounded_process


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

        assert enumeration.scan_dev_dri_render_devices() == [
            str(dev_dri / "renderD128"),
            str(dev_dri / "renderD129"),
        ]

    def test_lists_a_node_the_app_may_not_open(self, dev_dri, monkeypatch):
        dev_dri.mkdir()
        (dev_dri / "renderD128").touch()
        monkeypatch.setattr(enumeration.os, "access", lambda *_: False)

        assert enumeration.scan_dev_dri_render_devices() == [str(dev_dri / "renderD128")]

    def test_is_empty_without_the_folder(self, dev_dri):
        assert enumeration.scan_dev_dri_render_devices() == []


class TestVendorOfAnUnknownDriver:
    @pytest.mark.parametrize(
        ("wsl2", "smi", "vendor"),
        [(True, "NVIDIA", "NVIDIA"), (True, "UNKNOWN", "UNKNOWN"), (False, "NVIDIA", "UNKNOWN")],
        ids=["wsl2_with_nvidia_smi", "wsl2_without_nvidia_smi", "linux"],
    )
    def test_nvidia_smi_is_believed_only_under_wsl2(self, monkeypatch, wsl2, smi, vendor):
        # WSL2 has no PCI bus for lspci to read; anywhere else an unidentified card beside an NVIDIA one isn't NVIDIA.
        monkeypatch.setattr(enumeration, "detect_gpu_type_from_lspci", lambda: "UNKNOWN")
        monkeypatch.setattr(enumeration, "is_wsl2", lambda: wsl2)
        monkeypatch.setattr(enumeration, "detect_nvidia_via_nvidia_smi", lambda: smi)

        assert enumeration.get_gpu_vendor_from_driver("mystery") == vendor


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


class TestNvidiaSmiThatFails:
    @pytest.fixture
    def control_node(self, tmp_path, monkeypatch):
        node = tmp_path / "nvidiactl"
        node.touch()
        monkeypatch.setattr(enumeration, "NVIDIA_CONTROL_NODE", str(node))
        return node

    @staticmethod
    def _warnings(caplog):
        return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]

    @pytest.mark.parametrize(
        ("run", "said"),
        [
            (
                subprocess.CompletedProcess([], 18, "Failed to initialize NVML: Driver/library version mismatch\n", ""),
                "exit code 18: Failed to initialize NVML: Driver/library version mismatch",
            ),
            (subprocess.TimeoutExpired("nvidia-smi", 5), "didn't answer within 5 seconds"),
            (PermissionError("denied"), "couldn't start: denied"),
        ],
        ids=["exit_code", "timeout", "cannot_start"],
    )
    def test_says_why_in_a_warning(self, monkeypatch, control_node, loguru_caplog, run, said):
        def smi(*_, **__):
            if isinstance(run, Exception):
                raise run
            return run

        monkeypatch.setattr(bounded_process, "run_bounded", smi)

        assert enumeration.enumerate_nvidia_gpus_via_smi() == []
        (warning,) = self._warnings(loguru_caplog)
        assert said in warning

    def test_is_quiet_on_a_host_without_the_nvidia_driver(self, monkeypatch, control_node, loguru_caplog):
        control_node.unlink()
        monkeypatch.setattr(
            bounded_process, "run_bounded", lambda *a, **k: subprocess.CompletedProcess([], 9, "no devices", "")
        )

        assert enumeration.enumerate_nvidia_gpus_via_smi() == []
        assert self._warnings(loguru_caplog) == []


def test_a_card_that_cannot_be_read_does_not_hide_the_others(monkeypatch, loguru_caplog):
    def one_card(drm_dir, entry, entries):
        if entry == "card0":
            raise PermissionError("denied")
        return entry, "/dev/dri/renderD129", "i915"

    monkeypatch.setattr(enumeration.platform, "system", lambda: "Linux")
    monkeypatch.setattr(enumeration.os.path, "exists", lambda _: True)
    monkeypatch.setattr(enumeration.os, "listdir", lambda _: ["card0", "card1"])
    monkeypatch.setattr(enumeration, "_drm_card", one_card)

    assert enumeration.get_gpu_devices() == [("card1", "/dev/dri/renderD129", "i915")]
    assert any(r.levelname == "WARNING" and "card0" in r.getMessage() for r in loguru_caplog.records)
