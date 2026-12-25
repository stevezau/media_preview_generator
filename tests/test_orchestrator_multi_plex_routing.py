"""Which servers a full-library scan lists (#244: a job pinned to the second of two Plex servers must list that one)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs.orchestrator import run_processing
from media_preview_generator.servers.base import ServerConfig, ServerType

SETTINGS = "media_preview_generator.web.settings_manager.get_settings_manager"


def _full_scan_config(tmp_path, server_id_filter: str | None = None):
    """A full library scan: no webhook markers, the old flat Plex settings present."""
    return SimpleNamespace(
        webhook_paths=None,
        webhook_source=None,
        server_id_filter=server_id_filter,
        plex_url="http://plex-a.example:32400",
        plex_token="tok-a",
        plex_library_ids=None,
        plex_verify_ssl=True,
        plex_timeout=60,
        plex_config_folder="/plex",
        plex_libraries=[],
        path_mappings=[],
        exclude_paths=[],
        plex_bif_frame_interval=10,
        sort_by=None,
        gpu_threads=0,
        cpu_threads=1,
        working_tmp_folder=str(tmp_path / "work"),
    )


def _listed_servers(tmp_path, entries, *, pin=None) -> tuple[list[str], dict]:
    """Run a full scan over the saved ``entries``; the ids of the servers whose libraries were listed."""
    listed: list[str] = []
    processor = MagicMock()
    processor.list_canonical_paths.side_effect = lambda cfg, **kwargs: listed.append(cfg.id) or iter(())
    registry = MagicMock()
    registry.configs.return_value = [
        ServerConfig(id=sid, type=ServerType(stype), name=sid, enabled=enabled, url="http://test", auth={})
        for sid, stype, enabled in entries
    ]
    with (
        patch(SETTINGS) as settings,
        patch("media_preview_generator.servers.ServerRegistry.from_settings", return_value=registry),
        patch("media_preview_generator.processing.get_processor_for", return_value=processor),
    ):
        settings.return_value.get.return_value = [{"id": sid} for sid, _type, _enabled in entries]
        result = run_processing(_full_scan_config(tmp_path, pin), selected_gpus=[])
    return listed, result


@pytest.mark.parametrize(
    ("servers", "pin", "expected"),
    [
        ([("plex-a", "plex", True)], None, ["plex-a"]),
        ([("plex-a", "plex", True), ("plex-b", "plex", True)], "plex-b", ["plex-b"]),
        ([("plex-a", "plex", True), ("plex-b", "plex", True)], None, ["plex-a", "plex-b"]),
        ([("plex-a", "plex", False), ("plex-b", "plex", True)], None, ["plex-b"]),
        ([("plex-a", "plex", True), ("jf-1", "jellyfin", True)], None, ["plex-a", "jf-1"]),
        # A pin on a server that is off lists nothing, never the other Plex.
        ([("plex-a", "plex", True), ("plex-b", "plex", False)], "plex-b", []),
        ([("plex-a", "plex", True), ("emby-1", "emby", False)], "emby-1", []),
        ([("plex-a", "plex", True)], "plex-ghost", []),
    ],
    ids=[
        "single-plex",
        "pin-to-second-plex",
        "two-plex",
        "disabled-first-plex",
        "plex-plus-jellyfin",
        "pin-to-disabled-plex",
        "pin-to-disabled-emby",
        "pin-to-unknown-id",
    ],
)
def test_a_full_scan_lists_the_enabled_servers_the_job_names(tmp_path, servers, pin, expected):
    listed, result = _listed_servers(tmp_path, servers, pin=pin)

    assert listed == expected
    if not expected:
        assert result["warning"] == "No enabled server matches this job's server choice. Nothing was processed."


def test_settings_without_a_server_list_scan_the_plex_server_of_the_flat_settings(tmp_path):
    listed: list[str] = []
    processor = MagicMock()
    processor.list_canonical_paths.side_effect = lambda cfg, **kwargs: listed.append(cfg.url) or iter(())
    with (
        patch(SETTINGS) as settings,
        patch("media_preview_generator.processing.get_processor_for", return_value=processor),
    ):
        settings.return_value.get.return_value = None
        run_processing(_full_scan_config(tmp_path), selected_gpus=[])

    assert listed == ["http://plex-a.example:32400"]
