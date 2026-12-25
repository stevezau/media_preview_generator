"""Real full-scan routing, processor filtering, and adapter metadata extraction."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.jobs import orchestrator
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from tests.helpers.full_scan import fake_server, run_scan_by_route

VENDOR_ROUTES = [
    ("plex", "single_plex"),
    ("plex", "multi_server"),
    ("emby", "multi_server"),
    ("jellyfin", "multi_server"),
]
LISTED_ITEMS = 8  # paths the three fake libraries hold before any filter


def _full_scan(
    monkeypatch: pytest.MonkeyPatch, vendor: str, route: str, config: SimpleNamespace
) -> tuple[SimpleNamespace, list[tuple], list[dict]]:
    """Run a full scan of three fake libraries through the real adapter of ``vendor``.

    Returns:
        The scan (:func:`run_scan_by_route`), each library's "Filters kept" log arguments and the listing queries.
    """
    libraries = [
        Library(id=key, name=key, remote_paths=("/remote",), kind=kind)
        for key, kind in (("movies", "movie"), ("shows", "show"), ("shows2", "show"))
    ]
    now = datetime.now(UTC)
    rows = {
        "movies": [
            {"id": "film", "year": 2024, "paths": ["/remote/film.mkv", "/remote/film-4k.mkv"]},
            {"id": "old-film", "year": 2010},
        ],
        "shows": [
            {"id": "a1", "series": "a", "season": 1},
            {"id": "a3", "series": "a", "season": 3, "old": True},
            {"id": "b2", "series": "b", "season": 2},
            {"id": "b-special", "series": "b", "season": 0},
        ],
        # Stable show IDs still must not merge season sets across libraries.
        "shows2": [{"id": "a2-other-library", "series": "a", "season": 2}],
    }
    for records in rows.values():
        for row in records:
            row["added"] = now - timedelta(days=30 if row.get("old") else 1)
            row.setdefault("paths", [f"/remote/{row['id']}.mkv"])
    server_cfg, queries = fake_server(
        monkeypatch,
        ServerType(vendor),
        libraries,
        rows,
        path_mappings=[{"remote_prefix": "/remote", "local_prefix": "/local"}],
    )
    log = MagicMock()
    monkeypatch.setattr("media_preview_generator.processing._shared.logger.info", log)
    scan = run_scan_by_route(monkeypatch, route, server_cfg, config)
    summaries = [call.args for call in log.call_args_list if call.args and str(call.args[0]).startswith("Filters kept")]
    return scan, summaries, queries


def _filters(**overrides: object) -> SimpleNamespace:
    values = dict(sort_by="newest", added_filter="last_days", added_last_days=7, latest_seasons=1, movie_year_from=2020)
    return SimpleNamespace(**{**values, **overrides})


@pytest.mark.parametrize(("vendor", "route"), VENDOR_ROUTES)
def test_filters_reach_real_adapters_before_dispatch(monkeypatch: pytest.MonkeyPatch, vendor: str, route: str) -> None:
    scan, summaries, queries = _full_scan(monkeypatch, vendor, route, _filters())

    assert scan.warnings == []
    if vendor != "plex":
        fields = "Path,MediaSourceCount,DateCreated,OriginalTitle" + (",ProductionYear" if vendor == "emby" else "")
        assert {query["Fields"] for query in queries if "Ids" not in query} == {fields}
        # Only the item with two versions is asked for its media sources.
        assert [query["Ids"] for query in queries if "Ids" in query] == ["film"]
    expected = ["/local/film.mkv", "/local/film-4k.mkv", "/local/b2.mkv", "/local/a2-other-library.mkv"]
    assert [item.canonical_path for item in scan.items] == expected
    assert len(summaries) == 3
    assert sum(args[1] for args in summaries) == len(expected)
    assert sum(args[2] for args in summaries) == LISTED_ITEMS - len(expected)


@pytest.mark.parametrize(("vendor", "route"), VENDOR_ROUTES)
def test_a_filter_that_matches_nothing_dispatches_nothing(
    monkeypatch: pytest.MonkeyPatch, vendor: str, route: str
) -> None:
    config = _filters(added_filter="date_range", added_from="9999-12-31", added_to="9999-12-31")

    scan, summaries, _queries = _full_scan(monkeypatch, vendor, route, config)

    assert scan.items == []
    scan.dispatch.assert_not_called()
    assert scan.warnings == []
    if route == "single_plex":
        assert scan.counts["processed"] == scan.counts["failed"] == 0
    else:
        assert all(value == 0 for value in scan.counts.values())
    assert len(summaries) == 3
    assert sum(args[1] for args in summaries) == 0
    assert sum(args[2] for args in summaries) == LISTED_ITEMS


def test_relative_cutoff_is_shared_across_servers_and_fresh_for_each_run(monkeypatch: pytest.MonkeyPatch) -> None:
    servers = [
        ServerConfig(id=name, type=ServerType.PLEX, name=name, enabled=True, url="http://test", auth={})
        for name in ("first", "second")
    ]
    registry = MagicMock()
    registry.configs.return_value = servers
    monkeypatch.setattr(orchestrator, "_build_multi_server_registry", lambda: registry)
    snapshots = []
    processor = MagicMock()

    def enumerate_items(cfg: ServerConfig, **kwargs: object):
        snapshots.append(kwargs["filters"])
        return iter(())

    processor.list_canonical_paths.side_effect = enumerate_items
    monkeypatch.setattr("media_preview_generator.processing.get_processor_for", lambda vendor: processor)
    config = SimpleNamespace(added_filter="last_days", added_last_days=30)
    orchestrator._run_full_scan_multi_server(config, selected_gpus=[])
    orchestrator._run_full_scan_multi_server(config, selected_gpus=[])
    assert snapshots[0] is snapshots[1]
    assert snapshots[2] is snapshots[3]
    assert snapshots[0] is not snapshots[2]
    assert snapshots[0].now < snapshots[2].now
    assert all(snapshot.added_last_days == 30 for snapshot in snapshots)


def test_recently_added_automation_does_not_apply_full_scan_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    from media_preview_generator.processing.types import ProcessableItem

    server = ServerConfig(id="server", type=ServerType.JELLYFIN, name="Test", enabled=True, url="http://test", auth={})
    registry = MagicMock()
    registry.configs.return_value = [server]
    monkeypatch.setattr(orchestrator, "_build_multi_server_registry", lambda: registry)
    processor = MagicMock()
    media = ProcessableItem(canonical_path="/media/old-season.mkv", server_id="server")
    processor.scan_recently_added.return_value = iter([media])
    monkeypatch.setattr("media_preview_generator.processing.get_processor_for", lambda vendor: processor)
    dispatch = MagicMock(return_value={})
    monkeypatch.setattr(orchestrator, "_dispatch_processable_items", dispatch)
    orchestrator._run_recently_added_multi_server(
        SimpleNamespace(added_filter="last_days", added_last_days=1, latest_seasons=1, movie_year_from=9999),
        selected_gpus=[],
        lookback_hours=24,
    )
    processor.scan_recently_added.assert_called_once_with(server, lookback_hours=24, library_ids=None)
    processor.list_canonical_paths.assert_not_called()
    assert dispatch.call_args.args[0] == [(server, media)]
