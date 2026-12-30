"""A fake library listing for each vendor, and a full scan run through the real adapters.

Only server I/O and the dispatcher are faked. A row is a dict with ``id``, ``added`` (a datetime) and ``paths``
(one per version of the item), and optionally ``title``, ``year``, ``series`` and ``season``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qsl, urlsplit
from xml.etree import ElementTree

import pytest

from media_preview_generator.jobs import orchestrator
from media_preview_generator.processing import get_processor_for
from media_preview_generator.servers import EmbyServer, JellyfinServer, PlexServer
from media_preview_generator.servers.base import Library, ServerConfig, ServerType

_CLASSES = {ServerType.PLEX: PlexServer, ServerType.EMBY: EmbyServer, ServerType.JELLYFIN: JellyfinServer}
# Smaller than the libraries the tests list, so a paged listing is asked more than once.
_PAGE_SIZE = 2


def _sorted_rows(rows: list[dict], newest_first: bool | None) -> list[dict]:
    """The rows as the server lists them: as given when no order is asked, else by added date."""
    if newest_first is None:
        return list(rows)
    return sorted(rows, key=lambda row: row["added"], reverse=newest_first)


def _plex_video(row: dict) -> str:
    # One title for every show: seasons must be told apart by the show's id.
    attrs = {
        "ratingKey": row["id"],
        "title": row.get("title", row["id"]),
        "addedAt": int(row["added"].timestamp()),
        "year": row.get("year"),
        "grandparentRatingKey": row.get("series"),
        "parentIndex": row.get("season"),
        "index": 1,
        "grandparentTitle": "Series",
    }
    given = " ".join(f'{name}="{value}"' for name, value in attrs.items() if value is not None)
    parts = "".join(f'<Media><Part file="{path}"/></Media>' for path in row["paths"])
    return f"<Video {given}>{parts}</Video>"


def fake_server(
    monkeypatch: pytest.MonkeyPatch,
    server_type: ServerType,
    libraries: list[Library],
    rows: dict[str, list[dict]],
    *,
    path_mappings: list[dict] | None = None,
) -> tuple[ServerConfig, list[dict]]:
    """One server of ``server_type`` listing ``rows`` (by library id), with its real client and processor.

    A library of kind ``movie`` (or none) lists movies, any other kind lists episodes.

    Returns:
        The server's config, and the list every listing query is recorded in: Plex's ``section``, ``type``, ``sort``
        and ``start``, or the ``/Items`` params of Emby and Jellyfin.
    """
    server_cfg = ServerConfig(
        id="server",
        type=server_type,
        name="Test",
        enabled=True,
        url="http://test",
        auth={},
        path_mappings=path_mappings or [],
    )
    client = _CLASSES[server_type](server_cfg)
    monkeypatch.setattr(client, "list_libraries", lambda: libraries)
    monkeypatch.setattr(get_processor_for(server_type), "_make_client", lambda cfg: client)
    kinds = {lib.id: "movie" if lib.kind in (None, "", "movie") else "episode" for lib in libraries}
    queries: list[dict] = []

    if server_type is ServerType.PLEX:
        monkeypatch.setattr("media_preview_generator.servers.plex_library._LIST_ITEMS_PAGE_SIZE", _PAGE_SIZE)

        def query(key: str, *, headers: dict[str, str]) -> ElementTree.Element:
            url = urlsplit(key)
            section, params = url.path.split("/")[3], dict(parse_qsl(url.query))
            start = int(headers["X-Plex-Container-Start"])
            queries.append({"section": section, "start": start, **params})
            newest_first = {"addedAt:desc,id:asc": True, "addedAt:asc,id:asc": False}.get(params.get("sort", ""))
            listed = _sorted_rows(rows[section], newest_first)[start : start + int(headers["X-Plex-Container-Size"])]
            return ElementTree.fromstring(f"<MediaContainer>{''.join(map(_plex_video, listed))}</MediaContainer>")

        connection = MagicMock()
        connection.library.sections.return_value = [
            MagicMock(key=library.id, title=library.name, METADATA_TYPE=kinds[library.id]) for library in libraries
        ]
        connection.query.side_effect = query
        monkeypatch.setattr(client, "connect", lambda: connection)
        return server_cfg, queries

    monkeypatch.setattr("media_preview_generator.servers._embyish._LIST_ITEMS_PAGE_SIZE", _PAGE_SIZE)

    def request(method: str, path: str, *, params: dict, **kwargs: object) -> MagicMock:
        assert method == "GET" and path == "/Items"
        queries.append(params)
        response = MagicMock()
        if "Ids" in params:
            row = next(row for listed in rows.values() for row in listed if row["id"] == params["Ids"])
            sources = [{"Id": f"{row['id']}-{n}", "Path": path} for n, path in enumerate(row["paths"])]
            response.json.return_value = {"Items": [{"MediaSources": sources}]}
            return response
        newest_first = params["SortOrder"] == "Descending" if params.get("SortBy") == "DateCreated" else None
        listed = _sorted_rows(rows[params["ParentId"]], newest_first)
        start = params["StartIndex"]
        response.json.return_value = {
            "TotalRecordCount": len(listed),
            "Items": [
                {
                    "Id": row["id"],
                    "Name": row.get("title", row["id"]),
                    "Path": row["paths"][0],
                    "MediaSourceCount": len(row["paths"]),
                    "Type": kinds[params["ParentId"]].title(),
                    "SeriesId": row.get("series"),
                    "ParentIndexNumber": row.get("season"),
                    "ProductionYear": row.get("year"),
                    "DateCreated": row["added"].isoformat(),
                }
                for row in listed[start : start + _PAGE_SIZE]
            ],
        }
        return response

    monkeypatch.setattr(client, "_request", request)
    return server_cfg, queries


def run_scan(monkeypatch: pytest.MonkeyPatch, server_cfg: ServerConfig, config: SimpleNamespace) -> SimpleNamespace:
    """Run a full scan of ``server_cfg``.

    Returns:
        ``items`` (what was dispatched), the ``dispatch`` mock, the scan's ``counts`` and its ``warnings``.
    """
    registry = MagicMock()
    registry.configs.return_value = [server_cfg]
    dispatch = MagicMock(return_value={"completed": 0, "failed": 0, "cancelled": False})
    warnings: list[str] = []
    monkeypatch.setattr(orchestrator, "build_multi_server_registry", lambda: registry)
    monkeypatch.setattr(orchestrator, "_dispatch_processable_items", dispatch)
    counts = orchestrator._run_full_scan_multi_server(config, selected_gpus=[], warnings_out=warnings)
    items = [item for cfg, item in dispatch.call_args.args[0]] if dispatch.called else []
    return SimpleNamespace(items=items, dispatch=dispatch, counts=counts, warnings=warnings)
