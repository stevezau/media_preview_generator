"""Tests for cleanup_orphaned_outputs.

Two passes:
  1. Targeted webhook-driven (deletedFiles[]).
  2. Post-publish neighbor sweep (safety net).

Matrix coverage per .claude/rules/testing.md:
  * deleted_paths: present / absent / partially-malformed
  * folder shape: empty / one orphan / live + orphan / no video files (mount issue)
  * adapter mix: Jellyfin only / Emby only / both
"""

from __future__ import annotations

import errno
import unicodedata
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.processing.multi_server import _list_media_files, cleanup_orphaned_outputs
from media_preview_generator.servers.base import Library, ServerConfig, ServerType


def _touch(path: Path, content: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _mkdir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _make_registry_with_servers(
    types: list[str], *, library: Path | str | None = None, path_mappings: list[dict] | None = None
) -> MagicMock:
    """Build a stub registry whose ``configs()`` returns ``ServerConfig`` rows.

    ``types`` is a list of strings like ``["jellyfin", "emby"]``. Each
    becomes a single ServerConfig with default output shape. ``library`` is the folder of the one library each
    server has, as the server sees it; the targeted pass only touches folders inside a library.
    """
    type_map = {
        "jellyfin": ServerType.JELLYFIN,
        "emby": ServerType.EMBY,
        "plex": ServerType.PLEX,
    }
    configs = []
    for i, t in enumerate(types):
        st = type_map[t]
        output: dict = {}
        if st is ServerType.PLEX:
            output["plex_config_folder"] = "/dev/null"
        configs.append(
            ServerConfig(
                id=f"srv-{i}",
                type=st,
                name=f"{t}-{i}",
                enabled=True,
                url="http://localhost",
                auth={},
                output=output,
                libraries=[Library(id="1", name="Library", remote_paths=(str(library),), enabled=True)]
                if library is not None
                else [],
                path_mappings=path_mappings or [],
            )
        )
    registry = MagicMock()
    registry.configs.return_value = configs
    return registry


# ---------------------------------------------------------------------------
# Pass 1: targeted webhook-driven removal
# ---------------------------------------------------------------------------


class TestTargetedCleanup:
    def test_removes_jellyfin_trickplay_for_named_deleted_path(self, tmp_path, mock_config):
        """Radarr deletedFiles=[/path/Old.mkv] → Old.trickplay/ is removed."""
        # Sidecars from the OLD release (basename "Movie-OLD")
        old_trickplay = _mkdir(tmp_path / "Movie-OLD.trickplay")
        # The NEW file lives next to it (basename "Movie-NEW")
        _touch(tmp_path / "Movie-NEW.mkv")

        registry = _make_registry_with_servers(["jellyfin"])
        old_path = str(tmp_path / "Movie-OLD.mkv")  # no longer on disk
        new_canonical = str(tmp_path / "Movie-NEW.mkv")

        removed = cleanup_orphaned_outputs(
            new_canonical,
            deleted_paths=[old_path],
            registry=registry,
            config=mock_config,
        )

        assert old_trickplay in removed
        assert not old_trickplay.exists()

    def test_removes_emby_bif_and_meta_for_named_deleted_path(self, tmp_path, mock_config):
        old_bif = _touch(tmp_path / "Movie-OLD-320-10.bif")
        old_meta = _touch(tmp_path / "Movie-OLD-320-10.bif.meta")
        _touch(tmp_path / "Movie-NEW.mkv")
        new_bif = _touch(tmp_path / "Movie-NEW-320-10.bif")

        registry = _make_registry_with_servers(["emby"])
        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie-NEW.mkv"),
            deleted_paths=[str(tmp_path / "Movie-OLD.mkv")],
            registry=registry,
            config=mock_config,
        )

        assert old_bif in removed
        assert old_meta in removed
        assert new_bif not in removed
        assert not old_bif.exists()
        assert not old_meta.exists()
        assert new_bif.exists()  # live sidecar protected

    def test_targeted_pass_works_across_folder_boundaries(self, tmp_path, mock_config):
        """OLD path is in folder A, NEW path in folder B — sweep cleans A."""
        folder_a = _mkdir(tmp_path / "season1")
        folder_b = _mkdir(tmp_path / "season2")
        old_trickplay = _mkdir(folder_a / "Show-S01E01-OLD.trickplay")
        _touch(folder_b / "Show-S01E01-NEW.mkv")

        registry = _make_registry_with_servers(["jellyfin"], library=tmp_path)
        removed = cleanup_orphaned_outputs(
            str(folder_b / "Show-S01E01-NEW.mkv"),
            deleted_paths=[str(folder_a / "Show-S01E01-OLD.mkv")],
            registry=registry,
            config=mock_config,
        )

        assert old_trickplay in removed
        assert not old_trickplay.exists()

    @pytest.mark.parametrize("server", ["emby", "jellyfin"])
    def test_another_episodes_new_preview_survives_a_season_pack_upgrade(self, tmp_path, mock_config, server):
        """The job hands every deleted path to each file, so E01's cleanup also sees E02.avi, replaced by E02.mkv."""
        _touch(tmp_path / "Show E01.mkv")
        _touch(tmp_path / "Show E02.mkv")
        kept = [_touch(tmp_path / "Show E02-320-10.bif"), _touch(tmp_path / "Show E02-320-10.bif.meta")]
        if server == "jellyfin":
            kept = [_mkdir(tmp_path / "Show E02.trickplay")]

        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Show E01.mkv"),
            deleted_paths=[str(tmp_path / "Show E01.avi"), str(tmp_path / "Show E02.avi")],
            registry=_make_registry_with_servers([server]),
            config=mock_config,
        )

        assert removed == []
        assert all(path.exists() for path in kept)

    @pytest.mark.parametrize("deleted_form", ["NFC", "NFD"])
    def test_a_live_file_listed_in_the_other_accent_spelling_keeps_its_preview(
        self, tmp_path, mock_config, deleted_form
    ):
        """A Mac folder lists names decomposed (NFD) while the app opened the file by its composed (NFC) name."""
        nfd = unicodedata.normalize("NFD", "Café S01E01")
        _touch(tmp_path / f"{nfd}.mkv")
        bif = _touch(tmp_path / f"{nfd}-320-10.bif")
        meta = _touch(tmp_path / f"{nfd}-320-10.bif.meta")
        registry = _make_registry_with_servers(["emby"])
        registry.configs.return_value = [
            replace(c, path_mappings=[{"remote_prefix": "/tv", "local_prefix": str(tmp_path)}])
            for c in registry.configs()
        ]

        removed = cleanup_orphaned_outputs(
            str(tmp_path / unicodedata.normalize("NFC", "Café S01E01.mkv")),
            deleted_paths=[f"/tv/{unicodedata.normalize(deleted_form, 'Café S01E01')}.avi"],
            registry=registry,
            config=mock_config,
        )

        assert removed == []
        assert bif.exists() and meta.exists()

    def test_targeted_pass_skips_unrelated_orphans(self, tmp_path, mock_config):
        """Only the named deleted basename is touched in pass 1."""
        named_orphan = _mkdir(tmp_path / "Movie-A.trickplay")
        unrelated_orphan = _mkdir(tmp_path / "Movie-B.trickplay")
        # Note: pass 2 (sweep) WOULD remove unrelated_orphan too, but we
        # need to test pass 1 in isolation. Drop a video file with the
        # same stem as the unrelated orphan so the sweep treats it as live.
        _touch(tmp_path / "Movie-B.mkv")

        registry = _make_registry_with_servers(["jellyfin"])
        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie-B.mkv"),
            deleted_paths=[str(tmp_path / "Movie-A.mkv")],
            registry=registry,
            config=mock_config,
        )

        assert named_orphan in removed
        assert unrelated_orphan not in removed
        assert not named_orphan.exists()
        assert unrelated_orphan.exists()


# ---------------------------------------------------------------------------
# Pass 2: post-publish neighbor sweep
# ---------------------------------------------------------------------------


class TestNeighborSweep:
    @pytest.mark.parametrize(("video_form", "preview_form"), [("NFD", "NFC"), ("NFC", "NFD")])
    @pytest.mark.parametrize("server", ["emby", "jellyfin"])
    def test_a_preview_named_in_the_other_accent_spelling_is_not_swept(
        self, tmp_path, mock_config, server, video_form, preview_form
    ):
        """A Mac or ZFS disk can list a video's name decomposed while its preview was written composed."""
        name = "Café (2022)"
        video = _touch(tmp_path / f"{unicodedata.normalize(video_form, name)}.mkv")
        stem = unicodedata.normalize(preview_form, name)
        preview = (
            _mkdir(tmp_path / f"{stem}.trickplay") if server == "jellyfin" else _touch(tmp_path / f"{stem}-320-10.bif")
        )
        orphan = _mkdir(tmp_path / "Gone.trickplay") if server == "jellyfin" else _touch(tmp_path / "Gone-320-10.bif")

        removed = cleanup_orphaned_outputs(
            str(video), deleted_paths=None, registry=_make_registry_with_servers([server]), config=mock_config
        )

        assert removed == [orphan]
        assert preview.exists()

    @pytest.mark.parametrize("left_behind", ["Old.edl", "Old.mka"])
    def test_a_leftover_companion_file_does_not_keep_a_replaced_videos_preview(
        self, tmp_path, mock_config, left_behind
    ):
        _touch(tmp_path / "New.mkv")
        _touch(tmp_path / left_behind)
        old_bif = _touch(tmp_path / "Old-320-10.bif")

        removed = cleanup_orphaned_outputs(
            str(tmp_path / "New.mkv"),
            deleted_paths=[str(tmp_path / "Old.mkv")],
            registry=_make_registry_with_servers(["emby"]),
            config=mock_config,
        )

        assert removed == [old_bif]

    def test_sweeps_orphans_when_no_deleted_paths_provided(self, tmp_path, mock_config):
        """Sweep runs even with deleted_paths=None — catches manual renames."""
        orphan = _mkdir(tmp_path / "Movie-OLD.trickplay")
        _touch(tmp_path / "Movie-NEW.mkv")

        registry = _make_registry_with_servers(["jellyfin"])
        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie-NEW.mkv"),
            deleted_paths=None,
            registry=registry,
            config=mock_config,
        )

        assert orphan in removed
        assert not orphan.exists()

    def test_sweep_protects_live_artifacts(self, tmp_path, mock_config):
        live_trickplay = _mkdir(tmp_path / "Movie.trickplay")
        _touch(tmp_path / "Movie.mkv")

        registry = _make_registry_with_servers(["jellyfin"])
        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie.mkv"),
            deleted_paths=None,
            registry=registry,
            config=mock_config,
        )

        assert removed == []
        assert live_trickplay.exists()

    def test_sweep_skipped_when_folder_has_no_video_files(self, tmp_path, mock_config):
        """Mount-offline guard: empty folder of video files → no deletes."""
        # Lots of orphans...
        orphan_a = _mkdir(tmp_path / "MovieA.trickplay")
        orphan_b = _touch(tmp_path / "MovieB-320-10.bif")
        # ...but no .mkv / .mp4 anywhere → mount likely offline.

        registry = _make_registry_with_servers(["jellyfin", "emby"])
        # canonical_path's folder is THIS folder; no live videos →
        # sweep refuses to delete anything.
        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie.mkv"),  # canonical doesn't exist either
            deleted_paths=None,
            registry=registry,
            config=mock_config,
        )

        assert removed == []
        assert orphan_a.exists()
        assert orphan_b.exists()

    def test_sweep_with_jellyfin_and_emby_both_configured(self, tmp_path, mock_config):
        """Both adapters enumerate; both kinds of orphans get cleaned."""
        old_trickplay = _mkdir(tmp_path / "Movie-OLD.trickplay")
        old_bif = _touch(tmp_path / "Movie-OLD-320-10.bif")
        old_meta = _touch(tmp_path / "Movie-OLD-320-10.bif.meta")
        _touch(tmp_path / "Movie-NEW.mkv")

        registry = _make_registry_with_servers(["jellyfin", "emby"])
        removed = set(
            cleanup_orphaned_outputs(
                str(tmp_path / "Movie-NEW.mkv"),
                deleted_paths=None,
                registry=registry,
                config=mock_config,
            )
        )

        assert old_trickplay in removed
        assert old_bif in removed
        assert old_meta in removed


# ---------------------------------------------------------------------------
# Idempotency + safety
# ---------------------------------------------------------------------------


class TestCleanupIdempotency:
    def test_returns_empty_when_no_orphans(self, tmp_path, mock_config):
        _touch(tmp_path / "Movie.mkv")
        registry = _make_registry_with_servers(["jellyfin"])
        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie.mkv"),
            deleted_paths=None,
            registry=registry,
            config=mock_config,
        )
        assert removed == []

    def test_targeted_pass_with_path_that_doesnt_exist(self, tmp_path, mock_config):
        """deleted_paths references a path whose folder was already cleaned →
        no error, no result."""
        _touch(tmp_path / "Movie.mkv")
        registry = _make_registry_with_servers(["jellyfin"])
        # No old artifacts on disk; targeted pass enumerates and finds
        # nothing → no exception, empty result.
        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie.mkv"),
            deleted_paths=["/nonexistent/folder/Old.mkv"],
            registry=registry,
            config=mock_config,
        )
        assert removed == []

    def test_targeted_and_sweep_dont_double_remove(self, tmp_path, mock_config):
        """When both passes target the same orphan, it's reported only once."""
        old = _mkdir(tmp_path / "Movie-OLD.trickplay")
        _touch(tmp_path / "Movie-NEW.mkv")

        registry = _make_registry_with_servers(["jellyfin"])
        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie-NEW.mkv"),
            deleted_paths=[str(tmp_path / "Movie-OLD.mkv")],
            registry=registry,
            config=mock_config,
        )

        # Targeted pass got it first; sweep saw it was already removed.
        assert removed.count(old) == 1
        assert not old.exists()

    def test_no_adapters_configured_returns_empty(self, tmp_path, mock_config):
        """Empty registry → nothing to enumerate → no-op."""
        registry = MagicMock()
        registry.configs.return_value = []
        _touch(tmp_path / "Movie.mkv")
        _mkdir(tmp_path / "Movie-OLD.trickplay")  # would be orphan if Jellyfin were configured

        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie.mkv"),
            deleted_paths=None,
            registry=registry,
            config=mock_config,
        )

        assert removed == []

    def test_empty_string_in_deleted_paths_is_ignored(self, tmp_path, mock_config):
        """Defensive: empty / falsy entries don't crash the pass."""
        _touch(tmp_path / "Movie.mkv")
        registry = _make_registry_with_servers(["jellyfin"])
        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie.mkv"),
            deleted_paths=["", str(tmp_path / "missing.mkv")],
            registry=registry,
            config=mock_config,
        )
        assert removed == []


# ---------------------------------------------------------------------------
# In-place upgrade safety (Radarr deletedFiles[] echoes the new path)
# ---------------------------------------------------------------------------


class TestInPlaceUpgradeSafety:
    """Regression: Radarr's ``Download`` webhook for an in-place upgrade
    (same filename overwritten with new content) lists the path of the
    OLD file in ``deletedFiles[]`` — but that path now hosts the NEW
    file. Pre-fix, cleanup happily deleted the new file's sidecars
    because the basename matched. The retry's regenerate eventually
    restored them, hiding the data loss in the slow path.

    Reproduced live: Radarr fired
    ``deletedFiles=[/disk/.../Gary HDSWEB.mkv]`` for an in-place
    upgrade; cleanup deleted the live ``.trickplay/`` + ``.bif`` until
    the retry restored them.

    The protections: nothing is removed while the deleted path, in any
    local form, is still on disk or a video of that name is in its
    folder, nor from a folder that is the new file's own seen through
    another mount.
    """

    def test_in_place_upgrade_same_path_preserves_live_artifacts(self, tmp_path, mock_config):
        """deletedFiles=[same path as canonical] → live sidecars preserved."""
        # Live artifacts after a successful publish.
        live_mkv = _touch(tmp_path / "Movie.mkv")
        live_trickplay = _mkdir(tmp_path / "Movie.trickplay")
        live_bif = _touch(tmp_path / "Movie-320-10.bif")

        registry = _make_registry_with_servers(["jellyfin", "emby"])
        removed = cleanup_orphaned_outputs(
            str(live_mkv),
            # Radarr's payload claims the same path was deleted (in-place upgrade).
            deleted_paths=[str(live_mkv)],
            registry=registry,
            config=mock_config,
        )

        assert removed == [], (
            "In-place upgrade MUST NOT delete the live file's sidecars "
            "even when Radarr's deletedFiles[] echoes the new path."
        )
        assert live_trickplay.exists()
        assert live_bif.exists()

    def test_in_place_upgrade_different_mount_same_basename(self, tmp_path, mock_config):
        """deletedFiles=[different mount path, same basename] → still preserved.

        Path-mapping edge case: Radarr might surface ``/data/Movies/X.mkv``
        while the canonical path is ``/disk/Movies/X.mkv``. Both
        resolve to the same file via path mapping; the basename equality
        check protects against this even when ``os.path.exists`` for
        the foreign mount returns False.
        """
        live_mkv = _touch(tmp_path / "Movie.mkv")
        live_trickplay = _mkdir(tmp_path / "Movie.trickplay")

        registry = _make_registry_with_servers(["jellyfin"])
        # Different folder, same basename — simulates Radarr giving a
        # different mount path.
        foreign_mount_path = "/never_existed/Movies/Movie.mkv"
        removed = cleanup_orphaned_outputs(
            str(live_mkv),
            deleted_paths=[foreign_mount_path],
            registry=registry,
            config=mock_config,
        )

        assert removed == [], (
            "Same basename as canonical_path MUST trigger the safety "
            "skip even when the deleted_paths entry references a "
            "different mount."
        )
        assert live_trickplay.exists()

    def test_genuine_upgrade_with_different_basename_still_cleans(self, tmp_path, mock_config):
        """Sanity: when the upgrade ACTUALLY changed basenames (different
        release group), cleanup still removes the orphan. The safety
        guards above must not be so broad they break the happy path.
        """
        # Simulate a real upgrade: -OLD.mkv was replaced by -NEW.mkv.
        new_mkv = _touch(tmp_path / "Movie-NEW.mkv")
        old_orphan = _mkdir(tmp_path / "Movie-OLD.trickplay")
        # The OLD .mkv is gone (Radarr deleted it after import).

        registry = _make_registry_with_servers(["jellyfin"])
        removed = cleanup_orphaned_outputs(
            str(new_mkv),
            deleted_paths=[str(tmp_path / "Movie-OLD.mkv")],
            registry=registry,
            config=mock_config,
        )

        assert old_orphan in removed
        assert not old_orphan.exists()


# ---------------------------------------------------------------------------
# Integration: cleanup runs on the all-fresh fast path
# ---------------------------------------------------------------------------


class TestCleanupOnAllFreshFastPath:
    """Smoke-test regression: the all-fresh fast path in
    ``process_canonical_path`` (``All publishers' outputs already fresh —
    skipping FFmpeg``) MUST still invoke cleanup. Pre-fix the fast path
    returned without calling ``cleanup_orphaned_outputs``, so an upgrade
    webhook arriving for a file whose outputs were already on disk
    silently dropped the deletion signal — orphan ``.trickplay/`` /
    ``.bif`` sidecars from the old release lingered forever.

    Reproduced in a production smoke test with a Radarr upgrade payload. First dispatch ran the cleanup
    code path, second hit the all-fresh fast path and orphans survived
    until this fix landed.
    """

    def test_fast_path_invokes_cleanup_with_deleted_paths(self, tmp_path, mock_config):
        """End-to-end: process_canonical_path → all-fresh path → orphan removed.

        Builds a real ServerRegistry + on-disk artifacts so the all-fresh
        check actually fires. The fake orphan should be gone after dispatch
        even though FFmpeg never ran.
        """
        from media_preview_generator.processing.multi_server import process_canonical_path
        from media_preview_generator.servers import ServerRegistry

        media_dir = tmp_path / "Movie (2024)"
        media_dir.mkdir()
        live_mkv = _touch(media_dir / "Movie (2024) -NEW.mkv")
        # Live trickplay matches NEW basename — must NOT be removed.
        live_trickplay_dir = media_dir / "Movie (2024) -NEW.trickplay" / "320 - 10x10"
        live_trickplay_dir.mkdir(parents=True)
        sheet0 = _touch(live_trickplay_dir / "0.jpg", b"\xff\xd8\xff")
        # Stamp the journal so outputs_fresh_for_source returns True.
        from media_preview_generator.output.journal import write_meta

        write_meta([sheet0], str(live_mkv), publisher="jellyfin_trickplay")
        # Orphan from the OLD release — should be cleaned up.
        old_trickplay = _mkdir(media_dir / "Movie (2024) -OLD.trickplay")

        registry = ServerRegistry.from_settings(
            [
                {
                    "id": "jelly-1",
                    "type": "jellyfin",
                    "name": "JellyTest",
                    "enabled": True,
                    "url": "http://jelly:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": [str(tmp_path)],
                            "enabled": True,
                        }
                    ],
                    "exclude_paths": [],
                    "output": {"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 10},
                }
            ],
        )

        # Stub trigger_refresh + resolve_remote_path so the fast path
        # doesn't try to actually hit Jellyfin over the wire.
        from unittest.mock import patch as _patch

        from media_preview_generator.servers.jellyfin import JellyfinServer

        with (
            _patch.object(JellyfinServer, "trigger_refresh") as refresh_mock,
            _patch.object(JellyfinServer, "resolve_remote_path_to_item_id", return_value=None),
        ):
            mock_config.working_tmp_folder = str(tmp_path / "tmp")
            process_canonical_path(
                canonical_path=str(live_mkv),
                registry=registry,
                config=mock_config,
                deleted_paths=[str(media_dir / "Movie (2024) -OLD.mkv")],
                schedule_retry_on_not_indexed=False,
            )

        # Orphan removed (the regression: pre-fix it survived).
        assert not old_trickplay.exists(), (
            "All-fresh fast path failed to run cleanup_orphaned_outputs — "
            "orphan trickplay dir from previous release survived the dispatch."
        )
        # Live artifact preserved.
        assert live_trickplay_dir.exists()
        # The deleted-path nudge fired on the fast path too —
        # boundary-kwargs assertion per .claude/rules/testing.md.
        assert refresh_mock.called, "trigger_refresh was never invoked on the fast path"
        deleted_calls = [c for c in refresh_mock.call_args_list if c.kwargs.get("deleted_paths")]
        assert deleted_calls, (
            "trigger_refresh was called but never with deleted_paths — "
            "Jellyfin/Emby never received UpdateType:Deleted for the old release."
        )
        assert deleted_calls[0].kwargs["deleted_paths"] == [str(media_dir / "Movie (2024) -OLD.mkv")]


class TestPlexOnlySkipsFolderListing:
    """Plex writes into its own config dir, so cleanup must not list the media folder (a network call per file)."""

    def test_plex_only_registry_never_lists_media_folder(self, tmp_path, mock_config, monkeypatch):
        _touch(tmp_path / "Movie.mkv")
        registry = _make_registry_with_servers(["plex"])
        listed = MagicMock(return_value=[])
        monkeypatch.setattr("media_preview_generator.processing.multi_server._list_media_files", listed)

        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie.mkv"), deleted_paths=[], registry=registry, config=mock_config
        )

        assert removed == []
        listed.assert_not_called()

    def test_plex_plus_emby_still_sweeps_once(self, tmp_path, mock_config, monkeypatch):
        _touch(tmp_path / "Movie.mkv")
        registry = _make_registry_with_servers(["plex", "emby"])
        listed = MagicMock(return_value=[tmp_path / "Movie.mkv"])
        monkeypatch.setattr("media_preview_generator.processing.multi_server._list_media_files", listed)

        cleanup_orphaned_outputs(str(tmp_path / "Movie.mkv"), deleted_paths=[], registry=registry, config=mock_config)

        listed.assert_called_once_with(tmp_path)


class TestCleanupBuildsOnlySidecarFormats:
    """Cleanup runs after every published file, so a server it has no business with must not be mentioned each time."""

    @pytest.mark.parametrize(
        ("server_type", "output"),
        [(ServerType.PLEX, {}), (ServerType.EMBY, {"adapter": "no_such_format"})],
        ids=["plex-without-config-folder", "unknown-format"],
    )
    @pytest.mark.parametrize("enabled", [True, False])
    def test_a_server_that_cannot_publish_logs_nothing(
        self, tmp_path, mock_config, loguru_caplog, server_type, output, enabled
    ):
        _touch(tmp_path / "Movie.mkv")
        orphan = _touch(tmp_path / "Gone-320-10.bif")
        registry = _make_registry_with_servers(["emby"])
        registry.configs.return_value = [
            ServerConfig(
                id="other", type=server_type, name="Other", enabled=enabled, url="http://x", auth={}, output=output
            ),
            *registry.configs(),
        ]

        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Movie.mkv"), deleted_paths=None, registry=registry, config=mock_config
        )

        assert removed == [orphan], "the Emby server's own cleanup must still run"
        assert [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"] == []


class TestUnreachableVideosKeepTheirPreviews:
    """A symlink library (debrid, rclone) can lose some targets for a while, and a stale network handle or an I/O error
    makes an ordinary file unreadable: each is still listed in its folder, so its previews stay."""

    @staticmethod
    def _season(tmp_path: Path) -> tuple[Path, list[Path]]:
        """E01 with its target on disk, E02 without, and E02's previews."""
        season = _mkdir(tmp_path / "Show" / "Season 01")
        (season / "Show E01.mkv").symlink_to(_touch(tmp_path / "cloud" / "Show E01.mkv"))
        (season / "Show E02.mkv").symlink_to(tmp_path / "cloud" / "offline" / "Show E02.mkv")
        previews = [
            _touch(season / "Show E02-320-10.bif"),
            _touch(season / "Show E02-320-10.bif.meta"),
            _mkdir(season / "Show E02.trickplay"),
        ]
        return season, previews

    def test_the_sweep_keeps_the_previews_of_a_link_whose_target_is_offline(self, tmp_path, mock_config):
        season, previews = self._season(tmp_path)
        orphan = _mkdir(season / "Gone.trickplay")

        removed = cleanup_orphaned_outputs(
            str(season / "Show E01.mkv"),
            deleted_paths=None,
            registry=_make_registry_with_servers(["emby", "jellyfin"]),
            config=mock_config,
        )

        assert removed == [orphan]
        assert all(path.exists() for path in previews)

    @pytest.mark.parametrize("deleted", ["Show E02.mkv", "Show E02.avi"], ids=["the-link-itself", "older-container"])
    def test_a_deleted_path_never_costs_an_offline_link_its_previews(self, tmp_path, mock_config, deleted):
        season, previews = self._season(tmp_path)
        elsewhere = _touch(tmp_path / "Show" / "Season 02" / "Show E09.mkv")

        removed = cleanup_orphaned_outputs(
            str(elsewhere),
            deleted_paths=[str(season / deleted)],
            registry=_make_registry_with_servers(["emby", "jellyfin"], library=tmp_path / "Show"),
            config=mock_config,
        )

        assert removed == []
        assert all(path.exists() for path in previews)

    def test_a_file_that_cannot_be_read_still_counts_as_there(self, tmp_path, mock_config, monkeypatch):
        """``is_file`` answers False for a stale handle or an I/O error (every error from Python 3.14 on)."""
        _touch(tmp_path / "Show E01.mkv")
        _touch(tmp_path / "Show E02.mkv")
        preview = _touch(tmp_path / "Show E02-320-10.bif")
        real_is_file = Path.is_file
        monkeypatch.setattr(
            Path, "is_file", lambda self, **kw: self.name != "Show E02.mkv" and real_is_file(self, **kw)
        )

        removed = cleanup_orphaned_outputs(
            str(tmp_path / "Show E01.mkv"),
            deleted_paths=None,
            registry=_make_registry_with_servers(["emby"]),
            config=mock_config,
        )

        assert removed == []
        assert preview.exists()

    def test_an_entry_whose_kind_cannot_be_told_counts_as_a_video(self, tmp_path, monkeypatch):
        """Some network folders list names without their kind, so telling a folder from a file asks the server."""
        listing = MagicMock()
        listing.__enter__.return_value = [
            SimpleNamespace(
                name="Show E02.mkv",
                path=str(tmp_path / "Show E02.mkv"),
                is_dir=MagicMock(side_effect=OSError(errno.ESTALE, "Stale file handle")),
            )
        ]
        monkeypatch.setattr("media_preview_generator.processing.multi_server.os.scandir", lambda folder: listing)

        assert _list_media_files(tmp_path) == [tmp_path / "Show E02.mkv"]


class TestDeletedPathsOutsideTheLibraries:
    """The paths come from a webhook, so previews are only removed where a library of an enabled server is."""

    @pytest.fixture()
    def outside(self, tmp_path) -> list[Path]:
        folder = tmp_path / "elsewhere"
        return [
            _mkdir(folder / "Movie-OLD.trickplay"),
            _touch(folder / "Movie-OLD-320-10.bif"),
            _touch(folder / "Movie-OLD-320-10.bif.meta"),
        ]

    @pytest.mark.parametrize("deleted", ["elsewhere/Movie-OLD.mkv", "library/../elsewhere/Movie-OLD.mkv"])
    def test_sidecars_outside_every_library_stay(self, tmp_path, mock_config, outside, deleted):
        new_file = _touch(tmp_path / "library" / "Movie" / "Movie-NEW.mkv")

        removed = cleanup_orphaned_outputs(
            str(new_file),
            deleted_paths=[f"{tmp_path}/{deleted}"],
            registry=_make_registry_with_servers(["jellyfin", "emby"], library=tmp_path / "library"),
            config=mock_config,
        )

        assert removed == []
        assert all(path.exists() for path in outside)

    def test_the_mapped_form_is_what_a_library_has_to_hold(self, tmp_path, mock_config):
        """Radarr's own view (/movies) is in no library here; its local form is."""
        new_file = _touch(tmp_path / "library" / "Movie (2024)" / "Movie-NEW.mkv")
        old = _mkdir(tmp_path / "library" / "Movie" / "Movie-OLD.trickplay")

        removed = cleanup_orphaned_outputs(
            str(new_file),
            deleted_paths=["/movies/Movie/Movie-OLD.mkv"],
            registry=_make_registry_with_servers(
                ["jellyfin"],
                library="/jf/movies",
                path_mappings=[
                    {
                        "remote_prefix": "/jf/movies",
                        "local_prefix": str(tmp_path / "library"),
                        "webhook_prefixes": ["/movies"],
                    }
                ],
            ),
            config=mock_config,
        )

        assert removed == [old]

    def test_a_path_with_a_null_byte_does_not_stop_the_cleanup(self, tmp_path, mock_config):
        new_file = _touch(tmp_path / "Movie-NEW.mkv")
        orphan = _mkdir(tmp_path / "Gone.trickplay")

        removed = cleanup_orphaned_outputs(
            str(new_file),
            deleted_paths=[f"{tmp_path}/Old\0Folder/Movie-OLD.mkv"],
            registry=_make_registry_with_servers(["jellyfin"], library=tmp_path),
            config=mock_config,
        )

        assert removed == [orphan]


class TestDeletedPathWithTheNewFilesName:
    """The new file can carry the deleted one's name: replaced in place, seen through another mount, or moved."""

    @pytest.mark.parametrize("server", ["emby", "jellyfin"])
    def test_the_old_folder_is_cleaned_after_a_season_folder_rename(self, tmp_path, mock_config, server):
        show = tmp_path / "Show"
        new_file = _touch(show / "Season 01" / "Show E01.mkv")
        old_folder = _mkdir(show / "Season 1")
        old = (
            [_mkdir(old_folder / "Show E01.trickplay")]
            if server == "jellyfin"
            else [_touch(old_folder / "Show E01-320-10.bif"), _touch(old_folder / "Show E01-320-10.bif.meta")]
        )

        removed = cleanup_orphaned_outputs(
            str(new_file),
            deleted_paths=[str(old_folder / "Show E01.mkv")],
            registry=_make_registry_with_servers([server], library=show),
            config=mock_config,
        )

        assert removed == old
        assert not any(path.exists() for path in old)

    @pytest.fixture()
    def pool(self, tmp_path) -> tuple[Path, Path]:
        """Two disks behind one pooled mount: the video is on disk2, its preview was placed on disk1."""
        video = _touch(tmp_path / "disk2" / "Movie (2024)" / "Movie.mkv")
        return video, _mkdir(tmp_path / "disk1" / "Movie (2024)" / "Movie.trickplay")

    @pytest.mark.parametrize("mapped_disks", [("disk1", "disk2"), ("disk1",)], ids=["both-disks", "other-disk-only"])
    def test_a_file_replaced_in_place_on_a_pooled_mount_keeps_its_preview(
        self, tmp_path, mock_config, pool, mapped_disks
    ):
        video, preview = pool

        removed = cleanup_orphaned_outputs(
            str(video),
            deleted_paths=["/data/Movie (2024)/Movie.mkv"],
            registry=_make_registry_with_servers(
                ["jellyfin"],
                library="/data",
                path_mappings=[
                    {"remote_prefix": "/data", "local_prefix": str(tmp_path / disk)} for disk in mapped_disks
                ],
            ),
            config=mock_config,
        )

        assert removed == []
        assert preview.exists()

    @pytest.mark.parametrize("replaced_by", ["Movie.mkv", "Movie.mp4"], ids=["same-name", "other-container"])
    def test_another_files_upgrade_keeps_its_preview_on_the_other_disk_of_the_pool(
        self, tmp_path, mock_config, pool, replaced_by
    ):
        """A job hands every deleted path to each of its files, so the path can be another file's."""
        video, preview = pool
        video.rename(video.with_name(replaced_by))
        other = _touch(tmp_path / "disk2" / "Other (2023)" / "Other.mkv")

        removed = cleanup_orphaned_outputs(
            str(other),
            deleted_paths=["/data/Movie (2024)/Movie.mkv"],
            registry=_make_registry_with_servers(
                ["jellyfin"],
                library="/data",
                path_mappings=[
                    {"remote_prefix": "/data", "local_prefix": str(tmp_path / disk)} for disk in ("disk1", "disk2")
                ],
            ),
            config=mock_config,
        )

        assert removed == []
        assert preview.exists()

    def test_a_disk_of_the_pool_that_cannot_be_read_keeps_the_preview(self, tmp_path, mock_config, pool, monkeypatch):
        """Whether the video is on that disk can't be told, so its preview on the other one stays."""
        _video, preview = pool
        other = _touch(tmp_path / "disk1" / "Other (2023)" / "Other.mkv")
        disk2 = tmp_path / "disk2" / "Movie (2024)"
        real_listing = _list_media_files

        def listing(folder: Path) -> list[Path]:
            if folder == disk2:
                raise OSError(errno.EIO, "Input/output error")
            return real_listing(folder)

        monkeypatch.setattr("media_preview_generator.processing.multi_server._list_media_files", listing)

        removed = cleanup_orphaned_outputs(
            str(other),
            deleted_paths=["/data/Movie (2024)/Movie.avi"],
            registry=_make_registry_with_servers(
                ["jellyfin"],
                library="/data",
                path_mappings=[
                    {"remote_prefix": "/data", "local_prefix": str(tmp_path / disk)} for disk in ("disk1", "disk2")
                ],
            ),
            config=mock_config,
        )

        assert removed == []
        assert preview.exists()

    @pytest.mark.parametrize(("on_disk", "deleted"), [("NFD", "NFC"), ("NFC", "NFD")])
    def test_an_accented_name_stored_in_the_other_form_is_cleaned(self, tmp_path, mock_config, on_disk, deleted):
        new_file = _touch(tmp_path / "Le Film (2024)" / "Amélie-NEW.mkv")
        old_folder = _mkdir(tmp_path / "Le Film")
        old = _mkdir(old_folder / f"{unicodedata.normalize(on_disk, 'Amélie')}.trickplay")

        removed = cleanup_orphaned_outputs(
            str(new_file),
            deleted_paths=[str(old_folder / f"{unicodedata.normalize(deleted, 'Amélie')}.mkv")],
            registry=_make_registry_with_servers(["jellyfin"], library=tmp_path),
            config=mock_config,
        )

        assert removed == [old]
