"""Server registry: loads ``media_servers`` from settings into live clients.

Translates the JSON-shaped entries in ``settings.json`` to:

- :class:`ServerConfig` dataclasses (the persisted-shape view), and
- live :class:`MediaServer` instances (Plex/Emby/Jellyfin clients).

The registry is the single bridge between persistent settings and the
processing pipeline. The dispatcher consumes
:meth:`ServerRegistry.find_owning_servers` to fan out a single FFmpeg pass
to every server that owns a canonical path.

Plex, Emby, and Jellyfin are all wired up. Entries with an unrecognised
``type`` raise :class:`UnsupportedServerTypeError`, which the registry
surfaces as warnings rather than aborting load.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from loguru import logger

from ..utils import parse_bool
from .base import Library, MediaServer, ServerConfig, ServerType
from .ownership import OwnershipMatch, find_owning_servers


class UnsupportedServerTypeError(RuntimeError):
    """Raised when ``ServerConfig.type`` has no concrete implementation.

    Plex, Emby, and Jellyfin are all wired up; this fires only for an unknown
    or unsupported ``type`` value. Such entries are skipped with a warning
    rather than crashing the whole registry load.
    """


def _list_value(value: object) -> list:
    """A stored list; a hand-edited value of any other type reads as empty."""
    return list(value) if isinstance(value, list) else []


def _dict_value(value: object) -> dict:
    """A stored object; a hand-edited value of any other type reads as empty."""
    return dict(value) if isinstance(value, dict) else {}


def server_config_from_dict(data: dict[str, Any]) -> ServerConfig:
    """Hydrate a :class:`ServerConfig` from its persisted JSON shape.

    Tolerates missing keys (legacy/incomplete entries) by falling back to
    the dataclass defaults, and reads a hand-edited value of the wrong shape
    (``output`` saved as text, ``path_mappings`` as a number) as empty.
    ``libraries`` entries are normalised into :class:`Library` instances;
    unknown library shapes are skipped.

    Raises:
        UnsupportedServerTypeError: The entry's ``type`` isn't a server type this app knows.
    """
    libs: list[Library] = []
    for raw in _list(data.get("libraries")):
        if not isinstance(raw, dict):
            continue
        try:
            libs.append(
                Library(
                    id=str(raw.get("id", "")),
                    name=str(raw.get("name", "")),
                    remote_paths=tuple(str(p) for p in (raw.get("remote_paths") or [])),
                    enabled=bool(raw.get("enabled", True)),
                    kind=raw.get("kind"),
                )
            )
        except Exception as exc:
            logger.warning(
                "Library configuration is invalid and will be ignored: {}. "
                "Open the Servers page and re-add or fix this library entry. "
                "Raw entry: {!r}",
                exc,
                raw,
            )

    type_str = str(data.get("type") or "").strip().lower()
    try:
        server_type = ServerType(type_str)
    except ValueError as exc:
        raise UnsupportedServerTypeError(f"Unknown media server type {type_str!r} in settings") from exc

    identity_raw = data.get("server_identity")
    server_identity = str(identity_raw) if identity_raw else None
    try:
        timeout = int(data.get("timeout") or 30)
        if timeout < 1:
            # requests refuses a timeout of zero or less, so every request to the server would fail.
            raise ValueError(timeout)
    except (TypeError, ValueError):
        logger.warning(
            "Media server {!r} has an invalid timeout {!r}; using 30s.", data.get("name"), data.get("timeout")
        )
        timeout = 30

    return ServerConfig(
        id=str(data.get("id") or ""),
        type=server_type,
        name=str(data.get("name") or ""),
        enabled=bool(data.get("enabled", True)),
        url=str(data.get("url") or ""),
        auth=_object(data.get("auth")),
        verify_ssl=parse_bool(data.get("verify_ssl", True), True),
        timeout=timeout,
        libraries=libs,
        path_mappings=_list(data.get("path_mappings")),
        exclude_paths=_list(data.get("exclude_paths")),
        output=_object(data.get("output")),
        server_identity=server_identity,
        markers=_object(data.get("markers")),
        loudness=_object(data.get("loudness")),
        voice=_object(data.get("voice")),
    )


def _object(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


def saved_server_configs(entries: object) -> list[ServerConfig]:
    """The server configs in the ``media_servers`` setting, skipping an entry that can't be read, as a job does
    (``ServerRegistry.from_settings``): one bad entry must not cost the other servers anything.

    Args:
        entries: The setting's value.

    Returns:
        The configs, in settings order, disabled servers included.
    """
    configs: list[ServerConfig] = []
    for entry in _list(entries):
        if not isinstance(entry, dict):
            continue
        try:
            configs.append(server_config_from_dict(entry))
        except Exception as exc:
            # Pages call this on every refresh; the warning is the registry's, once per job.
            logger.debug("Skipping media server {!r}: {}: {}", entry.get("name"), type(exc).__name__, exc)
    return configs


def server_config_to_dict(config: ServerConfig) -> dict[str, Any]:
    """Inverse of :func:`server_config_from_dict` for persistence."""
    raw = asdict(config)
    raw["type"] = config.type.value
    raw["libraries"] = [
        {
            "id": lib.id,
            "name": lib.name,
            "remote_paths": list(lib.remote_paths),
            "enabled": lib.enabled,
            "kind": lib.kind,
        }
        for lib in config.libraries
    ]
    return raw


class ServerRegistry:
    """In-memory map of ``server_id`` → live :class:`MediaServer`, built from the ``media_servers`` setting."""

    def __init__(self) -> None:
        self._configs: dict[str, ServerConfig] = {}
        self._servers: dict[str, MediaServer] = {}

    # ----------------------------------------------------------- factories
    @classmethod
    def from_settings(
        cls,
        media_servers: object,
    ) -> ServerRegistry:
        """Build a registry from the persisted ``media_servers`` array.

        Args:
            media_servers: The ``media_servers`` setting's value; anything but a list reads as no servers.
        """
        registry = cls()
        for raw in _list_value(media_servers):
            try:
                cfg = server_config_from_dict(raw)
            except Exception as exc:
                logger.warning(
                    "Skipping a media server because its configuration is invalid: {}. "
                    "Open the Servers page, remove or fix this entry, then restart.",
                    exc,
                )
                continue

            registry._configs[cfg.id] = cfg
            try:
                server = registry.build_server(cfg)
            except Exception as exc:
                logger.warning(
                    "Skipping media server {!r} (id={}): could not initialize: {}. "
                    "Verify the server URL, credentials, and type on the Servers page.",
                    cfg.name or "(no name)",
                    cfg.id,
                    exc,
                )
                continue
            registry._servers[cfg.id] = server
        return registry

    # ----------------------------------------------------------- accessors
    def configs(self) -> list[ServerConfig]:
        """Return all server configs (including disabled) in registration order."""
        return list(self._configs.values())

    def get(self, server_id: str) -> MediaServer | None:
        """Return the live client for ``server_id`` or ``None`` if absent."""
        return self._servers.get(server_id)

    def get_config(self, server_id: str) -> ServerConfig | None:
        return self._configs.get(server_id)

    def find_owning_servers(self, canonical_path: str) -> list[OwnershipMatch]:
        """Resolve which configured servers should publish for ``canonical_path``.

        Returns matches in the order servers were added — same order callers
        see when iterating the publisher list, which keeps telemetry stable.
        """
        return find_owning_servers(canonical_path, self.configs())

    # ----------------------------------------------------------- helpers
    @staticmethod
    def build_server(config: ServerConfig) -> MediaServer:
        """Construct the live client for ``config.type``: the one place a server type becomes a class.

        Raises:
            UnsupportedServerTypeError: No client is written for this type.
        """
        if config.type is ServerType.PLEX:
            from .plex import PlexServer

            return PlexServer(config)

        if config.type is ServerType.EMBY:
            from .emby import EmbyServer

            return EmbyServer(config)

        if config.type is ServerType.JELLYFIN:
            from .jellyfin import JellyfinServer

            return JellyfinServer(config)

        raise UnsupportedServerTypeError(f"Server type {config.type.value!r} is not yet supported")
