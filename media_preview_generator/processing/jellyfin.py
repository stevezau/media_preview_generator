"""Jellyfin :class:`VendorProcessor` implementation.

Thin wrapper around :class:`_EmbyishProcessor` — Jellyfin shares its
REST shape with Emby, so the heavy lifting lives in the shared base.
This module just identifies the vendor and self-registers on import.
"""

from __future__ import annotations

from ..servers.base import ServerType
from ._embyish import _EmbyishProcessor
from .registry import register_processor


class JellyfinProcessor(_EmbyishProcessor):
    vendor_name = "Jellyfin"


register_processor(ServerType.JELLYFIN, JellyfinProcessor())
