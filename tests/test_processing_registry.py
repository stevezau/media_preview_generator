"""Tests for the per-vendor processor registry.

Locks down the registry contract so vendor modules can self-register
predictably and the orchestrator can call ``get_processor_for(server.type)``
without branching.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator

import pytest

from media_preview_generator.processing.registry import get_processor_for, register_processor
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerConfig, ServerType


class _StubProcessor:
    """Bare-minimum VendorProcessor for registry-shape tests: it lists no items."""

    def list_canonical_paths(
        self,
        server_config: ServerConfig,
        *,
        library_ids=None,
        cancel_check=None,
        progress_callback=None,
    ) -> Iterator[ProcessableItem]:
        return iter(())

    def scan_recently_added(
        self,
        server_config: ServerConfig,
        *,
        lookback_hours: int,
        library_ids=None,
    ) -> Iterator[ProcessableItem]:
        return iter(())


@pytest.fixture(autouse=True)
def _isolate_registry(monkeypatch):
    """Each test gets a fresh registry — prevents test pollution from
    leaking processors registered by an earlier test (or by a vendor
    module's self-registration at import)."""
    from media_preview_generator.processing import registry

    monkeypatch.setattr(registry, "_PROCESSORS", {})


class TestRegistryRoundTrip:
    def test_register_then_get_round_trips(self):
        proc = _StubProcessor()
        register_processor(ServerType.PLEX, proc)
        assert get_processor_for(ServerType.PLEX) is proc

    def test_get_accepts_string_form(self):
        proc = _StubProcessor()
        register_processor(ServerType.JELLYFIN, proc)
        # Call sites that read straight from settings JSON pass strings.
        assert get_processor_for("jellyfin") is proc

    def test_unknown_string_raises_keyerror(self):
        with pytest.raises(KeyError, match="unknown server type"):
            get_processor_for("frobnicator")

    def test_unregistered_known_type_raises_keyerror(self):
        with pytest.raises(KeyError, match="no VendorProcessor registered"):
            get_processor_for(ServerType.EMBY)

    def test_re_registration_overrides(self):
        first = _StubProcessor()
        second = _StubProcessor()
        register_processor(ServerType.PLEX, first)
        register_processor(ServerType.PLEX, second)
        assert get_processor_for(ServerType.PLEX) is second


def test_importing_the_package_registers_every_server_type():
    """In a fresh interpreter: any test that imports a vendor module has registered it already."""
    script = (
        "from media_preview_generator.processing import get_processor_for\n"
        "print(*(type(get_processor_for(name)).__name__ for name in ('plex', 'emby', 'jellyfin')))"
    )

    ran = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=False)

    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.split() == ["PlexProcessor", "EmbyProcessor", "JellyfinProcessor"]
