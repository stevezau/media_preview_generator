"""Settings > Backups API routes: one file's backups, and the full backup's download and restore."""

import os
import shutil
import sqlite3
import tempfile
from typing import Any

from flask import jsonify, request, send_file
from loguru import logger

from .. import auth
from ..auth import api_token_required, login_required, setup_or_auth_required
from ..config_backup import BackupRejected, extract_full_backup, write_full_backup
from ..settings_backups import (
    BACKUP_FILES,
    backup_inventory,
    list_backups_for,
    put_back,
    read_backup,
    restore_refusal,
    restore_staged,
    staged_refusal,
)
from . import api
from ._helpers import read_json_object
from ._request import json_str


@api.route("/settings/backups")
@setup_or_auth_required
def list_backups():
    """List per-file backup status for the Settings > Backups panel."""
    from ...markers.store import markers_db_file
    from ...markers.store_schema import RESTORE_PENDING_SUFFIX
    from ..settings_manager import get_settings_manager

    pending = markers_db_file(str(get_settings_manager().config_dir)) + RESTORE_PENDING_SUFFIX
    return jsonify({"files": backup_inventory(), "markers_restore_pending": os.path.exists(pending)})


@api.route("/settings/backups/restore", methods=["POST"])
@api_token_required
def restore_backup():
    """Restore a specific backup snapshot for a managed file.

    Body: ``{"file": "settings.json", "backup": "settings.json.20260429-211544.bak"}``.
    The named backup is COPIED over the live file (the backup itself is
    preserved so the user can restore the same point-in-time again).
    Before overwriting, the current live contents are saved as a fresh
    timestamped backup so a misclick is recoverable via a second restore;
    like any save, that trims the oldest backups past the number kept, so
    the oldest of a full list is copied first and then trimmed.
    A settings.json from an older schema is then migrated, as at start-up.

    For backwards compatibility, ``backup`` is optional — if omitted, the
    newest available backup (timestamped or legacy) is restored.
    """
    data = read_json_object()
    requested = json_str(data, "file")
    backup_filename = json_str(data, "backup")

    # The path is built from the managed list's own string, never the one from the request.
    name = next((managed for managed in BACKUP_FILES if managed == requested), None)
    if name is None:
        return jsonify({"success": False, "error": f"Refusing to restore unknown file {requested!r}"}), 400

    from ..settings_manager import get_settings_manager

    cfg_dir = str(get_settings_manager().config_dir)
    live = os.path.join(cfg_dir, name)

    available = list_backups_for(live)
    if not available:
        return jsonify({"success": False, "error": f"No backups available for {name}"}), 404

    if backup_filename:
        # Resolve by basename; reject anything that isn't one of ours
        # so we can't be talked into copying /etc/passwd over settings.json.
        match = next((b for b in available if b["filename"] == backup_filename), None)
        if match is None:
            return jsonify({"success": False, "error": f"No backup named {backup_filename!r} for {name}"}), 404
        bak_path = match["path"]
    else:
        # The newest backup that can be read, as the Backups panel offers it.
        readable = next((b for b in available if read_backup(name, b["path"])[0]), None)
        if readable is None:
            return jsonify({"success": False, "error": f"No backup of {name} can be read"}), 409
        bak_path = readable["path"]
    settings = get_settings_manager()
    refusal = restore_refusal(name, bak_path, settings)
    if refusal:
        return jsonify({"success": False, "error": refusal}), 409

    replaced, failure, warning = put_back(name, bak_path, live, settings)
    if failure:
        return jsonify({"success": False, "error": failure}), 500

    logger.info("Restored {} from {}", live, bak_path)
    body = {"success": True, "file": name, "backup": os.path.basename(bak_path)}
    if warning:
        body["warning"] = warning
    return jsonify(body)


@api.route("/settings/full-backup/download", methods=["POST"])
@login_required
def download_full_backup():
    """Download one zip of the config files and the Intro & Credits database.

    A form POST (not a fetch) so the browser streams the file to disk. Signed-in browser sessions only: the zip
    holds the access token, so a script's token header is not enough.
    """
    from datetime import UTC, datetime

    from ..settings_manager import get_settings_manager

    config_dir = str(get_settings_manager().config_dir)
    archive = tempfile.TemporaryFile()
    try:
        names = write_full_backup(config_dir, auth.AUTH_FILE, archive)
    except (OSError, sqlite3.Error) as exc:
        archive.close()
        logger.warning("Couldn't make the full backup: {}", exc)
        return jsonify({"success": False, "error": f"Couldn't make the backup: {exc}"}), 500
    archive.seek(0)
    logger.info("Full backup downloaded: {}", ", ".join(names))
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return send_file(
        archive,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"media-preview-generator-backup-{stamp}.zip",
    )


@api.route("/settings/full-backup/restore", methods=["POST"])
@login_required
def restore_full_backup():
    """Restore the files in an uploaded full backup (multipart field ``backup``).

    Everything is checked before anything is replaced. Each live file is saved as a backup first. The Intro & Credits
    database is staged beside the live one and swapped in at the next start.
    """
    from ..settings_manager import get_settings_manager

    upload = request.files.get("backup")
    if upload is None:
        return jsonify(
            {"success": False, "error": "Couldn't restore the backup: no file was sent. Nothing was changed."}
        ), 400
    settings = get_settings_manager()
    config_dir = str(settings.config_dir)
    staging = None
    try:
        try:
            staging = tempfile.mkdtemp(dir=config_dir, prefix=".restore-")
            staged = extract_full_backup(upload.stream, staging)
        except BackupRejected as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        except OSError as exc:
            # Staging comes before any live file is replaced.
            logger.warning("Couldn't restore the full backup: {}", exc)
            return jsonify(
                {"success": False, "error": f"Couldn't restore the backup: {exc}. Nothing was changed."}
            ), 500
        # The backup's auth.json can hold another token: whoever restored it stays signed in.
        with auth.keeping_session_signed_in():
            refusal = staged_refusal(staged, settings)
            if refusal:
                return jsonify({"success": False, "error": refusal}), 409
            outcome = restore_staged(staged, config_dir, settings)
            if outcome.error:
                return jsonify({"success": False, "error": outcome.error}), 500
            body: dict[str, Any] = {
                "success": True,
                "restored": outcome.restored,
                "markers_restore_pending": outcome.markers_pending,
                "token_from_env": auth.is_token_env_controlled(),
            }
            if outcome.warnings:
                body["warning"] = " ".join(outcome.warnings)
            return jsonify(body)
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
