"""Which physical GPU a worker's device is, and which plugin EP device matches it."""

from __future__ import annotations

import glob
import os
import platform
import re
import subprocess
import threading
from collections.abc import Mapping, Sequence

from loguru import logger

from ...gpu.pci import drm_pci_bus_id, normalise_pci_bus_id
from ...ram import ram_total_and_free
from ...subprocesses.bounded_process import run_bounded

# The metadata key onnxruntime-ep-webgpu 0.3.0 puts a device's PCI address under (measured).
PCI_METADATA_KEYS: tuple[str, ...] = ("pci_bus_id",)
# OpenVINO's, as onnxruntime-ep-openvino 1.9.0 writes it: "{domain: 0 bus: 0 device: 0x2 function: 0}", in hexadecimal.
OPENVINO_PCI_METADATA_KEY = "DEVICE_PCI_INFO"
_OPENVINO_PCI_RE = re.compile(r"\{domain: (\w+) bus: (\w+) device: (\w+) function: (\w+)\}")
SYSFS_PCI_DEVICES = "/sys/bus/pci/devices"
INTEL_DEBUG_ENV = "INTEL_DEBUG"
# i915 has had the GuC SLPC sysfs file since Linux 6.5; on older kernels its absence says nothing.
SLPC_SYSFS_KERNEL = (6, 5)
# Where every Intel integrated GPU is; a discrete one is behind a bridge, on another bus.
INTEL_INTEGRATED_PCI = "0000:00:02.0"
# The free memory, in MiB, a GPU needs for one more text detection helper. One takes about 1000, and the videos being
# decoded for credits and previews need the rest.
HELPER_FREE_MIB = 2048
# How many helpers a GPU gets when how much memory it has free can't be told.
MAX_HELPERS_MEMORY_UNKNOWN = 2

# Which physical GPU a Vulkan process runs on is decided by Mesa's device-select implicit layer (mesa-vulkan-drivers, in
# the app image), which the Vulkan loader applies to every ICD including NVIDIA's proprietary one. Measured: DRI_PRIME's
# PCI tag plus MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE moved Dawn between a discrete GPU and llvmpipe (12.2 vs 156.1
# ms per frame); without the force flag, or with the layer off (NODEVICE_SELECT=1), nothing moved.
DRI_PRIME_ENV = "DRI_PRIME"
FORCE_DEFAULT_DEVICE_ENV = "MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE"
DEVICE_SELECT_ENV = "MESA_VK_DEVICE_SELECT"
DISABLE_DEVICE_SELECT_ENV = "NODEVICE_SELECT"


def _kernel_driver(pci_bus_id: str | None, sysfs_pci: str | None = None) -> str | None:
    """The kernel driver a PCI device is on (``i915``, ``xe``); None without one or without an address."""
    if pci_bus_id is None:
        return None
    link = os.path.join(sysfs_pci or SYSFS_PCI_DEVICES, pci_bus_id, "driver")
    return os.path.basename(os.path.realpath(link)) if os.path.exists(link) else None


def i915_guc_submission(
    pci_bus_id: str | None, *, sysfs_pci: str | None = None, kernel: str | None = None
) -> bool | None:
    """Whether the i915 driver sends this GPU's work through its GuC firmware.

    i915 creates a GT's ``slpc_ignore_eff_freq`` file only when GuC SLPC runs, and on Gen12+ SLPC runs exactly when
    GuC submission does (``intel_gt_sysfs_pm.c``, ``intel_guc_slpc.c``). Tiger Lake and Alder Lake-S default to
    execlists, Raptor Lake on a recent kernel to GuC. GPUs before Gen12 never run SLPC, so they read False: they run
    execlists unless ``enable_guc=3`` forced GuC submission on a Gen11.

    Args:
        pci_bus_id: The GPU's normalised PCI address, or None.
        sysfs_pci: The sysfs PCI devices folder (default ``SYSFS_PCI_DEVICES``).
        kernel: The host's kernel release (default ``platform.release()``, the host's own inside a container).

    Returns:
        True or False for an i915 GPU whose sysfs shows it; None for another driver (``xe`` always uses GuC), a kernel
        older than the file, or when sysfs doesn't say.
    """
    if pci_bus_id is None or _kernel_version(kernel or platform.release()) < SLPC_SYSFS_KERNEL:
        return None
    if _kernel_driver(pci_bus_id, sysfs_pci) != "i915":
        return None
    gts = glob.glob(os.path.join(sysfs_pci or SYSFS_PCI_DEVICES, pci_bus_id, "drm", "card*", "gt", "gt0"))
    if not gts:
        return None
    return any(os.path.exists(os.path.join(gt, "slpc_ignore_eff_freq")) for gt in gts)


def _kernel_version(release: str) -> tuple[int, int]:
    """``6.18.54-Unraid`` as (6, 18); (0, 0) when the release doesn't start with a version."""
    match = re.match(r"(\d+)\.(\d+)", release)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


def sync_intel_submissions(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of ``env`` in which Mesa's Intel driver waits for each batch of GPU work before sending the next.

    Issue #403: on i915 without GuC submission the credit models came back wrong on every run on Alder Lake-S, and
    turning GuC on fixed Tiger Lake too; with ``INTEL_DEBUG=sync`` they matched the CPU exactly. Costs about a quarter
    more GPU time per frame on a UHD 770. Older Intel GPUs get it too: they run the same execlists path, and the
    self-test still decides whether the GPU reads credits.
    """
    flags = [flag for flag in env.get(INTEL_DEBUG_ENV, "").split(",") if flag]
    return {**env, INTEL_DEBUG_ENV: ",".join([*flags, "sync"] if "sync" not in flags else flags)}


_nvidia_ids: dict[str, str] | None = None
_nvidia_reads = 0
_nvidia_ids_lock = threading.Lock()


def nvidia_pci_bus_ids() -> dict[str, str]:
    """NVIDIA GPU index → PCI address from nvidia-smi ({} when it can't answer).

    An answer is kept for the process; a failed read isn't, so one nvidia-smi timeout on a busy host doesn't leave every
    GPU helper started later without an address. Callers asking at once share one read, a failed one included: those
    that waited for it get its empty answer rather than each running nvidia-smi again (up to 5 s apiece).
    """
    global _nvidia_ids, _nvidia_reads
    reads_seen = _nvidia_reads
    with _nvidia_ids_lock:
        if _nvidia_ids is not None:
            return dict(_nvidia_ids)
        if _nvidia_reads != reads_seen:
            return {}  # a read finished, and failed, while this caller waited for it
        found = _read_nvidia_pci_bus_ids()
        _nvidia_reads += 1
        if found:
            _nvidia_ids = found
        return dict(found)


def forget_nvidia_pci_bus_ids() -> None:
    """Forget the kept nvidia-smi answer (tests)."""
    global _nvidia_ids
    with _nvidia_ids_lock:
        _nvidia_ids = None


def _read_nvidia_pci_bus_ids() -> dict[str, str]:
    def failed(why: str) -> dict[str, str]:
        logger.info("Couldn't read the NVIDIA GPUs' addresses from nvidia-smi: {}", why)
        return {}

    try:
        proc = run_bounded(
            ["nvidia-smi", "--query-gpu=index,pci.bus_id", "--format=csv,noheader"], timeout=5, text=True
        )
    except FileNotFoundError:
        return failed("it isn't installed")
    except OSError as exc:
        return failed(f"it couldn't be run: {exc}")
    except subprocess.TimeoutExpired:
        return failed("it didn't answer in 5 s")
    if proc.returncode != 0:
        return failed(f"it exited with code {proc.returncode}")
    found: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        pci = normalise_pci_bus_id(parts[1]) if len(parts) == 2 else None
        if pci:
            found[parts[0]] = pci
    return found


def intel_uses_guc(pci_bus_id: str | None) -> bool:
    """Whether this Intel GPU is known to run its work through its GuC firmware (:func:`i915_guc_submission`)."""
    return bool(i915_guc_submission(pci_bus_id)) or _kernel_driver(pci_bus_id) == "xe"


def no_room_reason(gpu: str | None, pci_bus_id: str | None, helpers: int) -> str | None:
    """Why a GPU that has ``helpers`` text detection helpers can't have one more, as a clause; None when it can.

    A helper's memory is an NVIDIA card's own, and RAM on Intel's integrated GPU. How much another GPU has free can't
    be told, so it gets no more than ``MAX_HELPERS_MEMORY_UNKNOWN``, and those only while there is RAM too: it may be an
    integrated one.
    """
    if gpu == "INTEL" and not intel_uses_guc(pci_bus_id):
        # Without GuC they read boxes wrong without an error when submissions overlap (issue #403). Waiting for each
        # batch (:func:`sync_intel_submissions`) keeps one process's apart, not two processes'.
        return "several at once aren't safe with this GPU's driver"
    if gpu == "NVIDIA":
        try:
            free_mib, known = _nvidia_free_memory_mib(pci_bus_id), True
        except subprocess.TimeoutExpired:
            return "nvidia-smi didn't answer"
    else:
        free = ram_total_and_free()[1]
        free_mib, known = None if free is None else free // (1 << 20), pci_bus_id == INTEL_INTEGRATED_PCI
    if free_mib is not None and free_mib < HELPER_FREE_MIB:
        return f"{free_mib} MB of memory is free and another needs {HELPER_FREE_MIB} MB"
    if (free_mib is None or not known) and helpers >= MAX_HELPERS_MEMORY_UNKNOWN:
        return "this app can't tell how much memory it has free for another"
    return None


def _nvidia_free_memory_mib(pci_bus_id: str | None) -> int | None:
    """An NVIDIA card's free memory now, in MiB; None without an address or when nvidia-smi can't tell.

    Raises:
        subprocess.TimeoutExpired: nvidia-smi didn't answer: the driver hangs.
    """
    if pci_bus_id is None:
        return None
    command = ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits", "-i", pci_bus_id]
    try:
        proc = run_bounded(command, timeout=5, text=True)
        return int(proc.stdout.strip()) if proc.returncode == 0 else None
    except (OSError, ValueError) as exc:
        logger.debug("Couldn't read the free memory of the NVIDIA GPU at {}: {}", pci_bus_id, exc)
        return None


def worker_pci_bus_id(gpu: str | None, gpu_device_path: str | None) -> str | None:
    """The PCI address of a worker's GPU.

    Args:
        gpu: The worker's GPU type.
        gpu_device_path: ``cuda:<index>`` or a ``/dev/dri`` render node.

    Returns:
        The address, or None when it can't be told (a CPU worker, an NVIDIA device without an index on a multi-GPU
        host, nvidia-smi or sysfs not answering).
    """
    if gpu == "NVIDIA":
        ids = nvidia_pci_bus_ids()
        index = gpu_device_path.split(":", 1)[1] if gpu_device_path and gpu_device_path.startswith("cuda:") else ""
        if index:
            return ids.get(index)
        return next(iter(ids.values())) if len(ids) == 1 else None
    if gpu_device_path and gpu_device_path.startswith("/dev/dri/"):
        return drm_pci_bus_id(gpu_device_path)
    return None


def ep_device_pci_bus_id(metadata: Mapping[str, str]) -> str | None:
    """The PCI address an EP device's metadata carries, normalised (None when it carries none)."""
    for key in PCI_METADATA_KEYS:
        found = normalise_pci_bus_id(metadata.get(key))
        if found:
            return found
    openvino = _OPENVINO_PCI_RE.fullmatch(metadata.get(OPENVINO_PCI_METADATA_KEY, ""))
    if openvino is None:
        return None
    domain, bus, device, function = (int(part, 16) for part in openvino.groups())
    return normalise_pci_bus_id(f"{domain:04x}:{bus:02x}:{device:02x}.{function:x}")


def choose_ep_device(metadatas: Sequence[Mapping[str, str]], pci_bus_id: str | None) -> int | None:
    """Which of a plugin EP's devices to run on for a worker's GPU.

    The WebGPU EP lists every display PCI device from sysfs, Vulkan-capable or not (a server's BMC VGA too), and
    OpenVINO every GPU with an OpenCL driver, NVIDIA's too. So the worker's PCI address picks the device; several
    devices are normal.

    Args:
        metadatas: Each EP device's metadata, in the EP's order.
        pci_bus_id: The worker GPU's PCI address (``worker_pci_bus_id``), or None when unknown.

    Returns:
        The device's index; None means "use the CPU": no device, no device with the worker's address, or an unknown
        address on a host with several devices.
    """
    if not metadatas:
        return None
    if pci_bus_id is not None:
        matches = [i for i, metadata in enumerate(metadatas) if ep_device_pci_bus_id(metadata) == pci_bus_id]
        if len(matches) == 1:
            return matches[0]
        if matches or any(ep_device_pci_bus_id(metadata) is not None for metadata in metadatas):
            return None
    return 0 if len(metadatas) == 1 else None


def dri_prime_tag(pci_bus_id: str | None) -> str | None:
    """The device-select layer's tag for a PCI address: ``0000:02:00.0`` becomes ``pci-0000_02_00_0``.

    A PCI address is the only selector that tells two identical GPUs apart; the layer's other form,
    ``MESA_VK_DEVICE_SELECT=<vendor>:<device>``, cannot (and its ``pci:`` spelling is not parsed by Mesa 25.2).

    Args:
        pci_bus_id: A normalised address from :func:`worker_pci_bus_id`, or None.

    Returns:
        The tag, or None when there is no address to pin to.
    """
    found = normalise_pci_bus_id(pci_bus_id)
    if found is None:
        return None
    domain, bus, rest = found.split(":")
    device, function = rest.split(".")
    return f"pci-{domain}_{bus}_{device}_{function}"


def pin_env_to_gpu(env: Mapping[str, str], pci_bus_id: str | None) -> dict[str, str]:
    """A copy of ``env`` whose Vulkan adapter is pinned to the GPU at ``pci_bus_id``.

    Passing a WebGPU EP device object does not choose the GPU: Dawn takes whichever adapter the
    process's Vulkan environment leaves it. Only an environment set before the process starts moves the work, so a
    helper per GPU needs its own.

    Two inherited variables would undo the pin and are dropped: ``MESA_VK_DEVICE_SELECT`` outranks the tag, and
    ``NODEVICE_SELECT`` turns the layer off altogether.

    Args:
        env: The environment the helper would otherwise inherit.
        pci_bus_id: The worker GPU's PCI address, or None when it can't be told.

    Returns:
        The helper's environment. With no address it is only scrubbed: an inherited pin for another GPU is worse
        than no pin at all.
    """
    pinned = dict(env)
    for name in (DEVICE_SELECT_ENV, DISABLE_DEVICE_SELECT_ENV):
        pinned.pop(name, None)
    tag = dri_prime_tag(pci_bus_id)
    if tag is None:
        pinned.pop(DRI_PRIME_ENV, None)
        pinned.pop(FORCE_DEFAULT_DEVICE_ENV, None)
        return pinned
    pinned[DRI_PRIME_ENV] = tag
    # Without this the layer only sorts the device list and Dawn still picks its own favourite.
    pinned[FORCE_DEFAULT_DEVICE_ENV] = "1"
    return pinned
