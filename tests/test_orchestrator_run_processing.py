"""Tests for ``run_processing`` in ``jobs/orchestrator.py``.

Plex, the dispatcher and the config are mocked to exercise the library scan flow, the webhook flow, cancellation,
error handling, callbacks and cleanup.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from media_preview_generator.jobs.orchestrator import (
    _build_path_mapping_mismatch_hints,
    _dispatch_processable_items,
    run_processing,
)
from media_preview_generator.processing import ProcessingResult
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.web.jobs import PRIORITY_NORMAL
from media_preview_generator.web.settings_manager import reset_settings_manager

MODULE = "media_preview_generator.jobs.orchestrator"


def _make_config(tmp_path, **overrides):
    """Build a minimal mock config with sane defaults."""
    defaults = {
        "gpu_threads": 0,
        "cpu_threads": 1,
        "working_tmp_folder": str(tmp_path / "work"),
        "webhook_paths": None,
        "sort_by": None,
        "plex_url": "http://plex:32400",
        "plex_token": "tok",
        "server_id_filter": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@contextmanager
def fake_dispatch():
    """Replace the shared dispatcher with a recorder.

    ``run_processing`` hands its ProcessableItems to ``_dispatch_processable_items``. This stub forwards them to
    ``runner.return_value.dispatch_items(items, config, registry, library_name=...)`` so a test can set the
    tracker-style result it gets back and assert on exactly what was dispatched.
    """
    runner = MagicMock()

    def bridge(items, *, config, registry, library_name="", return_result=False, **kwargs):
        runner.dispatch_kwargs = kwargs
        result = runner.return_value.dispatch_items(
            [item for _server_cfg, item in items], config, registry, library_name=library_name
        )
        return result if return_result else result["outcome"]

    with patch(f"{MODULE}._dispatch_processable_items", side_effect=bridge):
        yield runner


@contextmanager
def _real_dispatch_with_mock_dispatcher(result):
    """Run the real ``_dispatch_processable_items`` against a dispatcher whose tracker returns ``result``."""
    tracker = MagicMock(completed=result["completed"])
    tracker.get_result.return_value = result
    dispatcher = MagicMock()
    dispatcher.submit_items.return_value = tracker
    with patch("media_preview_generator.jobs.dispatcher.get_dispatcher", return_value=dispatcher):
        yield dispatcher


def _pool_result(completed=0, failed=0, cancelled=False, outcome=None):
    """Build the tracker-style result dict the dispatcher returns for one dispatch."""
    if outcome is None:
        outcome = {r.value: 0 for r in ProcessingResult}
        outcome["generated"] = completed
        outcome["failed"] = failed
    return {
        "completed": completed,
        "failed": failed,
        "cancelled": cancelled,
        "outcome": outcome,
    }


def _processable(key, title, *, canonical_path=None, server_id="plex-1", library_id="lib-1"):
    """Build a :class:`ProcessableItem` for tests.

    Mirrors what ``PlexProcessor.list_canonical_paths`` would yield.
    ``canonical_path`` defaults to a unique path derived from ``title`` so
    dedup-by-path doesn't accidentally collapse distinct items.
    """
    from media_preview_generator.processing.types import ProcessableItem

    return ProcessableItem(
        canonical_path=canonical_path or f"/data/{title.replace(' ', '_')}_{key}.mkv",
        server_id=server_id,
        item_id_by_server={server_id: key} if key else {},
        title=title,
        library_id=library_id,
    )


def _processables(items, *, server_id="plex-1", library_id="lib-1"):
    """Bulk version of :func:`_processable` — converts ``[(key, title, _media)]``."""
    return [_processable(key, title, server_id=server_id, library_id=library_id) for key, title, *_ in items]


# ---------------------------------------------------------------------------
# Patches applied to every test
# ---------------------------------------------------------------------------


@contextmanager
def loguru_lines():
    """Capture loguru log lines as a list. Used by ``test_..._is_logged`` tests.

    The codebase uses ``loguru`` (not stdlib logging), so pytest's ``caplog``
    doesn't see anything. Add a temporary sink, yield the list, remove it
    on exit. Plain (non-underscore-prefixed) name so pytest doesn't try to
    auto-discover it as a fixture.
    """
    from loguru import logger as _loguru_logger

    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="DEBUG")
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Keep the failure log and the saved settings of other tests out.

    ``run_processing`` reads the saved servers to choose between the single-Plex and the multi-server scan, so a
    settings manager left holding an Emby or second Plex server would send a test down the other path.
    """
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "config"))
    reset_settings_manager()
    with (
        patch(f"{MODULE}.clear_failures"),
        patch(f"{MODULE}.log_failure_summary"),
    ):
        yield
    reset_settings_manager()


# ---------------------------------------------------------------------------
# Happy path: library scan flow
# ---------------------------------------------------------------------------


class TestMultiServerGuards:
    """Tests for the multi-server full-scan path.

    With no Plex configured, or a scan pinned to a non-Plex server, the
    per-vendor processor path runs the full scan instead of skipping it.
    The tests assert the multi-server path is invoked.
    """

    def test_no_plex_full_scan_routes_through_multi_server_scan(self, tmp_path):
        config = _make_config(tmp_path, plex_url="", plex_token="")
        with patch(f"{MODULE}._run_full_scan_multi_server") as mock_scan:
            mock_scan.return_value = {r.value: 0 for r in ProcessingResult}
            result = run_processing(config, selected_gpus=[])
        # Exactly one multi-server scan dispatched, with the *same* config
        # the caller passed in (no silent reshape). The "selected_gpus=[]"
        # is the bare empty list we provided — if a wrapper accidentally
        # mutated it into None we'd see it here.
        mock_scan.assert_called_once()
        call_args = mock_scan.call_args
        assert call_args.args[0] is config
        assert call_args.kwargs.get("selected_gpus") == []
        assert result is not None
        assert "outcome" in result
        # No skip path — the multi-server scan ran (possibly producing zero
        # output) instead of returning a skipped_reason.
        assert "skipped_reason" not in result

    def test_pinned_to_non_plex_full_scan_routes_through_multi_server_scan(self, tmp_path):
        config = _make_config(tmp_path, server_id_filter="emby-1")
        with (
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
            patch(f"{MODULE}._run_full_scan_multi_server") as mock_scan,
        ):
            mock_sm.return_value.get.return_value = [
                {"id": "emby-1", "type": "emby", "name": "My Emby"},
            ]
            mock_scan.return_value = {r.value: 0 for r in ProcessingResult}
            result = run_processing(config, selected_gpus=[])
        mock_scan.assert_called_once()
        # The pin must be passed through so the scan only walks that server.
        assert mock_scan.call_args.kwargs.get("server_id_filter") == "emby-1"
        assert result is not None
        assert "outcome" in result

    def test_no_plex_with_webhook_paths_dispatches_via_worker_pool(self, tmp_path):
        """No-Plex install routes webhook_paths through the worker pool.

        Confirms the unified webhook phase builds ProcessableItems and
        dispatches them to the shared dispatcher for any path an enabled
        non-Plex server claims (Emby in this case).
        """
        config = _make_config(
            tmp_path,
            plex_url="",
            plex_token="",
            webhook_paths=["/data/movies/Foo.mkv"],
        )
        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=1)
            mock_sm.return_value.get.return_value = [
                {
                    "id": "emby-1",
                    "type": "emby",
                    "enabled": True,
                    "libraries": [
                        {
                            "id": "1",
                            "name": "Movies",
                            "remote_paths": ["/data/movies"],
                            "enabled": True,
                        }
                    ],
                },
            ]
            result = run_processing(config, selected_gpus=[])

        # The dispatcher ran exactly once for the single webhook path.
        MockPool.return_value.dispatch_items.assert_called_once()
        items_arg = MockPool.return_value.dispatch_items.call_args.args[0]
        assert len(items_arg) == 1
        assert items_arg[0].canonical_path == "/data/movies/Foo.mkv"
        assert result is not None
        assert "outcome" in result

    def test_webhook_dispatches_to_all_owning_servers(self, tmp_path):
        """Every webhook path runs through a single dispatch; ``process_canonical_path`` then fans out to every
        owning server (Plex, Emby, Jellyfin).
        """
        config = _make_config(
            tmp_path,
            webhook_paths=["/data/a.mkv", "/data/b.mkv", "/data/c.mkv"],
        )

        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=3)
            # Both servers own /data/* — unified dispatch builds one
            # ProcessableItem per webhook path and lets process_canonical_path
            # publish to whichever servers own each path.
            mock_sm.return_value.get.return_value = [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "enabled": True,
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data"], "enabled": True}],
                },
                {
                    "id": "emby-1",
                    "type": "emby",
                    "enabled": True,
                    "libraries": [{"id": "11", "name": "Movies", "remote_paths": ["/data"], "enabled": True}],
                },
            ]
            run_processing(config, selected_gpus=[])

        # Exactly one dispatch_items call carrying all three webhook paths.
        all_calls = MockPool.return_value.dispatch_items.call_args_list
        webhook_calls = [
            c
            for c in all_calls
            if c.args[0]
            and any(getattr(it, "canonical_path", None) and it.canonical_path.startswith("/data/") for it in c.args[0])
        ]
        assert len(webhook_calls) == 1, f"Expected exactly one unified webhook dispatch; got {len(webhook_calls)}"
        items, _config, registry = webhook_calls[0].args
        assert sorted(i.canonical_path for i in items) == ["/data/a.mkv", "/data/b.mkv", "/data/c.mkv"]
        # Both owners are in the registry the workers publish from, and no item is pinned to one of them.
        assert sorted(cfg.id for cfg in registry.configs()) == ["emby-1", "plex-a"]
        assert [i.server_id for i in items] == ["", "", ""]

    def test_owning_servers_breadcrumb_logged_before_dispatch(self, tmp_path):
        """Before dispatch runs, an info-level breadcrumb names the
        owning server(s) for the webhook paths so an operator reading the
        log top-down sees the routing decision before per-server work
        starts. Single-Plex install: the message names Plex.
        """
        from loguru import logger

        config = _make_config(tmp_path, webhook_paths=["/data_disk/Movies/x.mkv"])

        captured: list[str] = []
        sink_id = logger.add(lambda msg: captured.append(str(msg)), level="INFO")
        try:
            with (
                fake_dispatch() as MockPool,
                patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
            ):
                logged_at_dispatch: list[str] = []

                def dispatch(*_args, **_kwargs):
                    logged_at_dispatch.extend(captured)
                    return _pool_result(completed=1)

                MockPool.return_value.dispatch_items.side_effect = dispatch
                mock_sm.return_value.get.return_value = [
                    {
                        "id": "plex-a",
                        "type": "plex",
                        "name": "Plex",
                        "enabled": True,
                        "url": "http://x",
                        "auth": {"method": "token", "token": "t"},
                        "libraries": [
                            {
                                "id": "1",
                                "name": "Movies",
                                "remote_paths": ["/data_disk/Movies"],
                                "enabled": True,
                            }
                        ],
                        "path_mappings": [],
                    }
                ]
                run_processing(config, selected_gpus=[])
        finally:
            logger.remove(sink_id)

        assert any("owning server" in line.lower() and "plex" in line.lower() for line in logged_at_dispatch), captured

    def test_vendor_hints_propagate_to_processable_items(self, tmp_path):
        """Vendor-webhook hints (Plex/Emby/Jellyfin native plugin
        payloads with a known item id) flow through into
        ``ProcessableItem.item_id_by_server`` so the relevant adapter
        skips a slow reverse-lookup. The unified dispatch path treats
        hints as a per-server pre-population, not a Plex-only
        short-circuit.
        """
        config = _make_config(
            tmp_path,
            webhook_paths=["/data/movies/Foo.mkv"],
        )
        config.webhook_item_id_hints = {"/data/movies/Foo.mkv": {"plex-1": "k1"}}

        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=1)
            mock_sm.return_value.get.return_value = [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "enabled": True,
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                },
            ]
            run_processing(config, selected_gpus=[])

        MockPool.return_value.dispatch_items.assert_called_once()
        items = MockPool.return_value.dispatch_items.call_args.args[0]
        assert len(items) == 1
        assert items[0].canonical_path == "/data/movies/Foo.mkv"
        assert items[0].item_id_by_server == {"plex-1": "k1"}

    def test_webhook_aggregates_owners_across_heterogeneous_mounts(self, tmp_path):
        """Each server maps the webhook's ``/data`` to its own mount (Plex sees ``/plex-mount/X.mkv``, Emby
        ``/emby-mount/X.mkv``). ``_resolve_webhook_path_to_canonical`` has to collect owners across all candidates:
        stopping at the first match would leave Emby without the preview although it has the file.
        """
        config = _make_config(tmp_path, webhook_paths=["/data/Movies/X.mkv"])

        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=1)
            mock_sm.return_value.get.return_value = [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "enabled": True,
                    "libraries": [
                        {"id": "1", "name": "Movies", "remote_paths": ["/plex-mount/Movies"], "enabled": True}
                    ],
                    "path_mappings": [
                        {
                            "plex_prefix": "/plex-mount",
                            "local_prefix": "/plex-mount",
                            "webhook_prefixes": ["/data"],
                        }
                    ],
                },
                {
                    "id": "emby-1",
                    "type": "emby",
                    "enabled": True,
                    "libraries": [
                        {"id": "11", "name": "Movies", "remote_paths": ["/emby-mount/Movies"], "enabled": True}
                    ],
                    "path_mappings": [
                        {
                            "remote_prefix": "/emby-mount",
                            "local_prefix": "/emby-mount",
                            "webhook_prefixes": ["/data"],
                        }
                    ],
                },
            ]
            run_processing(config, selected_gpus=[])

        # One item is dispatched; process_canonical_path finds both owners for it and publishes to both.
        MockPool.return_value.dispatch_items.assert_called_once()
        items = MockPool.return_value.dispatch_items.call_args.args[0]
        assert len(items) == 1
        # The canonical_path picked must be one of the matching
        # candidates — either /plex-mount/Movies/X.mkv or
        # /emby-mount/Movies/X.mkv. Disk-existence picker prefers the
        # one that exists; in this test neither exists, so falls back
        # to the first matching candidate (insertion order).
        canonical = items[0].canonical_path
        assert canonical in ("/plex-mount/Movies/X.mkv", "/emby-mount/Movies/X.mkv"), (
            f"canonical_path must be one of the heterogeneous mount candidates; got {canonical!r}"
        )

    def test_webhook_path_with_webhook_prefix_translates_before_fast_skip(self, tmp_path):
        """The ownership gate applies ``webhook_prefixes`` before ``find_owning_servers``. Without that, an
        install whose Sonarr sees another mount than its servers would drop every webhook as unowned.
        """
        config = _make_config(tmp_path, webhook_paths=["/data/TV Shows/Show/S01E01.mkv"])

        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=1)
            # Plex library at /data_disk/TV Shows; webhook_prefixes
            # tells the resolver "/data" maps to "/data_disk" for
            # webhook payload translation. Webhook payload arrives with
            # /data/... — must translate to /data_disk/... before the
            # ownership check.
            mock_sm.return_value.get.return_value = [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "enabled": True,
                    "libraries": [
                        {
                            "id": "1",
                            "name": "TV",
                            "remote_paths": ["/data_disk/TV Shows"],
                            "enabled": True,
                        }
                    ],
                    "path_mappings": [
                        {
                            "plex_prefix": "/data_disk",
                            "local_prefix": "/data_disk",
                            "webhook_prefixes": ["/data"],
                        }
                    ],
                },
            ]
            run_processing(config, selected_gpus=[])

        # Without the webhook-prefix translation nothing is dispatched.
        MockPool.return_value.dispatch_items.assert_called_once()
        items = MockPool.return_value.dispatch_items.call_args.args[0]
        assert len(items) == 1, f"Expected one dispatched item; got {len(items)}"
        # And the canonical_path on the ProcessableItem is the
        # SERVER-VIEW form, not the raw webhook-view form. This is
        # critical because process_canonical_path._resolve_owners
        # checks ownership against this exact string and does NOT
        # translate webhook prefixes itself; storing the raw
        # ``/data/...`` would let the orchestrator gate pass while
        # the downstream worker bails NO_OWNERS.
        assert items[0].canonical_path == "/data_disk/TV Shows/Show/S01E01.mkv", (
            f"canonical_path must be translated to the server-view form so "
            f"process_canonical_path's ownership check finds the owner; got {items[0].canonical_path!r}"
        )

    def test_path_mapping_mismatch_hint_surfaces_in_resolution_payload(self, tmp_path):
        """When a webhook path is unowned but a configured library's
        location is a path-boundary substring of it (the classic
        webhook-with-extra-mount-prefix mismatch — Sonarr sends
        ``/mnt/data/Movies/X.mkv``, server stores ``/data/Movies``,
        no mapping configured), the orchestrator must surface a
        path_hints row the file_result UI can show, so the user learns
        which path mapping is missing.
        """
        config = _make_config(tmp_path, webhook_paths=["/mnt/data/Movies/X.mkv"])

        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=0)
            # Server's library at /data/Movies appears as a path-
            # boundary substring of the webhook's /mnt/data/Movies/X.mkv;
            # extra prefix is /mnt — that's the gap a path mapping
            # would close.
            mock_sm.return_value.get.return_value = [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "enabled": True,
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/Movies"], "enabled": True}],
                    "path_mappings": [],
                },
            ]
            result = run_processing(config, selected_gpus=[])

        resolution = result.get("webhook_resolution") or {}
        assert "/mnt/data/Movies/X.mkv" in (resolution.get("unresolved_paths") or [])
        hints = resolution.get("path_hints") or []
        assert hints, "expected a path-mapping mismatch hint, got none"
        assert hints[0].startswith(
            "Possible prefix mismatch: webhook sends '/mnt/data' but a configured library uses '/data'"
        ), hints

    def test_unmatched_webhook_root_hint_points_at_webhook_field(self, tmp_path):
        """When the webhook path shares NO substring with any library
        location (Sonarr/Radarr on a wholly different mount — issue #254:
        Sonarr sends ``/tv/...`` while Plex reports ``/mnt/Media/TV``), the
        substring-pivot finds nothing, so the builder must still emit an
        actionable fallback that names the received root and points at the
        'Path on Apps' field — not a bare "Not found".
        """
        config = _make_config(tmp_path, webhook_paths=["/tv/Show/S01E01.mkv"])

        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=0)
            mock_sm.return_value.get.return_value = [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "name": "Plex",
                    "enabled": True,
                    "libraries": [{"id": "2", "name": "TV", "remote_paths": ["/mnt/Media/TV"], "enabled": True}],
                    "path_mappings": [{"plex_prefix": "/mnt/Media", "local_prefix": "/media", "webhook_prefixes": []}],
                },
            ]
            result = run_processing(config, selected_gpus=[])

        resolution = result.get("webhook_resolution") or {}
        assert "/tv/Show/S01E01.mkv" in (resolution.get("unresolved_paths") or [])
        hints = resolution.get("path_hints") or []
        assert hints, "expected a fallback hint for the unmatched webhook root, got none"
        joined = " ".join(hints)
        # Names the received root so the user knows exactly what to enter.
        assert "/tv" in joined, f"hint missing received root '/tv'; got {hints!r}"
        # Points at the specific field that fixes it, by server name.
        assert "Path on Apps" in joined, f"hint missing field name; got {hints!r}"
        assert "Plex" in joined, f"hint should name the owning server; got {hints!r}"
        # Single-server matrix cell: with one configured server the named
        # owner is unambiguous. Which server is named when several own
        # distinct locations (example_loc = shortest, longest-first sort)
        # is a separate cell not exercised here.

    def test_webhook_pinned_to_plex_does_not_fan_out(self, tmp_path):
        """A Plex-pinned webhook publishes to Plex only.
        Pinning means "publish to this server only", and the dispatcher
        carries ``server_id_filter`` through to ``process_canonical_path``
        so Emby/Jellyfin owners are intentionally excluded.
        """
        config = _make_config(tmp_path, webhook_paths=["/data/x.mkv"])
        config.server_id_filter = "plex-a"

        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=1)
            mock_sm.return_value.get.return_value = [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "enabled": True,
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data"], "enabled": True}],
                },
                {
                    "id": "emby-1",
                    "type": "emby",
                    "enabled": True,
                    "libraries": [{"id": "11", "name": "Movies", "remote_paths": ["/data"], "enabled": True}],
                },
            ]
            run_processing(config, selected_gpus=[])

        MockPool.return_value.dispatch_items.assert_called_once()
        items = MockPool.return_value.dispatch_items.call_args.args[0]
        assert len(items) == 1
        # The item carries no vendor hint; the pin travels beside it as server_id_filter.
        assert MockPool.dispatch_kwargs["server_id_filter"] == "plex-a"

    def test_failed_dispatch_returns_raw_webhook_path_not_canonical(self, tmp_path):
        """When a webhook arrives in source view
        (``/data/Movies/X.mkv``), gets translated to a server-view
        canonical (``/data_disk/Movies/X.mkv``), and dispatch reports
        a FAILED outcome, the failed_paths list must store the
        RAW webhook input (``/data/...``), not the translated
        canonical. Retry jobs key webhook_item_id_hints by the raw
        input; a mixed-namespace list silently drops hints on retry.
        The file was found, so it isn't in unresolved_paths ("not found on any server").
        """
        config = _make_config(tmp_path, webhook_paths=["/data/Movies/X.mkv"])

        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            # Simulate dispatch returning FAILED for the item, named by its
            # (server-view) canonical path as the pool reports it.
            MockPool.return_value.dispatch_items.side_effect = lambda items, *a, **kw: {
                **_pool_result(completed=0, failed=1),
                "failed_paths": [item.canonical_path for item in items],
            }
            mock_sm.return_value.get.return_value = [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "enabled": True,
                    "libraries": [
                        {"id": "1", "name": "Movies", "remote_paths": ["/data_disk/Movies"], "enabled": True}
                    ],
                    "path_mappings": [
                        {
                            "plex_prefix": "/data_disk",
                            "local_prefix": "/data_disk",
                            "webhook_prefixes": ["/data"],
                        }
                    ],
                },
            ]
            result = run_processing(config, selected_gpus=[])

        # The orchestrator translated the webhook path to
        # ``/data_disk/Movies/X.mkv`` for the ProcessableItem, but the
        # FAILED outcome must be reported against the RAW input
        # ``/data/Movies/X.mkv`` so retry hint keying still works.
        resolution = result.get("webhook_resolution") or {}
        failed = resolution.get("failed_paths") or []
        assert failed == ["/data/Movies/X.mkv"], (
            f"FAILED dispatch must surface the raw webhook input in failed_paths "
            f"so retry hint keying matches; got {failed!r}. "
            "A mixed-namespace list silently breaks the retry flow."
        )
        assert resolution.get("unresolved_paths") == []

    def test_vendor_hint_dispatches_even_when_library_cache_stale(self, tmp_path):
        """When a webhook arrives with a vendor item-id hint
        (Plex/Emby/Jellyfin native plugin) but the library cache hasn't
        caught up to the new library yet, the orchestrator must
        DISPATCH (not fast-skip). The dispatcher's downstream
        ``_resolve_publishers`` honours the hint via the hinted
        server's adapter, so the publish still works.

        Skipping it would leave the first file of a freshly added
        library without a preview until the library list is refreshed
        and the webhook is sent again.
        """
        config = _make_config(
            tmp_path,
            webhook_paths=["/data/freshly_added_library/X.mkv"],
        )
        # Vendor hint says "this is item k1 on plex-1" — even though
        # plex-1 has no libraries cached yet that cover this path.
        config.webhook_item_id_hints = {"/data/freshly_added_library/X.mkv": {"plex-1": "k1"}}

        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=1)
            # Plex configured but its libraries don't cover the
            # webhook path — staleness simulated by an unrelated
            # library entry.
            mock_sm.return_value.get.return_value = [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "enabled": True,
                    "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/data/movies"], "enabled": True}],
                    "path_mappings": [],
                },
            ]
            run_processing(config, selected_gpus=[])

        # The path was DISPATCHED despite no library coverage. The
        # ProcessableItem carries the hint so the dispatcher can
        # publish via plex-1's adapter directly.
        MockPool.return_value.dispatch_items.assert_called_once()
        items = MockPool.return_value.dispatch_items.call_args.args[0]
        assert len(items) == 1, (
            f"Expected one dispatched item; got {len(items)}. A vendor hint "
            "for a path with no library coverage must STILL dispatch — the dispatcher's "
            "_resolve_publishers honours the hint."
        )
        assert items[0].canonical_path == "/data/freshly_added_library/X.mkv"
        assert items[0].item_id_by_server == {"plex-1": "k1"}, (
            f"Vendor hint must propagate to ProcessableItem.item_id_by_server; got {items[0]!r}"
        )


class TestLibraryScanFlow:
    """Tests for the normal library enumeration + dispatch path."""

    def test_skips_empty_library(self, tmp_path):
        """When the enumerator yields nothing, no dispatch occurs."""
        config = _make_config(tmp_path)

        with (
            patch(
                f"{MODULE}._enumerate_plex_full_scan_items",
                return_value=iter([]),
            ),
            fake_dispatch() as MockPool,
        ):
            result = run_processing(config, selected_gpus=[])

        assert result == {"outcome": {r.value: 0 for r in ProcessingResult}}
        MockPool.return_value.dispatch_items.assert_not_called()

    def test_sort_by_random_shuffles_combined_items(self, tmp_path):
        """sort_by='random' reorders the combined cross-library list before dispatch."""
        config = _make_config(tmp_path, sort_by="random")
        items_a = _processables([(f"k{i}", f"Movie {i}", "movie") for i in range(5)])
        items_b = _processables([(f"kt{i}", f"Show {i}", "episode") for i in range(5)])
        original_order = items_a + items_b

        # Deterministic stand-in for random.Random(): shuffle reverses the list
        class _RevShuffler:
            def shuffle(self, lst):
                lst.reverse()

        with (
            patch(
                f"{MODULE}._enumerate_plex_full_scan_items",
                return_value=iter(items_a + items_b),
            ),
            patch(f"{MODULE}.random.Random", return_value=_RevShuffler()),
            fake_dispatch() as MockPool,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=10)
            run_processing(config, selected_gpus=[])

        dispatched = MockPool.return_value.dispatch_items.call_args[0][0]
        assert dispatched == list(reversed(original_order))

    def test_sort_by_non_random_preserves_order(self, tmp_path):
        """Without sort_by='random', item order is preserved as yielded."""
        config = _make_config(tmp_path, sort_by="newest")
        items = _processables([("k1", "Movie A", "movie"), ("k2", "Movie B", "movie"), ("k3", "Movie C", "movie")])

        with (
            patch(
                f"{MODULE}._enumerate_plex_full_scan_items",
                return_value=iter(items),
            ),
            fake_dispatch() as MockPool,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=3)
            run_processing(config, selected_gpus=[])

        MockPool.return_value.dispatch_items.assert_called_once()
        dispatched = MockPool.return_value.dispatch_items.call_args[0][0]
        assert dispatched == items

    def test_progress_callback_invoked(self, tmp_path):
        """progress_callback reports pre-dispatch stages + the dispatch tick."""
        config = _make_config(tmp_path)
        items = _processables([("k1", "M1", "movie"), ("k2", "M2", "movie")])
        progress = MagicMock()

        with (
            patch(
                f"{MODULE}._enumerate_plex_full_scan_items",
                return_value=iter(items),
            ),
            _real_dispatch_with_mock_dispatcher(_pool_result(completed=2)),
        ):
            run_processing(config, selected_gpus=[], progress_callback=progress)

        assert progress.call_args_list, "progress_callback must be invoked at least once during a scan"
        # Dispatch tick carries the total item count.
        dispatch_calls = [
            call
            for call in progress.call_args_list
            if call.args and call.args[1] == 2 and "Dispatching 2 item" in call.args[2]
        ]
        assert dispatch_calls, "expected a 'Dispatching 2 item(s)' progress call with total=2"


# ---------------------------------------------------------------------------
# Webhook flow
# ---------------------------------------------------------------------------


class TestWebhookFlow:
    """Tests for the unified webhook-dispatch path."""

    def _webhook_settings(self, *, server_type="plex", server_id=None, lib_root="/data"):
        """Build a settings_manager.get('media_servers') stub that owns
        paths under ``lib_root`` so the unified phase has someone to
        dispatch to.
        """
        return [
            {
                "id": server_id or f"{server_type}-1",
                "type": server_type,
                "enabled": True,
                "libraries": [{"id": "1", "name": "Movies", "remote_paths": [lib_root], "enabled": True}],
            }
        ]

    def test_webhook_with_owned_paths_dispatches(self, tmp_path):
        """Webhook paths owned by an enabled server are dispatched."""
        config = _make_config(tmp_path, webhook_paths=["/data/movie.mkv"])

        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=1)
            mock_sm.return_value.get.return_value = self._webhook_settings()
            result = run_processing(config, selected_gpus=[])

        assert result is not None
        assert "webhook_resolution" in result
        assert result["webhook_resolution"]["resolved_count"] == 1
        assert result["webhook_resolution"]["unresolved_paths"] == []
        assert result["outcome"]["generated"] == 1

    def test_webhook_no_owners_skips_dispatch(self, tmp_path):
        """When no enabled server owns the webhook path, no dispatch
        occurs and the path lands in unresolved_paths.
        """
        config = _make_config(tmp_path, webhook_paths=["/data/no_match.mkv"])

        with (
            fake_dispatch() as MockPool,
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            mock_sm.return_value.get.return_value = self._webhook_settings(lib_root="/somewhere/else")
            result = run_processing(config, selected_gpus=[])

        MockPool.return_value.dispatch_items.assert_not_called()
        assert result is not None
        assert result["webhook_resolution"]["resolved_count"] == 0
        assert result["webhook_resolution"]["unresolved_paths"] == ["/data/no_match.mkv"]

    def test_webhook_progress_callback(self, tmp_path):
        """Progress callback reports the unified resolution + dispatch tick."""
        config = _make_config(tmp_path, webhook_paths=["/data/movie.mkv"])
        progress = MagicMock()

        with (
            _real_dispatch_with_mock_dispatcher(_pool_result(completed=1)),
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        ):
            mock_sm.return_value.get.return_value = self._webhook_settings()
            run_processing(config, selected_gpus=[], progress_callback=progress)

        messages = [call.args[2] for call in progress.call_args_list if call.args]
        assert any("Resolving 1 webhook path" in m for m in messages), messages
        dispatch_calls = [
            call
            for call in progress.call_args_list
            if call.args and call.args[1] == 1 and "Dispatching 1 item" in call.args[2]
        ]
        assert dispatch_calls, "expected a 'Dispatching 1 item(s)' dispatch tick"


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


class TestCancellation:
    """Tests for cancel_check during enumeration and before dispatch."""

    def test_cancel_during_enumeration_stops_the_listing(self, tmp_path):
        """A cancel while the libraries are being listed stops pulling items."""
        config = _make_config(tmp_path)
        pulled: list = []

        def listing():
            for item in _processables([(f"k{i}", f"M{i}", "movie") for i in range(5)]):
                pulled.append(item)
                yield item

        with (
            patch(f"{MODULE}._enumerate_plex_full_scan_items", return_value=listing()),
            fake_dispatch() as MockPool,
        ):
            result = run_processing(config, selected_gpus=[], cancel_check=lambda: len(pulled) >= 2)

        assert len(pulled) == 2
        assert result == {"outcome": {r.value: 0 for r in ProcessingResult}}
        MockPool.return_value.dispatch_items.assert_not_called()

    def test_cancel_before_dispatch(self, tmp_path):
        """A cancel that arrives once every item is listed still dispatches nothing."""
        config = _make_config(tmp_path)
        listed: list[bool] = []

        def listing():
            yield from _processables([("k1", "M1", "movie"), ("k2", "M2", "movie")])
            listed.append(True)

        with (
            patch(f"{MODULE}._enumerate_plex_full_scan_items", return_value=listing()),
            fake_dispatch() as MockPool,
        ):
            result = run_processing(config, selected_gpus=[], cancel_check=lambda: bool(listed))

        assert listed
        assert result == {"outcome": {r.value: 0 for r in ProcessingResult}}
        MockPool.return_value.dispatch_items.assert_not_called()


# ---------------------------------------------------------------------------
# Summary and path mapping warning
# ---------------------------------------------------------------------------


class TestSummaryAndWarnings:
    """Tests for the outcome summary and path-mapping warning."""

    def test_summary_includes_all_outcome_types(self, tmp_path):
        """All non-zero outcome types appear in the returned data."""
        config = _make_config(tmp_path)
        items = [("k1", "M1", "movie")]

        outcome = {r.value: 0 for r in ProcessingResult}
        outcome["generated"] = 2
        outcome["skipped_bif_exists"] = 1
        outcome["failed"] = 1

        with (
            patch(
                f"{MODULE}._enumerate_plex_full_scan_items",
                return_value=iter(_processables(items)),
            ),
            fake_dispatch() as MockPool,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=3, failed=1, outcome=outcome)
            result = run_processing(config, selected_gpus=[])

        assert result["outcome"]["generated"] == 2
        assert result["outcome"]["skipped_bif_exists"] == 1
        assert result["outcome"]["failed"] == 1

    def test_the_failed_files_list_is_logged_for_the_app_log_only(self, tmp_path):
        """The job log gets its failed-files list from the job runner at the end of every job; this one, in the
        same job log, listed each failed file a second time."""
        from loguru import logger as loguru_logger

        from media_preview_generator.jobs.worker import JOB_LOG_SKIP
        from media_preview_generator.processing import generator

        failure = {"file": "/data/movies/a.mkv", "exit_code": 234, "reason": "no decoder", "worker_type": "GPU"}
        outcome = {r.value: 0 for r in ProcessingResult}
        outcome["failed"] = 1
        records: list[dict] = []
        sink_id = loguru_logger.add(lambda message: records.append(message.record), level="DEBUG")
        try:
            with (
                patch(
                    f"{MODULE}._enumerate_plex_full_scan_items",
                    return_value=iter(_processables([("k1", "M1", "movie")])),
                ),
                fake_dispatch() as MockPool,
                patch(f"{MODULE}.log_failure_summary", generator.log_failure_summary),
                patch.object(generator, "get_failures", return_value=[failure]),
            ):
                MockPool.return_value.dispatch_items.return_value = _pool_result(failed=1, outcome=outcome)
                run_processing(config=_make_config(tmp_path), selected_gpus=[])
        finally:
            loguru_logger.remove(sink_id)

        listed = [r for r in records if r["message"].startswith("Job finished with") or "a.mkv" in r["message"]]
        # One WARNING with the count; each file's own ERROR line already said its reason, so the list is DEBUG.
        assert [r["level"].name for r in listed] == ["WARNING", "DEBUG"], [r["message"] for r in records]
        assert all(r["extra"].get(JOB_LOG_SKIP) is True for r in listed)
        complete = [r for r in records if r["message"].startswith("Processing complete")]
        assert len(complete) == 1 and not complete[0]["extra"].get(JOB_LOG_SKIP)

    def test_path_mapping_warning_on_all_not_found(self, tmp_path):
        """Warning is logged when every item is skipped_file_not_found."""
        config = _make_config(tmp_path)
        items = [("k1", "M1", "movie")]

        outcome = {r.value: 0 for r in ProcessingResult}
        outcome["skipped_file_not_found"] = 3

        captured = []

        with (
            patch(
                f"{MODULE}._enumerate_plex_full_scan_items",
                return_value=iter(_processables(items)),
            ),
            fake_dispatch() as MockPool,
            patch(f"{MODULE}.logger") as mock_logger,
        ):
            mock_logger.warning = lambda msg, *a, **kw: captured.append(msg)
            mock_logger.info = MagicMock()
            MockPool.return_value.dispatch_items.return_value = {
                "completed": 0,
                "failed": 3,
                "cancelled": False,
                "outcome": outcome,
            }
            run_processing(config, selected_gpus=[])

        assert any("path mapping" in msg.lower() for msg in captured)

    def test_an_all_already_done_run_still_logs_its_summary_count_at_info(self, tmp_path):
        """Each already-done file's own lines are DEBUG now; the job's one summary line keeps the count at INFO."""
        from loguru import logger as _loguru_logger

        config = _make_config(tmp_path)
        items = [("k1", "E1", "episode"), ("k2", "E2", "episode"), ("k3", "E3", "episode")]
        outcome = {r.value: 0 for r in ProcessingResult}
        outcome["skipped_bif_exists"] = 3
        records: list[tuple[str, str]] = []
        with (
            patch(f"{MODULE}._enumerate_plex_full_scan_items", return_value=iter(_processables(items))),
            fake_dispatch() as MockPool,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=3, outcome=outcome)
            sink = _loguru_logger.add(
                lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG"
            )
            try:
                run_processing(config, selected_gpus=[])
            finally:
                _loguru_logger.remove(sink)

        assert ("INFO", "Processing complete: 3 already existed") in records, records

    def test_cancellation_noted_in_summary(self, tmp_path):
        """A cancelled run's summary line says it was stopped, so it isn't read as a finished one."""
        config = _make_config(tmp_path)
        items = [("k1", "M1", "movie")]

        with (
            patch(
                f"{MODULE}._enumerate_plex_full_scan_items",
                return_value=iter(_processables(items)),
            ),
            fake_dispatch() as MockPool,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=0, cancelled=True)
            with loguru_lines() as logs:
                result = run_processing(config, selected_gpus=[])

        assert result is not None
        assert "outcome" in result
        assert any("stopped by cancellation" in line.lower() for line in logs), (
            f"Cancellation was reported by the pool but the summary log line did not "
            f"include 'stopped by cancellation'. Captured logs: {logs!r}"
        )
        assert not any("processing complete:" in line.lower() for line in logs), (
            f"When cancellation is reported, the 'Processing complete:' summary must NOT fire — found it in: {logs!r}"
        )


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    """Tests for exception paths in run_processing.

    No Plex connection is opened at job start: a Plex outage surfaces while the libraries are listed, and it must not
    abort jobs whose paths only Emby or Jellyfin own.
    """

    def test_full_scan_enumeration_error_is_logged_and_returns_a_result(self, tmp_path):
        config = _make_config(tmp_path)
        records: list[tuple[str, str]] = []
        sink_id = logger.add(lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG")
        try:
            with patch(f"{MODULE}._enumerate_plex_full_scan_items", side_effect=ConnectionError("refused")):
                result = run_processing(config, selected_gpus=[])
        finally:
            logger.remove(sink_id)

        assert sum(result["outcome"].values()) == 0
        assert [message for level, message in records if level == "ERROR" and "Plex" in message], records


# ---------------------------------------------------------------------------
# Cleanup: worker pool shutdown and temp folder removal
# ---------------------------------------------------------------------------


class TestCleanup:
    """Tests for the finally block: pool shutdown, callback, temp cleanup."""

    def test_temp_folder_cleaned_up(self, tmp_path):
        """working_tmp_folder is removed in the finally block."""
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        (work_dir / "temp_file.jpg").touch()
        config = _make_config(tmp_path, working_tmp_folder=str(work_dir))

        with patch(f"{MODULE}._enumerate_plex_full_scan_items", return_value=iter([])):
            run_processing(config, selected_gpus=[])

        assert not work_dir.exists()

    def test_cleanup_on_error(self, tmp_path):
        """Temp folder is cleaned even when enumeration fails."""
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        config = _make_config(tmp_path, working_tmp_folder=str(work_dir))

        with patch(f"{MODULE}._enumerate_plex_full_scan_items", side_effect=ConnectionError("fail")):
            run_processing(config, selected_gpus=[])

        assert not work_dir.exists()


# ---------------------------------------------------------------------------
# Job dispatcher branch (job_id path)
# ---------------------------------------------------------------------------


class TestJobDispatcherPath:
    """Tests for the job_id/dispatcher-based dispatch path."""

    def test_dispatcher_existing_pool(self, tmp_path):
        """An existing dispatcher's worker pool is reused: a second pool would double the worker count."""
        config = _make_config(tmp_path)
        items = _processables([("k1", "M1", "movie")])
        on_start = MagicMock()
        tracker = MagicMock()
        tracker.get_result.return_value = _pool_result(completed=1)
        dispatcher = MagicMock()
        dispatcher.submit_items.return_value = tracker

        with (
            patch(f"{MODULE}._enumerate_plex_full_scan_items", return_value=iter(items)),
            patch("media_preview_generator.jobs.dispatcher.get_dispatcher", return_value=dispatcher),
            patch(f"{MODULE}.WorkerPool") as MockPool,
        ):
            run_processing(config, selected_gpus=[], job_id="job-1", on_dispatch_start=on_start)

        on_start.assert_called_once()
        MockPool.assert_not_called()
        dispatcher.submit_items.assert_called_once()
        submitted = dispatcher.submit_items.call_args.kwargs
        assert submitted["job_id"] == "job-1"
        assert submitted["priority"] == PRIORITY_NORMAL
        assert submitted["items"] == items

    def test_multi_server_dispatch_fires_on_dispatch_start_when_items_flow(self, tmp_path):
        """``_dispatch_processable_items``, the path every full scan takes, must call ``on_dispatch_start``: without it a
        scan processed thousands of items while its job still showed ``pending``. It is driven directly with one
        item, since going through ``run_processing`` would mean mocking three listing layers.
        """

        fake_server_cfg = MagicMock()
        fake_server_cfg.id = "plex-1"
        fake_server_cfg.type = ServerType.PLEX
        fake_server_cfg.name = "Plex Main"

        fake_item = ProcessableItem(
            canonical_path="/fake/Movies/Stub (2020).mkv",
            server_id="plex-1",
            item_id_by_server={"plex-1": "42"},
        )

        def fake_process(canonical_path, config, registry, **kwargs):
            # Terminal SKIPPED so the checking stage records it inline and the
            # dispatch completes (the hook we assert on fires at dispatch start
            # regardless; the run must return for the assertion to be reached).
            from media_preview_generator.processing.multi_server import MultiServerStatus

            return SimpleNamespace(
                canonical_path=canonical_path,
                status=MultiServerStatus.SKIPPED,
                publishers=[],
                message="",
            )

        hook_calls: list[None] = []

        def hook():
            hook_calls.append(None)

        # A realistic config (not a bare MagicMock): the unified dispatcher
        # reads gpu_threads/cpu_threads/scan_workers/regenerate_thumbnails and
        # a MagicMock's auto-attributes break int()/branching.
        fake_config = SimpleNamespace(
            gpu_threads=0,
            cpu_threads=1,
            scan_workers=0,
            regenerate_thumbnails=False,
            server_id_filter=None,
            working_tmp_folder=str(tmp_path),
        )

        with patch("media_preview_generator.processing.multi_server.process_canonical_path", side_effect=fake_process):
            _dispatch_processable_items(
                [(fake_server_cfg, fake_item)],
                config=fake_config,
                registry=MagicMock(),
                selected_gpus=[],
                on_dispatch_start=hook,
                label="full scan",
            )

        assert len(hook_calls) == 1, (
            f"on_dispatch_start must be called exactly once when items flow through the "
            f"multi-server dispatch path; got {len(hook_calls)} calls. "
            f"Regression of a live bug (a Plex 'Movies' full-scan showed "
            f"status=pending with 5071/9993 items processed)."
        )

    def test_lost_dispatcher_race_registers_the_dispatchers_pool(self, tmp_path):
        """Two jobs start at once: this one finds no dispatcher and builds a pool, but the other job creates the
        dispatcher first. This job must register the dispatcher's pool as its active pool, not its own unused one,
        or saves during the job resize a pool nothing runs on."""
        config = _make_config(tmp_path)
        tracker = MagicMock()
        tracker.get_result.return_value = _pool_result(completed=1)
        winners_pool = MagicMock(name="winners_pool")
        winner = MagicMock(worker_pool=winners_pool)
        winner.submit_items.return_value = tracker
        registered = []

        def get_dispatcher(worker_pool=None):
            # Nothing yet when this job looks; the other job's dispatcher exists by the time this one registers.
            return None if worker_pool is None else winner

        with (
            patch(
                f"{MODULE}._enumerate_plex_full_scan_items", return_value=iter(_processables([("k1", "M1", "movie")]))
            ),
            patch(f"{MODULE}.WorkerPool") as MockPool,
            patch("media_preview_generator.jobs.dispatcher.get_dispatcher", side_effect=get_dispatcher),
        ):
            run_processing(config, selected_gpus=[], job_id="job-b", worker_pool_callback=registered.append)

        assert MockPool.return_value is not winners_pool
        assert registered == [winners_pool]
        winner.submit_items.assert_called_once()

    def test_dispatcher_creates_new_pool(self, tmp_path):
        """With no dispatcher yet, a new WorkerPool is built and handed to the one that gets created."""
        config = _make_config(tmp_path)
        items = _processables([("k1", "M1", "movie")])
        tracker = MagicMock()
        tracker.get_result.return_value = _pool_result(completed=1)
        dispatcher = MagicMock()
        dispatcher.submit_items.return_value = tracker

        with (
            patch(f"{MODULE}._enumerate_plex_full_scan_items", return_value=iter(items)),
            patch(f"{MODULE}.WorkerPool") as MockPool,
            patch(
                "media_preview_generator.jobs.dispatcher.get_dispatcher", side_effect=[None, dispatcher]
            ) as get_dispatcher,
        ):
            run_processing(config, selected_gpus=[], job_id="job-2", priority=1)

        MockPool.assert_called_once()
        assert get_dispatcher.call_args_list[1].args == (MockPool.return_value,)
        submitted = dispatcher.submit_items.call_args.kwargs
        assert submitted["job_id"] == "job-2"
        assert submitted["priority"] == 1
        assert submitted["items"] == items


# ---------------------------------------------------------------------------
# Additional summary branches (excluded, invalid_hash, no_media_parts)
# ---------------------------------------------------------------------------


class TestSummaryBranches:
    """Cover uncovered summary-building branches for excluded, invalid_hash, no_parts."""

    def test_excluded_and_invalid_hash_in_outcome(self, tmp_path):
        """excluded and invalid_hash outcomes appear in result."""
        config = _make_config(tmp_path)
        items = [("k1", "M1", "movie")]

        outcome = {r.value: 0 for r in ProcessingResult}
        outcome["skipped_excluded"] = 4
        outcome["skipped_invalid_hash"] = 2
        outcome["no_media_parts"] = 1

        with (
            patch(
                f"{MODULE}._enumerate_plex_full_scan_items",
                return_value=iter(_processables(items)),
            ),
            fake_dispatch() as MockPool,
        ):
            MockPool.return_value.dispatch_items.return_value = _pool_result(completed=0, failed=0, outcome=outcome)
            result = run_processing(config, selected_gpus=[])

        assert result["outcome"]["skipped_excluded"] == 4
        assert result["outcome"]["skipped_invalid_hash"] == 2
        assert result["outcome"]["no_media_parts"] == 1


# ---------------------------------------------------------------------------
# Cleanup edge cases
# ---------------------------------------------------------------------------


class TestCleanupEdgeCases:
    """Cover error handling within the finally block."""

    def test_temp_cleanup_error_is_logged(self, tmp_path):
        """Error removing temp folder is caught AND surfaced in the log, so an operator can debug a stuck folder."""
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        config = _make_config(tmp_path, working_tmp_folder=str(work_dir))

        with (
            patch(f"{MODULE}._enumerate_plex_full_scan_items", return_value=iter([])),
            patch(f"{MODULE}.shutil.rmtree", side_effect=OSError("perm denied")),
        ):
            with loguru_lines() as logs:
                result = run_processing(config, selected_gpus=[])

        assert result is not None
        assert any(
            "perm denied" in line.lower() or "cleanup" in line.lower() or "rmtree" in line.lower() for line in logs
        ), f"temp cleanup error was swallowed silently. logs={logs!r}"


# ---------------------------------------------------------------------------
# Path mapping hints
# ---------------------------------------------------------------------------


def _hint_server(server_id, root, mappings=()):
    return ServerConfig(
        id=server_id,
        type=ServerType.PLEX,
        name=server_id,
        enabled=True,
        url="http://test",
        auth={},
        libraries=[Library(id="1", name="Movies", remote_paths=(root,), enabled=True)],
        path_mappings=list(mappings),
    )


_MNT_MAPPING = {"plex_prefix": "/data", "local_prefix": "/data", "webhook_prefixes": ["/mnt/data"]}


@pytest.mark.parametrize(
    ("servers", "path", "expected"),
    [
        (
            [_hint_server("a", "/data/Movies", [_MNT_MAPPING])],
            "/mnt/data/Movies/X.mkv",
            "Path mapping '/mnt/data' → '/data' is configured but file not found",
        ),
        (
            [_hint_server("a", "/data/Movies"), _hint_server("b", "/other", [_MNT_MAPPING])],
            "/mnt/data/Movies/X.mkv",
            "Path mapping '/mnt/data' → '/data' is configured on a different server",
        ),
        (
            [_hint_server("a", "/data/Movies")],
            "/mnt/data/Movies/X.mkv",
            "Possible prefix mismatch: webhook sends '/mnt/data' but a configured library uses '/data'",
        ),
        # /media/tv is not the folder /media/tv2, so there is no prefix to suggest.
        ([_hint_server("a", "/media/tv")], "/mnt/media/tv2/X.mkv", "Webhook sent '/mnt/media/tv2/X.mkv' but no"),
        ([_hint_server("a", "/data/Movies")], "/tv/Show/X.mkv", "Webhook sent '/tv/Show/X.mkv' but no"),
    ],
    ids=["covered-by-owner", "covered-on-another-server", "mismatch", "path-boundary", "fallback"],
)
def test_path_mapping_hint(servers, path, expected):
    hint = _build_path_mapping_mismatch_hints([path], servers)[path]

    assert hint.startswith(expected), hint
