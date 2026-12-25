"""Where each server keeps a file's preview, and what that preview holds.

Plex keeps a BIF in its config folder under the file's bundle hash (one lookup of the item and one of its parts), Emby
a BIF next to the video, Jellyfin tile sheets next to the video or in its own config folder. Only the rows that need a
server's answer wait for it (``lookups.ask_each``).
"""

from __future__ import annotations

import os
import re
import struct
from datetime import UTC, datetime
from typing import Any

from loguru import logger
from PIL import Image

from ..bif_reader import BIF_MAGIC, read_bif_metadata
from ..config import resolve_frame_interval, resolve_preview_width
from ..servers.base import ServerConfig, ServerType
from ..servers.ownership import OwnershipMatch, apply_path_mappings
from ..utils import log_failure
from .lookups import LOOKUP_TIMEOUT_S, Owner, ask_each, find_item_id

_KINDS = {ServerType.PLEX: "bif", ServerType.EMBY: "bif", ServerType.JELLYFIN: "trickplay"}
# A header interval this far from the file's length divided by its frames is not the file's: the length wins.
_INTERVAL_TOLERANCE = 0.25
_SHEET_DIR_RE = re.compile(r"^\s*(\d+)\s*-\s*(\d+)x(\d+)\s*$")
_SHEET_RE = re.compile(r"^(0|[1-9]\d*)\.jpg$")

NOT_LISTED_NOTE = "{name} doesn't list this file yet"
NOT_ANALYSED_NOTE = "Plex hasn't analysed this file yet, so there is no place for its preview"
UNREACHABLE_NOTE = "Couldn't reach {name}"
NO_CONFIG_FOLDER_NOTE = "This server's Plex config folder isn't set"
NO_JELLYFIN_FOLDER_NOTE = "This server's Jellyfin config folder isn't set"
UNREADABLE_SHEETS_NOTE = "This preview's tile sheets couldn't be read"


def bif_frame_count(path: str) -> int | None:
    """A BIF's frame count from its 16-byte header alone (the search rows' "Ready · N frames").

    Args:
        path: The BIF's path.

    Returns:
        The count, or None when the file can't be read or isn't a BIF.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        return None
    if len(head) < 16 or head[:8] != BIF_MAGIC:
        return None
    return struct.unpack("<I", head[12:16])[0]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


def bif_facts(path: str) -> dict:
    """What a BIF holds, for the Inspector's preview facts.

    Args:
        path: The BIF's path (already known to exist).

    Returns:
        ``frame_count``, ``interval_ms`` (0 when the file can't tell), ``file_size`` and ``created_at`` (ISO, the
        file's modification time); ``error`` instead when it can't be read.
    """
    try:
        meta = read_bif_metadata(path)
    except (OSError, ValueError, struct.error) as exc:
        log_failure("DEBUG", f"Inspector: couldn't read the BIF at {path}", exc)
        return {"error": "This preview file couldn't be read"}
    return {
        "frame_count": meta.frame_count,
        "interval_ms": meta.frame_interval_ms,
        "file_size": meta.file_size,
        "created_at": _iso(meta.created_at),
    }


def _filled_tiles(sheet: Image.Image, tile_w: int, tile_h: int) -> int:
    """How many of a sheet's tiles hold a picture: the all-black ones at its end are empty slots.

    A sheet that can't be scanned (a truncated file) counts as full.
    """
    tiles = tile_w * tile_h
    thumb_w, thumb_h = sheet.width // tile_w, sheet.height // tile_h
    try:
        for i in range(tiles - 1, -1, -1):
            row, col = divmod(i, tile_w)
            tile = sheet.crop((col * thumb_w, row * thumb_h, (col + 1) * thumb_w, (row + 1) * thumb_h))
            if tile.getbbox() is not None:
                return i + 1
    except (OSError, SyntaxError, ValueError) as exc:
        logger.debug("Inspector: couldn't scan the last trickplay sheet, so it counts as full: {}", exc)
        return tiles
    return 0


def trickplay_sheet_info(sheet_dir: str) -> dict:
    """What a Jellyfin trickplay sheet folder holds, measured from its files (Jellyfin writes no manifest).

    Tile geometry comes from the folder's name (Jellyfin's ``"<width> - <tileW>x<tileH>"``), the frame count from
    the sheets: every sheet but the last is full, and the last is scanned for its first empty (all-black) tile. A
    sheet's number says which frames it holds, so a sheet missing in between leaves its frames missing, never the
    ones after it.

    Args:
        sheet_dir: The sheet folder (already validated by the caller).

    Returns:
        ``tile_width``, ``tile_height``, ``thumb_width``, ``thumb_height``, ``thumbnail_count``,
        ``frames_per_sheet``, ``sheet_count``, ``sheets_dir`` and ``sheets`` (``index``, ``path``, ``exists``,
        ``size_bytes``).

    Raises:
        ValueError: The folder, its name or its sheets can't be read; the message says which.
    """
    dir_name = os.path.basename(sheet_dir.rstrip("/"))
    match = _SHEET_DIR_RE.match(dir_name)
    if not match:
        raise ValueError(f"Sheet directory name doesn't match '<width> - <tileW>x<tileH>': {dir_name!r}")
    tile_w = int(match.group(2))
    tile_h = int(match.group(3))
    if tile_w < 1 or tile_h < 1:
        raise ValueError(f"Invalid tile geometry {tile_w}x{tile_h}")
    frames_per_sheet = tile_w * tile_h

    try:
        numbers = sorted(int(found.group(1)) for name in os.listdir(sheet_dir) if (found := _SHEET_RE.match(name)))
    except OSError as exc:
        raise ValueError(f"Couldn't list the sheet folder: {exc.strerror or type(exc).__name__}") from exc
    if not numbers:
        raise ValueError("No tile sheets found in directory")

    sheets = []
    for number in numbers:
        path = os.path.join(sheet_dir, f"{number}.jpg")
        try:
            size, exists = os.path.getsize(path), True
        except OSError:
            size, exists = 0, False  # vanished since the listing
        sheets.append({"index": number, "path": path, "exists": exists, "size_bytes": size})

    try:
        with Image.open(os.path.join(sheet_dir, f"{numbers[-1]}.jpg")) as sheet:
            thumb_w, thumb_h = sheet.width // tile_w, sheet.height // tile_h
            last_sheet_tiles = _filled_tiles(sheet, tile_w, tile_h)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError(f"Could not measure last sheet: {exc}") from exc
    return {
        "tile_width": tile_w,
        "tile_height": tile_h,
        "thumb_width": thumb_w,
        "thumb_height": thumb_h,
        "thumbnail_count": numbers[-1] * frames_per_sheet + last_sheet_tiles,
        "frames_per_sheet": frames_per_sheet,
        "sheet_count": len(sheets),
        "sheets_dir": sheet_dir,
        "sheets": sheets,
    }


def _trickplay_facts(sheet_dir: str, interval_s: int) -> dict:
    try:
        info = trickplay_sheet_info(sheet_dir)
    except ValueError as exc:
        logger.debug("Inspector: couldn't read the trickplay sheets at {}: {}", sheet_dir, exc)
        return {"error": UNREADABLE_SHEETS_NOTE}
    sheets = info["sheets"]
    mtimes = []
    for sheet in sheets:
        if not sheet["exists"]:
            continue
        try:
            mtimes.append(os.path.getmtime(sheet["path"]))
        except OSError:
            continue  # sheet vanished between listing and stat
    return {
        "frame_count": info["thumbnail_count"],
        # Jellyfin keeps the interval in its database, not on disk: the server's setting is what the sheets were
        # made at, and interval_for() corrects it from the file's length when the two disagree.
        "interval_ms": interval_s * 1000,
        "file_size": sum(s["size_bytes"] for s in sheets),
        "created_at": _iso(max(mtimes)) if mtimes else None,
        "tile_width": info["tile_width"],
        "tile_height": info["tile_height"],
        "sheets_dir": info["sheets_dir"],
    }


def interval_for(preview: dict, duration_ms: int | None) -> int:
    """The time between a preview's frames, checked against the file's length.

    A BIF's header can leave the interval out, and a trickplay folder never states it, so when the file's length is
    known and the stated interval is 0 or more than ``_INTERVAL_TOLERANCE`` away from length / frames, the length
    wins.

    Args:
        preview: A preview row with ``frame_count`` and ``interval_ms``.
        duration_ms: The file's length, when known.

    Returns:
        Milliseconds between frames; 0 when neither the preview nor the length can tell.
    """
    stated = int(preview.get("interval_ms") or 0)
    frames = int(preview.get("frame_count") or 0)
    if not duration_ms or frames <= 0:
        return stated
    derived = int(round(duration_ms / frames))
    if stated <= 0 or abs(stated - derived) > derived * _INTERVAL_TOLERANCE:
        return derived
    return stated


def _row(cfg: ServerConfig, kind: str) -> dict:
    return {
        "server_id": cfg.id,
        "server_name": cfg.name,
        "server_type": cfg.type.value,
        "kind": kind,
        "path": "",
        "exists": False,
        "note": "",
        "error": "",
        "versions": [],
    }


def _indexed_plex_hash(
    parts: list[tuple[str, str]], path: str, mappings: list[dict], *, exact_only: bool = False
) -> str:
    """Select the indexed part's hash for reading Plex's existing preview.

    The source may have changed since Plex indexed it: the writer's current
    local hash would point at a different preview. Prefer an exact mapped
    path, then preserve the reader's longest-suffix and first-part fallbacks.
    ``exact_only`` (a delete) takes the exact match or nothing.

    Raises:
        ValueError: No part has a usable hash (``exact_only``: none matches the path exactly).
    """
    target = path.replace("\\", "/").rstrip("/")
    target_parts = target.split("/")
    best_hash = ""
    best_depth = 0
    ties = 0
    for bundle_hash, remote in parts:
        candidates = [remote, *(apply_path_mappings(remote, mappings) or [])]
        if any(candidate.replace("\\", "/").rstrip("/") == target for candidate in candidates):
            if bundle_hash and len(bundle_hash) >= 2:
                return bundle_hash
            raise ValueError("The indexed part has no bundle hash")
        if exact_only:
            continue
        depth = 0
        for left, right in zip(
            reversed(target_parts), reversed(remote.replace("\\", "/").rstrip("/").split("/")), strict=False
        ):
            if left != right:
                break
            depth += 1
        if depth > best_depth:
            best_depth, best_hash, ties = depth, bundle_hash, 1
        elif depth and depth == best_depth:
            ties += 1
    if exact_only:
        raise ValueError("No indexed part matches this file exactly")
    if best_depth:
        if best_hash and len(best_hash) >= 2:
            return best_hash
        if ties == 1:
            raise ValueError("The matching indexed part has no bundle hash")
    for bundle_hash, _remote in parts:
        if bundle_hash and len(bundle_hash) >= 2:
            return bundle_hash
    raise ValueError("No indexed part has a bundle hash")


def _plex_preview(
    cfg: ServerConfig, server: Any, path: str, matches: list[OwnershipMatch], fallback: str, *, exact_only: bool = False
) -> dict:
    from ..output.plex_bundle import PlexBundleAdapter

    row = _row(cfg, "bif")
    config_folder = str((cfg.output or {}).get("plex_config_folder") or fallback or "")
    if not config_folder:
        row["note"] = NO_CONFIG_FOLDER_NOTE
        return row
    item_id = find_item_id(server, path, matches)
    if not item_id:
        row["note"] = NOT_LISTED_NOTE.format(name=cfg.name or "Plex")
        return row
    row["item_id"] = item_id
    parts = [(h, remote) for h, remote in server.get_bundle_metadata(item_id) or [] if remote]
    mappings = list(cfg.path_mappings or [])
    # Every part of the item: the versions Plex keeps together under one item (one marker set for all of them).
    for _hash, remote in parts:
        for local in apply_path_mappings(remote, mappings) or [remote]:
            if local not in row["versions"] and os.path.isfile(local):
                row["versions"].append(local)
                break
    try:
        bundle_hash = _indexed_plex_hash(parts, path, mappings, exact_only=exact_only)
    except ValueError:
        row["note"] = NOT_ANALYSED_NOTE
        return row
    row["path"] = str(PlexBundleAdapter.bundle_bif_path(config_folder, bundle_hash))
    return row


def _emby_preview(cfg: ServerConfig, path: str) -> dict:
    from ..output.emby_sidecar import EmbyBifAdapter

    output = cfg.output or {}
    row = _row(cfg, "bif")
    width = resolve_preview_width(output)
    row["path"] = str(EmbyBifAdapter.sidecar_path(path, width=width, frame_interval=resolve_frame_interval(output)))
    return row


def _saved_with_media(cfg: ServerConfig) -> bool:
    """Whether a Jellyfin server's previews sit next to the video, where the video's path alone finds them."""
    return bool((cfg.output or {}).get("save_with_media", True))


def _jellyfin_preview(cfg: ServerConfig, server: Any, path: str, matches: list[OwnershipMatch]) -> dict:
    from ..output.jellyfin_trickplay import JellyfinTrickplayAdapter

    output = cfg.output or {}
    row = _row(cfg, "trickplay")
    width = resolve_preview_width(output)
    if _saved_with_media(cfg):
        row["path"] = str(JellyfinTrickplayAdapter.sheet_dir(path, width=width))
        return row
    folder = str(output.get("jellyfin_config_folder") or "")
    if not folder:
        row["note"] = NO_JELLYFIN_FOLDER_NOTE
        return row
    item_id = find_item_id(server, path, matches)
    if not item_id:
        row["note"] = NOT_LISTED_NOTE.format(name=cfg.name or "Jellyfin")
        return row
    adapter = JellyfinTrickplayAdapter(width=width, save_with_media=False, jellyfin_config_folder=folder)
    row["path"] = str(adapter.current_sheet_dir(path, server, item_id))
    return row


def server_preview(
    cfg: ServerConfig,
    server: Any,
    canonical_path: str,
    matches: list[OwnershipMatch],
    *,
    plex_config_folder: str = "",
    with_facts: bool = True,
    exact_only: bool = False,
) -> dict:
    """Where one server keeps a file's preview, whether it is there, and (``with_facts``) what it holds.

    Args:
        cfg: The server's config.
        server: Its live client.
        canonical_path: The file's local path.
        matches: The server's libraries holding the file.
        plex_config_folder: The Plex config folder to use when the server's own isn't set.
        with_facts: Read the preview (frames, interval, size, date); off for the search rows, which only need
            whether it is there and a BIF's frame count.
        exact_only: Plex: name the preview only of the part whose path is exactly this file's (a delete); without one
            the row has no path.

    Returns:
        ``server_id``, ``server_name``, ``server_type``, ``kind`` (``bif`` or ``trickplay``), ``path``, ``exists``,
        ``note`` (why there's no path), ``error``, ``versions`` (Plex: every version's local file that is on disk),
        ``item_id`` (Plex, when found), plus the facts: ``frame_count``, ``interval_ms``, ``file_size``,
        ``created_at`` and, for trickplay, ``tile_width``, ``tile_height`` and ``sheets_dir``.
    """
    if cfg.type is ServerType.PLEX:
        row = _plex_preview(cfg, server, canonical_path, matches, plex_config_folder, exact_only=exact_only)
    elif cfg.type is ServerType.EMBY:
        row = _emby_preview(cfg, canonical_path)
    elif cfg.type is ServerType.JELLYFIN:
        row = _jellyfin_preview(cfg, server, canonical_path, matches)
    else:
        return _row(cfg, "unknown")
    if not row["path"]:
        return row
    if row["kind"] == "bif":
        row["exists"] = os.path.isfile(row["path"])
        if row["exists"]:
            row.update(bif_facts(row["path"]) if with_facts else {"frame_count": bif_frame_count(row["path"])})
    else:
        try:
            row["exists"] = any(n.endswith(".jpg") for n in os.listdir(row["path"]))
        except (FileNotFoundError, NotADirectoryError):
            pass  # no preview yet
        except OSError as exc:
            logger.debug("Inspector: couldn't list the trickplay sheets at {}: {}", row["path"], exc)
            row["error"] = UNREADABLE_SHEETS_NOTE
        if row["exists"] and with_facts:
            row.update(_trickplay_facts(row["path"], resolve_frame_interval(cfg.output or {})))
    return row


def _unreachable(cfg: ServerConfig) -> dict:
    row = _row(cfg, _KINDS.get(cfg.type, "unknown"))
    row["error"] = UNREACHABLE_NOTE.format(name=cfg.name or cfg.type.value.capitalize())
    return row


def _needs_server(cfg: ServerConfig) -> bool:
    """Whether finding a file's preview takes a request; for the rest the video's path says where it is."""
    if cfg.type is ServerType.JELLYFIN:
        return not _saved_with_media(cfg)
    return cfg.type is not ServerType.EMBY


def file_previews(
    canonical_path: str,
    owners: list[Owner],
    *,
    plex_config_folder: str = "",
    with_facts: bool = True,
    exact_only: bool = False,
    timeout_s: float = LOOKUP_TIMEOUT_S,
) -> list[dict]:
    """:func:`server_preview` for every owning server at once, in the owners' order.

    Args:
        canonical_path: The file's local path.
        owners: ``owning_servers(canonical_path, registry)``.
        plex_config_folder: As for :func:`server_preview`.
        with_facts: As for :func:`server_preview`.
        exact_only: As for :func:`server_preview`.
        timeout_s: The longest to wait for all of them together.

    Returns:
        One row per owner; a server that raised or didn't answer in time gets a row with ``error`` set.
    """

    def preview(cfg: ServerConfig, server: Any, matches: list[OwnershipMatch]) -> dict:
        return server_preview(
            cfg,
            server,
            canonical_path,
            matches,
            plex_config_folder=plex_config_folder,
            with_facts=with_facts,
            exact_only=exact_only,
        )

    return ask_each(
        owners,
        preview,
        no_answer=lambda cfg, _why: _unreachable(cfg),
        what="preview",
        needs_server=_needs_server,
        timeout_s=timeout_s,
    )


def chosen_preview(rows: list[dict]) -> dict | None:
    """The preview the Inspector draws its frames from: the first BIF that is there, else the first trickplay.

    Args:
        rows: :func:`file_previews`.

    Returns:
        The row, or None when no server has a readable preview.
    """
    usable = [r for r in rows if r.get("exists") and not r.get("error") and r.get("frame_count")]
    for kind in ("bif", "trickplay"):
        for row in usable:
            if row["kind"] == kind:
                return row
    return None
