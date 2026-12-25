"""Worker row labels for the Workers panel.

``JobDispatcher._build_worker_statuses`` builds the live rows and ``web.routes.api_jobs`` the idle ones. The two don't
match for this app's own worker groups: their idle rows are named after the group ("<group name> 1").
"""

from __future__ import annotations

import re

# The marketing name lspci-style detection embeds in Intel and AMD strings, in their last [brackets], like
# "Intel Corporation Raptor Lake-S GT1 [UHD Graphics 770] (rev 04)" or
# "Advanced Micro Devices, Inc. [AMD/ATI] Navi 31 [Radeon RX 7900 XT]". Pulling
# it out gives the user-recognisable identifier without dragging the
# vendor / silicon revision noise into a 200px-wide card row.
_BRACKETED = re.compile(r"\[([^\]]+)\]")


def friendly_device_label(gpu_info: dict, gpu_device: str | None, gpu_type: str | None) -> str:
    """Compact human-readable name for a GPU device.

    Examples::

        "NVIDIA TITAN RTX"
            -> "NVIDIA TITAN RTX"
        "Intel Corporation Raptor Lake-S GT1 [UHD Graphics 770] (rev 04)"
            -> "Intel UHD Graphics 770"

    Falls back to the device path, then the type, then ``"GPU"``.
    """
    name = (gpu_info.get("name") or "").strip()
    if not name:
        return gpu_device or (gpu_type or "GPU")

    brackets = _BRACKETED.findall(name)
    if brackets:
        bracketed = brackets[-1].strip()
        vendor = (gpu_type or name.split()[0] or "").strip()
        v_low = vendor.lower()
        if v_low == "intel":
            return f"Intel {bracketed}"
        if v_low in ("amd", "radeon"):
            return f"AMD {bracketed}"
        return f"{vendor} {bracketed}" if vendor else bracketed
    return name


def gpu_worker_label(seq: int, device_label: str) -> str:
    """Label for a GPU worker row.

    ``seq`` numbers the GPU workers of one machine across the pool (1..N); it is not a worker id.
    Format ``"GPU Worker {n} ({device_name})"`` — kept stable so users don't see the labels shift around.
    """
    return f"GPU Worker {int(seq)} ({device_label})"


def cpu_worker_label(seq: int) -> str:
    """Label for a CPU worker row, numbered like :func:`gpu_worker_label`."""
    return f"CPU Worker {int(seq)}"


def node_worker_label(node_name: str, label: str) -> str:
    """Label for a worker whose heavy steps run on a node: ``"<node> · <label>"``."""
    return f"{node_name} · {label}"
