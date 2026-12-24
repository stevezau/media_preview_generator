"""GPU detection orchestrator.

Composes the information-gathering helpers in this subpackage
(:mod:`.enumeration`, :mod:`.ffmpeg_capabilities`, :mod:`.vaapi_probe`,
:mod:`.vulkan_probe`) into the public GPU list returned to worker
configuration and the web UI. :func:`detect_all_gpus` is the top-level
entry point; it fans out to per-OS detectors.
"""

import os
import platform
import shutil
import subprocess

from loguru import logger

from ..utils import gpu_details_hint, gpu_settings_hint, is_macos, is_windows
from .enumeration import (
    _detect_gpu_type_from_lspci,
    _detect_nvidia_via_nvidia_smi,
    _enumerate_nvidia_gpus_via_smi,
    _get_gpu_devices,
    _get_gpu_vendor_from_driver,
    _is_wsl2,
    _log_system_info,
    _scan_dev_dri_render_devices,
    get_gpu_name,
)
from .ffmpeg_capabilities import (
    _get_ffmpeg_hwaccels,
    _is_hwaccel_available,
    ffmpeg_binary,
    hwaccels_asked_once,
)
from .vaapi_probe import _format_driver_label

_NVIDIA_CONTROL_NODE = "/dev/nvidiactl"

# Shared by the startup log and the dashboard notification (issue #419).
NVIDIA_DRIVER_MISSING_WHY = (
    "An NVIDIA GPU is passed into this container (/dev/nvidiactl is here), but NVIDIA's driver tools aren't "
    "(no nvidia-smi), so the GPU isn't detected and jobs run on the CPU."
)
NVIDIA_DRIVER_MISSING_FIX = (
    "start the container with the NVIDIA runtime (Docker Compose: runtime: nvidia; docker run: --runtime=nvidia or "
    "--gpus all) and NVIDIA_DRIVER_CAPABILITIES=all, then recreate it. Passing /dev/nvidia* with devices: / --device "
    "alone isn't enough."
)


def nvidia_gpu_without_driver() -> bool:
    """Whether an NVIDIA GPU was passed in without the driver the NVIDIA runtime adds.

    ``/dev/nvidia*`` passed with ``--device`` (or ``devices:``) gives the container the GPU but no nvidia-smi or
    libcuda, and nvidia-smi is how NVIDIA GPUs are found, so the GPU silently goes unused (issue #419).
    """
    return os.path.exists(_NVIDIA_CONTROL_NODE) and not shutil.which("nvidia-smi")


# How FFmpeg decodes on each vendor's GPUs. Intel is VAAPI only: on Linux QSV runs through the same iHD/oneVPL runtime
# (no decode-only speed gain) and has documented H.264 instability on Intel Arc.
GPU_ACCELERATION_MAP: dict[str, str] = {
    "NVIDIA": "CUDA",
    "AMD": "VAAPI",
    "INTEL": "VAAPI",
    "ARM": "VAAPI",
    "VIDEOCORE": "VAAPI",
    "APPLE": "VIDEOTOOLBOX",
    "WINDOWS_GPU": "D3D11VA",
}


def _check_device_access(device_path: str) -> tuple[bool, str]:
    """Check if a device is accessible (exists with read+write permission).

    VAAPI opens render devices with O_RDWR, so both read and write access are
    required for hardware acceleration to work.

    Args:
        device_path: Path to device to check

    Returns:
        tuple[bool, str]: (is_accessible, reason) where reason is:
            'accessible' - device exists and is read+write accessible
            'not_found' - device does not exist
            'permission_denied' - device exists but lacks required permissions

    """
    if not os.path.exists(device_path):
        logger.debug("✗ Device does not exist: {}", device_path)
        return False, "not_found"

    if not os.access(device_path, os.R_OK | os.W_OK):
        try:
            stat_info = os.stat(device_path)
            import stat as stat_module

            mode = stat_info.st_mode
            owner_uid = stat_info.st_uid
            group_gid = stat_info.st_gid
            perms = stat_module.filemode(mode)

            has_read = os.access(device_path, os.R_OK)
            detail = "read-only" if has_read else "not readable"
            logger.debug("✗ Device exists but is {}: {}", detail, device_path)
            logger.debug("  Device permissions: {} (owner={}, group={})", perms, owner_uid, group_gid)
            logger.debug("  Current user: {}, groups: {}", os.getuid(), os.getgroups())
        except Exception as e:
            logger.debug("✗ Device exists but is not accessible: {}", device_path)
            logger.debug("  Current user: {}, groups: {}", os.getuid(), os.getgroups())
            logger.debug("  Could not get device stats: {}", e)
        return False, "permission_denied"

    logger.debug("✓ Device is accessible: {}", device_path)
    return True, "accessible"


def _test_hwaccel_functionality(
    hwaccel: str,
    device_path: str | None = None,
    cuda_device_index: str | None = None,
) -> bool:
    """Test if hardware acceleration actually works by running a simple FFmpeg command.

    Args:
        hwaccel: Hardware acceleration type to test
        device_path: Optional device path for VAAPI
        cuda_device_index: Optional CUDA device index (e.g. "0", "1")
            passed to FFmpeg as ``-hwaccel_device`` so each GPU on a
            multi-card host can be tested independently.

    Returns:
        bool: True if hardware acceleration works, False otherwise

    """
    device = device_path or (f"cuda:{cuda_device_index}" if cuda_device_index else "the default device")
    try:
        # For VAAPI, check device accessibility first
        if hwaccel == "vaapi" and device_path:
            accessible, reason = _check_device_access(device_path)
            if not accessible:
                # Only show permission warnings if the device exists but is not accessible
                if reason == "permission_denied":
                    # Get device group for specific recommendation
                    try:
                        stat_info = os.stat(device_path)
                        device_gid = stat_info.st_gid
                        user_groups = os.getgroups()

                        if device_gid not in user_groups:
                            logger.warning(
                                "VAAPI hardware decoding unavailable on {}: permission denied. "
                                "Device is owned by group {}, but the container is running as groups {}. "
                                "The CPU is used instead. "
                                "Fix: make sure your docker run / compose passes --device /dev/dri:/dev/dri "
                                "(the whole directory, not a single sub-device); the container auto-detects "
                                "the render group at startup. On the host, check `ls -l {}` to see the owning group.",
                                device_path,
                                device_gid,
                                user_groups,
                                device_path,
                            )
                        else:
                            logger.warning(
                                "VAAPI hardware decoding unavailable on {}: permission denied even though the "
                                "container is in the device's group ({}). This usually means host-side permissions "
                                "on the device node are restricted. The CPU is used instead. "
                                "Fix: on the host, run `ls -l {}` and confirm the render group has rw "
                                "access (typical: `crw-rw---- root render`). Adjust host udev rules if needed.",
                                device_path,
                                device_gid,
                                device_path,
                            )
                    except Exception:
                        logger.warning(
                            "VAAPI hardware decoding unavailable on {}: permission denied (could not inspect "
                            "device ownership to give a more specific hint). The CPU is used instead. "
                            "Fix: make sure your docker run / compose passes "
                            "--device /dev/dri:/dev/dri (the whole directory, not a single sub-device), "
                            "and that the device is readable on the host (run `ls -l {}`).",
                            device_path,
                            device_path,
                        )
                # If device doesn't exist, just skip silently (expected for wrong GPU type)
                return False
        # Probe video — the hwaccel-functionality test decodes a real H.264
        # sample so "ffmpeg lists the hwaccel" isn't confused with "hwaccel
        # actually works on this host." Bundled alongside this module.
        test_video = os.path.join(os.path.dirname(__file__), "assets", "test_video.mp4")
        if not os.path.exists(test_video):
            logger.debug("Test video fixture not found, cannot test GPU acceleration")
            return False

        # Build FFmpeg command - test hardware decode -> scale -> JPEG encode
        cmd = [ffmpeg_binary()]

        # Add hardware acceleration flags (before -i)
        if hwaccel == "cuda":
            cmd += ["-hwaccel", "cuda"]
            if cuda_device_index:
                cmd += ["-hwaccel_device", cuda_device_index]
        elif hwaccel == "vaapi" and device_path:
            cmd += ["-hwaccel", "vaapi", "-vaapi_device", device_path]
        elif hwaccel == "d3d11va":
            cmd += ["-hwaccel", "d3d11va"]
        elif hwaccel == "videotoolbox":
            cmd += ["-hwaccel", "videotoolbox"]
        else:
            cmd += ["-hwaccel", hwaccel]

        # Choose OS-appropriate null sink
        null_sink = "NUL" if is_windows() else "/dev/null"

        # Filters: D3D11VA requires downloading frames from GPU memory
        if hwaccel == "d3d11va":
            # Ensure frames are brought back to system memory before software filters
            # Also set explicit output format for d3d11
            if "-hwaccel_output_format" not in cmd:
                cmd += ["-hwaccel_output_format", "d3d11"]
            video_filter = "hwdownload,format=nv12,select=eq(n\\,0),scale=320:240"
        else:
            video_filter = "select=eq(n\\,0),scale=320:240"

        # Add input file and JPEG extraction
        cmd += [
            "-i",
            test_video,
            "-vf",
            video_filter,
            "-frames:v",
            "1",
            "-f",
            "image2",
            "-c:v",
            "mjpeg",
            "-q:v",
            "2",
            "-y",
            null_sink,
        ]

        logger.debug("Testing {} functionality: {}", hwaccel, " ".join(cmd))
        result = subprocess.run(cmd, capture_output=True, timeout=20)

        # FFmpeg returns 0 for success, 141 for SIGPIPE (which is OK for our test)
        if result.returncode in [0, 141]:
            logger.debug("✓ {} functionality test passed", hwaccel)
            return True
        else:
            logger.debug("✗ {} functionality test failed (exit code: {})", hwaccel, result.returncode)

            if result.stderr:
                stderr_text = result.stderr.decode("utf-8", "ignore").strip()
                stderr_lower = stderr_text.lower()

                # VAAPI failures directly affect user-visible GPU status — log at WARNING
                if hwaccel == "vaapi":
                    logger.warning(
                        "FFmpeg VAAPI hardware-decode test failed on {} (exit code {}). "
                        "This GPU is marked failed and the CPU is used instead. "
                        "FFmpeg's last 15 lines of output follow. Paste them into a GitHub issue if "
                        "you can't tell what driver is missing:",
                        device_path,
                        result.returncode,
                    )
                    for line in stderr_text.splitlines()[-15:]:
                        if line.strip():
                            logger.warning("  {}", line.rstrip())

                    if "permission denied" in stderr_lower:
                        logger.warning(
                            "FFmpeg reported 'permission denied' for the VAAPI device. "
                            "Fix: check that your docker run or compose file passes --device /dev/dri:/dev/dri "
                            "(the whole directory, not a single sub-device). The container finds the GPU's "
                            "device group at startup; the earlier startup lines about 'adding' and "
                            "'permissions' show what it found."
                        )
                else:
                    logger.debug("FFmpeg {} stderr: {}", hwaccel, stderr_text[-500:])

                if hwaccel == "cuda":
                    if "/dev/null" in stderr_lower and "operation not permitted" in stderr_lower:
                        logger.debug("Note: /dev/null errors usually indicate missing NVIDIA Container Toolkit")
                        logger.debug("      Run with --gpus all or configure nvidia-docker runtime")

            return False

    except subprocess.TimeoutExpired as e:
        logger.warning(
            "{} hardware-decode test timed out after 20s on {}. "
            "The driver may be hanging during init (broken VA-API drivers, "
            "stuck NVIDIA contexts or an overloaded host). "
            "This GPU is marked failed and the CPU is used instead.",
            hwaccel,
            device,
        )
        if e.stderr:
            stderr_text = e.stderr.decode("utf-8", "ignore").strip()
            if stderr_text:
                logger.warning("FFmpeg output captured before the hang (last 15 lines follow):")
                for line in stderr_text.splitlines()[-15:]:
                    if line.strip():
                        logger.warning("  {}", line.rstrip())
        if hwaccel == "vaapi" and device_path:
            logger.warning(
                "To diagnose the hang, run this inside the container: "
                "vainfo --display drm --device {} . "
                "It will report whether the VA-API driver is loaded and which codecs it advertises.",
                device_path,
            )
        return False
    except Exception:
        logger.opt(exception=True).warning(
            "{} hardware-decode test failed with an unexpected error on {}. "
            "This GPU is skipped and the CPU is used instead. "
            "The traceback is below. Paste it into a GitHub issue if you can't tell what went wrong.",
            hwaccel,
            device,
        )
        return False


def _test_acceleration_method(vendor: str, acceleration: str, device_path: str | None = None) -> bool:
    """Test if a specific acceleration method works for a GPU vendor.

    Args:
        vendor: GPU vendor ('NVIDIA', 'AMD', 'INTEL', etc.)
        acceleration: Acceleration method ('CUDA', 'VAAPI', 'D3D11VA', etc.)
        device_path: Device path for VAAPI (e.g., '/dev/dri/renderD128'), or 'cuda' for NVIDIA

    Returns:
        bool: True if acceleration method works

    """
    accel_lower = acceleration.lower()

    # Check if the acceleration method is available in FFmpeg
    if not _is_hwaccel_available(accel_lower):
        logger.debug("{} not available in FFmpeg", acceleration)
        return False

    # Get test configuration from GPU_ACCELERATION_MAP
    if vendor not in GPU_ACCELERATION_MAP:
        logger.debug("Unknown vendor {}, cannot test", vendor)
        return False

    # Test the acceleration functionality
    if acceleration == "CUDA":
        test_passed = _test_hwaccel_functionality("cuda")
    elif acceleration == "VAAPI":
        if not device_path:
            logger.debug("VAAPI requires device_path")
            return False
        test_passed = _test_hwaccel_functionality("vaapi", device_path)
    elif acceleration == "D3D11VA":
        test_passed = _test_hwaccel_functionality("d3d11va")
    elif acceleration == "VIDEOTOOLBOX":
        test_passed = _test_hwaccel_functionality("videotoolbox")
    else:
        logger.debug("Unknown acceleration method: {}", acceleration)
        return False

    # Return test result
    if test_passed:
        logger.debug("✓ {} {} hardware acceleration test passed", vendor, acceleration)
    else:
        logger.debug("✗ {} {} functionality test failed", vendor, acceleration)
    return test_passed


def _build_gpu_error_detail(acceleration: str, device: str) -> tuple[str, str]:
    """Build a user-facing error/detail pair for a failed GPU.

    Args:
        acceleration: The acceleration method that was tested.
        device: What it was tested on: a /dev/dri render node, ``cuda:<index>`` or ``cuda``.

    Returns:
        (error, error_detail): Short headline and longer actionable fix.

    """
    # VAAPI: check whether the failure is a permission issue
    if acceleration == "VAAPI":
        accessible, reason = _check_device_access(device)
        if not accessible and reason == "permission_denied":
            try:
                device_gid = os.stat(device).st_gid
                user_groups = os.getgroups()
                if device_gid not in user_groups:
                    return (
                        f"VAAPI device {device} permission denied",
                        f"Device group is {device_gid} but container runs as groups {user_groups}. "
                        f"The container auto-detects GPU device groups at startup. "
                        f"Verify --device /dev/dri:/dev/dri is passed (not a single sub-device). "
                        f"Check container startup logs for 'adding' and 'permissions' messages.",
                    )
                return (
                    f"VAAPI device {device} permission denied",
                    f"You are in group {device_gid} but the device is still not accessible. "
                    f"Check host device permissions: ls -l {device}",
                )
            except Exception:
                logger.opt(exception=True).debug(
                    "VAAPI diagnostic: could not inspect {} gid/groups; falling back to generic permission-denied message.",
                    device,
                )
                return (
                    f"VAAPI device {device} permission denied",
                    "Verify --device /dev/dri:/dev/dri is passed and the device is readable on the host.",
                )
        if not accessible and reason == "not_found":
            return (
                f"Device {device} not found",
                "The render device does not exist. Ensure --device /dev/dri:/dev/dri is passed to docker.",
            )
        if accessible:
            return (
                f"VAAPI test failed on {device} (device accessible)",
                "FFmpeg could not use this device for hardware decoding. "
                f"Run 'vainfo --display drm --device {device}' inside the "
                "container to check driver support. Check container logs for "
                "FFmpeg error output.",
            )

    if acceleration == "CUDA":
        return (
            "CUDA acceleration test failed",
            "FFmpeg couldn't decode a test video on this GPU. Its error is in the container log. "
            f"The usual fix: {NVIDIA_DRIVER_MISSING_FIX} "
            "See https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html",
        )

    return (
        f"{acceleration} acceleration test failed",
        "The FFmpeg hardware acceleration test did not succeed. Check container logs for details.",
    )


def _linux_gpu_row(
    vendor: str,
    acceleration: str,
    device: str,
    *,
    name: str,
    render_device: str | None,
    card: str,
    driver: str,
    failure: tuple[str, str] | None = None,
    **extra: str,
) -> tuple[str, str, dict]:
    """One entry of the GPU list.

    Args:
        vendor: The GPU's type (``NVIDIA``, ``INTEL``...).
        acceleration: How FFmpeg decodes on it: ``CUDA`` or ``VAAPI``.
        device: What jobs run on: ``cuda:<index>``, ``cuda`` or a render node.
        name: The model name people see.
        render_device: The card's render node, None when it was found without one.
        card: Which card of the host it is, for the log.
        driver: Its kernel driver.
        failure: ``(error, error_detail)`` of a GPU that failed its decode test, None for one that works.
        **extra: More fields of the GPU's details.

    Returns:
        ``(gpu_type, gpu_device, gpu_info_dict)``.
    """
    info = {
        "name": name,
        "acceleration": acceleration,
        "device_path": device,
        "render_device": render_device,
        "card": card,
        "driver": driver,
        **extra,
        "status": "failed" if failure else "ok",
    }
    if failure:
        info["error"], info["error_detail"] = failure
    return vendor, device, info


def _explain_failed_gpu(gpu: str, acceleration: str, device: str) -> tuple[str, str]:
    """Log why a GPU failed its decode test; the ``(error, error_detail)`` for its row."""
    error, error_detail = _build_gpu_error_detail(acceleration, device)
    logger.warning(
        "{}: {}. This GPU is marked failed and the CPU is used instead. {}",
        gpu,
        error,
        error_detail,
    )
    return error, error_detail


def _nvidia_smi_gpus() -> list[tuple[str, str, dict]]:
    """A row for every card nvidia-smi lists, each tested on its own index.

    CUDA goes through /dev/nvidia* and needs no render node, which the NVIDIA container runtime doesn't pass in, so
    this covers bare metal, containers and WSL2 alike (issue #221).
    """
    cards = _enumerate_nvidia_gpus_via_smi()
    if cards and _is_wsl2():
        # INFO: Docker Desktop on Windows always runs on WSL2, so a warning would flag every working Windows install.
        logger.info(
            "WSL2 detected: only NVIDIA GPUs work here (through CUDA passthrough). "
            "Detection is less reliable than on a native Linux host. "
            "Turn off Intel and AMD GPUs in {}. If GPU jobs misbehave, run the container on Linux.",
            gpu_settings_hint(),
        )

    rows = []
    for card in cards:
        index, name = card["index"], card["name"]
        device = f"cuda:{index}"
        logger.info("  Checking NVIDIA GPU {} ({})...", index, name)
        logger.info("    Testing CUDA acceleration...")
        failure = None
        if _test_hwaccel_functionality("cuda", cuda_device_index=index):
            logger.info("  NVIDIA CUDA working: GPU {} ({})", index, name)
        else:
            failure = _explain_failed_gpu(f"NVIDIA GPU {index} ({name})", "CUDA", device)
        rows.append(
            _linux_gpu_row(
                "NVIDIA",
                "CUDA",
                device,
                name=name,
                render_device=None,
                card=f"nvidia-{index}",
                driver="nvidia",
                failure=failure,
                uuid=card["uuid"],
            )
        )
    return rows


def _render_node_gpus() -> list[tuple[str, str, dict]]:
    """A row for every /dev/dri render node, for containers without /sys/class/drm (TrueNAS Scale, Kubernetes)."""
    render_devices = _scan_dev_dri_render_devices()
    if not render_devices or not _is_hwaccel_available("vaapi"):
        return []
    logger.info("  /sys/class/drm unavailable, probing /dev/dri render devices directly")
    vendor = _detect_gpu_type_from_lspci()
    if vendor == "UNKNOWN":
        logger.debug("  lspci could not identify GPU vendor")

    rows = []
    for device in render_devices:
        node = os.path.basename(device)
        logger.info("    Testing VAAPI on {}...", device)
        failure = None
        if _test_hwaccel_functionality("vaapi", device):
            name = get_gpu_name(vendor, device) if vendor in GPU_ACCELERATION_MAP else "GPU"
            logger.info("  VAAPI working on {}: {}", device, name)
        else:
            name = f"GPU ({node})"
            failure = _explain_failed_gpu(name, "VAAPI", device)
        rows.append(
            _linux_gpu_row(
                vendor,
                "VAAPI",
                device,
                name=name,
                render_device=device,
                card=f"dri-{node}",
                driver="unknown",
                failure=failure,
            )
        )
    return rows


def _unidentified_card_is_nvidia(card_name: str) -> bool:
    """Whether a card whose driver and lspci line name no vendor is an NVIDIA one.

    nvidia-smi decides. Under WSL2, where it can be missing although CUDA works, a CUDA decode test decides instead.
    """
    if not _is_hwaccel_available("cuda"):
        logger.debug("Skipping {} - unknown vendor and CUDA not available", card_name)
        return False
    wsl2 = _is_wsl2()
    if _detect_nvidia_via_nvidia_smi() == "NVIDIA":
        logger.info("  Detected NVIDIA GPU via nvidia-smi for {} (vendor was unknown)", card_name)
        confirmed_by = "nvidia-smi worked"
    elif not wsl2:
        logger.debug("Skipping {} - unknown vendor and nvidia-smi did not confirm NVIDIA", card_name)
        return False
    else:
        logger.info("  Checking {} (UNKNOWN vendor, attempting CUDA)...", card_name)
        logger.info("    Testing CUDA acceleration...")
        if not _test_hwaccel_functionality("cuda"):
            logger.debug("Skipping {} - CUDA acceleration test failed", card_name)
            return False
        confirmed_by = "its CUDA hardware-decode test passed"
    if wsl2:
        logger.warning(
            "WSL2 detected and the GPU vendor couldn't be identified, so it is treated as NVIDIA "
            "because {}. Only NVIDIA GPUs work under WSL2. "
            "Turn off Intel and AMD GPUs in {}. If GPU jobs misbehave, run the container on Linux.",
            confirmed_by,
            gpu_settings_hint(),
        )
    return True


def _detect_linux_gpus() -> list[tuple[str, str, dict]]:
    """Detect Linux GPUs: NVIDIA cards from nvidia-smi, the others from /sys/class/drm or /dev/dri.

    Returns:
        List[Tuple[str, str, dict]]: List of (gpu_type, gpu_device, gpu_info_dict)

    """
    detected_gpus = _nvidia_smi_gpus() if _is_hwaccel_available("cuda") else []

    if nvidia_gpu_without_driver():
        logger.warning("{} Fix: {}", NVIDIA_DRIVER_MISSING_WHY, NVIDIA_DRIVER_MISSING_FIX)

    logger.debug("=== Enumerating Physical GPUs ===")
    physical_gpus = _get_gpu_devices()
    if not physical_gpus:
        logger.debug("No physical GPUs found in /sys/class/drm")
        # Only when no NVIDIA card works: beside one, a render node is most likely that card's own, which VAAPI can't use.
        if not any(info["status"] == "ok" for _, _, info in detected_gpus):
            detected_gpus += _render_node_gpus()
        return detected_gpus

    logger.debug("Found {} physical GPU(s) in /sys/class/drm", len(physical_gpus))
    for card_name, render_device, driver in physical_gpus:
        logger.debug("  {}: {} ({})", card_name, render_device, _format_driver_label(render_device, driver))

    logger.debug("=== Testing GPU Acceleration Methods ===")
    for card_name, render_device, driver in physical_gpus:
        vendor = _get_gpu_vendor_from_driver(driver)

        # nvidia-smi lists every NVIDIA card, working or not, so this is one of them. Without its list every NVIDIA card
        # is plain "cuda", and one row stands for them all.
        if vendor in ("NVIDIA", "UNKNOWN") and any(gpu_type == "NVIDIA" for gpu_type, _, _ in detected_gpus):
            logger.debug("Skipping {}: NVIDIA already listed", card_name)
            continue
        if vendor == "UNKNOWN":
            if not _unidentified_card_is_nvidia(card_name):
                continue
            vendor = "NVIDIA"

        logger.info("  Checking {} ({})...", card_name, vendor)
        method = GPU_ACCELERATION_MAP[vendor]
        device = "cuda" if method == "CUDA" else render_device

        logger.info("    Testing {} acceleration...", method)
        failure = None
        if _test_acceleration_method(vendor, method, device):
            logger.info("  {}: {} {} working", card_name, vendor, method)
        else:
            failure = _explain_failed_gpu(f"{card_name} ({vendor})", method, device)
        detected_gpus.append(
            _linux_gpu_row(
                vendor,
                method,
                device,
                name=get_gpu_name(vendor, device),
                render_device=render_device,
                card=card_name,
                driver=driver,
                failure=failure,
            )
        )

    return detected_gpus


def _detect_windows_gpus() -> list[tuple[str, str, dict]]:
    """Detect Windows GPUs using CUDA (NVIDIA) or D3D11VA fallback.

    Returns:
        List[Tuple[str, str, dict]]: List of (gpu_type, gpu_device, gpu_info_dict)

    """
    detected_gpus = []

    hwaccels = _get_ffmpeg_hwaccels()
    logger.debug("Windows platform detected; FFmpeg hwaccels: {}", hwaccels)

    # Try NVIDIA CUDA first
    if "cuda" in hwaccels and _detect_nvidia_via_nvidia_smi() == "NVIDIA":
        logger.info("  Checking Windows NVIDIA CUDA GPU...")
        logger.info("    Testing CUDA acceleration...")
        if _test_hwaccel_functionality("cuda"):
            gpu_name = get_gpu_name("NVIDIA", "cuda")
            gpu_info = {
                "name": gpu_name,
                "acceleration": "CUDA",
                "device_path": "cuda",
            }
            detected_gpus.append(("NVIDIA", "cuda", gpu_info))
            logger.info("  Windows NVIDIA CUDA working: {}", gpu_name)
            return detected_gpus
        else:
            logger.debug("  CUDA functionality test failed, falling back to D3D11VA")

    # Fall back to D3D11VA
    if "d3d11va" in hwaccels:
        logger.info("  Checking Windows D3D11VA GPU...")
        logger.info("    Testing D3D11VA acceleration...")
        if _test_acceleration_method("WINDOWS_GPU", "D3D11VA", "d3d11va"):
            gpu_name = "Windows GPU"
            gpu_info = {
                "name": gpu_name,
                "acceleration": "D3D11VA",
                "device_path": "d3d11va",
            }
            detected_gpus.append(("WINDOWS_GPU", "d3d11va", gpu_info))
            logger.info("  Windows D3D11VA working")
    else:
        logger.debug("d3d11va not reported by FFmpeg; skipping Windows D3D11VA probe")

    return detected_gpus


def _detect_macos_gpus() -> list[tuple[str, str, dict]]:
    """Detect macOS GPUs using VideoToolbox.

    Returns:
        List[Tuple[str, str, dict]]: List of (gpu_type, gpu_device, gpu_info_dict)

    """
    detected_gpus = []

    # Check for macOS VideoToolbox (doesn't use /dev/dri)
    logger.debug("Detected macOS platform, testing VideoToolbox acceleration...")
    logger.info("  Checking Apple GPU...")
    logger.info("    Testing VideoToolbox acceleration...")
    if _test_acceleration_method("APPLE", "VIDEOTOOLBOX", "videotoolbox"):
        gpu_name = get_gpu_name("APPLE", "videotoolbox")
        gpu_info = {
            "name": gpu_name,
            "acceleration": "VIDEOTOOLBOX",
            "device_path": "videotoolbox",
        }
        detected_gpus.append(("APPLE", "videotoolbox", gpu_info))
        logger.info("  Apple VideoToolbox working")
    else:
        logger.warning(
            "Apple VideoToolbox hardware-decode test failed on this Mac. "
            "Previews are made on the CPU instead, which is slow on large libraries. "
            "Fix: confirm `ffmpeg -hwaccels` lists 'videotoolbox' on this machine, "
            "and that you're not running ffmpeg under Rosetta. See {} for details.",
            gpu_details_hint(),
        )

    return detected_gpus


def detect_all_gpus() -> list[tuple[str, str, dict]]:
    """Detect all available GPU hardware using FFmpeg capability detection.

    Checks FFmpeg's available hardware acceleration capabilities and returns
    all working GPUs instead of just the first one.

    Returns:
        List[Tuple[str, str, dict]]: List of (gpu_type, gpu_device, gpu_info_dict)
            - gpu_type: 'NVIDIA', 'AMD', 'INTEL', 'APPLE', 'WINDOWS_GPU'
            - gpu_device: Device path or info string
            - gpu_info_dict: Dictionary with GPU details (name, vram, etc.)

    Raises:
        FFmpegNoAnswerError: FFmpeg couldn't be asked what it supports, so
            which GPUs work isn't known. An empty list means there are none.

    """
    logger.debug("=== Starting Multi-GPU Detection ===")
    detected_gpus = []
    with hwaccels_asked_once():
        _log_system_info()

        # Detect GPUs based on platform
        if platform.system() == "Linux":
            detected_gpus.extend(_detect_linux_gpus())
        elif is_windows():
            detected_gpus.extend(_detect_windows_gpus())
        elif is_macos():
            detected_gpus.extend(_detect_macos_gpus())

    logger.debug("=== Multi-GPU Detection Complete: Found {} working GPU(s) ===", len(detected_gpus))
    return detected_gpus
