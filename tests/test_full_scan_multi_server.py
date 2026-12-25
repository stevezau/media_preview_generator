"""Tests for ``_run_full_scan_multi_server`` and ``_dispatch_processable_items``.

* each server is listed with its vendor's :class:`VendorProcessor`,
* ``server_id_filter`` limits the scan to one server; without it every enabled server is listed,
* each file goes through ``process_canonical_path`` once,
* per-server outcomes are folded into the ProcessingResult counts.

Which server pin each call gets is pinned in ``test_dispatcher_kwargs_matrix.py``.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from requests.exceptions import ReadTimeout

from media_preview_generator.jobs import orchestrator
from media_preview_generator.jobs.orchestrator import _run_full_scan_multi_server
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import ServerType
from tests.helpers.generate_images import generate_images_result
from tests.helpers.multi_server import populate_frames, server_config
from tests.helpers.scan import (
    fake_processor,
    fake_registry,
    listed_server_ids,
    run_full_scan,
    scan_config,
    scan_server,
)


class TestMultiServerFullScan:
    def test_no_servers_configured_returns_zero_counts(self):
        """No servers → zero counts AND no dispatch attempts.

        Dispatch is patched and asserted absent: zero counts alone would also
        result from a broken call with an empty registry.
        """
        with (
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
            patch("media_preview_generator.processing.multi_server.process_canonical_path") as mock_pcp,
        ):
            mock_sm.return_value.get.return_value = []
            counts = _run_full_scan_multi_server(scan_config(), selected_gpus=[])
        assert all(v == 0 for v in counts.values())
        mock_pcp.assert_not_called()

    def test_pinned_to_server_only_walks_that_server(self):
        scan = run_full_scan(
            [scan_server("srv-a"), scan_server("srv-b", ServerType.EMBY)],
            {"srv-a": [ProcessableItem(canonical_path="/data/a.mkv", server_id="srv-a")]},
            server_id_filter="srv-a",
        )

        assert listed_server_ids(scan.processor) == ["srv-a"]
        scan.process.assert_called_once()
        assert scan.process.call_args.kwargs["canonical_path"] == "/data/a.mkv"

    def test_no_pin_walks_every_enabled_server(self):
        scan = run_full_scan(
            [scan_server("srv-a"), scan_server("srv-b", ServerType.EMBY), scan_server("srv-c", enabled=False)],
            {
                "srv-a": [ProcessableItem(canonical_path="/a/1.mkv", server_id="srv-a")],
                "srv-b": [ProcessableItem(canonical_path="/b/2.mkv", server_id="srv-b")],
                "srv-c": [ProcessableItem(canonical_path="/c/3.mkv", server_id="srv-c")],
            },
        )

        assert listed_server_ids(scan.processor) == ["srv-a", "srv-b"]
        assert sorted(c.kwargs["canonical_path"] for c in scan.process.call_args_list) == ["/a/1.mkv", "/b/2.mkv"]

    def test_empty_publisher_aggregate_statuses_are_counted(self):
        """Counter reconciliation regression.

        ``MultiServerResult`` can return ``publishers=[]`` for four aggregate
        statuses that still represent processed items:

        * ``SKIPPED_FILE_NOT_FOUND`` — source missing on disk (retryable)
        * ``NO_OWNERS`` — no configured library covers the path
        * ``NO_FRAMES`` — FFmpeg ran but produced 0 frames
        * ``FAILED`` — frame generation raised before any publisher ran

        The orchestrator used to fold only per-publisher statuses into
        ``counts``, so these four categories silently dropped out of the
        totals. A 128k-item scan produced "128007 processed / 128002 in
        outcome" divergence because 5 items fell through this gap.
        """
        from media_preview_generator.processing.publish_results import MultiServerStatus

        statuses = [
            MultiServerStatus.SKIPPED_FILE_NOT_FOUND,
            MultiServerStatus.NO_OWNERS,
            MultiServerStatus.NO_FRAMES,
            MultiServerStatus.FAILED,
        ]
        results = [
            SimpleNamespace(publishers=[], canonical_path=f"/miss-{i}.mkv", status=status, message=status.value)
            for i, status in enumerate(statuses)
        ]

        counts = run_full_scan(
            [scan_server("srv-a")],
            {"srv-a": [ProcessableItem(canonical_path=f"/miss-{i}.mkv", server_id="srv-a") for i in range(4)]},
            process=results,
        ).counts

        total = sum(counts.values())
        assert total == 4, (
            f"Every processed item must land in exactly one counter bucket — "
            f"got {total} in outcome for 4 processed items. counts={counts!r}"
        )
        # SKIPPED_FILE_NOT_FOUND keeps its own key so job_runner's retry
        # scheduling can tell these files apart.
        assert counts.get("skipped_file_not_found", 0) == 1, counts
        # NO_FRAMES and the frame-gen-crash FAILED both represent a failed
        # item; they must roll into `failed` so the end-of-run summary
        # matches the failures list.
        assert counts.get("failed", 0) == 2, counts
        # Per-item counting maps NO_OWNERS → no_media_parts (mirrors
        # Worker._process_item's shared mapping; ProcessingResult has no dedicated no_owners
        # bucket). Still counted in exactly one bucket — just the per-file key.
        assert counts.get("no_media_parts", 0) == 1, counts

    def test_zero_items_logs_warning_not_info(self, loguru_caplog):
        """A scan that finds nothing warns, naming the libraries it was given.

        A wrong library id, a scoped token or a server still indexing would otherwise look like a successful job
        that did nothing.
        """
        counts = run_full_scan([scan_server("srv-a")], {}, library_ids=["bogus-library-id"]).counts

        assert all(v == 0 for v in counts.values())
        warnings = [r.getMessage() for r in loguru_caplog.records if r.levelno >= 30]
        assert any("bogus-library-id" in message for message in warnings), warnings


class TestEnumerationStatusBanner:
    """Surface a "Querying {server} library…" status BEFORE each
    server's enumeration walk and a "Dispatching N item(s)…" status the
    moment enumeration finishes. Without these the progress bar sits at
    0/0 with no message for the 10–60s the Emby/Jellyfin library walk
    takes; users assume the job is stuck and cancel."""

    def test_querying_banner_comes_directly_before_each_servers_listing(self):
        events: list[str] = []

        def _listing(server_id):
            def _list():
                events.append(f"list {server_id}")
                return []

            return _list

        def _progress(_processed, _total, message):
            if message.startswith("Querying "):
                events.append(message)

        run_full_scan(
            [scan_server("srv-a"), scan_server("srv-b", ServerType.EMBY)],
            {"srv-a": _listing("srv-a"), "srv-b": _listing("srv-b")},
            progress_callback=_progress,
        )

        assert events == [
            "Querying Test jellyfin library…",
            "list srv-a",
            "Querying Test emby library…",
            "list srv-b",
        ]

    def test_querying_banner_is_also_logged_so_it_shows_in_per_job_log(self, loguru_caplog):
        """The job log panel shows logger calls, not progress-bar messages."""
        run_full_scan([scan_server("srv-a")], {}, progress_callback=lambda *a: None)

        assert "Querying Test jellyfin library" in loguru_caplog.text

    def test_dispatch_banner_emitted_with_total_after_enumeration(self):
        from media_preview_generator.jobs.orchestrator import _dispatch_processable_items

        cfg = scan_server("srv-a", ServerType.JELLYFIN)
        items = [
            (
                cfg,
                ProcessableItem(
                    canonical_path=f"/data/m{i}.mkv",
                    server_id="srv-a",
                    item_id_by_server={"srv-a": str(i)},
                ),
            )
            for i in range(4)
        ]

        progress_calls: list[tuple[int, int, str]] = []

        from media_preview_generator.processing.publish_results import MultiServerStatus

        with patch(
            "media_preview_generator.processing.multi_server.process_canonical_path",
            return_value=SimpleNamespace(
                status=MultiServerStatus.SKIPPED,
                message="",
                publishers=[],
                canonical_path="/x",
            ),
        ):
            _dispatch_processable_items(
                items=items,
                config=scan_config(),
                registry=MagicMock(),
                selected_gpus=[],
                progress_callback=lambda p, t, m: progress_calls.append((p, t, m)),
                label="full scan",
            )

        # First emit must be the up-front Dispatching banner with (0, total).
        assert progress_calls, "no progress messages emitted"
        first = progress_calls[0]
        assert first[0] == 0
        assert first[1] == 4
        assert "Dispatching" in first[2]


class TestFileResultEmissionFromMultiServerDispatch:
    """Every dispatched file gets a Files-panel row, including one whose processing raised."""

    def _items(self, n: int):
        cfg = scan_server("srv-a", ServerType.JELLYFIN)
        return [(cfg, ProcessableItem(canonical_path=f"/data/m{i}.mkv", server_id="srv-a")) for i in range(n)]

    def test_emits_file_result_per_completed_item(self):
        from media_preview_generator.jobs.file_results import set_file_result_callback
        from media_preview_generator.jobs.orchestrator import _dispatch_processable_items
        from media_preview_generator.processing.publish_results import MultiServerStatus

        recorded: list[tuple] = []

        def _cb(file_path, outcome_str, reason, worker, servers=None):
            recorded.append((file_path, outcome_str, reason, worker, servers or []))

        # Register under the job_id the dispatch runs in (the production
        # pattern — job_runner does set_file_result_callback(cb, job_id=job_id)
        # with the same id it passes to the scan). The unified dispatch runs
        # each item under failure_scope(job_id), which never falls back to the
        # "" bucket, so scope and registration must share the id.
        # Key the stub off the path it was CALLED with, not off call order.
        # A list side_effect binds result N to the Nth call, so with more
        # than one worker /data/m1.mkv could be handed m0's PUBLISHED result
        # — the rows came out mismatched, and which file "won" depended on
        # thread scheduling. Flaked in CI on 2026-09-02 while passing on the
        # same commit's tag build.
        results_by_path = {
            "/data/m0.mkv": SimpleNamespace(
                publishers=[],
                canonical_path="/data/m0.mkv",
                status=MultiServerStatus.PUBLISHED,
                message="",
            ),
            "/data/m1.mkv": SimpleNamespace(
                publishers=[],
                canonical_path="/data/m1.mkv",
                status=MultiServerStatus.SKIPPED,
                message="cached",
            ),
        }

        set_file_result_callback(_cb, job_id="job-fr")
        try:
            with patch(
                "media_preview_generator.processing.multi_server.process_canonical_path",
                side_effect=lambda canonical_path, *a, **kw: results_by_path[canonical_path],
            ):
                _dispatch_processable_items(
                    items=self._items(2),
                    config=scan_config(),
                    registry=MagicMock(),
                    selected_gpus=[],
                    job_id="job-fr",
                    label="full scan",
                )
        finally:
            set_file_result_callback(None, job_id="job-fr")

        assert len(recorded) == 2, f"Expected 2 file rows, got {len(recorded)}: {recorded!r}"
        # Index-free: rows arrive in worker COMPLETION order, which is not
        # the dispatch order once more than one worker is live. The contract
        # is "one row per item, carrying that item's outcome" — not "m0 is
        # emitted first".
        by_path = {row[0]: row for row in recorded}
        assert set(by_path) == {"/data/m0.mkv", "/data/m1.mkv"}, (
            f"expected one row per dispatched item; got {sorted(by_path)}"
        )
        assert by_path["/data/m0.mkv"][1] == "generated"
        assert by_path["/data/m1.mkv"][1] == "skipped_bif_exists"
        # Worker label is present and non-empty so the Files panel column
        # never shows a row with no attribution at all.
        for r in recorded:
            assert r[3], f"empty worker label on row {r!r}"

    def test_emits_failed_file_result_when_process_canonical_path_raises(self):
        """The exception-swallowed branch (process_canonical_path raised)
        used to count toward the failed counter but never produce a
        Files-panel row, so the user could see "5 failed" on the chip
        but had no way to know which 5 files."""
        from media_preview_generator.jobs.file_results import set_file_result_callback
        from media_preview_generator.jobs.orchestrator import _dispatch_processable_items

        recorded: list[tuple] = []

        def _cb(file_path, outcome_str, reason, worker, servers=None):
            recorded.append((file_path, outcome_str, reason, worker, servers or []))

        set_file_result_callback(_cb, job_id="job-fr")
        try:
            with patch(
                "media_preview_generator.processing.multi_server.process_canonical_path",
                side_effect=RuntimeError("FFmpeg crashed"),
            ):
                _dispatch_processable_items(
                    items=self._items(1),
                    config=scan_config(),
                    registry=MagicMock(),
                    selected_gpus=[],
                    job_id="job-fr",
                    label="full scan",
                )
        finally:
            set_file_result_callback(None, job_id="job-fr")

        assert len(recorded) == 1
        path, outcome, _reason, _worker, _servers = recorded[0]
        assert path == "/data/m0.mkv"
        assert outcome == "failed", (
            "exception-swallowed branch must still produce a per-file row so the user "
            "can see which file blew up — without this the Files panel was just a counter."
        )


class TestPerJobLogCapture:
    """The per-job log handler keeps only records from threads registered to the job."""

    def test_checking_and_generating_threads_are_registered_to_the_job(self):
        from media_preview_generator.jobs.orchestrator import _dispatch_processable_items
        from media_preview_generator.jobs.worker import is_job_thread_for
        from media_preview_generator.processing.publish_results import MultiServerStatus

        cfg = scan_server("srv-a")
        items = [(cfg, ProcessableItem(canonical_path=f"/data/m{i}.mkv", server_id="srv-a")) for i in range(3)]
        # (was this the check call, was its thread registered to the job), recorded while the call runs.
        calls: list[tuple[bool, bool]] = []

        def fake_pcp(**kwargs):
            check = bool(kwargs.get("check_only"))
            calls.append((check, is_job_thread_for(threading.get_ident(), "job-thread-test")))
            if check:
                return MagicMock(status=MultiServerStatus.NEEDS_GENERATION, publishers=[])
            return SimpleNamespace(
                publishers=[],
                canonical_path=kwargs["canonical_path"],
                status=MultiServerStatus.PUBLISHED,
                message="",
            )

        with patch("media_preview_generator.processing.multi_server.process_canonical_path", side_effect=fake_pcp):
            _dispatch_processable_items(
                items=items,
                config=scan_config(),
                registry=MagicMock(),
                selected_gpus=[],
                job_id="job-thread-test",
                label="full scan",
            )

        assert sorted(calls) == [(False, True)] * 3 + [(True, True)] * 3


class TestPauseGate:
    """The scan passes its pause and cancel checks on to the shared dispatcher."""

    def test_pause_then_cancel_aborts_without_dispatch(self):
        """When the user pauses then cancels, the item must abort without
        ever calling process_canonical_path — otherwise Cancel-after-Pause
        is stuck waiting for the unpause that never comes."""
        from media_preview_generator.jobs.orchestrator import _dispatch_processable_items

        cfg = scan_server("srv-a", ServerType.JELLYFIN)
        items = [(cfg, ProcessableItem(canonical_path="/data/m.mkv", server_id="srv-a"))]

        cancel_state = {"cancelled": False}

        def pause_check():
            # First pause poll: arm the cancellation, then keep paused.
            cancel_state["cancelled"] = True
            return True

        def cancel_check():
            return cancel_state["cancelled"]

        with patch(
            "media_preview_generator.processing.multi_server.process_canonical_path",
        ) as mock_process:
            _dispatch_processable_items(
                items=items,
                config=scan_config(),
                registry=MagicMock(),
                selected_gpus=[],
                pause_check=pause_check,
                cancel_check=cancel_check,
                label="full scan",
            )

        # FFmpeg / canonical-path dispatch must not have fired — pause
        # was holding the thread, then cancel released it without work.
        mock_process.assert_not_called()


class TestMultiPlexDeduping:
    """When the same canonical_path appears on more than one
    enabled server (e.g. two Plex servers sharing storage, or Plex+Jellyfin
    over the same media), the dispatcher dedups by canonical_path and
    merges every server's vendor item-id into a single ProcessableItem
    so each adapter still finds its target."""

    @pytest.mark.parametrize("second_type", [ServerType.PLEX, ServerType.JELLYFIN])
    def test_two_servers_sharing_media_dispatch_once_per_path(self, second_type):
        path = "/data/Movies/Foo.mkv"
        scan = run_full_scan(
            [scan_server("srv-a", ServerType.PLEX), scan_server("srv-b", second_type)],
            {
                server_id: [
                    ProcessableItem(canonical_path=path, server_id=server_id, item_id_by_server={server_id: item_id})
                ]
                for server_id, item_id in (("srv-a", "id-a"), ("srv-b", "id-b"))
            },
        )

        assert listed_server_ids(scan.processor) == ["srv-a", "srv-b"]
        scan.process.assert_called_once()
        assert scan.process.call_args.kwargs["item_id_by_server"] == {"srv-a": "id-a", "srv-b": "id-b"}


class TestLibraryIdsByServer:
    """A scan whose libraries were picked on several servers gives each server its own ids (#426)."""

    PATH = "/data/Show/S01E01.mkv"

    def _run(self, library_ids_by_server, enabled=("plex-1", "jf-1", "emby-1")):
        types = {"plex-1": ServerType.PLEX, "jf-1": ServerType.JELLYFIN, "emby-1": ServerType.EMBY}
        warnings: list[str] = []
        scan = run_full_scan(
            [scan_server(server_id, types[server_id]) for server_id in enabled],
            {
                server_id: [
                    ProcessableItem(
                        canonical_path=self.PATH, server_id=server_id, item_id_by_server={server_id: item_id}
                    )
                ]
                for server_id, item_id in (("plex-1", "rk-1"), ("jf-1", "jf-id"))
            },
            library_ids=["ignored"],
            library_ids_by_server=library_ids_by_server,
            warnings_out=warnings,
        )
        listed = {c.args[0].id: c.kwargs["library_ids"] for c in scan.processor.list_canonical_paths.call_args_list}
        return listed, scan.process, warnings

    def test_each_server_lists_its_own_library_ids_and_a_shared_file_runs_once(self):
        listed, mock_process, _warnings = self._run({"plex-1": ["1", "2"], "jf-1": ["abc"]})

        assert listed == {"plex-1": ["1", "2"], "jf-1": ["abc"]}
        assert mock_process.call_count == 1
        merged = mock_process.call_args.kwargs.get("item_id_by_server") or {}
        assert merged == {"plex-1": "rk-1", "jf-1": "jf-id"}

    def test_a_picked_server_that_is_not_enabled_is_skipped_with_a_warning(self):
        listed, _mock_process, warnings = self._run({"plex-1": ["1"], "jf-1": ["abc"]}, enabled=("plex-1",))

        assert list(listed) == ["plex-1"]
        assert any("jf-1" in w for w in warnings)


class TestPickedServersAllowList:
    """A job that picked libraries on several servers publishes only to those servers (#426)."""

    PATH = "/data/Show/S01E01.mkv"
    PICKED = {"plex-1": ["1"], "jf-1": ["abc"]}

    @staticmethod
    def _registry():
        configs = {
            "plex-1": SimpleNamespace(id="plex-1", type=ServerType.PLEX),
            "jf-1": SimpleNamespace(id="jf-1", type=ServerType.JELLYFIN),
            "emby-1": SimpleNamespace(id="emby-1", type=ServerType.EMBY),
        }
        registry = MagicMock()
        registry.get_config.side_effect = configs.get
        return registry

    def _pin(self, server_id, **config_fields):
        from media_preview_generator.jobs.worker import resolve_per_item_pin

        config = SimpleNamespace(server_id_filter=None, library_ids_by_server=self.PICKED, **config_fields)
        item = ProcessableItem(canonical_path=self.PATH, server_id=server_id)
        return resolve_per_item_pin(config, item, self._registry())

    @pytest.mark.parametrize("origin", ["plex-1", ""])
    def test_plex_origin_and_merged_items_publish_to_the_picked_servers_only(self, origin):
        assert self._pin(origin) == frozenset({"plex-1", "jf-1"})

    @pytest.mark.parametrize("origin", ["jf-1", "emby-1"])
    def test_a_jellyfin_or_emby_origin_item_stays_on_its_own_server(self, origin):
        assert self._pin(origin) == origin

    def test_a_single_server_pin_wins_over_the_picks(self):
        from media_preview_generator.jobs.worker import resolve_per_item_pin

        config = SimpleNamespace(server_id_filter="plex-1", library_ids_by_server=self.PICKED)
        item = ProcessableItem(canonical_path=self.PATH, server_id="jf-1")
        assert resolve_per_item_pin(config, item, self._registry()) == "plex-1"

    def test_without_picks_a_plex_origin_item_still_fans_out(self):
        from media_preview_generator.jobs.worker import resolve_per_item_pin

        config = SimpleNamespace(server_id_filter=None, library_ids_by_server=None)
        item = ProcessableItem(canonical_path=self.PATH, server_id="plex-1")
        assert resolve_per_item_pin(config, item, self._registry()) is None

    def test_pin_includes_covers_none_a_server_and_a_set(self):
        from media_preview_generator.processing.preview_publish import pin_includes

        assert pin_includes(None, "x")
        assert pin_includes("a", "a") and not pin_includes("a", "b")
        assert not pin_includes("plex-10", "plex-1")
        assert pin_includes(frozenset({"a", "b"}), "b") and not pin_includes(frozenset({"a", "b"}), "c")

    def test_publishers_outside_the_picked_servers_are_dropped(self):
        from media_preview_generator.processing import preview_publish
        from media_preview_generator.processing.publish_results import MultiServerStatus

        owners = [(SimpleNamespace(id=sid, name=sid), MagicMock(), MagicMock()) for sid in ("plex-2", "emby-1")]
        with patch.object(preview_publish, "resolve_publishers", return_value=owners):
            result = preview_publish.process_canonical_path_previews(
                self.PATH,
                MagicMock(),
                MagicMock(),
                server_id_filter=frozenset({"plex-1", "jf-1"}),
                check_only=True,
            )
        assert result.status is MultiServerStatus.NO_OWNERS


class TestOneEntryPerFile:
    """A scan sends each file once; who it publishes to and which items it names follow from who listed it (#420)."""

    PATH = "/data/Show/S01E01.mkv"

    @staticmethod
    def _entries(*listed):
        from types import SimpleNamespace

        from media_preview_generator.jobs.orchestrator import _one_entry_per_file
        from media_preview_generator.jobs.worker import resolve_per_item_pin

        configs = {
            "plex-1": SimpleNamespace(id="plex-1", type=ServerType.PLEX),
            "jf-1": SimpleNamespace(id="jf-1", type=ServerType.JELLYFIN),
            "emby-1": SimpleNamespace(id="emby-1", type=ServerType.EMBY),
        }
        registry = MagicMock()
        registry.get_config.side_effect = configs.get
        items = [
            (
                configs[server_id],
                ProcessableItem(canonical_path=path, server_id=server_id, item_id_by_server={server_id: item_id}),
            )
            for path, server_id, item_id in listed
        ]
        return [
            (
                item.canonical_path,
                item.item_id_by_server,
                resolve_per_item_pin(
                    SimpleNamespace(server_id_filter=None, library_ids_by_server=None), item, registry
                ),
            )
            for _cfg, item in _one_entry_per_file(items)
        ]

    def test_a_file_two_servers_list_keeps_the_original_title_one_of_them_gave(self):
        from media_preview_generator.jobs.orchestrator import _one_entry_per_file

        listed = [
            (
                SimpleNamespace(id="jf-1"),
                ProcessableItem(canonical_path=self.PATH, server_id="jf-1", item_id_by_server={"jf-1": "J"}),
            ),
            (
                SimpleNamespace(id="emby-1"),
                ProcessableItem(
                    canonical_path=self.PATH,
                    server_id="emby-1",
                    item_id_by_server={"emby-1": "E"},
                    original_title="PREZIDENTKA",
                ),
            ),
        ]

        ((_cfg, merged),) = _one_entry_per_file(listed)

        assert merged.original_title == "PREZIDENTKA"

    def test_a_file_one_server_lists_once_is_unchanged(self):
        assert self._entries((self.PATH, "jf-1", "J")) == [(self.PATH, {"jf-1": "J"}, "jf-1")]

    @pytest.mark.parametrize("first", ["plex-1", "jf-1", "emby-1"])
    def test_a_file_several_servers_list_publishes_to_all_of_them(self, first):
        """With Jellyfin or Emby listed first, the merged entry used to be pinned to that server, skipping Plex."""
        listed = {
            "plex-1": (self.PATH, "plex-1", "1"),
            "jf-1": (self.PATH, "jf-1", "J"),
            "emby-1": (self.PATH, "emby-1", "E"),
        }
        order = [first, *(server_id for server_id in listed if server_id != first)]

        assert self._entries(*(listed[server_id] for server_id in order)) == [
            (self.PATH, {"plex-1": "1", "jf-1": "J", "emby-1": "E"}, None)
        ]

    @pytest.mark.parametrize("plex_first", [True, False])
    def test_a_file_plex_lists_twice_names_no_plex_item(self, plex_first):
        """One file in two Plex libraries, or a double episode: the job handles every Plex item holding it."""
        plex = [(self.PATH, "plex-1", "1"), (self.PATH, "plex-1", "2")]
        jellyfin = [(self.PATH, "jf-1", "J")]

        entries = self._entries(*(plex + jellyfin if plex_first else jellyfin + plex))

        assert entries == [(self.PATH, {"jf-1": "J"}, None)]

    @pytest.mark.parametrize("server_id", ["emby-1", "jf-1"])
    def test_a_file_emby_or_jellyfin_lists_twice_stays_theirs_naming_no_item(self, server_id):
        """With no item named, the server is asked by path, as for a webhook."""
        assert self._entries((self.PATH, server_id, "A"), (self.PATH, server_id, "B")) == [(self.PATH, {}, server_id)]

    def test_a_plex_only_double_episode_fans_out(self):
        assert self._entries((self.PATH, "plex-1", "1"), (self.PATH, "plex-1", "2")) == [(self.PATH, {}, None)]

    def test_other_files_keep_their_order_and_items(self):
        other = "/data/Show/S01E02.mkv"
        entries = self._entries((self.PATH, "plex-1", "1"), (other, "plex-1", "3"), (self.PATH, "plex-1", "2"))

        assert entries == [(self.PATH, {}, None), (other, {"plex-1": "3"}, None)]


class TestRealEndToEndMultiServerFullScan:
    """The real scan, registry, ``process_canonical_path`` and Jellyfin trickplay adapter in one run.

    Only the server's listing, the settings and FFmpeg are faked. The point: an item id in URL form once shipped
    because every test stubbed the function with the bug. Here the id the server listed has to reach the adapter.
    """

    def test_full_scan_publishes_the_listed_item_id(self, tmp_path):
        from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
        from media_preview_generator.output.plex_hash import get_source_fingerprint
        from media_preview_generator.servers import Library

        source = tmp_path / "media" / "movies" / "Real (2024)" / "Real (2024).mkv"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"synthetic video source")
        canonical = str(source)
        servers = [
            server_config(
                server_id="srv-real",
                server_type=ServerType.JELLYFIN,
                libraries=[
                    Library(id="1", name="Movies", remote_paths=(str(tmp_path / "media" / "movies"),), enabled=True)
                ],
            )
        ]
        item = ProcessableItem(
            canonical_path=canonical, server_id="srv-real", item_id_by_server={"srv-real": "12345"}, library_id="1"
        )
        config = scan_config(
            working_tmp_folder=str(tmp_path / "work"),
            tmp_folder=str(tmp_path / "frames"),
            thumbnail_interval=10,
            thumbnail_quality=4,
            tonemap_algorithm="hable",
            server_display_name="srv-real",
        )

        def fake_generate_images(video_file, output_folder, *args, **kwargs):
            populate_frames(output_folder, count=8)
            return generate_images_result(8)

        with (
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
            patch(
                "media_preview_generator.processing.get_processor_for",
                return_value=fake_processor({"srv-real": [item]}),
            ),
            patch(
                "media_preview_generator.processing.preview_publish.generate_images", side_effect=fake_generate_images
            ),
            patch.object(
                JellyfinTrickplayAdapter,
                "compute_output_paths",
                autospec=True,
                side_effect=JellyfinTrickplayAdapter.compute_output_paths,
            ) as compute,
            patch.object(
                JellyfinTrickplayAdapter, "publish", autospec=True, side_effect=JellyfinTrickplayAdapter.publish
            ) as publish,
        ):
            mock_sm.return_value.get.side_effect = lambda key, default=None: (
                servers if key == "media_servers" else default
            )
            counts = _run_full_scan_multi_server(config, selected_gpus=[])

        assert counts.get("generated", 0) == 1, counts
        # autospec: the arguments are (adapter, bundle, server, item_id) and (adapter, bundle, output_paths).
        compute_ids = {c.args[3] for c in compute.call_args_list}
        assert compute_ids == {"12345"}
        assert {c.args[1].canonical_path for c in compute.call_args_list} == {canonical}
        publish.assert_called_once()
        bundle = publish.call_args.args[1]
        assert bundle.canonical_path == canonical
        assert bundle.source_fingerprint == get_source_fingerprint(canonical)
        assert (source.parent / "Real (2024).trickplay" / "320 - 10x10" / "0.jpg").is_file()


class TestFoldPublisherRowsIntoAggregate:
    """Unit tests for the per-server aggregate helper.

    The job row keeps one entry per server with counts: a list with one row per file grew to 11.8 MB on a
    117k-item scan and was rewritten after every item.
    """

    def test_single_row_creates_one_entry_with_count_one(self):
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        fold_publisher_rows_into_aggregate(
            agg,
            [{"server_id": "p1", "server_name": "Plex", "server_type": "plex", "status": "published"}],
        )
        assert agg == {
            "p1": {
                "server_id": "p1",
                "server_name": "Plex",
                "server_type": "plex",
                "counts": {"published": 1},
            }
        }

    def test_repeated_status_increments_count(self):
        """The whole point — many calls don't grow the dict, only the counts."""
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        for _ in range(50):
            fold_publisher_rows_into_aggregate(
                agg,
                [{"server_id": "p1", "server_name": "Plex", "server_type": "plex", "status": "published"}],
            )
        assert list(agg.keys()) == ["p1"]
        assert agg["p1"]["counts"] == {"published": 50}

    def test_mixed_statuses_for_same_server_track_separately(self):
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        rows = [
            {"server_id": "e1", "server_name": "Emby", "server_type": "emby", "status": "published"},
            {"server_id": "e1", "server_name": "Emby", "server_type": "emby", "status": "failed"},
            {"server_id": "e1", "server_name": "Emby", "server_type": "emby", "status": "failed"},
        ]
        for row in rows:
            fold_publisher_rows_into_aggregate(agg, [row])
        assert agg["e1"]["counts"] == {"published": 1, "failed": 2}

    def test_multi_server_rows_keep_one_entry_per_server(self):
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        fold_publisher_rows_into_aggregate(
            agg,
            [
                {"server_id": "p1", "server_name": "Plex", "server_type": "plex", "status": "published"},
                {"server_id": "e1", "server_name": "Emby", "server_type": "emby", "status": "published"},
            ],
        )
        fold_publisher_rows_into_aggregate(
            agg,
            [
                {"server_id": "p1", "server_name": "Plex", "server_type": "plex", "status": "published"},
                {"server_id": "e1", "server_name": "Emby", "server_type": "emby", "status": "failed"},
            ],
        )
        assert set(agg.keys()) == {"p1", "e1"}
        assert agg["p1"]["counts"] == {"published": 2}
        assert agg["e1"]["counts"] == {"published": 1, "failed": 1}

    def test_row_with_blank_server_id_is_dropped(self):
        """Rows missing a server_id can't be attributed and must not
        create a phantom empty-key entry that pollutes the dashboard."""
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        fold_publisher_rows_into_aggregate(
            agg,
            [
                {"server_id": "", "server_name": "?", "status": "published"},
                {"server_id": None, "server_name": "?", "status": "published"},
            ],
        )
        assert agg == {}

    def test_late_arriving_name_and_type_fill_in_an_empty_first_row(self):
        """If the first row for a server has only the id (e.g. before
        settings_manager has populated names), a later row with the
        proper name/type should fill those fields in."""
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        fold_publisher_rows_into_aggregate(
            agg,
            [{"server_id": "p1", "server_name": "", "server_type": "", "status": "published"}],
        )
        fold_publisher_rows_into_aggregate(
            agg,
            [{"server_id": "p1", "server_name": "Plex", "server_type": "PLEX", "status": "failed"}],
        )
        assert agg["p1"]["server_name"] == "Plex"
        assert agg["p1"]["server_type"] == "plex", "server_type must be lowercased for badge palette"
        assert agg["p1"]["counts"] == {"published": 1, "failed": 1}

    def test_missing_status_falls_back_to_unknown(self):
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        fold_publisher_rows_into_aggregate(
            agg,
            [{"server_id": "p1", "server_name": "Plex", "server_type": "plex"}],
        )
        assert agg["p1"]["counts"] == {"unknown": 1}

    def test_frame_source_tallied_per_server(self):
        """frame_source folds into a per-server ``frame_sources`` tally — the
        backing data for the per-server Generated/Reused/Already-Existed badges."""
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        rows = [
            {"server_id": "p1", "server_type": "plex", "status": "published", "frame_source": "extracted"},
            {"server_id": "p1", "server_type": "plex", "status": "published", "frame_source": "cache_hit"},
            {
                "server_id": "p1",
                "server_type": "plex",
                "status": "skipped_output_exists",
                "frame_source": "output_existed",
            },
        ]
        for row in rows:
            fold_publisher_rows_into_aggregate(agg, [row])
        assert agg["p1"]["frame_sources"] == {"extracted": 1, "cache_hit": 1, "output_existed": 1}
        # counts axis is untouched — existing consumers still read it.
        assert agg["p1"]["counts"] == {"published": 2, "skipped_output_exists": 1}

    def test_failed_row_excluded_from_frame_sources(self):
        """A failed publish has no meaningful frame_source — it must not inflate
        the 'Generated' (extracted) bucket."""
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        fold_publisher_rows_into_aggregate(
            agg,
            [{"server_id": "p1", "server_type": "plex", "status": "failed", "frame_source": "extracted"}],
        )
        assert agg["p1"]["counts"] == {"failed": 1}
        assert "frame_sources" not in agg["p1"], "failed rows contribute no frame provenance"

    def test_row_without_frame_source_adds_no_frame_sources_key(self):
        """Provenance is only tallied when explicitly known — a row lacking
        frame_source leaves the entry's frame_sources absent (back-compat with
        older publisher rows / non-multi-server paths)."""
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        fold_publisher_rows_into_aggregate(
            agg,
            [{"server_id": "p1", "server_type": "plex", "status": "published"}],
        )
        assert "frame_sources" not in agg["p1"]

    def test_non_frame_statuses_excluded_even_with_extracted_stamp(self):
        """PublisherResults carry a default frame_source='extracted' even for
        not-indexed / no-owners skips (worker.py). Those statuses are NOT real
        frame outcomes, so they must not be tallied as 'Generated' — only
        published / pending / skipped_output_exists feed frame_sources."""
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        rows = [
            {"server_id": "p1", "server_type": "plex", "status": "skipped_not_indexed", "frame_source": "extracted"},
            {"server_id": "p1", "server_type": "plex", "status": "skipped_not_in_library", "frame_source": "extracted"},
            {"server_id": "p1", "server_type": "plex", "status": "no_owners", "frame_source": "extracted"},
            {"server_id": "p1", "server_type": "plex", "status": "published", "frame_source": "extracted"},
        ]
        for row in rows:
            fold_publisher_rows_into_aggregate(agg, [row])
        # Only the genuine publish contributes a frame source.
        assert agg["p1"]["frame_sources"] == {"extracted": 1}
        assert agg["p1"]["counts"] == {
            "skipped_not_indexed": 1,
            "skipped_not_in_library": 1,
            "no_owners": 1,
            "published": 1,
        }
        assert "messages" not in agg["p1"], "preview rows keep the aggregate's original shape"

    def test_markers_skipped_rows_sharing_one_message_keep_it(self):
        """A server skipped for one reason (plugin missing) shows that reason once on the job row."""
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        row = {"server_id": "e1", "server_type": "emby", "status": "markers_skipped", "message": "Plugin missing"}
        for _ in range(3):
            fold_publisher_rows_into_aggregate(agg, [dict(row)])

        assert agg["e1"]["counts"] == {"markers_skipped": 3}
        assert agg["e1"]["messages"] == {"markers_skipped": "Plugin missing"}

    def test_markers_skipped_rows_with_different_messages_record_no_message(self):
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        fold_publisher_rows_into_aggregate(
            agg,
            [
                {"server_id": "p1", "server_type": "plex", "status": "markers_skipped", "message": "Plex Pass needed"},
                {"server_id": "p1", "server_type": "plex", "status": "markers_skipped", "message": "Database moved"},
                {"server_id": "p1", "server_type": "plex", "status": "markers_skipped", "message": "Plex Pass needed"},
            ],
        )

        assert agg["p1"]["messages"] == {"markers_skipped": None}

    def test_other_markers_statuses_record_no_message(self):
        """Failure text can carry exception detail; only the server-wide skip reason is summarised."""
        from media_preview_generator.jobs.orchestrator import fold_publisher_rows_into_aggregate

        agg: dict[str, dict] = {}
        fold_publisher_rows_into_aggregate(
            agg,
            [
                {"server_id": "p1", "server_type": "plex", "status": "markers_written", "message": "Written"},
                {"server_id": "p1", "server_type": "plex", "status": "failed", "message": "OperationalError: locked"},
                {"server_id": "p1", "server_type": "plex", "status": "markers_waiting", "message": "Not in library"},
            ],
        )

        assert "messages" not in agg["p1"]


class TestMergeChainPublishersBestPerPath:
    """Per-(server, path) "best status wins" aggregation that backs the
    chain head's publishers_json snapshot.

    Production bug (a file upgrade): chain head
    showed ``skipped_output_exists`` for every server in the modal even
    though the head freshly generated previews. Root cause: the
    aggregation used ``dedup_by_path=True`` and took the LATEST status,
    which let the retry's no-op rerun ("BIF already on disk → skipped")
    overwrite the head's actual ``published``.

    The replacement walks every attempt and picks the most informative
    status per (server, path) using a precedence table. The two
    contracts this class pins:

    * Plex/Emby ``published → skipped_output_exists`` keeps
      ``published``. The retry's "BIF already there" is a no-op
      observation, not new truth.
    * Jellyfin ``published_pending_registration → skipped_output_exists``
      keeps ``skipped_output_exists``. The bridge plugin registering
      the trickplay row IS an upgrade — same behavior the existing
      ``test_completed_outcome_refreshes_publishers_from_attempt``
      defends, just achieved via merge precedence rather than blind
      overwrite.
    """

    def test_published_then_skipped_keeps_published_fixes_user_facing_bug(self):
        """The exact production case: head published Plex+Emby, retry
        ran a no-op pass because BIFs were already on disk. The chain
        head's display MUST preserve "published × 1" — pre-fix it was
        overwriting to ``skipped_output_exists × 1`` and the modal
        lied about whether the job did any work."""
        from media_preview_generator.jobs.orchestrator import merge_chain_publishers_best_per_path

        head_attempt = {
            "file": "/data/x.mkv",
            "servers": [
                {"id": "plex", "name": "Plex", "type": "plex", "status": "published"},
                {"id": "emby", "name": "Emby", "type": "emby", "status": "published"},
                {"id": "jelly", "name": "Jelly", "type": "jellyfin", "status": "published_pending_registration"},
            ],
        }
        retry_attempt = {
            "file": "/data/x.mkv",
            "servers": [
                {"id": "plex", "name": "Plex", "type": "plex", "status": "skipped_output_exists"},
                {"id": "emby", "name": "Emby", "type": "emby", "status": "skipped_output_exists"},
                {"id": "jelly", "name": "Jelly", "type": "jellyfin", "status": "skipped_output_exists"},
            ],
        }

        rows = merge_chain_publishers_best_per_path([head_attempt, retry_attempt])
        by_sid = {r["server_id"]: r for r in rows}

        # CRITICAL: a regression here means the modal goes back to
        # showing "already existed" for freshly-generated previews.
        assert by_sid["plex"]["counts"] == {"published": 1}, (
            f"Plex head=published + retry=skipped should display 'published'; "
            f"got {by_sid['plex']['counts']!r}. The retry's no-op skipped is "
            "NOT post-retry truth for Plex/Emby — head already did the work."
        )
        assert by_sid["emby"]["counts"] == {"published": 1}, (
            f"Emby head=published + retry=skipped should display 'published'; got {by_sid['emby']['counts']!r}"
        )
        # Jellyfin upgrade path — pending → skipped means the bridge
        # plugin registered the trickplay row, so the chain's outcome
        # IS the retry's "skipped". This is the case the original
        # post-retry-truth refresh was written for.
        assert by_sid["jelly"]["counts"] == {"skipped_output_exists": 1}, (
            f"Jellyfin pending → skipped should display 'skipped_output_exists' "
            f"(registration completed); got {by_sid['jelly']['counts']!r}"
        )

    def test_jellyfin_exhausted_pending_keeps_pending(self):
        """Negative-side companion to the registration-upgrade case:
        when every attempt for Jellyfin stays at pending_registration
        (chain exhausted retries without the bridge plugin indexing),
        the display must surface that — the user needs to know the
        file never registered."""
        from media_preview_generator.jobs.orchestrator import merge_chain_publishers_best_per_path

        attempts = [
            {
                "file": "/data/x.mkv",
                "servers": [
                    {"id": "jelly", "name": "Jelly", "type": "jellyfin", "status": "published_pending_registration"},
                ],
            }
            for _ in range(4)  # head + 3 retries
        ]
        rows = merge_chain_publishers_best_per_path(attempts)
        assert rows[0]["counts"] == {"published_pending_registration": 1}

    @pytest.mark.parametrize("statuses", [("failed", "published"), ("published", "failed")])
    def test_precedence_published_beats_failed(self, statuses):
        """A server that published on any attempt shows ``published``, whichever attempt came last."""
        from media_preview_generator.jobs.orchestrator import merge_chain_publishers_best_per_path

        rows = merge_chain_publishers_best_per_path(
            [
                {"file": "/data/x.mkv", "servers": [{"id": "plex", "name": "Plex", "type": "plex", "status": status}]}
                for status in statuses
            ]
        )
        assert rows[0]["counts"] == {"published": 1}

    def test_frame_sources_survive_chain_completion(self):
        """A completed retry chain must keep the per-server Generated/Reused/
        Already-Existed breakdown alive — same as the live run. Slim rows omit
        frame_source when it's the 'extracted' default, so a published row with
        no recorded source counts as Generated (extracted); cache_hit counts as
        Reused; output_existed as Already-Existed; failures contribute none."""
        from media_preview_generator.jobs.orchestrator import merge_chain_publishers_best_per_path

        rows = merge_chain_publishers_best_per_path(
            [
                {
                    "file": "/a.mkv",
                    "servers": [{"id": "p", "type": "plex", "status": "published"}],  # extracted (omitted)
                },
                {
                    "file": "/b.mkv",
                    "servers": [{"id": "p", "type": "plex", "status": "published", "frame_source": "cache_hit"}],
                },
                {
                    "file": "/c.mkv",
                    "servers": [
                        {"id": "p", "type": "plex", "status": "skipped_output_exists", "frame_source": "output_existed"}
                    ],
                },
                {
                    "file": "/d.mkv",
                    "servers": [{"id": "p", "type": "plex", "status": "failed", "frame_source": "extracted"}],
                },
                {
                    # not-indexed skip carries the default 'extracted' stamp but
                    # is NOT a frame outcome — must match the live fold and be
                    # excluded, or the breakdown would differ on completion.
                    "file": "/e.mkv",
                    "servers": [
                        {"id": "p", "type": "plex", "status": "skipped_not_indexed", "frame_source": "extracted"}
                    ],
                },
            ]
        )
        assert rows[0]["frame_sources"] == {"extracted": 1, "cache_hit": 1, "output_existed": 1}, (
            "failed + not-indexed rows must not add to extracted; published-without-source defaults to extracted"
        )

    def test_unknown_status_only_wins_when_nothing_else_seen(self):
        """Future publisher statuses not present in the precedence table
        should sort to rank 99 — i.e., a known status always wins over
        an unknown one. Guards against silent breakage when somebody
        adds a new PublisherStatus and forgets to update the precedence."""
        from media_preview_generator.jobs.orchestrator import merge_chain_publishers_best_per_path

        rows = merge_chain_publishers_best_per_path(
            [
                {
                    "file": "/data/x.mkv",
                    "servers": [
                        {"id": "plex", "name": "Plex", "type": "plex", "status": "some_future_status"},
                        {"id": "plex", "name": "Plex", "type": "plex", "status": "published"},
                    ],
                }
            ]
        )
        # 'published' (rank 0) beats 'some_future_status' (rank 99) even
        # though the future status is structurally a single observation.
        # Path-key here is the same so both statuses contribute to one
        # (server, path) bucket.
        assert rows[0]["counts"] == {"published": 1}

    def test_per_server_per_path_counts(self):
        """Multi-file chain: each (server, path) collapses to one best
        status, then counts aggregate per server. Two files both ending
        at ``published`` produces ``{published: 2}``."""
        from media_preview_generator.jobs.orchestrator import merge_chain_publishers_best_per_path

        rows = merge_chain_publishers_best_per_path(
            [
                {
                    "file": "/data/a.mkv",
                    "servers": [{"id": "plex", "name": "Plex", "type": "plex", "status": "published"}],
                },
                {
                    "file": "/data/b.mkv",
                    "servers": [{"id": "plex", "name": "Plex", "type": "plex", "status": "published"}],
                },
                # Retry pass for a.mkv only — should not inflate Plex's count.
                {
                    "file": "/data/a.mkv",
                    "servers": [{"id": "plex", "name": "Plex", "type": "plex", "status": "skipped_output_exists"}],
                },
            ]
        )
        assert rows[0]["counts"] == {"published": 2}, (
            f"Two distinct (server, path) keys each best=published should give "
            f"published × 2; got {rows[0]['counts']!r}. A retry's no-op observation "
            "must NOT add to the count."
        )

    def test_row_with_blank_server_id_is_dropped(self):
        """Same invariant as the sibling fold helper — rows that can't
        be attributed must not produce an empty-id phantom entry."""
        from media_preview_generator.jobs.orchestrator import merge_chain_publishers_best_per_path

        rows = merge_chain_publishers_best_per_path(
            [
                {
                    "file": "/data/x.mkv",
                    "servers": [
                        {"id": "", "status": "published"},
                        {"id": None, "status": "published"},
                    ],
                }
            ]
        )
        assert rows == []

    def test_empty_file_results_returns_empty_list(self):
        from media_preview_generator.jobs.orchestrator import merge_chain_publishers_best_per_path

        assert merge_chain_publishers_best_per_path([]) == []

    def test_late_name_and_type_fill_in_an_empty_first_row(self):
        """If the first attempt only has the server id (e.g., the metadata
        cache hadn't populated yet), a later attempt with the proper
        name/type must fill those fields in — same defense as the sibling
        helper."""
        from media_preview_generator.jobs.orchestrator import merge_chain_publishers_best_per_path

        rows = merge_chain_publishers_best_per_path(
            [
                {
                    "file": "/data/x.mkv",
                    "servers": [{"id": "plex", "name": "", "type": "", "status": "published_pending_registration"}],
                },
                {
                    "file": "/data/x.mkv",
                    "servers": [{"id": "plex", "name": "Plex", "type": "PLEX", "status": "skipped_output_exists"}],
                },
            ]
        )
        # Jellyfin upgrade case: pending → skipped picks 'skipped'.
        assert rows[0]["server_name"] == "Plex"
        assert rows[0]["server_type"] == "plex", "server_type must be lowercased for the badge palette"
        assert rows[0]["counts"] == {"skipped_output_exists": 1}


class TestFullScanSetsOneEntryPerServer:
    """The scan stores one publisher entry per server with counts, never a row per file."""

    def test_the_payload_is_one_entry_per_server_with_counts(self):
        from media_preview_generator.jobs.orchestrator import _dispatch_processable_items
        from media_preview_generator.processing.publish_results import MultiServerStatus

        cfg = scan_server("srv-a")
        items = [(cfg, ProcessableItem(canonical_path=f"/data/m{i}.mkv", server_id="srv-a")) for i in range(5)]
        pub = SimpleNamespace(
            server_id="srv-a",
            server_name="Test jellyfin",
            adapter_name="jellyfin_trickplay",
            status=SimpleNamespace(value="published"),
            message="",
            frame_source="extracted",
            output_paths=[],
        )
        results = [
            SimpleNamespace(
                publishers=[pub],
                canonical_path=f"/data/m{i}.mkv",
                status=MultiServerStatus.PUBLISHED,
                message="",
            )
            for i in range(5)
        ]
        fake_jm = MagicMock()

        with (
            patch("media_preview_generator.web.jobs.get_job_manager", return_value=fake_jm),
            patch("media_preview_generator.processing.multi_server.process_canonical_path", side_effect=results),
        ):
            _dispatch_processable_items(
                items=items,
                config=scan_config(),
                registry=MagicMock(),
                selected_gpus=[],
                label="full scan",
                job_id="job-perf",
            )

        job_id, payload = fake_jm.set_publishers.call_args.args
        assert job_id == "job-perf"
        assert [(entry["server_id"], entry["counts"]) for entry in payload] == [("srv-a", {"published": 5})]


class TestEnumerationFailurePropagatesAsWarning:
    """A server whose listing fails ends the job with a warning naming it, not a plain success.

    A Jellyfin listing timed out on a 118k-item library, the library was skipped and the job showed as successful.
    """

    @pytest.mark.parametrize("scan", ["full", "recently_added"])
    @pytest.mark.parametrize("outcome", ["one_fails", "all_fail", "empty_library", "no_processor"])
    def test_the_warning_names_only_the_servers_that_failed(self, scan, outcome):
        servers = [scan_server("srv-a"), scan_server("srv-b", ServerType.EMBY)]
        healthy = ProcessableItem(canonical_path="/data/ok.mkv", server_id="srv-b")

        def _timeout():
            raise ReadTimeout("simulated timeout, retries exhausted")

        listings = {
            "one_fails": {"srv-a": _timeout, "srv-b": [healthy]},
            "all_fail": {"srv-a": _timeout, "srv-b": _timeout},
            "empty_library": {},
            "no_processor": {"srv-b": [healthy]},
        }[outcome]

        def _processor_for(server_type):
            if outcome == "no_processor" and server_type is ServerType.JELLYFIN:
                raise KeyError(server_type)
            return fake_processor(listings)

        run = {
            "full": _run_full_scan_multi_server,
            "recently_added": orchestrator._run_recently_added_multi_server,
        }[scan]
        warnings: list[str] = []

        with (
            patch.object(orchestrator, "build_multi_server_registry", return_value=fake_registry(servers)),
            patch("media_preview_generator.processing.get_processor_for", side_effect=_processor_for),
            patch.object(orchestrator, "_dispatch_processable_items", return_value={}) as dispatch,
        ):
            run(scan_config(), selected_gpus=[], warnings_out=warnings)

        dispatched = [item for _cfg, item in dispatch.call_args.args[0]] if dispatch.called else []
        assert dispatched == ([healthy] if outcome in ("one_fails", "no_processor") else [])
        if outcome == "empty_library":
            assert warnings == []
            return
        assert len(warnings) == 1
        assert "Test jellyfin" in warnings[0]
        assert ("KeyError" if outcome == "no_processor" else "ReadTimeout") in warnings[0]
        assert ("Test emby" in warnings[0]) is (outcome == "all_fail")


def _emit_worker_snapshot_now() -> None:
    """Send the workers' state to the callbacks at once, skipping the dispatcher's one-second throttle."""
    from media_preview_generator.jobs.dispatcher import get_dispatcher

    dispatcher = get_dispatcher()
    with dispatcher._trackers_lock:
        for tracker in dispatcher._trackers.values():
            tracker._last_worker_update = 0
    dispatcher._emit_worker_updates()


class TestWorkerFFmpegStartedFlag:
    """The Workers panel shows speed, ETA and the progress bar only while ``ffmpeg_started`` is set."""

    def test_worker_marks_ffmpeg_started_when_progress_callback_fires(self):
        """False until FFmpeg reports progress (the panel shows "Working…"), True afterwards."""

        from media_preview_generator.jobs.orchestrator import _dispatch_processable_items
        from media_preview_generator.processing.publish_results import MultiServerStatus

        cfg = scan_server("srv-a", ServerType.JELLYFIN)
        items = [(cfg, ProcessableItem(canonical_path="/data/x.mkv", server_id="srv-a", title="X"))]

        snapshots: list = []

        def _wcb(workers_list):
            snapshots.append(list(workers_list))

        def _pcp_two_phase(*, canonical_path, progress_callback=None, **kwargs):
            # The check returns at once, so the item goes on to a worker, where
            # the ffmpeg_started flag changes.
            if kwargs.get("check_only"):
                return MagicMock(status=MultiServerStatus.NEEDS_GENERATION, publishers=[])
            # Phase 1 — pre-FFmpeg setup (no progress yet): publish a snapshot now rather than wait for
            # the dispatcher's throttled tick.
            _emit_worker_snapshot_now()
            # Phase 2 — FFmpeg progress starts flowing; positional
            # signature mirrors what ``ffmpeg_runner`` actually sends.
            if progress_callback:
                progress_callback(42.0, 100.0, 200.0, "5.2x", 50.0)
            # Phase 3 — capture the post-flip state.
            _emit_worker_snapshot_now()
            return SimpleNamespace(
                publishers=[],
                canonical_path=canonical_path,
                status=MultiServerStatus.PUBLISHED,
                message="",
            )

        with patch(
            "media_preview_generator.processing.multi_server.process_canonical_path",
            side_effect=_pcp_two_phase,
        ):
            _dispatch_processable_items(
                items=items,
                config=scan_config(cpu_threads=1),
                registry=MagicMock(),
                selected_gpus=[],
                label="full scan",
                worker_callback=_wcb,
            )

        processing_snapshots = [snap for snap in snapshots if any(w.get("status") == "processing" for w in snap)]
        pre_ffmpeg_processing = [
            snap
            for snap in processing_snapshots
            if any(w.get("status") == "processing" and not w.get("ffmpeg_started") for w in snap)
        ]
        post_ffmpeg_processing = [
            snap
            for snap in processing_snapshots
            if any(w.get("status") == "processing" and w.get("ffmpeg_started") for w in snap)
        ]
        assert pre_ffmpeg_processing, (
            f"No 'processing & ffmpeg_started=False' snapshot before the progress callback fired: "
            f"{processing_snapshots!r}"
        )
        assert post_ffmpeg_processing, (
            f"No 'processing & ffmpeg_started=True' snapshot after the progress callback fired: {snapshots!r}"
        )

    def test_worker_resets_ffmpeg_started_between_items(self):
        """A file that never starts FFmpeg must not show the previous file's progress layout."""
        from media_preview_generator.jobs.orchestrator import _dispatch_processable_items
        from media_preview_generator.processing.publish_results import MultiServerStatus

        cfg = scan_server("srv-a")
        titles = {"/data/item1.mkv": "Item1", "/data/item2.mkv": "Item2"}
        items = [
            (cfg, ProcessableItem(canonical_path=path, server_id="srv-a", title=title))
            for path, title in titles.items()
        ]
        snapshots: list = []
        # Titles in the order one CPU worker generated them; files are checked in parallel, so either can be first.
        generated: list[str] = []

        def _pcp(*, canonical_path, progress_callback=None, **kwargs):
            if kwargs.get("check_only"):
                return MagicMock(status=MultiServerStatus.NEEDS_GENERATION, publishers=[])
            generated.append(titles[canonical_path])
            if len(generated) == 1:
                progress_callback(80.0, 160.0, 200.0, "7.1x", 20.0)
            _emit_worker_snapshot_now()
            return SimpleNamespace(
                publishers=[],
                canonical_path=canonical_path,
                status=MultiServerStatus.PUBLISHED,
                message="",
            )

        with patch("media_preview_generator.processing.multi_server.process_canonical_path", side_effect=_pcp):
            _dispatch_processable_items(
                items=items,
                config=scan_config(),
                registry=MagicMock(),
                selected_gpus=[],
                label="full scan",
                worker_callback=lambda workers: snapshots.append(list(workers)),
            )

        first, second = generated
        started = {
            title: [
                bool(w.get("ffmpeg_started"))
                for snap in snapshots
                for w in snap
                if w.get("status") == "processing" and w.get("current_title") == title
            ]
            for title in (first, second)
        }
        assert True in started[first], snapshots
        assert started[second], snapshots
        assert not any(started[second]), snapshots
