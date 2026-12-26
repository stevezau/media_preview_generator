"""Publishing a decision to each server, and what is checked before every write."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import copy
import os
import threading
import time
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.marker_types import Marker, MarkerType
from media_preview_generator.markers import (
    pipeline,
    pipeline_context,
    pipeline_facts,
    pipeline_item,
    pipeline_setup,
)
from media_preview_generator.markers.outcomes import (
    LOOKUP_FAILED,
    FileOutcome,
    ServerStatus,
)
from media_preview_generator.markers.pipeline import check_item
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.media.ffprobe import Chapter
from media_preview_generator.plex_db.errors import (
    AgentUnreachableError,
    Capability,
    CapabilityReport,
    ItemNotFoundError,
    PublishError,
)
from media_preview_generator.plex_db.remote import NodeHeldError
from media_preview_generator.servers.base import Library, ServerType
from tests.markers.fakes import (
    FakeClient,
    ready_publisher,
    ready_publisher_for,
    server_config,
)
from tests.markers.pipeline_helpers import (  # noqa: F401 - fixtures
    CHAPTERS_BOTH,
    CHAPTERS_OPENING,
    CREDITS_CH,
    DUR,
    END_CREDITS_CH,
    EPISODE_IDS,
    EPISODE_LIMITS,
    EXTRA_SUFFIXES,
    EXTRAS_FOLDERS,
    INTRO_CH,
    INTRO_ONLY,
    MOVIE_IDS,
    NEW_CUT,
    NO_DATA,
    OPENING_CH,
    TIDB_CREDITS,
    TIDB_INTRO,
    UNKNOWN_IDS,
    T,
    _clients,
    _ctx,
    _item,
    _media_root,
    _probe,
    _registry,
    _rows,
    _run,
    _state,
    another_episode,
    capture_write_line,
    context_deps,
    detector_answer,
    patched_publisher_for,
    short_path_lock_slice,
    store_file,
)
from tests.markers.store_seeds import lock_marker


class TestPublishFanOut:
    def _decided(self, store, media, reg, pubs):
        return _run(_ctx(store, reg), media, pubs, probe=_probe(CHAPTERS_BOTH))[0]

    @pytest.mark.parametrize(
        ("setup", "status", "reason_code"),
        [
            (
                lambda pub, server: setattr(
                    pub.capability, "return_value", CapabilityReport(Capability.NEEDS_PLUGIN, "Install the plugin")
                ),
                ServerStatus.SKIPPED,
                None,
            ),
            (
                lambda pub, server: setattr(server.resolve_remote_path_to_item_id, "return_value", None),
                ServerStatus.WAITING,
                "not_in_library",
            ),
            (
                lambda pub, server: setattr(pub.write, "side_effect", ItemNotFoundError("not indexed")),
                ServerStatus.WAITING,
                "not_in_library",
            ),
            (lambda pub, server: setattr(pub.write, "side_effect", PublishError("boom")), ServerStatus.FAILED, None),
            (
                lambda pub, server: setattr(
                    pub.write, "side_effect", PublishError("locked", state=Capability.NEEDS_LOCAL_DB)
                ),
                ServerStatus.FAILED,
                None,
            ),
            (lambda pub, server: setattr(pub.write, "side_effect", RuntimeError("bug")), ServerStatus.FAILED, None),
            (
                lambda pub, server: setattr(pub.capability, "side_effect", RuntimeError("bug")),
                ServerStatus.FAILED,
                None,
            ),
        ],
        ids=[
            "capability",
            "no-item-id",
            "item-not-found",
            "publish-error",
            "publish-error-with-state",
            "unexpected",
            "capability-raises",
        ],
    )
    def test_one_server_problem_does_not_block_the_other(self, store, media, setup, status, reason_code):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        plex, jf = ready_publisher(), ready_publisher("jellyfin_bridge")
        setup(plex, reg.get("plex-1"))
        out = self._decided(store, media, reg, {"plex-1": plex, "jellyfin-1": jf})
        rows = _rows(out)
        assert rows["plex-1"]["status"] == status.value and rows["plex-1"]["message"]
        assert rows["jellyfin-1"]["status"] == ServerStatus.WRITTEN.value
        # Only "the server hasn't indexed the file yet" carries a code: the job retries those files later.
        assert rows["plex-1"].get("reason_code", "absent") == (reason_code or "absent")
        assert "reason_code" not in rows["jellyfin-1"]
        # A server still waiting or failed shows on the file; a skipped one leaves it published.
        expected_outcome = {
            ServerStatus.SKIPPED: FileOutcome.PUBLISHED,
            ServerStatus.WAITING: FileOutcome.WAITING,
            ServerStatus.FAILED: FileOutcome.PARTLY_FAILED,
        }
        assert out.outcome_key == expected_outcome[status].value
        state = _state(store, media, "plex-1")
        expected_state = {
            ServerStatus.SKIPPED: "skipped",
            ServerStatus.WAITING: "waiting",
            ServerStatus.FAILED: "failed",
        }
        assert state.status == expected_state[status] and state.markers == () and state.message

    def test_a_write_that_shows_less_than_decided_is_written_not_waiting(self, store, media):
        # A Plex item never waits for its versions: what the publisher returns is what the item shows.
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        plex.write.side_effect = lambda item_id, markers, **kwargs: plex.answer(
            [INTRO_CH]
        )  # another version's credits won
        out = self._decided(store, media, reg, {"plex-1": plex})
        row = out.publisher_rows[0]
        assert (row["status"], row["message"]) == (ServerStatus.WRITTEN.value, "1 marker(s)")
        assert "reason_code" not in row
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    @pytest.mark.parametrize("state", [c for c in Capability if c is not Capability.READY], ids=lambda c: c.value)
    def test_every_capability_state_other_than_ready_skips_with_its_message(self, store, media, state):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        plex.capability.return_value = CapabilityReport(state, f"because {state.value}")
        # Only chapters are on, so only publishing could need the server's item.
        off = ("theintrodb", "introdb", "skipdb", "server_markers")
        raw = {"sources": [{"id": sid, "enabled": False} for sid in off]}
        out, _ = _run(_ctx(store, reg, settings_raw=raw), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        plex.write.assert_not_called()
        assert out.publisher_rows[0]["status"] == ServerStatus.SKIPPED.value
        assert out.publisher_rows[0]["message"] == f"because {state.value}"
        assert out.outcome_key == FileOutcome.SKIPPED.value
        reg.get("plex-1").resolve_remote_path_to_item_id.assert_not_called()

    def test_publish_error_with_a_capability_state_checks_the_server_again(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        plex.write.side_effect = PublishError("Plex's database is on a network share", state=Capability.NEEDS_LOCAL_DB)
        ctx = _ctx(store, reg)
        out, _ = _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert out.outcome_key == FileOutcome.FAILED.value
        plex.capability.return_value = CapabilityReport(Capability.NEEDS_LOCAL_DB, "network share")
        out, _ = _run(ctx, media, {"plex-1": plex})
        assert plex.capability.call_count == 2 and plex.write.call_count == 1
        assert out.publisher_rows[0]["status"] == ServerStatus.SKIPPED.value

    def test_publish_error_without_a_state_keeps_the_cached_capability_and_retries(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        plex.write.side_effect = PublishError("boom")
        ctx = _ctx(store, reg)
        _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        plex.write.side_effect = plex.succeed
        out, _ = _run(ctx, media, {"plex-1": plex})
        assert plex.capability.call_count == 1 and plex.write.call_count == 2
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_capability_exception_is_not_cached(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        plex.capability.side_effect = [RuntimeError("HTTP 500"), CapabilityReport(Capability.READY, "ok")]
        ctx = _ctx(store, reg)
        out, _ = _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert "RuntimeError" in out.publisher_rows[0]["message"]
        out, _ = _run(ctx, media, {"plex-1": plex})
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_nothing_found_is_markers_none_and_writes_nothing(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe())
        plex.write.assert_not_called()
        assert [r["status"] for r in out.publisher_rows] == [ServerStatus.NONE.value]
        assert out.outcome_key == FileOutcome.NO_MARKERS.value
        assert store.get_publish_state(store.get_file(media).id, "plex-1") is None

    def test_decided_types_the_server_cant_show_are_markers_none(self, store, media):
        chapters = (Chapter(0, 40_000, "Previously"), Chapter(40_000, None, "Chapter 1"))
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        out, _ = _run(
            _ctx(store, reg, settings_raw={"detect": {"recap": True}}), media, {"plex-1": plex}, probe=_probe(chapters)
        )
        plex.write.assert_not_called()
        assert out.publisher_rows[0]["status"] == ServerStatus.NONE.value
        assert "can't show" in out.publisher_rows[0]["message"]

    def test_item_not_in_server_yet_is_markers_waiting(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        reg.get("plex-1").resolve_remote_path_to_item_id.return_value = None
        plex = ready_publisher()
        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        plex.write.assert_not_called()
        assert [r["status"] for r in out.publisher_rows] == [ServerStatus.WAITING.value]
        assert out.outcome_key == FileOutcome.WAITING.value
        assert _state(store, media, "plex-1").status == "waiting"

    def test_item_id_lookup_exception_is_markers_waiting(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        reg.get("plex-1").resolve_remote_path_to_item_id.side_effect = RuntimeError("HTTP 500")
        out, _ = _run(_ctx(store, reg), media, {"plex-1": ready_publisher()}, probe=_probe(CHAPTERS_BOTH))
        assert out.outcome_key == FileOutcome.WAITING.value
        # A failed lookup says so, and is retried: it isn't "not in the library".
        [row] = out.publisher_rows
        assert row["message"] == "Couldn't ask Plex for this file: HTTP 500"
        assert row["reason_code"] == LOOKUP_FAILED

    def test_hint_item_id_is_used_without_lookup(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH), hints={"plex-1": "4242"})
        assert plex.write.call_args.args[0] == "4242"
        reg.get("plex-1").resolve_remote_path_to_item_id.assert_not_called()

    def test_new_item_id_is_published_again(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        ctx = _ctx(store, reg)
        _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH), hints={"plex-1": "1"})
        out, _ = _run(ctx, media, {"plex-1": plex}, hints={"plex-1": "2"})
        assert plex.write.call_args.args == ("2", [INTRO_CH, CREDITS_CH])
        assert plex.write.call_args.kwargs["previous"] == []  # nothing of ours was ever left on item 2
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    @pytest.mark.parametrize(
        "later",
        [
            lambda pub, server: setattr(
                pub.capability, "return_value", CapabilityReport(Capability.UNREACHABLE, "down")
            ),
            lambda pub, server: setattr(server.resolve_remote_path_to_item_id, "return_value", None),
            lambda pub, server: setattr(pub.capability, "side_effect", RuntimeError("HTTP 500")),
        ],
        ids=["skipped", "waiting", "capability-raises"],
    )
    def test_rows_that_dont_know_the_item_keep_the_published_item_id(self, store, media, later):
        # Another version of the same Plex item must keep seeing that our markers are still on it.
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        os.utime(media, ns=(6, 6))
        later(plex, reg.get("plex-1"))
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        state = _state(store, media, "plex-1")
        assert state.status in ("skipped", "waiting", "failed") and state.item_id == "item-plex-1"
        assert store.published_to_item("plex-1", "item-plex-1") is True

    def test_a_failed_write_is_sent_again_even_when_the_set_matches_the_last_publish(self, store, media):
        # A write that raised may still have landed (a timeout after Jellyfin stored it), so only a clean "written"
        # row says what the server shows.
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        _run(_ctx(store, reg), media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        jf.write.side_effect = PublishError("Can't reach Jellyfin (ReadTimeout)", state=Capability.UNREACHABLE)
        _run(_ctx(store, reg, settings_raw={"detect": {"credits": False}}), media, {"jellyfin-1": jf})
        assert jf.write.call_args.args[1] == [INTRO_CH]
        jf.write.side_effect = jf.succeed
        out, _ = _run(_ctx(store, reg), media, {"jellyfin-1": jf})
        assert jf.write.call_count == 3
        assert jf.write.call_args.args[1] == [INTRO_CH, CREDITS_CH]
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    @pytest.mark.parametrize(
        ("settings_raw", "clients"),
        [
            ({"detect": {"intro": False, "credits": False}}, None),
            (INTRO_ONLY, {"theintrodb": FakeClient(LookupResult("ok", (TIDB_INTRO,)))}),
        ],
        ids=["nothing-to-show", "needs-review"],
    )
    def test_after_a_failed_publish_an_empty_set_is_still_written_with_unknown_previous(
        self, store, media, settings_raw, clients
    ):
        # A write that raised may have left markers on the server (the plugin stores before its check fails, or a
        # POST times out after Jellyfin received it), so "nothing to publish" still clears the server.
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        jf.write.side_effect = PublishError("Media Preview Bridge returned HTTP 500")
        _run(_ctx(store, reg), media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        assert _state(store, media, "jellyfin-1").status == "failed"
        assert _state(store, media, "jellyfin-1").markers == ()
        jf.write.side_effect = jf.succeed
        os.utime(media, ns=(4, 4))
        ctx = _ctx(store, reg, settings_raw=settings_raw, clients={**_clients(), **(clients or {})})
        out, _ = _run(ctx, media, {"jellyfin-1": jf}, probe=_probe())
        args, kwargs = jf.write.call_args
        assert args == ("item-jellyfin-1", [])
        assert kwargs == {
            "previous": None,
            "own_previous": None,
            "duration_ms": DUR,
            "canonical_path": media,
            "kept_types": frozenset(),
            "limits": EPISODE_LIMITS,
        }
        assert out.publisher_rows[0]["status"] == ServerStatus.WRITTEN.value
        assert _state(store, media, "jellyfin-1").status == "written"

    @pytest.mark.parametrize(
        ("error", "item_status"),
        [(PublishError("Plex's database is busy"), "not_written"), (RuntimeError("bug"), "failed")],
        ids=["publish-error", "unexpected"],
    )
    def test_a_write_that_raises_marks_the_item_and_keeps_its_markers(self, store, media, error, item_status):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        written = store.get_item_publish_state("plex-1", "item-plex-1")
        os.utime(media, ns=(4, 4))
        plex.write.side_effect = error
        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        row = store.get_item_publish_state("plex-1", "item-plex-1")
        assert out.outcome_key == FileOutcome.FAILED.value
        assert (row.status, row.markers) == (item_status, written.markers) and row.version > written.version
        assert store.get_publish_basis(store.get_file(media).id, "plex-1") is None

    @pytest.mark.parametrize(
        ("stype", "name", "item_status", "expected_previous"),
        [
            # One transaction: after a failure the item row still says exactly what is ours there.
            (ServerType.PLEX, "plex_db", "not_written", [INTRO_CH, CREDITS_CH]),
            # The plugin may have stored before the error: what it holds is unknown.
            (ServerType.JELLYFIN, "jellyfin_bridge", "failed", None),
        ],
        ids=["atomic", "not-atomic"],
    )
    def test_after_a_failed_publish_previous_follows_atomic_writes(
        self, store, media, stype, name, item_status, expected_previous
    ):
        reg = _registry(media, stype)
        sid = f"{stype.value}-1"
        pub = ready_publisher(name)
        _run(_ctx(store, reg), media, {sid: pub}, probe=_probe(CHAPTERS_BOTH))
        os.utime(media, ns=(4, 4))
        pub.write.side_effect = PublishError("boom")
        _run(_ctx(store, reg), media, {sid: pub}, probe=_probe(CHAPTERS_BOTH[:3], NEW_CUT))  # a cut without credits
        item_row = store.get_item_publish_state(sid, f"item-{sid}")
        assert (item_row.status, item_row.markers) == (item_status, (INTRO_CH, CREDITS_CH))
        pub.write.side_effect = pub.succeed
        _run(_ctx(store, reg), media, {sid: pub})
        assert pub.write.call_args.args[1] == [INTRO_CH]
        assert pub.write.call_args.kwargs["previous"] == expected_previous

    @pytest.mark.parametrize("between", ["skipped", "waiting"])
    def test_unknown_previous_survives_a_skipped_or_waiting_run(self, store, media, between):
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        jf.write.side_effect = PublishError("Media Preview Bridge returned HTTP 500")
        _run(_ctx(store, reg), media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        jf.write.side_effect = jf.succeed
        server = reg.get("jellyfin-1")
        if between == "skipped":
            jf.capability.return_value = CapabilityReport(Capability.UNREACHABLE, "Can't reach this Jellyfin server")
        else:
            server.resolve_remote_path_to_item_id.return_value = None
        _run(_ctx(store, reg), media, {"jellyfin-1": jf})
        assert _state(store, media, "jellyfin-1").status == between
        jf.capability.return_value = CapabilityReport(Capability.READY, "ok")
        server.resolve_remote_path_to_item_id.return_value = "item-jellyfin-1"
        _run(_ctx(store, reg, settings_raw={"detect": {"intro": False, "credits": False}}), media, {"jellyfin-1": jf})
        assert jf.write.call_count == 2
        assert jf.write.call_args.args == ("item-jellyfin-1", [])
        assert jf.write.call_args.kwargs["previous"] is None

    def test_nothing_on_record_for_an_item_never_reached_is_not_cleared(self, store, media):
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        jf.capability.return_value = CapabilityReport(Capability.NEEDS_PLUGIN, "Install the plugin")
        _run(_ctx(store, reg), media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        assert _state(store, media, "jellyfin-1").item_id is None
        jf.capability.return_value = CapabilityReport(Capability.READY, "ok")
        out, _ = _run(
            _ctx(store, reg, settings_raw={"detect": {"intro": False, "credits": False}}), media, {"jellyfin-1": jf}
        )
        jf.write.assert_not_called()
        assert out.outcome_key == FileOutcome.NO_MARKERS.value

    def test_cancel_during_one_servers_write_stops_before_the_next(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        cancelled = threading.Event()
        plex, jf = ready_publisher(), ready_publisher("jellyfin_bridge")
        plex.write.side_effect = lambda *a, **k: cancelled.set() or plex.answer(a[1])
        out, _ = _run(
            _ctx(store, reg),
            media,
            {"plex-1": plex, "jellyfin-1": jf},
            probe=_probe(CHAPTERS_BOTH),
            cancel_check=cancelled.is_set,
        )
        assert out.message == "cancelled by user"
        jf.write.assert_not_called()
        assert _state(store, media, "plex-1").status == "written"

    def test_unchanged_decisions_are_not_saved_again(self, clocked_store, media):
        store, clock = clocked_store
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()

        def decided_at():
            return {t: d.decided_at for t, d in store.get_decisions(store.get_file(media).id).items()}

        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        first = decided_at()
        clock.now += timedelta(hours=1)
        _run(_ctx(store, reg), media, {"plex-1": plex})
        assert decided_at() == first
        clock.now += timedelta(hours=1)
        recap_on = {"sources": [{"id": "theintrodb", "enabled": True}], "detect": {"recap": True}}
        _run(_ctx(store, reg, settings_raw=recap_on), media, {"plex-1": plex})
        assert all(at == clock.now.isoformat() for at in decided_at().values())  # settings changed: saved again

    @pytest.mark.parametrize(
        ("state", "rechecked"),
        [
            (None, False),
            (Capability.READY, False),
            (Capability.UNREACHABLE, True),
            (Capability.NEEDS_LOCAL_DB, True),
            (Capability.MISCONFIGURED, True),
            (Capability.UNSUPPORTED_SCHEMA, True),
            (Capability.NEEDS_PLUGIN, True),
        ],
        ids=lambda v: v.value if isinstance(v, Capability) else str(v),
    )
    def test_only_capability_level_failures_recheck_the_server_for_the_next_file(
        self, store, media, tmp_path, state, rechecked
    ):
        # Per-item failures (Jellyfin's write check: provider off for a library, stale file size) come back without a
        # state and say nothing about the server.
        other = another_episode(media)
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        jf.write.side_effect = [PublishError("write check failed", state=state), jf.answer([INTRO_CH, CREDITS_CH])]
        ctx = _ctx(store, reg)
        _run(ctx, media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        out, _ = _run(ctx, other, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        assert jf.capability.call_count == (2 if rechecked else 1)
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_waiting_for_an_unindexed_item_keeps_the_last_published_markers(self, store, media):
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        _run(_ctx(store, reg), media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        os.utime(media, ns=(2, 2))
        jf.write.side_effect = ItemNotFoundError("Jellyfin doesn't know item item-jellyfin-1 (yet)")
        _run(_ctx(store, reg), media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH[:3]))
        assert _state(store, media, "jellyfin-1").markers == (INTRO_CH, CREDITS_CH)

    def test_markers_hash_is_kept_per_server(self, store, media):
        chapters = (Chapter(0, 40_000, "Previously"), *CHAPTERS_BOTH[1:])
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        plex, jf = ready_publisher(), ready_publisher("jellyfin_bridge", ("intro", "credits", "recap"))
        pubs = {"plex-1": plex, "jellyfin-1": jf}
        _run(_ctx(store, reg), media, pubs, probe=_probe(chapters))
        out, _ = _run(_ctx(store, reg, settings_raw={"detect": {"recap": True}}), media, pubs)
        assert plex.write.call_count == 1 and jf.write.call_count == 2
        assert jf.write.call_args.args[1] == [Marker(T.RECAP, 0, 40_000, ("chapters",)), INTRO_CH, CREDITS_CH]
        assert {r["server_id"]: r["status"] for r in out.publisher_rows} == {
            "plex-1": ServerStatus.UP_TO_DATE.value,
            "jellyfin-1": ServerStatus.WRITTEN.value,
        }

    def test_up_to_date_leaves_publish_state_untouched(self, clocked_store, media):
        store, clock = clocked_store
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        before = _state(store, media, "plex-1")
        clock.now += timedelta(hours=1)
        _run(_ctx(store, reg), media, {"plex-1": plex})
        assert _state(store, media, "plex-1") == before

    def test_capability_is_cached_per_context(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        ctx = _ctx(store, reg)
        _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        os.utime(media, ns=(9, 9))
        _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert plex.capability.call_count == 1

    def test_capability_is_fetched_again_after_the_ttl(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        ctx = _ctx(store, reg, ttl=0.0)
        _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        os.utime(media, ns=(9, 9))
        _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert plex.capability.call_count == 2

    def test_capability_is_fetched_once_when_many_checks_start_together(self, store, media):
        # 32 checking threads hit an empty cache at job start (and at every TTL expiry); Plex's check reads prefs
        # over HTTP and opens its DB, so it must run once per server, not once per thread.
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg)
        cfg = reg.get_config("plex-1")
        plex = ready_publisher()

        def slow_capability():
            time.sleep(0.05)
            return CapabilityReport(Capability.READY, "ok")

        plex.capability.side_effect = slow_capability
        barrier = threading.Barrier(16)
        reports = []

        def check():
            barrier.wait()
            reports.append(pipeline_facts.cached_capability(ctx, cfg, plex))

        threads = [threading.Thread(target=check) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert plex.capability.call_count == 1
        assert len(reports) == 16 and all(r.ready for r in reports)

    @staticmethod
    def _ready_through_node(version):
        report = CapabilityReport(Capability.READY, "ok", {"agent": {"version": version}})
        plex = ready_publisher()
        plex.capability.return_value = report
        return plex

    def test_a_node_older_than_the_part_length_build_gets_one_line_per_job_and_still_publishes(
        self, store, media, loguru_caplog
    ):
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg)
        plex = self._ready_through_node("1.3.0")
        rows = []
        for path, item_id in ((media, "1"), (another_episode(media), "2")):
            ctx._capabilities.clear()  # the cache expires mid-job: the line is not said again
            out, _ = _run(ctx, path, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH), hints={"plex-1": item_id})
            rows.extend(out.publisher_rows)
        assert [r["status"] for r in rows] == [ServerStatus.WRITTEN.value] * 2
        assert plex.capability.call_count == 2 and plex.write.call_count == 2
        lines = [r for r in loguru_caplog.records if "so markers stay inside the part" in r.getMessage()]
        assert len(lines) == 1
        assert lines[0].getMessage() == (
            "Update the Plex database node to 1.3.1 so markers stay inside the part of a cut-short file that plays."
        )
        assert lines[0].levelname == "INFO"

    @pytest.mark.parametrize("version", ["1.3.1", "1.4.0", ""])
    def test_a_node_with_the_part_length_build_or_no_node_gets_no_line(self, store, media, loguru_caplog, version):
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg)
        plex = self._ready_through_node(version)
        pipeline_facts.cached_capability(ctx, reg.get_config("plex-1"), plex)
        assert not [r for r in loguru_caplog.records if "so markers stay inside the part" in r.getMessage()]

    def test_publisher_gets_a_sibling_lookup_backed_by_the_store(self, store, media):
        # Without this lookup Plex can never see that the versions of an item agree, so nothing is shown on them.
        reg = _registry(media, ServerType.PLEX)
        with (
            patch.object(pipeline, "probe_media", return_value=_probe(CHAPTERS_BOTH)),
            patched_publisher_for(return_value=ready_publisher()) as factory,
        ):
            check_item(_item(media), ctx=_ctx(store, reg))
        assert factory.call_args.args == (reg.get("plex-1"), reg.get_config("plex-1"))
        lookup = factory.call_args.kwargs["sibling_markers"]
        assert lookup(media) == {T.INTRO: (INTRO_CH,), T.CREDITS: (CREDITS_CH,)}
        assert lookup("/elsewhere/never-decided.mkv") is None

    def test_locked_marker_is_published_even_when_detection_is_off(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        raw = {"detect": {"intro": False, "credits": False}}
        rec = store_file(store, media)
        lock_marker(store, rec.id, (Marker(T.INTRO, 5_000, 30_000, ("user",), locked=True),))
        ctx = _ctx(store, reg, settings_raw=raw)
        out, _ = _run(ctx, media, {"plex-1": plex})
        assert plex.write.call_args.args[1] == [Marker(T.INTRO, 5_000, 30_000, ("user",), locked=True)]
        assert all(c.calls == [] for c in ctx.clients.values())
        assert "intro" in out.message


@pytest.fixture
def saved_settings(tmp_path):
    """The real settings manager on a temp config folder."""
    from media_preview_generator.web import settings_manager as sm_mod

    yield sm_mod.get_settings_manager(str(tmp_path / "config"))


class TestConsentBeforeEachWrite:
    """Turning Intro & Credits off (or the server, or a library) stops a running job's writes."""

    @pytest.mark.parametrize(
        ("flip", "message"),
        [
            (lambda entry: entry.update(enabled=False), "This server is turned off on the Servers page"),
            (lambda entry: entry["markers"].update(enabled=False), "Intro & Credits is off for this server"),
        ],
        ids=["server-off", "markers-off"],
    )
    def test_turning_it_off_after_the_first_file_stops_the_second_write(
        self, store, media, saved_settings, flip, message
    ):
        from media_preview_generator.servers.registry import server_config_to_dict

        other = another_episode(media)
        reg = _registry(media, ServerType.PLEX)
        saved_settings.set("media_servers", [server_config_to_dict(reg.configs_by_id["plex-1"])])
        plex = ready_publisher()
        ctx = _ctx(store, reg, live_config=pipeline_context.live_server_config)

        first, _ = _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        entries = saved_settings.get("media_servers")
        flip(entries[0])
        saved_settings.set("media_servers", entries)
        second, _ = _run(ctx, other, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))

        assert first.publisher_rows[0]["status"] == ServerStatus.WRITTEN.value
        assert (second.publisher_rows[0]["status"], second.publisher_rows[0]["message"]) == (
            ServerStatus.SKIPPED.value,
            message,
        )
        assert [c.kwargs["canonical_path"] for c in plex.write.call_args_list] == [media]
        assert _state(store, other, "plex-1").status == "skipped"
        assert "plex-1" not in ctx._capabilities  # checked again once it's back on

    @pytest.mark.parametrize("stype", [ServerType.PLEX, ServerType.JELLYFIN, ServerType.EMBY])
    @pytest.mark.parametrize(
        ("change", "status", "message"),
        [
            ("removed", ServerStatus.SKIPPED, "This server was removed"),
            ("server-off", ServerStatus.SKIPPED, "This server is turned off on the Servers page"),
            ("markers-off", ServerStatus.SKIPPED, "Intro & Credits is off for this server"),
            (
                "library-deselected",
                ServerStatus.SKIPPED,
                "This library isn't selected for Intro & Credits on this server",
            ),
            ("library-removed", ServerStatus.SKIPPED, "This library isn't selected for Intro & Credits on this server"),
            ("path-excluded", ServerStatus.SKIPPED, "This file is excluded on this server"),
            ("unreadable", ServerStatus.FAILED, "Couldn't read this server's saved settings (RuntimeError)"),
            ("unchanged", ServerStatus.WRITTEN, "2 marker(s)"),
        ],
    )
    def test_saved_settings_matrix(self, store, media, stype, change, status, message):
        reg = _registry(media, stype)
        sid = f"{stype.value}-1"
        live = copy.deepcopy(reg.configs_by_id[sid])
        if change == "server-off":
            live.enabled = False
        elif change == "markers-off":
            live.markers["enabled"] = False
        elif change == "library-deselected":
            live.markers["library_ids"] = ["9"]
        elif change == "library-removed":
            live.libraries = [Library("1", "TV Shows", ("/somewhere/else",))]
        elif change == "path-excluded":
            live.exclude_paths = [{"value": "Rick and Morty", "type": "regex"}]

        def live_config(server_id):
            assert server_id == sid
            if change == "unreadable":
                raise RuntimeError("settings.json unreadable")
            return None if change == "removed" else live

        pub = ready_publisher_for(stype)
        ctx = _ctx(store, reg, live_config=live_config)
        out, _ = _run(ctx, media, {sid: pub}, probe=_probe(CHAPTERS_BOTH))
        row = out.publisher_rows[0]
        assert (row["status"], row["message"]) == (status.value, message)
        assert pub.write.call_count == (1 if change == "unchanged" else 0)
        assert (sid in ctx._capabilities) is (change == "unchanged")

    @pytest.mark.parametrize(
        ("report", "cached"),
        [
            (CapabilityReport(Capability.DISABLED, "Intro & Credits is off for this server"), False),
            (CapabilityReport(Capability.NEEDS_CONFIRMATION, "Confirm the Plex database write to turn this on"), False),
            # Not from the saved settings: a server problem is still reused for the job's TTL.
            (CapabilityReport(Capability.UNREACHABLE, "Can't reach this Jellyfin server"), True),
        ],
        ids=["off", "confirmation-cleared", "unreachable"],
    )
    def test_an_answer_from_the_saved_settings_is_not_reused_for_the_next_file(self, store, media, report, cached):
        # Plex's capability reads the saved settings live: off for file 1, on again a minute later for file 2.
        other = another_episode(media)
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        plex.capability.side_effect = [report, CapabilityReport(Capability.READY, "ok", {"plex_pass": True})]
        ctx = _ctx(store, reg)  # the 300 s job cache
        first, _ = _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        second, _ = _run(ctx, other, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))

        assert (first.publisher_rows[0]["status"], first.publisher_rows[0]["message"]) == (
            ServerStatus.SKIPPED.value,
            report.message,
        )
        expected = (
            (ServerStatus.SKIPPED.value, report.message) if cached else (ServerStatus.WRITTEN.value, "2 marker(s)")
        )
        assert (second.publisher_rows[0]["status"], second.publisher_rows[0]["message"]) == expected
        assert plex.capability.call_count == (1 if cached else 2)
        assert [c.kwargs["canonical_path"] for c in plex.write.call_args_list] == ([] if cached else [other])

    def test_plex_confirmation_cleared_loads_as_off(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        live = copy.deepcopy(reg.configs_by_id["plex-1"])
        live.markers["plex"]["db_write_confirmed_at"] = None
        plex = ready_publisher()
        out, _ = _run(
            _ctx(store, reg, live_config=lambda _sid: live), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH)
        )
        assert (out.publisher_rows[0]["status"], out.publisher_rows[0]["message"]) == (
            ServerStatus.SKIPPED.value,
            "Intro & Credits is off for this server",
        )
        plex.write.assert_not_called()

    def test_back_on_checks_the_server_again_and_writes(self, store, media):
        other = another_episode(media)
        reg = _registry(media, ServerType.JELLYFIN)
        live = copy.deepcopy(reg.configs_by_id["jellyfin-1"])
        live.markers["enabled"] = False
        jf = ready_publisher("jellyfin_bridge")
        ctx = _ctx(store, reg, live_config=lambda _sid: live)
        _run(ctx, media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        live.markers["enabled"] = True
        out, _ = _run(ctx, other, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        assert out.publisher_rows[0]["status"] == ServerStatus.WRITTEN.value
        assert jf.capability.call_count == 2
        assert [c.kwargs["canonical_path"] for c in jf.write.call_args_list] == [other]

    def test_the_publisher_reads_the_saved_settings_on_every_check(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        live = copy.deepcopy(reg.configs_by_id["plex-1"])
        factory_kwargs = []

        def factory(server, cfg, **kwargs):
            factory_kwargs.append(kwargs)
            return ready_publisher()

        with (
            patch.object(pipeline, "probe_media", return_value=_probe(CHAPTERS_BOTH)),
            patched_publisher_for(side_effect=factory),
        ):
            check_item(_item(media), ctx=_ctx(store, reg, live_config=lambda _sid: live))
        provider = factory_kwargs[0]["settings_provider"]
        assert (provider().enabled, provider().db_write_confirmed_at) == (True, "2026-09-13T00:00:00+00:00")
        live.markers["enabled"] = False
        assert provider().enabled is False
        live.markers["enabled"], live.enabled = True, False
        assert provider().enabled is False

    def test_build_context_reads_the_saved_settings(self, context_deps, saved_settings):
        from media_preview_generator.servers.registry import server_config_to_dict

        cfg = server_config("plex-1", ServerType.PLEX)
        saved_settings.set("media_servers", [{"id": "other", "type": "jellyfin"}, server_config_to_dict(cfg)])
        ctx = pipeline_setup.build_context(registry=MagicMock(), config=MagicMock(ffmpeg_path=None), priority=3)
        assert ctx.live_config("plex-1") == cfg
        assert ctx.live_config("gone") is None


class TestPlexPassUnknown:
    """A READY Plex whose Plex Pass couldn't be read isn't written: Plex serves nothing without a Pass.

    The file waits with a retry code, and the answer is reused only for a few seconds: a Plex restart during a webhook
    follow-up must not leave the file for the next scheduled run, and a backfill while Plex's HTTP is down must not run
    the whole capability check for every file.
    """

    @pytest.mark.parametrize(
        ("stype", "details", "status", "message", "reason_code"),
        [
            (
                ServerType.PLEX,
                {"plex_pass": None},
                ServerStatus.WAITING,
                "Can't reach Plex to confirm Plex Pass",
                "plex_pass_unknown",
            ),
            (ServerType.PLEX, {"plex_pass": True}, ServerStatus.WRITTEN, "2 marker(s)", None),
            (ServerType.JELLYFIN, {"plugin_version": "10.11.1.0"}, ServerStatus.WRITTEN, "2 marker(s)", None),
            (ServerType.EMBY, {"plugin_version": "1.0.0.0"}, ServerStatus.WRITTEN, "2 marker(s)", None),
        ],
        ids=["plex-unknown", "plex-pass", "jellyfin", "emby"],
    )
    def test_unknown_pass_is_not_ready_for_writes(self, store, media, stype, details, status, message, reason_code):
        reg = _registry(media, stype)
        sid = f"{stype.value}-1"
        pub = ready_publisher_for(stype)
        pub.capability.return_value = CapabilityReport(Capability.READY, "ready", details)
        ctx = _ctx(store, reg)
        out, _ = _run(ctx, media, {sid: pub}, probe=_probe(CHAPTERS_BOTH))
        row = out.publisher_rows[0]
        assert (row["status"], row["message"], row.get("reason_code")) == (status.value, message, reason_code)
        assert pub.write.call_count == (0 if status is ServerStatus.WAITING else 1)
        assert sid in ctx._capabilities
        assert _state(store, media, sid).status == ("waiting" if status is ServerStatus.WAITING else "written")

    def test_files_a_few_seconds_apart_share_one_check(self, store, media):
        other = another_episode(media)
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        plex.capability.return_value = CapabilityReport(Capability.READY, "", {"plex_pass": None})
        ctx = _ctx(store, reg)
        outs = [_run(ctx, path, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))[0] for path in (media, other)]
        assert [(o.publisher_rows[0]["status"], o.publisher_rows[0].get("reason_code")) for o in outs] == [
            (ServerStatus.WAITING.value, "plex_pass_unknown")
        ] * 2
        assert plex.capability.call_count == 1
        plex.write.assert_not_called()

    def test_the_next_file_checks_plex_again_and_writes_once_it_answers(self, store, media, monkeypatch):
        monkeypatch.setattr(pipeline_facts, "PLEX_PASS_UNKNOWN_TTL_S", 0.0)  # the next file comes after the short reuse
        other = another_episode(media)
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        plex.capability.side_effect = [
            CapabilityReport(Capability.READY, "", {"plex_pass": None}),
            CapabilityReport(Capability.READY, "", {"plex_pass": True}),
        ]
        ctx = _ctx(store, reg)  # the 300 s job cache
        first, _ = _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        second, _ = _run(ctx, other, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert first.outcome_key == FileOutcome.WAITING.value
        assert (second.publisher_rows[0]["status"], second.publisher_rows[0]["message"]) == (
            ServerStatus.WRITTEN.value,
            "2 marker(s)",
        )
        assert [c.kwargs["canonical_path"] for c in plex.write.call_args_list] == [other]


class TestThePlexDatabaseNodeIsAway:
    """Down, or paused on the Nodes page: the file waits with a retry code, and what was found is written once it is
    back. Without the code it waited for whichever later job covered the file."""

    PAUSED = "Plex box is paused on the Nodes page"

    def _waits(self, ctx, media, plex):
        away, _ = _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        row = away.publisher_rows[0]
        assert (away.outcome_key, row["status"]) == (FileOutcome.WAITING.value, ServerStatus.WAITING.value)
        assert (row["message"], row["reason_code"]) == (self.PAUSED, "plex_db_node_away")

    def _is_written(self, ctx, media, plex):
        out, _ = _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert out.publisher_rows[0]["status"] == ServerStatus.WRITTEN.value

    def test_before_the_file_is_sent(self, store, media):
        ctx = _ctx(store, _registry(media, ServerType.PLEX))
        plex = ready_publisher()
        ready = CapabilityReport(Capability.READY, "", {"plex_pass": True})
        paused = CapabilityReport(Capability.AGENT_UNAVAILABLE, self.PAUSED, {"node_waits": True})
        plex.capability.side_effect = [paused, ready]

        self._waits(ctx, media, plex)
        plex.write.assert_not_called()
        self._is_written(ctx, media, plex)

    @pytest.mark.parametrize(
        ("error", "item_status"),
        [(NodeHeldError, "not_written"), (AgentUnreachableError, "failed")],
        ids=["held", "lost"],
    )
    def test_while_the_file_is_sent(self, store, media, error, item_status):
        """Nothing was sent: the retry replaces what the item is known to hold. A lost answer may have been a write,
        so what it holds is unknown."""
        ctx = _ctx(store, _registry(media, ServerType.PLEX))
        before = [Marker(MarkerType.INTRO, 1_000, 30_000, ("chapters",))]
        store.set_item_publish_state("plex-1", "item-plex-1", before, "written")
        plex = ready_publisher(atomic_writes=False)
        plex.write.side_effect = error(self.PAUSED, state=Capability.AGENT_UNAVAILABLE)

        self._waits(ctx, media, plex)
        item = store.get_item_publish_state("plex-1", "item-plex-1")
        assert (item.status, [(m.type, m.start_ms) for m in item.markers]) == (item_status, [(MarkerType.INTRO, 1_000)])

        plex.write.side_effect = plex.succeed
        self._is_written(ctx, media, plex)
        assert plex.write.call_args.kwargs["previous"] == (before if item_status == "not_written" else None)


class TestPartsKeptAsksPlexOnce:
    def test_the_markers_read_supplies_the_part_durations(self):
        server = MagicMock()

        def get_markers(item_id, *, unknown_if_hidden=False, part_durations=None):
            part_durations[item_id] = [1000, None]
            return []

        server.get_markers.side_effect = get_markers
        kept: dict = {}
        client = pipeline_item._PartsKept(server, kept)
        assert client.get_markers("7", unknown_if_hidden=True) == []
        assert client.get_part_durations("7") == [1000, None]
        server.get_part_durations.assert_not_called()
        assert kept == {"7": [1000, None]}

    def test_a_client_that_does_not_fill_them_still_asks_for_them(self):
        server = MagicMock()
        server.get_markers.return_value = []
        server.get_part_durations.return_value = [5]
        client = pipeline_item._PartsKept(server, {})
        client.get_markers("7", unknown_if_hidden=True)
        assert client.get_part_durations("7") == [5]
        server.get_part_durations.assert_called_once_with("7")
