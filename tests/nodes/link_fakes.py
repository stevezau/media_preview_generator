"""A stand-in for ``nodes.link.hub`` in tests of what pairs and removes nodes."""

from __future__ import annotations

import sys
import types

from media_preview_generator.nodes import link


class FakeLinks:
    def __init__(self):
        self.called: dict[str, float] = {}
        self.forgotten: list[str] = []

    def last_called(self, node_id):
        return self.called.get(node_id)

    def forget(self, node_id):
        self.forgotten.append(node_id)
        self.called.pop(node_id, None)


def fake_hub(monkeypatch) -> FakeLinks:
    """Make ``from ...nodes.link import hub`` give a hub over a fresh :class:`FakeLinks`."""
    links = FakeLinks()
    module = types.ModuleType("media_preview_generator.nodes.link.hub")
    module.get_links = lambda: links
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(link, "hub", module, raising=False)
    return links
