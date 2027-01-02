"""Jobs that meet on one file, and what a worker does while it waits."""

from __future__ import annotations

import os
import threading
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.marker_types import Candidate, Marker, Source
from media_preview_generator.markers import (
    pipeline,
    pipeline_item,
    pipeline_publish,
)
from media_preview_generator.markers.locks import KeyedLocks
from media_preview_generator.markers.outcomes import (
    PLEX_DB_BUSY,
    FileOutcome,
    ServerStatus,
)
from media_preview_generator.markers.pipeline import check_item, process_item
from media_preview_generator.markers.pipeline_context import LocalDetectorSpec
from media_preview_generator.markers.sources import ratelimit
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.media.ffprobe import MediaProbe
from media_preview_generator.plex_db import locks as locks_mod
from media_preview_generator.plex_db.errors import ItemNotFoundError, PublishError
from media_preview_generator.processing.ffmpeg_exits import CodecNotSupportedError
from media_preview_generator.processing.file_waits import FileMustWait
from media_preview_generator.servers.base import ServerType
from tests.helpers.waiting import wait_for
from tests.markers.fakes import (
    FakeClient,
    ready_publisher,
)
from tests.markers.pipeline_helpers import (
    CHAPTERS_BOTH,
    INTRO_CH,
    INTRO_ONLY,
    NO_DATA,
    TIDB_INTRO,
    T,
    _clients,
    _ctx,
    _item,
    _probe,
    _registry,
    _rows,
    _run,
    _state,
    detector_answer,
    patched_publisher_for,
)


class TestConcurrentJobs:
    def test_two_jobs_on_one_file_never_interleave(self, store, media):
        # Job L waits on a lookup for the old cut while Sonarr replaces the file and webhook job N starts on it.
        # N must queue behind L on the file, so L's answer for the old cut can never overwrite N's for the new one:
        # N's checking stage hands the file to its worker stage without waiting, and that waits for L.
        old_duration, new_duration = 1_321_000, 1_380_000
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        raw = INTRO_ONLY
        n_queued = threading.Event()

        class SpyLock:
            def __init__(self):
                self._lock = threading.Lock()

            def acquire(self, blocking=True, timeout=-1):
                got = self._lock.acquire(blocking, timeout)
                if not got and threading.current_thread().name == "N" and results.get("N_check", 0) is None:
                    n_queued.set()  # N's worker stage is waiting for L
                return got

            def release(self):
                self._lock.release()

        results = {}
        clients = _clients()
        ctx_n = _ctx(store, reg, settings_raw=raw, clients=clients)
        # IntroDB (asked first) and SkipDB agree on each cut, so each cut's answer publishes; SkipDB's lookup is where
        # the file is replaced.

        def introdb_lookup(ids, *, duration_ms, priority, cancel_check=None):
            times = (128_000, 157_000) if duration_ms == old_duration else (186_000, 216_000)
            return LookupResult("ok", (Candidate(T.INTRO, *times, Source.INTRODB),))

        clients["introdb"].lookup = introdb_lookup

        def lookup(ids, *, duration_ms, priority, cancel_check=None, **_):
            if duration_ms == old_duration and "N" not in results:
                with open(media, "wb") as f:
                    f.write(b"y" * 200)
                os.utime(media, ns=(9, 9))

                def job_n_stages():
                    results["N_check"] = check_item(_item(media), ctx=ctx_n)
                    results["N"] = process_item(_item(media), ctx=ctx_n)

                job_n = threading.Thread(target=job_n_stages, name="N")
                results["N"] = None
                results["thread"] = job_n
                job_n.start()
                results["queued"] = n_queued.wait(timeout=10)
                return LookupResult("ok", (Candidate(T.INTRO, 128_000, 157_000, Source.SKIPDB),))
            if duration_ms == old_duration:
                return LookupResult("ok", (Candidate(T.INTRO, 128_000, 157_000, Source.SKIPDB),))
            return LookupResult("ok", (Candidate(T.INTRO, 186_000, 216_000, Source.SKIPDB),))

        clients["skipdb"].lookup = lookup

        def probe(path, *, ffprobe):
            return MediaProbe(new_duration if os.path.getsize(path) == 200 else old_duration, ())

        with (
            patch.object(pipeline_item, "PATH_LOCKS", KeyedLocks(lock_factory=SpyLock)),
            patch.object(pipeline, "probe_media", side_effect=probe),
            patched_publisher_for(side_effect=lambda server, cfg, **kw: plex),
        ):
            ctx_l = _ctx(store, reg, settings_raw=raw, clients=clients)
            out_l = check_item(_item(media), ctx=ctx_l)
            results["thread"].join(timeout=10)
            if out_l is None:
                # L detects the replaced file again; when N's worker took the file first, L's checking stage hands it on
                # too, and L's worker stage runs it after N's.
                out_l = process_item(_item(media), ctx=ctx_l)
            later, _ = _run(_ctx(store, reg, settings_raw=raw, clients=clients), media, {"plex-1": plex})
        assert results["queued"] is True
        assert results["N_check"] is None
        new_intro = Marker(T.INTRO, 186_000, 216_000, ("introdb", "skipdb"))
        rec = store.get_file(media)
        assert (rec.size, rec.mtime_ns, rec.duration_ms) == (200, 9, new_duration)
        assert [(c.start_ms, c.end_ms) for c in store.get_evidence(rec.id) if c.source is Source.SKIPDB] == [
            (186_000, 216_000)
        ]
        assert _state(store, media, "plex-1").markers == (new_intro,)
        assert plex.write.call_args.args[1] == [new_intro]
        assert {out_l.outcome_key, results["N"].outcome_key} <= {
            FileOutcome.PUBLISHED.value,
            FileOutcome.UP_TO_DATE.value,
        }
        assert later.outcome_key == FileOutcome.UP_TO_DATE.value

    @pytest.mark.parametrize(
        ("chapters", "write_effect", "runs_before", "status", "rows_written"),
        [
            (CHAPTERS_BOTH, None, 0, ServerStatus.WRITTEN, ["item", "basis", "file"]),
            (
                CHAPTERS_BOTH,
                [INTRO_CH],  # what the server took
                0,
                ServerStatus.WRITTEN,
                ["item", "basis", "file"],
            ),
            (CHAPTERS_BOTH, None, 1, ServerStatus.UP_TO_DATE, []),
            ((), None, 0, ServerStatus.NONE, []),
            (CHAPTERS_BOTH, ItemNotFoundError("gone"), 0, ServerStatus.WAITING, ["clear basis", "file"]),
            (CHAPTERS_BOTH, PublishError("busy"), 0, ServerStatus.FAILED, ["item", "clear basis", "file"]),
            (CHAPTERS_BOTH, RuntimeError("bug"), 0, ServerStatus.FAILED, ["item", "clear basis", "file"]),
        ],
        ids=[
            "written",
            "written-less-than-decided",
            "up-to-date",
            "nothing-to-show",
            "item-not-found",
            "publish-error",
            "unexpected",
        ],
    )
    def test_the_item_lock_covers_the_item_row_read_the_write_and_the_rows_written_after(
        self, store, media, chapters, write_effect, runs_before, status, rows_written
    ):
        # Versions of one Plex item publish on different threads, each holding only its own path's lock: one version
        # must never read the item row before another's write and record the item after it.
        reg = _registry(media, ServerType.PLEX)
        settings = {"sources": [{"id": "server_markers", "enabled": False}]}
        plex = ready_publisher()
        for _ in range(runs_before):
            _run(_ctx(store, reg, settings_raw=settings), media, {"plex-1": plex}, probe=_probe(chapters))

        def took(*args, **kwargs):
            return plex.answer(write_effect)

        effect = plex.succeed if write_effect is None else took if isinstance(write_effect, list) else write_effect

        class OwnedLock:
            def __init__(self):
                self._lock, self.owner = threading.Lock(), None

            def __enter__(self):
                self._lock.acquire()
                self.owner = threading.get_ident()

            def __exit__(self, *exc):
                self.owner = None
                self._lock.release()

        locks = KeyedLocks(lock_factory=OwnedLock)
        seen = []

        def spied(label, fn):
            def call(*args, **kwargs):
                entry = locks._locks.get(("plex-1", "item-plex-1"))
                seen.append((label, entry is not None and entry[0].owner == threading.get_ident()))
                return fn(*args, **kwargs)

            return call

        labels = {
            "get_item_publish_state": "read item",
            "set_item_publish_state": "item",
            "set_publish_basis": "basis",
            "clear_publish_basis": "clear basis",
            "set_publish_state": "file",
        }
        for name, label in labels.items():
            setattr(store, name, spied(label, getattr(store, name)))

        def write(*args, **kwargs):
            if isinstance(effect, Exception):
                raise effect
            return effect(*args, **kwargs)

        plex.write.side_effect = spied("write", write)
        with patch.object(pipeline_publish, "_ITEM_LOCKS", locks):
            out, _ = _run(_ctx(store, reg, settings_raw=settings), media, {"plex-1": plex}, probe=_probe(chapters))
        assert out.publisher_rows[0]["status"] == status.value
        assert [label for label, _ in seen if label not in ("read item", "write")] == rows_written
        assert seen[0] == ("read item", True)
        assert all(held for _, held in seen), seen
        assert locks._locks == {}

    def test_a_keyed_lock_stays_while_a_waiter_is_queued_so_a_later_arrival_waits_too(self):
        # Holder H, waiter W queued behind it, then T arrives while W holds the lock. Dropping the entry when H leaves
        # would give T a fresh lock and let it in next to W.
        arrived = {name: threading.Event() for name in "HWT"}
        inside = {name: threading.Event() for name in "HWT"}
        leave = {name: threading.Event() for name in "HW"}

        class ArrivalLock:
            def __init__(self):
                self._lock = threading.Lock()

            def __enter__(self):
                arrived[threading.current_thread().name].set()
                self._lock.acquire()

            def __exit__(self, *exc):
                self._lock.release()

        locks = KeyedLocks(lock_factory=ArrivalLock)
        key = ("plex-1", "7")

        def run():
            name = threading.current_thread().name
            with locks.hold(key):
                inside[name].set()
                if name in leave:
                    assert leave[name].wait(10)

        threads = {name: threading.Thread(target=run, name=name) for name in "HWT"}
        threads["H"].start()
        assert inside["H"].wait(10)
        threads["W"].start()
        assert arrived["W"].wait(10)
        assert not inside["W"].is_set() and locks._locks[key][1] == 2

        leave["H"].set()
        assert inside["W"].wait(10)
        threads["H"].join(10)
        assert key in locks._locks and locks._locks[key][1] == 1  # W still holds the entry H's release must not drop

        threads["T"].start()
        assert arrived["T"].wait(10)
        assert not inside["T"].wait(0.2)  # queued behind W, on the same lock
        leave["W"].set()
        assert inside["T"].wait(10)
        for thread in threads.values():
            thread.join(10)
        assert locks._locks == {}

    def test_path_locks_are_released_and_forgotten(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        _run(_ctx(store, reg), media, {"plex-1": ready_publisher()}, probe=_probe(CHAPTERS_BOTH))
        assert pipeline_item.PATH_LOCKS._locks == {}


class TestWorkerStageWaits:
    """A worker holds a GPU or CPU worker previews need: it never sleeps on an online source's pacing, doesn't ask again
    a source the checking stage just found unavailable, and waits only briefly for a busy Plex database when the job
    retries the file. The checking stage holds no worker and keeps its waits."""

    @staticmethod
    def _recording_client(result=NO_DATA):
        client = FakeClient(result)
        caps = []

        def lookup(ids, *, duration_ms, priority, cancel_check=None, **_):
            caps.append(ratelimit.wait_cap())
            client.calls.append({"ids": ids})
            return client.result

        client.lookup = lookup
        return client, caps

    @pytest.mark.parametrize(
        ("stage", "cap"), [("check", None), ("process", pipeline.WORKER_LOOKUP_WAIT_S)], ids=["check", "worker"]
    )
    def test_an_online_lookup_waits_for_a_slot_as_long_as_its_stage_allows(self, store, media, stage, cap):
        reg = _registry(media, ServerType.PLEX)
        client, caps = self._recording_client()
        ctx = _ctx(store, reg, clients={"theintrodb": client}, settings_raw=INTRO_ONLY)
        _run(ctx, media, {"plex-1": ready_publisher()}, stage=stage)
        assert caps == [cap]
        assert ratelimit.wait_cap() is None  # the cap ends with the lookup

    @pytest.mark.parametrize(
        "check_answer",
        [
            LookupResult("unavailable", detail="TheIntroDB HTTP 503"),
            NO_DATA,  # stored: the worker reads it
        ],
        ids=["unavailable", "answered"],
    )
    def test_the_worker_doesnt_ask_again_a_source_the_checking_stage_just_asked(self, store, media, check_answer):
        reg = _registry(media, ServerType.PLEX)
        client, caps = self._recording_client(check_answer)
        detector = MagicMock(return_value=detector_answer())
        spec = LocalDetectorSpec(Source.SEASON_AUDIO, frozenset({T.INTRO}), detector)
        ctx = _ctx(store, reg, clients={"theintrodb": client}, detectors=(spec,), settings_raw=INTRO_ONLY)
        pubs = {"plex-1": ready_publisher()}
        assert _run(ctx, media, pubs)[0] is None  # season audio needs a worker
        client.result = LookupResult("ok", (TIDB_INTRO,))
        out, _ = _run(ctx, media, pubs, stage="process")
        detector.assert_called_once()
        assert len(client.calls) == 1
        assert caps == [None]
        assert out.outcome_key != FileOutcome.FAILED.value

    def test_a_file_the_checking_stage_never_ran_is_looked_up_on_the_worker(self, store, media):
        # Handed on because another job ran the file (the checking stage doesn't wait for it): nothing was asked yet.
        reg = _registry(media, ServerType.PLEX)
        client, caps = self._recording_client()
        ctx = _ctx(store, reg, clients={"theintrodb": client}, settings_raw=INTRO_ONLY)
        with pipeline_item.PATH_LOCKS.hold(media):
            assert _run(ctx, media, {"plex-1": ready_publisher()})[0] is None
        _run(ctx, media, {"plex-1": ready_publisher()}, stage="process")
        assert caps == [pipeline.WORKER_LOOKUP_WAIT_S]

    @pytest.mark.parametrize(
        ("stage", "retried", "expected"),
        [
            ("check", True, None),
            ("check", False, None),
            ("process", True, locks_mod.WORKER_BUSY_TIMEOUT_S),
            # Nothing retries the file soon: a short wait would leave the write to the next run, maybe a week away.
            ("process", False, None),
        ],
        ids=["check-retried", "check", "worker-retried", "worker-not-retried"],
    )
    def test_the_plex_database_wait_is_short_only_on_a_worker_whose_job_retries_a_busy_write(
        self, store, media, stage, retried, expected
    ):
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg)
        ctx.busy_writes_retried = retried
        plex = ready_publisher()
        timeouts = []
        with (
            patch.object(pipeline, "probe_media", return_value=_probe(CHAPTERS_BOTH)),
            patched_publisher_for(
                side_effect=lambda server, cfg, **kw: timeouts.append(kw["db_timeout_s"]) or plex,
            ),
        ):
            out = (check_item if stage == "check" else process_item)(_item(media), ctx=ctx)
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert timeouts == [expected]

    def test_a_file_past_the_jobs_retry_cap_waits_on_a_worker_as_long_as_a_check(self, store, media):
        # The retry takes at most retry_file_cap files a busy database refused: one past it gets no retry soon.
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg)
        ctx.busy_writes_retried = True
        ctx.retry_file_cap = 1
        assert ctx.promise_busy_retry("/media/tv/another.mkv")
        timeouts = []
        with (
            patch.object(pipeline, "probe_media", return_value=_probe(CHAPTERS_BOTH)),
            patched_publisher_for(
                side_effect=lambda server, cfg, **kw: timeouts.append(kw["db_timeout_s"]) or ready_publisher(),
            ),
        ):
            process_item(_item(media), ctx=ctx)
        assert timeouts == [None]
        assert ctx.busy_promised() == {"/media/tv/another.mkv"}  # asking didn't take a promise

    @pytest.mark.parametrize(
        ("stage", "server_type", "busy"),
        [
            ("process", ServerType.PLEX, True),
            ("check", ServerType.PLEX, False),  # the checking stage waits for the other thread's check
            ("process", ServerType.JELLYFIN, False),  # no database lock behind a Jellyfin check
            ("process", ServerType.EMBY, False),  # nor an Emby one: both are plugin HTTP calls
        ],
        ids=["worker-plex", "check-plex", "worker-jellyfin", "worker-emby"],
    )
    def test_a_worker_waits_briefly_for_another_threads_check_of_a_plex_server(
        self, store, media, monkeypatch, stage, server_type, busy
    ):
        # A checking thread's capability check may wait minutes for Plex's busy database; a worker that needs the same
        # server's answer gives up as a busy write does, and the job retries the file.
        monkeypatch.setattr(pipeline_publish, "WORKER_BUSY_TIMEOUT_S", 0.05)
        reg = _registry(media, server_type)
        sid = f"{server_type.value}-1"
        ctx = _ctx(store, reg)
        ctx.busy_writes_retried = True
        other_check = ctx._capability_locks.setdefault(sid, threading.Lock())
        other_check.acquire()
        # A worker that gives up stays held out for the whole run, so a slow runner can't reach the lock after a timed
        # release. The others wait for the lock, so they need the other thread's check to end.
        release = None if busy else threading.Timer(0.2, other_check.release)
        if release:
            release.start()
        try:
            out, _ = _run(ctx, media, {sid: ready_publisher()}, stage=stage, probe=_probe(CHAPTERS_BOTH))
        finally:
            if release:
                release.join(5)
            elif other_check.locked():
                other_check.release()
        row = _rows(out)[sid]
        if busy:
            assert (row["status"], row["reason_code"]) == (ServerStatus.FAILED.value, PLEX_DB_BUSY)
            assert "this job tries again in a few minutes" in row["message"]
        else:
            assert row["status"] == ServerStatus.WRITTEN.value

    def test_a_cancel_during_the_workers_wait_for_another_threads_check_is_no_busy_database(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg)
        ctx.busy_writes_retried = True
        cancelled = threading.Event()

        class OtherThreadsCheck:
            def acquire(self, blocking=True, timeout=-1):
                cancelled.set()  # the job is cancelled while this worker waits for the other thread's check
                return False

        ctx._capability_locks["plex-1"] = OtherThreadsCheck()
        out, _ = _run(
            ctx,
            media,
            {"plex-1": ready_publisher()},
            stage="process",
            probe=_probe(CHAPTERS_BOTH),
            cancel_check=cancelled.is_set,
        )
        row = _rows(out)["plex-1"]
        assert (row["status"], row["message"]) == (ServerStatus.FAILED.value, locks_mod.WAIT_CANCELLED)
        assert "reason_code" not in row  # nothing to retry


class TestFileRunLockStages:
    """Another job may run a file for minutes. The checking stage never waits for it: the item goes to a worker, as a
    preview check hands on what it can't finish. A worker hands it back to its job for another job's worker run, and
    waits in place for anything shorter."""

    class SpyLock:
        def __init__(self):
            self._lock = threading.Lock()
            self.timeouts = []

        def acquire(self, blocking=True, timeout=-1):
            self.timeouts.append(timeout)
            return self._lock.acquire(blocking, timeout)

        def release(self):
            self._lock.release()

        def __enter__(self):
            self.acquire()

        def __exit__(self, *exc):
            self.release()

    def test_the_checking_stage_hands_a_file_another_job_runs_to_a_worker_without_waiting(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        spies = []
        locks = KeyedLocks(lock_factory=lambda: spies.append(self.SpyLock()) or spies[-1])
        plex = ready_publisher()
        with patch.object(pipeline_item, "PATH_LOCKS", locks), locks.hold(media):
            out, probe = _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert out is None
        assert spies[0].timeouts == [-1, 0]  # the other job's hold, then one attempt that doesn't wait
        probe.assert_not_called()
        plex.write.assert_not_called()
        assert store.get_file(media) is None

    WAITING_LINE = (
        "another job is detecting this file's markers. This job checks it again when that one is done; "
        "the worker takes other files meanwhile"
    )

    @staticmethod
    def _lines(caplog, text):
        return [r.getMessage() for r in caplog.records if text in r.getMessage()]

    @staticmethod
    def _waiting_on(media):
        entry = pipeline_item.PATH_LOCKS._locks.get(media)
        return entry is not None and entry[1] >= 2  # the holder and the waiter

    def _in_thread(self, ctx, media, publishers, **kwargs):
        """A worker stage on its own thread; returns what it came to (filled in) and the thread."""
        out: list = []

        def run():
            out.append(_run(ctx, media, publishers, stage="process", probe=_probe(CHAPTERS_BOTH), **kwargs)[0])

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return out, thread

    WORKERS = [{}, {"gpu_worker": True, "gpu": "NVIDIA", "gpu_device_path": "cuda:0"}, {"gpu_worker": True}]
    WORKER_IDS = ["cpu-worker", "gpu-worker", "cpu-rerun"]

    @pytest.mark.parametrize("worker", WORKERS, ids=WORKER_IDS)
    def test_a_worker_waits_in_place_for_a_holder_that_is_no_worker_run(self, store, media, loguru_caplog, worker):
        # Another job's checking stage, a save in the Inspector and the missing-file checks hold the file briefly.
        # Giving the file back for one of them lets two jobs turn each other away forever.
        ctx = _ctx(store, _registry(media, ServerType.PLEX))
        with pipeline_item.PATH_LOCKS.hold(media):
            out, thread = self._in_thread(ctx, media, {"plex-1": ready_publisher()}, **worker)
            wait_for(lambda: self._waiting_on(media), timeout=5)
            thread.join(0.3)
            assert thread.is_alive() and out == []
        thread.join(10)
        assert out[0].outcome_key == FileOutcome.PUBLISHED.value
        assert not self._lines(loguru_caplog, self.WAITING_LINE)
        assert pipeline_item.PATH_LOCKS._locks == {}

    HELD_LINE = "another job is checking this file. This worker waits until it is done"

    @pytest.fixture
    def short_long_wait(self, monkeypatch):
        """A wait is long after 50 ms, and asked about every 10 ms."""
        monkeypatch.setattr(pipeline_item, "_PATH_LOCK_SLICE_S", 0.01)
        monkeypatch.setattr(pipeline_item, "_LONG_WAIT_S", 0.05)

    def test_a_long_wait_in_place_is_said_once_per_run_of_the_file(self, store, media, loguru_caplog, short_long_wait):
        # The run's GPU attempt and its CPU rerun each meet a holder; the next run of the file says it again.
        def detect(rec, *, gpu, **kwargs):
            if gpu is not None:
                raise CodecNotSupportedError("the GPU can't decode this")
            return detector_answer()

        spec = LocalDetectorSpec(Source.CREDITS_TEXT, frozenset({T.CREDITS}), detect)
        ctx = _ctx(store, _registry(media, ServerType.PLEX), detectors=(spec,))

        def behind_a_holder(**kwargs):
            failed: list = []

            def run():
                try:
                    _run(ctx, media, {"plex-1": ready_publisher()}, stage="process", gpu_worker=True, **kwargs)
                except CodecNotSupportedError as exc:
                    failed.append(exc)

            thread = threading.Thread(target=run, daemon=True)
            with pipeline_item.PATH_LOCKS.hold(media):
                thread.start()
                wait_for(lambda: self._waiting_on(media), timeout=5)
                thread.join(0.3)  # many slices past the threshold
                assert thread.is_alive()
            thread.join(10)
            assert not thread.is_alive()
            return failed

        assert behind_a_holder(gpu="NVIDIA", gpu_device_path="cuda:0")
        assert behind_a_holder() == []
        line = f"Rick and Morty (2013) S01E01 · {self.HELD_LINE}"
        assert self._lines(loguru_caplog, self.HELD_LINE) == [line]
        assert behind_a_holder() == []
        assert self._lines(loguru_caplog, self.HELD_LINE) == [line, line]

    def test_a_short_wait_in_place_says_nothing(self, store, media, loguru_caplog, monkeypatch):
        monkeypatch.setattr(pipeline_item, "_PATH_LOCK_SLICE_S", 0.01)  # many slices, all short of the threshold
        with pipeline_item.PATH_LOCKS.hold(media):
            out, thread = self._in_thread(
                _ctx(store, _registry(media, ServerType.PLEX)), media, {"plex-1": ready_publisher()}
            )
            wait_for(lambda: self._waiting_on(media), timeout=5)
            thread.join(0.15)
            assert thread.is_alive()
        thread.join(10)
        assert out[0].outcome_key == FileOutcome.PUBLISHED.value
        assert not self._lines(loguru_caplog, self.HELD_LINE)

    def test_a_cancel_ends_the_wait_for_a_holder_that_is_no_worker_run(self, store, media):
        plex = ready_publisher()
        cancelled = threading.Event()
        with pipeline_item.PATH_LOCKS.hold(media):
            out, thread = self._in_thread(
                _ctx(store, _registry(media, ServerType.PLEX)),
                media,
                {"plex-1": plex},
                cancel_check=cancelled.is_set,
            )
            wait_for(lambda: self._waiting_on(media), timeout=5)
            cancelled.set()
            thread.join(10)
            assert not thread.is_alive()
        assert (out[0].outcome_key, out[0].message) == (FileOutcome.FAILED.value, "cancelled by user")
        plex.write.assert_not_called()
        assert pipeline_item.PATH_LOCKS._locks == {}

    @pytest.mark.parametrize("frozen", [False, True], ids=["holder-running", "holder-frozen"])
    @pytest.mark.parametrize(
        "worker",
        WORKERS,
        ids=WORKER_IDS,
    )
    def test_a_worker_hands_back_a_file_another_jobs_worker_is_running(self, store, media, worker, frozen):
        # The holder is a real worker run, stopped in its read of the file.
        reg = _registry(media, ServerType.PLEX)
        entered, release = threading.Event(), threading.Event()

        def blocking_detector(rec, **kwargs):
            entered.set()
            assert release.wait(20)
            return detector_answer()

        spec = LocalDetectorSpec(Source.CREDITS_TEXT, frozenset({T.CREDITS}), blocking_detector)
        holder = _ctx(store, reg, detectors=(spec,))
        holder.freeze_check = lambda: frozen
        waiter = _ctx(store, reg)
        waiter.busy_writes_retried = True
        plex = ready_publisher()
        with (
            patch.object(pipeline, "probe_media", return_value=_probe()),
            patched_publisher_for(side_effect=lambda server, cfg, **kw: plex),
        ):
            thread = threading.Thread(target=process_item, args=(_item(media),), kwargs={"ctx": holder}, daemon=True)
            thread.start()
            try:
                assert entered.wait(5)
                writes, record = plex.write.call_count, store.get_file(media)
                with pytest.raises(FileMustWait) as raised:
                    process_item(_item(media), ctx=waiter, **worker)
                wait = raised.value
                assert (wait.waits_for, wait.resume) == ("another job", None)
                assert wait.ready() is False
                assert check_item(_item(media), ctx=waiter) is None
                assert (plex.write.call_count, store.get_file(media)) == (writes, record)
                assert waiter.busy_promised() == set()
            finally:
                release.set()
                thread.join(10)
        assert wait.ready() is True
        assert pipeline_item.PATH_LOCKS._locks == pipeline_item.WORKER_RUNS._locks == {}

    def test_the_waiting_line_is_said_once_per_run_of_a_file(self, store, media, loguru_caplog):
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg)
        with pipeline_item.WORKER_RUNS.hold(media):
            for _ in range(2):
                with pytest.raises(FileMustWait):
                    _run(ctx, media, {"plex-1": ready_publisher()}, stage="process")
        assert len(self._lines(loguru_caplog, self.WAITING_LINE)) == 1
        _run(ctx, media, {"plex-1": ready_publisher()}, stage="process", probe=_probe(CHAPTERS_BOTH))
        with pipeline_item.WORKER_RUNS.hold(media):
            with pytest.raises(FileMustWait):
                _run(ctx, media, {"plex-1": ready_publisher()}, stage="process")
        assert len(self._lines(loguru_caplog, self.WAITING_LINE)) == 2

    def test_a_cancel_as_the_worker_finds_the_file_taken_ends_it_without_waiting(self, store, media, loguru_caplog):
        reg = _registry(media, ServerType.PLEX)
        answers = iter([False])  # not cancelled when the run starts, cancelled from the look at the lock on
        with pipeline_item.WORKER_RUNS.hold(media):
            out, probe = _run(
                _ctx(store, reg),
                media,
                {"plex-1": ready_publisher()},
                stage="process",
                cancel_check=lambda: next(answers, True),
            )
        assert (out.outcome_key, out.message) == (FileOutcome.FAILED.value, "cancelled by user")
        probe.assert_not_called()
        assert not self._lines(loguru_caplog, self.WAITING_LINE)
