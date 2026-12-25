"""BIF viewer API routes for troubleshooting thumbnail quality."""

import os
from datetime import UTC, datetime

from flask import Response, jsonify, request
from loguru import logger

from ...servers import ServerConfig, ServerRegistry, ServerType
from ...utils import VIDEO_EXTENSIONS
from ..auth import api_token_required
from . import api
from ._helpers import SERVER_NOT_FOUND
from ._paths import path_under_roots, server_library_roots


def _rejection_error(user_path: str) -> str:
    """Pick a helpful 400 message when ``_validate_bif_path`` rejects input.

    The path input on the Preview Inspector accepts ``.bif`` paths only, and people paste the video's path
    expecting a lookup: a video extension steers them to the search box instead of the generic "invalid path".
    """
    cleaned = (user_path or "").strip()
    if cleaned.lower().endswith(tuple(VIDEO_EXTENSIONS)):
        return (
            "That looks like a media file path. Paste the .bif path, or use the search box above to find it by title."
        )
    return "Invalid or missing BIF file path"


def get_plex_config_folder() -> str:
    """Return the Plex config folder from user settings."""
    from ..settings_manager import get_settings_manager

    return get_settings_manager().plex_config_folder or "/plex"


def _allowed_roots_for_server(server_cfg: ServerConfig) -> list[str]:
    """Every folder this app reads one server's previews from.

    The library folders, whatever each library's preview switch (the Inspector lists files in those too), and the local
    side of every path mapping: Emby's ``.bif`` and Jellyfin's default trickplay sit beside the video. Plex keeps its
    previews in its config folder, and so does a Jellyfin that doesn't save trickplay with the media.
    """
    roots = server_library_roots(server_cfg)
    roots.extend(str(mapping.get("local_prefix") or "").strip() for mapping in server_cfg.path_mappings)
    output = server_cfg.output
    if server_cfg.type is ServerType.PLEX:
        roots.append(str(output.get("plex_config_folder") or "").strip())
    elif server_cfg.type is ServerType.JELLYFIN and not output.get("save_with_media", True):
        roots.append(str(output.get("jellyfin_config_folder") or "").strip())
    return [root for root in roots if root]


def _allowed_bif_roots() -> list[str]:
    """Every folder a ``.bif`` is read from: the Plex config folder, and every enabled server's own folders."""
    from ..settings_manager import get_settings_manager

    registry = ServerRegistry.from_settings(get_settings_manager().get("media_servers") or [])
    roots = [get_plex_config_folder()]
    for server_cfg in registry.configs():
        if server_cfg.enabled:
            roots.extend(_allowed_roots_for_server(server_cfg))
    return roots


def _validate_bif_path(user_path: str) -> str | None:
    """The normalised path of an existing ``.bif`` file inside one of :func:`_allowed_bif_roots`, else None."""
    if not user_path.strip().endswith(".bif"):
        logger.debug("BIF path rejected: does not end with .bif: {}", user_path)
        return None
    allowed_roots = _allowed_bif_roots()
    path = path_under_roots(user_path, allowed_roots)
    if path is None:
        logger.debug("BIF path rejected: not under any allowed root (path={}, roots={})", user_path, allowed_roots)
        return None
    if not os.path.isfile(path):
        logger.debug("BIF path rejected: file not found: {}", path)
        return None
    return path


@api.route("/bif/info")
@api_token_required
def bif_info():
    """Return detailed BIF metadata for troubleshooting.

    Query params:
        path: Absolute path to a .bif file.
    """
    from ...bif_reader import read_bif_metadata

    path = request.args.get("path", "")
    resolved = _validate_bif_path(path)
    if resolved is None:
        return jsonify({"error": _rejection_error(path)}), 400

    try:
        meta = read_bif_metadata(resolved)
    except (ValueError, OSError) as e:
        return jsonify({"error": f"Couldn't read BIF: {e}"}), 400

    sizes = meta.frame_sizes
    avg_size = sum(sizes) / len(sizes) if sizes else 0
    min_size = min(sizes) if sizes else 0
    max_size = max(sizes) if sizes else 0

    # Frames under 500 bytes are likely blank or corrupt
    suspect_indices = [i for i, s in enumerate(sizes) if s < 500]

    return jsonify(
        {
            "path": meta.path,
            "version": meta.version,
            "frame_count": meta.frame_count,
            "frame_interval_ms": meta.frame_interval_ms,
            "file_size": meta.file_size,
            "created_at": datetime.fromtimestamp(meta.created_at, tz=UTC).isoformat(),
            "avg_frame_size": round(avg_size),
            "min_frame_size": min_size,
            "max_frame_size": max_size,
            "suspect_frame_count": len(suspect_indices),
            "suspect_frame_indices": suspect_indices[:50],
        }
    )


@api.route("/bif/frame")
@api_token_required
def bif_frame():
    """Serve a single JPEG frame extracted from a BIF file.

    Query params:
        path: Absolute path to a .bif file.
        index: Zero-based frame index.
    """
    from ...bif_reader import read_bif_frame

    path = request.args.get("path", "")
    resolved = _validate_bif_path(path)
    if resolved is None:
        return jsonify({"error": _rejection_error(path)}), 400

    try:
        index = int(request.args.get("index", "0"))
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid frame index"}), 400

    try:
        jpeg_data = read_bif_frame(resolved, index)
    except (IndexError, ValueError, OSError) as e:
        return jsonify({"error": str(e)}), 400

    return Response(
        jpeg_data,
        mimetype="image/jpeg",
        headers={
            "Cache-Control": "private, max-age=3600",
            "Content-Length": str(len(jpeg_data)),
        },
    )


def validate_path_under_any_server(file_path: str, allowed_roots: list[str]) -> str | None:
    """The normalised path of an existing file or folder inside one of ``allowed_roots``, else None.

    The caller checks which of the two it got: an Emby or Plex preview is a file, a Jellyfin one a folder.
    """
    path = path_under_roots(file_path, allowed_roots)
    if path is None or not (os.path.isfile(path) or os.path.isdir(path)):
        return None
    return path


@api.route("/bif/trickplay/frame")
@api_token_required
def trickplay_frame():
    """Serve a single JPEG slice from a Jellyfin trickplay tile sheet.

    Query params:
        server_id: Configured Jellyfin server id (for path validation).
        sheets_dir: Absolute path to the trickplay sheets directory.
        index: Zero-based frame index across all sheets.
        tile_width: Tiles per row.
        tile_height: Tiles per column.

    Slices the appropriate tile out of the right sheet via Pillow.
    Cheap operation (in-memory crop + JPEG re-encode at quality 85).
    """
    from io import BytesIO

    from PIL import Image

    from ..settings_manager import get_settings_manager

    server_id = request.args.get("server_id", "")
    try:
        index = int(request.args.get("index", "0"))
        tile_w = int(request.args.get("tile_width", "10"))
        tile_h = int(request.args.get("tile_height", "10"))
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid integer parameter"}), 400

    if index < 0 or tile_w < 1 or tile_h < 1:
        return jsonify({"error": "Out-of-range parameter"}), 400

    settings = get_settings_manager()
    raw_servers = settings.get("media_servers") or []
    registry = ServerRegistry.from_settings(raw_servers)
    server_cfg = registry.get_config(server_id)
    if server_cfg is None:
        return jsonify({"error": SERVER_NOT_FOUND}), 404

    sheets_dir = path_under_roots(request.args.get("sheets_dir"), _allowed_roots_for_server(server_cfg))
    if sheets_dir is None:
        return jsonify({"error": "sheets_dir not under any configured server root"}), 403

    frames_per_sheet = tile_w * tile_h
    sheet_n = index // frames_per_sheet
    pos_in_sheet = index % frames_per_sheet
    row = pos_in_sheet // tile_w
    col = pos_in_sheet % tile_w

    sheet_path = os.path.join(sheets_dir, f"{sheet_n}.jpg")
    if not os.path.isfile(sheet_path):
        return jsonify({"error": f"Sheet {sheet_n} missing on disk"}), 404

    try:
        with Image.open(sheet_path) as sheet:
            sheet_w, sheet_h = sheet.size
            thumb_w = sheet_w // tile_w
            thumb_h = sheet_h // tile_h
            if not thumb_w or not thumb_h:
                message = f"A sheet of {sheet_w}x{sheet_h} pixels can't hold {tile_w}x{tile_h} thumbnails"
                return jsonify({"error": message}), 400
            box = (col * thumb_w, row * thumb_h, (col + 1) * thumb_w, (row + 1) * thumb_h)
            tile = sheet.crop(box)
            buf = BytesIO()
            tile.save(buf, format="JPEG", quality=85)
            jpeg_bytes = buf.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        return jsonify({"error": f"Could not slice tile: {exc}"}), 500

    return Response(
        jpeg_bytes,
        mimetype="image/jpeg",
        headers={
            "Cache-Control": "private, max-age=3600",
            "Content-Length": str(len(jpeg_bytes)),
        },
    )
