"""Processing order reaches the vendor query through both full-scan routes."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.jobs import orchestrator
from media_preview_generator.servers.base import Library, ServerType
from tests.helpers.full_scan import fake_server, run_scan_by_route


@pytest.mark.parametrize("sort_by", ["newest", "oldest", "default", None, "random"])
@pytest.mark.parametrize(
    ("route", "vendor"),
    [
        (route, vendor)
        for vendor in ("plex_movie", "plex_episode", "emby", "jellyfin")
        for route in ("single_plex", "multi_server")
        # Non-Plex scans always use the multi-server route.
        if route == "multi_server" or vendor.startswith("plex")
    ],
)
def test_full_scan_submits_requested_order(
    monkeypatch: pytest.MonkeyPatch, sort_by: str | None, route: str, vendor: str
) -> None:
    """Mock only server I/O and dispatch, keeping processors and adapters real.

    Server order deliberately differs from added-date order. Emby/Jellyfin
    span pages, so forgetting the sort on a later page also fails this test.
    """
    server_type = ServerType.PLEX if vendor.startswith("plex") else ServerType(vendor)
    kind = vendor.split("_")[1] if server_type is ServerType.PLEX else "movie"
    libraries = [Library(id=key, name=key, enabled=True, remote_paths=("/media",), kind=kind) for key in ("1", "2")]
    # Alphabetical/server order is middle, old, new, not added-date order.
    original_ids = ["middle", "old", "new"]
    now = datetime.now(UTC)
    age_days = {"new": 1, "middle": 2, "old": 3}
    rows = {
        library.id: [
            {
                "id": f"{library.id}-{item_id}",
                "added": now - timedelta(days=age_days[item_id]),
                "paths": [f"/media/{library.id}-{item_id}.mkv"],
                "season": 1,
            }
            for item_id in original_ids
        ]
        for library in libraries
    }
    server_cfg, query_calls = fake_server(monkeypatch, server_type, libraries, rows)
    config = SimpleNamespace(sort_by=sort_by, plex_library_ids=None)
    shuffle = MagicMock(side_effect=lambda items: items.reverse())
    monkeypatch.setattr(orchestrator.random, "Random", lambda: SimpleNamespace(shuffle=shuffle))

    items = run_scan_by_route(monkeypatch, route, server_cfg, config).items

    expected_ids = {"newest": ["new", "middle", "old"], "oldest": ["old", "middle", "new"]}.get(sort_by, original_ids)
    expected_paths = [f"/media/{library.id}-{item_id}.mkv" for library in libraries for item_id in expected_ids]
    if sort_by == "random":
        expected_paths.reverse()
        shuffle.assert_called_once()
    else:
        shuffle.assert_not_called()
    assert [item.canonical_path for item in items] == expected_paths
    assert len(query_calls) == (2 if server_type is ServerType.PLEX else 4)
    for query in query_calls:
        if server_type is ServerType.PLEX:
            expected_query = {"container_start": 0, "container_size": 1000, "maxresults": 1000}
            if vendor == "plex_episode":
                expected_query["libtype"] = "episode"
            if sort_by in ("newest", "oldest"):
                expected_query["sort"] = "addedAt:desc" if sort_by == "newest" else "addedAt:asc"
            assert query == expected_query
        elif sort_by in ("newest", "oldest"):
            assert query["SortBy"] == "DateCreated"
            assert query["SortOrder"] == ("Descending" if sort_by == "newest" else "Ascending")
        else:
            assert "SortBy" not in query and "SortOrder" not in query


@pytest.mark.parametrize("route", ["single_plex", "multi_server"])
def test_a_file_in_two_plex_libraries_is_sent_once_naming_no_item(monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    """Each of its two Plex items has its own chapters, so the one job handles both (#420)."""
    libraries = [Library(id=key, name=key, enabled=True, remote_paths=("/media",), kind="movie") for key in ("1", "2")]
    added = datetime.now(UTC)
    rows = {
        library.id: [
            {"id": f"{library.id}0", "added": added, "paths": ["/media/Film.mkv"]},
            {"id": f"{library.id}1", "added": added, "paths": [f"/media/Other{library.id}.mkv"]},
        ]
        for library in libraries
    }
    server_cfg, _queries = fake_server(monkeypatch, ServerType.PLEX, libraries, rows)
    config = SimpleNamespace(sort_by=None, plex_library_ids=None)

    items = run_scan_by_route(monkeypatch, route, server_cfg, config).items

    assert [(item.canonical_path, item.server_id, item.item_id_by_server) for item in items] == [
        ("/media/Film.mkv", "server", {}),
        ("/media/Other1.mkv", "server", {"server": "11"}),
        ("/media/Other2.mkv", "server", {"server": "21"}),
    ]
