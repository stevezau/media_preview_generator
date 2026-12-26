"""Settings schema steps 11 to 14: frame reuse, server ids, frame interval, Recently Added and the migration card."""

# ruff: noqa: F811 - imported fixtures

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from media_preview_generator.upgrade import _USER_FACING_NOTES, CURRENT_SCHEMA_VERSION
from tests.helpers.bell import silence_bell_sources
from tests.helpers.upgrade_settings import settings_manager  # noqa: F401 - fixtures

#: "the config key is absent entirely", distinct from ``config: null``.
_MISSING = object()


class TestMigrateToV11:
    """v11 seeds the ``frame_reuse`` block so cross-server frame reuse is on
    by default with sane TTL + disk cap."""

    def test_seeds_defaults_when_missing(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v11

        notes = _migrate_to_v11(settings_manager)
        assert any("frame_reuse" in n for n in notes)
        block = settings_manager.get("frame_reuse")
        assert block == {
            "enabled": True,
            "ttl_minutes": 60,
            "max_cache_disk_mb": 2048,
        }

    def test_idempotent_when_block_already_present(self, settings_manager):
        """User-customised values must survive re-running the migration."""
        from media_preview_generator.upgrade import _migrate_to_v11

        existing = {"enabled": False, "ttl_minutes": 5, "max_cache_disk_mb": 256}
        settings_manager.apply_changes(updates={"frame_reuse": existing})

        notes = _migrate_to_v11(settings_manager)
        assert notes == []
        assert settings_manager.get("frame_reuse") == existing


class TestMigrateToV12:
    """v12 renames the legacy ``plex-default`` slug to a UUID.

    Pre-v12 two code paths (v7 migration + Setup Wizard) hard-coded the
    string ``"plex-default"`` as the id of the first Plex entry. Every
    other server type — and any second Plex added via the UI — got a
    UUID from ``POST /api/servers``. The resulting per-server webhook
    URLs diverged in shape (``/server/plex-default`` vs
    ``/server/<32-hex>``). v12 collapses them onto a single shape, and
    rewrites the runtime references (jobs.db, schedules.json,
    webhook_history.json, plex bundle cache filename) so nothing
    dangles after the rename.
    """

    def _new_id_from(self, notes):
        # Note shape: "v12: renamed legacy 'plex-default' → <new_id> (…)"
        marker = "→ "
        for n in notes:
            if marker in n:
                tail = n.split(marker, 1)[1]
                return tail.split(" ", 1)[0]
        raise AssertionError(f"could not extract new id from notes: {notes!r}")

    def test_no_op_when_no_plex_default_entry(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v12

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {"id": "abcdef0123456789", "type": "plex", "name": "Plex"},
                    {"id": "fedcba9876543210", "type": "jellyfin", "name": "Jellyfin"},
                ]
            }
        )
        notes = _migrate_to_v12(settings_manager)
        assert notes == [], "migration must be a no-op when there's no legacy slug"
        ids = [s["id"] for s in settings_manager.get("media_servers")]
        assert ids == ["abcdef0123456789", "fedcba9876543210"]

    def test_renames_settings_json_entry(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v12

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {"id": "plex-default", "type": "plex", "name": "Plex"},
                    {"id": "fedcba9876543210", "type": "jellyfin", "name": "Jellyfin"},
                ]
            }
        )
        notes = _migrate_to_v12(settings_manager)
        new_id = self._new_id_from(notes)

        servers = settings_manager.get("media_servers")
        # Jellyfin entry untouched.
        assert servers[1]["id"] == "fedcba9876543210"
        # Plex entry renamed; rest of the entry preserved.
        assert servers[0]["id"] == new_id
        assert servers[0]["type"] == "plex"
        assert servers[0]["name"] == "Plex"
        # The new id is a valid uuid4 hex (32 lowercase hex chars).
        import uuid as _uuid

        assert len(new_id) == 32
        _uuid.UUID(hex=new_id)

    def test_does_not_rewrite_output_webhook_public_url(self, settings_manager):
        """Stored URL stays pointing at the OLD path so the Plex status
        probe's stored-URL fallback still finds the live plex.tv
        registration. Re-register on the Plex card pushes the new
        UUID-shaped URL upstream.
        """
        from media_preview_generator.upgrade import _migrate_to_v12

        settings_manager.apply_changes(
            updates={
                "media_servers": [
                    {
                        "id": "plex-default",
                        "type": "plex",
                        "name": "Plex",
                        "output": {
                            "adapter": "plex_bundle",
                            "webhook_public_url": "https://previews.example.com/api/webhooks/server/plex-default",
                        },
                    }
                ]
            }
        )
        _migrate_to_v12(settings_manager)
        url = settings_manager.get("media_servers")[0]["output"]["webhook_public_url"]
        assert url == "https://previews.example.com/api/webhooks/server/plex-default", (
            "stored URL MUST keep the old slug so the legacy-URL fallback probe still finds "
            "plex.tv's existing registration; Re-register updates it"
        )

    def test_closes_jobs_db_after_rewriting_it(self, settings_manager, monkeypatch):
        import sqlite3
        from pathlib import Path

        from media_preview_generator.upgrade import _migrate_to_v12

        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex-default", "type": "plex"}]})
        jobs_db = Path(settings_manager.config_dir) / "jobs.db"
        with sqlite3.connect(jobs_db) as setup:
            setup.execute("CREATE TABLE jobs (id TEXT, server_id TEXT)")
        setup.close()
        opened: list[sqlite3.Connection] = []
        connect = sqlite3.connect

        def record(*args, **kwargs):
            opened.append(connect(*args, **kwargs))
            return opened[-1]

        monkeypatch.setattr(sqlite3, "connect", record)

        _migrate_to_v12(settings_manager)

        assert len(opened) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            opened[0].execute("SELECT 1")

    def test_rewrites_jobs_db_server_id(self, settings_manager, tmp_path):
        """``UPDATE jobs SET server_id = <new_id> WHERE server_id = 'plex-default'``."""
        import sqlite3

        from media_preview_generator.upgrade import _migrate_to_v12

        jobs_db = tmp_path / "jobs.db"
        conn = sqlite3.connect(str(jobs_db))
        conn.execute("CREATE TABLE jobs (id TEXT, server_id TEXT)")
        conn.executemany(
            "INSERT INTO jobs VALUES (?, ?)",
            [("j1", "plex-default"), ("j2", "plex-default"), ("j3", "other-server"), ("j4", None)],
        )
        conn.commit()
        conn.close()

        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex-default", "type": "plex"}]})
        notes = _migrate_to_v12(settings_manager)
        new_id = self._new_id_from(notes)

        conn = sqlite3.connect(str(jobs_db))
        rows = sorted(conn.execute("SELECT id, server_id FROM jobs").fetchall())
        conn.close()
        # j1 and j2 rewritten; j3 and j4 left alone.
        assert rows == [
            ("j1", new_id),
            ("j2", new_id),
            ("j3", "other-server"),
            ("j4", None),
        ]
        assert any("jobs.db: rewrote 2 rows" in n for n in notes)

    def test_rewrites_webhook_history_entries(self, settings_manager, tmp_path):
        from media_preview_generator.upgrade import _migrate_to_v12

        hist = tmp_path / "webhook_history.json"
        hist.write_text(
            json.dumps(
                [
                    {"id": "h1", "server_id": "plex-default", "kind": "plex"},
                    {"id": "h2", "server_id": "other-server", "kind": "jellyfin"},
                    {"id": "h3", "server_id": "plex-default", "kind": "plex"},
                ]
            )
        )

        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex-default", "type": "plex"}]})
        notes = _migrate_to_v12(settings_manager)
        new_id = self._new_id_from(notes)

        rewritten = json.loads(hist.read_text())
        assert rewritten[0]["server_id"] == new_id
        assert rewritten[1]["server_id"] == "other-server"
        assert rewritten[2]["server_id"] == new_id
        assert any("webhook_history.json: rewrote 2 entries" in n for n in notes)

    def test_rewrites_schedules_json_entries(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v12

        sched = TestMigrateToV14._write_via_manager(
            settings_manager.config_dir,
            [{"id": "s1", "server_id": "plex-default"}, {"id": "s2", "server_id": "other-server"}],
        )

        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex-default", "type": "plex"}]})
        notes = _migrate_to_v12(settings_manager)
        new_id = self._new_id_from(notes)

        rewritten = json.loads(sched.read_text())["schedules"]
        assert {key: rec["server_id"] for key, rec in rewritten.items()} == {"s1": new_id, "s2": "other-server"}
        assert any("schedules.json: rewrote 1 entries" in n for n in notes)

    def test_renames_plex_bundle_cache_file(self, settings_manager, tmp_path):
        from media_preview_generator.upgrade import _migrate_to_v12

        old = tmp_path / "plex_bundle_cache_plex-default.json"
        old.write_text('{"cached": true}')
        settings_manager.apply_changes(updates={"media_servers": [{"id": "plex-default", "type": "plex"}]})
        notes = _migrate_to_v12(settings_manager)
        new_id = self._new_id_from(notes)

        assert not old.exists()
        renamed = tmp_path / f"plex_bundle_cache_{new_id}.json"
        assert renamed.exists()
        assert renamed.read_text() == '{"cached": true}'
        assert any("plex_bundle_cache: renamed" in n for n in notes)

    def test_runs_at_end_of_full_migration_chain(self, settings_manager):
        """Schema bump v11→v12 fires automatically on _migrate_schema."""
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(
            updates={
                "_schema_version": 11,
                "media_servers": [{"id": "plex-default", "type": "plex", "name": "Plex"}],
            }
        )
        _migrate_schema(settings_manager)
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert settings_manager.get("media_servers")[0]["id"] != "plex-default"


class TestMigrateToV13:
    """Tests for the v13 frame_interval alignment migration (#238).

    The migration walks every server in ``media_servers`` and rewrites
    ``output.frame_interval`` to match the global ``thumbnail_interval``.
    It must heal three drift shapes the user's own settings exhibited:

      a) Stale per-server value (e.g. Plex output.frame_interval=10 while
         global has been changed to 2)
      b) Missing per-server value entirely (the Jellyfin/Emby case — output
         exists but has no frame_interval key, so reads fall back to 10)
      c) Missing output block entirely (no output key at all)

    And it must be a no-op when:
      d) Already aligned across all servers
      e) Global thumbnail_interval not set (nothing to align to)
      f) media_servers empty or absent
    """

    def test_aligns_stale_per_server_value(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "thumbnail_interval": 2,
                "media_servers": [
                    {
                        "id": "plex-1",
                        "type": "plex",
                        "output": {"frame_interval": 10},  # stale
                    },
                ],
            }
        )

        notes = _migrate_to_v13(settings_manager)

        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["frame_interval"] == 2
        assert any("v13: aligned 1 server" in n for n in notes), (
            f"migration must report alignment in its notes; got {notes!r}"
        )

    def test_fills_missing_frame_interval_key(self, settings_manager):
        """Output dict exists but ``frame_interval`` is missing entirely."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "thumbnail_interval": 5,
                "media_servers": [
                    {
                        "id": "jf-1",
                        "type": "jellyfin",
                        "output": {"adapter": "jellyfin_trickplay"},  # no frame_interval
                    },
                ],
            }
        )

        _migrate_to_v13(settings_manager)

        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["frame_interval"] == 5

    def test_creates_output_block_when_missing(self, settings_manager):
        """Entry with no output key at all gets one with frame_interval set."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "thumbnail_interval": 7,
                "media_servers": [
                    {
                        "id": "emby-1",
                        "type": "emby",
                        # NOTE: no "output" key at all.
                    },
                ],
            }
        )

        _migrate_to_v13(settings_manager)

        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["frame_interval"] == 7

    def test_handles_full_drift_matrix(self, settings_manager):
        """One server stale (Plex), one missing key (Jellyfin), one missing output (Emby)
        — the exact mix the user's live settings.json exhibited. All three heal to global."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "thumbnail_interval": 2,
                "media_servers": [
                    {"id": "plex-1", "type": "plex", "output": {"frame_interval": 10}},
                    {"id": "jf-1", "type": "jellyfin", "output": {"adapter": "jellyfin_trickplay"}},
                    {"id": "emby-1", "type": "emby"},
                ],
            }
        )

        notes = _migrate_to_v13(settings_manager)

        servers = settings_manager.get("media_servers")
        for entry in servers:
            actual = entry.get("output", {}).get("frame_interval")
            assert actual == 2, f"server {entry['id']!r}: expected 2, got {actual!r}"
        assert any("v13: aligned 3 server" in n for n in notes), (
            f"migration must report aligning all 3 servers; got {notes!r}"
        )

    def test_noop_when_already_aligned(self, settings_manager):
        """Idempotent on re-run — no notes, no settings.update churn."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "thumbnail_interval": 10,
                "media_servers": [
                    {"id": "plex-1", "type": "plex", "output": {"frame_interval": 10}},
                ],
            }
        )

        before = settings_manager.get("media_servers")
        notes = _migrate_to_v13(settings_manager)
        after = settings_manager.get("media_servers")

        assert notes == [], f"already-aligned migration must produce no notes; got {notes!r}"
        assert before == after, "no-op migration must not mutate media_servers"

    def test_noop_when_no_global_interval(self, settings_manager):
        """If neither ``thumbnail_interval`` nor ``plex_bif_frame_interval`` is set,
        leave per-server entries alone — the read-side fallback handles the default."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "media_servers": [
                    {"id": "plex-1", "type": "plex", "output": {"frame_interval": 10}},
                ],
            }
        )
        # Sanity: neither key is set
        assert settings_manager.get("thumbnail_interval") in (None, "")
        assert settings_manager.get("plex_bif_frame_interval") in (None, "")

        notes = _migrate_to_v13(settings_manager)

        assert notes == []
        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["frame_interval"] == 10  # unchanged

    def test_falls_back_to_legacy_plex_bif_frame_interval_key(self, settings_manager):
        """Old installs may only have ``plex_bif_frame_interval`` set, not the
        modern ``thumbnail_interval``. Migration must honour the legacy key."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update(
            {
                "plex_bif_frame_interval": 3,
                "media_servers": [
                    {"id": "plex-1", "type": "plex", "output": {"frame_interval": 10}},
                ],
            }
        )

        _migrate_to_v13(settings_manager)

        servers = settings_manager.get("media_servers")
        assert servers[0]["output"]["frame_interval"] == 3

    def test_handles_empty_media_servers(self, settings_manager):
        """Empty list — no work, no error."""
        from media_preview_generator.upgrade import _migrate_to_v13

        settings_manager.update({"thumbnail_interval": 5, "media_servers": []})
        notes = _migrate_to_v13(settings_manager)
        assert notes == []


class TestMigrateToV14:
    """Tests for the v14 Recently-Added unpin migration (#285).

    Pre-#285 the schedule modal seeded ``'2'`` on open and posted
    ``parseInt(value, 10) || 2`` on save, so EVERY schedule on disk carries
    an explicit Normal — there was no way to express "no pin". The new
    ``incoming_job_priority`` setting only applies to sweeps whose stored
    priority is ``None``, so without this migration the feature is inert on
    every existing install.

    **The fixture writes the mapping shape on purpose.**
    ``ScheduleManager._save_schedules`` persists
    ``{"schedules": {<id>: <record>}}``. The first cut of these tests built
    a *list* — a shape nothing in the app ever writes — and all ten passed
    against a migration that iterated the dict's keys and rewrote nothing on
    any real install. Build the fixture through the real writer, or the
    tests pin the fixture instead of the product.

    The migration has to be narrow enough not to destroy real choices:
      a) recently_added + priority 2  -> unpinned (the seeded default)
      b) recently_added + priority 1 or 3 -> untouched (deliberate)
      c) full_library  + priority 2  -> untouched (Normal is already its
         effective default; rewriting churns the file and drops a pin)
      d) already-null / missing file / unreadable file / junk rows -> no-op
      e) gated on _schema_version so a post-upgrade re-pin to Normal is
         never silently undone on the next boot
    """

    @staticmethod
    def _sched(name, job_type, priority):
        rec = {
            "id": name,
            "name": name,
            "enabled": True,
            "priority": priority,
            "trigger_type": "interval",
            "trigger_value": "15",
            "config": {"job_type": job_type, "lookback_hours": 1},
        }
        if job_type is _MISSING:
            rec.pop("config")
        elif job_type is None:
            rec["config"] = None
        return rec

    @classmethod
    def _write_via_manager(cls, config_dir, records) -> Path:
        """Persist through ScheduleManager so the on-disk shape is the real one."""
        from media_preview_generator.web.scheduler import ScheduleManager

        manager = ScheduleManager(config_dir=str(config_dir), run_job_callback=None)
        manager._schedules = {r["id"]: r for r in records}
        manager._save_schedules()
        return Path(config_dir) / "schedules.json"

    @staticmethod
    def _read_by_id(path) -> dict:
        raw = json.loads(path.read_text())["schedules"]
        rows = raw.values() if isinstance(raw, dict) else raw
        return {r["id"]: r for r in rows if isinstance(r, dict)}

    def _run(self, settings_manager, records):
        from media_preview_generator.upgrade import _migrate_to_v14

        path = self._write_via_manager(settings_manager.config_dir, records)
        notes = _migrate_to_v14(settings_manager)
        return notes, self._read_by_id(path)

    def test_on_disk_shape_is_a_mapping_not_a_list(self, settings_manager):
        """Guard the assumption the rest of this class rests on.

        If ScheduleManager ever switches to a list, the migration's
        dict-handling branch stops being the one under test and these
        tests would quietly cover the wrong path.
        """
        path = self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])
        assert isinstance(json.loads(path.read_text())["schedules"], dict)

    def test_unpins_seeded_normal_recently_added_schedule(self, settings_manager):
        notes, out = self._run(settings_manager, [self._sched("sweep", "recently_added", 2)])

        assert out["sweep"]["priority"] is None, (
            "A pre-#285 Recently Added sweep records Normal because the modal had no "
            "'no pin' option — not because the user chose Normal. Leaving it pinned means "
            "incoming_job_priority never applies and the feature is inert on every upgrade."
        )
        assert any("v14: unpinned 1 Recently Added schedule" in n for n in notes), notes

    def test_tolerates_the_legacy_list_shape(self, settings_manager):
        """Hand-edited and very old files may hold a list; still migrate them."""
        from media_preview_generator.upgrade import _migrate_to_v14

        path = Path(settings_manager.config_dir) / "schedules.json"
        path.write_text(json.dumps({"schedules": [self._sched("sweep", "recently_added", 2)]}))

        notes = _migrate_to_v14(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] is None
        assert notes

    @pytest.mark.parametrize("deliberate", [1, 3])
    def test_leaves_deliberate_pins_alone(self, settings_manager, deliberate):
        """High and Low can only have come from a real choice."""
        notes, out = self._run(settings_manager, [self._sched("sweep", "recently_added", deliberate)])

        assert out["sweep"]["priority"] == deliberate
        assert notes == []

    def test_leaves_full_library_schedules_alone(self, settings_manager):
        """Full scans run at Normal pinned or not — and must NOT end up
        inheriting the High incoming priority, which would put them on the
        gate's reserved slot and cancel out the whole reservation."""
        notes, out = self._run(settings_manager, [self._sched("nightly", "full_library", 2)])

        assert out["nightly"]["priority"] == 2
        assert notes == []

    def test_mixed_file_only_rewrites_the_matching_rows(self, settings_manager):
        notes, out = self._run(
            settings_manager,
            [
                self._sched("sweep-a", "recently_added", 2),
                self._sched("sweep-b", "recently_added", 1),
                self._sched("nightly", "full_library", 2),
                self._sched("sweep-c", "recently_added", 2),
            ],
        )

        assert [out[k]["priority"] for k in ("sweep-a", "sweep-b", "nightly", "sweep-c")] == [None, 1, 2, None]
        assert any("unpinned 2 Recently Added schedule" in n for n in notes), notes

    @pytest.mark.parametrize("job_type", [None, _MISSING], ids=["config-is-null", "config-key-absent"])
    def test_rows_without_a_usable_config_are_skipped(self, settings_manager, job_type):
        """``config`` absent or explicitly null must not raise mid-boot.

        A row with no job_type defaults to full_library downstream, so
        leaving it pinned is also the correct outcome.
        """
        notes, out = self._run(settings_manager, [self._sched("odd", job_type, 2)])

        assert out["odd"]["priority"] == 2
        assert notes == []

    def test_non_dict_rows_are_skipped(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v14

        path = Path(settings_manager.config_dir) / "schedules.json"
        path.write_text(
            json.dumps({"schedules": {"junk": "not-a-record", "ok": self._sched("ok", "recently_added", 2)}})
        )

        notes = _migrate_to_v14(settings_manager)

        assert self._read_by_id(path)["ok"]["priority"] is None
        assert notes

    def test_row_without_a_priority_key_is_skipped(self, settings_manager):
        rec = self._sched("sweep", "recently_added", 2)
        rec.pop("priority")
        notes, out = self._run(settings_manager, [rec])

        assert "priority" not in out["sweep"]
        assert notes == []

    @pytest.mark.parametrize("payload", ["[]", '"nope"', "{}", '{"schedules": null}'])
    def test_unexpected_top_level_json_is_a_no_op(self, settings_manager, payload):
        from media_preview_generator.upgrade import _migrate_to_v14

        (Path(settings_manager.config_dir) / "schedules.json").write_text(payload)

        assert _migrate_to_v14(settings_manager) == []

    def test_already_unpinned_is_a_no_op(self, settings_manager):
        notes, out = self._run(settings_manager, [self._sched("sweep", "recently_added", None)])

        assert out["sweep"]["priority"] is None
        assert notes == [], "a second run must not re-announce a migration that changed nothing"

    def test_missing_schedules_file_is_a_no_op(self, settings_manager):
        from media_preview_generator.upgrade import _migrate_to_v14

        assert _migrate_to_v14(settings_manager) == []

    def test_unreadable_schedules_file_does_not_break_startup(self, settings_manager):
        """A corrupt schedules.json must not stop the app from booting, and the step stays unfinished."""
        from media_preview_generator.upgrade import _migrate_to_v14, _StepUnfinished

        (Path(settings_manager.config_dir) / "schedules.json").write_text("{not json")

        with pytest.raises(_StepUnfinished):
            _migrate_to_v14(settings_manager)

    def test_read_failure_is_retried_on_the_next_start(self, settings_manager):
        """The read path retries too, not just the write path."""
        from media_preview_generator.upgrade import _UNFINISHED_STEPS_KEY, _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 13})
        path = Path(settings_manager.config_dir) / "schedules.json"
        path.write_text("{not json")

        _migrate_schema(settings_manager)
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) == {"14": 1}
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION

        # The user restores the file; the next boot must pick it up despite
        # the version gate already being closed.
        self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])
        _migrate_schema(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] is None
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) is None

    def test_pending_retry_with_the_file_gone_settles_instead_of_looping(self, settings_manager):
        """A pending retry + no schedules.json must stop retrying, or every boot rewrites settings.json and rotates the
        user's pre-upgrade backups out of config_backup_keep. The count an earlier build stored is honoured."""
        from media_preview_generator.upgrade import _UNFINISHED_STEPS_KEY, _V14_RETRY_KEY, _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": CURRENT_SCHEMA_VERSION, _V14_RETRY_KEY: 1})

        _migrate_schema(settings_manager)

        assert settings_manager.get(_V14_RETRY_KEY) is None
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) is None

    def test_retries_are_bounded(self, settings_manager):
        """A permanently unreadable file must stop being retried: each attempt costs a write and a backup rotation."""
        from media_preview_generator.upgrade import _MAX_STEP_ATTEMPTS, _UNFINISHED_STEPS_KEY, _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 13})
        (Path(settings_manager.config_dir) / "schedules.json").write_text("{not json")

        for _ in range(_MAX_STEP_ATTEMPTS + 2):
            _migrate_schema(settings_manager)

        assert settings_manager.get(_UNFINISHED_STEPS_KEY) == {"14": _MAX_STEP_ATTEMPTS}

    def test_write_failure_is_retried_on_the_next_start(self, settings_manager):
        """One transient IO error must not forfeit the migration forever.

        The schema version is bumped after the migration runs, so without a
        retry marker a single failed write leaves the install permanently
        inert with nothing but a log line to show for it.
        """
        from media_preview_generator.upgrade import _UNFINISHED_STEPS_KEY, _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 13})
        path = self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])

        # Fail ONLY the schedules write: settings.json goes through the same
        # helper, and blanket-patching it breaks the sm.set() the failure
        # handler itself makes (the OSError then escapes and aborts boot,
        # which is the opposite of what this test is asserting).
        from media_preview_generator import utils as utils_mod

        real_save = utils_mod.atomic_json_save_with_backup

        def fail_schedules_only(filepath, data, **kwargs):
            if str(filepath).endswith("schedules.json"):
                raise OSError("disk full")
            return real_save(filepath, data, **kwargs)

        with patch.object(utils_mod, "atomic_json_save_with_backup", side_effect=fail_schedules_only):
            _migrate_schema(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] == 2, "nothing should have been written"
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) == {"14": 1}
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION

        # Next boot: the version gate says "done", the retry marker says otherwise.
        _migrate_schema(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] is None
        assert settings_manager.get(_UNFINISHED_STEPS_KEY) is None

        # The first boot wrote a notice for the steps that did run; the retry adds v14's note to it and keeps its
        # version move, rather than claiming a move from the current version to itself.
        notice = settings_manager.get("_pending_migration_notice")
        assert (notice["from"], notice["to"]) == (13, CURRENT_SCHEMA_VERSION), notice
        assert notice["notes"] == [_USER_FACING_NOTES[21], _USER_FACING_NOTES[14]]

    def test_a_retry_boot_with_no_unread_notice_claims_no_version_move(self, settings_manager):
        from media_preview_generator.upgrade import _V14_RETRY_KEY, _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": CURRENT_SCHEMA_VERSION, _V14_RETRY_KEY: 1})
        self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])

        _migrate_schema(settings_manager)

        notice = settings_manager.get("_pending_migration_notice")
        assert "from" not in notice and "to" not in notice, notice
        assert notice["notes"] == [_USER_FACING_NOTES[14]]

    def test_schema_gate_stops_a_post_upgrade_repin_being_undone(self, settings_manager):
        """Re-pinning a sweep to Normal AFTER upgrading is a real choice.

        The version gate is the only thing separating "the old UI wrote
        this" from "the user meant it".
        """
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 13})
        path = self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])
        _migrate_schema(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] is None
        assert settings_manager.get("_schema_version") == CURRENT_SCHEMA_VERSION

        # The user deliberately pins it back to Normal, then restarts.
        data = json.loads(path.read_text())
        data["schedules"]["sweep"]["priority"] = 2
        path.write_text(json.dumps(data))
        _migrate_schema(settings_manager)

        assert self._read_by_id(path)["sweep"]["priority"] == 2, (
            "v14 re-ran on an already-migrated install and undid a deliberate Normal pin"
        )

    def test_v14_emits_friendly_user_string(self, settings_manager):
        """The dashboard notice must explain the change in user language and
        never leak the dev ``v14: unpinned N ...`` log string."""
        from media_preview_generator.upgrade import _migrate_schema

        settings_manager.apply_changes(updates={"_schema_version": 13})
        self._write_via_manager(settings_manager.config_dir, [self._sched("sweep", "recently_added", 2)])
        _migrate_schema(settings_manager)

        notes = (settings_manager.get("_pending_migration_notice") or {}).get("notes") or []
        assert notes == [_USER_FACING_NOTES[14], _USER_FACING_NOTES[21]]


class TestMigrationNoticeRetryBoot:
    """An undismissed migration notice must survive both a retry boot and a real version move.

    Reported naively, a retry boot (the schema bump already happened; only a pending v14 retry
    ran) renders "Your settings were migrated from schema v14 to v14". A real version move (an
    ordinary upgrade, e.g. v13/v14 -> v15) has a different naive bug: replacing the notice
    wholesale instead of merging into it drops notes the user never opened the bell to read yet —
    which fires on every upgrade, since a migration can bump the schema without producing any
    *user-facing* note of its own (v15 has none).
    """

    @pytest.mark.parametrize(
        ("schema_seed", "retry_pending", "expected_to", "expect_priority_note"),
        [
            # A v14 upgrader (no retry pending) crossing v14->v15 must keep its undismissed notice. v15 logs a note
            # with no _USER_FACING_NOTES[15] entry, so this boot adds nothing for the user to the notice, and
            # "current != CURRENT_SCHEMA_VERSION" alone is no reason to replace it.
            (14, False, CURRENT_SCHEMA_VERSION, False),
            # A real upgrader who is behind on BOTH v14 and v15: this boot has to merge an
            # existing unread note AND append a genuinely new one in the same pass — the case a
            # single-note test can't distinguish from "replace" (a regression that appends without
            # preserving `existing["notes"]` first would still pass a test with only one note).
            (13, False, CURRENT_SCHEMA_VERSION, True),
            # Retry-only boot: the version gate was already closed (schema at current) and only a
            # pending v14 retry ran.
            (None, True, 14, True),
        ],
    )
    def test_notes_merge_into_an_undismissed_notice(
        self, settings_manager, schema_seed, retry_pending, expected_to, expect_priority_note
    ):
        from media_preview_generator.upgrade import _V14_RETRY_KEY, _migrate_schema

        schema_version = schema_seed if schema_seed is not None else CURRENT_SCHEMA_VERSION
        updates = {
            "_schema_version": schema_version,
            "_pending_migration_notice": {
                "from": 11,
                "to": 14,
                "at": "2026-01-01T00:00:00+00:00",
                "backup": "/config/settings.json.bak",
                "notes": ["An earlier note the user has not read yet."],
            },
        }
        if retry_pending:
            updates[_V14_RETRY_KEY] = 1
        settings_manager.apply_changes(updates=updates)
        TestMigrateToV14._write_via_manager(
            settings_manager.config_dir,
            [TestMigrateToV14._sched("sweep", "recently_added", 2)],
        )

        _migrate_schema(settings_manager)

        notice = settings_manager.get("_pending_migration_notice")
        assert notice["from"] == 11, f"original 'from' must survive the merge: {notice!r}"
        assert notice["to"] == expected_to, notice
        assert notice["notes"][0] == "An earlier note the user has not read yet."
        if expect_priority_note:
            assert any("Incoming job priority" in n for n in notice["notes"]), notice
        else:
            assert not any("Incoming job priority" in n for n in notice["notes"]), notice

    @pytest.mark.parametrize(
        ("notice", "expect_sentence"),
        [
            ({"from": 13, "to": 14, "notes": []}, True),
            ({"from": 14, "to": 14, "notes": []}, False),  # retry boot
            ({"notes": []}, False),  # retry boot, no prior notice
        ],
    )
    def test_card_only_claims_a_version_move_when_there_was_one(self, settings_manager, notice, expect_sentence):
        from media_preview_generator.web import notifications as notif

        settings_manager.apply_changes(updates={"_pending_migration_notice": notice})
        with patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=settings_manager):
            card = notif._build_schema_migration_notification()

        assert "schema" not in card["body_html"], card["body_html"]
        assert "Your settings were updated" in card["body_html"]
        assert ("from version" in card["body_html"]) is expect_sentence, card["body_html"]
        assert "v?" not in card["body_html"], f"placeholder leaked into the card: {card['body_html']}"


class TestMigrationNoticeBackupAndDismissal:
    """The card must name a real pre-migration backup, and an earlier dismissal must not hide a later notice."""

    @staticmethod
    def _boot(tmp_path, seeded):
        """A settings.json as an older version left it, loaded the way a start loads it."""
        from media_preview_generator.web.settings_manager import SettingsManager

        (tmp_path / "settings.json").write_text(json.dumps(seeded))
        TestMigrateToV14._write_via_manager(tmp_path, [TestMigrateToV14._sched("sweep", "recently_added", 2)])
        return SettingsManager(config_dir=str(tmp_path))

    @staticmethod
    def _seed(kind, **extra):
        from media_preview_generator.upgrade import _V14_RETRY_KEY

        if kind == "version_move":
            return {"_schema_version": 13, "thumbnail_interval": 5, **extra}
        return {"_schema_version": CURRENT_SCHEMA_VERSION, _V14_RETRY_KEY: 1, "thumbnail_interval": 5, **extra}

    @pytest.mark.parametrize("kind", ["version_move", "retry_boot"])
    def test_notice_names_a_backup_holding_the_settings_as_they_were_before_the_migration(self, tmp_path, kind):
        from media_preview_generator.upgrade import _migrate_schema

        seeded = self._seed(kind)
        sm = self._boot(tmp_path, seeded)

        _migrate_schema(sm)

        notice = sm.get("_pending_migration_notice")
        assert Path(notice["backup"]).name.startswith("settings.json.pre-v")
        assert json.loads(Path(notice["backup"]).read_text()) == seeded

    @pytest.mark.parametrize("kind", ["version_move", "retry_boot"])
    @pytest.mark.parametrize("earlier_backup_on_disk", [True, False])
    def test_merging_into_an_unread_notice_names_this_boots_backup_not_the_notices_older_one(
        self, tmp_path, kind, earlier_backup_on_disk
    ):
        """The card keeps the unread notice's "from", but rolling back means restoring the settings as this build
        found them: an unread notice's copy can be a fresh install's first-boot file, and restoring it wipes
        every setting."""
        from media_preview_generator.upgrade import _migrate_schema

        earlier = tmp_path / "settings.json.pre-v1.bak"
        if earlier_backup_on_disk:
            earlier.write_text('{"_env_migrated": true}')
        unread = {"from": 1, "to": 13, "backup": str(earlier), "notes": ["An unread note."]}
        seeded = self._seed(kind, _pending_migration_notice=unread)
        sm = self._boot(tmp_path, seeded)

        _migrate_schema(sm)

        notice = sm.get("_pending_migration_notice")
        assert notice["from"] == 1
        assert notice["backup"] != str(earlier)
        assert json.loads(Path(notice["backup"]).read_text()) == seeded

    def test_an_upgrade_with_no_notes_still_points_an_unread_notice_at_this_boots_backup(self, tmp_path):
        """A 5.1.0 install's unread card names its fresh-install copy (pre-v1.bak, holding nothing); v24 on a server
        with no helper writes no notes, and the card must still move on to the copy this upgrade took."""
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.web import notifications as notif

        earlier = tmp_path / "settings.json.pre-v1.bak"
        earlier.write_text('{"_env_migrated": true}')
        unread = {"from": 1, "to": 23, "backup": str(earlier), "notes": ["An unread note."]}
        seeded = {"_schema_version": 23, "thumbnail_interval": 5, "_pending_migration_notice": unread}
        sm = self._boot(tmp_path, seeded)

        _migrate_schema(sm)

        notice = sm.get("_pending_migration_notice")
        assert (notice["from"], notice["to"], notice["notes"]) == (1, CURRENT_SCHEMA_VERSION, ["An unread note."])
        assert json.loads(Path(notice["backup"]).read_text()) == seeded
        with patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=sm):
            body = notif._build_schema_migration_notification()["body_html"]
        assert "pre-v1.bak" not in body
        assert f"<code>{notice['backup']}</code>" in body

    @pytest.mark.parametrize("earlier", ["none", "dismissed"])
    def test_an_upgrade_with_no_notes_and_no_unread_notice_writes_no_card(self, tmp_path, earlier):
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.web.notifications import SCHEMA_MIGRATION_ID

        extra = {}
        if earlier == "dismissed":
            extra = {
                "_pending_migration_notice": {"from": 1, "to": 23, "backup": "", "notes": []},
                "dismissed_notifications": [SCHEMA_MIGRATION_ID],
            }
        sm = self._boot(tmp_path, {"_schema_version": 23, **extra})

        _migrate_schema(sm)

        assert sm.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert sm.get("_pending_migration_notice") == extra.get("_pending_migration_notice")
        assert sm.get("dismissed_notifications") == extra.get("dismissed_notifications")

    def test_the_notice_backup_survives_fifteen_ordinary_saves(self, tmp_path, monkeypatch):
        """Saves rotate timestamped backups (keep 10); the pre-upgrade copy must not be one of them."""
        from datetime import UTC, datetime, timedelta

        from media_preview_generator import utils
        from media_preview_generator.upgrade import _migrate_schema

        clock = iter(datetime(2026, 5, 4, tzinfo=UTC) + timedelta(seconds=n) for n in range(1000))

        class SteppingDatetime:
            @staticmethod
            def now(_tz=None):
                return next(clock)

        # Backups are named to the second, so saves in one second share a file and would never rotate.
        monkeypatch.setattr(utils, "datetime", SteppingDatetime)

        seeded = self._seed("version_move")
        sm = self._boot(tmp_path, seeded)

        _migrate_schema(sm)
        for i in range(15):
            sm.set("thumbnail_interval", 100 + i)

        backup = Path(sm.get("_pending_migration_notice")["backup"])
        assert backup.exists()
        assert json.loads(backup.read_text()) == seeded

    def test_a_retry_boot_names_the_copy_it_took_last_time(self, tmp_path):
        from media_preview_generator.upgrade import _backup_settings_before_migrating

        sm = self._boot(tmp_path, self._seed("version_move"))
        existing = Path(f"{sm.settings_file}.pre-v13.bak")
        existing.write_bytes(Path(sm.settings_file).read_bytes())

        assert _backup_settings_before_migrating(sm, 13) == str(existing)
        assert sorted(p.name for p in tmp_path.glob("settings.json.pre-v*")) == ["settings.json.pre-v13.bak"]

    def test_an_earlier_upgrades_copy_is_kept_and_a_new_one_taken_of_settings_changed_since(self, tmp_path):
        """Rolled back by restoring pre-v13.bak, changed on the older build, upgraded again: the way back now is the
        settings as they are, and the first upgrade's copy stays as it was."""
        from media_preview_generator.upgrade import _backup_settings_before_migrating

        sm = self._boot(tmp_path, self._seed("version_move"))
        earlier = Path(f"{sm.settings_file}.pre-v13.bak")
        earlier.write_text("earliest")

        taken = _backup_settings_before_migrating(sm, 13)

        assert taken != str(earlier)
        assert Path(taken).name.startswith("settings.json.pre-v13.")
        assert Path(taken).read_bytes() == Path(sm.settings_file).read_bytes()
        assert earlier.read_text() == "earliest"
        assert _backup_settings_before_migrating(sm, 13) == taken  # a retry boot of this upgrade reuses it

    def test_a_second_upgrade_after_a_rollback_names_a_copy_of_the_settings_it_migrated(self, tmp_path):
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.utils import timestamped_backups

        first = self._seed("version_move")
        _migrate_schema(self._boot(tmp_path, first))
        first_copy = tmp_path / "settings.json.pre-v13.bak"
        assert json.loads(first_copy.read_text()) == first

        changed_on_the_older_build = {**first, "thumbnail_interval": 10}
        sm = self._boot(tmp_path, changed_on_the_older_build)
        _migrate_schema(sm)

        named = Path(sm.get("_pending_migration_notice")["backup"])
        assert named != first_copy
        assert json.loads(named.read_text()) == changed_on_the_older_build
        assert json.loads(first_copy.read_text()) == first
        assert str(named) not in timestamped_backups(str(sm.settings_file))  # saves never prune it

    def test_notice_names_no_backup_when_none_could_be_written(self, tmp_path, monkeypatch):
        from media_preview_generator.upgrade import _migrate_schema

        sm = self._boot(tmp_path, self._seed("version_move"))

        def full_disk_half_way(src, dst, **_kwargs):
            Path(dst).write_bytes(Path(src).read_bytes()[:5])
            raise OSError("No space left on device")

        monkeypatch.setattr("media_preview_generator.utils.shutil.copy2", full_disk_half_way)

        _migrate_schema(sm)

        assert sm.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert sm.get("_pending_migration_notice")["backup"] == ""
        # Neither the backup's name nor a temp copy is left holding the first bytes.
        assert not list(Path(sm.settings_file).parent.glob("settings.json.*pre-v13*"))

    @pytest.mark.parametrize("kind", ["version_move", "retry_boot"])
    def test_a_new_notice_shows_even_when_the_card_was_dismissed_permanently_before(self, tmp_path, monkeypatch, kind):
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.web import notifications as notif

        stored = [notif.SCHEMA_MIGRATION_ID, notif.TIMEZONE_MISCONFIGURED_ID]
        sm = self._boot(tmp_path, self._seed(kind, dismissed_notifications=stored))

        _migrate_schema(sm)

        assert sm.dismissed_notifications == [notif.TIMEZONE_MISCONFIGURED_ID]
        silence_bell_sources(monkeypatch, "_build_schema_migration_notification")
        with patch("media_preview_generator.web.settings_manager.get_settings_manager", return_value=sm):
            active = notif.build_active_notifications(dismissed_permanent=sm.dismissed_notifications)
        assert [card["id"] for card in active] == [notif.SCHEMA_MIGRATION_ID]
        assert f"<code>{sm.get('_pending_migration_notice')['backup']}</code>" in active[0]["body_html"]

    @pytest.mark.parametrize("kind", ["version_move", "retry_boot"])
    @pytest.mark.parametrize("earlier_notice", ["dismissed", "unread"])
    def test_an_earlier_notice_is_merged_into_the_new_one_only_while_it_is_unread(self, tmp_path, kind, earlier_notice):
        """Older versions dismissed the card by storing its id and left the notice itself in settings.json."""
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.web.notifications import SCHEMA_MIGRATION_ID

        earlier_backup = tmp_path / "settings.json.20260101-000000.bak"
        earlier_backup.write_text('{"_schema_version": 11}')
        earlier = {"from": 11, "to": 13, "backup": str(earlier_backup), "notes": ["An earlier note."]}
        dismissals = [SCHEMA_MIGRATION_ID] if earlier_notice == "dismissed" else []
        sm = self._boot(
            tmp_path, self._seed(kind, _pending_migration_notice=earlier, dismissed_notifications=dismissals)
        )

        _migrate_schema(sm)

        notice = sm.get("_pending_migration_notice")
        this_upgrades_notes = [_USER_FACING_NOTES[14]]
        if kind == "version_move":
            this_upgrades_notes.append(_USER_FACING_NOTES[21])
        if earlier_notice == "unread":
            assert notice["notes"] == ["An earlier note.", *this_upgrades_notes]
            assert notice["from"] == 11
        else:
            assert notice["notes"] == this_upgrades_notes
            assert notice.get("from") == (13 if kind == "version_move" else None)
        assert Path(notice["backup"]).name.startswith("settings.json.pre-v")
        assert notice["backup"] != str(earlier_backup)
        assert sm.dismissed_notifications == []

    def test_a_migration_that_writes_no_notice_leaves_stored_dismissals_alone(self, tmp_path):
        from media_preview_generator.upgrade import _migrate_schema
        from media_preview_generator.web.notifications import SCHEMA_MIGRATION_ID

        # A boot already at the current version runs no step and writes no notice.
        sm = self._boot(
            tmp_path, {"_schema_version": CURRENT_SCHEMA_VERSION, "dismissed_notifications": [SCHEMA_MIGRATION_ID]}
        )

        _migrate_schema(sm)

        assert sm.get("_schema_version") == CURRENT_SCHEMA_VERSION
        assert sm.get("_pending_migration_notice") is None
        assert sm.dismissed_notifications == [SCHEMA_MIGRATION_ID]
