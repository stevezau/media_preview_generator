"""Scan-phase decoupling on the full-scan dispatcher (issue #243).

The orchestrator runs a cheap ``check_only=True`` pass on every item BEFORE
acquiring a generation permit. Items that are already fresh (or otherwise
terminal) are recorded without ever taking a generator slot; only items that
report NEEDS_GENERATION go on to a (capped) generation call. These tests lock
in:

* a terminal scan result takes NO generation call (no permit/slot),
* a NEEDS_GENERATION item takes exactly one generation call,
* the generation cap holds even when the scan sweeps at higher concurrency,
* per-item accounting still matches the item count,
* skipped items are attributed to the "Library scan" worker label.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

from media_preview_generator.processing.multi_server import MultiServerStatus
from media_preview_generator.processing.types import ProcessableItem
from tests.helpers.scan import run_full_scan, scan_config, scan_server


def _skip_result(path):
    return MagicMock(
        status=MultiServerStatus.SKIPPED,
        publishers=[MagicMock(status=MagicMock(value="skipped_output_exists"))],
        canonical_path=path,
        message="All outputs fresh; FFmpeg skipped",
    )


def _published_result(path):
    return MagicMock(
        status=MultiServerStatus.PUBLISHED,
        publishers=[MagicMock(status=MagicMock(value="published"))],
        canonical_path=path,
        message="",
    )


def _run(config, mock_pcp, items):
    return run_full_scan([scan_server("srv-a")], {"srv-a": items}, config=config, process=mock_pcp).counts


class TestScanPhaseSkip:
    def test_fresh_item_takes_no_generation_call(self):
        """An already-fresh item is decided by the scan pass alone."""
        items = [ProcessableItem(canonical_path="/data/fresh.mkv", server_id="srv-a")]

        def pcp(**kwargs):
            assert kwargs.get("check_only") is True, "a fresh item must never reach a generation call"
            return _skip_result(kwargs["canonical_path"])

        mock_pcp = MagicMock(side_effect=pcp)
        counts = _run(scan_config(cpu_threads=2), mock_pcp, items)

        gen_calls = [c for c in mock_pcp.call_args_list if not c.kwargs.get("check_only")]
        assert gen_calls == [], "fresh item must not trigger any generation (no permit/slot)"
        # Unified path counts per-file (ProcessingResult), so a scan-decided
        # skip lands under skipped_bif_exists, not the per-publisher key.
        assert counts.get("skipped_bif_exists", 0) == 1

    def test_needs_generation_item_takes_one_generation_call(self):
        items = [ProcessableItem(canonical_path="/data/new.mkv", server_id="srv-a")]

        def pcp(**kwargs):
            if kwargs.get("check_only"):
                return MagicMock(status=MultiServerStatus.NEEDS_GENERATION, publishers=[])
            return _published_result(kwargs["canonical_path"])

        mock_pcp = MagicMock(side_effect=pcp)
        counts = _run(scan_config(cpu_threads=2), mock_pcp, items)

        gen_calls = [c for c in mock_pcp.call_args_list if not c.kwargs.get("check_only")]
        assert len(gen_calls) == 1
        assert counts.get("generated", 0) == 1

    def test_skipped_item_attributed_to_library_scan_worker(self):
        """Files-panel attribution: a scan-decided skip is labelled 'Library scan'."""
        items = [ProcessableItem(canonical_path="/data/fresh.mkv", server_id="srv-a")]
        mock_pcp = MagicMock(side_effect=lambda **kw: _skip_result(kw["canonical_path"]))

        with patch("media_preview_generator.processing.generator._notify_file_result") as mock_notify:
            _run(scan_config(cpu_threads=2), mock_pcp, items)

        # worker_label is the 4th positional arg to _notify_file_result.
        assert mock_notify.called
        worker_label = mock_notify.call_args.args[3]
        assert worker_label == "Library scan", f"skip should be attributed to 'Library scan', got {worker_label!r}"


class TestScanPhaseAccountingParity:
    def test_mixed_skip_and_generate_counts_every_item(self):
        items = [ProcessableItem(canonical_path=f"/data/skip-{i}.mkv", server_id="srv-a") for i in range(3)] + [
            ProcessableItem(canonical_path=f"/data/gen-{i}.mkv", server_id="srv-a") for i in range(2)
        ]

        def pcp(**kwargs):
            path = kwargs["canonical_path"]
            if kwargs.get("check_only"):
                if "skip-" in path:
                    return _skip_result(path)
                return MagicMock(status=MultiServerStatus.NEEDS_GENERATION, publishers=[])
            return _published_result(path)

        mock_pcp = MagicMock(side_effect=pcp)
        counts = _run(scan_config(cpu_threads=2), mock_pcp, items)

        # 3 skipped + 2 generated, every item accounted for (per-file counts).
        assert counts.get("skipped_bif_exists", 0) == 3
        assert counts.get("generated", 0) == 2


class TestGenerationCapHoldsUnderHighScanConcurrency:
    def test_concurrent_generations_never_exceed_cap(self):
        """The core #243 safety property: even when many items sweep through
        the scan at high concurrency, the number of *simultaneous* generation
        calls never exceeds the generator count (cpu_threads here).
        """
        cap = 2
        n_items = 24
        items = [ProcessableItem(canonical_path=f"/data/x-{i}.mkv", server_id="srv-a") for i in range(n_items)]

        active = 0
        max_active = 0
        lock = threading.Lock()

        def pcp(**kwargs):
            nonlocal active, max_active
            if kwargs.get("check_only"):
                # Every item needs generation → forces them all to contend
                # for the capped permits.
                return MagicMock(status=MultiServerStatus.NEEDS_GENERATION, publishers=[])
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.02)  # hold the permit long enough to overlap
            finally:
                with lock:
                    active -= 1
            return _published_result(kwargs["canonical_path"])

        mock_pcp = MagicMock(side_effect=pcp)
        # scan_workers high so the sweep itself is wide; generation cap = cpu_threads.
        counts = _run(scan_config(cpu_threads=cap, scan_workers=32), mock_pcp, items)

        assert max_active <= cap, (
            f"generation concurrency exceeded the cap: max_active={max_active} > cap={cap}. "
            "The scan phase must not let more than `generators` FFmpeg calls run at once."
        )
        assert counts.get("generated", 0) == n_items
