"""Online lookups, and what a spent budget or a refusal does to a file and its job."""

from __future__ import annotations

import dataclasses
import os
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.markers import (
    pipeline_facts,
    pipeline_item,
    pipeline_lookups,
)
from media_preview_generator.markers.models import Candidate, MediaIds, Source
from media_preview_generator.markers.outcomes import (
    FileOutcome,
)
from media_preview_generator.markers.pipeline_context import LocalDetectorSpec
from media_preview_generator.markers.sources.online import LookupResult, Refusal
from media_preview_generator.processing.ffmpeg_exits import CodecNotSupportedError
from media_preview_generator.servers.base import PHOTO_LIBRARY_KIND, ServerType
from tests.markers.fakes import (
    FakeClient,
    ready_publisher,
)
from tests.markers.pipeline_helpers import (
    DUR,
    INTRO_ONLY,
    NO_DATA,
    TIDB_INTRO,
    T,
    _clients,
    _ctx,
    _item,
    _probe,
    _registry,
    _run,
    another_episode,
    detector_answer,
    short_path_lock_slice,  # noqa: F401 - fixtures
)


class TestOnlineLookups:
    @pytest.mark.parametrize(
        ("first", "later", "force", "queried_again"),
        [
            (LookupResult("unavailable", detail="blocked"), timedelta(0), False, True),
            (LookupResult("not_applicable"), timedelta(0), False, True),
            (NO_DATA, timedelta(days=1), False, False),
            (NO_DATA, timedelta(days=14), False, False),
            (NO_DATA, timedelta(days=28, seconds=1), False, True),
            (NO_DATA, timedelta(days=1), True, True),
            (LookupResult("ok", (TIDB_INTRO,)), timedelta(days=30), False, False),
            (LookupResult("ok", (TIDB_INTRO,)), timedelta(0), True, True),
        ],
        ids=[
            "unavailable",
            "not-applicable",
            "no-data-1d",
            "no-data-14d",
            "no-data-after-28d",
            "no-data-force",
            "ok-30d",
            "ok-force",
        ],
    )
    def test_lookup_caching_matrix(self, clocked_store, media, first, later, force, queried_again):
        store, clock = clocked_store
        reg = _registry(media, ServerType.PLEX)
        client = FakeClient(first)
        clients = {"theintrodb": client, "introdb": FakeClient(NO_DATA), "skipdb": FakeClient(NO_DATA)}
        _run(
            _ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY, now=clock), media, {"plex-1": ready_publisher()}
        )
        stored = store.evidence_fetched_at(store.get_file(media).id, Source.THEINTRODB)
        assert (stored is not None) == (first.status in ("ok", "no_data"))
        clock.now += later
        ctx = _ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY, now=clock, force=force)
        _run(ctx, media, {"plex-1": ready_publisher()})
        assert len(client.calls) == (2 if queried_again else 1)

    def test_no_entry_reasks_spread_over_two_weeks(self):
        # A first run stores thousands of "no entry" answers in a day; consecutive files come due on different days.
        ages = [pipeline_lookups.no_data_retry(file_id) for file_id in range(1, 16)]
        assert len(set(ages)) == 15
        assert min(ages) == timedelta(days=14)
        assert max(ages) == timedelta(days=28)

    def test_unavailable_answer_keeps_earlier_evidence(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        client = FakeClient(LookupResult("ok", (TIDB_INTRO,)))
        clients = _clients(skipdb=LookupResult("ok", (Candidate(T.INTRO, 129_000, 157_800, Source.SKIPDB),)))
        clients["theintrodb"] = client
        plex = ready_publisher()
        _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY), media, {"plex-1": plex})
        client.result = LookupResult("unavailable", detail="TheIntroDB HTTP 503")
        out, _ = _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY, force=True), media, {"plex-1": plex})
        assert len(client.calls) == 2
        assert Source.THEINTRODB in {c.source for c in store.get_evidence(store.get_file(media).id)}
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value

    @pytest.mark.parametrize(
        "broken",
        [LookupResult("unavailable", detail="TheIntroDB HTTP 503"), LookupResult("mystery"), RuntimeError("bug")],
        ids=["unavailable", "unknown-status", "exception"],
    )
    def test_a_failing_source_is_not_stored_and_later_sources_still_decide(self, store, media, broken):
        reg = _registry(media, ServerType.PLEX)
        clients = _clients(
            introdb=LookupResult("ok", (Candidate(T.INTRO, 128_000, 157_000, Source.INTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.INTRO, 129_000, 157_800, Source.SKIPDB),)),
        )
        if isinstance(broken, Exception):
            clients["theintrodb"].lookup = MagicMock(side_effect=broken)
        else:
            clients["theintrodb"].result = broken
        plex = ready_publisher()
        out, _ = _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY), media, {"plex-1": plex})
        assert store.evidence_fetched_at(store.get_file(media).id, Source.THEINTRODB) is None
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_enabled_source_without_a_client_is_skipped(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        clients = _clients()
        del clients["theintrodb"]
        out, _ = _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY), media, {"plex-1": ready_publisher()})
        assert len(clients["introdb"].calls) == 1 and out.outcome_key == FileOutcome.NO_MARKERS.value

    def test_ids_are_fetched_from_a_server_at_most_once_per_file(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        publishers = {"plex-1": ready_publisher(), "jellyfin-1": ready_publisher("jellyfin_bridge")}
        _run(_ctx(store, reg), media, publishers)
        assert reg.get("plex-1").get_external_ids.call_count == 1
        assert reg.get("jellyfin-1").get_external_ids.call_count == 1  # plex had nothing, so jellyfin was asked
        reg.get("plex-1").resolve_remote_path_to_item_id.assert_called_once_with(media, library_ids=["1"])

    @pytest.mark.parametrize("hints", [{}, {"plex-1": "photo-copy"}], ids=["no-hint", "photo-librarys-hint"])
    def test_a_photo_librarys_copy_of_the_file_is_never_the_item(self, store, media, hints):
        reg = _registry(media, ServerType.PLEX)
        cfg = reg.get_config("plex-1")
        movies = cfg.libraries[0]
        cfg.libraries.insert(0, dataclasses.replace(movies, id="9", name="Phone", kind=PHOTO_LIBRARY_KIND))
        item = _item(media, hints)
        (owner,) = pipeline_facts.owners_of_item(item, _ctx(store, reg))
        owner.server.resolve_remote_path_to_item_id.return_value = "movie-item"

        assert pipeline_item.ItemServers(item, [owner]).item_id(owner) == "movie-item"
        owner.server.resolve_remote_path_to_item_id.assert_called_once_with(media, library_ids=[movies.id])

    def test_lookups_use_the_job_priority_at_the_time_of_the_lookup(self, store, media):
        other = another_episode(media)
        reg = _registry(media, ServerType.PLEX)
        live = {"priority": 3}
        clients = _clients()
        ctx = _ctx(store, reg, clients=clients)
        ctx.priority = lambda: live["priority"]
        _run(ctx, media, {"plex-1": ready_publisher()})
        live["priority"] = 2  # the user raised the backfill to Normal
        _run(ctx, other, {"plex-1": ready_publisher()})
        assert [c["priority"] for c in clients["theintrodb"].calls] == [3, 2]

    def test_cancel_during_a_lookup_stops_before_the_next_source_and_publishing(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        cancelled = threading.Event()
        clients = _clients()

        def lookup(ids, *, duration_ms, priority, cancel_check=None, **_):
            cancelled.set()
            return LookupResult("unavailable", detail="TheIntroDB cancelled")

        clients["theintrodb"].lookup = lookup
        plex = ready_publisher()
        out, _ = _run(_ctx(store, reg, clients=clients), media, {"plex-1": plex}, cancel_check=cancelled.is_set)
        assert out.outcome_key == FileOutcome.FAILED.value and "cancel" in out.message
        assert clients["introdb"].calls == [] and clients["skipdb"].calls == []
        plex.write.assert_not_called()


# TheIntroDB's daily reserve, spent by other jobs, refuses this file's lookup exactly like a real
# SourceLimiter.acquire() would.
TIDB_BUDGET_EXHAUSTED = LookupResult("unavailable", detail="TheIntroDB budget_exhausted", reason=Refusal.BUDGET)


# Several episodes of one season without the season chapter step, which would run the real ffprobe on the siblings.
NO_CHAPTERS = {
    "sources": [{"id": "chapters", "enabled": False}, {"id": "theintrodb", "enabled": True}],
    "detect": {"intro": True, "credits": False},
}


SKIPDB_BUDGET_EXHAUSTED = LookupResult("unavailable", detail="SkipDB budget_exhausted", reason=Refusal.BUDGET)


INTRODB_BUDGET_EXHAUSTED = LookupResult("unavailable", detail="IntroDB budget_exhausted", reason=Refusal.BUDGET)


class TestBudgetExhaustedFileNote:
    def test_note_appears_when_the_result_could_still_change(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        clients = _clients(theintrodb=TIDB_BUDGET_EXHAUSTED)
        out, _ = _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY), media, {"plex-1": ready_publisher()})
        assert out.message.endswith("; TheIntroDB not checked (daily limit reached)")

    def test_note_omitted_once_other_sources_already_decided_it(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        raw = {
            "sources": [
                {"id": "theintrodb", "enabled": True},
                {"id": "introdb", "enabled": True},
                {"id": "skipdb", "enabled": True},
            ],
            "detect": {"intro": True, "credits": False},
        }
        clients = _clients(
            theintrodb=TIDB_BUDGET_EXHAUSTED,
            introdb=LookupResult("ok", (Candidate(T.INTRO, 128_000, 157_000, Source.INTRODB),)),
            skipdb=LookupResult("ok", (Candidate(T.INTRO, 129_000, 157_800, Source.SKIPDB),)),
        )
        out, _ = _run(_ctx(store, reg, clients=clients, settings_raw=raw), media, {"plex-1": ready_publisher()})
        assert "not checked" not in out.message
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_note_omitted_when_nothing_ran_out(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        out, _ = _run(_ctx(store, reg, settings_raw=INTRO_ONLY), media, {"plex-1": ready_publisher()})
        assert "not checked" not in out.message

    def test_no_answer_is_stored_so_the_next_run_asks_theintrodb_again(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        client = FakeClient(TIDB_BUDGET_EXHAUSTED)
        clients = _clients(theintrodb=TIDB_BUDGET_EXHAUSTED)
        clients["theintrodb"] = client
        _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY), media, {"plex-1": ready_publisher()})
        assert store.evidence_fetched_at(store.get_file(media).id, Source.THEINTRODB) is None
        assert len(client.calls) == 1
        client.result = LookupResult("ok", (TIDB_INTRO,))
        _run(_ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY), media, {"plex-1": ready_publisher()})
        assert len(client.calls) == 2  # nothing stored last time, so a normal run asks again (no retry needed)
        assert store.evidence_fetched_at(store.get_file(media).id, Source.THEINTRODB) is not None


class TestBudgetExhaustedJobWarning:
    def test_no_warning_when_nothing_ran_out(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg, settings_raw=INTRO_ONLY)  # default clients answer no_data, never budget_exhausted
        _run(ctx, media, {"plex-1": ready_publisher()})
        assert pipeline_lookups.budget_exhausted_warnings(ctx) == []

    def test_singular_wording_for_one_file(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        clients = _clients(theintrodb=TIDB_BUDGET_EXHAUSTED)
        ctx = _ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY)
        _run(ctx, media, {"plex-1": ready_publisher()})
        assert pipeline_lookups.budget_exhausted_warnings(ctx) == [
            "TheIntroDB's daily lookup limit was reached: 1 file was checked without it. "
            "Run an Intro & Credits job again after it resets, or let its schedule do it "
            "(or add a TheIntroDB API key for a higher limit)."
        ]

    def test_counts_every_file_this_job_across_calls(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        other1, other2 = another_episode(media), another_episode(media, 3)
        clients = _clients(theintrodb=TIDB_BUDGET_EXHAUSTED)
        ctx = _ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY)
        for p in (media, other1, other2):
            _run(ctx, p, {"plex-1": ready_publisher()})
        assert pipeline_lookups.budget_exhausted_warnings(ctx) == [
            "TheIntroDB's daily lookup limit was reached: 3 files were checked without it. "
            "Run an Intro & Credits job again after it resets, or let its schedule do it "
            "(or add a TheIntroDB API key for a higher limit)."
        ]

    @pytest.mark.parametrize(
        ("reset", "expected"),
        [
            (datetime(2026, 12, 11, 14, 32, tzinfo=UTC), "after it resets at 2026-12-11 14:32 UTC"),
            (None, "after it resets"),
        ],
    )
    def test_budget_warning_names_the_reset_time_when_known(self, store, media, reset, expected):
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg, clients=_clients(theintrodb=TIDB_BUDGET_EXHAUSTED), settings_raw=INTRO_ONLY)
        _run(ctx, media, {"plex-1": ready_publisher()})
        with patch.object(pipeline_lookups, "get_limiter", return_value=MagicMock(resets_at=lambda: reset)):
            warning = pipeline_lookups.budget_exhausted_warnings(ctx)[0]
        assert f"job again {expected}, or let its schedule do it (or add a TheIntroDB API key" in warning

    def test_a_file_detected_again_after_it_changed_counts_once(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        client = FakeClient(TIDB_BUDGET_EXHAUSTED)
        ctx = _ctx(store, reg, clients={"theintrodb": client}, settings_raw=INTRO_ONLY)
        probes = []

        def probe(path, *, ffprobe):
            probes.append(path)
            if len(probes) == 1:
                os.utime(path, ns=(7, 7))  # replaced while its chapters were read: detected again from scratch
            return _probe()

        out, _ = _run(ctx, media, {"plex-1": ready_publisher()}, probe_effect=probe)
        assert len(probes) == 2 and len(client.calls) == 2
        assert out.outcome_key == FileOutcome.NO_MARKERS.value
        assert pipeline_lookups.budget_exhausted_warnings(ctx)[0].startswith(
            "TheIntroDB's daily lookup limit was reached: 1 file was checked without it."
        )

    def test_names_each_source_that_ran_out_and_only_theintrodb_gets_the_key_hint(self, store, media):
        # All three online sources in the same job: only TheIntroDB has a key concept, so IntroDB and SkipDB (which
        # take the identical no-hint branch) are both covered rather than assuming one stands in for the other.
        reg = _registry(media, ServerType.PLEX)
        raw = {
            "sources": [
                {"id": "theintrodb", "enabled": True},
                {"id": "skipdb", "enabled": True},
                {"id": "introdb", "enabled": True},
            ],
            "detect": {"intro": True, "credits": False},
        }
        clients = _clients(
            theintrodb=TIDB_BUDGET_EXHAUSTED, skipdb=SKIPDB_BUDGET_EXHAUSTED, introdb=INTRODB_BUDGET_EXHAUSTED
        )
        ctx = _ctx(store, reg, clients=clients, settings_raw=raw)
        _run(ctx, media, {"plex-1": ready_publisher()})
        warnings = pipeline_lookups.budget_exhausted_warnings(ctx)
        assert len(warnings) == 3
        # Sorted by name: IntroDB, SkipDB, TheIntroDB.
        assert warnings[0].startswith("IntroDB's daily lookup limit was reached: 1 file")
        assert "API key" not in warnings[0]
        assert warnings[1].startswith("SkipDB's daily lookup limit was reached: 1 file")
        assert "API key" not in warnings[1]
        assert warnings[0].endswith("Run an Intro & Credits job again after it resets, or let its schedule do it.")
        assert warnings[1].endswith("Run an Intro & Credits job again after it resets, or let its schedule do it.")
        assert warnings[2].startswith("TheIntroDB's daily lookup limit was reached: 1 file")
        assert "add a TheIntroDB API key for a higher limit" in warnings[2]

    @pytest.mark.parametrize(
        ("detail", "reason"),
        [
            ("TheIntroDB rejected the API key (HTTP 401)", Refusal.KEY_REFUSED),
            ("TheIntroDB rejected the API key (HTTP 403)", Refusal.ACCOUNT_LOCKED),
            ("TheIntroDB requires an API key (HTTP 401)", Refusal.KEY_REFUSED),
            ("TheIntroDB API key contains invalid characters", Refusal.KEY_REFUSED),
        ],
    )
    def test_a_refused_key_gives_one_job_warning_for_every_file(self, store, media, detail, reason):
        reg = _registry(media, ServerType.PLEX)
        others = [another_episode(media, n) for n in (2, 3)]
        clients = _clients(theintrodb=LookupResult("unavailable", detail=detail, reason=reason))
        ctx = _ctx(store, reg, clients=clients, settings_raw=NO_CHAPTERS)
        for p in (media, *others):
            _run(ctx, p, {"plex-1": ready_publisher()})
        assert pipeline_lookups.budget_exhausted_warnings(ctx) == [
            f"{detail}: 3 files were checked without it. Check the TheIntroDB API key in Settings → Intro & Credits."
        ]

    @pytest.mark.parametrize(
        ("detail", "reason"),
        [
            ("TheIntroDB HTTP 500", None),
            ("TheIntroDB network error: ConnectTimeout", None),
            ("TheIntroDB HTTP 429", Refusal.RATE_LIMITED),
            ("TheIntroDB blocked", Refusal.BLOCKED),
        ],
    )
    def test_other_unavailable_answers_give_no_job_warning(self, store, media, detail, reason):
        reg = _registry(media, ServerType.PLEX)
        answer = LookupResult("unavailable", detail=detail, reason=reason)
        ctx = _ctx(store, reg, clients=_clients(theintrodb=answer))
        _run(ctx, media, {"plex-1": ready_publisher()})
        assert pipeline_lookups.budget_exhausted_warnings(ctx) == []

    def test_a_refused_key_and_a_used_up_budget_each_get_their_line(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        clients = _clients(
            theintrodb=LookupResult(
                "unavailable", detail="TheIntroDB rejected the API key (HTTP 401)", reason=Refusal.KEY_REFUSED
            ),
            skipdb=SKIPDB_BUDGET_EXHAUSTED,
        )
        ctx = _ctx(store, reg, clients=clients)
        _run(ctx, media, {"plex-1": ready_publisher()})
        warnings = pipeline_lookups.budget_exhausted_warnings(ctx)
        assert [w.split(":")[0] for w in warnings] == [
            "SkipDB's daily lookup limit was reached",
            "TheIntroDB rejected the API key (HTTP 401)",
        ]

    def test_warns_once_per_job_per_source_not_per_file(self, store, media, loguru_caplog):
        reg = _registry(media, ServerType.PLEX)
        other = another_episode(media)
        clients = _clients(theintrodb=TIDB_BUDGET_EXHAUSTED)
        ctx = _ctx(store, reg, clients=clients, settings_raw=INTRO_ONLY)
        for p in (media, other):
            _run(ctx, p, {"plex-1": ready_publisher()})
        budget_lines = [r for r in loguru_caplog.records if "daily lookup budget ran out" in r.getMessage()]
        assert len(budget_lines) == 1
        assert budget_lines[0].levelname == "WARNING"
        assert "TheIntroDB" in budget_lines[0].getMessage()


KEY_REJECTED = LookupResult(
    "unavailable", detail="TheIntroDB rejected the API key (HTTP 401)", reason=Refusal.KEY_REFUSED
)


class TestJobWideRefusalsAcrossStages:
    """A file a source refused for the whole job (daily budget, API key) is counted once, by the stage that finishes
    the file, whichever stage asked: forced or not, handed from the checking thread to a worker, or rerun on the CPU
    after a GPU error."""

    @staticmethod
    def _job(store, media, refused, *, force):
        reg = _registry(media, ServerType.PLEX)
        detector = MagicMock(return_value=detector_answer())
        spec = LocalDetectorSpec(Source.SEASON_AUDIO, frozenset({T.INTRO}), detector)
        if force:  # an earlier normal run stored TheIntroDB's answer, so a forced worker stage doesn't ask it again
            answered = _clients(theintrodb=LookupResult("ok", (TIDB_INTRO,)))
            _run(
                _ctx(store, reg, clients=answered, detectors=(spec,), settings_raw=INTRO_ONLY),
                media,
                {"plex-1": ready_publisher()},
                stage="process",
            )
        client = FakeClient(refused)
        ctx = _ctx(store, reg, clients={"theintrodb": client}, detectors=(spec,), settings_raw=INTRO_ONLY, force=force)
        return ctx, client, detector

    @staticmethod
    def _counted_once(ctx, out, refused):
        (warning,) = pipeline_lookups.budget_exhausted_warnings(ctx)
        assert "1 file was checked without it" in warning
        if refused is TIDB_BUDGET_EXHAUSTED:
            assert warning.startswith("TheIntroDB's daily lookup limit was reached")
            assert out.message.endswith("; TheIntroDB not checked (daily limit reached)")
        else:
            assert warning.startswith(refused.detail)

    @pytest.mark.parametrize("refused", [TIDB_BUDGET_EXHAUSTED, KEY_REJECTED], ids=["budget", "key"])
    @pytest.mark.parametrize("force", [False, True], ids=["normal", "forced"])
    def test_a_file_handed_to_a_worker(self, store, media, refused, force):
        ctx, client, _ = self._job(store, media, refused, force=force)
        assert _run(ctx, media, {"plex-1": ready_publisher()})[0] is None
        out, _ = _run(ctx, media, {"plex-1": ready_publisher()}, stage="process")
        self._counted_once(ctx, out, refused)
        # A forced run asks each source once; a normal one asks again where nothing is stored.
        assert len(client.calls) == (1 if force else 2)
        assert ctx._pending_skips == {}

    @pytest.mark.parametrize("refused", [TIDB_BUDGET_EXHAUSTED, KEY_REJECTED], ids=["budget", "key"])
    @pytest.mark.parametrize("force", [False, True], ids=["normal", "forced"])
    def test_a_file_rerun_on_the_cpu_after_a_gpu_error(self, store, media, refused, force):
        ctx, client, detector = self._job(store, media, refused, force=force)
        detector.side_effect = [
            CodecNotSupportedError("the GPU read no frames in that part of the file"),
            detector_answer(),
        ]
        assert _run(ctx, media, {"plex-1": ready_publisher()})[0] is None
        with pytest.raises(CodecNotSupportedError):
            _run(ctx, media, {"plex-1": ready_publisher()}, stage="process", gpu="NVIDIA", gpu_device_path="cuda:0")
        assert pipeline_lookups.budget_exhausted_warnings(ctx) == []  # not finished yet
        out, _ = _run(ctx, media, {"plex-1": ready_publisher()}, stage="process")
        self._counted_once(ctx, out, refused)
        assert len(client.calls) == (1 if force else 3)
        assert ctx._pending_skips == {}

    @pytest.mark.parametrize("force", [False, True], ids=["normal", "forced"])
    def test_a_worker_stage_that_gets_an_answer_is_not_counted(self, store, media, force):
        # The budget reset (the day rolled) between the stages. A forced worker stage doesn't ask again, so there the
        # refusal it was handed stands.
        ctx, client, _ = self._job(store, media, TIDB_BUDGET_EXHAUSTED, force=force)
        assert _run(ctx, media, {"plex-1": ready_publisher()})[0] is None
        client.result = LookupResult("ok", (TIDB_INTRO,))
        out, _ = _run(ctx, media, {"plex-1": ready_publisher()}, stage="process")
        assert len(pipeline_lookups.budget_exhausted_warnings(ctx)) == (1 if force else 0)
        assert ("not checked" in out.message) is force

    def test_a_file_that_kept_changing_leaves_nothing_behind(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg, clients={"theintrodb": FakeClient(TIDB_BUDGET_EXHAUSTED)}, settings_raw=INTRO_ONLY)
        ticks = iter(range(1, 100))

        def probe(path, *, ffprobe):
            os.utime(path, ns=(next(ticks), next(ticks)))  # replaced on every attempt
            return _probe()

        out, _ = _run(ctx, media, {"plex-1": ready_publisher()}, probe_effect=probe)
        assert out.outcome_key == FileOutcome.FAILED.value and "kept changing" in out.message
        assert ctx._pending_skips == {} and pipeline_lookups.budget_exhausted_warnings(ctx) == []


class TestRealTheIntroDbRefusals:
    """The job warning recognises the refusals the real TheIntroDB client writes, not strings copied into a test."""

    @pytest.mark.parametrize(
        ("key", "status"),
        [("tidb-key-123", 401), ("tidb-key-123", 403), ("", 401), ("tidb-key" + chr(0x200B), None)],
        ids=["rejected-401", "rejected-403", "key-required", "key-unsendable"],
    )
    def test_one_job_warning_for_every_file(self, store, media, key, status):
        from media_preview_generator.markers.sources.ratelimit import Acquire, SourceLimiter
        from media_preview_generator.markers.sources.theintrodb import TheIntroDbClient

        limiter = MagicMock(spec=SourceLimiter)
        limiter.acquire.return_value = Acquire.ALLOWED
        session = MagicMock()
        session.get.side_effect = lambda *a, **kw: MagicMock(status_code=status, headers={})
        client = TheIntroDbClient(key, limiter=limiter, session=session)
        detail = client.lookup(MediaIds("episode", tvdb="1", season=1, episode=1), duration_ms=DUR, priority=2).detail
        other = another_episode(media)
        ctx = _ctx(store, _registry(media, ServerType.PLEX), clients={"theintrodb": client}, settings_raw=NO_CHAPTERS)
        for path in (media, other):
            _run(ctx, path, {"plex-1": ready_publisher()})
        assert pipeline_lookups.budget_exhausted_warnings(ctx) == [
            f"{detail}: 2 files were checked without it. Check the TheIntroDB API key in Settings → Intro & Credits."
        ]
