"""Fixtures the tests of the app's side of a link share, from ``tests/nodes`` and ``tests/web``.

A file loads them with ``pytest_plugins = ["tests.helpers.node_link_fixtures"]``.
"""

import pytest

from media_preview_generator.nodes.link import hub, pairing
from tests.nodes.executor_fakes import FakeRegistry
from tests.nodes.link_hub_fakes import CALLED_AT, fake_links


@pytest.fixture
def link_clock():
    """The process's mailboxes on a fake clock: ``(links, clock)``."""
    links, clock = fake_links(wall_clock=lambda: CALLED_AT)
    hub.set_links(links)
    yield links, clock
    hub.set_links(None)


@pytest.fixture
def links(link_clock):
    return link_clock[0]


@pytest.fixture
def registry(monkeypatch):
    fake = FakeRegistry({})
    monkeypatch.setattr(pairing, "get_registry", lambda: fake)
    return fake
