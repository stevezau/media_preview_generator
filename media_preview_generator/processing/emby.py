"""Emby :class:`VendorProcessor` implementation.

Thin wrapper around :class:`_EmbyishProcessor` — Emby and Jellyfin
share their REST shape, so the heavy lifting lives in the shared
base. This module just identifies the vendor and self-registers
on import.
"""

from __future__ import annotations

from ..servers.base import ServerType
from ._embyish import _EmbyishProcessor
from .registry import register_processor


class EmbyProcessor(_EmbyishProcessor):
    vendor_name = "Emby"


register_processor(ServerType.EMBY, EmbyProcessor())
