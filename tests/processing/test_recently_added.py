"""The Emby and Jellyfin Recently added scan, against the real clients with only their HTTP call replaced."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
import requests as http
from loguru import logger

from media_preview_generator.processing import get_processor_for
from media_preview_generator.processing._shared import LibrariesNotListedError
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers import EmbyServer, JellyfinServer, _embyish
from media_preview_generator.servers.base import Library, ServerConfig, ServerType

pytestmark = pytest.mark.parametrize("vendor", ["emby", "jellyfin"])

_TV = Library(id="tv", name="TV Shows", remote_paths=("/r/tv",), enabled=True)
_FILMS = Library(id="films", name="Films", remote_paths=("/r/films",), enabled=True)

Scan = Callable[..., tuple[list[ProcessableItem], list[dict]]]


def _row(item_id: str, *, hours_ago: float = 1, **fields: object) -> dict:
    added = datetime.now(UTC) - timedelta(hours=hours_ago)
    return {
        "Id": item_id,
        "Name": item_id,
        "Type": "Movie",
        "Path": f"/r/{item_id}.mkv",
        # The seven-digit fraction both servers send.
        "DateCreated": added.strftime("%Y-%m-%dT%H:%M:%S.1234567Z"),
        # The item's direct parent (a season or a folder), which is not its library.
        "ParentId": "season-9",
        **fields,
    }


@pytest.fixture
def scan(monkeypatch: pytest.MonkeyPatch) -> Scan:
    """Run the scan over ``rows`` (by library id, newest first); returns the items and each request's params."""

    def run(
        vendor: str, rows: dict[str | None, list[dict]], libraries: tuple[Library, ...]
    ) -> tuple[list[ProcessableItem], list[dict]]:
        server_type = ServerType(vendor)
        config = ServerConfig(
            id="srv", type=server_type, name="Test", enabled=True, url="http://test", auth={}, libraries=list(libraries)
        )
        client = {"emby": EmbyServer, "jellyfin": JellyfinServer}[vendor](config)
        requests: list[dict] = []

        def request(_method: str, _path: str, *, params: dict, **_kwargs: object) -> MagicMock:
            requests.append(params)
            start = params.get("StartIndex", 0)
            page = rows[params.get("ParentId")][start : start + params["Limit"]]
            return MagicMock(json=MagicMock(return_value={"Items": page}))

        monkeypatch.setattr(client, "_request", request)
        processor = get_processor_for(server_type)
        monkeypatch.setattr(processor, "_make_client", lambda _config: client)
        return list(processor.scan_recently_added(config, lookback_hours=24)), requests

    return run


def _ids(items: list[ProcessableItem]) -> list[str]:
    return [item.item_id_by_server["srv"] for item in items]


def test_a_bulk_import_larger_than_one_page_is_listed_whole(vendor: str, scan: Scan, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(_embyish, "_LIST_ITEMS_PAGE_SIZE", 3)
    recent = [_row(f"new-{n}") for n in range(8)]

    items, requests = scan(vendor, {"films": recent}, (_FILMS,))

    assert _ids(items) == [row["Id"] for row in recent]
    assert [(r["StartIndex"], r["Limit"]) for r in requests] == [(0, 3), (3, 3), (6, 3)]


def test_paging_stops_at_the_first_item_older_than_the_window(vendor: str, scan: Scan, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(_embyish, "_LIST_ITEMS_PAGE_SIZE", 3)
    rows = [_row(f"new-{n}") for n in range(4)] + [_row(f"old-{n}", hours_ago=72) for n in range(20)]

    items, requests = scan(vendor, {"films": rows}, (_FILMS,))

    assert _ids(items) == ["new-0", "new-1", "new-2", "new-3"]
    assert len(requests) == 2
    assert {(r["SortBy"], r["SortOrder"]) for r in requests} == {("DateCreated", "Descending")}


@pytest.mark.parametrize("added", ["", "not a date", None])
def test_an_item_whose_added_date_cant_be_read_is_left_out_and_the_rest_are_listed(
    vendor: str, scan: Scan, monkeypatch: pytest.MonkeyPatch, added: str | None
):
    monkeypatch.setattr(_embyish, "_LIST_ITEMS_PAGE_SIZE", 2)
    rows = [_row("before"), _row("undated", DateCreated=added), _row("after")]
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="DEBUG")
    try:
        items, _requests = scan(vendor, {"films": rows}, (_FILMS,))
    finally:
        logger.remove(sink)

    assert _ids(items) == ["before", "after"]
    assert any("undated" in message and "added date" in message for message in messages)


def test_an_episode_is_titled_as_a_full_scan_titles_it(vendor: str, scan: Scan):
    episode = _row("ep", Type="Episode", Name="Pilot", SeriesName="Show", ParentIndexNumber=1, IndexNumber=2)
    nameless = _row("clip", Name=None)

    items, _requests = scan(vendor, {"tv": [episode, nameless]}, (_TV,))

    assert [item.title for item in items] == ["Show S01E02", "/r/clip.mkv"]


def test_an_items_library_is_the_one_it_was_listed_from(vendor: str, scan: Scan):
    items, _requests = scan(vendor, {"tv": [_row("ep")], "films": [_row("film")]}, (_TV, _FILMS))

    assert {item.item_id_by_server["srv"]: item.library_id for item in items} == {"ep": "tv", "film": "films"}


def test_an_items_library_is_unknown_when_no_library_list_is_saved(vendor: str, scan: Scan):
    items, requests = scan(vendor, {None: [_row("film")]}, ())

    assert [item.library_id for item in items] == [None]
    assert "ParentId" not in requests[0]


def test_a_library_that_cant_be_listed_is_reported_not_taken_as_nothing_new(
    vendor: str, scan: Scan, monkeypatch: pytest.MonkeyPatch
):
    """``rows`` has no entry for the library, so the request fails on every try."""
    monkeypatch.setattr(_embyish.time, "sleep", lambda _seconds: None)

    class Down(dict):
        def __getitem__(self, _library_id: str) -> list[dict]:
            raise http.ConnectionError("connection refused")

    with pytest.raises(LibrariesNotListedError, match="Films .*connection refused"):
        scan(vendor, Down(), (_FILMS,))
