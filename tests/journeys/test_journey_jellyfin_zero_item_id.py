"""Journey tests for the Jellyfin/Emby zero-item-id architecture (v3).

Pins the contracts that the v3 preview-adoption plan depends on:

* The tiles Jellyfin adopts are complete before their folder appears.
* Dispatcher skips the slow Pass-2 reverse-lookup for Jellyfin when the
  Media Preview Bridge plugin isn't installed (and for Emby always).
* Plugin presence toggles the recommendation for
  ``ExtractTrickplayImagesDuringLibraryScan``.
* ``previews_readiness()`` probe aggregates version, plugin, library
  settings, and server-wide ``TrickplayOptions`` into one payload.
* ``trickplay_fix_all()`` sequences steps correctly.
* ``sync_trickplay_options()`` preserves admin-customised fields.

Every mock of ``resolve_remote_path_to_item_id`` / ``trigger_refresh``
asserts kwargs (not just call count) — per ``.claude/rules/testing.md``
Rule "Assert the kwargs the SUT controls".
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from media_preview_generator.output import BifBundle, JellyfinTrickplayAdapter
from media_preview_generator.processing.multi_server import _jellyfin_plugin_cached_installed, process_canonical_path
from media_preview_generator.servers import ServerType
from media_preview_generator.servers._embyish import EmbyApiClient
from media_preview_generator.servers.base import Library
from media_preview_generator.servers.jellyfin import JellyfinServer
from media_preview_generator.servers.registry import ServerRegistry

pytestmark = pytest.mark.journey


# ----- Test helpers -----


def _make_frame_dir(frame_dir: Path, count: int) -> None:
    frame_dir.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (320, 180), (10, 20, 30))
    for i in range(count):
        img.save(frame_dir / f"{i:05d}.jpg", "JPEG", quality=70)


def _seed_canonical(media_dir: Path, name: str = "Test (2024).mkv") -> Path:
    media_dir.mkdir(parents=True, exist_ok=True)
    f = media_dir / name
    f.write_bytes(b"placeholder")
    return f


def _make_bundle(canonical: str, frame_dir: Path, count: int) -> BifBundle:
    return BifBundle(
        canonical_path=canonical,
        frame_dir=frame_dir,
        bif_path=None,
        frame_interval=10,
        width=320,
        height=180,
        frame_count=count,
    )


def _server_config(
    *,
    server_id: str,
    server_type: ServerType,
    libraries: list[Library],
    output: dict | None = None,
) -> dict:
    return {
        "id": server_id,
        "type": server_type.value,
        "name": server_id,
        "enabled": True,
        "url": "http://x",
        "auth": {"token": "t", "method": "api_key", "api_key": "k"},
        "libraries": [
            {
                "id": lib.id,
                "name": lib.name,
                "remote_paths": list(lib.remote_paths),
                "enabled": lib.enabled,
            }
            for lib in libraries
        ],
        "exclude_paths": [],
        "output": output
        or {
            "adapter": {
                ServerType.PLEX: "plex_bundle",
                ServerType.EMBY: "emby_sidecar",
                ServerType.JELLYFIN: "jellyfin_trickplay",
            }[server_type],
            "plex_config_folder": "/cfg",
            "width": 320,
            "frame_interval": 10,
        },
    }


@pytest.fixture
def jellyfin_server_stub():
    """Minimal JellyfinServer with a stub config — no real network."""
    cfg = MagicMock()
    cfg.url = "http://jelly"
    cfg.name = "JellyTest"
    cfg.id = "jelly-test"
    cfg.auth = {"method": "api_key", "api_key": "k"}
    cfg.output = {"width": 320, "frame_interval": 10}
    cfg.libraries = []
    return JellyfinServer(cfg)


# ============================================================
# Section B — Atomic write guarantees
# ============================================================


class TestAtomicPublishSemantics:
    """Closes the Jellyfin 3 AM TrickplayImagesTask race — tiles are never
    observable in the final directory until fully written.

    ``TrickplayManager.RefreshTrickplayDataInternal`` L243–291 adopts
    ``existingFiles.Length > 0`` verbatim into ``ThumbnailCount`` on the
    DB row; once persisted, Branch A short-circuits forever.
    """

    def test_final_dir_never_visible_partially(self, tmp_path):
        frame_dir = tmp_path / "frames"
        _make_frame_dir(frame_dir, count=15)
        media_file = _seed_canonical(tmp_path / "X")

        final_dir = tmp_path / "X" / "Test (2024).trickplay"
        original_rename = os.rename
        # (final dir already visible?, tiles staged in the dir being renamed in)
        swaps: list[tuple[bool, int]] = []

        def spying_rename(src, dst):
            staged_sheets = Path(src) / "320 - 10x10"
            staged_tiles = len(list(staged_sheets.iterdir())) if staged_sheets.is_dir() else 0
            swaps.append((final_dir.exists(), staged_tiles))
            return original_rename(src, dst)

        with patch(
            "media_preview_generator.output.jellyfin_trickplay.os.rename",
            side_effect=spying_rename,
        ):
            adapter = JellyfinTrickplayAdapter(width=320)
            bundle = _make_bundle(str(media_file), frame_dir, 15)
            sheet0 = adapter.compute_output_paths(bundle, MagicMock(), item_id=None)[0]
            adapter.publish(bundle, [sheet0], item_id=None)

        assert swaps, "publish never renamed a staging dir into place"
        for visible, staged_tiles in swaps:
            assert not visible, "Final dir existed before the swap on a clean slate"
            assert staged_tiles > 0, (
                "Staging dir was empty when renamed into place — Jellyfin adoption would have "
                "persisted ThumbnailCount=0 to its DB."
            )


# ============================================================
# Section C — Dispatcher per-vendor lookup policy
# ============================================================


class TestDispatcherLookupPolicy:
    """Per-vendor lookup behaviour verified end-to-end via process_canonical_path.

    Plex       → never look up (the bundle hash comes from the local file).
    Emby       → never look up when no hint (adapter doesn't need it).
    Jellyfin + plugin   → look up (plugin endpoint is cheap, unlocks Mode A).
    Jellyfin no plugin  → never look up (Pass-2 costs ~30s for nothing).
    """

    def _run(
        self,
        tmp_path,
        mock_config_for_processing,
        server_type: ServerType,
        *,
        item_id_by_server: dict[str, str] | None = None,
        plugin_installed: bool | None = None,
        lookup_mock=None,
        refresh_mock=None,
    ):
        """Dispatch a single file. ``lookup_mock`` / ``refresh_mock`` let the
        caller supply the outer patch so assertions run on a mock the
        test controls (instead of a shadowed inner patch)."""
        media_file = _seed_canonical(tmp_path / "data" / "movies")
        media_root = str(tmp_path / "data" / "movies")

        registry = ServerRegistry.from_settings(
            [
                _server_config(
                    server_id="s1",
                    server_type=server_type,
                    libraries=[Library(id="1", name="M", remote_paths=(media_root,), enabled=True)],
                )
            ],
        )

        if server_type is ServerType.JELLYFIN and plugin_installed is not None:
            live = registry.get("s1")
            if live is not None:
                live._media_preview_bridge_installed = plugin_installed

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            _make_frame_dir(Path(output_folder), count=3)
            return (True, 3, "h264", 1.0, 30.0, None)

        # Only apply the default fallbacks the caller didn't override.
        patches: list = []
        if lookup_mock is None:
            patches.append(patch.object(EmbyApiClient, "resolve_remote_path_to_item_id", return_value=None))
        if refresh_mock is None:
            from media_preview_generator.servers.emby import EmbyServer

            # BOTH vendors. Only Jellyfin was stubbed, so the Emby-typed
            # rows in this matrix fell through to the real
            # EmbyServer._trigger_path_refresh — a live HTTP call to a host
            # that doesn't resolve, 5s a piece. That made
            # test_emby_skips_lookup_when_no_hint the slowest test in the
            # suite and put it first in line to blow the 30s per-test
            # timeout on a busy machine.
            patches.append(patch.object(JellyfinServer, "trigger_refresh", return_value=None))
            patches.append(patch.object(EmbyServer, "trigger_refresh", return_value=None))
        patches.append(
            patch(
                "media_preview_generator.processing.multi_server.generate_images",
                side_effect=fake_generate_images,
            )
        )

        from contextlib import ExitStack

        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            result = process_canonical_path(
                canonical_path=str(media_file),
                registry=registry,
                config=mock_config_for_processing,
                item_id_by_server=item_id_by_server,
            )

        return result

    def test_emby_skips_lookup_when_no_hint(self, tmp_path, mock_config):
        mock_config.working_tmp_folder = str(tmp_path / "tmp")
        with patch.object(EmbyApiClient, "resolve_remote_path_to_item_id", return_value=None) as lookup_mock:
            self._run(tmp_path, mock_config, ServerType.EMBY, lookup_mock=lookup_mock)
        lookup_mock.assert_not_called()

    def test_jellyfin_skips_lookup_when_no_plugin(self, tmp_path, mock_config):
        mock_config.working_tmp_folder = str(tmp_path / "tmp")
        with patch.object(EmbyApiClient, "resolve_remote_path_to_item_id", return_value=None) as lookup_mock:
            self._run(
                tmp_path,
                mock_config,
                ServerType.JELLYFIN,
                plugin_installed=False,
                lookup_mock=lookup_mock,
            )
        lookup_mock.assert_not_called()

    def test_jellyfin_uses_lookup_when_plugin_installed(self, tmp_path, mock_config):
        """With the plugin installed, the item-id lookup is cheap (~200ms)
        and unlocks Mode A instant activation, so the dispatcher pays for
        it even when no hint is provided."""
        mock_config.working_tmp_folder = str(tmp_path / "tmp")

        with patch.object(
            EmbyApiClient, "resolve_remote_path_to_item_id", return_value="jellyfin-item-42"
        ) as lookup_mock:
            self._run(
                tmp_path,
                mock_config,
                ServerType.JELLYFIN,
                plugin_installed=True,
                lookup_mock=lookup_mock,
            )
        lookup_mock.assert_called()
        # Kwargs discipline (per .claude/rules/testing.md): the lookup
        # must receive the canonical path we're dispatching — not an
        # internal cache key or a truncated version. Otherwise a
        # regression that swaps args to the wrong order slips through.
        call = lookup_mock.call_args
        received_path = call.args[0] if call.args else call.kwargs.get("remote_path", "")
        assert received_path == str(tmp_path / "data" / "movies" / "Test (2024).mkv")

    # Plex's cell is ``TestPlexLocalPublishing`` in tests/test_processing_multi_server.py.

    def test_emby_honours_hint(self, tmp_path, mock_config):
        """Matrix completion: hint-first semantics apply to Emby too
        (not just Jellyfin). A regression that ignored hints for Emby
        would make every webhook that DID supply one eat a path-based
        refresh when the item-specific refresh was available."""
        mock_config.working_tmp_folder = str(tmp_path / "tmp")
        refresh_args: list[dict] = []

        def capture_refresh(self, *, item_id, remote_path, deleted_paths=None):
            refresh_args.append({"item_id": item_id, "remote_path": remote_path, "deleted_paths": deleted_paths})

        from media_preview_generator.servers.emby import EmbyServer

        with (
            patch.object(EmbyApiClient, "resolve_remote_path_to_item_id", return_value=None) as lookup_mock,
            patch.object(EmbyServer, "trigger_refresh", autospec=True, side_effect=capture_refresh) as refresh_mock,
        ):
            self._run(
                tmp_path,
                mock_config,
                ServerType.EMBY,
                item_id_by_server={"s1": "emby-hint-abc"},
                lookup_mock=lookup_mock,
                refresh_mock=refresh_mock,
            )

        # Hint bypasses any lookup; trigger_refresh receives the hint.
        lookup_mock.assert_not_called()
        assert refresh_args, "trigger_refresh was never invoked"
        assert refresh_args[0]["item_id"] == "emby-hint-abc"
        assert refresh_args[0]["remote_path"] == str(tmp_path / "data" / "movies" / "Test (2024).mkv")

    def test_hint_is_honoured_regardless_of_vendor(self, tmp_path, mock_config):
        """A webhook hint bypasses the lookup for every vendor — no HTTP
        round-trip needed when the caller already knows the id."""
        mock_config.working_tmp_folder = str(tmp_path / "tmp")

        refresh_args: list[dict] = []

        def capture_refresh(self, *, item_id, remote_path, deleted_paths=None):
            refresh_args.append({"item_id": item_id, "remote_path": remote_path, "deleted_paths": deleted_paths})

        with (
            patch.object(EmbyApiClient, "resolve_remote_path_to_item_id", return_value=None) as lookup_mock,
            patch.object(JellyfinServer, "trigger_refresh", autospec=True, side_effect=capture_refresh) as refresh_mock,
        ):
            self._run(
                tmp_path,
                mock_config,
                ServerType.JELLYFIN,
                item_id_by_server={"s1": "hint-xyz"},
                plugin_installed=False,
                lookup_mock=lookup_mock,
                refresh_mock=refresh_mock,
            )

        lookup_mock.assert_not_called()
        assert refresh_args, "trigger_refresh was never invoked"
        assert refresh_args[0]["item_id"] == "hint-xyz"
        assert refresh_args[0]["remote_path"] == str(tmp_path / "data" / "movies" / "Test (2024).mkv")


# ============================================================
# Section D — previews_readiness() probe
# ============================================================


class TestTrickplayReadiness:
    """The unified readiness payload drives the UI card."""

    def _stub_probes(self, jelly, *, plugin_installed=True, library_options=None, trickplay_options=None):
        """Stub all HTTP calls the readiness probe makes.

        Jellyfin 10.11 returns ``TrickplayOptions`` as a NESTED property
        inside ``/System/Configuration`` (there's no /System/Configuration/trickplay
        sub-path — verified live against 10.11.8 returning 404).
        """
        library_options = library_options or {
            "EnableTrickplayImageExtraction": True,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": not plugin_installed,
            "EnableRealtimeMonitor": True,
        }
        trickplay_options = trickplay_options or {
            "TileWidth": 10,
            "TileHeight": 10,
            "WidthResolutions": [320],
            "Interval": 10000,
        }

        def fake_request(method, url, **kwargs):
            resp = MagicMock(status_code=200, raise_for_status=MagicMock())
            if "/MediaPreviewBridge/Ping" in url:
                resp.status_code = 200 if plugin_installed else 404
                resp.json = MagicMock(
                    return_value={"ok": plugin_installed, "version": "1.0.2"} if plugin_installed else {}
                )
            elif "/System/Info" in url:
                resp.json = MagicMock(return_value={"Version": "10.11.2", "Id": "srv"})
            elif "/Library/VirtualFolders" in url:
                resp.json = MagicMock(
                    return_value=[{"Name": "Movies", "ItemId": "1", "LibraryOptions": library_options}]
                )
            elif url.rstrip("/").endswith("/System/Configuration"):
                # TrickplayOptions nests inside the full config dict.
                resp.json = MagicMock(return_value={"TrickplayOptions": trickplay_options})
            else:
                resp.json = MagicMock(return_value={})
            return resp

        return patch.object(JellyfinServer, "_request", side_effect=fake_request)

    @staticmethod
    def _section(readiness, section_id):
        return next(sec for sec in readiness["sections"] if sec["id"] == section_id)

    def test_all_green_with_plugin(self, jellyfin_server_stub):
        with self._stub_probes(jellyfin_server_stub, plugin_installed=True):
            readiness = jellyfin_server_stub.previews_readiness()

        assert readiness["overall_ok"] is True
        assert self._section(readiness, "version")["ok"] is True
        assert self._section(readiness, "library_settings")["ok"] is True
        assert self._section(readiness, "server_options")["ok"] is True

    def test_flags_tile_geometry_mismatch(self, jellyfin_server_stub):
        """Server TileWidth=8 mismatches our adapter's 10 => the geometry check fails."""
        bad_options = {"TileWidth": 8, "TileHeight": 8, "WidthResolutions": [320], "Interval": 10000}
        with self._stub_probes(jellyfin_server_stub, plugin_installed=True, trickplay_options=bad_options):
            readiness = jellyfin_server_stub.previews_readiness()

        section = self._section(readiness, "server_options")
        assert section["ok"] is False
        geometry = next(c for c in section["checks"] if c["id"] == "trickplay_geometry")
        assert geometry["ok"] is False
        assert "TileWidth" in (geometry["reason"] or "")

    def test_warns_on_old_jellyfin(self, jellyfin_server_stub):
        """Jellyfin < 10.10 pre-dates SaveTrickplayWithMedia."""

        def fake_request(method, url, **kwargs):
            resp = MagicMock(status_code=200, raise_for_status=MagicMock())
            if "/System/Info" in url:
                resp.json = MagicMock(return_value={"Version": "10.9.11", "Id": "srv"})
            elif "/MediaPreviewBridge/Ping" in url:
                resp.status_code = 404
                resp.json = MagicMock(return_value={})
            elif "/Library/VirtualFolders" in url:
                resp.json = MagicMock(return_value=[])
            elif url.rstrip("/").endswith("/System/Configuration"):
                resp.json = MagicMock(
                    return_value={
                        "TrickplayOptions": {
                            "TileWidth": 10,
                            "TileHeight": 10,
                            "WidthResolutions": [320],
                            "Interval": 10000,
                        }
                    }
                )
            else:
                resp.json = MagicMock(return_value={})
            return resp

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            readiness = jellyfin_server_stub.previews_readiness()

        assert self._section(readiness, "version")["ok"] is False
        assert readiness["overall_ok"] is False


# ============================================================
# Section E — trickplay_fix_all step sequencing
# ============================================================


class TestTrickplayFixAll:
    """The auto-fix endpoint sequences install → apply_settings → sync_geometry."""

    def test_sequences_steps_in_order(self, jellyfin_server_stub):
        """``install_plugin=True`` with the plugin absent: install, then the library settings, then the tile geometry."""
        sent: list[tuple[str, str, object]] = []
        library_options = {
            "EnableTrickplayImageExtraction": False,
            "SaveTrickplayWithMedia": True,
            "ExtractTrickplayImagesDuringLibraryScan": False,
            "EnableRealtimeMonitor": True,
        }
        trickplay_options = {"TileWidth": 8, "TileHeight": 8, "WidthResolutions": [320], "Interval": 10000}

        def fake_request(method, url, **kwargs):
            sent.append((method, url, kwargs.get("json_body")))
            resp = MagicMock(status_code=200, raise_for_status=MagicMock())
            if url == "/MediaPreviewBridge/Ping":
                resp.status_code = 404
            elif url == "/Repositories":
                resp.json = MagicMock(return_value=[])
            elif url == "/Library/VirtualFolders":
                resp.json = MagicMock(
                    return_value=[{"Name": "M", "ItemId": "1", "LibraryOptions": dict(library_options)}]
                )
            elif url == "/System/Configuration":
                resp.json = MagicMock(return_value={"TrickplayOptions": dict(trickplay_options)})
            return resp

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            result = jellyfin_server_stub.trickplay_fix_all(install_plugin=True)

        assert result["ok"] is True, result
        assert [(step["step"], step["ok"]) for step in result["steps"]] == [
            ("install_plugin", True),
            ("apply_recommended_settings", True),
            ("sync_trickplay_options", True),
        ], result
        assert [(method, url) for method, url, _body in sent] == [
            ("GET", "/MediaPreviewBridge/Ping"),
            ("GET", "/Repositories"),
            ("POST", "/Repositories"),
            ("POST", "/Packages/Installed/Media%20Preview%20Bridge"),
            ("POST", "/System/Restart"),
            ("GET", "/Library/VirtualFolders"),
            ("POST", "/Library/VirtualFolders/LibraryOptions"),
            ("GET", "/System/Configuration"),
            ("POST", "/System/Configuration"),
        ]
        bodies = {url: body for method, url, body in sent if method == "POST"}
        # No plugin yet, so Jellyfin has to adopt the tiles itself during a library scan.
        assert bodies["/Library/VirtualFolders/LibraryOptions"] == {
            "Id": "1",
            "LibraryOptions": {
                **library_options,
                "EnableTrickplayImageExtraction": True,
                "ExtractTrickplayImagesDuringLibraryScan": True,
            },
        }
        assert bodies["/System/Configuration"] == {
            "TrickplayOptions": {**trickplay_options, "TileWidth": 10, "TileHeight": 10}
        }

    def test_fix_all_warms_plugin_cache_before_applying_settings(self, jellyfin_server_stub):
        """Regression: fix-all was calling apply_recommended_settings with
        a cold plugin cache, which made _recommended_settings() default to
        Mode B (scan-extraction True) and flip ExtractTrickplayImagesDuringLibraryScan
        to True on every library — breaking the user's Mode A setup.

        Live-observed bug: fix-all on a plugin-installed server with
        install_plugin=False corrupted all libraries' scan-extraction flag.

        Fix: always probe plugin Ping at the start of fix_all so the
        cache is warm before apply_recommended_settings reads it.
        """
        posted_library_options: list[dict] = []

        def fake_request(method, url, **kwargs):
            resp = MagicMock(status_code=200, raise_for_status=MagicMock())
            if "/MediaPreviewBridge/Ping" in url:
                resp.status_code = 200
                resp.json = MagicMock(return_value={"ok": True, "version": "1.0.2"})
            elif "/Library/VirtualFolders/LibraryOptions" in url and method == "POST":
                posted_library_options.append(kwargs.get("json_body") or {})
            elif "/Library/VirtualFolders" in url:
                # SaveTrickplayWithMedia wrong — must be fixed. Scan-extraction
                # is correctly OFF (Mode A). Fix-all must NOT flip it ON.
                resp.json = MagicMock(
                    return_value=[
                        {
                            "Name": "Movies",
                            "ItemId": "1",
                            "LibraryOptions": {
                                "EnableTrickplayImageExtraction": True,
                                "SaveTrickplayWithMedia": False,  # needs fix
                                "ExtractTrickplayImagesDuringLibraryScan": False,  # correct Mode A
                                "EnableRealtimeMonitor": True,
                            },
                        }
                    ]
                )
            elif url.rstrip("/").endswith("/System/Configuration"):
                if method == "GET":
                    resp.json = MagicMock(
                        return_value={
                            "TrickplayOptions": {
                                "TileWidth": 10,
                                "TileHeight": 10,
                                "WidthResolutions": [320],
                                "Interval": 10000,
                            }
                        }
                    )
            return resp

        # Pre-condition: plugin cache cold (fresh JellyfinServer instance).
        jellyfin_server_stub._media_preview_bridge_installed = None

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            result = jellyfin_server_stub.trickplay_fix_all(install_plugin=False)

        assert result["ok"] is True
        # Cache MUST be warm now — proves the probe ran.
        assert jellyfin_server_stub._media_preview_bridge_installed is True

        # Critical: the POSTed library options MUST NOT flip scan-extraction
        # to True. Before the fix this would be True (cold cache →
        # recommended Mode B → flip).
        assert len(posted_library_options) == 1, f"Expected 1 library POST, got {len(posted_library_options)}"
        sent_opts = posted_library_options[0]["LibraryOptions"]
        assert sent_opts["SaveTrickplayWithMedia"] is True, "SaveTrickplayWithMedia should be fixed"
        assert sent_opts["ExtractTrickplayImagesDuringLibraryScan"] is False, (
            f"ExtractTrickplayImagesDuringLibraryScan must stay False when plugin is installed "
            f"(Mode A). Got True — fix-all regressed and corrupted user's Mode A setup. "
            f"full options={sent_opts}"
        )

    def test_merges_trickplay_options_preserves_extras(self, jellyfin_server_stub):
        """sync_trickplay_options must fetch-merge-POST — admin fields
        like EnableHwAcceleration, Qscale, ProcessThreads survive.

        Jellyfin 10.11 nests TrickplayOptions inside /System/Configuration,
        so the fetch-merge-POST operates on the full config dict (with
        every top-level field preserved too)."""
        posted_body: dict = {}

        def fake_request(method, url, **kwargs):
            resp = MagicMock(status_code=200, raise_for_status=MagicMock())
            if url.rstrip("/").endswith("/System/Configuration"):
                if method == "GET":
                    resp.json = MagicMock(
                        return_value={
                            "ServerName": "Jellytest",  # unrelated admin field
                            "LogFileRetentionDays": 3,  # unrelated admin field
                            "TrickplayOptions": {
                                "TileWidth": 8,  # will be rewritten to 10
                                "TileHeight": 8,
                                "WidthResolutions": [480],  # ours (320) will be prepended
                                "Interval": 5000,  # will be rewritten to 10000
                                "EnableHwAcceleration": True,  # must survive
                                "Qscale": 5,  # must survive
                                "ProcessThreads": 4,  # must survive
                            },
                        }
                    )
                else:
                    posted_body.update(kwargs.get("json_body") or {})
            return resp

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            outcome = jellyfin_server_stub.sync_trickplay_options()

        assert outcome["ok"] is True
        # Top-level config fields survived the round-trip.
        assert posted_body["ServerName"] == "Jellytest"
        assert posted_body["LogFileRetentionDays"] == 3
        # TrickplayOptions sub-dict was mutated correctly.
        tp = posted_body["TrickplayOptions"]
        assert tp["TileWidth"] == 10
        assert tp["TileHeight"] == 10
        assert tp["Interval"] == 10000
        # Our width was added (prepended so it's the default).
        assert tp["WidthResolutions"][0] == 320
        assert 480 in tp["WidthResolutions"]
        # Admin customisations survived.
        assert tp["EnableHwAcceleration"] is True
        assert tp["Qscale"] == 5
        assert tp["ProcessThreads"] == 4


# ============================================================
# Section F — Gap tests for in-session iteration branches
# ============================================================


class TestColdPluginCacheProbe:
    """_jellyfin_plugin_cached_installed probes the plugin on cache miss.

    Without this, every first dispatch after container restart would
    miss Mode A even when the plugin IS installed, because the registry
    builds a fresh JellyfinServer per dispatch and the cache is cold.
    """

    def test_cold_cache_probes_and_caches_installed(self, jellyfin_server_stub):
        server = jellyfin_server_stub
        assert server._media_preview_bridge_installed is None
        ping_resp = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True, "version": "1.0.2"}))

        with patch.object(JellyfinServer, "_request", return_value=ping_resp):
            assert _jellyfin_plugin_cached_installed(server) is True

        assert server._media_preview_bridge_installed is True

    @pytest.mark.parametrize(
        "ping",
        [{"side_effect": RuntimeError("boom")}, {"return_value": MagicMock(status_code=503)}],
        ids=["transport-error", "503"],
    )
    def test_an_unanswered_probe_is_false_and_not_kept(self, jellyfin_server_stub, ping):
        """No answer must not fail the dispatch: it runs without Mode A, and nothing is learned about the plugin."""
        with patch.object(JellyfinServer, "_request", **ping):
            assert _jellyfin_plugin_cached_installed(jellyfin_server_stub) is False

        assert jellyfin_server_stub._media_preview_bridge_installed is None

    def test_cold_cache_plugin_ping_returns_404(self, jellyfin_server_stub):
        """A 404 means no plugin: that answer is kept, so later dispatches don't ask again."""
        with patch.object(JellyfinServer, "_request", return_value=MagicMock(status_code=404)):
            assert _jellyfin_plugin_cached_installed(jellyfin_server_stub) is False

        assert jellyfin_server_stub._media_preview_bridge_installed is False

    def test_warm_cache_skips_probe(self, jellyfin_server_stub):
        jellyfin_server_stub._media_preview_bridge_installed = True

        with patch.object(JellyfinServer, "_request") as request:
            assert _jellyfin_plugin_cached_installed(jellyfin_server_stub) is True

        request.assert_not_called()


class TestPluginResolvePath404FallsThroughToBase:
    """When the plugin's ResolvePath endpoint returns 404, the
    Jellyfin subclass must fall through to the base-class resolver
    (Pass 0/1/2). This was observed live during end-to-end testing —
    the installed plugin had Ping but not ResolvePath on 10.11.0.0.

    Without the fallback, a partial-endpoint plugin would poison every
    lookup with a 404 and the dispatcher would think the file isn't
    on the server at all.
    """

    def test_plugin_404_falls_through_to_base_resolver(self, jellyfin_server_stub):
        """Plugin returns 404 on ResolvePath → base class's
        ``_uncached_resolve_remote_path_to_item_id`` takes over.

        Full request tuples (method, url, kwargs) captured and asserted
        so a regression that drops ``path=`` from the plugin call — or
        ``searchTerm=`` from the base call — is visible. Plain URL-
        substring assertions would have let both regressions through
        (same shape as the ?type= bug).
        """
        captured_calls: list[dict] = []

        def fake_request(method, url, **kwargs):
            captured_calls.append({"method": method, "url": url, "params": kwargs.get("params") or {}})
            resp = MagicMock(raise_for_status=MagicMock())
            if "/MediaPreviewBridge/ResolvePath" in url:
                resp.status_code = 404
                resp.json = MagicMock(return_value={})
                return resp
            resp.status_code = 200
            resp.json = MagicMock(return_value={"Items": []})
            return resp

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            result = jellyfin_server_stub._uncached_resolve_remote_path_to_item_id("/m/Foo.mkv")

        # Plugin was tried first with the RIGHT query param (path=).
        plugin_call = next(
            (c for c in captured_calls if "/MediaPreviewBridge/ResolvePath" in c["url"]),
            None,
        )
        assert plugin_call is not None, f"Plugin ResolvePath wasn't attempted. calls={captured_calls}"
        assert plugin_call["method"] == "GET"
        assert plugin_call["params"].get("path") == "/m/Foo.mkv", (
            f"Plugin called without 'path' query param (or wrong value). params={plugin_call['params']}"
        )

        # Base-class resolver fired after the 404 with the RIGHT search terms.
        plugin_idx = captured_calls.index(plugin_call)
        base_calls = [c for c in captured_calls[plugin_idx + 1 :] if "/Items" in c["url"]]
        assert base_calls, f"Base resolver never ran after plugin 404. calls={captured_calls}"
        # At least one base call must carry searchTerm. A regression
        # that silently dropped searchTerm would return every library
        # item and corrupt the path-tail match downstream.
        assert any(c["params"].get("searchTerm") for c in base_calls), (
            f"Base resolver didn't send searchTerm. base_calls={base_calls}"
        )
        # None because the base path also couldn't find the file —
        # expected behaviour when the file isn't indexed yet.
        assert result is None
