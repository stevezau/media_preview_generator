"""The one server a single-Plex setup's flat ``plex_*`` settings describe."""

from __future__ import annotations

import uuid
from typing import Any

from ..setting_values import int_setting, list_setting, text_setting


def legacy_plex_to_media_server(sm: Any, *, id_override: str | None = None) -> dict[str, Any] | None:
    """Build a single ``media_servers`` entry from legacy ``plex_*`` keys.

    Returns ``None`` when there is nothing to migrate (e.g. fresh install
    with no Plex configured). The returned dict matches the JSON shape
    persisted in ``settings.json`` (not a :class:`ServerConfig` instance);
    the runtime hydrates it into the dataclass at load time.

    Used by the v7 settings migration (a fresh UUID, unless a restore passes the live server's id) and by
    runtime callers like :meth:`ServerRegistry.from_legacy_config` (which
    passes the stable slug ``"plex-default"`` because the synthesised
    stub is built repeatedly per request and the id must stay identical
    between calls so dispatch lookups don't drift).
    """
    plex_url = text_setting(sm.get("plex_url"))
    plex_token = text_setting(sm.get("plex_token"))
    if not plex_url and not plex_token:
        # Nothing to migrate; fresh install will add servers via the UI.
        return None

    selected_libraries = sm.get("plex_libraries") or sm.get("selected_libraries") or []
    selected_library_ids = sm.get("plex_library_ids") or []
    libraries: list[dict[str, Any]] = []
    if isinstance(selected_library_ids, list) and selected_library_ids:
        for lib_id in selected_library_ids:
            libraries.append(
                {
                    "id": str(lib_id),
                    "name": str(lib_id),
                    "remote_paths": [],
                    "enabled": True,
                }
            )
    elif isinstance(selected_libraries, list):
        for name in selected_libraries:
            libraries.append(
                {
                    "id": str(name),
                    "name": str(name),
                    "remote_paths": [],
                    "enabled": True,
                }
            )

    auth: dict[str, Any] = {"method": "token", "token": plex_token} if plex_token else {}

    return {
        "id": id_override or uuid.uuid4().hex,
        "type": "plex",
        "name": text_setting(sm.get("plex_name")) or "Plex",
        "enabled": True,
        "url": plex_url,
        "auth": auth,
        "verify_ssl": bool(sm.get("plex_verify_ssl", True)),
        "timeout": int_setting(sm.get("plex_timeout") or 60, 60),
        "libraries": libraries,
        "path_mappings": list_setting(sm.get("path_mappings")),
        "output": {
            "adapter": "plex_bundle",
            "plex_config_folder": sm.get("plex_config_folder") or "",
            "frame_interval": int_setting(sm.get("plex_bif_frame_interval") or sm.get("thumbnail_interval") or 10, 10),
        },
    }
