"""Servers and check results for the HealthRunner tests."""

from __future__ import annotations

from types import SimpleNamespace

from media_preview_generator.library_health.models import (
    Cell,
    CellState,
    Feature,
    LibraryResult,
    ServerResult,
    TodoFile,
)
from media_preview_generator.servers.base import ServerType


def _cfg(server_id, server_type=ServerType.PLEX, enabled=True):
    return SimpleNamespace(id=server_id, type=server_type, name=f"name-{server_id}", enabled=enabled, markers={})


class FakeRegistry:
    def __init__(self, entries):
        self._cfgs = [cfg for cfg, _ in entries]
        self._servers = {cfg.id: server for cfg, server in entries}

    def configs(self):
        return list(self._cfgs)

    def get(self, server_id):
        return self._servers.get(server_id)


def _catch_up_result(server_id, *, previews=2, chapters=1, library_id="1", name="TV Shows"):
    todo = [TodoFile(Feature.PREVIEWS, f"/tv/p{i}.mkv", f"p{i}", str(i), False, library_id) for i in range(previews)]
    todo += [
        TodoFile(Feature.CHAPTERS, f"/tv/c{i}.mkv", f"c{i}", str(100 + i), False, library_id) for i in range(chapters)
    ]
    cells = {
        Feature.PREVIEWS: Cell(CellState.COUNTED, total=previews + 5, done=5),
        Feature.CHAPTERS: Cell(CellState.COUNTED, total=chapters + 5, done=5),
    }
    return ServerResult(
        server_id, f"name-{server_id}", "plex", [LibraryResult(library_id, name, "show", 9, cells)], todo
    )
