"""Settings > Backups > Full backup: the download and the restore, signed in as a browser."""

import io
import json
import re
import sqlite3
import zipfile
from pathlib import Path

import pytest

from media_preview_generator.markers.store import RESTORE_PENDING_SUFFIX, SCHEMA_VERSION, MarkerStore
from media_preview_generator.upgrade import _CURRENT_SCHEMA_VERSION
from media_preview_generator.web import config_backup
from tests.conftest import page_token
from tests.sign_in import sign_in

TOKEN_LIVE = "live-token-0000000000"
TOKEN_BACKUP = "backup-token-1111111111"


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    from media_preview_generator.web import settings_manager as sm_mod

    folder = tmp_path / "config"
    folder.mkdir()
    auth_file = folder / "auth.json"
    auth_file.write_text(json.dumps({"token": TOKEN_LIVE}))
    auth_file.chmod(0o600)
    (folder / "settings.json").write_text(json.dumps({"setup_complete": True, "log_retention_count": 9}))
    monkeypatch.setattr("media_preview_generator.web.auth.AUTH_FILE", str(auth_file))
    monkeypatch.setenv("CONFIG_DIR", str(folder))
    monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
    sm_mod.reset_settings_manager()
    yield folder
    sm_mod.reset_settings_manager()


@pytest.fixture(autouse=True)
def _fresh_schedule_manager():
    import media_preview_generator.web.scheduler as sched_mod

    def stop() -> None:
        with sched_mod._schedule_lock:
            if sched_mod._schedule_manager is not None:
                try:
                    sched_mod._schedule_manager.stop()
                except Exception:
                    pass
                sched_mod._schedule_manager = None

    stop()
    yield
    stop()


@pytest.fixture
def app(config_dir):
    from media_preview_generator.web.app import create_app

    flask_app = create_app(config_dir=str(config_dir))
    flask_app.config["TESTING"] = True
    return flask_app


@pytest.fixture
def client(app):
    client = app.test_client()
    sign_in(client)
    return client


@pytest.fixture
def post(client):
    token = page_token(client)

    def _post(url: str, **kwargs):
        headers = {"X-CSRFToken": token, **kwargs.pop("headers", {})}
        return client.post(url, headers=headers, **kwargs)

    return _post


def _zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def _json_bytes(value) -> bytes:
    return json.dumps(value).encode()


def _restore(post, entries: dict[str, bytes], **kwargs):
    return post(
        "/api/settings/full-backup/restore",
        data={"backup": (io.BytesIO(_zip(entries)), "backup.zip")},
        content_type="multipart/form-data",
        **kwargs,
    )


def _backup_entries(**overrides) -> dict[str, bytes]:
    entries = {
        "settings.json": _json_bytes({"setup_complete": True, "log_retention_count": 3}),
        "schedules.json": _json_bytes({"schedules": {}}),
        "webhook_history.json": _json_bytes([]),
        "auth.json": _json_bytes({"token": TOKEN_BACKUP}),
    }
    entries.update(overrides)
    return entries


@pytest.fixture
def assert_unchanged(config_dir):
    """Record every file a restore can touch; the returned check fails if any of them is different afterwards.

    Only those: the running app writes to jobs.db and last_alive on its own.
    """

    def snapshot():
        files = {}
        for name in (*config_backup.FULL_BACKUP_JSON_FILES, "markers.db" + RESTORE_PENDING_SUFFIX):
            path = config_dir / name
            files[name] = path.read_bytes() if path.exists() else None
        return files, sorted(p.name for p in config_dir.glob("*.bak"))

    def record():
        before = snapshot()

        def check():
            assert snapshot() == before

        return check

    return record


class TestAuth:
    @pytest.mark.parametrize("path", ["download", "restore"])
    def test_signed_out_is_refused(self, app, path):
        client = app.test_client()
        html = client.get("/login").get_data(as_text=True)
        csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

        resp = client.post(f"/api/settings/full-backup/{path}", headers={"X-CSRFToken": csrf_token})

        assert resp.status_code == 401
        assert resp.mimetype != "application/zip"

    @pytest.mark.parametrize("path", ["download", "restore"])
    def test_token_header_only_is_refused(self, app, path):
        resp = app.test_client().post(
            f"/api/settings/full-backup/{path}", headers={"Authorization": f"Bearer {TOKEN_LIVE}"}
        )

        assert resp.status_code == 401

    @pytest.mark.parametrize("path", ["download", "restore"])
    def test_no_csrf_token_is_refused(self, client, path):
        resp = client.post(f"/api/settings/full-backup/{path}")

        assert resp.status_code == 400
        assert resp.mimetype != "application/zip"

    def test_download_accepts_csrf_form_field(self, client):
        resp = client.post("/api/settings/full-backup/download", data={"csrf_token": page_token(client)})

        assert resp.status_code == 200
        assert resp.mimetype == "application/zip"


class TestDownload:
    def test_download_is_dated_zip_attachment(self, post):
        resp = post("/api/settings/full-backup/download")

        assert resp.status_code == 200
        assert resp.mimetype == "application/zip"
        disposition = resp.headers["Content-Disposition"]
        assert disposition.startswith("attachment")
        assert re.search(r"media-preview-generator-backup-\d{8}-\d{6}\.zip", disposition)
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            assert {"settings.json", "auth.json"} <= set(zf.namelist())
            assert json.loads(zf.read("auth.json")) == {"token": TOKEN_LIVE}


class TestRestore:
    @pytest.mark.parametrize("name", ["settings.json", "schedules.json", "webhook_history.json", "auth.json"])
    def test_restore_replaces_and_reloads_each_file(self, post, config_dir, monkeypatch, name):
        from collections import deque

        from media_preview_generator.web import webhooks
        from media_preview_generator.web.scheduler import get_schedule_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        monkeypatch.setattr(webhooks, "_webhook_history", deque(maxlen=webhooks._HISTORY_MAX))
        schedule = {"id": "s1", "name": "Restored", "enabled": False, "trigger_type": "interval", "trigger_value": "60"}
        history = [{"timestamp": "2026-01-01T00:00:00+00:00", "source": "sonarr", "title": "Restored"}]
        contents = {
            "settings.json": {"setup_complete": True, "log_retention_count": 3},
            "schedules.json": {"schedules": {"s1": schedule}},
            "webhook_history.json": history,
            "auth.json": {"token": TOKEN_BACKUP},
        }
        entries = {"settings.json": _json_bytes(contents["settings.json"])}
        entries[name] = _json_bytes(contents[name])

        resp = _restore(post, entries)

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert name in resp.get_json()["restored"]
        on_disk = json.loads((config_dir / name).read_text())
        if name in ("settings.json", "schedules.json"):
            # The app adds fields it migrates or normalises on load; what the backup held is unchanged.
            expected = contents[name] if name == "settings.json" else contents[name]["schedules"]["s1"]
            actual = on_disk if name == "settings.json" else on_disk["schedules"]["s1"]
            assert {k: actual[k] for k in expected} == expected
        else:
            assert on_disk == contents[name]
        if name == "settings.json":
            assert get_settings_manager().get("log_retention_count") == 3
        if name == "schedules.json":
            assert [s["name"] for s in get_schedule_manager().get_all_schedules()] == ["Restored"]
        if name == "webhook_history.json":
            assert list(webhooks._webhook_history) == history

    def test_every_file_a_backup_can_hold_is_put_back_in_order(self, post):
        entries = {name: _backup_entries()[name] for name in reversed(config_backup.FULL_BACKUP_JSON_FILES)}

        resp = _restore(post, entries)

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["restored"] == list(config_backup.FULL_BACKUP_JSON_FILES)

    def test_a_copy_that_fails_half_way_changes_nothing_and_leaves_no_part_of_it(self, post, config_dir, monkeypatch):
        def full_disk_half_way(src, dst, **_kwargs):
            Path(dst).write_bytes(Path(src).read_bytes()[:5])
            raise OSError("No space left on device")

        live = (config_dir / "auth.json").read_bytes()
        monkeypatch.setattr("media_preview_generator.utils.shutil.copy2", full_disk_half_way)

        _restore(post, {"auth.json": _json_bytes({"token": TOKEN_BACKUP})})

        assert (config_dir / "auth.json").read_bytes() == live
        assert not list(config_dir.glob("auth.json*.tmp"))

    def test_restored_files_are_private(self, post, config_dir):
        resp = _restore(post, _backup_entries())

        assert resp.status_code == 200
        for name in ("settings.json", "schedules.json", "webhook_history.json", "auth.json"):
            assert (config_dir / name).stat().st_mode & 0o777 == 0o600, name

    def test_restore_snapshots_each_live_file_first(self, post, config_dir):
        (config_dir / "schedules.json").write_text(json.dumps({"schedules": {}, "marker": "live"}))
        # The app's start already backed settings.json up; drop that so the restore's own backup is the oldest one.
        for backup in config_dir.glob("settings.json.*.bak"):
            backup.unlink()
        live_settings = (config_dir / "settings.json").read_bytes()

        resp = _restore(post, _backup_entries())

        assert resp.status_code == 200
        auth_snaps = [p for p in config_dir.glob("auth.json.*.bak")]
        assert len(auth_snaps) == 1
        assert json.loads(auth_snaps[0].read_text()) == {"token": TOKEN_LIVE}
        assert auth_snaps[0].stat().st_mode & 0o777 == 0o600
        assert (config_dir / "auth.json").stat().st_mode & 0o777 == 0o600
        assert sorted(config_dir.glob("settings.json.*.bak"))[0].read_bytes() == live_settings
        schedule_snaps = list(config_dir.glob("schedules.json.*.bak"))
        assert json.loads(schedule_snaps[0].read_text())["marker"] == "live"

    @pytest.mark.parametrize("as_saved", [int, str], ids=["number", "text"])
    def test_restore_refuses_newer_settings_schema_changes_nothing(self, post, assert_unchanged, as_saved):
        check = assert_unchanged()
        entries = _backup_entries(
            **{
                "settings.json": _json_bytes(
                    {"setup_complete": True, "_schema_version": as_saved(_CURRENT_SCHEMA_VERSION + 1)}
                )
            }
        )

        resp = _restore(post, entries)

        assert resp.status_code == 409
        assert "newer version" in resp.get_json()["error"]
        check()

    def test_restore_refuses_an_unreadable_shape_changes_nothing(self, post, assert_unchanged):
        check = assert_unchanged()
        entries = _backup_entries(**{"webhook_history.json": _json_bytes({"not": "a list"})})

        resp = _restore(post, entries)

        assert resp.status_code == 409
        assert "can't be read" in resp.get_json()["error"]
        check()

    def test_restore_migrates_older_settings_schema(self, post, config_dir):
        from media_preview_generator.web.settings_manager import get_settings_manager

        entries = {
            "settings.json": _json_bytes({"setup_complete": True, "_schema_version": 1, "log_retention_count": 4})
        }

        resp = _restore(post, entries)

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert get_settings_manager().get("_schema_version") == _CURRENT_SCHEMA_VERSION

    def test_restore_stages_markers_and_list_reports_pending(self, post, client, config_dir, tmp_path):
        source = tmp_path / "source.db"
        MarkerStore(str(source)).close()
        entries = _backup_entries(
            **{"markers.db": source.read_bytes(), "auth.json": _json_bytes({"token": TOKEN_LIVE})}
        )
        assert client.get("/api/settings/backups").get_json()["markers_restore_pending"] is False

        resp = _restore(post, entries)

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["markers_restore_pending"] is True
        assert (config_dir / ("markers.db" + RESTORE_PENDING_SUFFIX)).exists()
        assert not (config_dir / "markers.db").exists()
        assert client.get("/api/settings/backups").get_json()["markers_restore_pending"] is True

    def test_restore_leaves_no_staging_folder_behind(self, post, config_dir):
        assert _restore(post, _backup_entries(**{"auth.json": _json_bytes({"token": TOKEN_LIVE})})).status_code == 200
        assert _restore(post, {"schedules.json": b"{}"}).status_code == 400  # refused: no settings.json

        assert [p.name for p in config_dir.iterdir() if p.name.startswith(".restore-")] == []

    def test_restore_rejects_oversize_upload_413(self, post, monkeypatch, assert_unchanged):
        check = assert_unchanged()
        monkeypatch.setattr(config_backup, "MAX_UPLOAD_BYTES", 2000)
        entries = {"settings.json": _json_bytes({"setup_complete": True, "pad": "x" * 5000})}

        resp = _restore(post, entries)

        assert resp.status_code == 413
        check()

    @pytest.mark.parametrize("bad_name", ["../settings.json", "/etc/passwd", "sub/auth.json", "flask_secret.key"])
    def test_restore_rejects_bad_names_and_writes_nothing(self, post, tmp_path, bad_name, assert_unchanged):
        check = assert_unchanged()
        entries = {**_backup_entries(), bad_name: b"{}"}

        resp = _restore(post, entries)

        assert resp.status_code == 400
        check()
        assert not (tmp_path / "settings.json").exists()

    def test_restore_without_a_file_is_refused(self, post, assert_unchanged):
        check = assert_unchanged()

        resp = post("/api/settings/full-backup/restore", data={}, content_type="multipart/form-data")

        assert resp.status_code == 400
        assert "Nothing was changed" in resp.get_json()["error"]
        check()

    def test_failure_part_way_names_what_was_restored(self, post, config_dir, monkeypatch):
        from media_preview_generator.web.routes import api_settings

        real = api_settings._put_back

        def fail_on_webhooks(name, src, live, settings):
            if name == "webhook_history.json":
                return False, "disk full", None
            return real(name, src, live, settings)

        monkeypatch.setattr(api_settings, "_put_back", fail_on_webhooks)

        resp = _restore(post, _backup_entries())

        assert resp.status_code == 500
        error = resp.get_json()["error"]
        assert "Couldn't restore webhook_history.json: disk full." in error
        assert "settings.json, schedules.json" in error
        assert json.loads((config_dir / "auth.json").read_text()) == {"token": TOKEN_LIVE}

    @pytest.mark.parametrize("fails", ["the staging folder", "the staged copy"])
    def test_a_full_disk_while_staging_changes_nothing(self, post, monkeypatch, assert_unchanged, fails):
        from media_preview_generator.web.routes import api_settings

        def full_disk(*args, **kwargs):
            raise OSError(28, "No space left on device")

        check = assert_unchanged()
        if fails == "the staging folder":
            monkeypatch.setattr(api_settings.tempfile, "mkdtemp", full_disk)
        else:
            monkeypatch.setattr(api_settings, "extract_full_backup", full_disk)

        resp = _restore(post, _backup_entries())

        assert resp.status_code == 500
        error = resp.get_json()["error"]
        assert "No space left on device" in error
        assert "Nothing was changed" in error
        check()

    def test_restore_never_logs_tokens(self, post, client):
        from loguru import logger

        lines: list[str] = []
        sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
        try:
            assert _restore(post, _backup_entries()).status_code == 200
            sign_in(client)  # the restore changed the token, which signed the browser out
            headers = {"X-CSRFToken": page_token(client)}
            assert post("/api/settings/full-backup/download", headers=headers).status_code == 200
        finally:
            logger.remove(sink)

        joined = "\n".join(lines)
        assert TOKEN_BACKUP not in joined
        assert TOKEN_LIVE not in joined


class TestToken:
    def test_restoring_another_token_signs_the_browser_out(self, post, client):
        _restore(post, _backup_entries())

        assert client.get("/api/settings/backups").status_code == 401

    def test_token_follows_backup_without_env(self, post, app):
        _restore(post, _backup_entries())

        client = app.test_client()
        ok = client.get("/api/settings/backups", headers={"Authorization": f"Bearer {TOKEN_BACKUP}"})
        old = client.get("/api/settings/backups", headers={"Authorization": f"Bearer {TOKEN_LIVE}"})

        assert ok.status_code == 200
        assert old.status_code == 401

    def test_env_token_wins_when_web_auth_token_set(self, post, app, monkeypatch):
        monkeypatch.setenv("WEB_AUTH_TOKEN", TOKEN_LIVE)

        resp = _restore(post, _backup_entries())

        client = app.test_client()
        assert resp.get_json()["token_from_env"] is True
        assert client.get("/api/settings/backups", headers={"Authorization": f"Bearer {TOKEN_LIVE}"}).status_code == 200
        assert (
            client.get("/api/settings/backups", headers={"Authorization": f"Bearer {TOKEN_BACKUP}"}).status_code == 401
        )

    def test_restoring_another_token_signs_out_every_browser_but_the_restorer(self, post, client, app):
        other = app.test_client()
        sign_in(other)

        assert _restore(post, _backup_entries()).status_code == 200

        assert client.get("/api/settings/backups").status_code == 200
        assert other.get("/api/settings/backups").status_code == 401

    def test_token_from_env_is_false_without_env(self, post):
        assert _restore(post, _backup_entries()).get_json()["token_from_env"] is False


def test_round_trip_into_fresh_config_dir(post, config_dir, tmp_path, monkeypatch):
    from media_preview_generator.web import settings_manager as sm_mod
    from media_preview_generator.web.app import create_app

    (config_dir / "schedules.json").write_text(json.dumps({"schedules": {}}))
    MarkerStore(str(config_dir / "markers.db")).close()
    archive = post("/api/settings/full-backup/download").data

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / "settings.json").write_text(json.dumps({"setup_complete": True}))
    (fresh / "auth.json").write_text(json.dumps({"token": "fresh-token-2222222222"}))
    monkeypatch.setattr("media_preview_generator.web.auth.AUTH_FILE", str(fresh / "auth.json"))
    monkeypatch.setenv("CONFIG_DIR", str(fresh))
    sm_mod.reset_settings_manager()
    fresh_app = create_app(config_dir=str(fresh))
    fresh_app.config["TESTING"] = True
    client = fresh_app.test_client()
    sign_in(client)
    token = page_token(client)

    resp = client.post(
        "/api/settings/full-backup/restore",
        headers={"X-CSRFToken": token},
        data={"backup": (io.BytesIO(archive), "backup.zip")},
        content_type="multipart/form-data",
    )

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert json.loads((fresh / "auth.json").read_text()) == {"token": TOKEN_LIVE}
    assert json.loads((fresh / "settings.json").read_text())["log_retention_count"] == 9
    assert (fresh / ("markers.db" + RESTORE_PENDING_SUFFIX)).exists()
    pending = sqlite3.connect(str(fresh / ("markers.db" + RESTORE_PENDING_SUFFIX)))
    try:
        row = pending.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        assert row == (str(SCHEMA_VERSION),)
    finally:
        pending.close()
