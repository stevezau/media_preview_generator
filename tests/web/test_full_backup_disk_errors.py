"""Settings > Backups > Full backup on a full disk: the answer says what failed and nothing is left half-done."""

import errno
import io
import json
import os
import tempfile
import zipfile

import pytest

from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.store_schema import RESTORE_PENDING_SUFFIX
from media_preview_generator.web.routes import api_settings
from tests.helpers.sign_in import sign_in


@pytest.fixture
def signed_in(flask_app):
    flask_app.config["WTF_CSRF_ENABLED"] = False
    client = flask_app.test_client()
    sign_in(client)
    return client


def test_a_download_that_does_not_fit_on_disk_says_so(signed_in, monkeypatch):
    class FullDisk(io.BytesIO):
        def write(self, data) -> int:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    archive = FullDisk()
    monkeypatch.setattr(tempfile, "TemporaryFile", lambda: archive)

    resp = signed_in.post("/api/settings/full-backup/download")

    assert resp.status_code == 500
    assert "Couldn't make the backup" in resp.get_json()["error"]
    assert "No space left on device" in resp.get_json()["error"]
    assert archive.closed


def test_a_markers_database_that_cannot_be_staged_leaves_the_live_one(signed_in, tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    MarkerStore(str(source)).close()
    backup = io.BytesIO()
    with zipfile.ZipFile(backup, "w") as zf:
        zf.writestr("settings.json", json.dumps({"setup_complete": True}))
        zf.writestr("markers.db", source.read_bytes())
    backup.seek(0)
    live = tmp_path / "markers.db"
    live.write_bytes(b"the live database")
    real_replace = os.replace

    def replace(src, dst, **kwargs):
        if str(dst).endswith(RESTORE_PENDING_SUFFIX):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(api_settings.os, "replace", replace)

    resp = signed_in.post(
        "/api/settings/full-backup/restore",
        data={"backup": (backup, "backup.zip")},
        content_type="multipart/form-data",
    )

    assert resp.status_code == 500
    error = resp.get_json()["error"]
    assert "Couldn't restore markers.db" in error and "No space left on device" in error
    assert "Restored: settings.json" in error
    assert live.read_bytes() == b"the live database"
    leftovers = [
        name for name in os.listdir(tmp_path) if name.startswith(".restore-") or RESTORE_PENDING_SUFFIX in name
    ]
    assert leftovers == []
