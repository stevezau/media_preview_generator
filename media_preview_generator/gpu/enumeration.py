"""Platform-specific GPU enumeration helpers.

The information-gathering layer for GPU detection: probes sysfs / DRM /
lspci / nvidia-smi / system_profiler to answer questions like "which
render nodes exist?", "what vendor owns this driver?", "what does
lspci call this PCI device?". The orchestration layer
(:func:`..gpu_detection.detect_all_gpus` and its per-OS detectors)
composes these helpers into the public GPU list.
"""

from __future__ import annotations

import os
import platform
import re
import subprocess

from loguru import logger

from ..utils import gpu_settings_hint
from .pci import drm_pci_bus_id
from .vaapi_probe import _format_driver_label

_DEV_DRI = "/dev/dri"
# Present wherever the NVIDIA kernel driver's devices reach the container.
_NVIDIA_CONTROL_NODE = "/dev/nvidiactl"

# Driver name → GPU vendor mapping.  Linux kernel drivers appear in
# ``/sys/class/drm/<node>/device/driver`` (symlink target); we map them
# to the vendor buckets that the rest of the codebase uses
# ("NVIDIA", "AMD", "INTEL", "ARM", "VIDEOCORE").
DRIVER_VENDOR_MAP = {
    "nvidia": "NVIDIA",
    "nouveau": "NVIDIA",
    "amdgpu": "AMD",
    "radeon": "AMD",
    "i915": "INTEL",
    "xe": "INTEL",  # New Intel graphics driver
    "panfrost": "ARM",
    "vc4": "VIDEOCORE",
}


def _is_wsl2() -> bool:
    """Detect if running on Windows Subsystem for Linux 2 (WSL2).

    WSL2 has limited hardware access due to virtualization, which can affect
    GPU detection via lspci. This function helps identify WSL2 environments
    for special handling.

    Returns:
        bool: True if running on WSL2, False otherwise

    """
    if platform.system() != "Linux":
        return False

    try:
        # Check /proc/version for WSL2 indicators
        # WSL2 typically contains "microsoft" and "WSL" in /proc/version
        version_file = "/proc/version"
        if os.path.exists(version_file):
            with open(version_file, encoding="utf-8", errors="replace") as f:
                version_text = f.read().lower()
                if "microsoft" in version_text and "wsl" in version_text:
                    logger.debug("Detected WSL2 environment")
                    return True
    except Exception as e:
        logger.debug("Error checking for WSL2: {}", e)

    return False


def _get_apple_gpu_name() -> str:
    """Get Apple GPU name from system_profiler.

    Returns:
        str: GPU name or fallback description

    """
    try:
        result = subprocess.run(
            ["system_profiler", "SPDisplaysDataType"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            # Parse output for GPU name
            # Look for "Chipset Model:" line
            for line in result.stdout.split("\n"):
                if "Chipset Model:" in line:
                    gpu_name = line.split(":", 1)[1].strip()
                    logger.debug("Detected Apple GPU: {}", gpu_name)
                    return gpu_name
    except Exception as e:
        logger.debug("Error getting Apple GPU name: {}", e)

    # Fallback - check for Apple Silicon using platform
    machine = platform.machine()
    if machine == "arm64":
        return "Apple Silicon GPU"

    return "Apple GPU"


def _get_gpu_devices() -> list[tuple[str, str, str]]:
    """Get all GPU devices with their render devices and driver information.

    Returns:
        List[Tuple[str, str, str]]: List of (card_name, render_device, driver) tuples

    """
    devices: list[tuple[str, str, str]] = []
    drm_dir = "/sys/class/drm"

    # Skip Linux DRM scan entirely on non-Linux platforms to avoid misleading logs
    if platform.system() != "Linux":
        return devices

    if not os.path.exists(drm_dir):
        logger.debug("DRM directory {} does not exist", drm_dir)
        return devices

    try:
        entries = os.listdir(drm_dir)
    except OSError as e:
        logger.warning("Couldn't list the GPUs in {}: {}", drm_dir, e)
        return devices
    logger.debug("Scanning DRM devices: {}", entries)

    for entry in entries:
        if not entry.startswith("card") or "-" in entry:
            continue  # Skip card1-HDMI-A-1, card0-DP-2, etc.

        # Validate card number format
        try:
            int(entry[4:])  # card0 -> 0, card1 -> 1
        except ValueError:
            continue

        try:
            found = _drm_card(drm_dir, entry, entries)
        except Exception as e:
            logger.warning("Skipping GPU {}: couldn't read its details in {} ({})", entry, drm_dir, e)
            continue
        if found:
            devices.append(found)

    return devices


def _drm_card(drm_dir: str, entry: str, entries: list[str]) -> tuple[str, str, str] | None:
    """``(card_name, render_device, driver)`` of one DRM card, or None when it has no render node in the container."""
    # Get render device for this card by checking device symlinks
    # Cannot assume renderD128 -> card0, must check actual device paths
    card_device_path = os.path.realpath(os.path.join(drm_dir, entry, "device"))
    render_device = None

    for render_entry in entries:
        if not render_entry.startswith("renderD"):
            continue
        try:
            render_device_path = os.path.realpath(os.path.join(drm_dir, render_entry, "device"))
            if card_device_path == render_device_path:
                render_device = f"/dev/dri/{render_entry}"
                break
        except OSError:
            continue

    if not render_device:
        logger.debug("No render device found for {}", entry)
        return None

    # Skip GPUs visible in sysfs but not mounted into the container
    if not os.path.exists(render_device):
        logger.debug("Skipping {}: {} not present in /dev/dri", entry, render_device)
        return None

    # Get driver information
    driver_path = os.path.join(drm_dir, entry, "device", "driver")
    driver = "unknown"
    if os.path.islink(driver_path):
        driver = os.path.basename(os.readlink(driver_path))

    logger.debug("Found GPU: {} -> {} ({})", entry, render_device, _format_driver_label(render_device, driver))
    return entry, render_device, driver


def _scan_dev_dri_render_devices() -> list[str]:
    """Scan /dev/dri directly for render device nodes.

    Fallback for container environments (e.g. TrueNAS Scale, Kubernetes) where
    /sys/class/drm is unavailable but GPU devices are mounted via --device.

    Returns:
        List[str]: Sorted list of render device paths (e.g. ['/dev/dri/renderD128']), including ones the app may not
        open: their decode test fails and says why.

    """
    if not os.path.isdir(_DEV_DRI):
        return []
    try:
        return sorted(os.path.join(_DEV_DRI, entry) for entry in os.listdir(_DEV_DRI) if entry.startswith("renderD"))
    except OSError as e:
        logger.debug("Error scanning {}: {}", _DEV_DRI, e)
        return []


# nvidia-smi numbers cards by PCI bus, CUDA by speed unless told otherwise. ``cuda:<index>`` holds nvidia-smi's index,
# so CUDA must count the same way in every process the app starts (they inherit this environment), whatever the
# container was started with: on a host with unlike cards the index would otherwise reach the wrong one.
os.environ["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"


def _warn_nvidia_smi_failed(reason: str) -> None:
    """Say why no NVIDIA GPU is listed, on a container that has the NVIDIA driver's control node."""
    if not os.path.exists(_NVIDIA_CONTROL_NODE):
        logger.debug("nvidia-smi {}", reason)
        return
    logger.warning(
        "nvidia-smi {}. No NVIDIA GPU is listed, so the CPU is used instead. "
        "If the host's NVIDIA driver was updated, restart the container (or the host).",
        reason,
    )


def _enumerate_nvidia_gpus_via_smi() -> list[dict[str, str]]:
    """Enumerate NVIDIA GPUs via nvidia-smi with per-GPU metadata.

    Runs ``nvidia-smi --query-gpu=index,name,uuid --format=csv,noheader``
    and parses the CSV output.  This is the primary NVIDIA enumeration
    source for all environments (bare metal, nvidia-container-runtime,
    WSL2) because NVIDIA CUDA operates through /dev/nvidia* and does not
    require /dev/dri render nodes.

    Returns:
        list[dict[str, str]]: One entry per GPU with keys ``index``,
        ``name``, ``uuid``.  Returns an empty list when nvidia-smi is
        unavailable, times out, or reports no GPUs.

    """
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,name,uuid", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except FileNotFoundError:
        logger.debug("nvidia-smi command not found (NVIDIA driver may not be installed)")
        return []
    except subprocess.TimeoutExpired:
        _warn_nvidia_smi_failed("didn't answer within 5 seconds")
        return []
    except Exception as e:
        _warn_nvidia_smi_failed(f"couldn't start: {e}")
        return []

    if result.returncode != 0:
        # nvidia-smi prints its own reason ("Failed to initialize NVML: ...") on stdout.
        said = " ".join(part.strip() for part in (result.stdout, result.stderr) if part and part.strip())
        _warn_nvidia_smi_failed(f"failed with exit code {result.returncode}" + (f": {said}" if said else ""))
        return []

    stdout = (result.stdout or "").strip()
    if not stdout:
        logger.debug("nvidia-smi returned no GPU information")
        return []

    gpus: list[dict[str, str]] = []
    for line in stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2 or not parts[0]:
            continue
        gpus.append(
            {
                "index": parts[0],
                "name": parts[1],
                "uuid": parts[2] if len(parts) >= 3 else "",
            }
        )

    if gpus:
        logger.debug("nvidia-smi detected {} NVIDIA GPU(s): {}", len(gpus), [g["name"] for g in gpus])
    return gpus


def _detect_nvidia_via_nvidia_smi() -> str:
    """Detect NVIDIA GPU using nvidia-smi (presence check only).

    Thin wrapper around :func:`_enumerate_nvidia_gpus_via_smi` preserved
    for callers that only need a vendor string (``"NVIDIA"`` /
    ``"UNKNOWN"``), such as the lspci fallback and vendor-annotation
    paths.  New code that needs per-GPU metadata should call the
    enumeration helper directly.

    Returns:
        str: 'NVIDIA' if at least one NVIDIA GPU is detected, 'UNKNOWN'
        otherwise.

    """
    return "NVIDIA" if _enumerate_nvidia_gpus_via_smi() else "UNKNOWN"


def _detect_gpu_type_from_lspci() -> str:
    """Detect GPU type using lspci as fallback when driver detection fails.

    This is a non-critical optional enhancement. If lspci is not available
    or fails for any reason, it safely returns 'UNKNOWN' without logging errors.

    Returns:
        str: GPU type ('AMD', 'INTEL', 'NVIDIA', 'ARM', or 'UNKNOWN')

    """
    try:
        result = subprocess.run(["lspci"], capture_output=True, text=True, timeout=5)
        if result.returncode != 0:
            logger.debug("lspci command failed with return code: {}", result.returncode)
            if result.stderr:
                logger.debug("lspci stderr: {}", result.stderr.strip())
            if result.stdout:
                logger.debug("lspci stdout (partial): {}", result.stdout[:200])
            return "UNKNOWN"

        # Check if we have any output
        if not result.stdout.strip():
            logger.debug("lspci returned empty output")
            return "UNKNOWN"

        # Count VGA/Display lines for debugging
        vga_lines = [line for line in result.stdout.split("\n") if "VGA" in line or "Display" in line]
        if not vga_lines:
            logger.debug("lspci did not find any VGA or Display devices in output")
            logger.debug("lspci output (first 500 chars): {}", result.stdout[:500])
            return "UNKNOWN"

        logger.debug("lspci found {} VGA/Display device(s)", len(vga_lines))
        for line in vga_lines:
            logger.debug("lspci VGA/Display line: {}", line.strip())
            line_lower = line.lower()
            if "amd" in line_lower or "radeon" in line_lower:
                logger.debug("lspci detected AMD GPU")
                return "AMD"
            elif "intel" in line_lower:
                logger.debug("lspci detected Intel GPU")
                return "INTEL"
            elif "nvidia" in line_lower or "geforce" in line_lower:
                logger.debug("lspci detected NVIDIA GPU")
                return "NVIDIA"
            elif "mali" in line_lower or re.search(r"\barm\b", line_lower):
                logger.debug("lspci detected ARM GPU")
                return "ARM"

        logger.debug("lspci found VGA/Display devices but did not identify known GPU vendor")
        logger.debug("VGA/Display lines: {}", [line.strip() for line in vga_lines])
        return "UNKNOWN"
    except FileNotFoundError:
        # lspci not installed - this is expected in many environments
        logger.debug("lspci command not found (not installed)")
        return "UNKNOWN"
    except subprocess.TimeoutExpired:
        logger.debug("lspci command timed out after 5 seconds")
        return "UNKNOWN"
    except Exception as e:
        logger.debug("Error running lspci: {}", e)
        return "UNKNOWN"


def _get_gpu_vendor_from_driver(driver_name: str) -> str:
    """Map driver name to GPU vendor using DRIVER_VENDOR_MAP.

    Args:
        driver_name: Linux driver name (e.g., 'i915', 'nvidia', 'amdgpu')

    Returns:
        str: GPU vendor ('NVIDIA', 'AMD', 'INTEL', 'ARM', 'VIDEOCORE', or 'UNKNOWN')

    """
    vendor = DRIVER_VENDOR_MAP.get(driver_name, "UNKNOWN")

    if vendor == "UNKNOWN":
        logger.debug("Unknown driver '{}', attempting lspci detection", driver_name)
        vendor = _detect_gpu_type_from_lspci()

        # If lspci failed and we're in WSL2, try nvidia-smi as fallback
        # This helps detect NVIDIA GPUs in WSL2 where lspci doesn't work
        if vendor == "UNKNOWN" and _is_wsl2():
            logger.debug("WSL2 detected and lspci failed, attempting nvidia-smi detection")
            logger.warning(
                "WSL2 detected: only NVIDIA GPUs work here (through CUDA passthrough), and lspci can't "
                "identify the vendor. Turn off AMD and Intel GPUs in {}.",
                gpu_settings_hint(),
            )
            nvidia_vendor = _detect_nvidia_via_nvidia_smi()
            if nvidia_vendor == "NVIDIA":
                vendor = "NVIDIA"
                logger.debug("Successfully detected NVIDIA GPU via nvidia-smi in WSL2")

    return vendor


# One line of ``lspci``: ``06:00.0 VGA compatible controller: Intel Corporation DG2 [Arc A380] (rev 05)``. The address
# is hexadecimal, with a domain in front on hosts that have more than one.
_LSPCI_LINE_RE = re.compile(
    r"^(?:[0-9a-fA-F]{4,8}:)?[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]\s+(?P<device_class>[^:]+):\s+(?P<name>.+)$"
)
_DISPLAY_CLASSES = ("VGA", "3D", "Display")
_LSPCI_VENDOR_NAMES = {"AMD": "AMD", "INTEL": "Intel"}


def _lspci_device(line: str) -> tuple[str, str] | None:
    """``(device class, device name)`` of one ``lspci`` line, or None when it isn't a device line."""
    match = _LSPCI_LINE_RE.match(line.strip())
    return (match["device_class"], match["name"]) if match else None


def _parse_lspci_gpu_name(gpu_type: str) -> str:
    """The model name of the first display device of one vendor that ``lspci`` lists.

    Only for a GPU whose PCI address isn't known: with two cards of one vendor it names the first for both.

    Args:
        gpu_type: Type of GPU ('AMD', 'INTEL')

    Returns:
        str: GPU name, or "<gpu_type> GPU" when lspci doesn't say (never raises).

    """
    vendor_name = _LSPCI_VENDOR_NAMES.get(gpu_type)
    try:
        result = subprocess.run(["lspci"], capture_output=True, text=True, timeout=5)
        if vendor_name and result.returncode == 0:
            for line in result.stdout.splitlines():
                device = _lspci_device(line)
                if device and device[0].startswith(_DISPLAY_CLASSES) and vendor_name in device[1]:
                    return device[1]
    except FileNotFoundError:
        # lspci not installed - this is fine, just use generic name
        pass
    except Exception as e:
        # Other errors (timeout, etc) - log for debugging
        logger.debug("Error running lspci for {}: {}", gpu_type, e)

    return f"{gpu_type} GPU"


def _get_lspci_device_name_for_pci_address(pci_address: str) -> str | None:
    """Get a user-friendly GPU device name for a specific PCI address via lspci.

    Args:
        pci_address: PCI address like '0000:06:00.0'

    Returns:
        Optional[str]: Parsed device name, or None if lspci is unavailable or parsing fails.

    """
    if not pci_address:
        return None

    try:
        # Use -s to query exactly one device. This prevents incorrect names when multiple GPUs exist.
        result = subprocess.run(["lspci", "-s", pci_address], capture_output=True, text=True, timeout=5)
        if result.returncode != 0 or not result.stdout.strip():
            return None

        device = _lspci_device(result.stdout.strip().splitlines()[0])
        return device[1] if device else None
    except FileNotFoundError:
        # lspci not installed - fine, caller will fall back.
        return None
    except Exception as e:
        logger.debug("Error running lspci for PCI address {}: {}", pci_address, e)
        return None


def get_gpu_name(gpu_type: str, gpu_device: str) -> str:
    """Extract GPU model name from system.

    Args:
        gpu_type: Type of GPU ('NVIDIA', 'AMD', 'INTEL', 'APPLE')
        gpu_device: GPU device path or info string

    Returns:
        str: GPU model name or fallback description

    """
    try:
        if gpu_type == "NVIDIA":
            # Use nvidia-smi to get GPU name
            result = subprocess.run(
                ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                gpu_names = [line.strip() for line in result.stdout.strip().split("\n") if line.strip()]
                if gpu_names:
                    return gpu_names[0]  # Return first GPU name
            return "NVIDIA GPU"

        elif gpu_type == "APPLE":
            return _get_apple_gpu_name()

        elif gpu_type == "WINDOWS_GPU":
            return "Windows GPU"

        elif gpu_type in ("AMD", "INTEL") and gpu_device.startswith("/dev/dri/"):
            # Prefer per-device PCI lookup to avoid duplicate names when multiple GPUs exist.
            pci_address = drm_pci_bus_id(gpu_device)
            if pci_address:
                per_device_name = _get_lspci_device_name_for_pci_address(pci_address)
                if per_device_name:
                    return per_device_name

            # Fallback to generic lspci scan (may be ambiguous on multi-GPU systems).
            return _parse_lspci_gpu_name(gpu_type)

    except Exception as e:
        logger.debug("Error getting GPU name for {}: {}", gpu_type, e)

    # Fallback - return only the GPU type name without acceleration method
    return f"{gpu_type} GPU"


def _log_system_info() -> None:
    """Log system information for debugging GPU detection issues."""
    # Late imports to avoid circular dependency at module-import time.
    from .ffmpeg_capabilities import _check_ffmpeg_version, _get_ffmpeg_hwaccels, ffmpeg_binary

    logger.debug("=== System Information ===")
    logger.debug("Platform: {}", platform.platform())
    logger.debug("Python version: {}", platform.python_version())
    logger.debug("FFmpeg path: {}", ffmpeg_binary())

    # Check FFmpeg version
    _check_ffmpeg_version()

    # Log available hardware accelerators
    hwaccels = _get_ffmpeg_hwaccels()
    if hwaccels:
        logger.debug("Available FFmpeg hardware accelerators: {}", hwaccels)

    # Log GPU device mapping (standard Linux devices)
    gpu_devices = _get_gpu_devices()
    if gpu_devices:
        logger.debug("GPU device mapping:")
        for card_name, render_device, driver in gpu_devices:
            label = _format_driver_label(render_device, driver)
            logger.debug("  {} -> {} ({})", card_name, render_device, label)

    logger.debug("=== End System Information ===")


__all__ = [
    "DRIVER_VENDOR_MAP",
    "_detect_gpu_type_from_lspci",
    "_detect_nvidia_via_nvidia_smi",
    "_get_apple_gpu_name",
    "_get_gpu_devices",
    "_get_gpu_vendor_from_driver",
    "_get_lspci_device_name_for_pci_address",
    "_is_wsl2",
    "_log_system_info",
    "_parse_lspci_gpu_name",
    "_scan_dev_dri_render_devices",
    "get_gpu_name",
]
