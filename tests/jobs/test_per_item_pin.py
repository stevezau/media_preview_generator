"""Which servers a file publishes to when the server it came from has since been removed."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from media_preview_generator.jobs.worker import resolve_per_item_pin
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerType


class _Registry:
    def __init__(self, **types: ServerType) -> None:
        self._types = types

    def get_config(self, server_id: str):
        server_type = self._types.get(server_id)
        return None if server_type is None else SimpleNamespace(type=server_type)


@pytest.mark.parametrize(
    ("origin", "pin", "picked", "expected"),
    [
        ("gone", None, None, None),
        ("gone", None, {"plex": ["1"], "emby": ["2"]}, frozenset({"plex", "emby"})),
        ("gone", "emby", None, "emby"),
        ("emby", None, {"plex": ["1"]}, "emby"),
        ("plex", None, None, None),
    ],
    ids=["removed", "removed-picked-servers", "removed-pinned-job", "configured-emby", "configured-plex"],
)
def test_pin_follows_the_origin_only_while_it_is_configured(origin, pin, picked, expected):
    config = SimpleNamespace(server_id_filter=pin, library_ids_by_server=picked)
    item = ProcessableItem(canonical_path="/m/a.mkv", server_id=origin)
    registry = _Registry(plex=ServerType.PLEX, emby=ServerType.EMBY)

    assert resolve_per_item_pin(config, item, registry) == expected
