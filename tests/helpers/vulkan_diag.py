"""What ``diagnose_nvidia_environment`` returns, for the tests that stub it."""

from __future__ import annotations

from typing import Any


def nvidia_diagnosis(**overrides: Any) -> dict[str, Any]:
    """A container that has everything NVIDIA's Vulkan driver needs, changed by ``overrides``.

    Args:
        **overrides: Keys of the diagnosis to change. ``nvidia_capabilities`` follows
            ``nvidia_capabilities_has_graphics`` unless it is given.

    Returns:
        The diagnosis.
    """
    facts = {
        "nvidia_capabilities": "all",
        "nvidia_capabilities_has_graphics": True,
        "nvidia_icd_json_path": "/etc/vulkan/icd.d/nvidia_icd.json",
        "libnvidia_glvkspirv_found": True,
        "libegl_nvidia_found": True,
        "nvidia_egl_vendor_json_path": None,
        "nvidia_drm_loaded": True,
        "nvidia_driver_version": "580.0.0",
        "wsl2": False,
    }
    unknown = overrides.keys() - facts.keys()
    assert not unknown, f"not keys of the diagnosis: {unknown}"
    if not overrides.get("nvidia_capabilities_has_graphics", True):
        facts["nvidia_capabilities"] = "compute,video,utility"
    return facts | overrides
