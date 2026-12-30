"""Backing up and restoring the settings through the API."""

# ruff: noqa: F811 - imported fixtures

import json
import os
import time
from unittest.mock import patch

import pytest

from media_preview_generator.upgrade import CURRENT_SCHEMA_VERSION
from media_preview_generator.web import auth
from media_preview_generator.web.app import create_app
from media_preview_generator.web.settings_manager import reset_settings_manager
from tests.helpers.routes_app import (
    _api_headers,
    app,  # noqa: F401 - fixtures
    client,  # noqa: F401 - fixtures
)

SHARED_FLASK_APP = True


MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}


MODULE_APP_SETTINGS = {"setup_complete": True}


MODULE_APP_AUTH_TOKEN = "test-token-12345678"


# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


class TestBackupRestore:
    """J6 — /api/settings/backups + /restore handle multi-history backup snapshots."""

    @staticmethod
    def _live_settings_without_backups():
        """The app's own settings.json, with the backups earlier saves left beside it removed."""
        from media_preview_generator.utils import timestamped_backups
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        live = os.path.join(str(sm.config_dir), "settings.json")
        for path in timestamped_backups(live):
            os.remove(path)
        return sm, live

    @staticmethod
    def _write_backup(live: str, stamp: str, retention: int) -> str:
        """Save the current settings, with ``log_retention_count`` set to ``retention``, as a backup."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        path = f"{live}.{stamp}.bak"
        with open(path, "w") as f:
            json.dump({**get_settings_manager().get_all(), "log_retention_count": retention}, f)
        return path

    @staticmethod
    def _retention_in(path: str) -> int:
        with open(path) as f:
            return json.load(f)["log_retention_count"]

    def test_lists_timestamped_backups_newest_first(self, client, monkeypatch, tmp_path):
        """GET returns each managed file's full backup list, newest first."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        monkeypatch.setattr(sm, "config_dir", tmp_path)

        live = tmp_path / "settings.json"
        live.write_text('{"v": "live"}')
        os.utime(live, (1000, 1000))

        # Two timestamped backups + one legacy single .bak, all coexisting.
        b1 = tmp_path / "settings.json.20260101-100000.bak"
        b2 = tmp_path / "settings.json.20260201-100000.bak"
        legacy = tmp_path / "settings.json.bak"
        b1.write_text('{"v": "old"}')
        b2.write_text('{"v": "newer"}')
        legacy.write_text('{"v": "legacy"}')
        os.utime(b1, (1500, 1500))
        os.utime(b2, (3000, 3000))  # newest
        os.utime(legacy, (500, 500))

        resp = client.get("/api/settings/backups", headers=_api_headers())
        assert resp.status_code == 200
        rows = {r["name"]: r for r in resp.get_json()["files"]}
        backups = rows["settings.json"]["backups"]
        # Newest first: b2, b1, legacy
        assert [b["filename"] for b in backups] == [
            "settings.json.20260201-100000.bak",
            "settings.json.20260101-100000.bak",
            "settings.json.bak",
        ]
        assert backups[0]["legacy"] is False
        assert backups[2]["legacy"] is True
        # Most recent backup (b2 mtime=3000) is newer than live (mtime=1000).
        assert rows["settings.json"]["bak_newer"] is True
        assert rows["schedules.json"]["has_bak"] is False

    def test_restore_named_backup_overwrites_live(self, client):
        """POST /restore copies the named backup over the live file and snapshots
        the old live contents into a fresh timestamped backup."""
        from media_preview_generator.utils import timestamped_backups

        sm, live = self._live_settings_without_backups()
        sm.set("log_retention_count", 9)
        for path in timestamped_backups(live):
            os.remove(path)
        target = self._write_backup(live, "20260101-100000", 3)
        with open(target, "rb") as f:
            target_bytes = f.read()

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": os.path.basename(target)},
        )

        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        assert sm.get("log_retention_count") == 3
        assert self._retention_in(live) == 3
        # The named backup is preserved (point-in-time stays restorable again).
        with open(target, "rb") as f:
            assert f.read() == target_bytes
        snapshots = [p for p in timestamped_backups(live) if p != target]
        assert 9 in [self._retention_in(p) for p in snapshots]

    def test_the_restored_backup_is_on_disk_before_it_replaces_the_live_file(self, client):
        sm, live = self._live_settings_without_backups()
        target = self._write_backup(live, "20260101-100000", 3)
        synced: set[int] = set()
        unsynced_renames: list[str] = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(fd):
            synced.add(os.fstat(fd).st_ino)
            real_fsync(fd)

        def replace(source, destination):
            if str(destination) == live and os.stat(source).st_ino not in synced:
                unsynced_renames.append(str(source))
            real_replace(source, destination)

        with patch("os.fsync", side_effect=fsync), patch("os.replace", side_effect=replace):
            resp = client.post(
                "/api/settings/backups/restore",
                headers=_api_headers(),
                json={"file": "settings.json", "backup": os.path.basename(target)},
            )

        assert resp.status_code == 200
        assert unsynced_renames == []

    def test_restore_reloads_settings_so_the_next_save_keeps_it(self, client):
        """The manager holds settings in memory: after a restore it must re-read the file, else the next save
        writes the pre-restore values back over it."""
        sm, live = self._live_settings_without_backups()
        sm.set("log_retention_count", 9)
        target = self._write_backup(live, "20260101-100000", 3)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": os.path.basename(target)},
        )

        assert resp.status_code == 200
        sm.set("log_level", "DEBUG")
        assert self._retention_in(live) == 3

    def test_restores_within_one_second_keep_the_file_as_it_was_before_the_first(self, client, monkeypatch):
        """Two restores in one second: the snapshot of that second is the file before either (``utils.backup_file``),
        not the first restore's result written over it."""
        from datetime import datetime as _real_datetime

        from media_preview_generator import utils

        class _FrozenClock:
            @staticmethod
            def now(tz=None):
                return _real_datetime(2026, 9, 1, 12, 0, 0, tzinfo=tz)

        sm, live = self._live_settings_without_backups()
        sm.set("log_retention_count", 9)
        january = self._write_backup(live, "20260101-100000", 3)
        february = self._write_backup(live, "20260201-100000", 4)
        snapshot = f"{live}.20260901-120000.bak"
        # Frozen only now: every save above makes a backup of its own, and one under this clock would be the snapshot.
        monkeypatch.setattr(utils, "datetime", _FrozenClock)

        for backup in (january, february):
            resp = client.post(
                "/api/settings/backups/restore",
                headers=_api_headers(),
                json={"file": "settings.json", "backup": os.path.basename(backup)},
            )
            assert resp.status_code == 200, resp.get_json()

        assert self._retention_in(live) == 4
        assert self._retention_in(snapshot) == 9

    @pytest.mark.parametrize("trimmed_by", ["count", "age"])
    def test_the_backup_the_pre_restore_snapshot_trims_is_still_restored(self, client, trimmed_by):
        """The snapshot of the live file trims the backups past the number kept, or older than the age kept: the
        oldest of a full list, or one past that age, is the backup trimmed, and it is the one being restored."""
        from media_preview_generator.utils import timestamped_backups
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        keep = 3
        sm.apply_changes(
            updates={
                "config_backup_keep": keep,
                "config_backup_max_age_days": 1 if trimmed_by == "age" else 0,
                "log_retention_count": 7,
            }
        )
        live = os.path.join(str(sm.config_dir), "settings.json")
        for path in timestamped_backups(live):
            os.remove(path)
        now = time.time()
        names = []
        for i in range(keep if trimmed_by == "count" else 2):
            name = f"settings.json.202601{i + 1:02d}-100000.bak"
            path = os.path.join(str(sm.config_dir), name)
            with open(path, "w") as f:
                json.dump({**sm.get_all(), "log_retention_count": 100 + i}, f)
            # The oldest is two days old: past the age kept in the "age" case, merely the oldest in the other.
            made = now - 2 * 86400 if i == 0 else now - 60 + i
            os.utime(path, (made, made))
            names.append(name)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": names[0]},
        )

        assert resp.status_code == 200, resp.get_json()
        assert sm.get("log_retention_count") == 100
        with open(live) as f:
            assert json.load(f)["log_retention_count"] == 100
        backups = timestamped_backups(live)
        assert len(backups) <= keep
        contents = []
        for path in backups:
            with open(path) as f:
                contents.append(json.load(f)["log_retention_count"])
        assert 7 in contents  # The snapshot to undo the restore with.

    def test_a_settings_restore_takes_the_schedule_lock_before_the_settings_lock(self, client, monkeypatch):
        """A pre-v4 settings.json's upgrade creates a schedule (schedule lock) while the restore holds the settings
        lock; a schedule save takes them the other way round, so the two could wait on each other for good."""
        from contextlib import contextmanager

        from media_preview_generator.web.scheduler import get_schedule_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm, manager = get_settings_manager(), get_schedule_manager()
        order: list[str] = []

        def recording(name, original):
            @contextmanager
            def locked():
                order.append(name)
                with original():
                    yield

            return locked

        monkeypatch.setattr(manager, "locked", recording("schedules", manager.locked))
        monkeypatch.setattr(sm, "locked", recording("settings", sm.locked))
        backup = "settings.json.20260101-100000.bak"
        with open(os.path.join(str(sm.config_dir), backup), "w") as f:
            json.dump(sm.get_all(), f)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 200, resp.get_json()
        assert order[:2] == ["schedules", "settings"]

    def test_a_restored_schedules_backup_is_what_the_scheduler_then_runs(self, client):
        """The schedule manager keeps the schedules and their crons in memory: after a restore it must list and run
        the restored set (crons added, moved and removed to match it), and the next save must keep that set."""
        from media_preview_generator.web.scheduler import get_schedule_manager

        def create(name: str, **body) -> str:
            resp = client.post("/api/schedules", headers=_api_headers(), json={"name": name, **body})
            assert resp.status_code == 201, resp.get_json()
            return resp.get_json()["id"]

        def names() -> list[str]:
            listed = client.get("/api/schedules", headers=_api_headers()).get_json()["schedules"]
            return sorted(s["name"] for s in listed)

        kept = create("Kept", cron_expression="0 3 * * *", stop_time="07:00")
        off_later = create("Off later", interval_minutes=60)
        on_later = create("On later", cron_expression="0 1 * * *", enabled=False)
        create("Oops", interval_minutes=30)
        manager = get_schedule_manager()
        with open(manager.schedules_file) as f:
            schedules = json.load(f)["schedules"]
        schedules[kept].update(trigger_value="0 2 * * *", stop_time="")
        schedules[off_later]["enabled"] = False
        schedules[on_later].update(enabled=True, stop_time="05:00")
        backup = "schedules.json.20260101-100000.bak"
        with open(os.path.join(manager.config_dir, backup), "w") as f:
            json.dump({"schedules": {k: schedules[k] for k in (kept, off_later, on_later)}}, f)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "schedules.json", "backup": backup},
        )

        assert resp.status_code == 200, resp.get_json()
        assert names() == ["Kept", "Off later", "On later"]
        jobs = {job.id: job for job in manager.scheduler.get_jobs() if not job.id.startswith("__")}
        assert set(jobs) == {kept, on_later, f"{on_later}__stop"}
        assert {field.name: str(field) for field in jobs[kept].trigger.fields}["hour"] == "2"
        create("After", interval_minutes=15)
        with open(manager.schedules_file) as f:
            saved = sorted(s["name"] for s in json.load(f)["schedules"].values())
        assert saved == ["After", "Kept", "Off later", "On later"]

    def test_a_restored_webhook_history_backup_is_what_the_webhooks_page_then_shows(self, client, monkeypatch):
        """The webhook history is read into memory once at start-up: after a restore it must show the restored
        events, and the next webhook must add to them, not write the replaced ones back."""
        from collections import deque

        from media_preview_generator.web import webhook_history

        monkeypatch.setattr(webhook_history, "webhook_history", deque(maxlen=webhook_history._HISTORY_MAX))
        webhook_history.add_history_entry(source="sonarr", event_type="Download", title="Kept", status="queued")
        live = str(webhook_history._history_file_path())
        backup = "webhook_history.json.20260101-100000.bak"
        with open(live) as src, open(os.path.join(os.path.dirname(live), backup), "w") as dst:
            dst.write(src.read())
        webhook_history.add_history_entry(source="sonarr", event_type="Download", title="Oops", status="queued")

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "webhook_history.json", "backup": backup},
        )

        assert resp.status_code == 200, resp.get_json()
        events = client.get("/api/webhooks/history", headers=_api_headers()).get_json()["events"]
        assert [e["title"] for e in events] == ["Kept"]
        webhook_history.add_history_entry(source="sonarr", event_type="Download", title="Next", status="queued")
        with open(live) as f:
            assert [e["title"] for e in json.load(f)] == ["Kept", "Next"]

    HELPER_URL = "http://plex-host.lan:9494"
    HELPER_KEY = "helper-key-123456"

    def _write_backup_from_5_1_0(self, config_dir) -> str:
        """A settings backup 5.1.0 wrote (schema 23): its Plex helper's address and key sit on the server."""
        agent = {"enabled": True, "url": self.HELPER_URL, "token": self.HELPER_KEY}
        server = {
            "id": "s1",
            "type": "plex",
            "name": "Home Plex",
            "enabled": True,
            "url": "http://plex:32400",
            "auth": {"method": "token", "token": "t" * 20},
            "libraries": [],
            "markers": {
                "enabled": True,
                "library_ids": None,
                "plex": {"db_write_confirmed_at": "2026-10-01T00:00:00+00:00", "agent": agent},
            },
        }
        name = "settings.json.20261014-030000.bak"
        with open(os.path.join(config_dir, name), "w") as f:
            json.dump({"_schema_version": 23, "setup_complete": True, "media_servers": [server]}, f)
        return name

    def test_a_backup_from_before_an_upgrade_is_brought_up_to_this_version(self, client):
        """Run as it was, a 5.1.0 backup's Plex helper is refused "no Plex database node" until a restart, and a
        save of its server meanwhile drops the helper's address and key for good."""
        from media_preview_generator.markers.settings import load_server
        from media_preview_generator.plex_db.remote import node_refusal
        from media_preview_generator.upgrade import CURRENT_SCHEMA_VERSION, run_migrations
        from media_preview_generator.web.settings_manager import SettingsManager, get_settings_manager

        sm = get_settings_manager()
        backup = self._write_backup_from_5_1_0(sm.config_dir)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": backup},
        )
        assert resp.status_code == 200, resp.get_json()
        assert sm.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert node_refusal(load_server(sm.get("media_servers")[0]["markers"], "plex")) is None

        stored = client.get("/api/servers/s1", headers=_api_headers()).get_json()
        resp = client.put("/api/servers/s1", headers=_api_headers(), json={"markers": stored["markers"]})
        assert resp.status_code == 200, resp.get_json()
        restarted = SettingsManager(config_dir=str(sm.config_dir))
        run_migrations(restarted)
        (node,) = restarted.nodes
        assert (node["url"], node["key"]) == (self.HELPER_URL, self.HELPER_KEY)
        assert restarted.get("media_servers")[0]["markers"]["plex"]["agent"] == {"enabled": True, "node_id": node["id"]}

    def test_a_restore_with_the_same_nodes_revision_is_seen_by_the_registry(self, client):
        """Undoing a restore can bring back other nodes at the same ``nodes_revision``; the registry must not keep
        checking and sending tasks to the machine settings no longer name."""
        from media_preview_generator.nodes import registry as reg
        from media_preview_generator.web.settings_manager import get_settings_manager

        def node(url):
            return {"id": "n1", "name": "nuc", "url": url, "key": "node-key-123456", "enabled": True}

        sm = get_settings_manager()
        registry = reg.NodeRegistry(record_uid=lambda *a: None, attempt_gap_s=0.0)
        reg.set_registry(registry)
        try:
            backup = "settings.json.20261015-010000.bak"
            snapshot = dict(sm.get_all(), nodes=[node("http://machine-a:9494")], nodes_revision=1)
            with open(os.path.join(sm.config_dir, backup), "w") as f:
                json.dump(snapshot, f)
            sm.update_nodes([node("http://machine-c:9494")])
            assert sm.nodes_revision == 1 and registry.views()[0].url == "http://machine-c:9494"

            resp = client.post(
                "/api/settings/backups/restore",
                headers=_api_headers(),
                json={"file": "settings.json", "backup": backup},
            )
            assert resp.status_code == 200, resp.get_json()
            assert registry.views()[0].url == sm.nodes[0]["url"] == "http://machine-a:9494"
        finally:
            reg.set_registry(None)

    def test_a_restore_forgets_the_cached_intro_and_credits_checks(self, client):
        """A server's cached check names only its Plex database node, which the restored file can move elsewhere."""
        from media_preview_generator.markers import inspect
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        backup = "settings.json.20261015-040000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(sm.get_all(), f)
        inspect._CAPABILITY_CACHE._entries[("s1", "status")] = (0.0, "fingerprint", {"state": "ready"})

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": backup},
        )

        assert resp.status_code == 200, resp.get_json()
        assert inspect._CAPABILITY_CACHE._entries == {}

    def test_a_nodes_editor_opened_before_a_restore_is_told_the_nodes_changed(self, client):
        """The backup can hold other nodes at the revision the open editor loaded: its save must not land on them."""
        from media_preview_generator.web.settings_manager import NodesConflict, get_settings_manager

        def node(url):
            return {"id": "n1", "name": "nuc", "url": url, "key": "node-key-123456", "enabled": True}

        sm = get_settings_manager()
        backup = "settings.json.20261015-030000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(dict(sm.get_all(), nodes=[node("http://machine-a:9494")], nodes_revision=1), f)
        loaded = sm.update_nodes([node("http://machine-c:9494")])  # the editor loads revision 1

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": backup},
        )

        assert resp.status_code == 200, resp.get_json()
        with pytest.raises(NodesConflict):
            sm.update_nodes([node("http://machine-c:9494")], expected_revision=loaded)
        assert sm.nodes[0]["url"] == "http://machine-a:9494"

    def test_a_restore_whose_update_fails_is_still_read_by_everything_that_read_the_old_file(self, client, monkeypatch):
        """The restored file is in place even when its migration fails: the config cache and the node registry must
        not go on with the settings it replaced."""
        from media_preview_generator import config as config_mod
        from media_preview_generator import upgrade
        from media_preview_generator.nodes import registry as reg
        from media_preview_generator.web.settings_manager import get_settings_manager

        def node(url):
            return {"id": "n1", "name": "nuc", "url": url, "key": "node-key-123456", "enabled": True}

        def failing_migrations(settings, **kwargs):
            raise RuntimeError("a migration broke")

        sm = get_settings_manager()
        registry = reg.NodeRegistry(record_uid=lambda *a: None, attempt_gap_s=0.0)
        reg.set_registry(registry)
        try:
            backup = "settings.json.20261015-020000.bak"
            snapshot = dict(sm.get_all(), nodes=[node("http://machine-a:9494")], _schema_version=23)
            with open(os.path.join(sm.config_dir, backup), "w") as f:
                json.dump(snapshot, f)
            sm.update_nodes([node("http://machine-c:9494")])
            assert registry.views()[0].url == "http://machine-c:9494"
            monkeypatch.setattr(upgrade, "run_migrations", failing_migrations)
            monkeypatch.setattr(config_mod, "_cached_config", object())

            resp = client.post(
                "/api/settings/backups/restore",
                headers=_api_headers(),
                json={"file": "settings.json", "backup": backup},
            )

            assert resp.status_code == 500
            assert "couldn't update it to this version: a migration broke" in resp.get_json()["error"]
            assert config_mod._cached_config is None
            assert registry.views()[0].url == "http://machine-a:9494"
        finally:
            reg.set_registry(None)

    def test_restore_defaults_to_newest_when_backup_param_omitted(self, client):
        """Backwards-compat: restore without `backup` picks the newest snapshot."""
        sm, live = self._live_settings_without_backups()
        older = self._write_backup(live, "20260101-100000", 3)
        newer = self._write_backup(live, "20260201-100000", 4)
        os.utime(older, (1500, 1500))
        os.utime(newer, (3000, 3000))

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json"},
        )

        assert resp.status_code == 200
        assert sm.get("log_retention_count") == 4
        assert self._retention_in(live) == 4

    def test_a_restore_without_a_name_takes_the_newest_backup_that_can_be_read(self, client):
        sm, live = self._live_settings_without_backups()
        good = f"{live}.20260101-100000.bak"
        cut = f"{live}.20260102-100000.bak"
        with open(good, "w") as f:
            json.dump({"thumbnail_interval": 3, "setup_complete": True}, f)
        with open(cut, "w") as f:
            f.write('{"thumbnail_in')
        os.utime(good, (1_900_000_000, 1_900_000_000))
        os.utime(cut, (1_900_000_100, 1_900_000_100))

        resp = client.post("/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json"})

        assert resp.status_code == 200, resp.get_json()
        assert sm.get("thumbnail_interval") == 3

    def test_restore_rejects_unknown_file(self, client):
        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "/etc/passwd"},
        )
        assert resp.status_code == 400
        # Security-relevant: pin reason — bare 400 collides with shape errors.
        body = resp.get_json()
        assert body["success"] is False
        assert "Refusing to restore unknown file" in body["error"]

    def test_restore_rejects_unknown_backup_name(self, client, monkeypatch, tmp_path):
        """Can't be talked into copying an arbitrary file by passing its basename."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        monkeypatch.setattr(sm, "config_dir", tmp_path)

        (tmp_path / "settings.json").write_text("{}")
        # Need at least one real backup so the endpoint gets past the "no backups" 404.
        (tmp_path / "settings.json.20260101-100000.bak").write_text("{}")

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": "passwd"},
        )
        assert resp.status_code == 404
        # Pin reason — bare 404 collides with the no-backups branch.
        body = resp.get_json()
        assert body["success"] is False
        assert "No backup named" in body["error"]

    def test_restore_404_when_no_backups(self, client, monkeypatch, tmp_path):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        monkeypatch.setattr(sm, "config_dir", tmp_path)
        # Live file but no backups (timestamped or legacy).
        (tmp_path / "settings.json").write_text("{}")
        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json"},
        )
        assert resp.status_code == 404
        # Pin reason — bare 404 collides with the unknown-name branch above.
        body = resp.get_json()
        assert body["success"] is False
        assert "No backups available" in body["error"]

    def test_a_backup_a_newer_version_saved_is_refused_and_nothing_changes(self, client):
        """Put back, its next save would drop the fields this version doesn't know and the next start would refuse
        the file; the live settings must stay as they were."""
        from media_preview_generator.upgrade import CURRENT_SCHEMA_VERSION
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        live = os.path.join(sm.config_dir, "settings.json")
        sm.set("log_retention_count", 9)
        with open(live) as f:
            before = f.read()
        backup = "settings.json.20261101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump({"_schema_version": CURRENT_SCHEMA_VERSION + 1, "log_retention_count": 3, "future": 1}, f)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": backup},
        )

        assert resp.status_code == 409
        assert "saved by a newer version of the app" in resp.get_json()["error"]
        with open(live) as f:
            assert f.read() == before
        assert sm.get("log_retention_count") == 9

    @staticmethod
    def _asks_for_a_token_after_a_restart(config_dir: str, monkeypatch) -> bool:
        """Whether the app started again from ``config_dir``, on a token it made itself, lets a visitor choose one."""
        auth_file = os.path.join(config_dir, "auth.json")
        monkeypatch.delenv("WEB_AUTH_TOKEN")
        monkeypatch.setattr(auth, "AUTH_FILE", auth_file)
        with open(auth_file, "w") as f:
            json.dump({"token": "made-by-the-app-itself", "generated": True}, f)
        reset_settings_manager()
        restarted = create_app(config_dir=config_dir)
        restarted.config["TESTING"] = True
        return restarted.test_client().get("/choose-token").status_code == 200

    def test_a_restart_in_the_middle_of_setup_asks_for_a_token(self, client, monkeypatch, tmp_path):
        """What the two tests below rule out."""
        assert self._asks_for_a_token_after_a_restart(str(tmp_path), monkeypatch) is True

    @pytest.mark.parametrize(
        "contents",
        [
            pytest.param(None, id="cut-short"),
            pytest.param("[]", id="a-list"),
            pytest.param('"settings"', id="text"),
            pytest.param("null", id="null"),
        ],
    )
    def test_a_settings_backup_that_cant_be_read_is_refused_and_the_token_stays(self, client, monkeypatch, contents):
        """Restored as a new install, with no ``setup_complete``, it would let the next visitor choose the token."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("log_retention_count", 9)
        live = os.path.join(sm.config_dir, "settings.json")
        with open(live) as f:
            before = f.read()
        backup = "settings.json.20261101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            f.write(before[: len(before) // 2] if contents is None else contents)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 409
        assert "can't be read" in resp.get_json()["error"]
        with open(live) as f:
            assert f.read() == before
        assert sm.get("log_retention_count") == 9
        assert self._asks_for_a_token_after_a_restart(str(sm.config_dir), monkeypatch) is False

    @pytest.mark.parametrize(
        "contents",
        [
            pytest.param({"_env_migrated": True}, id="an-installs-first-backup"),
            pytest.param({}, id="empty"),
            pytest.param({"setup_complete": False, "_schema_version": CURRENT_SCHEMA_VERSION}, id="setup-unfinished"),
        ],
    )
    def test_a_settings_restore_never_starts_setup_again(self, client, monkeypatch, contents):
        """Until setup is finished, a visitor may choose the token. Every install's first backup holds nothing but
        ``_env_migrated``, and the Backups list offers it."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        assert sm.is_setup_complete()
        backup = "settings.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(contents, f)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 200, resp.get_json()
        assert sm.is_setup_complete()
        with open(os.path.join(sm.config_dir, "settings.json")) as f:
            assert json.load(f)["setup_complete"] is True
        assert self._asks_for_a_token_after_a_restart(str(sm.config_dir), monkeypatch) is False

    @pytest.mark.parametrize("schema", [0, 27], ids=["from-3x", "from-the-last-version"])
    def test_a_restored_backup_from_before_the_upgrade_is_upgraded(self, client, schema):
        """Its flat keys and old interval name are moved as at the first start, so nothing is lost or left behind."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        old = {
            "_env_migrated": True,
            "plex_url": "http://plex:32400",
            "plex_token": "old-token",
            "plex_config_folder": "/plex/config",
            "plex_bif_frame_interval": 5,
            "media_path": "/media",
        }
        if schema:
            server = {
                "id": "p",
                "type": "plex",
                "name": "Plex",
                "enabled": True,
                "url": "http://plex:32400",
                "auth": {},
                "output": {"adapter": "plex_bundle", "plex_config_folder": "/plex/config", "frame_interval": 5},
            }
            old.update(_schema_version=schema, media_servers=[server])
        backup = "settings.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(old, f)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 200, resp.get_json()
        with open(os.path.join(sm.config_dir, "settings.json")) as f:
            saved = json.load(f)
        assert saved["_schema_version"] == CURRENT_SCHEMA_VERSION
        assert saved["thumbnail_interval"] == 5
        gone = ("plex_url", "plex_token", "plex_config_folder", "plex_bif_frame_interval", "media_path")
        assert [key for key in gone if key in saved] == []
        [server] = saved["media_servers"]
        assert server["auth"]["token"] == "old-token"
        assert server["output"]["plex_config_folder"] == "/plex/config"
        assert "frame_interval" not in server["output"]
        assert saved["setup_complete"] is True

    def test_a_restored_settings_file_that_cant_be_read_back_is_not_written_over(self, client, monkeypatch):
        """Migrated and saved, the nothing a failed read leaves would replace the restored file with a new install
        (no ``setup_complete``), whose next visitor may choose the token."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        live = os.path.join(sm.config_dir, "settings.json")
        backup = "settings.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(sm.get_all(), f)
        read_back = sm.reload

        def reload_after_the_file_was_cut_short() -> None:
            with open(live, "r+") as f:
                f.truncate(10)
            read_back()

        monkeypatch.setattr(sm, "reload", reload_after_the_file_was_cut_short)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 500
        assert "can't be read" in resp.get_json()["error"]
        with open(os.path.join(sm.config_dir, backup)) as f:
            cut_short = f.read()[:10]
        with open(live) as f:
            assert f.read() == cut_short
        assert sm.is_setup_complete()

    @pytest.mark.parametrize("finished_by", ["the-setup-flag", "a-configured-server"])
    def test_a_setup_progress_backup_is_refused_once_setup_is_finished(self, client, finished_by):
        """The wizard's progress is only kept while setup isn't finished: put back, a step in progress outranks a
        configured server and starts setup again, open without signing in."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        if finished_by == "a-configured-server":
            server = {
                "id": "s1",
                "type": "plex",
                "name": "Plex",
                "enabled": True,
                "url": "http://plex:32400",
                "auth": {"method": "token", "token": "t" * 20},
            }
            sm.apply_changes(updates={"media_servers": [server]}, deletes=["setup_complete"])
        assert sm.is_setup_complete()
        backup = "setup_state.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump({"step": 2, "data": {}}, f)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "setup_state.json", "backup": backup},
        )

        assert resp.status_code == 409
        assert "Setup is already finished" in resp.get_json()["error"]
        assert not os.path.exists(os.path.join(sm.config_dir, "setup_state.json"))
        assert sm.get_setup_step() == 0
        assert client.application.test_client().get("/api/settings").status_code == 401

    def test_a_setup_progress_backup_is_restored_while_setup_is_unfinished(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.apply_changes(deletes=["setup_complete"])
        assert not sm.is_setup_complete()
        backup = "setup_state.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump({"step": 2, "data": {"plex_url": "http://plex:32400"}}, f)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "setup_state.json", "backup": backup},
        )

        assert resp.status_code == 200, resp.get_json()
        assert sm.get_setup_step() == 2

    def test_a_setup_progress_backup_that_cant_be_read_is_refused(self, client):
        """Read as it was, a list put back made every setup page fail (``setup_state.get``)."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.apply_changes(deletes=["setup_complete"])
        backup = "setup_state.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            f.write("[2]")

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "setup_state.json", "backup": backup},
        )

        assert resp.status_code == 409
        assert "can't be read" in resp.get_json()["error"]
        assert client.get("/api/setup/status").status_code == 200

    @pytest.mark.parametrize(
        ("paused_live", "paused_backup"),
        [(True, False), (False, True), (True, True), (False, False)],
        ids=["resumed-by-the-restore", "paused-by-the-restore", "stays-paused", "stays-running"],
    )
    def test_a_restore_that_changes_the_pause_does_what_pause_or_resume_does(
        self, client, monkeypatch, paused_live, paused_backup
    ):
        """A pause saves settings.json, so the newest backup is the file from just before it. Restored, processing read
        "not paused", but the jobs the pause held stayed pending until the next Resume, and the dashboard wasn't
        told."""
        from media_preview_generator.jobs import start as start_mod
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        backup = "settings.json.20260101-100000.bak"
        reasons = ["manual"] if paused_backup else []
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(dict(sm.get_all(), processing_pause_reasons=reasons, processing_paused=paused_backup), f)
        sm.processing_paused = paused_live
        jm = get_job_manager()
        job = jm.create_job(library_name="Movies", config={})
        started: list[str] = []
        told: list[bool] = []
        monkeypatch.setattr(start_mod, "start_job_async", lambda job_id, cfg=None: started.append(job_id))
        monkeypatch.setattr(jm, "emit_processing_paused_changed", told.append)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 200, resp.get_json()
        assert sm.processing_paused is paused_backup
        assert told == ([paused_backup] if paused_live != paused_backup else [])
        assert started == ([job.id] if paused_live and not paused_backup else [])

    # Every minute of every week, in any time zone.
    ALWAYS_QUIET = {
        "enabled": True,
        "day_basis": "start",
        "windows": [{"start": "00:00", "end": "12:00"}, {"start": "12:00", "end": "00:00"}],
    }

    @staticmethod
    def _quiet_an_hour_six_hours_from_now() -> dict:
        from datetime import timedelta

        from media_preview_generator.worker_groups import local_now

        now = local_now()
        start, end = now + timedelta(hours=6), now + timedelta(hours=7)
        window = {"start": start.strftime("%H:%M"), "end": end.strftime("%H:%M")}
        return {"enabled": True, "day_basis": "start", "windows": [window]}

    @pytest.mark.parametrize(
        "case",
        ["restored-window-is-now", "restored-quiet-pause-has-ended", "restored-file-has-no-quiet-hours"],
    )
    def test_restored_quiet_hours_apply_at_once_as_at_start_up(self, client, monkeypatch, case):
        """Quiet hours pause and resume processing from a once-a-minute recheck that only a start-up or a quiet-hours
        save registered: restored quiet hours didn't pause processing, a restored quiet-hours pause never ended, and
        quiet hours the restore dropped went on pausing until a restart."""
        from media_preview_generator.jobs import start as start_mod
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.scheduler import (
            _QUIET_HOURS_RECHECK,
            get_schedule_manager,
            is_now_in_any_quiet_window,
        )
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        manager = get_schedule_manager()
        restored = dict(sm.get_all())
        if case == "restored-window-is-now":
            restored["quiet_hours"] = self.ALWAYS_QUIET
        elif case == "restored-quiet-pause-has-ended":
            restored.update(
                quiet_hours=self._quiet_an_hour_six_hours_from_now(),
                processing_pause_reasons=["quiet_hours"],
                processing_paused=True,
            )
        else:
            sm.set("quiet_hours", self.ALWAYS_QUIET)
            manager.apply_quiet_hours(self.ALWAYS_QUIET)
            assert manager.scheduler.get_job(_QUIET_HOURS_RECHECK) is not None
        sm.processing_paused = True  # what holds the pending job below
        backup = "settings.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(restored, f)
        job = get_job_manager().create_job(library_name="Movies", config={})
        started: list[str] = []
        monkeypatch.setattr(start_mod, "start_job_async", lambda job_id, cfg=None: started.append(job_id))

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 200, resp.get_json()
        quiet_now = case == "restored-window-is-now"
        assert is_now_in_any_quiet_window(sm.get("quiet_hours")) is quiet_now
        assert sm.processing_paused is quiet_now
        assert sm.processing_pause_reasons == (["quiet_hours"] if quiet_now else [])
        has_quiet_hours = case != "restored-file-has-no-quiet-hours"
        assert (manager.scheduler.get_job(_QUIET_HOURS_RECHECK) is not None) is has_quiet_hours
        assert started == ([] if quiet_now else [job.id])

    @pytest.mark.parametrize(
        ("live_urls", "kept"),
        [
            (["http://plex:32400"], True),
            (["http://plex:32400/"], True),
            (["http://other-plex:32400"], False),
            (["http://plex:32400", "http://plex-2:32400"], False),
        ],
        ids=["same-address", "trailing-slash", "another-address", "two-plex-servers"],
    )
    def test_a_restored_3x_backup_keeps_the_live_plex_servers_id(self, client, live_urls, kept):
        """A 3.x settings.json has no server list: restored, its upgrade built the same Plex server under a second
        random id, and the job history, webhook history and webhook address recorded since named no server."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        servers = [
            {
                "id": f"live-plex-{i}",
                "type": "plex",
                "name": f"Plex {i}",
                "enabled": True,
                "url": url,
                "auth": {"method": "token", "token": "t" * 20},
            }
            for i, url in enumerate(live_urls)
        ]
        sm.apply_changes(updates={"media_servers": servers})
        backup = "settings.json.20250101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump({"_schema_version": 6, "plex_url": "http://plex:32400", "plex_token": "p" * 20}, f)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 200, resp.get_json()
        (restored,) = sm.get("media_servers")
        assert restored["url"] == "http://plex:32400"
        if kept:
            assert restored["id"] == "live-plex-0"
        else:
            assert restored["id"] not in {s["id"] for s in servers}

    @pytest.mark.parametrize(
        "contents",
        [
            pytest.param(None, id="cut-short"),
            pytest.param("[]", id="a-list"),
            pytest.param('{"schedules": []}', id="its-schedules-a-list"),
        ],
    )
    def test_a_schedules_backup_that_cant_be_read_is_refused_and_the_schedules_keep_running(self, client, contents):
        """Restored, it was read as no schedules: one cut short left their crons running with none listed (the next
        schedule save then stored none), and a list removed every cron."""
        from media_preview_generator.web.scheduler import get_schedule_manager

        resp = client.post(
            "/api/schedules", headers=_api_headers(), json={"name": "Nightly", "cron_expression": "0 3 * * *"}
        )
        assert resp.status_code == 201, resp.get_json()
        schedule_id = resp.get_json()["id"]
        manager = get_schedule_manager()
        with open(manager.schedules_file) as f:
            before = f.read()
        backup = "schedules.json.20260101-100000.bak"
        with open(os.path.join(manager.config_dir, backup), "w") as f:
            f.write(before[: len(before) // 2] if contents is None else contents)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "schedules.json", "backup": backup}
        )

        assert resp.status_code == 409
        assert "can't be read" in resp.get_json()["error"]
        with open(manager.schedules_file) as f:
            assert f.read() == before
        listed = client.get("/api/schedules", headers=_api_headers()).get_json()["schedules"]
        assert [s["name"] for s in listed] == ["Nightly"]
        assert manager.scheduler.get_job(schedule_id) is not None

    @pytest.mark.parametrize(
        "contents",
        [
            pytest.param('{"events": []}', id="an-object"),
            pytest.param("null", id="null"),
            pytest.param('[{"title": "Ki', id="cut-short"),
        ],
    )
    def test_a_webhook_history_backup_that_cant_be_read_is_refused(self, client, monkeypatch, contents):
        """Restored, it was ignored: the Webhooks page kept the events it replaced, the next event wrote them back
        over it, and the restore answered that it was restored."""
        from collections import deque

        from media_preview_generator.web import webhook_history

        monkeypatch.setattr(webhook_history, "webhook_history", deque(maxlen=webhook_history._HISTORY_MAX))
        webhook_history.add_history_entry(source="sonarr", event_type="Download", title="Kept", status="queued")
        live = str(webhook_history._history_file_path())
        with open(live) as f:
            before = f.read()
        backup = "webhook_history.json.20260101-100000.bak"
        with open(os.path.join(os.path.dirname(live), backup), "w") as f:
            f.write(contents)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "webhook_history.json", "backup": backup},
        )

        assert resp.status_code == 409
        assert "can't be read" in resp.get_json()["error"]
        with open(live) as f:
            assert f.read() == before
        events = client.get("/api/webhooks/history", headers=_api_headers()).get_json()["events"]
        assert [e["title"] for e in events] == ["Kept"]

    def test_the_backups_list_marks_a_backup_that_cant_be_read(self, client):
        """A backup cut short is newer than the live file, so it was marked "backup is newer", inviting the restore."""
        from media_preview_generator.utils import timestamped_backups
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        live = os.path.join(sm.config_dir, "settings.json")
        for path in timestamped_backups(live):
            os.remove(path)
        os.utime(live, (1000, 1000))
        good, cut = "settings.json.20260101-100000.bak", "settings.json.20260201-100000.bak"
        with open(os.path.join(sm.config_dir, good), "w") as f:
            json.dump(sm.get_all(), f)
        with open(os.path.join(sm.config_dir, cut), "w") as f:
            f.write('{"setup_compl')
        os.utime(os.path.join(sm.config_dir, good), (500, 500))
        os.utime(os.path.join(sm.config_dir, cut), (3000, 3000))

        files = client.get("/api/settings/backups", headers=_api_headers()).get_json()["files"]

        row = next(f for f in files if f["name"] == "settings.json")
        assert {b["filename"]: b["readable"] for b in row["backups"]} == {good: True, cut: False}
        assert row["bak_newer"] is False
