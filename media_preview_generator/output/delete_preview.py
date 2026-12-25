"""Delete the previews this app made for one file, on every server that holds it.

This deletes files in a user's library and in a server's config folder, so every delete is checked twice. The
Inspector's lookup (``inspector.previews``) only says where a preview should be; each path here is derived again from
the output rules in ``.claude/rules/library-safety.md`` and compared, and a file that can't be proven to be this
app's output is left in place and reported as ``left``:

- Plex: the BIF at ``PlexBundleAdapter.bundle_bif_path`` for a 40-digit bundle hash, a regular file inside the Plex
  config folder, whose header states a frame interval (this app writes it; Plex's own previews leave it 0). Only
  ``index-sd.bif`` is removed, never the bundle folder, and Plex is never asked to analyse the file again (it would
  make its own preview).
- Emby: the sidecar for the server's current width and interval, with this app's ``.bif.meta`` beside it.
- Jellyfin: the sheet folder for the server's current width, with this app's ``0.jpg.meta`` inside it.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import struct
from pathlib import Path
from typing import Any

from loguru import logger

from ..bif_reader import read_bif_metadata
from ..config import resolve_frame_interval
from ..servers.base import ServerConfig, ServerType
from ..servers.ownership import OwnershipMatch
from .base import PERMISSION_ERRNOS
from .emby_sidecar import EmbyBifAdapter
from .jellyfin_trickplay import JellyfinTrickplayAdapter, normalize_item_guid
from .journal import _meta_path_for, clear_meta
from .plex_bundle import _BUNDLE_HASH_RE, PlexBundleAdapter

DELETED = "deleted"
NONE = "none"
LEFT = "left"
FAILED = "failed"

_PLEX_LEFT = "Plex made this preview itself, so it was left in place."
_EMBY_LEFT = "Emby's own preview was left in place."
_JELLYFIN_LEFT = "Jellyfin's own preview was left in place."
_PLEX_FOLDER = "Plex config folder"
_MEDIA_FOLDER = "media folder"
_JELLYFIN_FOLDER = "Jellyfin config folder"


def _result(cfg: ServerConfig, status: str, message: str) -> dict:
    return {
        "server_id": cfg.id,
        "server_name": cfg.name,
        "server_type": cfg.type.value,
        "status": status,
        "message": message,
    }


def _is_regular_file(path: Path) -> bool:
    """Whether ``path`` itself (a link is not followed) is a regular file."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_real_dir(path: Path) -> bool:
    """Whether ``path`` itself (a link is not followed) is a folder."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _inside(path: Path, root: Path | str) -> bool:
    """Whether ``path`` is under ``root`` and reaches its file without passing a link below ``root``.

    A link there can lead to another video's preview, inside ``root`` or out of it. ``root`` itself and the folders
    above it may be links, so a linked media or config folder keeps working.
    """
    return os.path.realpath(path) == os.path.join(os.path.realpath(root), os.path.relpath(path, root))


def _nothing_to_delete(cfg: ServerConfig, note: str | None = None) -> dict:
    """The row for a server with no preview to delete; ``note`` is the lookup's reason, when it gave one."""
    return _result(cfg, NONE, note or f"{cfg.name} has no preview for this file.")


def _plex_hash_from(path: Path) -> str | None:
    """The bundle hash a Plex BIF path is under (``<h0>/<rest>.bundle/Contents/Indexes/index-sd.bif``), else None."""
    bundle = path.parent.parent.parent
    if path.name != "index-sd.bif" or path.parent.name != "Indexes" or path.parent.parent.name != "Contents":
        return None
    if not bundle.name.endswith(".bundle") or len(bundle.parent.name) != 1:
        return None
    bundle_hash = bundle.parent.name + bundle.name[: -len(".bundle")]
    return bundle_hash if _BUNDLE_HASH_RE.fullmatch(bundle_hash) else None


def _delete_plex(cfg: ServerConfig, row: dict, fallback_folder: str) -> dict:
    folder = str((cfg.output or {}).get("plex_config_folder") or fallback_folder or "")
    if not row.get("path") or not folder:
        return _nothing_to_delete(cfg, row.get("note"))
    path = Path(row["path"])
    if not os.path.lexists(path):
        return _nothing_to_delete(cfg)
    bundle_hash = _plex_hash_from(path)
    if (
        bundle_hash is None
        or PlexBundleAdapter.bundle_bif_path(folder, bundle_hash) != path
        or not _inside(path, folder)
        or not _is_regular_file(path)
    ):
        return _result(cfg, LEFT, _PLEX_LEFT)
    try:
        if read_bif_metadata(str(path)).header_interval_ms <= 0:
            return _result(cfg, LEFT, _PLEX_LEFT)
    except (OSError, ValueError, struct.error):
        return _result(cfg, LEFT, _PLEX_LEFT)
    path.unlink()
    clear_meta([path])
    return _result(cfg, DELETED, f"Deleted the preview on {cfg.name}.")


def _delete_emby(cfg: ServerConfig, canonical_path: str) -> dict:
    output = cfg.output or {}
    sidecar = EmbyBifAdapter.sidecar_path(
        canonical_path, width=int(output.get("width") or 320), frame_interval=resolve_frame_interval(output)
    )
    if not os.path.lexists(sidecar):
        return _nothing_to_delete(cfg)
    meta = _meta_path_for(sidecar)
    if not (_is_regular_file(sidecar) and _is_regular_file(meta) and _inside(sidecar, sidecar.parent)):
        return _result(cfg, LEFT, _EMBY_LEFT)
    sidecar.unlink()
    meta.unlink(missing_ok=True)
    return _result(cfg, DELETED, f"Deleted the preview on {cfg.name}.")


def _jellyfin_sheet_dir(cfg: ServerConfig, canonical_path: str, row: dict) -> tuple[Path, Path, str] | None:
    """The sheet folder to delete, the folder it must stay inside, and which mount holds it; None without a preview.

    Raises:
        ValueError: The off-media path can't be built (no config folder or item GUID).
    """
    output = cfg.output or {}
    width = int(output.get("width") or 320)
    if bool(output.get("save_with_media", True)):
        sheet = JellyfinTrickplayAdapter.sheet_dir(canonical_path, width=width)
        return sheet, Path(canonical_path).parent, _MEDIA_FOLDER
    folder = str(output.get("jellyfin_config_folder") or "")
    if not row.get("path"):
        return None
    # The GUID is the folder above the sheet folder; the path built from it must be the one the lookup gave.
    guid = normalize_item_guid(Path(row["path"]).parent.name)
    adapter = JellyfinTrickplayAdapter(width=width, save_with_media=False, jellyfin_config_folder=folder)
    return adapter.offmedia_sheet_dir(guid, width=width), Path(folder), _JELLYFIN_FOLDER


def _delete_jellyfin(cfg: ServerConfig, canonical_path: str, row: dict) -> tuple[dict, str]:
    try:
        found = _jellyfin_sheet_dir(cfg, canonical_path, row)
    except ValueError:
        found = None
    if found is None:
        return _nothing_to_delete(cfg, row.get("note")), _MEDIA_FOLDER
    sheet, root, mount = found
    if not os.path.lexists(sheet):
        return _nothing_to_delete(cfg), mount
    if (
        not _is_real_dir(sheet)
        or not _is_regular_file(_meta_path_for(sheet / "0.jpg"))
        or not _inside(sheet, root)
        or (mount == _JELLYFIN_FOLDER and str(sheet) != row.get("path"))
    ):
        return _result(cfg, LEFT, _JELLYFIN_LEFT), mount
    shutil.rmtree(sheet)
    # The folders above hold other widths and other files' sheets; they go only when this was the last thing in them.
    parent = sheet.parent
    try:
        parent.rmdir()
    except OSError:
        pass
    return _result(cfg, DELETED, f"Deleted the preview on {cfg.name}."), mount


def _failure(cfg: ServerConfig, exc: OSError, mount: str) -> dict:
    if exc.errno == errno.EROFS:
        reason = f"the {mount} is mounted read-only. Mount it read-write and try again."
    elif exc.errno in PERMISSION_ERRNOS:
        reason = f"this app isn't allowed to change the {mount}."
    else:
        reason = f"{exc.strerror or type(exc).__name__}."
    return _result(cfg, FAILED, f"Couldn't delete the preview on {cfg.name}: {reason}")


def delete_file_previews(
    canonical_path: str,
    owners: list[tuple[ServerConfig, Any, list[OwnershipMatch]]],
    *,
    plex_config_folder: str,
) -> list[dict]:
    """Delete this app's previews of one file on every server that owns it.

    Args:
        canonical_path: The file's local path (already checked to be a library file).
        owners: ``markers.ownership.owning_servers(canonical_path, registry)``.
        plex_config_folder: The Plex config folder to use when a Plex server's own isn't set.

    Returns:
        One row per owner, in order: ``server_id``, ``server_name``, ``server_type``, ``status`` (``deleted``,
        ``none``: nothing there, ``left``: not provably this app's, ``failed``) and ``message``. A server that fails
        doesn't stop the others.
    """
    from ..inspector.previews import file_previews
    from ..processing.frame_cache import get_frame_cache

    looked_up = file_previews(
        canonical_path, owners, plex_config_folder=plex_config_folder, with_facts=False, exact_only=True
    )
    results: list[dict] = []
    for (cfg, _server, _matches), row in zip(owners, looked_up, strict=True):
        mount = _MEDIA_FOLDER
        try:
            if row.get("error"):
                results.append(_result(cfg, FAILED, f"Couldn't delete the preview on {cfg.name}: {row['error']}."))
            elif cfg.type is ServerType.PLEX:
                mount = _PLEX_FOLDER
                results.append(_delete_plex(cfg, row, plex_config_folder))
            elif cfg.type is ServerType.EMBY:
                results.append(_delete_emby(cfg, canonical_path))
            elif cfg.type is ServerType.JELLYFIN:
                result, mount = _delete_jellyfin(cfg, canonical_path, row)
                results.append(result)
            else:
                results.append(_nothing_to_delete(cfg))
        except OSError as exc:
            logger.warning("Couldn't delete the preview on {}: {}", cfg.name, exc)
            results.append(_failure(cfg, exc, mount))
    try:
        # A job can have started on the file since the caller checked for one.
        get_frame_cache().invalidate_if_idle(canonical_path)
    except Exception as exc:
        logger.debug("Couldn't clear the frame cache for a deleted preview: {}", type(exc).__name__)
    return results
