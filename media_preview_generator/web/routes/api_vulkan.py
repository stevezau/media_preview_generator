"""Vulkan diagnostics API routes.

Hosts the ``/system/vulkan`` and ``/system/vulkan/debug`` endpoints used by
the dashboard's "Dolby Vision Profile 5 wrong colours" warning banner and
the GitHub-issue-bundle copy button.

Talks to :mod:`media_preview_generator.gpu.vulkan_probe` for the actual
Vulkan device probe; everything in this module is presentation +
diagnosis (mapping the probe result into a user-actionable warning).
"""

import glob
import os

from flask import jsonify

from ...gpu import vulkan_check, vulkan_diagnosis
from ...gpu.cache import ensure_gpu_cache
from ..auth import setup_or_auth_required
from . import api


def _vulkan_check_lines(gpus: list[dict]) -> list[str]:
    """The diagnostic bundle's lines for each GPU's Vulkan check, with the raw facts behind it."""
    try:
        checks = vulkan_check.get_vulkan_checks(gpus)
    except Exception as exc:  # the rest of the bundle is still worth copying
        return [f"  (the check failed: {type(exc).__name__}: {exc})"]
    lines = []
    for gpu, check in zip(gpus, checks, strict=True):
        lines.append(f"  {gpu.get('name', '?')} ({gpu.get('device', '?')})")
        if check is None:
            lines.append("    (not checked: Vulkan found another vendor's GPU, or this GPU has no Vulkan driver here)")
            continue
        lines += [
            f"    ok: {check.ok}",
            f"    cause: {check.cause}",
            f"    title: {check.title}",
            f"    why: {check.why}",
        ]
        facts = dict(check.facts)
        params = facts.pop("params", None) or {}
        lines += [f"    {key}: {value}" for key, value in facts.items()]
        lines += [f"    {name}: {value}" for name, value in params.items()]
    return lines or ["  (no GPUs)"]


def _credits_text_lines() -> list[str]:
    """One line per GPU device the credits text detection has used: its backend and why it is on the CPU."""
    from ...markers.credits.textdet_helper import credits_text_devices

    rows = credits_text_devices()
    return [f"  {row['key']}: {row['backend']}" + (f" ({row['reason']})" if row["reason"] else "") for row in rows] or [
        "  (no credits text detection has run yet)"
    ]


@api.route("/system/vulkan")
@setup_or_auth_required
def get_vulkan():
    """Return container Vulkan device info and warn if misconfigured for DV5."""
    return jsonify(vulkan_diagnosis.get_vulkan_info())


@api.route("/system/vulkan/debug")
@setup_or_auth_required
def get_vulkan_debug():
    """Return a plain-text Vulkan diagnostic bundle for GitHub issue reports.

    Combines the environment diagnosis, the probe result, and the
    captured ``VK_LOADER_DEBUG=all`` stderr (when the probe exhausted
    all strategies) into a single pasteable block. The dashboard and
    settings banners expose a "Copy diagnostic bundle" button that
    fetches this endpoint and writes the response to
    ``navigator.clipboard``.

    Needs a login once setup is done: the bundle names the kernel release, the app's uid/gid and groups, and the
    GPU's kernel parameters.
    """
    from ...gpu.vulkan_probe import (
        get_vulkan_debug_buffer,
        get_vulkan_device_info,
        get_vulkan_env_overrides,
    )

    device_info = get_vulkan_device_info()
    diag = vulkan_diagnosis.diagnose_vulkan_environment()
    env_overrides = get_vulkan_env_overrides()
    debug_buffer = get_vulkan_debug_buffer()

    gpus = list(ensure_gpu_cache())

    gpu_lines = [
        f"  - type={g.get('type', '?')} name={g.get('name', '?')} device={g.get('device', '?')}" for g in gpus
    ] or ["  (none detected)"]

    bundle_lines = [
        "=== media_preview_generator Vulkan diagnostic bundle ===",
        "",
        "Use this block when reporting a GPU that can't use Vulkan (credits text read on the CPU, or Dolby Vision",
        "Profile 5 previews with the wrong colors).",
        "It captures the app's view of your container's Vulkan state,",
        "plus the full VK_LOADER_DEBUG=all trace (if one was captured).",
        "",
        "--- Probe result ---",
        f"device:      {device_info.device}",
        f"is_software: {device_info.is_software}",
        f"finished:    {f'no (FFmpeg {device_info.failure})' if device_info.failure else 'yes'}",
        "",
        "--- Detected GPUs (from the last GPU scan) ---",
        *gpu_lines,
        "",
        "--- Host ---",
        f"kernel release: {os.uname().release}",
        f"uid: {os.getuid()}  gid: {os.getgid()}  groups: {sorted(os.getgroups())}",
        "",
        "--- Vulkan check per GPU ---",
        *_vulkan_check_lines(gpus),
        "",
        "--- Credits text detection ---",
        *_credits_text_lines(),
        "",
        "--- Environment diagnosis ---",
        f"NVIDIA_DRIVER_CAPABILITIES: {diag['nvidia_capabilities']!r}",
        f"  has 'graphics':            {diag['nvidia_capabilities_has_graphics']}",
        f"nvidia_icd_json_path:        {diag['nvidia_icd_json_path']!r}",
        f"libnvidia_glvkspirv_found:   {diag['libnvidia_glvkspirv_found']}",
        f"libegl_nvidia_found:         {diag['libegl_nvidia_found']}",
        f"nvidia_egl_vendor_json_path: {diag['nvidia_egl_vendor_json_path']!r}",
        f"nvidia_drm_loaded:           {diag['nvidia_drm_loaded']}",
        f"nvidia_driver_version:       {diag['nvidia_driver_version']!r}",
        "",
        "--- Render nodes ---",
        f"/dev/dri/renderD*: {glob.glob('/dev/dri/renderD*') or '[]'}",
        "",
        "--- Active Vulkan env overrides ---",
    ]
    if env_overrides:
        bundle_lines.append(
            "  (populated by the VK_DRIVER_FILES retry; these"
            " env vars are injected into the FFmpeg libplacebo subprocess)"
        )
        for k, v in env_overrides.items():
            bundle_lines.append(f"  {k}={v}")
    else:
        bundle_lines.append("  (none: the default probe found a working Vulkan device, or the retry did not succeed)")
    bundle_lines.append("")

    bundle_lines.append("--- VK_LOADER_DEBUG=all capture ---")
    if debug_buffer:
        bundle_lines.append(f"(last {len(debug_buffer)} bytes of ffmpeg stderr from the diagnostic probe)")
        bundle_lines.append("")
        bundle_lines.append(debug_buffer)
    elif device_info.failure:
        bundle_lines.append("(empty: the check didn't finish, so there is nothing to show)")
    else:
        bundle_lines.append(
            "(empty: no diagnostic probe was run; Vulkan either worked"
            " on the default or retry strategy, or Vulkan is unavailable"
            " in this FFmpeg build)"
        )

    bundle_lines.append("")
    bundle_lines.append("=== end bundle ===")

    response_body = "\n".join(bundle_lines)
    return response_body, 200, {"Content-Type": "text/plain; charset=utf-8"}
