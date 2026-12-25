"""Cross-path consistency for worker row labels.

Three independent paths produce rows for the dashboard's Workers panel
and they used to drift into different label formats — visible to the
user as the panel shape flipping between mid-job and idle states.
This module locks the contract: every path delegates to
``jobs/worker_naming.py``.
"""

from __future__ import annotations

from media_preview_generator.jobs.worker_naming import (
    cpu_worker_label,
    friendly_device_label,
    gpu_worker_label,
)


class TestFriendlyDeviceLabel:
    def test_short_nvidia_name_passes_through(self):
        info = {"name": "NVIDIA TITAN RTX"}
        assert friendly_device_label(info, "cuda:0", "NVIDIA") == "NVIDIA TITAN RTX"

    def test_long_intel_name_collapses_to_bracketed_marketing_string(self):
        info = {"name": "Intel Corporation Raptor Lake-S GT1 [UHD Graphics 770] (rev 04)"}
        # The lspci verbose string used to appear in the Workers panel
        # verbatim — wrapping the row and shoving the status badge
        # around. We pull the user-recognisable bracketed identifier
        # and prepend the vendor.
        assert friendly_device_label(info, "/dev/dri/renderD128", "INTEL") == "Intel UHD Graphics 770"

    def test_amd_radeon_label(self):
        info = {"name": "Advanced Micro Devices, Inc. [AMD/ATI] Navi 31 [Radeon RX 7900 XT] (rev c8)"}
        assert friendly_device_label(info, "/dev/dri/renderD129", "AMD") == "AMD Radeon RX 7900 XT"

    def test_missing_name_falls_back_to_device_path(self):
        assert friendly_device_label({}, "/dev/dri/renderD128", "INTEL") == "/dev/dri/renderD128"

    def test_missing_everything_falls_back_to_GPU(self):
        assert friendly_device_label({}, None, None) == "GPU"

    def test_simple_namespace_input_works(self):
        from types import SimpleNamespace

        info = SimpleNamespace(name="NVIDIA GeForce RTX 4090")
        assert friendly_device_label(info, "cuda:0", "NVIDIA") == "NVIDIA GeForce RTX 4090"


class TestWorkerLabels:
    def test_gpu_worker_label_format(self):
        # Matches the legacy WorkerPool's display_name shape that
        # pre-dates the multi-server refactor — keeps long-time users
        # from seeing the labels visibly shift.
        assert gpu_worker_label(1, "NVIDIA TITAN RTX") == "GPU Worker 1 (NVIDIA TITAN RTX)"
        assert gpu_worker_label(3, "Intel UHD Graphics 770") == "GPU Worker 3 (Intel UHD Graphics 770)"

    def test_cpu_worker_label_format(self):
        assert cpu_worker_label(1) == "CPU Worker 1"
        assert cpu_worker_label(7) == "CPU Worker 7"
