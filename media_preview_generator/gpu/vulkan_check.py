"""Say why a GPU can't use Vulkan (issue #408).

Credits text detection needs a hardware Vulkan device. Dolby Vision Profile 5 tone mapping needs one only where
:func:`vulkan_probe.dv5_needs_vulkan` is true (not Intel on ``/dev/dri``; on NVIDIA with ``tonemap_cuda``, only for
its retry). When the probe found only
a software renderer (or nothing), :func:`check_gpus` works out, per GPU, which of a few concrete causes applies and
what the user can do about it. Everything here is plain text, worked out from the GPU list, the probe result and a
read-only look at the container (render node, sysfs, env, ``/proc``); the web pages and the remote node escape and
render it.
"""

from __future__ import annotations

import ctypes
import errno
import glob
import os
import re
import threading
from dataclasses import dataclass, field, replace
from typing import Any

from loguru import logger

from . import vulkan_probe
from .enumeration import VULKAN_WEBGPU_VENDORS, is_wsl2
from .vulkan_probe import (
    NVIDIA_GRAPHICS_FILES_DOCS,
    NVIDIA_WSL2_DOCS,
    VulkanProbeResult,
    get_vulkan_debug_buffer,
    get_vulkan_device_info,
    is_nvidia_vulkan_device,
    retry_unanswered_vulkan_probe,
)

DRM_IOCTL_I915_GETPARAM = 0xC0106446
I915_PARAM_HAS_LLC = 17

# (param name, number, label, Linux version that added it). Labels match Mesa's "kernel missing ..." messages so a
# user can search for them. Mesa treats an ioctl error as "missing", and so does :func:`missing_i915_features`.
I915_REQUIRED_PARAMS = (
    ("I915_PARAM_HAS_WAIT_TIMEOUT", 19, "gem wait", "3.6"),
    ("I915_PARAM_HAS_EXECBUF2", 9, "execbuf2", "2.6.33"),
    ("I915_PARAM_MMAP_VERSION", 30, "wc mmap", "4.0"),
    ("I915_PARAM_HAS_EXEC_SOFTPIN", 37, "softpin", "4.5"),
    ("I915_PARAM_HAS_EXEC_FENCE_ARRAY", 49, "syncobj support", "4.14"),
)

# Glob patterns for libnvidia-glvkspirv.so, the sibling library the NVIDIA
# Vulkan ICD needs to `dlopen`. Checking multiple locations covers amd64
# Debian, arm64, and non-standard layouts.
_LIBNVIDIA_GLVKSPIRV_GLOBS = (
    "/usr/lib/x86_64-linux-gnu/libnvidia-glvkspirv.so*",
    "/usr/lib/aarch64-linux-gnu/libnvidia-glvkspirv.so*",
    "/usr/lib/libnvidia-glvkspirv.so*",
    "/usr/lib64/libnvidia-glvkspirv.so*",
)

_VENDOR_LABELS = {"INTEL": "Intel", "AMD": "AMD"}
_LOADER_FAILURE_RE = re.compile(r"failed with error code -?\d+")

_NVIDIA_CHECKS = {
    "nvidia_wsl2": (
        "NVIDIA has no Vulkan driver under WSL2",
        "On Windows (Docker Desktop, WSL2), NVIDIA's driver gives Linux containers CUDA but no Vulkan, whatever "
        "NVIDIA_DRIVER_CAPABILITIES says.",
        f"Add Mesa's Dozen Vulkan driver to the image and mount /usr/lib/wsl: {NVIDIA_WSL2_DOCS} has the steps.",
    ),
    "nvidia_no_graphics_cap": (
        "The container has no NVIDIA Vulkan driver",
        "The container was started without the 'graphics' NVIDIA driver capability, so the NVIDIA Container Toolkit "
        "didn't add NVIDIA's Vulkan driver.",
        "Set NVIDIA_DRIVER_CAPABILITIES=all and restart the container.",
    ),
    "nvidia_graphics_libs_missing": (
        "NVIDIA's graphics driver files aren't in the container",
        "NVIDIA_DRIVER_CAPABILITIES asks for graphics and CUDA works, but none of NVIDIA's graphics driver files "
        "(libGLX_nvidia.so, libEGL_nvidia.so, libnvidia-glvkspirv.so) reached the container, so there is no NVIDIA "
        "Vulkan driver to use.",
        "Look for them on the host: find / -xdev -name 'libGLX_nvidia.so*' 2>/dev/null. If that finds them, the "
        "host's NVIDIA container setup isn't passing them in: mount them into the container yourself ("
        f"{NVIDIA_GRAPHICS_FILES_DOCS} has the lines to add). If it finds nothing, the host's NVIDIA driver was "
        "installed without its graphics part: install the full driver.",
    ),
    "nvidia_icd_missing": (
        "NVIDIA's Vulkan driver file is missing",
        "NVIDIA_DRIVER_CAPABILITIES asks for graphics, but nvidia_icd.json isn't inside the container.",
        "If the host NVIDIA driver is 570 to 579, upgrade it to 580 or newer (those versions leave the file out); "
        'otherwise switch the NVIDIA runtime to legacy mode (mode = "legacy" in '
        "/etc/nvidia-container-runtime/config.toml). Then restart.",
    ),
    "nvidia_spirv_missing": (
        "NVIDIA's Vulkan driver is missing a library",
        "nvidia_icd.json is present, but libnvidia-glvkspirv.so, which it needs, isn't.",
        'Switch the NVIDIA runtime to legacy mode (mode = "legacy" in /etc/nvidia-container-runtime/config.toml) '
        "and restart the container.",
    ),
    "nvidia_loader_rejected": (
        "The Vulkan loader rejected the NVIDIA driver",
        "The graphics capability, nvidia_icd.json and libnvidia-glvkspirv.so are all in place, but the loader still "
        "rejected the driver.",
        "Copy the diagnostic bundle into a GitHub issue.",
    ),
}


@dataclass(frozen=True)
class VulkanCheck:
    """What the app found out about one GPU's Vulkan.

    Attributes:
        ok: Vulkan runs on this GPU.
        cause: Short machine name (``ready`` when ok).
        title: One line for a headline.
        why: What was found, in a sentence or two.
        fix: What the user can do, in a sentence or two (empty when ok).
        facts: Raw values for the diagnostic bundle only; :meth:`to_dict` leaves them out so they never reach a
            browser or the app.
    """

    ok: bool
    cause: str
    title: str
    why: str
    fix: str
    facts: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """The check as a JSON-able dict, without ``facts`` (uid, groups, kernel release stay in the bundle)."""
        return {
            "ok": self.ok,
            "cause": self.cause,
            "title": self.title,
            "why": self.why,
            "fix": self.fix,
        }


def diagnose_nvidia_environment() -> dict[str, Any]:
    """Gather facts about the container's NVIDIA Vulkan setup.

    :func:`nvidia_cause` names the problem from them, and ``GET /api/system/vulkan/debug`` puts them in the
    diagnostic bundle. Only the environment and the filesystem are read, so it is cheap and safe from any thread.

    Returns:
        dict with the following keys:

        - ``nvidia_capabilities`` (str or None) — the raw value of the
          ``NVIDIA_DRIVER_CAPABILITIES`` env var, or None if unset.
        - ``nvidia_capabilities_has_graphics`` (bool) — True if the
          capability string contains ``graphics`` (or is ``all``).
        - ``nvidia_icd_json_path`` (str or None) — where ``nvidia_icd.json``
          is, or None.
        - ``libnvidia_glvkspirv_found`` (bool) — True if a
          ``libnvidia-glvkspirv.so*`` file is present in any of the
          standard library paths.
        - ``libegl_nvidia_found`` (bool) — True if ``libEGL_nvidia.so*`` is present.
        - ``nvidia_egl_vendor_json_path`` (str or None) — where NVIDIA's GLVND EGL vendor file is, or None.
        - ``nvidia_drm_loaded`` (bool) — True if ``/proc/driver/nvidia``
          exists, meaning the host's NVIDIA kernel module is loaded and
          exposed to the container.
        - ``wsl2`` (bool) — True under Docker Desktop on Windows (WSL2),
          where NVIDIA has no Linux Vulkan driver at all.
        - ``nvidia_driver_version`` (str or None) — parsed from
          ``/proc/driver/nvidia/version`` if available. Surfaced in the
          debug bundle.
    """
    libnvidia_glvkspirv_found = any(glob.glob(pattern) for pattern in _LIBNVIDIA_GLVKSPIRV_GLOBS)
    nvidia_drm_loaded = os.path.exists("/proc/driver/nvidia")
    nvidia_driver_version: str | None = None
    version_path = "/proc/driver/nvidia/version"
    if os.path.exists(version_path):
        try:
            with open(version_path, encoding="utf-8", errors="replace") as fh:
                content = fh.read()
            # Typical line: "NVRM version: NVIDIA UNIX x86_64 Kernel Module  570.133.07  Thu Mar 20 14:50:40 UTC 2025"
            for line in content.splitlines():
                if "NVRM version" in line:
                    parts = line.split()
                    for part in parts:
                        # Match e.g. "570.133.07" or "550.54.15"
                        if "." in part and part.replace(".", "").isdigit():
                            nvidia_driver_version = part
                            break
                    if nvidia_driver_version:
                        break
        except OSError as exc:
            logger.debug("Could not read {}: {}", version_path, exc)

    return {
        "nvidia_capabilities": os.environ.get("NVIDIA_DRIVER_CAPABILITIES"),
        "nvidia_capabilities_has_graphics": vulkan_probe.nvidia_graphics_requested(),
        "nvidia_icd_json_path": vulkan_probe.find_nvidia_icd_json(),
        "libnvidia_glvkspirv_found": libnvidia_glvkspirv_found,
        "libegl_nvidia_found": vulkan_probe.find_libegl_nvidia() is not None,
        "nvidia_egl_vendor_json_path": vulkan_probe.find_nvidia_egl_vendor_json(),
        "nvidia_drm_loaded": nvidia_drm_loaded,
        "nvidia_driver_version": nvidia_driver_version,
        "wsl2": is_wsl2(),
    }


def nvidia_cause(diag: dict[str, Any]) -> str:
    """Which of the six NVIDIA container problems applies.

    Args:
        diag: The container facts (``wsl2``, ``nvidia_capabilities_has_graphics``, ``nvidia_icd_json_path``,
            ``libnvidia_glvkspirv_found``, ``libegl_nvidia_found``).

    Returns:
        ``nvidia_wsl2``, ``nvidia_no_graphics_cap``, ``nvidia_graphics_libs_missing``, ``nvidia_icd_missing``,
        ``nvidia_spirv_missing`` or ``nvidia_loader_rejected`` (everything is in place and the loader still said no).
    """
    # Under WSL2 no capability or mount brings NVIDIA's Linux Vulkan driver (issue #460), so the other causes'
    # fixes (set graphics, find libGLX_nvidia, install the full driver) can't work there.
    if diag["wsl2"]:
        return "nvidia_wsl2"
    if not diag["nvidia_capabilities_has_graphics"]:
        return "nvidia_no_graphics_cap"
    # Nothing from the graphics capability arrived at all (issue #419): the host driver has no graphics part, or its
    # container setup doesn't pass it on. Only the JSON missing while the libraries are there is what nvidia_icd_missing
    # names (and with no other GPU, the probe writes that JSON itself first).
    if (
        diag["nvidia_icd_json_path"] is None
        and not diag["libnvidia_glvkspirv_found"]
        and not diag["libegl_nvidia_found"]
    ):
        return "nvidia_graphics_libs_missing"
    if diag["nvidia_icd_json_path"] is None:
        return "nvidia_icd_missing"
    if not diag["libnvidia_glvkspirv_found"]:
        return "nvidia_spirv_missing"
    return "nvidia_loader_rejected"


def loader_failure_line(debug_buffer: str) -> str | None:
    """The Vulkan loader's last ``failed with error code -N`` line in the captured debug output, if any."""
    lines = [line.strip() for line in (debug_buffer or "").splitlines() if _LOADER_FAILURE_RE.search(line)]
    return lines[-1] if lines else None


def drm_driver_of(node: str) -> str | None:
    """The kernel driver bound to a render node (``i915``, ``amdgpu``, ``radeon``, ...), None when sysfs can't say."""
    link = os.path.realpath(f"/sys/class/drm/{os.path.basename(node)}/device/driver")
    name = os.path.basename(link)
    return None if name == "driver" else name


def read_i915_params(fd: int) -> dict[str, int | None]:
    """Ask the i915 kernel driver for every parameter Mesa's Vulkan driver requires.

    Only for a node bound to i915: other drivers answer every GETPARAM with EINVAL.

    Args:
        fd: An open render node.

    Returns:
        Parameter name to its value, None where the ioctl failed. Includes ``I915_PARAM_HAS_LLC``.
    """
    import fcntl  # POSIX only; an i915 render node never exists on Windows, where the node never gets here

    wanted = [("I915_PARAM_HAS_LLC", I915_PARAM_HAS_LLC)] + [
        (name, number) for name, number, _, _ in I915_REQUIRED_PARAMS
    ]
    params: dict[str, int | None] = {}
    for name, number in wanted:
        value = ctypes.c_int(0)
        request = _GetParam(number, ctypes.pointer(value))
        try:
            fcntl.ioctl(fd, DRM_IOCTL_I915_GETPARAM, request)
        except OSError:
            params[name] = None
        else:
            params[name] = value.value
    return params


class _GetParam(ctypes.Structure):
    """``struct drm_i915_getparam``: the parameter number, then where the kernel writes its value."""

    _fields_ = (("param", ctypes.c_int32), ("value", ctypes.POINTER(ctypes.c_int)))


def missing_i915_features(params: dict[str, int | None]) -> list[tuple[str, str]]:
    """The required i915 features the kernel lacks, as ``(label, since)`` in the order Mesa's list gives them.

    Args:
        params: The result of :func:`read_i915_params`.
    """
    missing = []
    for name, _number, label, since in I915_REQUIRED_PARAMS:
        value = params.get(name)
        if name == "I915_PARAM_MMAP_VERSION":
            # Only needed when the GPU has no shared last-level cache; without LLC the CPU maps through the GTT.
            if params.get("I915_PARAM_HAS_LLC"):
                continue
            absent = not value or value < 1
        else:
            absent = not value
        if absent:
            missing.append((label, since))
    return missing


def _process_identity() -> dict[str, Any]:
    return {"uid": os.getuid(), "gid": os.getgid(), "groups": sorted(os.getgroups())}


def _check_render_node(node: str, vendor: str, loader_line: str | None) -> VulkanCheck:
    """Work out why a GPU behind ``node`` (Intel or AMD) has no hardware Vulkan."""
    label = _VENDOR_LABELS.get(vendor, vendor)
    facts: dict[str, Any] = {"node": node, **_process_identity(), "release": os.uname().release}
    try:
        node_stat = os.stat(node)
    except OSError:
        facts["opened"] = False
        return VulkanCheck(
            False,
            "no_render_node",
            "/dev/dri isn't passed into the container",
            f"{node} doesn't exist inside the container.",
            "Add --device /dev/dri:/dev/dri, then restart.",
            facts,
        )
    try:
        fd = os.open(node, os.O_RDWR)
    except OSError as exc:
        facts["opened"] = False
        facts["errno"] = errno.errorcode.get(exc.errno or 0, str(exc.errno))
        if exc.errno in (errno.EACCES, errno.EPERM):
            gid = node_stat.st_gid
            groups = ", ".join(str(g) for g in facts["groups"]) or "none"
            facts["node_gid"] = gid
            return VulkanCheck(
                False,
                "cant_open",
                f"The app can't open {node}",
                f"Opening {node} failed: {os.strerror(exc.errno)}.",
                f"It belongs to group {gid}; the app runs as {facts['uid']}:{facts['gid']} in groups {groups}. "
                f"Add --group-add {gid} (compose: group_add: ['{gid}']), then restart.",
                facts,
            )
        return _driver_refused(
            label, facts, loader_line, f"Opening {node} failed: {exc.strerror or exc}.", kernel_checked=False
        )
    try:
        facts["opened"] = True
        driver = drm_driver_of(node)
        facts["driver"] = driver
        if driver == "radeon":
            return VulkanCheck(
                False,
                "old_amd_driver",
                "This AMD GPU uses the old radeon driver",
                f"{node} is driven by the radeon kernel driver.",
                "AMD's Vulkan driver needs the amdgpu kernel driver (host setting).",
                facts,
            )
        if driver == "i915":
            params = read_i915_params(fd)
            missing = missing_i915_features(params)
            facts["params"] = params
            facts["missing"] = [label_ for label_, _ in missing]
            if missing:
                features = ", ".join(label_ for label_, _ in missing)
                since = max((since_ for _, since_ in missing), key=_version_key)
                return VulkanCheck(
                    False,
                    "kernel_too_old",
                    "The host's Linux kernel is too old",
                    f"The host runs Linux {facts['release']}. Intel's Vulkan driver needs {features} "
                    f"(Linux {since} or newer).",
                    "Nothing in the container can add it. A host OS update with a newer kernel fixes it; until then "
                    "credits are read on the CPU.",
                    facts,
                )
    finally:
        os.close(fd)
    return _driver_refused(label, facts, loader_line, kernel_checked=driver == "i915")


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _driver_refused(
    label: str, facts: dict[str, Any], loader_line: str | None, why: str = "", *, kernel_checked: bool
) -> VulkanCheck:
    if loader_line:
        facts["loader_line"] = loader_line
        loader_sentence = f"The Vulkan loader reported: {loader_line.rstrip('.')}."
        why = f"{why} {loader_sentence}" if why else loader_sentence
    # Only i915's kernel features are checked; for any other driver the app can't vouch for the kernel.
    fix = "Copy the diagnostic bundle into a GitHub issue."
    if kernel_checked:
        fix = "The host kernel has every feature the app checks for. " + fix
    return VulkanCheck(
        False,
        "driver_refused",
        f"The {label} Vulkan driver refused this GPU",
        why or "Vulkan listed no hardware GPU for it.",
        fix,
        facts,
    )


def _unless_unfinished(check: VulkanCheck, probe: VulkanProbeResult) -> VulkanCheck:
    """``check``, or "the check didn't finish" when only a probe FFmpeg gave no answer to speaks against the GPU.

    A cause found without FFmpeg (no render node, an old kernel, missing NVIDIA files) stands either way.
    """
    blames_driver = check.cause in ("driver_refused", "nvidia_loader_rejected")
    if not probe.failure or not blames_driver or check.facts.get("opened") is False:
        return check
    return VulkanCheck(
        False,
        "check_unfinished",
        "The Vulkan check didn't finish",
        f"FFmpeg {probe.failure}.",
        "This app tries again by itself. To try now, rescan the GPUs. If it keeps happening, copy the diagnostic "
        "bundle into a GitHub issue.",
        check.facts,
    )


def _device_vendor(device: str) -> str | None:
    lowered = device.lower().lstrip()
    if lowered.startswith("intel"):
        return "INTEL"
    if lowered.startswith(("amd", "radeon")):
        return "AMD"
    if is_nvidia_vulkan_device(device):
        return "NVIDIA"
    return None


def _check_nvidia() -> VulkanCheck:
    """Why an NVIDIA GPU has no hardware Vulkan, from what is in the container."""
    cause = nvidia_cause(diagnose_nvidia_environment())
    title, why, fix = _NVIDIA_CHECKS[cause]
    return VulkanCheck(False, cause, title, why, fix, {})


def _nvidia_check_beside(other: str) -> VulkanCheck:
    """:func:`_check_nvidia` where Vulkan runs on an ``other`` (Intel or AMD) GPU, which does the Profile 5 work."""
    check = _check_nvidia()
    return replace(check, why=f"{check.why} Vulkan found only the {other} GPU.", facts={"other_gpu": other})


def check_gpus(
    gpus: list[dict[str, Any]],
    probe: VulkanProbeResult,
    *,
    ffmpeg_has_vulkan: bool = True,
    debug_buffer: str = "",
) -> list[VulkanCheck | None]:
    """Decide, per GPU, whether it can use Vulkan and if not why.

    Args:
        gpus: The detected GPUs (``type``, ``name``, ``device``, ``status``).
        probe: The cached Vulkan probe result.
        ffmpeg_has_vulkan: Whether this FFmpeg build has Vulkan at all.
        debug_buffer: The loader's debug capture, for its own failing line.

    Returns:
        One entry per GPU, in order. None where nothing is known about that GPU: when the probe found hardware, every
        GPU of another vendor, except an NVIDIA GPU next to a working Intel or AMD one. The probe tries NVIDIA's driver
        before it settles for another vendor's, so that one is known to have failed.
    """
    if probe.device is not None and not probe.is_software:
        ready_vendor = _device_vendor(probe.device)
        ready = VulkanCheck(True, "ready", "Vulkan ready", probe.device, "", {})
        by_vendor = {ready_vendor: ready}
        other = _VENDOR_LABELS.get(ready_vendor or "")
        if other and any(gpu.get("type") == ready_vendor for gpu in gpus):
            by_vendor["NVIDIA"] = _nvidia_check_beside(other)
        return [by_vendor.get(gpu.get("type")) for gpu in gpus]
    loader_line = loader_failure_line(debug_buffer)
    checks: list[VulkanCheck | None] = []
    for gpu in gpus:
        vendor = gpu.get("type")
        if vendor not in VULKAN_WEBGPU_VENDORS:
            checks.append(None)
        elif not ffmpeg_has_vulkan:
            checks.append(
                VulkanCheck(
                    False,
                    "no_vulkan_in_ffmpeg",
                    "This FFmpeg has no Vulkan",
                    "The FFmpeg in this container was built without Vulkan support.",
                    "This is a problem with the container image. Please report it on GitHub.",
                    {},
                )
            )
        elif vendor == "NVIDIA":
            checks.append(_unless_unfinished(_check_nvidia(), probe))
        else:
            checks.append(_unless_unfinished(_check_render_node(gpu.get("device") or "", vendor, loader_line), probe))
    return checks


_cache_lock = threading.Lock()
_cache: dict[tuple, list[VulkanCheck | None]] = {}
# One compute at a time: the probe behind it can take seconds, and two callers shouldn't both run it.
_compute_lock = threading.Lock()
# Bumped by a clear, so a compute that began before it doesn't store an answer the clear meant to drop.
_generation = 0


def clear_vulkan_check_cache() -> None:
    """Forget the per-GPU checks, and make a Vulkan probe that got no answer due now (a GPU re-scan calls this)."""
    global _generation
    retry_unanswered_vulkan_probe()
    with _cache_lock:
        _cache.clear()
        _generation += 1


def get_vulkan_checks(gpus: list[dict[str, Any]]) -> list[VulkanCheck | None]:
    """The cached per-GPU Vulkan checks for these GPUs (see :func:`check_gpus`).

    Cached per (probe device, GPU device list) since the container's devices and kernel don't change while it runs. An
    unfinished check isn't cached.
    """
    from .ffmpeg_capabilities import FFmpegNoAnswerError, is_hwaccel_available

    probe = get_vulkan_device_info()
    key = (probe.device, tuple((gpu.get("type"), gpu.get("device")) for gpu in gpus))
    with _cache_lock:
        cached = _cache.get(key)
    if cached is not None:
        return cached
    with _compute_lock:
        with _cache_lock:
            cached = _cache.get(key)
            generation = _generation
        if cached is not None:
            return cached
        ffmpeg_has_vulkan = True
        if probe.device is None and not probe.failure:
            try:
                ffmpeg_has_vulkan = is_hwaccel_available("vulkan")
            except FFmpegNoAnswerError as exc:
                probe = replace(probe, failure=str(exc))
        checks = check_gpus(
            gpus,
            probe,
            ffmpeg_has_vulkan=ffmpeg_has_vulkan,
            debug_buffer=get_vulkan_debug_buffer(),
        )
        with _cache_lock:
            if generation == _generation and not probe.failure:
                _cache[key] = checks
    return checks


def shown_check(gpu: dict[str, Any], check: VulkanCheck | None) -> dict[str, Any] | None:
    """A GPU's check as the web pages read it, here and from a node: ``to_dict()`` plus ``dv5_needs_vulkan``, whether
    Profile 5 on that GPU needs this GPU's own Vulkan. None where there is no check."""
    from .vulkan_probe import dv5_needs_vulkan

    if not check:
        return None
    # With another GPU running Vulkan, Profile 5 is tone-mapped there, so only credits text misses it.
    return {**check.to_dict(), "dv5_needs_vulkan": dv5_needs_vulkan(gpu) and "other_gpu" not in check.facts}


def startup_warning(gpu: dict[str, Any], check: VulkanCheck) -> str:
    """The one-line startup WARNING for a GPU that can't use Vulkan."""
    from .ffmpeg_capabilities import dv5_uses_cuda
    from .vulkan_probe import dv5_needs_vulkan

    effects = []
    if gpu.get("type") in VULKAN_WEBGPU_VENDORS:
        effects.append("credits text is read on the CPU (just as accurate, slower)")
    if "other_gpu" in check.facts:
        pass  # Profile 5 is tone-mapped, on CUDA or on the other GPU's Vulkan.
    elif dv5_uses_cuda(gpu.get("type")):
        effects.append(
            "Dolby Vision Profile 5 is tone-mapped with CUDA, without a Vulkan retry if that fails for a file"
        )
    elif dv5_needs_vulkan(gpu):
        effects.append("Dolby Vision Profile 5 thumbnails get a green and purple tint")
    return (
        f"Vulkan: {gpu.get('name')} ({gpu.get('device')}) can't use Vulkan: {check.title}. {check.why} "
        f"Effect: {' and '.join(effects)}; previews still use the GPU. {check.fix}"
    )


def log_vulkan_warnings(gpus: list[dict[str, Any]]) -> None:
    """Log one WARNING per GPU that can't use Vulkan, and once which Dolby Vision Profile 5 path NVIDIA GPUs take.
    An unfinished check is left out: the probe has already said so. Never raises: it only informs."""
    from .ffmpeg_capabilities import log_nvidia_dv5_path

    try:
        log_nvidia_dv5_path(gpus)
    except Exception as exc:  # A log line must never stop startup.
        logger.debug("Couldn't check which Dolby Vision path NVIDIA takes: {}", exc)
    try:
        for gpu, check in zip(gpus, get_vulkan_checks(gpus), strict=True):
            if check is not None and not check.ok and check.cause != "check_unfinished":
                logger.warning(startup_warning(gpu, check))
    except Exception as exc:  # A log line must never stop startup.
        logger.debug("Couldn't check why Vulkan is unavailable: {}", exc)
