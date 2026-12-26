"""PCI addresses of GPUs: one spelling for them, and the address behind a ``/dev/dri`` render node.

Standard library only.
"""

from __future__ import annotations

import os
import re

# Every part of an address is hexadecimal (``0000:c1:00.0``), and nvidia-smi writes an 8-digit domain.
_PCI_RE = re.compile(r"^(?:([0-9a-fA-F]{1,8}):)?([0-9a-fA-F]{2}):([0-9a-fA-F]{2})\.([0-7])$")

SYSFS_DRM = "/sys/class/drm"


def normalise_pci_bus_id(value: str | None) -> str | None:
    """A PCI address in one spelling: ``0000:02:00.0`` (domain optional on input, lower-case hex).

    Args:
        value: ``00000000:02:00.0`` (nvidia-smi), ``0000:02:00.0`` (sysfs) or ``02:00.0``.

    Returns:
        The normalised address, or None when the value isn't one.
    """
    if not value:
        return None
    match = _PCI_RE.match(value.strip())
    if match is None:
        return None
    domain, bus, device, function = match.groups()
    return f"{int(domain or '0', 16):04x}:{bus.lower()}:{device.lower()}.{function}"


def drm_pci_bus_id(render_node: str, *, sysfs_drm: str | None = None) -> str | None:
    """The PCI address of a ``/dev/dri`` render node, from its sysfs device link.

    Args:
        render_node: ``/dev/dri/renderD128``.
        sysfs_drm: The sysfs DRM class folder (default ``SYSFS_DRM``).

    Returns:
        The address of the GPU itself (the last one on its sysfs path, after any bridges), or None when sysfs doesn't
        say.
    """
    try:
        link = os.path.join(sysfs_drm or SYSFS_DRM, os.path.basename(render_node), "device")
        real = os.path.realpath(link, strict=True)
    except OSError:
        return None
    for part in reversed(real.split(os.sep)):
        found = normalise_pci_bus_id(part)
        if found:
            return found
    return None
