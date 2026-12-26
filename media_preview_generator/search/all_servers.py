"""One search over every media server, merged into one list: what Manual Generation offers as the user types."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from loguru import logger

from ..markers.external_ids import EPISODE_CODE_RE
from ..path_mapping import apply_path_mappings
from ..servers import ServerRegistry
from ..servers.base import MediaSuggestion, ServerConfig

RESULT_LIMIT = 25

_MAX_SEARCHES_AT_ONCE = 8

# The order results are listed in; each kind keeps the order its server ranked it in.
_KIND_RANK = {"show": 0, "movie": 1, "clip": 2, "episode": 3}


def search_all_servers(media_servers: object, query: str, server_id: str = "") -> list[dict[str, Any]]:
    """Search the enabled media servers for shows, movies, clips and episodes.

    Args:
        media_servers: The saved ``media_servers`` setting.
        query: What the user typed.
        server_id: Search only this server; empty for every enabled one.

    Returns:
        Up to ``RESULT_LIMIT`` rows of ``{kind, title, year, paths, child_count, servers: [{id, name, type}]}``.
        ``paths`` are local (a show's folders, anything else's file), and an item several servers report is one row.
    """
    rows = _merge(_search_each_server(media_servers, query, server_id))
    # A show-name query brings back a few of its episodes from Plex and Jellyfin and all of them from Emby. The show's
    # row covers them, unless the query names an episode.
    if not EPISODE_CODE_RE.search(query):
        rows = _without_episodes_of_listed_shows(rows)
    rows.sort(key=lambda row: _KIND_RANK.get(row["kind"], len(_KIND_RANK)))
    return rows[:RESULT_LIMIT]


def _search_each_server(
    media_servers: object, query: str, server_id: str
) -> list[tuple[ServerConfig, list[MediaSuggestion]]]:
    """Each server's hits, in the saved order of the servers. All are asked at once, as one search takes seconds; a
    server whose search fails is left out."""
    registry = ServerRegistry.from_settings(media_servers)
    targets = []
    for cfg in registry.configs():
        if not cfg.enabled or (server_id and cfg.id != server_id):
            continue
        server = registry.get(cfg.id)
        if server is not None:
            targets.append((cfg, server))
    if not targets:
        return []

    def search(target: tuple) -> tuple[ServerConfig, list[MediaSuggestion]] | None:
        cfg, server = target
        try:
            return cfg, server.search_suggestions(query, limit=RESULT_LIMIT)
        except Exception as exc:
            logger.warning(
                "Media search on server {!r} failed ({}: {}). Other servers still return results; "
                "verify this server's URL/credentials on the Servers page.",
                cfg.name,
                type(exc).__name__,
                exc,
            )
            return None

    with ThreadPoolExecutor(max_workers=min(len(targets), _MAX_SEARCHES_AT_ONCE)) as pool:
        return [found for found in pool.map(search, targets) if found is not None]


def _merge(found: list[tuple[ServerConfig, list[MediaSuggestion]]]) -> list[dict[str, Any]]:
    """One row per item, however many servers report it.

    Rows are matched by kind and title, not by paths: Plex lists a show's folders in one hit, Emby one merged folder,
    and Jellyfin a hit per folder. A row's ``paths`` are every server's, so picking it covers the whole show. The year
    only keeps two rows apart when both are known and differ (a remake), as Emby and Jellyfin often leave it out. A clip
    is matched by its file: every phone has an IMG_0001.
    """
    rows: list[dict[str, Any]] = []
    same_title: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for cfg, suggestions in found:
        mappings = list(cfg.path_mappings or [])
        server_tag = {"id": cfg.id, "name": cfg.name, "type": cfg.type.value}
        for hit in suggestions:
            paths = _local_paths(hit, mappings)
            if not paths:
                continue
            identity = paths[0] if hit.kind == "clip" else _plain_title(hit.title)
            candidates = same_title.setdefault((hit.kind, identity), [])
            row = next((r for r in candidates if r["year"] is None or hit.year is None or r["year"] == hit.year), None)
            if row is None:
                row = {
                    "kind": hit.kind,
                    "title": hit.title,
                    "year": hit.year,
                    "paths": paths,
                    "child_count": hit.child_count,
                    "servers": [server_tag],
                }
                candidates.append(row)
                rows.append(row)
                continue
            row["paths"] += [path for path in paths if path not in row["paths"]]
            if server_tag not in row["servers"]:
                row["servers"].append(server_tag)
            # One server's year or episode count fills in for another that leaves it out.
            if row["year"] is None:
                row["year"] = hit.year
            if row["child_count"] is None:
                row["child_count"] = hit.child_count
    return rows


def _local_paths(hit: MediaSuggestion, mappings: list[dict]) -> list[str]:
    """Every local path a hit's paths can be: one remote folder can map to several local mounts."""
    local = [
        path for remote in hit.remote_paths if remote for path in apply_path_mappings(remote, mappings) or [remote]
    ]
    return list(dict.fromkeys(local))


def _without_episodes_of_listed_shows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    shows = {_plain_title(row["title"]) for row in rows if row["kind"] == "show"}
    return [row for row in rows if row["kind"] != "episode" or _plain_title(_show_of(row["title"])) not in shows]


def _show_of(episode_title: str) -> str:
    """The show's name in an episode hit's title ("Show S01E02 Title")."""
    code = EPISODE_CODE_RE.search(episode_title)
    return episode_title[: code.start()].strip() if code else episode_title


def _plain_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())
