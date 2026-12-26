"""GPU detection, capability probing, and Vulkan-specific tooling.

Sub-modules:

* :mod:`.detect`              — orchestrator. :func:`detect_all_gpus`
  composes the helpers below into the GPU list used by worker
  configuration and the web UI.
* :mod:`.enumeration`         — platform-specific GPU enumeration
  (Linux DRM, Apple system_profiler, WSL2 detection, lspci,
  :func:`get_gpu_name`, driver→vendor map).
* :mod:`.pci`                 — PCI addresses of GPUs.
* :mod:`.vulkan_check`        — why a GPU can't use Vulkan.
* :mod:`.ffmpeg_capabilities` — FFmpeg version gating + hwaccel
  availability helpers.
* :mod:`.vaapi_probe`         — lru-cached ``vainfo`` driver string
  probe and the ``driver: …`` label formatter.
* :mod:`.vulkan_probe`        — multi-strategy Vulkan device probe
  (NVIDIA EGL-vendor fallback, VK_DRIVER_FILES overrides, software
  rasteriser detection, debug buffer).

The names code outside this package imports from it are re-exported here; the rest come from their sub-module.
"""

from .detect import (
    GPU_ACCELERATION_MAP,
    detect_all_gpus,
)
from .enumeration import (
    DRIVER_VENDOR_MAP,
    get_gpu_name,
)
from .ffmpeg_capabilities import (
    MIN_FFMPEG_VERSION,
)
from .vulkan_probe import (
    VulkanProbeResult,
    get_vulkan_debug_buffer,
    get_vulkan_device_info,
    get_vulkan_env_overrides,
)
