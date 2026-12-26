"""Find the Vulkan device FFmpeg's libplacebo would use, retrying with NVIDIA-specific fixes when it isn't NVIDIA's.

:func:`get_vulkan_device_info` answers with a :class:`VulkanProbeResult`, cached for the life of the process together
with the environment variables FFmpeg needs to reach that device (:func:`get_vulkan_env_overrides`) and, when no fix
worked, the Vulkan loader's trace (:func:`get_vulkan_debug_buffer`). :func:`_probe_vulkan_device` lists the strategies.

The probe's names are re-exported from :mod:`media_preview_generator.gpu`; tests patch the private helpers here.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass

from loguru import logger

from .. import utils
from ..subprocesses import bounded_process
from ..utils import is_node_mode, scratch_dir
from .enumeration import NVIDIA_CONTROL_NODE, is_wsl2
from .ffmpeg_capabilities import (
    FFmpegNoAnswerError,
    dv5_uses_cuda,
    ffmpeg_binary,
    ffmpeg_has_tonemap_cuda_dovi,
    is_hwaccel_available,
    no_answer_wait_s,
)

_VULKAN_DEVICE_CACHE: str | None = None
_VULKAN_DEVICE_PROBED: bool = False
_VULKAN_ENV_OVERRIDES: dict = {}
_VULKAN_DEBUG_BUFFER: str = ""
# Whether the probe that filled the debug buffer had NVIDIA-specific fixes to try.
_VULKAN_TRIED_NVIDIA_FIXES: bool = False
# Why FFmpeg gave the last probe no answer; empty before the first probe and once one was answered. The next probe is
# due at _VULKAN_RETRY_AT, after the wait for that many unanswered ones in a row (the last wait repeats).
_VULKAN_FAILURE: str = ""
_VULKAN_FAILURES: int = 0
_VULKAN_RETRY_AT: float = 0.0
_VULKAN_PROBE_TIMEOUT_S = 10
_monotonic = time.monotonic
# Concurrent first callers (FFmpeg workers on the DV5 path) must not each run the multi-second probe.
_VULKAN_PROBE_LOCK = threading.Lock()

# What users see without hardware Vulkan: the DV5 path skips libplacebo and
# extracts frames with no tone mapping (see processing/generator.py), so the
# thumbnails keep normal brightness but get a green and purple tint. Shared by
# every log line below so they can't drift.
DV5_NO_VULKAN_EFFECT = (
    "Dolby Vision Profile 5 thumbnails that need Vulkan (those made on the CPU and by some GPUs) will have the wrong "
    "colors, a green and purple tint (no tone mapping). Intel GPUs tone-map them without it, and everything else "
    "(regular previews, HDR10, other Dolby Vision) is unaffected."
)
# The same for a container whose only GPUs are NVIDIA and whose FFmpeg has tonemap_cuda: on the GPU, Profile 5 doesn't
# need Vulkan, only its retry does. The CPU still does.
DV5_NO_VULKAN_EFFECT_CUDA = (
    "The NVIDIA GPU tone-maps Dolby Vision Profile 5 with CUDA, without a Vulkan retry if that fails for a file. "
    "Profile 5 thumbnails made on the CPU get a green and purple tint. Credits text is read on the CPU."
)


# Where the steps for a host whose NVIDIA graphics files don't reach the container live (issue #419).
NVIDIA_GRAPHICS_FILES_DOCS = (
    "https://mediapreviewgenerator.dev/hdr-dolby-vision-thumbnails/#nvidia-graphics-files-missing-from-the-container"
)

# NVIDIA ships no Linux Vulkan driver for WSL2; Mesa's Dozen driver reaches the GPU through Direct3D 12 (issue #460).
NVIDIA_WSL2_DOCS = "https://mediapreviewgenerator.dev/hdr-dolby-vision-thumbnails/#nvidia-on-windows-wsl2"
NVIDIA_WSL2_FIX = (
    "on Windows (WSL2), NVIDIA has no Vulkan driver for Linux containers: add Mesa's Dozen driver to the image as "
    f"{NVIDIA_WSL2_DOCS} shows"
)
# Under WSL2 with tonemap_cuda, Dozen only gives credits text the GPU: its hwupload can't take Dolby Vision's frames.
NVIDIA_WSL2_CREDITS_FIX = (
    f"To read credits text on the GPU, add Mesa's Dozen Vulkan driver to the image as {NVIDIA_WSL2_DOCS} shows."
)

# What tells dv5_no_vulkan_fix which GPUs the container has.
_RENDER_NODES_GLOB = "/dev/dri/renderD*"
# The NVIDIA runtime (or --gpus all) mounts nvidia-smi in with the driver; the image ships none of its own.
_NVIDIA_SMI = "nvidia-smi"


def nvidia_graphics_requested() -> bool:
    """Whether ``NVIDIA_DRIVER_CAPABILITIES`` asks for the ``graphics`` capability (by name or with ``all``)."""
    caps = os.environ.get("NVIDIA_DRIVER_CAPABILITIES", "").lower()
    return caps == "all" or "graphics" in caps


def _nvidia_graphics_files_all_missing() -> bool:
    """Whether NVIDIA_DRIVER_CAPABILITIES asked for graphics and not one NVIDIA graphics driver file arrived."""
    from .vulkan_check import diagnose_nvidia_environment, nvidia_cause  # vulkan_check imports this module

    return nvidia_cause(diagnose_nvidia_environment()) == "nvidia_graphics_libs_missing"


def _nvidia_only_container() -> bool:
    """Whether the container's only GPUs are NVIDIA: WSL2 (where only NVIDIA works), or NVIDIA's control node and no
    render node. An NVIDIA container that also has render nodes counts as mixed, so it keeps the Vulkan wording."""
    return is_wsl2() or (os.path.exists(NVIDIA_CONTROL_NODE) and not glob.glob(_RENDER_NODES_GLOB))


def dv5_uses_cuda_here() -> bool:
    """Whether every GPU in this container gets Dolby Vision Profile 5 from ``tonemap_cuda``, so lacks Vulkan only for
    the retry and credits text."""
    return _nvidia_only_container() and ffmpeg_has_tonemap_cuda_dovi()


def dv5_uses_intel_opencl(gpu_type: str | None, device: str | None) -> bool:
    """Whether Dolby Vision Profile 5 on this GPU is tone-mapped with VAAPI and ``tonemap_opencl``: Intel on a
    ``/dev/dri`` render node."""
    return gpu_type == "INTEL" and str(device or "").startswith("/dev/dri/")


def dv5_needs_vulkan(gpu: dict) -> bool:
    """Whether this GPU tone-maps Dolby Vision Profile 5 on Vulkan.

    Intel on a ``/dev/dri`` render node uses VAAPI with ``tonemap_opencl``, and NVIDIA with ``tonemap_cuda`` uses CUDA;
    neither opens a Vulkan device.

    Args:
        gpu: A detected GPU, with its ``type`` and ``device``.
    """
    if dv5_uses_intel_opencl(gpu.get("type"), gpu.get("device")):
        return False
    return not dv5_uses_cuda(gpu.get("type"))


def dv5_no_vulkan_effect() -> str:
    """What missing hardware Vulkan does to Dolby Vision Profile 5 in this container, for the probe's log lines."""
    return DV5_NO_VULKAN_EFFECT_CUDA if dv5_uses_cuda_here() else DV5_NO_VULKAN_EFFECT


def dv5_no_vulkan_fix() -> str:
    """How to give this container a hardware Vulkan driver, without telling it to set what it already has.

    With ``graphics`` (or ``all``) already asked for and no nvidia-smi, the NVIDIA driver never reached the container
    at all (``/dev/nvidia*`` passed as devices without the NVIDIA runtime or ``--gpus all``). When the driver *was*
    mounted (nvidia-smi is there) and still brought none of its graphics files, the host either has none or doesn't
    pass them on (issue #419), so the host check is named; any other NVIDIA cause is left to the per-GPU check (on a
    host with no other GPU, a missing ``nvidia_icd.json`` alone the probe fixes itself). The NVIDIA step is only given
    with an NVIDIA GPU in the container (or no GPU at all), and passing /dev/dri only when it has no render node: an
    Intel or AMD GPU that is already there and still has no Vulkan has a cause the per-GPU check names
    (``gpu.vulkan_check``), such as a host kernel too old (issue #408). Under WSL2 none of that applies: only NVIDIA
    works there, its capabilities and graphics files never bring Vulkan, and /dev/dri isn't a real GPU, so the one step
    is Mesa's Dozen driver (issue #460).

    Returns:
        The steps, or "" when there are none to give.
    """
    if is_wsl2():
        return NVIDIA_WSL2_CREDITS_FIX if ffmpeg_has_tonemap_cuda_dovi() else f"To fix: {NVIDIA_WSL2_FIX}."
    has_render_node = bool(glob.glob(_RENDER_NODES_GLOB))
    steps = []
    if os.path.exists(NVIDIA_CONTROL_NODE) or not has_render_node:
        if nvidia_graphics_requested():
            if not shutil.which(_NVIDIA_SMI):
                steps.append(
                    "on NVIDIA, the NVIDIA driver isn't in the container: start it with the NVIDIA runtime (Docker "
                    "Compose: runtime: nvidia; docker run: --runtime=nvidia or --gpus all) and restart"
                )
            elif _nvidia_graphics_files_all_missing():
                steps.append(
                    "on NVIDIA, the container got the CUDA driver but none of NVIDIA's graphics driver files: if the "
                    "host has them (find / -xdev -name 'libGLX_nvidia.so*'), mount them in as "
                    f"{NVIDIA_GRAPHICS_FILES_DOCS} shows; if it has none, install the host's full NVIDIA driver"
                )
        else:
            steps.append("on NVIDIA, set NVIDIA_DRIVER_CAPABILITIES=all (adds the 'graphics' capability) and restart")
    if not has_render_node:
        steps.append("on Intel/AMD, pass /dev/dri into the container so it can use a hardware Vulkan driver")
    return f"To fix: {'; '.join(steps)}." if steps else ""


def _sentences(*parts: str) -> str:
    """The non-empty parts, one space apart."""
    return " ".join(part for part in parts if part)


# A node has no dashboard and its diagnostic bundle isn't shown anywhere; its console has the loader's lines at DEBUG.
_NODE_VULKAN_HELP = (
    "The dashboard's Nodes page says why this node's GPU can't use Vulkan; for more help, file a GitHub issue with "
    "this node's console output taken at LOG_LEVEL=DEBUG (docker logs, or the node's log files on a Mac)."
)

_DASHBOARD_VULKAN_HELP = (
    "Settings → Processing options → GPU device tuning says why "
    "each GPU can't use Vulkan and has a 'Copy diagnostic bundle' button for a GitHub issue."
)

# Candidate paths the Vulkan loader searches for the NVIDIA ICD JSON. The
# nvidia-container-toolkit mounts it at /etc/vulkan/icd.d/, but older
# loaders and some distributions only look under /usr/share/vulkan/icd.d/
# (see nvidia-container-toolkit issue #1392). The retry strategy below
# tries each path in order.
_NVIDIA_ICD_JSON_PATHS = (
    "/etc/vulkan/icd.d/nvidia_icd.json",
    "/usr/share/vulkan/icd.d/nvidia_icd.json",
)

# Candidate paths for the GLVND NVIDIA EGL vendor config. nvidia-container-
# toolkit injects this at ``/usr/share/glvnd/egl_vendor.d/10_nvidia.json``
# when the ``graphics`` driver capability is declared; it tells the GLVND
# libEGL dispatcher which vendor library (``libEGL_nvidia.so.0``) to use.
#
# WHY THIS MATTERS for the DV5 Vulkan path:
# NVIDIA's libGLX_nvidia.so.0 is both a GLX backend AND the Vulkan ICD.
# During Vulkan ICD initialisation, its constructor dlopens ``libEGL.so.1``
# for an internal EGL capability probe. On the linuxserver/ffmpeg base
# image, libEGL.so.1 is GLVND's dispatcher (not NVIDIA's own EGL), so the
# probe goes through GLVND's vendor selection. If GLVND has no vendor hint,
# it picks whichever vendor file is first on disk — which on this image is
# Mesa's, not NVIDIA's. The EGL probe then returns a degraded context,
# NVIDIA's ICD silently marks itself unusable, and
# ``vk_icdGetInstanceProcAddr(NULL, "vkCreateInstance")`` returns NULL.
# Result: ``VK_ERROR_INCOMPATIBLE_DRIVER`` and a llvmpipe fallback.
#
# Setting ``__EGL_VENDOR_LIBRARY_FILENAMES=<path-to-10_nvidia.json>`` tells
# GLVND to use the NVIDIA vendor directly, the EGL probe succeeds, and
# libGLX_nvidia's Vulkan ICD wakes up. This is the Strategy-2 fix.
_NVIDIA_EGL_VENDOR_JSON_PATHS = (
    "/usr/share/glvnd/egl_vendor.d/10_nvidia.json",
    "/etc/glvnd/egl_vendor.d/10_nvidia.json",
)

# Cap on the size of the VK_LOADER_DEBUG=all capture buffer. One run of
# the diagnostic probe is typically 5–15 KB of loader trace; 20 KB is a
# comfortable upper bound that still fits in a GitHub issue comment.
_VULKAN_DEBUG_BUFFER_CAP = 20_000


def _vulkan_help() -> str:
    """Where to look for more about a GPU without Vulkan, on this dashboard or node."""
    return _NODE_VULKAN_HELP if is_node_mode() else _DASHBOARD_VULKAN_HELP


def _is_software_vulkan_device(device: str | None) -> bool:
    """Return True if ``device`` is a software rasterizer (llvmpipe/lavapipe)."""
    if not device:
        return False
    d = device.lower()
    return "llvmpipe" in d or "software" in d or "lavapipe" in d


@dataclass(frozen=True)
class VulkanProbeResult:
    """What :func:`get_vulkan_device_info` found.

    Attributes:
        device:      The Vulkan device description string FFmpeg
                     selected (e.g. ``"NVIDIA TITAN RTX (discrete)
                     (0x1e02)"``), or ``None`` if Vulkan is
                     unavailable in the container.
        is_software: True when the selected device is a software
                     rasteriser (``llvmpipe`` / ``lavapipe``). DV5 files
                     then skip libplacebo (which would paint a green
                     overlay there) and use the DV-safe fps+scale chain,
                     so their thumbnails get a green and purple tint.
        failure:     Why FFmpeg gave the probe no answer (completes a
                     sentence that starts with "FFmpeg"); empty when it
                     gave one. ``device`` is then None for now only:
                     the probe is tried again.
    """

    device: str | None
    is_software: bool
    failure: str = ""


# Substrings that identify an NVIDIA GPU in FFmpeg's Vulkan device listing.
# Older proprietary drivers print just the marketing name ("Quadro P4000",
# "GeForce RTX 3080"); newer ones include the "NVIDIA" prefix.  We match
# any of these brand strings so both cases are recognised.  None of these
# collide with Intel ("Intel(R) Graphics...") or AMD ("AMD Radeon...") or
# software ("llvmpipe", "lavapipe") device names.
_NVIDIA_DEVICE_NAME_HINTS = (
    "nvidia",
    "geforce",
    "quadro",
    "tesla",
    "titan",
    "rtx",
    "gtx",
)

# Explicit non-NVIDIA prefixes.  If a Vulkan device name starts with one of
# these, we never classify it as NVIDIA even if a brand hint like "titan"
# appears downstream (e.g. a hypothetical "Intel Titan IP Extreme" SKU).
# FFmpeg always prefixes the Intel Mesa driver's device names with
# "Intel(R)" and the AMD Mesa driver with "AMD " (plus llvmpipe /
# lavapipe for software).  These prefixes are derived from
# ``VkPhysicalDeviceProperties::deviceName`` which the drivers set
# themselves, so the prefix is stable.
_NON_NVIDIA_VENDOR_PREFIXES = (
    "intel",
    "amd ",
    "amd radeon",
    "radeon",
    "llvmpipe",
    "lavapipe",
    "apple",
    "swiftshader",
)


def is_nvidia_vulkan_device(device: str | None) -> bool:
    """Return True if ``device`` is an NVIDIA GPU.

    Uses a two-step check to guard against hypothetical brand-string
    collisions with other vendors (e.g. a future Intel "Titan" SKU):

    1. Reject explicit non-NVIDIA prefixes ("Intel(R)", "AMD Radeon",
       "llvmpipe", etc.).  These come straight from each vendor's
       Vulkan driver and are stable across driver versions.
    2. Then accept any of the NVIDIA brand substrings ("nvidia",
       "geforce", "rtx", ...).
    """
    if not device:
        return False
    d = device.lower().lstrip()
    for prefix in _NON_NVIDIA_VENDOR_PREFIXES:
        if d.startswith(prefix):
            return False
    return any(hint in d for hint in _NVIDIA_DEVICE_NAME_HINTS)


def _first_existing(paths: Iterable[str]) -> str | None:
    """The first of ``paths`` that exists, or None."""
    return next((path for path in paths if os.path.exists(path)), None)


def _first_match(patterns: Iterable[str]) -> str | None:
    """The first file matching one of the glob ``patterns``, tried in order, or None."""
    return next((match for pattern in patterns for match in glob.glob(pattern)), None)


def find_nvidia_icd_json() -> str | None:
    """Return the path to ``nvidia_icd.json`` if present at a standard location.

    Checks both the nvidia-container-toolkit mount path
    (``/etc/vulkan/icd.d/``) and the loader's legacy search path
    (``/usr/share/vulkan/icd.d/``). Returns the first match or None.
    """
    return _first_existing(_NVIDIA_ICD_JSON_PATHS)


def find_nvidia_egl_vendor_json() -> str | None:
    """Return the path to the GLVND NVIDIA EGL vendor JSON if present.

    Checks both the nvidia-container-toolkit mount path
    (``/usr/share/glvnd/egl_vendor.d/``) and the per-host override
    (``/etc/glvnd/egl_vendor.d/``). Returns the first match or None.
    """
    return _first_existing(_NVIDIA_EGL_VENDOR_JSON_PATHS)


# Glob patterns for ``libEGL_nvidia.so*``. nvidia-container-toolkit mounts
# this library when the ``graphics`` driver capability is declared, and
# Strategy 2c (below) needs to know whether it's present before trying to
# route GLVND's libEGL lookup at it. If it isn't mounted, synthesising a
# ``10_nvidia.json`` that points at ``libEGL_nvidia.so.0`` is a dead end.
_LIBEGL_NVIDIA_GLOBS = (
    "/usr/lib/x86_64-linux-gnu/libEGL_nvidia.so*",
    "/usr/lib/aarch64-linux-gnu/libEGL_nvidia.so*",
    "/usr/lib/libEGL_nvidia.so*",
    "/usr/lib64/libEGL_nvidia.so*",
)


def find_libegl_nvidia() -> str | None:
    """Return the first path to ``libEGL_nvidia.so*`` if the library is present.

    Searches the standard Debian multiarch paths plus the classic
    ``/usr/lib`` / ``/usr/lib64`` fallbacks that nvidia-container-toolkit
    uses when mounting the ``graphics`` capability.  Returns the first
    match or None.  Used by :func:`_probe_vulkan_device` Strategy 2c to
    decide whether synthesising a GLVND vendor JSON is useful: if the
    library is absent, GLVND would route to a file that doesn't exist
    and the fix would no-op.
    """
    return _first_match(_LIBEGL_NVIDIA_GLOBS)


# Glob patterns for ``libGLX_nvidia.so*``, NVIDIA's Vulkan driver itself (nvidia_icd.json only points the loader at
# it). Strategy 2d writes that JSON when the library arrived without it.
_LIBGLX_NVIDIA_GLOBS = (
    "/usr/lib/x86_64-linux-gnu/libGLX_nvidia.so*",
    "/usr/lib/aarch64-linux-gnu/libGLX_nvidia.so*",
    "/usr/lib/libGLX_nvidia.so*",
    "/usr/lib64/libGLX_nvidia.so*",
)


def _find_libglx_nvidia() -> str | None:
    """Return the first path to ``libGLX_nvidia.so*`` if the library is present, else None."""
    return _first_match(_LIBGLX_NVIDIA_GLOBS)


def _write_scratch_json(filename: str, payload: dict) -> str | None:
    """Write ``payload`` to ``filename`` in the scratch folder and return its path, or None when it can't be written."""
    path = os.path.join(scratch_dir(), filename)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
    except OSError as exc:
        logger.debug("Vulkan probe: could not write {}: {}", path, exc)
        return None
    return path


def _run_vulkan_probe(
    env_overrides: dict | None = None,
) -> tuple[str | None, str]:
    """Run a single Vulkan init probe and return ``(device, full_stderr)``.

    Runs a trivial FFmpeg command with ``-init_hw_device vulkan=vk`` at
    ``-loglevel debug`` and parses the ``Device N selected:`` line emitted
    by FFmpeg's Vulkan hwcontext. Returns the parsed device name (or None
    on miss/failure) and the full stderr for optional downstream use
    (e.g. a ``VK_LOADER_DEBUG=all`` diagnostic capture).

    Args:
        env_overrides: Optional env vars to merge into the subprocess
            environment. The retry strategies use them to choose the
            driver and the EGL vendor, and to turn on ``VK_LOADER_DEBUG=all``.

    Raises:
        FFmpegNoAnswerError: FFmpeg timed out, didn't start or printed nothing.
    """
    cmd = [
        ffmpeg_binary(),
        "-loglevel",
        "debug",
        "-init_hw_device",
        "vulkan=vk",
        "-f",
        "lavfi",
        "-i",
        "nullsrc",
        "-frames:v",
        "1",
        "-f",
        "null",
        "-",
    ]
    env = None
    if env_overrides:
        env = os.environ.copy()
        env.update(env_overrides)
    logger.debug(
        "Vulkan probe: running {}{}",
        " ".join(cmd),
        f" with env overrides {env_overrides}" if env_overrides else "",
    )
    try:
        result = bounded_process.run_bounded(
            cmd,
            text=True,
            # The loader's trace holds file and driver names in any encoding.
            encoding="utf-8",
            errors="replace",
            timeout=_VULKAN_PROBE_TIMEOUT_S,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFmpegNoAnswerError(f"didn't answer within {_VULKAN_PROBE_TIMEOUT_S} seconds") from exc
    except OSError as exc:
        raise FFmpegNoAnswerError(f"couldn't start: {exc}") from exc
    stderr = result.stderr or ""
    if not stderr.strip():
        # At debug level FFmpeg always prints something, so it died before it looked for a device.
        raise FFmpegNoAnswerError(f"exited with code {result.returncode} and printed nothing")
    for line in stderr.splitlines():
        # Matches e.g. "[Vulkan @ 0x...] Device 0 selected: Intel(R) Graphics (RPL-S) (integrated) (0xa780)"
        # or         "[Vulkan @ 0x...] Device 0 selected: llvmpipe (LLVM 18.1.3, 256 bits) (software) (0x0)"
        if "Device" in line and "selected:" in line:
            return line.split("selected:", 1)[1].strip(), stderr
    return None, stderr


def _probe_vulkan_device() -> str | None:
    """Return the Vulkan device libplacebo will use, trying these strategies in turn until one gives hardware.

    **Strategy 1**: the loader picks a driver with the inherited environment. This is all a correctly set up host needs.
    A hardware device that isn't NVIDIA's is taken only when there is no ``nvidia_icd.json``; the retries below are
    for NVIDIA.

    **Strategy 2**: point GLVND at NVIDIA's EGL vendor file with ``__EGL_VENDOR_LIBRARY_FILENAMES`` (see
    :data:`_NVIDIA_EGL_VENDOR_JSON_PATHS` for why NVIDIA's Vulkan driver needs it).

    **Strategy 2c**: no EGL vendor file but ``libEGL_nvidia.so`` is there: write the file and retry as in Strategy 2.

    **Strategy 2d**: no ``nvidia_icd.json`` but ``libGLX_nvidia.so`` (the driver it points at) is there, as under
    ``--gpus all`` without the NVIDIA runtime: write that file and retry with ``VK_DRIVER_FILES`` at it, plus the EGL
    vendor file.

    **Strategy 2b**: force ``VK_DRIVER_FILES`` at the ``nvidia_icd.json`` there is, with the EGL vendor file when there
    is one (some toolkit releases bring the first without the second, nvidia-container-toolkit#1559).

    **Strategy 3**: run once more with ``VK_LOADER_DEBUG=all`` and keep the output for a bug report. It only captures
    the trace; no device is taken from it.

    The environment variables of the strategy that worked are kept for FFmpeg (:func:`get_vulkan_env_overrides`).

    Returns:
        The device of the strategy that worked, else what Strategy 1 found (a software renderer, or hardware that isn't
        NVIDIA's), or ``None`` when there is no Vulkan device.

    Raises:
        FFmpegNoAnswerError: FFmpeg didn't say whether it has Vulkan, or
            no hardware device was found and at least one try got no answer.
    """
    global _VULKAN_ENV_OVERRIDES, _VULKAN_DEBUG_BUFFER, _VULKAN_TRIED_NVIDIA_FIXES

    if not is_hwaccel_available("vulkan"):
        # DEBUG only: get_vulkan_device_info() logs the user-facing line.
        logger.debug("Vulkan probe: FFmpeg was built without Vulkan hwaccel support. {}", dv5_no_vulkan_effect())
        return None

    unanswered: list[FFmpegNoAnswerError] = []

    def _try_probe(env_overrides: dict | None = None) -> str | None:
        try:
            return _run_vulkan_probe(env_overrides)[0]
        except FFmpegNoAnswerError as exc:
            unanswered.append(exc)
            return None

    # Strategy 1: default probe.
    device = _try_probe()

    # Fast-path short-circuit for the overwhelmingly common case:
    # strategy 1 returned NVIDIA or a non-NVIDIA hardware device and
    # there's no NVIDIA ICD JSON on the system to even consider.
    # Only touch the file-discovery helpers when we actually need
    # them for the dual-GPU fall-through decision below.
    if device and not _is_software_vulkan_device(device):
        # On dual-GPU hosts where the Vulkan loader enumerates Intel
        # ANV first (common under --runtime=nvidia: Mesa's Intel ICD is
        # cheap to load, NVIDIA's is gated behind a working EGL init),
        # strategy 1 returns Intel even though NVIDIA Vulkan is fully
        # functional once VK_DRIVER_FILES + __EGL_VENDOR_LIBRARY_FILENAMES
        # are set together (strategy 2b below).  Accepting Intel here
        # routes NVIDIA-worker libplacebo work onto the Intel iGPU,
        # stealing cycles from Intel workers and dropping NVIDIA DV5
        # speed ~40% from the cross-GPU frame shuttle.  So when the
        # NVIDIA ICD is present but strategy 1 didn't select NVIDIA,
        # fall through to the NVIDIA-specific retries.
        if is_nvidia_vulkan_device(device) or find_nvidia_icd_json() is None:
            logger.debug("Vulkan probe: FFmpeg selected hardware device: {}", device)
            return device
        logger.debug(
            "Vulkan probe: selected {!r} but NVIDIA ICD is also present; falling through to NVIDIA-specific retries to avoid cross-GPU libplacebo on NVIDIA workers.",
            device,
        )
    elif device:
        logger.debug("Vulkan probe: got software device {!r}; will attempt NVIDIA-specific retries", device)
    else:
        logger.debug("Vulkan probe: no 'Device N selected:' line; will attempt NVIDIA-specific retries")

    nvidia_egl_vendor = find_nvidia_egl_vendor_json()
    nvidia_icd = find_nvidia_icd_json()

    # When NVIDIA ICD is present, strategies 2 and 2c should only
    # consider a retry a "success" if it actually returned NVIDIA.  On
    # dual-GPU hosts the EGL-only retry can still return Intel (Mesa
    # enumerates first); if we accept it here we miss strategy 2b which
    # is the combination that actually gets NVIDIA.
    require_nvidia = nvidia_icd is not None

    def _retry_is_useful(retry_device: str | None) -> bool:
        if not retry_device or _is_software_vulkan_device(retry_device):
            return False
        if require_nvidia and not is_nvidia_vulkan_device(retry_device):
            return False
        return True

    # Strategy 2: point GLVND at NVIDIA's EGL vendor via
    # __EGL_VENDOR_LIBRARY_FILENAMES. This is the verified fix for the
    # linuxserver/ffmpeg + NVIDIA case — see the doc comment on
    # _NVIDIA_EGL_VENDOR_JSON_PATHS above.  Unlike Strategy 2b below,
    # Strategy 2 does NOT set VK_DRIVER_FILES — it leaves the Vulkan
    # loader free to enumerate all ICDs, which is a gentler fix that
    # still permits Mesa fallback on hosts where NVIDIA Vulkan breaks
    # mid-run.  _retry_is_useful() on dual-GPU hosts with an NVIDIA ICD
    # present filters out non-NVIDIA hits so we still fall through to
    # Strategy 2b in that case.
    if nvidia_egl_vendor:
        logger.debug("Vulkan probe: forcing __EGL_VENDOR_LIBRARY_FILENAMES={}", nvidia_egl_vendor)
        retry_env = {"__EGL_VENDOR_LIBRARY_FILENAMES": nvidia_egl_vendor}
        retry_device = _try_probe(retry_env)
        if _retry_is_useful(retry_device):
            logger.debug(
                "Vulkan probe: success with {!r} via __EGL_VENDOR_LIBRARY_FILENAMES={}",
                retry_device,
                nvidia_egl_vendor,
            )
            _VULKAN_ENV_OVERRIDES = dict(retry_env)
            return retry_device
        logger.debug(
            "Vulkan probe: forcing __EGL_VENDOR_LIBRARY_FILENAMES={} still returned {!r}; trying another method.",
            nvidia_egl_vendor,
            retry_device,
        )
    else:
        logger.debug(
            "Vulkan probe: no NVIDIA GLVND EGL vendor JSON found at {}; skipping this method.",
            _NVIDIA_EGL_VENDOR_JSON_PATHS,
        )

    # Strategy 2c: synthesise a GLVND NVIDIA EGL vendor JSON into a
    # temp file when one doesn't exist on disk AND ``libEGL_nvidia.so``
    # is present in the container.  This is the fix for users whose
    # ``nvidia-container-toolkit`` mounts the NVIDIA libraries (ICD,
    # libEGL_nvidia, libGLX_nvidia, the glvkspirv SPIR-V compiler, ...)
    # but does NOT mount the single tiny ``10_nvidia.json`` GLVND vendor
    # config that tells the libEGL dispatcher which vendor library to
    # hand out.  Without that file, GLVND picks whichever vendor config
    # is first on disk — which is Mesa's on the linuxserver/ffmpeg image
    # — the libGLX_nvidia init-time EGL probe gets a Mesa context, and
    # NVIDIA's Vulkan ICD quietly marks itself unusable.
    #
    # NVIDIA's own "minimal Docker Vulkan offscreen setup" guidance on
    # forums.developer.nvidia.com (thread id 242883) confirms that the
    # GLVND vendor JSON is required and that it is a three-line file:
    #
    #     {"file_format_version":"1.0.0",
    #      "ICD":{"library_path":"libEGL_nvidia.so.0"}}
    #
    # We write that verbatim to ``{scratch_dir()}/plex_previews_nvidia_egl_
    # vendor.json`` (a node's NODE_TEMP_DIR: run read-only it may have no
    # writable system temp) and set ``__EGL_VENDOR_LIBRARY_FILENAMES`` at it.
    # The library_path stays bare so the dynamic loader resolves it via
    # the standard search path (exactly what NVIDIA's own Dockerfile
    # does).  Gated on ``libEGL_nvidia.so*`` actually being present in
    # the container so we don't fabricate a pointer to a file that
    # doesn't exist.
    synth_vendor_path: str | None = None
    synth_icd_path: str | None = None
    if nvidia_egl_vendor is None:
        libegl_nvidia = find_libegl_nvidia()
        if libegl_nvidia:
            synth_vendor_path = _write_scratch_json(
                "plex_previews_nvidia_egl_vendor.json",
                {"file_format_version": "1.0.0", "ICD": {"library_path": "libEGL_nvidia.so.0"}},
            )
            if synth_vendor_path:
                logger.debug(
                    "Vulkan probe: generated NVIDIA EGL vendor file at {} (libEGL_nvidia.so found at {}); retrying probe",
                    synth_vendor_path,
                    libegl_nvidia,
                )
                retry_env = {"__EGL_VENDOR_LIBRARY_FILENAMES": synth_vendor_path}
                retry_device = _try_probe(retry_env)
                if _retry_is_useful(retry_device):
                    logger.info(
                        "Vulkan probe: success with {!r} via generated vendor file at {}",
                        retry_device,
                        synth_vendor_path,
                    )
                    _VULKAN_ENV_OVERRIDES = dict(retry_env)
                    return retry_device
                logger.debug(
                    "Vulkan probe: generated vendor file probe still returned {!r}; trying another method.",
                    retry_device,
                )
        else:
            logger.debug(
                "Vulkan probe: no libEGL_nvidia.so* found in standard library paths ({}); skipping that method.",
                _LIBEGL_NVIDIA_GLOBS,
            )

    # Strategy 2d: NVIDIA's Vulkan driver (libGLX_nvidia) is in the container but nvidia_icd.json, the file that
    # tells the loader about it, isn't. Docker's --gpus all (and Compose's GPU reservation) without the NVIDIA
    # runtime does exactly this, as do drivers 570-579 and some CDI setups. Write the JSON ourselves and point the
    # loader at it, with the EGL vendor JSON alongside: NVIDIA's driver refuses to start without both (verified on
    # a --gpus all container, issue #419). 1.3 is the Vulkan version FFmpeg asks for.
    if nvidia_icd is None:
        libglx_nvidia = _find_libglx_nvidia()
        if libglx_nvidia:
            synth_icd_path = _write_scratch_json(
                "plex_previews_nvidia_icd.json",
                {"file_format_version": "1.0.1", "ICD": {"library_path": "libGLX_nvidia.so.0", "api_version": "1.3.0"}},
            )
            if synth_icd_path:
                retry_env = {"VK_DRIVER_FILES": synth_icd_path}
                egl_vendor = nvidia_egl_vendor or synth_vendor_path
                if egl_vendor:
                    retry_env["__EGL_VENDOR_LIBRARY_FILENAMES"] = egl_vendor
                logger.debug(
                    "Vulkan probe: generated NVIDIA ICD file at {} (libGLX_nvidia.so found at {}); retrying probe with {}",
                    synth_icd_path,
                    libglx_nvidia,
                    retry_env,
                )
                retry_device = _try_probe(retry_env)
                if retry_device and is_nvidia_vulkan_device(retry_device):
                    logger.info(
                        "Vulkan probe: success with {!r} via generated NVIDIA ICD file at {}",
                        retry_device,
                        synth_icd_path,
                    )
                    _VULKAN_ENV_OVERRIDES = dict(retry_env)
                    return retry_device
                logger.debug(
                    "Vulkan probe: generated ICD file probe still returned {!r}; running diagnostic capture.",
                    retry_device,
                )
        else:
            logger.debug(
                "Vulkan probe: no libGLX_nvidia.so* found in standard library paths ({}); skipping that method.",
                _LIBGLX_NVIDIA_GLOBS,
            )

    # Strategy 2b: older heuristic — force VK_DRIVER_FILES at the NVIDIA
    # ICD. Kept for the case where the ICD JSON is injected but the EGL
    # vendor config is not (nvidia-container-toolkit#1559 / partial CDI
    # manifests), and for general belt-and-suspenders coverage.
    if nvidia_icd:
        logger.debug("Vulkan probe: forcing VK_DRIVER_FILES={}", nvidia_icd)
        # If Strategy 2 ran and found an EGL vendor, carry it through
        # the 2b retry as well so the two fixes stack.
        retry_env = {"VK_DRIVER_FILES": nvidia_icd}
        if nvidia_egl_vendor:
            retry_env["__EGL_VENDOR_LIBRARY_FILENAMES"] = nvidia_egl_vendor
        retry_device = _try_probe(retry_env)
        if _retry_is_useful(retry_device):
            logger.debug("Vulkan probe: success with {!r} via {}", retry_device, retry_env)
            _VULKAN_ENV_OVERRIDES = dict(retry_env)
            return retry_device
        logger.debug(
            "Vulkan probe: forcing VK_DRIVER_FILES={} still returned {!r}; running diagnostic capture.",
            nvidia_icd,
            retry_device,
        )
    else:
        logger.debug("Vulkan probe: no NVIDIA ICD JSON found at {}; skipping that method.", _NVIDIA_ICD_JSON_PATHS)

    if unanswered and (device is None or _is_software_vulkan_device(device)):
        raise unanswered[0]

    # Strategy 3: VK_LOADER_DEBUG=all capture for issue reports.
    diag_overrides: dict = {"VK_LOADER_DEBUG": "all"}
    if nvidia_egl_vendor or synth_vendor_path:
        diag_overrides["__EGL_VENDOR_LIBRARY_FILENAMES"] = nvidia_egl_vendor or synth_vendor_path
    if nvidia_icd or synth_icd_path:
        diag_overrides["VK_DRIVER_FILES"] = nvidia_icd or synth_icd_path
    try:
        _, diag_stderr = _run_vulkan_probe(diag_overrides)
    except FFmpegNoAnswerError as exc:
        diag_stderr = f"FFmpeg {exc}"
    _VULKAN_DEBUG_BUFFER = (diag_stderr or "")[-_VULKAN_DEBUG_BUFFER_CAP:]
    _VULKAN_TRIED_NVIDIA_FIXES = bool(nvidia_icd or nvidia_egl_vendor or synth_icd_path)
    if _VULKAN_DEBUG_BUFFER:
        # Surface the last few informative lines to the main log at
        # DEBUG level so a user reading `docker logs --tail` in the
        # normal INFO flow isn't overwhelmed, but issue reporters with
        # LOG_LEVEL=DEBUG get the immediate hint without hitting the
        # dashboard debug endpoint.
        for line in _VULKAN_DEBUG_BUFFER.splitlines()[-15:]:
            logger.debug("  ffmpeg/vulkan-loader stderr: {}", line)

    # Return whatever Strategy 1 found so `get_vulkan_device_info` can
    # correctly classify it as software (or None) and render the banner.
    return device


def _run_vulkan_probe_once() -> None:
    """Run the probe, cache its answer, and log the outcome exactly once. Caller holds ``_VULKAN_PROBE_LOCK``.

    No answer from FFmpeg is not cached as one: it only sets when the probe is due again.
    """
    global _VULKAN_DEVICE_CACHE, _VULKAN_DEVICE_PROBED, _VULKAN_FAILURE
    # A macOS worker node's FFmpeg (jellyfin-ffmpeg) has no libplacebo and its Profile 5 path uses VideoToolbox, so
    # there is no Vulkan to find, and the probe's container advice doesn't apply.
    if utils.is_macos():
        logger.debug("Vulkan device info: not probed on macOS")
        _VULKAN_DEVICE_CACHE = None
        _VULKAN_DEVICE_PROBED = True
        return
    logger.debug("Vulkan device info: running the probe")
    try:
        _VULKAN_DEVICE_CACHE = _probe_vulkan_device()
    except FFmpegNoAnswerError as exc:
        _note_unanswered_probe(str(exc))
        return
    _VULKAN_FAILURE = ""
    _VULKAN_DEVICE_PROBED = True

    _log_probe_outcome(_VULKAN_DEVICE_CACHE)


def _log_probe_outcome(device: str | None) -> None:
    """Say what the finished probe found: ready (INFO), a software renderer or nothing (WARNING).

    An FFmpeg built without Vulkan is only INFO: it never ran a probe, so there is no loader trace and nothing about the
    host to fix.
    """
    if device is None and not _VULKAN_DEBUG_BUFFER:
        logger.info(
            "Vulkan not available in this container. {}", _sentences(dv5_no_vulkan_effect(), dv5_no_vulkan_fix())
        )
        return
    tried = " even after trying NVIDIA-specific fixes" if _VULKAN_TRIED_NVIDIA_FIXES else ""
    if device is None:
        logger.warning(
            "Vulkan hardware setup couldn't be detected on this container{}. {}",
            tried,
            _sentences(dv5_no_vulkan_effect(), dv5_no_vulkan_fix(), _vulkan_help()),
        )
    elif _is_software_vulkan_device(device):
        logger.warning(
            "Vulkan picked a software rasterizer ({}) instead of your GPU{}. {}",
            device,
            tried,
            _sentences(dv5_no_vulkan_effect(), dv5_no_vulkan_fix(), _vulkan_help()),
        )
    else:
        via = ""
        if _VULKAN_ENV_OVERRIDES:
            override_keys = ", ".join(sorted(_VULKAN_ENV_OVERRIDES))
            via = f" (via {override_keys} override)"
        logger.info("Vulkan ready for Dolby Vision Profile 5 tone-mapping: {}{}", device, via)
        if not is_nvidia_vulkan_device(device) and find_nvidia_icd_json() is not None:
            logger.warning(
                "NVIDIA's Vulkan driver is in the container but didn't start, so Vulkan work for the NVIDIA GPU runs "
                "on {} instead. For help, file a GitHub issue with the docker logs taken at LOG_LEVEL=DEBUG.",
                device,
            )


def _note_unanswered_probe(reason: str) -> None:
    """Set when the probe is due again after FFmpeg gave no answer. The first in a row is a WARNING, the rest DEBUG."""
    global _VULKAN_FAILURE, _VULKAN_FAILURES, _VULKAN_RETRY_AT
    _VULKAN_FAILURES += 1
    _VULKAN_RETRY_AT = _monotonic() + no_answer_wait_s(_VULKAN_FAILURES)
    _VULKAN_FAILURE = reason
    logger.log(
        "WARNING" if _VULKAN_FAILURES == 1 else "DEBUG",
        "The Vulkan check didn't finish: FFmpeg {}. This app tries again by itself. Until a check finishes: {}",
        reason,
        dv5_no_vulkan_effect(),
    )


def retry_unanswered_vulkan_probe() -> None:
    """Make a probe FFmpeg gave no answer to due now, its waits starting over (a GPU rescan). An answered one is
    kept."""
    global _VULKAN_FAILURES, _VULKAN_RETRY_AT
    _VULKAN_FAILURES, _VULKAN_RETRY_AT = 0, 0.0


def get_vulkan_device_info() -> VulkanProbeResult:
    """Return cached Vulkan device info for libplacebo diagnostics.

    The answer is cached: the probe runs subprocesses, and the container's Vulkan setup is fixed at
    startup. A probe FFmpeg gave no answer to is run again by a later
    call, after a wait that grows to 15 minutes; while one caller runs
    it, the others go on without Vulkan.

    Returns:
        VulkanProbeResult: A frozen dataclass with ``device`` (the
            Vulkan device description string, or ``None`` if Vulkan is
            unavailable) and ``is_software`` (True when the selected
            device is a software rasteriser like ``llvmpipe`` /
            ``lavapipe``, so DV5 files skip tone mapping and get
            green-and-purple-tinted thumbnails).  Callers assemble the user-facing warning
            message themselves.
    """
    if not _VULKAN_DEVICE_PROBED and _VULKAN_PROBE_LOCK.acquire(blocking=not _VULKAN_FAILURE):
        try:
            if not _VULKAN_DEVICE_PROBED and _monotonic() >= _VULKAN_RETRY_AT:
                _run_vulkan_probe_once()
        finally:
            _VULKAN_PROBE_LOCK.release()

    # Read before the device: a retry finishing in between sets the device first, so it can't look like "no Vulkan".
    failure = _VULKAN_FAILURE
    device = _VULKAN_DEVICE_CACHE
    if device is None:
        return VulkanProbeResult(device=None, is_software=False, failure=failure)
    return VulkanProbeResult(
        device=device,
        is_software=_is_software_vulkan_device(device),
    )


def get_vulkan_env_overrides() -> dict:
    """Return env vars to inject into FFmpeg subprocess calls on the libplacebo path.

    Set by whichever retry strategy of :func:`_probe_vulkan_device` found the device; empty when the loader found it
    by itself.

    Runs the probe first when it hasn't run yet, so a job that starts before anything else asked still gets them.
    """
    if not _VULKAN_DEVICE_PROBED:
        get_vulkan_device_info()
    return dict(_VULKAN_ENV_OVERRIDES)


def get_vulkan_debug_buffer() -> str:
    """Return the captured ``VK_LOADER_DEBUG=all`` stderr from the last probe.

    Filled by Strategy 3 of :func:`_probe_vulkan_device` when no retry helped; empty when none was needed. The
    diagnostic bundle of ``GET /api/system/vulkan/debug`` carries it.

    Runs the probe first when it hasn't run yet.
    """
    if not _VULKAN_DEVICE_PROBED:
        get_vulkan_device_info()
    return _VULKAN_DEBUG_BUFFER


def _reset_vulkan_device_cache() -> None:
    """Testing hook: clear the cached Vulkan probe result and diagnostic state.

    Only intended for unit tests that need to rerun the probe with a
    different mock. Clears the module-level globals so a new
    probe strategy run starts fresh.
    """
    global _VULKAN_DEVICE_CACHE, _VULKAN_DEVICE_PROBED
    global _VULKAN_ENV_OVERRIDES, _VULKAN_DEBUG_BUFFER
    global _VULKAN_FAILURE, _VULKAN_FAILURES, _VULKAN_RETRY_AT
    _VULKAN_FAILURE, _VULKAN_FAILURES, _VULKAN_RETRY_AT = "", 0, 0.0
    _VULKAN_DEVICE_CACHE = None
    _VULKAN_DEVICE_PROBED = False
    _VULKAN_ENV_OVERRIDES = {}
    _VULKAN_DEBUG_BUFFER = ""
    global _VULKAN_TRIED_NVIDIA_FIXES
    _VULKAN_TRIED_NVIDIA_FIXES = False
