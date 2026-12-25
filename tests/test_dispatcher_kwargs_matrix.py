"""Full kwargs matrix the orchestrator sends to process_canonical_path.

Boundary-call assertion blindness: a test that only checks
``mock.assert_called_once()`` misses wrong kwargs. A dispatcher →
``process_canonical_path`` regression once hid because the test checked
``kwargs["canonical_path"]`` and ignored ``kwargs["server_id_filter"]``.

``test_full_pin_matrix`` checks the server pin of both calls (the check and the generation) for every cell, and
the other arguments of the generation call. The other tests pin how one Config or item field is forwarded.

    server_type ∈ {Plex, Emby, Jellyfin}   ×   caller pin ∈ {None, explicit-id}

In the orchestrator the pin-precedence rules are:

    1. Caller-supplied server_id_filter ALWAYS wins
    2. No caller pin + non-Plex originator → scope to that originator
    3. No caller pin + Plex originator → fan out (server_id_filter=None)

So the expected ``server_id_filter`` per cell:

    | originator | caller_pin   | expected forward    |
    |-----------|---------------|---------------------|
    | Plex      | None          | None (fan out)      |
    | Plex      | "any-id"      | "any-id"            |
    | Emby      | None          | <emby cfg id>       |
    | Emby      | "any-id"      | "any-id"            |
    | Jellyfin  | None          | <jelly cfg id>      |
    | Jellyfin  | "any-id"      | "any-id"            |
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.processing.publish_results import MultiServerStatus
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerType
from tests.helpers.scan import run_full_scan, scan_config, scan_server


def _drive_dispatcher(
    *,
    server_type: ServerType,
    caller_pin: str | None,
    item_kwargs: dict | None = None,
    regenerate: bool = False,
) -> SimpleNamespace:
    """Scan one server holding one file that needs generation.

    Returns:
        The ``check`` and ``generate`` calls' kwargs, with the ``registry`` and ``config`` the scan was given.
    """
    # A pinned scan only lists the pinned server, so the server takes the pin's id.
    server_id = caller_pin if caller_pin else f"{server_type.value}-only"
    item = ProcessableItem(canonical_path="/data/movies/x.mkv", server_id=server_id, **(item_kwargs or {}))

    def _pcp(**kwargs):
        if kwargs.get("check_only"):
            return MagicMock(status=MultiServerStatus.NEEDS_GENERATION, publishers=[])
        return MagicMock(publishers=[])

    # run_processing derives the scan's server_id_filter from config.server_id_filter, and the per-item pin reads
    # the config, so both carry the pin.
    scan = run_full_scan(
        [scan_server(server_id, server_type)],
        {server_id: [item]},
        config=scan_config(server_id_filter=caller_pin, regenerate_thumbnails=regenerate),
        process=_pcp,
        server_id_filter=caller_pin,
    )

    calls = [c.kwargs for c in scan.process.call_args_list]
    assert [bool(c.get("check_only")) for c in calls] == [True, False], calls
    return SimpleNamespace(check=calls[0], generate=calls[1], registry=scan.registry, config=scan.config)


class TestRegenerateKwarg:
    @pytest.mark.parametrize("regenerate", [False, True])
    def test_both_calls_get_the_configs_regenerate(self, regenerate):
        drive = _drive_dispatcher(server_type=ServerType.PLEX, caller_pin=None, regenerate=regenerate)

        assert drive.check["regenerate"] is regenerate
        assert drive.generate["regenerate"] is regenerate


class TestItemFieldsPropagate:
    """The item's ids reach both calls, so a vendor webhook needs no lookup by path."""

    def test_item_id_by_server_hint_propagates(self):
        drive = _drive_dispatcher(
            server_type=ServerType.PLEX,
            caller_pin=None,
            item_kwargs={"item_id_by_server": {"plex-only": "rk-12345"}},
        )

        assert drive.check["item_id_by_server"] == {"plex-only": "rk-12345"}
        assert drive.generate["item_id_by_server"] == {"plex-only": "rk-12345"}

    def test_item_id_by_server_none_when_unset(self):
        drive = _drive_dispatcher(server_type=ServerType.PLEX, caller_pin=None)

        assert drive.check["item_id_by_server"] is None
        assert drive.generate["item_id_by_server"] is None


@pytest.mark.parametrize(
    "server_type,caller_pin,expected_forward",
    [
        (ServerType.PLEX, None, None),
        (ServerType.PLEX, "explicit", "explicit"),
        (ServerType.EMBY, None, "emby-only"),
        (ServerType.EMBY, "explicit", "explicit"),
        (ServerType.JELLYFIN, None, "jellyfin-only"),
        (ServerType.JELLYFIN, "explicit", "explicit"),
    ],
    ids=[
        "plex_no_pin_fans_out",
        "plex_with_pin_pin_wins",
        "emby_no_pin_scopes_to_originator",
        "emby_with_pin_pin_wins",
        "jellyfin_no_pin_scopes_to_originator",
        "jellyfin_with_pin_pin_wins",
    ],
)
def test_full_pin_matrix(server_type, caller_pin, expected_forward):
    drive = _drive_dispatcher(server_type=server_type, caller_pin=caller_pin)

    assert drive.check["server_id_filter"] == expected_forward
    kwargs = drive.generate
    assert kwargs["server_id_filter"] == expected_forward
    assert kwargs["canonical_path"] == "/data/movies/x.mkv"
    assert kwargs["registry"] is drive.registry
    assert kwargs["config"] is drive.config
    assert kwargs["item_id_by_server"] is None
    assert kwargs["regenerate"] is False
    assert kwargs["gpu"] is None
    assert kwargs["gpu_device_path"] is None
    assert callable(kwargs["progress_callback"])
    assert kwargs["cancel_check"]() is False
