"""Run the multi-server full scan against canned per-server listings."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from media_preview_generator.jobs.orchestrator import _run_full_scan_multi_server
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerConfig, ServerType
from media_preview_generator.worker_groups import groups_from_legacy

# What one server lists: its items, or a callable that returns them (or raises) when the server is listed.
Listing = Iterable[ProcessableItem] | Callable[[], Iterable[ProcessableItem]]


def scan_server(server_id: str, server_type: ServerType = ServerType.JELLYFIN, *, enabled: bool = True) -> ServerConfig:
    return ServerConfig(
        id=server_id,
        type=server_type,
        name=f"Test {server_type.value}",
        enabled=enabled,
        url="http://test",
        auth={"access_token": "t"},
    )


def scan_config(**fields: object) -> SimpleNamespace:
    """The Config attributes a scan reads; ``fields`` adds or overrides them."""
    defaults = {
        "gpu_threads": 0,
        "cpu_threads": 1,
        # A scan removes this folder when it finishes. Nothing can be created under the null device, so no test
        # deletes a folder of this host; a test that needs a real one passes its own.
        "working_tmp_folder": os.path.join(os.devnull, "work"),
        "plex_url": "",
        "plex_token": "",
        "webhook_paths": None,
        "server_id_filter": None,
        "library_ids_by_server": None,
        "regenerate_thumbnails": False,
        "retry_owed": {},
        "webhook_source": None,
        "webhook_deleted_paths": None,
        "routing_rules": {},
    }
    config = {**defaults, **fields}
    config.setdefault("worker_groups", groups_from_legacy({"cpu_threads": config["cpu_threads"]}))
    return SimpleNamespace(**config)


def fake_registry(configs: Iterable[ServerConfig]) -> MagicMock:
    by_id = {cfg.id: cfg for cfg in configs}
    registry = MagicMock()
    registry.configs.return_value = list(by_id.values())
    registry.get_config.side_effect = by_id.get
    return registry


def fake_processor(listings: dict[str, Listing]) -> MagicMock:
    """One vendor processor for every server, listing what ``listings`` holds for the server's id."""

    def _list(server_cfg: ServerConfig, **_: object) -> Iterable[ProcessableItem]:
        listing = listings.get(server_cfg.id, [])
        return iter(listing() if callable(listing) else listing)

    processor = MagicMock()
    processor.list_canonical_paths.side_effect = _list
    processor.scan_recently_added.side_effect = _list
    return processor


def listed_server_ids(processor: MagicMock) -> list[str]:
    return [c.args[0].id for c in processor.list_canonical_paths.call_args_list]


def run_full_scan(
    servers: Iterable[ServerConfig],
    listings: dict[str, Listing],
    *,
    config: SimpleNamespace | None = None,
    process: Callable | None = None,
    **scan_kwargs: object,
) -> SimpleNamespace:
    """Run ``_run_full_scan_multi_server`` with the registry, the listings and ``process_canonical_path`` faked.

    Args:
        servers: The configured servers, disabled ones included.
        listings: Items per server id. A server that isn't named lists nothing.
        config: The job's Config; :func:`scan_config` when not given.
        process: ``side_effect`` for ``process_canonical_path``. Without it every call returns a result with no
            publishers.
        **scan_kwargs: Passed to the scan.

    Returns:
        ``counts``, the ``process`` mock, the ``processor`` mock, the ``registry`` and the ``config``.
    """
    registry = fake_registry(servers)
    processor = fake_processor(listings)
    config = config if config is not None else scan_config()
    process_mock = MagicMock(side_effect=process, return_value=MagicMock(publishers=[]))
    with (
        patch("media_preview_generator.jobs.orchestrator.build_multi_server_registry", return_value=registry),
        patch("media_preview_generator.processing.get_processor_for", return_value=processor),
        patch("media_preview_generator.processing.multi_server.process_canonical_path", process_mock),
    ):
        counts = _run_full_scan_multi_server(config, selected_gpus=[], **scan_kwargs)
    return SimpleNamespace(counts=counts, process=process_mock, processor=processor, registry=registry, config=config)
