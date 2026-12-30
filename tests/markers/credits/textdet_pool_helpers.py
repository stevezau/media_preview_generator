"""Fake helper pools, clocks and stand-in models shared by the text detection helper tests."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from media_preview_generator.gpu.vulkan_probe import VulkanProbeResult
from media_preview_generator.markers.credits import textdet_helper as th
from tests.markers.fakes import SettableClock

FAKE = Path(__file__).with_name("fake_textdet_helper.py")


HARDWARE = VulkanProbeResult(device="NVIDIA GPU (NVIDIA)", is_software=False)


SOFTWARE = VulkanProbeResult(device="llvmpipe (LLVM 19.1.1, 256 bits)", is_software=True)


UNANSWERED = VulkanProbeResult(device=None, is_software=False, failure="didn't answer within 30 seconds")


PLANES = np.stack([np.zeros((180, 320), np.uint8), np.full((180, 320), 255, np.uint8)])


# What the fake helper answers for PLANES: no box on the dark plane, its nine on the bright one, positions included.
ANSWER = [(), tuple((n, 2 * n, n + 10, 2 * n + 12) for n in range(9))]


NVIDIA_ICD = "/etc/vulkan/icd.d/nvidia_icd.json"


# One address per worker device, so a test can tell two helpers' GPU pins apart.
WORKER_PCI = {"cuda:0": "0000:02:00.0", "cuda:1": "0000:65:00.0", "/dev/dri/renderD128": "0000:00:02.0"}


PIN_ENV = ("DRI_PRIME", "MESA_VK_DEVICE_SELECT", "MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE", "NODEVICE_SELECT")


class Env:
    """A pool whose helpers are the fake, with a mode per backend that tests can change between calls."""

    def __init__(self, monkeypatch, *, modes=None, vulkan=HARDWARE, idle_exit_s=600.0, cpu_workers=1, openvino=False,
                 **timeouts):  # fmt: skip
        self.modes = {"cpu": "ok", "webgpu": "ok", "openvino": "ok", **(modes or {})}
        self.cpu_workers = cpu_workers  # the saved CPU worker count; a test may change it between calls
        self.specs: list[th.HelperSpec] = []
        self.procs: list[subprocess.Popen] = []
        self.started: list[dict] = []  # the kwargs each helper's popen really got
        self.proc_backends: dict[subprocess.Popen, str] = {}
        monkeypatch.setattr(
            th,
            "worker_pci_bus_id",
            lambda gpu, path: WORKER_PCI.get(path) if gpu in ("NVIDIA", "INTEL", "AMD") else None,
        )
        # Not the test machine's own sysfs: a test about Intel GPUs without GuC sets this itself.
        monkeypatch.setattr(th, "i915_guc_submission", lambda pci: None)
        # An Intel GPU OpenVINO can use, when a test asks for one.
        monkeypatch.setattr(th, "intel_uses_guc", lambda pci: openvino)
        installed = th._package_version
        monkeypatch.setattr(
            th, "_package_version", lambda name: "1.9.0" if name == th.OPENVINO_PACKAGE else installed(name)
        )
        # Nor its free memory: a test about a full GPU sets this itself.
        monkeypatch.setattr(th, "no_room_reason", lambda gpu, pci, helpers: None)
        for name in ("VK_DRIVER_FILES", "INTEL_DEBUG", *PIN_ENV):
            monkeypatch.delenv(name, raising=False)

        def command(spec):
            self.specs.append(spec)
            mode = self.modes[spec.backend]
            if isinstance(mode, list):  # one mode per start, the last one repeating
                mode = mode.pop(0) if len(mode) > 1 else mode[0]
            cmd = [sys.executable, str(FAKE), "--backend", spec.backend, "--mode", mode,
                   "--idle-exit-s", str(idle_exit_s)]  # fmt: skip
            return cmd + ([] if spec.selftest else ["--no-selftest"])

        def popen(argv, **kwargs):
            self.started.append(kwargs)
            proc = subprocess.Popen(argv, **kwargs)
            self.procs.append(proc)
            self.proc_backends[proc] = argv[argv.index("--backend") + 1]
            return proc

        self.pool = th.TextDetectorPool(
            command=command,
            popen=popen,
            vulkan_info=lambda: vulkan,
            vulkan_env=lambda: {"VK_DRIVER_FILES": NVIDIA_ICD},
            start_timeout_s=timeouts.get("start_timeout_s", 20.0),
            request_timeout_s=timeouts.get("request_timeout_s", 20.0),
            cpu_limit=lambda: self.cpu_workers,
        )

    def backends(self):
        return [(s.key, s.backend, s.selftest) for s in self.specs]

    def gpu_starts(self):
        return [s for s in self.specs if s.backend in th.GPU_BACKENDS]

    def cpu_starts(self):
        return [s for s in self.specs if s.backend == "cpu"]

    def cpu_procs(self):
        return [proc for proc in self.procs if self.proc_backends[proc] == "cpu"]


@pytest.fixture
def envs(monkeypatch):
    made: list[Env] = []

    def make(**kwargs):
        made.append(Env(monkeypatch, **kwargs))
        return made[-1]

    yield make
    for env in made:
        env.pool.close_all()


class Clock(SettableClock):
    """The pool's monotonic clock, moved on only by a test (a GPU's back-off) instead of waiting it out. It stands
    still otherwise: real time passing while a loaded box starts a helper must not eat into a back-off a test is
    checking the edge of."""

    def __init__(self, monkeypatch):
        super().__init__(time.monotonic())
        monkeypatch.setattr(th, "_monotonic", self)


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


class Concurrent:
    """``call()`` ``each`` times on each of ``threads`` threads started together, or each of a list of calls on a
    thread of its own; their answers and errors."""

    def __init__(self, call, *, threads: int = 1, each: int = 1):
        calls = call if isinstance(call, list) else [call] * threads
        self.results: list = []
        self.errors: list[BaseException] = []
        start = threading.Barrier(len(calls))

        def work(call):
            start.wait(20)
            for _ in range(each):
                try:
                    self.results.append(call())
                except BaseException as exc:  # collected for the assertion
                    self.errors.append(exc)

        self.threads = [threading.Thread(target=work, args=(one,)) for one in calls]
        for thread in self.threads:
            thread.start()

    def join(self) -> tuple[list, list[BaseException]]:
        for thread in self.threads:
            thread.join(60)
        assert not any(thread.is_alive() for thread in self.threads)
        return self.results, self.errors


def run_concurrently(call, *, threads: int, each: int = 1) -> tuple[list, list[BaseException]]:
    return Concurrent(call, threads=threads, each=each).join()


@pytest.fixture
def release(monkeypatch, tmp_path):
    """Lets the fake's ``held`` requests answer: until it is called, each one waits."""
    return Release(monkeypatch, tmp_path / "release")


class Release:
    def __init__(self, monkeypatch, path: Path):
        self._path = path
        monkeypatch.setenv("FAKE_RELEASE_FILE", str(path))

    def __call__(self) -> None:
        self._path.touch()

    def hold_again(self) -> None:
        self._path.unlink()


def _bug_report_details(caplog) -> list[dict]:
    prefix = "Credit text details for a bug report: "
    return [
        json.loads(r.getMessage()[len(prefix) :])
        for r in caplog.records
        if r.levelname == "INFO" and r.getMessage().startswith(prefix)
    ]
