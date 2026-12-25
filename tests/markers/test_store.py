import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from media_preview_generator.markers import store as store_mod
from media_preview_generator.markers.decide import DecisionStatus, TypeDecision
from media_preview_generator.markers.importers import imported_detail
from media_preview_generator.markers.models import Candidate, FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers.store import MarkerStore, get_marker_store, reset_marker_store
from tests.markers.store_seeds import count_rows, duration_remeasured, lock_marker

T = MarkerType


def _ident(path="/m/Show/Season 01/S01E01.mkv", size=100, mtime_ns=1):
    return FileIdentity(path, size, mtime_ns)


def _decided(mtype, start, end, by=("chapters",)):
    return TypeDecision(mtype, DecisionStatus.DECIDED, (Marker(mtype, start, end, by),), None, "chapters")


def _locked_decision(mtype=T.INTRO, start=1000, end=30_000):
    """What `decide()` returns for a type the user locked."""
    return TypeDecision(
        mtype,
        DecisionStatus.DECIDED,
        (Marker(mtype, start, end, ("user",), locked=True),),
        None,
        store_mod.LOCKED_BY_USER,
    )


class _FailOnce:
    """Connection proxy that raises once on one SQL statement (sqlite3.Connection attributes are read-only)."""

    def __init__(self, conn, statement):
        self._conn = conn
        self._statement = statement
        self.fired = False

    def execute(self, sql, *args):
        if sql == self._statement and not self.fired:
            self.fired = True
            raise sqlite3.OperationalError(f"injected failure on {sql}")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _FailOnPrefix(_FailOnce):
    """Same, but matching the start of a statement (for the long parameterised INSERTs)."""

    def execute(self, sql, *args):
        if sql.startswith(self._statement) and not self.fired:
            self.fired = True
            raise sqlite3.OperationalError(f"injected failure on {sql}")
        return self._conn.execute(sql, *args)


def test_failed_begin_releases_the_lock_for_other_threads(store):
    store._conn = _FailOnce(store._conn, "BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError):
        store.upsert_file(_ident("/m/a.mkv"), duration_ms=1, season_key=None, is_movie=False)
    done = threading.Event()

    def other_thread():
        store.upsert_file(_ident("/m/b.mkv"), duration_ms=1, season_key=None, is_movie=False)
        done.set()

    threading.Thread(target=other_thread, daemon=True).start()
    assert done.wait(timeout=5), "store lock was never released after BEGIN failed"
    assert store.get_file("/m/b.mkv") is not None


def test_failed_commit_is_rolled_back_and_the_next_write_works(store):
    store._conn = _FailOnce(store._conn, "COMMIT")
    with pytest.raises(sqlite3.OperationalError):
        store.upsert_file(_ident("/m/a.mkv"), duration_ms=1, season_key=None, is_movie=False)
    assert store.get_file("/m/a.mkv") is None
    store.upsert_file(_ident("/m/b.mkv"), duration_ms=1, season_key=None, is_movie=False)
    assert store.get_file("/m/b.mkv") is not None


def test_new_file_then_same_identity_is_not_changed(store):
    a = store.upsert_file(_ident(), duration_ms=1_320_000, season_key="/m/Show/Season 01", is_movie=False)
    store.replace_evidence(a.id, Source.SKIPDB, [Candidate(T.CREDITS, 900_000, None, Source.SKIPDB)], version=2)
    b = store.upsert_file(_ident(), duration_ms=1_320_000, season_key="/m/Show/Season 01", is_movie=False)
    assert b.id == a.id
    assert len(store.get_evidence(a.id)) == 1 and store.evidence_version(a.id, Source.SKIPDB) == 2
    assert store.get_file(_ident().canonical_path).duration_ms == 1_320_000


def test_normal_open_uses_wal(store):
    with store._lock:
        assert store._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


@pytest.mark.parametrize("change", [{"size": 101}, {"mtime_ns": 2}])
def test_identity_change_invalidates_evidence_decisions_and_unlocked_markers(store, change):
    rec = store.upsert_file(_ident(), duration_ms=1_000_000, season_key=None, is_movie=True)
    store.replace_evidence(rec.id, Source.SKIPDB, [Candidate(T.CREDITS, 900_000, None, Source.SKIPDB)], version=1)
    store.save_decisions(rec.id, {T.CREDITS: _decided(T.CREDITS, 900_000, 1_000_000)}, settings_fingerprint="f")
    lock_marker(store, rec.id, (Marker(T.INTRO, 1000, 30_000, ("user",), locked=True),))
    published = [Marker(T.CREDITS, 900_000, 1_000_000, ("chapters",))]
    store.set_publish_state(rec.id, "plex-1", item_id="7", markers=published, status="written")
    store.set_publish_basis(rec.id, "plex-1", decided_hash="h", item_version=1)

    # A second, untouched file must survive this file's invalidation unscathed -- catches a WHERE
    # clause dropped from any of the DELETE/UPDATE statements below.
    other = store.upsert_file(_ident("/m/other.mkv"), duration_ms=1_000_000, season_key=None, is_movie=True)
    store.replace_evidence(other.id, Source.SKIPDB, [Candidate(T.CREDITS, 900_000, None, Source.SKIPDB)], version=1)
    store.save_decisions(other.id, {T.CREDITS: _decided(T.CREDITS, 900_000, 1_000_000)}, settings_fingerprint="f")
    store.set_publish_state(other.id, "plex-1", item_id="9", markers=published, status="written")
    store.set_publish_basis(other.id, "plex-1", decided_hash="h", item_version=1)

    new = store.upsert_file(_ident(**change), duration_ms=1_100_000, season_key=None, is_movie=True)

    assert new.id == rec.id
    assert store.get_evidence(rec.id) == []
    assert store.evidence_version(rec.id, Source.SKIPDB) is None
    assert store.get_decisions(rec.id) == {}
    assert store.get_markers(rec.id) == {T.INTRO: (Marker(T.INTRO, 1000, 30_000, ("user",), locked=True),)}
    kept = store.get_publish_state(rec.id, "plex-1")  # markers/status kept, so the next publish knows what to
    # replace; the basis is cleared so an in-place rewrite landing on identical times still re-publishes.
    assert kept.markers == tuple(published) and kept.status == "written"
    assert store.get_publish_basis(rec.id, "plex-1") is None
    assert store.get_file(new.canonical_path).duration_ms == 1_100_000

    assert len(store.get_evidence(other.id)) == 1
    assert store.evidence_version(other.id, Source.SKIPDB) == 1
    assert T.CREDITS in store.get_decisions(other.id)
    assert store.get_publish_basis(other.id, "plex-1") == ("h", 1)


def test_replace_evidence_is_scoped_to_source_and_origin(store):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
    plex = Candidate(T.INTRO, 76_508, 112_748, Source.SERVER_MARKERS, origin="plex-1")
    emby = Candidate(T.INTRO, 11_000, 37_000, Source.SERVER_MARKERS, origin="emby-1")
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [plex], origin="plex-1")
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [emby], origin="emby-1")
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="plex-1", detail="no markers")
    assert store.get_evidence(rec.id) == [emby]
    assert store.evidence_fetched_at(rec.id, Source.SERVER_MARKERS, "plex-1") is not None
    rows = store.evidence_rows(rec.id)
    assert {(r.origin, r.type, r.detail) for r in rows} == {("plex-1", None, "no markers"), ("emby-1", T.INTRO, "")}


def test_a_stale_server_marker_keeps_its_flag_and_says_why(store):
    # A server's marker made for an earlier file at this path: stored with its own detail, read back flagged, so
    # decide skips it. Fresh ones of the same answer are stored as before.
    rec = store.upsert_file(_ident(), duration_ms=2_498_304, season_key=None, is_movie=False)
    fresh = Candidate(T.CREDITS, 2_464_000, None, Source.SERVER_MARKERS, origin="plex-1")
    stale = Candidate(T.INTRO, 322_622, 354_901, Source.SERVER_MARKERS, origin="plex-1", stale=True)

    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [stale, fresh], origin="plex-1")

    assert sorted(store.get_evidence(rec.id), key=lambda c: c.start_ms) == [stale, fresh]
    details = {r.type: r.detail for r in store.evidence_rows(rec.id)}
    assert details == {T.INTRO: store_mod.STALE_SERVER_MARKERS_DETAIL, T.CREDITS: ""}


def test_never_looked_up_source_has_no_fetched_at(store):
    rec = store.upsert_file(_ident(), duration_ms=1, season_key=None, is_movie=False)
    assert store.evidence_fetched_at(rec.id, Source.THEINTRODB) is None


def test_two_credits_spans_round_trip(store):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=True)
    two = TypeDecision(
        T.CREDITS,
        DecisionStatus.DECIDED,
        (Marker(T.CREDITS, 100_000, 160_000, ("credits_text",)), Marker(T.CREDITS, 200_000, 1_320_000, ("chapters",))),
        None,
        "x",
    )
    store.save_decisions(rec.id, {T.CREDITS: two}, settings_fingerprint="f")
    assert store.get_markers(rec.id)[T.CREDITS] == two.markers
    store.save_decisions(rec.id, {T.CREDITS: _decided(T.CREDITS, 300_000, 400_000)}, settings_fingerprint="f")
    assert [(m.start_ms, m.end_ms) for m in store.get_markers(rec.id)[T.CREDITS]] == [(300_000, 400_000)]


def test_save_decisions_refuses_spans_that_break_the_rules_and_saves_nothing(store):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=True)
    same_start = TypeDecision(
        T.CREDITS,
        DecisionStatus.DECIDED,
        (Marker(T.CREDITS, 100_000, 160_000, ("credits_text",)), Marker(T.CREDITS, 100_000, 200_000, ("chapters",))),
        None,
        "x",
    )
    with pytest.raises(ValueError, match="credits sections overlap"):
        store.save_decisions(
            rec.id, {T.INTRO: _decided(T.INTRO, 0, 60_000), T.CREDITS: same_start}, settings_fingerprint="f"
        )
    assert store.get_markers(rec.id) == {}


def test_save_user_markers_refuses_a_second_intro(store):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=True)
    two_intros = [Marker(T.INTRO, 0, 10_000, ("user",), True), Marker(T.INTRO, 20_000, 30_000, ("user",), True)]
    with pytest.raises(ValueError, match="intro can have only one section"):
        store.save_user_markers(rec.id, two_intros, settings_fingerprint="f")
    assert store.get_markers(rec.id) == {}


def test_save_user_markers_rejects_overlap(store):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=True)
    overlapping = [Marker(T.CREDITS, 100, 300, ("user",)), Marker(T.CREDITS, 200, 400, ("user",))]
    with pytest.raises(ValueError, match="credits sections overlap"):
        store.save_user_markers(rec.id, overlapping, settings_fingerprint="f")
    assert store.get_markers(rec.id) == {}


def test_save_user_markers_keeps_every_span_of_a_type_locked(store):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=True)
    spans = [Marker(T.CREDITS, 900_000, 1_000_000, ("user",)), Marker(T.CREDITS, 100_000, 200_000, ("user",))]
    saved = store.save_user_markers(rec.id, spans, settings_fingerprint="f")
    assert [(m.start_ms, m.locked) for m in saved[T.CREDITS]] == [(100_000, True), (900_000, True)]
    assert store.get_locked(rec.id)[T.CREDITS] == saved[T.CREDITS]


def test_saving_one_type_keeps_the_others(store):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=True)
    store.save_decisions(rec.id, {T.INTRO: _decided(T.INTRO, 11_000, 37_000)}, settings_fingerprint="f")
    store.save_user_markers(rec.id, [Marker(T.CREDITS, 1_000_000, 1_100_000, ("user",))], settings_fingerprint="f")
    assert set(store.get_markers(rec.id)) == {T.INTRO, T.CREDITS}


def test_open_ended_candidate_round_trips(store):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
    c = Candidate(T.CREDITS, 1_298_000, None, Source.THEINTRODB, confidence=0.5)
    store.replace_evidence(rec.id, Source.THEINTRODB, [c])
    assert store.get_evidence(rec.id) == [c]


def test_save_decisions_matrix(store):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
    store.save_decisions(
        rec.id,
        {T.INTRO: _decided(T.INTRO, 11_000, 37_000), T.CREDITS: _decided(T.CREDITS, 1_299_000, 1_320_000)},
        settings_fingerprint="f1",
    )
    proposed = Marker(T.CREDITS, 1_290_000, 1_320_000, ("skipdb",))
    store.save_decisions(
        rec.id,
        {
            T.INTRO: _decided(T.INTRO, 12_000, 38_000, ("theintrodb", "skipdb")),
            T.CREDITS: TypeDecision(T.CREDITS, DecisionStatus.NO_EVIDENCE, (), proposed, "sources don't agree yet"),
            T.RECAP: TypeDecision(T.RECAP, DecisionStatus.DISABLED, (), None, "detection off"),
        },
        settings_fingerprint="f2",
    )
    markers = store.get_markers(rec.id)
    assert markers == {T.INTRO: (Marker(T.INTRO, 12_000, 38_000, ("theintrodb", "skipdb")),)}
    d = store.get_decisions(rec.id)
    assert d[T.CREDITS].status is DecisionStatus.NO_EVIDENCE
    assert (d[T.CREDITS].proposed_start_ms, d[T.CREDITS].proposed_end_ms) == (1_290_000, 1_320_000)
    assert d[T.RECAP].status is DecisionStatus.DISABLED and d[T.INTRO].settings_fingerprint == "f2"


def test_a_legacy_needs_review_row_reads_as_no_evidence(store):
    """The rules before 2026-10-02 stored ``needs_review``; nothing writes it now. Such a row loads as no evidence and
    keeps its reason and proposal."""
    legacy = store.upsert_file(
        _ident("/m/Show/Season 01/S01E01.mkv"), duration_ms=1_320_000, season_key=None, is_movie=False
    )
    store._conn.execute(
        "INSERT INTO decisions (file_id, type, status, reason, proposed_start_ms, proposed_end_ms, "
        "settings_fingerprint, decided_at, decided_by) VALUES (?, 'intro', 'needs_review', 'sources disagree', "
        "1000, 30000, 'fp', '2026-09-01T00:00:00+00:00', '[\"skipdb\"]')",
        (legacy.id,),
    )
    store._conn.commit()

    row = store.get_decisions(legacy.id)[T.INTRO]
    assert (row.status, row.reason, row.proposed_start_ms, row.proposed_end_ms, row.decided_by) == (
        DecisionStatus.NO_EVIDENCE,
        "sources disagree",
        1000,
        30000,
        ("skipdb",),
    )


def test_save_decisions_never_overwrites_locked_marker(store):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
    locked = Marker(T.INTRO, 1000, 30_000, ("user",), locked=True)
    lock_marker(store, rec.id, (locked,))
    store.save_decisions(rec.id, {T.INTRO: _decided(T.INTRO, 11_000, 37_000)}, settings_fingerprint="f")
    assert store.get_markers(rec.id)[T.INTRO][0] == locked
    assert store.get_locked(rec.id) == {T.INTRO: (locked,)}


class TestUserMarkers:
    """The Inspector editor's save and unlock (`save_user_markers` / `unlock_markers`)."""

    def test_save_locks_every_type_and_records_the_decision_in_one_transaction(self, store):
        rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
        store.save_decisions(
            rec.id,
            {T.INTRO: TypeDecision(T.INTRO, DecisionStatus.NO_EVIDENCE, (), Marker(T.INTRO, 5, 6, ("skipdb",)), "x")},
            settings_fingerprint="old",
        )
        saved = store.save_user_markers(
            rec.id,
            [Marker(T.INTRO, 1_000, 30_000, ("user",)), Marker(T.CREDITS, 1_290_000, 1_320_000, ("user",))],
            settings_fingerprint="fp-now",
        )
        assert saved == {
            T.INTRO: (Marker(T.INTRO, 1_000, 30_000, ("user",), locked=True),),
            T.CREDITS: (Marker(T.CREDITS, 1_290_000, 1_320_000, ("user",), locked=True),),
        }
        assert store.get_locked(rec.id) == saved
        for mtype in (T.INTRO, T.CREDITS):
            row = store.get_decisions(rec.id)[mtype]
            assert row.status is DecisionStatus.DECIDED
            assert row.reason == store_mod.LOCKED_BY_USER
            assert (row.proposed_start_ms, row.proposed_end_ms, row.decided_by) == (None, None, ())
            assert row.settings_fingerprint == "fp-now"
        assert set(store.locked_at(rec.id)) == {T.INTRO, T.CREDITS}

    def test_the_saved_reason_is_the_one_a_later_run_decides_with(self, store):
        """A save and the next detection run must agree word for word, or the Inspector's text flips after a run."""
        from media_preview_generator.markers.decide import DecisionContext, decide

        locked = Marker(T.INTRO, 1_000, 30_000, ("user",), locked=True)
        ctx = DecisionContext(1_320_000, False, frozenset({T.INTRO}), ("chapters",), None)
        assert decide([], ctx, {T.INTRO: (locked,)})[T.INTRO].reason == store_mod.LOCKED_BY_USER

    def test_a_save_whose_decision_write_fails_leaves_no_marker_either(self, store):
        """The save is all or nothing -- a half-saved edit (locked, but still undecided) is worse than
        a refused one."""
        rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
        store._conn = _FailOnPrefix(store._conn, "INSERT OR REPLACE INTO decisions")
        with pytest.raises(sqlite3.OperationalError):
            store.save_user_markers(rec.id, [Marker(T.INTRO, 1_000, 30_000, ("user",))], settings_fingerprint="fp")
        assert store.get_markers(rec.id) == {}
        assert store.get_decisions(rec.id) == {}

    def test_unlock_drops_the_lock_and_leaves_the_type_undecided_until_the_next_run(self, store):
        rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
        store.save_user_markers(rec.id, [Marker(T.INTRO, 1_000, 30_000, ("user",))], settings_fingerprint="fp")
        assert store.unlock_markers(rec.id, [T.INTRO]) == frozenset({T.INTRO})
        assert store.get_markers(rec.id) == {} and store.get_locked(rec.id) == {}
        row = store.get_decisions(rec.id)[T.INTRO]
        assert row.status is DecisionStatus.NO_EVIDENCE
        assert row.reason == store_mod.UNLOCKED_PENDING
        # An empty fingerprint can never equal a real one, so the next run always re-decides and re-publishes.
        assert row.settings_fingerprint == ""

    def test_after_unlock_the_next_run_decides_and_republishes_the_type(self, store):
        """The empty fingerprint is the mechanism: it makes the next run re-save the type (and, with the marker gone,
        publish whatever it finds -- or take the user's marker off the servers when it finds nothing)."""
        from media_preview_generator.markers.pipeline import _decisions_changed

        rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
        store.save_user_markers(rec.id, [Marker(T.INTRO, 1_000, 30_000, ("user",))], settings_fingerprint="fp")
        assert not _decisions_changed(
            store, rec.id, store.get_decisions(rec.id), {T.INTRO: _locked_decision()}, "fp"
        )  # a run changes nothing
        store.unlock_markers(rec.id, [T.INTRO])
        same = {T.INTRO: TypeDecision(T.INTRO, DecisionStatus.NO_EVIDENCE, (), None, store_mod.UNLOCKED_PENDING)}
        assert _decisions_changed(store, rec.id, store.get_decisions(rec.id), same, "fp")

    def test_unlock_leaves_an_unlocked_marker_and_its_decision_alone(self, store):
        """A mutant dropping ``AND locked=1`` from the DELETE would wipe a detected marker."""
        rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
        store.save_decisions(rec.id, {T.CREDITS: _decided(T.CREDITS, 1_290_000, 1_320_000)}, settings_fingerprint="f")
        assert store.unlock_markers(rec.id, [T.CREDITS]) == frozenset()
        assert store.get_markers(rec.id)[T.CREDITS][0].start_ms == 1_290_000
        assert store.get_decisions(rec.id)[T.CREDITS].status is DecisionStatus.DECIDED

    def test_unlock_only_touches_the_types_it_was_given(self, store):
        rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
        store.save_user_markers(
            rec.id,
            [Marker(T.INTRO, 1_000, 30_000, ("user",)), Marker(T.CREDITS, 1_290_000, 1_320_000, ("user",))],
            settings_fingerprint="fp",
        )
        assert store.unlock_markers(rec.id, [T.INTRO]) == frozenset({T.INTRO})
        assert set(store.get_locked(rec.id)) == {T.CREDITS}


def test_save_decisions_stores_the_proposals_own_sources(store):
    """The editor shows what a proposal was based on, and a proposal has no row in `markers`."""
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
    proposed = Marker(T.CREDITS, 1_290_000, 1_320_000, ("chapters", "theintrodb"))
    store.save_decisions(
        rec.id,
        {
            T.CREDITS: TypeDecision(T.CREDITS, DecisionStatus.NO_EVIDENCE, (), proposed, "sources disagree"),
            T.INTRO: TypeDecision(T.INTRO, DecisionStatus.NO_EVIDENCE, (), None, "nothing found"),
        },
        settings_fingerprint="f",
    )
    rows = store.get_decisions(rec.id)
    assert rows[T.CREDITS].decided_by == ("chapters", "theintrodb")
    assert rows[T.INTRO].decided_by == ()


def test_markers_hash_is_order_independent_and_sensitive_to_times():
    a = Marker(T.INTRO, 1, 2, ("x",))
    b = Marker(T.CREDITS, 3, 4, ("y",))
    assert MarkerStore.markers_hash([a, b]) == MarkerStore.markers_hash([b, a])
    assert MarkerStore.markers_hash([a]) != MarkerStore.markers_hash([Marker(T.INTRO, 1, 3, ("x",))])
    assert MarkerStore.markers_hash([a]) == MarkerStore.markers_hash([Marker(T.INTRO, 1, 2, ("other",))])


def test_publish_state_upsert_and_list(store):
    rec = store.upsert_file(_ident(), duration_ms=1, season_key=None, is_movie=False)
    first = [Marker(T.INTRO, 1, 5000, ("chapters",))]
    store.set_publish_state(rec.id, "jf-1", item_id="abc", markers=first, status="written")
    store.set_publish_state(rec.id, "jf-1", item_id="abc", markers=None, status="failed", message="plugin missing")
    row = store.get_publish_state(rec.id, "jf-1")
    assert (row.status, row.message, row.markers) == ("failed", "plugin missing", tuple(first))
    second = [Marker(T.INTRO, 2, 6000, ("chapters",))]
    store.set_publish_state(rec.id, "jf-1", item_id="abc", markers=second, status="written")
    row = store.get_publish_state(rec.id, "jf-1")
    assert (row.status, row.message, row.markers) == ("written", "", tuple(second))
    assert [r.server_id for r in store.publish_states(rec.id)] == ["jf-1"]
    assert store.get_publish_state(rec.id, "other") is None


def test_an_original_title_is_stored_and_a_listing_without_one_keeps_it(store):
    identity = FileIdentity("/m/Film.mkv", 100, 1)
    first = store.upsert_file(identity, duration_ms=600000, season_key=None, is_movie=True)
    assert first.original_title is None
    named = store.upsert_file(
        identity, duration_ms=600000, season_key=None, is_movie=True, original_title="PREZIDENTKA"
    )
    assert named.original_title == "PREZIDENTKA"
    again = store.upsert_file(identity, duration_ms=600000, season_key=None, is_movie=True)
    assert again.original_title == "PREZIDENTKA"
    replaced = store.upsert_file(
        FileIdentity("/m/Film.mkv", 200, 2), duration_ms=600000, season_key=None, is_movie=True
    )
    assert replaced.original_title == "PREZIDENTKA"


def test_source_usage_round_trip(store):
    store.record_source_usage("theintrodb", day="2026-09-13", used=83, limit=500, remaining=417)
    assert store.source_usage("theintrodb", "2026-09-13") == {"used": 83, "limit": 500, "remaining": 417}
    assert store.source_usage("theintrodb", "2026-09-14") is None


def test_concurrent_writers(store):
    errors = []

    def work(n):
        try:
            for i in range(20):
                rec = store.upsert_file(
                    _ident(f"/m/{n}/{i}.mkv"), duration_ms=1_000_000, season_key=None, is_movie=True
                )
                store.replace_evidence(rec.id, Source.SKIPDB, [Candidate(T.CREDITS, 900_000, None, Source.SKIPDB)])
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert count_rows(store, "files") == 160 and count_rows(store, "evidence") == 160


def test_persists_across_reopen(tmp_path):
    path = str(tmp_path / "markers.db")
    s = MarkerStore(path)
    rec = s.upsert_file(_ident(), duration_ms=5, season_key=None, is_movie=True)
    s.close()
    s2 = MarkerStore(path)
    assert s2.get_file(_ident().canonical_path).id == rec.id
    s2.close()


def test_identity_change_leaves_other_files_alone(store):
    """A mutant dropping a table from the invalidation loop, dropping its WHERE file_id=?,
    or scoping the unlocked-markers delete to all files rather than one, must fail this test."""
    rec = store.upsert_file(_ident("/m/a.mkv"), duration_ms=1_000_000, season_key=None, is_movie=True)
    other = store.upsert_file(_ident("/m/b.mkv"), duration_ms=1_000_000, season_key=None, is_movie=True)
    for r in (rec, other):
        store.replace_evidence(r.id, Source.SKIPDB, [Candidate(T.CREDITS, 900_000, None, Source.SKIPDB)])
        store.save_decisions(r.id, {T.CREDITS: _decided(T.CREDITS, 900_000, 1_000_000)}, settings_fingerprint="f")
        lock_marker(store, r.id, (Marker(T.INTRO, 1000, 30_000, ("user",), locked=True),))
        assert store.set_fingerprint(
            r.id, size=r.size, mtime_ns=r.mtime_ns, window="intro", start_s=0.0, length_s=10.0, algorithm=1, points=b""
        )

    store.upsert_file(_ident("/m/a.mkv", size=101), duration_ms=1_000_000, season_key=None, is_movie=True)

    assert store._conn.execute("SELECT COUNT(*) FROM fingerprints WHERE file_id=?", (rec.id,)).fetchone()[0] == 0
    assert store.get_evidence(rec.id) == []
    assert store.get_decisions(rec.id) == {}
    assert store.get_markers(rec.id) == {T.INTRO: (Marker(T.INTRO, 1000, 30_000, ("user",), locked=True),)}

    assert len(store.get_evidence(other.id)) == 1
    assert T.CREDITS in store.get_decisions(other.id)
    assert T.CREDITS in store.get_markers(other.id)
    assert T.INTRO in store.get_markers(other.id)
    assert count_rows(store, "fingerprints") == 1

    # A mutant dropping WHERE id=? from upsert_file's changed-branch UPDATE would blast every
    # file's row to A's new size/mtime/duration.
    other_file = store.get_file(other.canonical_path)
    assert (other_file.size, other_file.mtime_ns, other_file.duration_ms) == (100, 1, 1_000_000)


def test_evidence_version_is_stored_per_lookup_and_goes_with_its_rows(store):
    # Chapter rules and online parsers change; the version a lookup's rows were made with says whether to derive
    # them again.
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
    other = store.upsert_file(_ident("/m/other.mkv"), duration_ms=1_320_000, season_key=None, is_movie=False)
    chapter = Candidate(T.INTRO, 10_000, 30_000, Source.CHAPTERS, origin="Intro")
    plex = Candidate(T.INTRO, 1_000, 30_000, Source.SERVER_MARKERS, origin="plex-1")
    store.replace_evidence(rec.id, Source.CHAPTERS, [chapter], version=3)
    store.replace_evidence(other.id, Source.CHAPTERS, [chapter], version=3)
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [plex], origin="plex-1", version=1)
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1", version=2)
    store.replace_evidence(rec.id, Source.SKIPDB, [], detail="")
    assert store.evidence_version(rec.id, Source.CHAPTERS) == 3
    assert store.evidence_version(rec.id, Source.SERVER_MARKERS, "plex-1") == 1
    assert store.evidence_version(rec.id, Source.SERVER_MARKERS, "jf-1") == 2
    assert store.evidence_version(rec.id, Source.SERVER_MARKERS) is None
    assert store.evidence_version(rec.id, Source.SKIPDB) is None  # stored without a version

    store.replace_evidence(rec.id, Source.CHAPTERS, [chapter], version=4)
    assert store.evidence_version(rec.id, Source.CHAPTERS) == 4
    store.replace_evidence(rec.id, Source.CHAPTERS, [chapter])
    assert store.evidence_version(rec.id, Source.CHAPTERS) is None
    assert store.evidence_version(other.id, Source.CHAPTERS) == 3


def test_opening_the_store_does_not_load_the_server_clients():
    # markers.db is the lowest layer: its imports must not pull in the servers package or the publishers.
    code = (
        "import sys, media_preview_generator.markers.store; "
        "loaded = [m for m in sys.modules if m.startswith('media_preview_generator.servers') or '.publishers' in m]; "
        "sys.exit(', '.join(loaded) or 0)"
    )
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr


@pytest.mark.parametrize(
    ("source", "plugins", "copied_from"),
    [
        (Source.SERVER_MARKERS_IMPORTED, "SkipDB", "skipdb"),
        (Source.SERVER_MARKERS_IMPORTED, "TheIntroDB", "introdb"),
        (Source.SERVER_MARKERS_IMPORTED, "Ani-Skip Segments", "aniskip"),
        (Source.SERVER_MARKERS_IMPORTED, "SkipDB, TheIntroDB", ""),
        # a server's own markers are never a copy, whatever their row says
        (Source.SERVER_MARKERS, "SkipDB", ""),
    ],
)
def test_an_imported_copy_reads_back_the_database_its_detail_names(store, source, plugins, copied_from):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
    stored = Candidate(T.CREDITS, 1_241_000, None, Source.SERVER_MARKERS, origin="jf-1")
    store.replace_evidence(rec.id, source, [stored], origin="jf-1", detail=imported_detail(plugins), version=1)
    assert store.get_evidence(rec.id) == [
        Candidate(T.CREDITS, 1_241_000, None, source, origin="jf-1", copied_from=copied_from)
    ]


def test_an_answer_can_replace_another_sources_rows_under_the_same_origin(store):
    # A server read before an importer plugin was installed stored plain server markers; the next read of that server
    # stores them as imported copies instead, and nothing of the old answer may be left behind.
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
    plex = Candidate(T.INTRO, 1_000, 30_000, Source.SERVER_MARKERS, origin="plex-1")
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [plex], origin="plex-1", version=1)
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1", version=1)
    copy = Candidate(T.INTRO, 24_046, 114_105, Source.SERVER_MARKERS_IMPORTED, origin="jf-1")
    store.replace_evidence(
        rec.id,
        Source.SERVER_MARKERS_IMPORTED,
        [copy],
        origin="jf-1",
        detail="imported",
        version=2,
        also_replaces=(Source.SERVER_MARKERS,),
    )
    assert store.get_evidence(rec.id) == [plex, copy]
    assert [(r.source, r.origin, r.detail) for r in store.evidence_rows(rec.id)] == [
        (Source.SERVER_MARKERS, "plex-1", ""),
        (Source.SERVER_MARKERS_IMPORTED, "jf-1", "imported"),
    ]
    assert store.evidence_fetched_at(rec.id, Source.SERVER_MARKERS, "jf-1") is None
    assert store.evidence_version(rec.id, Source.SERVER_MARKERS, "jf-1") is None
    assert store.evidence_version(rec.id, Source.SERVER_MARKERS_IMPORTED, "jf-1") == 2
    assert store.evidence_version(rec.id, Source.SERVER_MARKERS, "plex-1") == 1


def test_evidence_scoping_by_source(store):
    """A mutant dropping the source (or origin) filter from evidence_fetched_at's WHERE
    clause, or from replace_evidence's DELETE, must fail this test."""
    rec = store.upsert_file(_ident(), duration_ms=1_000_000, season_key=None, is_movie=True)
    store.replace_evidence(rec.id, Source.CHAPTERS, [], detail="no chapters")
    assert store.evidence_fetched_at(rec.id, Source.THEINTRODB) is None
    assert store.evidence_fetched_at(rec.id, Source.SERVER_MARKERS, "plex-1") is None
    store.replace_evidence(rec.id, Source.SKIPDB, [Candidate(T.CREDITS, 900_000, None, Source.SKIPDB)])
    assert {r.source for r in store.evidence_rows(rec.id)} == {Source.CHAPTERS, Source.SKIPDB}


def test_get_locked_excludes_decided(store):
    """A mutant dropping the ``AND locked=1`` filter from _markers must fail this test."""
    rec = store.upsert_file(_ident(), duration_ms=1_000_000, season_key=None, is_movie=True)
    store.save_decisions(rec.id, {T.CREDITS: _decided(T.CREDITS, 900_000, 1_000_000)}, settings_fingerprint="f")
    assert store.get_locked(rec.id) == {}


def test_replace_evidence_chapters_share_one_key_regardless_of_titled_labels(store):
    """replace_evidence's delete/insert must key off the `origin` argument (the lookup key),
    never off each candidate's own `c.origin` (its label) -- otherwise replacing CHAPTERS again with
    differently-titled candidates accumulates duplicates instead of replacing."""
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
    first = Candidate(T.INTRO, 10_000, 30_000, Source.CHAPTERS, origin="Intro")
    store.replace_evidence(rec.id, Source.CHAPTERS, [first])
    assert store.get_evidence(rec.id) == [first]
    assert store.evidence_fetched_at(rec.id, Source.CHAPTERS) is not None

    second = Candidate(T.INTRO, 12_000, 32_000, Source.CHAPTERS, origin="Title Sequence")
    store.replace_evidence(rec.id, Source.CHAPTERS, [second])
    assert store.get_evidence(rec.id) == [second]  # only the second set remains -- labels round-trip
    assert store.evidence_fetched_at(rec.id, Source.CHAPTERS) is not None

    store.replace_evidence(rec.id, Source.CHAPTERS, [], detail="no chapters")
    assert store.get_evidence(rec.id) == []


def test_replace_evidence_server_markers_by_origin_replace_independently(store):
    """Two different server origins under the same source must not clobber each
    other, and evidence_fetched_at must be scoped to its own origin."""
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
    plex = Candidate(T.INTRO, 1_000, 2_000, Source.SERVER_MARKERS, origin="plex-1")
    jf = Candidate(T.INTRO, 3_000, 4_000, Source.SERVER_MARKERS, origin="jf-1")
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [plex], origin="plex-1")
    assert store.evidence_fetched_at(rec.id, Source.SERVER_MARKERS, "plex-1") is not None
    assert store.evidence_fetched_at(rec.id, Source.SERVER_MARKERS, "jf-1") is None

    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [jf], origin="jf-1")
    assert store.evidence_fetched_at(rec.id, Source.SERVER_MARKERS, "jf-1") is not None
    assert {c.origin for c in store.get_evidence(rec.id)} == {"plex-1", "jf-1"}

    replacement = Candidate(T.INTRO, 9_000, 9_500, Source.SERVER_MARKERS, origin="plex-1")
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [replacement], origin="plex-1")
    evidence = store.get_evidence(rec.id)
    assert len(evidence) == 2
    assert replacement in evidence and jf in evidence


@pytest.mark.parametrize("change", [{"size": 101}, {"mtime_ns": 2}])
def test_identity_change_with_unknown_duration_stores_null(store, change):
    """A changed identity with duration_ms=None must not COALESCE the stale old duration."""
    store.upsert_file(_ident(), duration_ms=1_000_000, season_key=None, is_movie=False)
    changed = store.upsert_file(_ident(**change), duration_ms=None, season_key=None, is_movie=False)
    assert changed.duration_ms is None


def test_unchanged_identity_with_no_duration_keeps_previous_value(store):
    """An unchanged identity must still COALESCE, unlike the changed-identity case above."""
    store.upsert_file(_ident(), duration_ms=1_000_000, season_key=None, is_movie=False)
    same = store.upsert_file(_ident(), duration_ms=None, season_key=None, is_movie=False)
    assert same.duration_ms == 1_000_000


def test_nested_tx_on_same_thread_raises_and_store_stays_usable(store):
    with store._tx():
        with pytest.raises(RuntimeError, match="nested MarkerStore transaction"):
            with store._tx():
                pass
    store.upsert_file(_ident("/m/after-nested.mkv"), duration_ms=1, season_key=None, is_movie=False)
    assert store.get_file("/m/after-nested.mkv") is not None


def test_failed_rollback_is_swallowed_and_recovered_by_the_next_tx(store):
    class Boom(Exception):
        pass

    store._conn = _FailOnce(store._conn, "ROLLBACK")
    with pytest.raises(Boom):
        with store._tx() as conn:
            conn.execute(
                "INSERT INTO files (canonical_path, size, mtime_ns, updated_at) VALUES (?,?,?,?)",
                ("/m/rollback-fails.mkv", 1, 1, "now"),
            )
            raise Boom()
    # The real ROLLBACK failed once (swallowed): the underlying transaction is still technically open.
    # The next _tx() call's own in_transaction guard must notice and clear it before starting fresh.
    store.upsert_file(_ident("/m/after-failed-rollback.mkv"), duration_ms=1, season_key=None, is_movie=False)
    assert store.get_file("/m/after-failed-rollback.mkv") is not None
    assert store.get_file("/m/rollback-fails.mkv") is None


def test_tx_body_exception_rolls_back_earlier_statements_of_the_same_tx(store):
    with pytest.raises(sqlite3.IntegrityError):
        with store._tx() as conn:
            conn.execute(
                "INSERT INTO files (canonical_path, size, mtime_ns, updated_at) VALUES (?,?,?,?)",
                ("/m/rollback-me.mkv", 1, 1, "now"),
            )
            # Same canonical_path again -- UNIQUE violation raised mid-transaction.
            conn.execute(
                "INSERT INTO files (canonical_path, size, mtime_ns, updated_at) VALUES (?,?,?,?)",
                ("/m/rollback-me.mkv", 1, 1, "now"),
            )
    assert store.get_file("/m/rollback-me.mkv") is None


def test_clock_is_used_for_every_written_timestamp(tmp_path):
    fixed = datetime(2026, 9, 13, 12, 0, 0, tzinfo=UTC)
    s = MarkerStore(str(tmp_path / "markers.db"), clock=lambda: fixed)
    try:
        rec = s.upsert_file(_ident(), duration_ms=1_000_000, season_key=None, is_movie=False)
        s.replace_evidence(rec.id, Source.SKIPDB, [Candidate(T.CREDITS, 900_000, None, Source.SKIPDB)])
        s.save_decisions(rec.id, {T.CREDITS: _decided(T.CREDITS, 900_000, 1_000_000)}, settings_fingerprint="f")
        s.set_publish_state(
            rec.id,
            "plex-1",
            item_id="1",
            markers=[Marker(T.CREDITS, 900_000, 1_000_000, ("chapters",))],
            status="written",
        )
        s.record_source_usage("theintrodb", day="2026-09-13", used=1, limit=2, remaining=1)

        assert s.evidence_fetched_at(rec.id, Source.SKIPDB) == fixed
        assert s.get_decisions(rec.id)[T.CREDITS].decided_at == fixed.isoformat()
        pub = s.get_publish_state(rec.id, "plex-1")
        assert pub.updated_at == fixed.isoformat()
        usage_row = s._conn.execute(
            "SELECT updated_at FROM source_usage WHERE source=? AND day=?", ("theintrodb", "2026-09-13")
        ).fetchone()
        assert usage_row["updated_at"] == fixed.isoformat()
    finally:
        s.close()


def test_get_marker_store_is_a_singleton_ignoring_later_config_dir(tmp_path, monkeypatch):
    reset_marker_store()
    try:
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "first"))
        a = get_marker_store()
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "second"))
        assert get_marker_store() is a
        assert a.db_path == str(tmp_path / "first" / "markers.db")
    finally:
        reset_marker_store()


def test_get_marker_store_opens_under_config_dir(tmp_path, monkeypatch):
    reset_marker_store()
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    try:
        s = get_marker_store()
        assert s.db_path == str(tmp_path / "markers.db")
    finally:
        reset_marker_store()


def test_get_marker_store_created_once_under_concurrent_first_access(tmp_path, monkeypatch):
    reset_marker_store()
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    n = 32
    barrier = threading.Barrier(n)
    stores: list[MarkerStore] = []
    append_lock = threading.Lock()

    def worker():
        barrier.wait()
        s = get_marker_store()
        with append_lock:
            stores.append(s)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        assert len(stores) == n
        assert len({id(s) for s in stores}) == 1
    finally:
        reset_marker_store()


def test_publish_states_scoped_to_file(store):
    """A mutant dropping WHERE file_id=? from publish_states must fail this test."""
    a = store.upsert_file(_ident("/m/a.mkv"), duration_ms=1, season_key=None, is_movie=False)
    b = store.upsert_file(_ident("/m/b.mkv"), duration_ms=1, season_key=None, is_movie=False)
    store.set_publish_state(a.id, "plex-1", item_id="1", markers=[Marker(T.INTRO, 1, 2, ("x",))], status="written")
    store.set_publish_state(b.id, "plex-1", item_id="2", markers=[Marker(T.INTRO, 3, 4, ("y",))], status="written")
    assert [r.item_id for r in store.publish_states(a.id)] == ["1"]
    assert [r.item_id for r in store.publish_states(b.id)] == ["2"]


def test_get_file_scoped_to_path(store):
    a = store.upsert_file(_ident("/m/a.mkv"), duration_ms=1, season_key=None, is_movie=False)
    b = store.upsert_file(_ident("/m/b.mkv"), duration_ms=2, season_key="/m", is_movie=True)
    assert store.get_file("/m/a.mkv").id == a.id
    assert store.get_file("/m/b.mkv").id == b.id
    assert store.get_file("/m/a.mkv").duration_ms == 1
    assert store.get_file("/m/b.mkv").duration_ms == 2


def test_file_record_exposes_size_mtime_season_and_is_movie(store):
    rec = store.upsert_file(
        _ident(size=555, mtime_ns=777), duration_ms=1, season_key="/m/Show/Season 01", is_movie=True
    )
    assert (rec.size, rec.mtime_ns, rec.season_key, rec.is_movie) == (555, 777, "/m/Show/Season 01", True)


def test_unchanged_upsert_on_one_file_does_not_touch_another_files_row(store):
    """A mutant dropping WHERE id=? from upsert_file's UNCHANGED-branch UPDATE would blast
    every file's duration_ms to the same COALESCE(?, duration_ms) value."""
    a = store.upsert_file(_ident("/m/a.mkv"), duration_ms=1_000_000, season_key=None, is_movie=False)
    store.upsert_file(_ident("/m/b.mkv"), duration_ms=2_000_000, season_key=None, is_movie=False)
    same = store.upsert_file(_ident("/m/a.mkv"), duration_ms=9_999_999, season_key=None, is_movie=False)
    assert same.id == a.id
    assert store.get_file("/m/a.mkv").duration_ms == 9_999_999
    assert store.get_file("/m/b.mkv").duration_ms == 2_000_000


def test_locked_marker_on_one_file_does_not_block_decisions_for_another(store):
    """A mutant dropping file_id from save_decisions' locked check would make A's lock
    look like it also covers B, silently dropping B's decided marker."""
    a = store.upsert_file(_ident("/m/a.mkv"), duration_ms=1_000_000, season_key=None, is_movie=False)
    b = store.upsert_file(_ident("/m/b.mkv"), duration_ms=1_000_000, season_key=None, is_movie=False)
    lock_marker(store, a.id, (Marker(T.INTRO, 1000, 30_000, ("user",), locked=True),))
    store.save_decisions(b.id, {T.INTRO: _decided(T.INTRO, 5_000, 25_000)}, settings_fingerprint="f")
    assert store.get_markers(b.id) == {T.INTRO: (Marker(T.INTRO, 5_000, 25_000, ("chapters",)),)}


def test_no_evidence_decision_on_one_file_does_not_delete_another_files_marker(store):
    """A mutant dropping file_id from save_decisions' unlocked-marker DELETE would
    delete B's marker when A's same-type decision ends with no evidence."""
    a = store.upsert_file(_ident("/m/a.mkv"), duration_ms=1_000_000, season_key=None, is_movie=False)
    b = store.upsert_file(_ident("/m/b.mkv"), duration_ms=1_000_000, season_key=None, is_movie=False)
    store.save_decisions(b.id, {T.INTRO: _decided(T.INTRO, 5_000, 25_000)}, settings_fingerprint="f")
    store.save_decisions(
        a.id,
        {T.INTRO: TypeDecision(T.INTRO, DecisionStatus.NO_EVIDENCE, (), None, "no agreement")},
        settings_fingerprint="f",
    )
    assert store.get_markers(b.id) == {T.INTRO: (Marker(T.INTRO, 5_000, 25_000, ("chapters",)),)}


def test_get_evidence_falls_back_to_lookup_key_when_label_is_empty(store):
    rec = store.upsert_file(_ident(), duration_ms=1_320_000, season_key=None, is_movie=False)
    c = Candidate(T.INTRO, 1_000, 2_000, Source.SERVER_MARKERS, origin="")
    store.replace_evidence(rec.id, Source.SERVER_MARKERS, [c], origin="plex-1")
    assert store.get_evidence(rec.id)[0].origin == "plex-1"


def test_item_publish_state_matrix(store):
    # Plex serves one marker set per item across its versions, so what we last left there is kept per server item.
    intro = Marker(T.INTRO, 1, 5000, ("chapters",))
    credits = Marker(T.CREDITS, 9000, 12000, ("chapters",))
    assert store.get_item_publish_state("plex-1", "42") is None
    assert store.published_to_item("plex-1", "42") is False

    store.set_item_publish_state("plex-1", "42", None, "failed")  # the first write failed: nothing of ours known
    row = store.get_item_publish_state("plex-1", "42")
    assert (row.markers, row.status) == ((), "failed")
    assert store.published_to_item("plex-1", "42") is False

    store.set_item_publish_state("plex-1", "42", [credits, intro], "written")
    row = store.get_item_publish_state("plex-1", "42")
    assert (row.server_id, row.item_id, row.markers, row.status) == ("plex-1", "42", (intro, credits), "written")
    assert store.published_to_item("plex-1", "42") is True
    assert store.published_to_item("plex-2", "42") is False
    assert store.published_to_item("plex-1", "43") is False

    written_version = row.version
    store.set_item_publish_state("plex-1", "42", [intro, credits], "written")
    assert store.get_item_publish_state("plex-1", "42").version == written_version  # nothing changed

    store.set_item_publish_state("plex-1", "42", None, "failed")  # a later failure keeps what is still there
    row = store.get_item_publish_state("plex-1", "42")
    assert (row.markers, row.status) == ((intro, credits), "failed") and row.version > written_version
    assert store.published_to_item("plex-1", "42") is True

    failed_version = row.version
    store.set_item_publish_state("plex-1", "42", [], "written")
    row = store.get_item_publish_state("plex-1", "42")
    assert (row.markers, row.status) == ((), "written") and row.version > failed_version
    assert store.published_to_item("plex-1", "42") is False

    # Every type Plex keeps as its own: still an item this app published to, so its markers
    # (possibly ours beside Plex's) are never read back as a second opinion.
    store.set_item_publish_state("plex-1", "42", [], "written", kept_types={T.INTRO})
    assert store.published_to_item("plex-1", "42") is True


def test_item_publish_state_version_follows_what_the_server_shows_not_who_decided(store):
    # Two versions that agree on the times but were decided by different sources (or one is locked) leave the item
    # showing the same markers; a version bump there would make each version's next run write the item again.
    intro = Marker(T.INTRO, 1000, 5000, ("chapters",))
    store.set_item_publish_state("plex-1", "42", [intro], "written")
    version = store.get_item_publish_state("plex-1", "42").version
    for same_times in (
        Marker(T.INTRO, 1000, 5000, ("theintrodb", "chapters")),
        Marker(T.INTRO, 1000, 5000, ("user",), locked=True),
    ):
        assert store.set_item_publish_state("plex-1", "42", [same_times], "written") == version
        assert store.get_item_publish_state("plex-1", "42").version == version
    for moved in (
        Marker(T.INTRO, 1001, 5000, ("chapters",)),
        Marker(T.INTRO, 1001, 5001, ("chapters",)),
        Marker(T.CREDITS, 1001, 5001, ("chapters",)),
    ):
        bumped = store.set_item_publish_state("plex-1", "42", [moved], "written")
        assert bumped == version + 1 and store.get_item_publish_state("plex-1", "42").markers == (moved,)
        version = bumped
    assert (
        store.set_item_publish_state("plex-1", "42", [Marker(T.CREDITS, 1001, 5001, ("x",))], "failed") == version + 1
    )


def test_item_publish_state_outlives_file_changes_and_file_rows(store):
    # The rows describe the server item, not a file version: a replaced or removed file doesn't take our markers off.
    rec = store.upsert_file(_ident("/m/Movie/A.mkv"), duration_ms=1, season_key=None, is_movie=True)
    intro = Marker(T.INTRO, 1, 5000, ("chapters",))
    store.set_item_publish_state("plex-1", "42", [intro], "written")
    before = store.get_item_publish_state("plex-1", "42")
    store.upsert_file(_ident("/m/Movie/A.mkv", size=999), duration_ms=None, season_key=None, is_movie=True)
    assert store.get_item_publish_state("plex-1", "42") == before
    with store._tx() as conn:
        conn.execute("DELETE FROM files WHERE id=?", (rec.id,))
    assert store.get_item_publish_state("plex-1", "42") == before
    assert store.published_to_item("plex-1", "42") is True


def test_publish_basis_is_per_file_and_server_and_goes_with_the_file_version(store):
    rec = store.upsert_file(_ident("/m/Movie/A.mkv"), duration_ms=1, season_key=None, is_movie=True)
    other = store.upsert_file(_ident("/m/Movie/B.mkv"), duration_ms=1, season_key=None, is_movie=True)
    assert store.get_publish_basis(rec.id, "plex-1") is None
    store.set_publish_basis(rec.id, "plex-1", decided_hash="abc", item_version=3)
    store.set_publish_basis(rec.id, "jellyfin-1", decided_hash="def", item_version=1)
    store.set_publish_basis(other.id, "plex-1", decided_hash="ghi", item_version=3)
    store.set_publish_basis(rec.id, "plex-1", decided_hash="abc2", item_version=4)
    assert store.get_publish_basis(rec.id, "plex-1") == ("abc2", 4)
    assert store.get_publish_basis(rec.id, "jellyfin-1") == ("def", 1)
    store.upsert_file(_ident("/m/Movie/A.mkv"), duration_ms=None, season_key=None, is_movie=True)
    assert store.get_publish_basis(rec.id, "plex-1") == ("abc2", 4)  # unchanged file
    store.upsert_file(_ident("/m/Movie/A.mkv", size=5), duration_ms=None, season_key=None, is_movie=True)
    assert store.get_publish_basis(rec.id, "plex-1") is None  # a replaced file is published again
    assert store.get_publish_basis(rec.id, "jellyfin-1") is None
    assert store.get_publish_basis(other.id, "plex-1") == ("ghi", 3)
    with store._tx() as conn:
        conn.execute("DELETE FROM files WHERE id=?", (other.id,))
    assert store.get_publish_basis(other.id, "plex-1") is None


def test_server_kind_is_kept_while_the_file_is_unchanged_and_cleared_when_it_changes(store):
    rec = store.upsert_file(_ident(), duration_ms=1, season_key=None, is_movie=True)
    other = store.upsert_file(_ident("/m/Other.mkv"), duration_ms=1, season_key=None, is_movie=True)
    assert store.get_server_kind(rec.id) is None
    store.set_server_kind(rec.id, "episode")
    store.set_server_kind(other.id, "movie")
    store.set_server_kind(rec.id, "unknown")
    assert store.get_server_kind(rec.id) == "unknown"
    store.upsert_file(_ident(), duration_ms=None, season_key=None, is_movie=True)
    assert store.get_server_kind(rec.id) == "unknown"  # same size + mtime
    store.upsert_file(_ident(size=999), duration_ms=None, season_key=None, is_movie=True)
    assert store.get_server_kind(rec.id) is None  # a replaced file is confirmed again
    assert store.get_server_kind(other.id) == "movie"


def test_server_kind_table_is_created_on_an_existing_database(tmp_path):
    path = str(tmp_path / "markers.db")
    raw = sqlite3.connect(path)
    for stmt in store_mod._SCHEMA:
        if "server_kinds" not in stmt:
            raw.execute(stmt)
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', ?)", (str(store_mod.SCHEMA_VERSION),))
    raw.commit()
    raw.close()
    s = MarkerStore(path)
    try:
        rec = s.upsert_file(_ident(), duration_ms=1, season_key=None, is_movie=False)
        s.set_server_kind(rec.id, "movie")
        assert s.get_server_kind(rec.id) == "movie"
    finally:
        s.close()


def test_server_kind_goes_with_a_removed_file_row(store):
    # SQLite reuses the highest rowid after it is deleted: a new file must not inherit the removed file's kind.
    rec = store.upsert_file(_ident("/m/Gone.mkv"), duration_ms=1, season_key=None, is_movie=False)
    store.set_server_kind(rec.id, "episode")
    with store._tx() as conn:
        conn.execute("DELETE FROM files WHERE id=?", (rec.id,))
    assert store.get_server_kind(rec.id) is None
    new = store.upsert_file(_ident("/m/New.mkv"), duration_ms=1, season_key=None, is_movie=True)
    assert new.id == rec.id
    assert store.get_server_kind(new.id) is None


def test_item_publish_state_remembers_the_types_plex_keeps(tmp_path):
    # "Keep Plex's": once Plex's own detection replaced our marker of a type, that type stays Plex's on every path
    # until the server is switched back to restore or Plex's rows for it go away.
    path = str(tmp_path / "kept.db")
    store = MarkerStore(path)
    credits = Marker(T.CREDITS, 9000, 12000, ("chapters",))
    try:
        version = store.set_item_publish_state("plex-1", "42", [credits], "written", kept_types={T.INTRO})
        row = store.get_item_publish_state("plex-1", "42")
        assert (row.markers, row.kept_types) == ((credits,), frozenset({T.INTRO}))
        # Not given: what was kept stays (a failed write, or a caller that doesn't know).
        assert store.set_item_publish_state("plex-1", "42", [credits], "written") == version
        store.set_item_publish_state("plex-1", "42", None, "failed")
        assert store.get_item_publish_state("plex-1", "42").kept_types == frozenset({T.INTRO})
        failed = store.get_item_publish_state("plex-1", "42").version
        # A change in what is kept is a change on the item: siblings must look again.
        released = store.set_item_publish_state("plex-1", "42", [credits], "failed", kept_types=())
        assert released == failed + 1 and store.get_item_publish_state("plex-1", "42").kept_types == frozenset()
        store.set_item_publish_state("plex-1", "42", [credits], "written", kept_types={T.CREDITS, T.INTRO})
        assert store.get_item_publish_state("plex-1", "43") is None
        assert store.get_item_publish_state("plex-2", "42") is None
    finally:
        store.close()
    reopened = MarkerStore(path)
    try:
        assert reopened.get_item_publish_state("plex-1", "42").kept_types == frozenset({T.INTRO, T.CREDITS})
    finally:
        reopened.close()


def test_a_store_made_before_kept_types_opens_with_nothing_kept(tmp_path):
    path = str(tmp_path / "old.db")
    store = MarkerStore(path)
    store.set_item_publish_state("plex-1", "42", [Marker(T.INTRO, 1, 5000, ("chapters",))], "written")
    store._conn.execute("DROP TABLE item_kept_types")
    store.close()
    reopened = MarkerStore(path)
    try:
        row = reopened.get_item_publish_state("plex-1", "42")
        assert row.kept_types == frozenset() and len(row.markers) == 1
    finally:
        reopened.close()


class TestItemFiles:
    MARKER = Marker(MarkerType.INTRO, 1_000, 30_000, ("chapters",))

    def test_recorded_sorted_without_bumping_the_version_and_kept_after_a_failure(self, store):
        v1 = store.set_item_publish_state("plex-1", "7", [self.MARKER], "written", item_files=["/b.mkv", "/a.mkv"])
        row = store.get_item_publish_state("plex-1", "7")
        assert row.item_files == ("/a.mkv", "/b.mkv") and row.version == v1
        v2 = store.set_item_publish_state("plex-1", "7", [self.MARKER], "written", item_files=["/a.mkv"])
        assert v2 == v1 and store.get_item_publish_state("plex-1", "7").item_files == ("/a.mkv",)
        store.set_item_publish_state("plex-1", "7", None, "failed")
        assert store.get_item_publish_state("plex-1", "7").item_files == ("/a.mkv",)

    def test_rows_without_recorded_files_read_as_unknown(self, store):
        store.set_item_publish_state("jf-1", "abc", [self.MARKER], "written")
        assert store.get_item_publish_state("jf-1", "abc").item_files is None


class TestPublishedItems:
    MARKER = Marker(MarkerType.INTRO, 1_000, 30_000, ("chapters",))

    def test_written_items_with_markers_or_kept_types_and_their_files(self, store):
        m = self.MARKER
        a = store.upsert_file(FileIdentity("/m/b.mkv", 1, 1), duration_ms=1, season_key=None, is_movie=False)
        b = store.upsert_file(FileIdentity("/m/a.mkv", 1, 1), duration_ms=1, season_key=None, is_movie=False)
        for rec in (a, b):
            store.set_publish_state(rec.id, "plex-1", item_id="7", markers=[m], status="written")
        store.set_item_publish_state("plex-1", "7", [m], "written", item_files=["/m/b.mkv", "/m/a.mkv"])
        store.set_item_publish_state("plex-1", "8", [], "written", kept_types={MarkerType.CREDITS})
        store.set_item_publish_state("plex-1", "9", [], "written")
        store.set_item_publish_state("plex-1", "10", [m], "failed")
        store.set_item_publish_state("jf-1", "11", [m], "written")
        rows = store.published_items("plex-1")
        assert rows == [store.get_item_publish_state("plex-1", "7"), store.get_item_publish_state("plex-1", "8")]
        assert rows[0].item_files == ("/m/a.mkv", "/m/b.mkv") and rows[1].kept_types == frozenset({MarkerType.CREDITS})
        assert store.files_for_item("plex-1", "7") == ["/m/a.mkv", "/m/b.mkv"]
        assert store.files_for_item("plex-1", "8") == []
        assert store.files_for_item("jf-1", "7") == []

    def test_a_failed_write_after_a_success_is_not_listed(self, store):
        store.set_item_publish_state("plex-1", "7", [self.MARKER], "written")
        store.set_item_publish_state("plex-1", "7", None, "failed")
        assert store.published_items("plex-1") == []

    def test_files_for_an_item_are_looked_up_by_index(self, store):
        store.files_for_item("plex-1", "7")  # pools the reader that is traced
        (reader,) = store._readers
        statements: list[str] = []
        reader.set_trace_callback(statements.append)
        store.files_for_item("plex-1", "7")
        (query,) = statements
        plan = reader.execute(f"EXPLAIN QUERY PLAN {query}").fetchall()
        assert any("idx_publish_state_item" in str(tuple(row)) for row in plan)


class TestUndeliveredLocks:
    """Check servers must find a user's locked edit that a server never received."""

    LOCKED = Marker(MarkerType.INTRO, 1_000, 30_000, ("user",), locked=True)

    def _file(self, store, path="/m/a.mkv", *, locked=True):
        rec = store.upsert_file(FileIdentity(path, 1, 1), duration_ms=120_000, season_key=None, is_movie=False)
        if locked:
            store.save_user_markers(rec.id, [self.LOCKED], settings_fingerprint="fp")
        return rec

    @pytest.mark.parametrize(
        ("status", "listed"),
        [("failed", True), ("skipped", True), ("waiting", False), ("written", False)],
        ids=lambda v: str(v),
    )
    def test_a_locked_file_is_listed_for_the_servers_whose_last_publish_did_not_land(self, store, status, listed):
        rec = self._file(store)
        store.set_publish_state(rec.id, "jf-1", item_id="7", markers=None, status=status)
        assert store.files_with_undelivered_locks(["jf-1"]) == ([("/m/a.mkv", "jf-1")] if listed else [])

    def test_a_file_nobody_locked_is_never_listed(self, store):
        rec = self._file(store, locked=False)
        store.set_publish_state(rec.id, "jf-1", item_id="7", markers=None, status="failed")
        assert store.files_with_undelivered_locks(["jf-1"]) == []

    def test_unlocking_takes_the_file_off_the_list(self, store):
        rec = self._file(store)
        store.set_publish_state(rec.id, "jf-1", item_id="7", markers=None, status="failed")
        store.unlock_markers(rec.id, [MarkerType.INTRO])
        assert store.files_with_undelivered_locks(["jf-1"]) == []

    def test_only_the_servers_asked_for_count_and_each_pair_is_listed_once(self, store):
        b, a = self._file(store, "/m/b.mkv"), self._file(store, "/m/a.mkv")
        for rec in (a, b):
            store.set_publish_state(rec.id, "jf-1", item_id="7", markers=None, status="failed")
            store.set_publish_state(rec.id, "emby-1", item_id="7", markers=None, status="skipped")
            store.set_publish_state(rec.id, "plex-1", item_id="7", markers=None, status="failed")
        assert sorted(store.files_with_undelivered_locks(["jf-1", "emby-1"])) == [
            ("/m/a.mkv", "emby-1"),
            ("/m/a.mkv", "jf-1"),
            ("/m/b.mkv", "emby-1"),
            ("/m/b.mkv", "jf-1"),
        ]

    def test_the_longest_untried_come_first_whatever_their_path(self, tmp_path):
        clock = {"t": datetime(2026, 1, 1, tzinfo=UTC)}
        store = MarkerStore(str(tmp_path / "turns.db"), clock=lambda: clock["t"])
        a, b = self._file(store, "/m/a.mkv"), self._file(store, "/m/b.mkv")
        for day, rec in ((0, a), (1, b), (2, a)):  # a was tried again after b
            clock["t"] = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day)
            store.set_publish_state(rec.id, "jf-1", item_id="7", markers=None, status="skipped")
        assert store.files_with_undelivered_locks(["jf-1"]) == [("/m/b.mkv", "jf-1"), ("/m/a.mkv", "jf-1")]
        store.close()

    def test_no_servers_lists_nothing(self, store):
        rec = self._file(store)
        store.set_publish_state(rec.id, "jf-1", item_id="7", markers=None, status="failed")
        assert store.files_with_undelivered_locks([]) == []


class TestServerRechecks:
    """Decided files whose server answered "no markers", taken by Check servers on a backoff: 1, 2, 4, 8, 16 days."""

    NOW = datetime(2026, 9, 15, 12, 0, tzinfo=UTC)
    CREDITS = Marker(MarkerType.CREDITS, 900_000, 1_000_000, ("introdb", "skipdb"))
    AFTER = tuple(timedelta(days=d) for d in (1, 2, 4, 8, 16))

    @pytest.fixture
    def clock(self):
        return {"t": self.NOW - timedelta(days=2)}

    @pytest.fixture
    def cstore(self, tmp_path, clock):
        s = MarkerStore(str(tmp_path / "clocked.db"), clock=lambda: clock["t"])
        yield s
        s.close()

    def _file(self, store, path, *, decisions=None, answers=None):
        rec = store.upsert_file(FileIdentity(path, 1, 1), duration_ms=1_000_000, season_key=None, is_movie=True)
        credits = {MarkerType.CREDITS: _decided(MarkerType.CREDITS, 900_000, 1_000_000)}
        decisions = credits if decisions is None else decisions
        if decisions:
            store.save_decisions(rec.id, decisions, settings_fingerprint="f")
        for server_id, candidates in (answers if answers is not None else {"jf-1": []}).items():
            store.replace_evidence(rec.id, Source.SERVER_MARKERS, candidates, origin=server_id)
        return rec

    def _take(self, store, clock, servers=("jf-1",), limit=10):
        """What a Check servers run lists, marked taken as once each file ran: the files, sorted, each once."""
        due = store.server_rechecks_due(list(servers), now=clock["t"], after=self.AFTER, limit=limit)
        store.mark_server_rechecks_taken(due)
        return sorted({path for path, _server_id in due})

    def _rereads(self, store, rec, server_id="jf-1"):
        row = store._conn.execute(
            "SELECT rereads FROM server_marker_rereads WHERE file_id=? AND server_id=?", (rec.id, server_id)
        ).fetchone()
        return None if row is None else row["rereads"]

    def test_an_empty_answer_is_taken_again_after_1_2_4_8_and_16_days_then_never(self, cstore, clock):
        # Each time the job reads the server again and it still has nothing, the next check waits twice as long.
        start = self.NOW - timedelta(days=2)
        clock["t"] = start
        rec = self._file(cstore, "/m/a.mkv")
        taken_on = []
        for hour in range(0, 24 * 40, 6):
            clock["t"] = start + timedelta(hours=hour)
            if self._take(cstore, clock) == ["/m/a.mkv"]:
                taken_on.append(hour / 24)
                cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1")  # read again: still empty
        # The first read is the stored answer (day 0); re-reads land 1, 2, 4, 8 and 16 days after the one before.
        assert [round(day - prev, 2) for prev, day in zip([0.0, *taken_on], taken_on, strict=False)] == [
            1.25, 2.25, 4.25, 8.25, 16.25,
        ]  # fmt: skip
        assert self._rereads(cstore, rec) == 5

    def test_listing_what_is_due_takes_nothing(self, cstore, clock):
        # A run cancelled before the file ran leaves it due at once, first in line.
        self._file(cstore, "/m/a.mkv")
        clock["t"] = self.NOW
        due = cstore.server_rechecks_due(["jf-1"], now=clock["t"], after=self.AFTER, limit=10)
        assert due == [("/m/a.mkv", "jf-1")]
        assert cstore.server_rechecks_due(["jf-1"], now=clock["t"], after=self.AFTER, limit=10) == due
        assert cstore._conn.execute("SELECT COUNT(*) FROM server_marker_rereads").fetchone()[0] == 0

    def test_marking_taken_keeps_nothing_for_an_answer_that_has_markers_by_then(self, cstore, clock):
        # The run's re-read found markers (the rows go with them): the mark after it mustn't bring a row back.
        rec = self._file(cstore, "/m/a.mkv")
        clock["t"] = self.NOW
        due = cstore.server_rechecks_due(["jf-1"], now=clock["t"], after=self.AFTER, limit=10)
        found = [Candidate(MarkerType.CREDITS, 950_000, None, Source.SERVER_MARKERS)]
        cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, found, origin="jf-1")
        cstore.mark_server_rechecks_taken([*due, ("/m/unknown.mkv", "jf-1")])
        assert cstore._conn.execute("SELECT COUNT(*) FROM server_marker_rereads").fetchone()[0] == 0

    def test_being_taken_doesnt_count_as_a_re_read(self, cstore, clock):
        # A file taken but whose server wasn't read (gone from disk, not in that server's library) is taken again a day
        # later on the same step.
        rec = self._file(cstore, "/m/a.mkv")
        clock["t"] = self.NOW
        assert self._take(cstore, clock) == ["/m/a.mkv"]
        assert self._take(cstore, clock) == []
        clock["t"] = self.NOW + timedelta(hours=23)
        assert self._take(cstore, clock) == []
        clock["t"] = self.NOW + timedelta(days=1, seconds=1)
        assert self._take(cstore, clock) == ["/m/a.mkv"]
        assert self._rereads(cstore, rec) == 0

    def test_the_first_read_isnt_a_re_read(self, cstore, clock):
        rec = self._file(cstore, "/m/a.mkv")
        assert self._rereads(cstore, rec) is None
        cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1")
        assert self._rereads(cstore, rec) == 1

    @pytest.mark.parametrize("reset", ["server-answers-with-markers", "file-changed-on-disk"])
    def test_the_count_starts_again(self, cstore, clock, reset):
        rec = self._file(cstore, "/m/a.mkv")
        for _ in range(5):
            cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1")
        clock["t"] = self.NOW + timedelta(days=40)
        assert self._take(cstore, clock) == []  # capped
        if reset == "server-answers-with-markers":
            found = [Candidate(MarkerType.CREDITS, 950_000, None, Source.SERVER_MARKERS)]
            cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, found, origin="jf-1")
            assert self._rereads(cstore, rec) is None
            cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1")  # its detection went away
            assert self._rereads(cstore, rec) is None  # the answer before had markers: not a re-read of "nothing"
        else:
            cstore.upsert_file(FileIdentity("/m/a.mkv", 2, 2), duration_ms=1_000_000, season_key=None, is_movie=True)
            assert self._rereads(cstore, rec) is None
            cstore.save_decisions(rec.id, {MarkerType.CREDITS: _decided(MarkerType.CREDITS, 900_000, 1_000_000)},
                                  settings_fingerprint="f")  # fmt: skip
            cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1")
        clock["t"] += timedelta(days=1, seconds=1)
        assert self._take(cstore, clock) == ["/m/a.mkv"]

    def test_a_re_read_that_fails_counts_and_moves_the_backoff_without_replacing_the_answer(self, cstore, clock):
        # An unusable answer (another cut on the item, a read that always fails) is taken on the same steps and cap.
        start = self.NOW - timedelta(days=2)
        clock["t"] = start
        rec = self._file(cstore, "/m/a.mkv", answers={})
        cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1", detail="unusable")
        stored = cstore.evidence_rows(rec.id)
        taken_on = []
        for hour in range(0, 24 * 60, 6):
            clock["t"] = start + timedelta(hours=hour)
            if self._take(cstore, clock) == ["/m/a.mkv"]:
                taken_on.append(hour / 24)
                cstore.count_failed_server_reread(rec.id, "jf-1")  # read again: failed again
                assert cstore.server_recheck_due(rec.id, "jf-1", now=clock["t"], after=self.AFTER) is False
        assert [round(day - prev, 2) for prev, day in zip([0.0, *taken_on], taken_on, strict=False)] == [
            1.25, 2.25, 4.25, 8.25, 16.25,
        ]  # fmt: skip
        assert self._rereads(cstore, rec) == 5
        assert cstore.evidence_rows(rec.id) == stored  # the answer itself is kept as it was

    def test_the_backoff_counts_from_a_failed_re_read_long_after_the_answer(self, cstore, clock):
        # The answer is 30 days old when Check servers first gets to it (no schedule until then) and the read fails.
        start = self.NOW - timedelta(days=2)
        rec = self._file(cstore, "/m/a.mkv", answers={})
        cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1", detail="unusable")
        clock["t"] = start + timedelta(days=30)
        cstore.count_failed_server_reread(rec.id, "jf-1")
        for at, due in ((timedelta(days=31), False), (timedelta(days=32, seconds=1), True)):
            clock["t"] = start + at
            assert cstore.server_recheck_due(rec.id, "jf-1", now=clock["t"], after=self.AFTER) is due
            assert (self._take(cstore, clock) == ["/m/a.mkv"]) is due

    @pytest.mark.parametrize(
        ("later", "rereads", "taken_after_a_day"),
        [("markers", None, True), ("empty", 3, False)],
        ids=["answer-with-markers-resets", "empty-answer-counts-on"],
    )
    def test_after_failed_re_reads_a_readable_answer(self, cstore, clock, later, rereads, taken_after_a_day):
        rec = self._file(cstore, "/m/a.mkv", answers={})
        cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1", detail="unusable")
        cstore.count_failed_server_reread(rec.id, "jf-1")
        cstore.count_failed_server_reread(rec.id, "jf-1")
        clock["t"] = self.NOW
        found = [Candidate(MarkerType.CREDITS, 950_000, None, Source.SERVER_MARKERS)] if later == "markers" else []
        cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, found, origin="jf-1")
        assert self._rereads(cstore, rec) == rereads
        if later == "markers":
            cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1")  # its detection went away
            assert self._rereads(cstore, rec) is None  # the count starts again from the first step
        clock["t"] = self.NOW + timedelta(days=1, seconds=1)
        # A fresh count waits 1 day; 3 re-reads wait 8.
        assert (self._take(cstore, clock) == ["/m/a.mkv"]) is taken_after_a_day

    def test_due_for_the_pipeline_follows_the_same_steps(self, cstore, clock):
        rec = self._file(cstore, "/m/a.mkv")  # answered at NOW - 2 days
        due = lambda t: cstore.server_recheck_due(rec.id, "jf-1", now=t, after=self.AFTER)  # noqa: E731
        assert due(self.NOW) is True
        clock["t"] = self.NOW
        cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1")  # re-read 1
        assert due(self.NOW + timedelta(days=2)) is False
        assert due(self.NOW + timedelta(days=2, seconds=1)) is True
        for _ in range(4):
            cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1")
        assert due(self.NOW + timedelta(days=400)) is False
        assert cstore.server_recheck_due(rec.id, "emby-1", now=self.NOW, after=self.AFTER) is False  # never asked

    @pytest.mark.parametrize(
        ("change", "taken"),
        [
            ("none", True),
            ("answer-a-day-old-exactly", False),
            ("answer-12h-old", False),
            ("answer-has-a-marker", False),
            ("imported-answer-has-a-marker", False),
            ("unusable-answer", True),
            ("credits-no-evidence", False),
            ("intro-decided-only", False),
            ("preview-decided", True),
            ("other-server", False),
            ("file-published-to-server", False),
            ("item-shows-ours-from-another-version", False),
            ("item-kept-plexs-own", False),
            ("file-published-elsewhere", True),
        ],
    )
    def test_which_files_are_taken(self, cstore, clock, change, taken):
        decisions, answers = None, None
        if change == "answer-has-a-marker":
            answers = {"jf-1": [Candidate(MarkerType.CREDITS, 950_000, None, Source.SERVER_MARKERS)]}
        elif change == "credits-no-evidence":
            proposed = Marker(MarkerType.CREDITS, 900_000, 1_000_000, ("chapters",))
            review = TypeDecision(MarkerType.CREDITS, DecisionStatus.NO_EVIDENCE, (), proposed, "x")
            decisions = {MarkerType.CREDITS: review}
        elif change == "intro-decided-only":
            decisions = {MarkerType.INTRO: _decided(MarkerType.INTRO, 10_000, 40_000)}
        elif change == "preview-decided":
            decisions = {MarkerType.PREVIEW: _decided(MarkerType.PREVIEW, 950_000, 1_000_000)}
        elif change == "other-server":
            answers = {"plex-1": []}
        elif change == "unusable-answer":
            answers = {}  # the server's first answer is the unusable one, stored below
        answered = {"answer-a-day-old-exactly": timedelta(days=1), "answer-12h-old": timedelta(hours=12)}
        clock["t"] = self.NOW - answered.get(change, timedelta(days=2))
        rec = self._file(cstore, "/m/a.mkv", decisions=decisions, answers=answers)
        if change == "unusable-answer":
            cstore.replace_evidence(rec.id, Source.SERVER_MARKERS, [], origin="jf-1", detail="Couldn't read")
        elif change == "imported-answer-has-a-marker":
            # Stored apart from the empty server answer: a marker under either server source makes the answer not empty.
            imported = [Candidate(MarkerType.CREDITS, 950_000, None, Source.SERVER_MARKERS_IMPORTED)]
            cstore.replace_evidence(rec.id, Source.SERVER_MARKERS_IMPORTED, imported, origin="jf-1")
        elif change == "file-published-to-server":
            cstore.set_publish_state(rec.id, "jf-1", item_id="x", markers=[self.CREDITS], status="written")
        elif change in ("item-shows-ours-from-another-version", "item-kept-plexs-own"):
            cstore.set_publish_state(rec.id, "jf-1", item_id="42", markers=[], status="written")
            mine = [self.CREDITS] if change == "item-shows-ours-from-another-version" else []
            kept = {MarkerType.CREDITS} if change == "item-kept-plexs-own" else None
            cstore.set_item_publish_state("jf-1", "42", mine, "written", kept_types=kept)
        elif change == "file-published-elsewhere":
            cstore.set_publish_state(rec.id, "plex-1", item_id="7", markers=[self.CREDITS], status="written")
        clock["t"] = self.NOW
        assert self._take(cstore, clock) == (["/m/a.mkv"] if taken else [])

    def test_each_limit_takes_the_least_recently_taken_then_the_oldest_answers(self, cstore, clock):
        self._file(cstore, "/m/new.mkv")
        clock["t"] -= timedelta(hours=1)
        self._file(cstore, "/m/old.mkv")
        clock["t"] = self.NOW
        assert self._take(cstore, clock, limit=1) == ["/m/old.mkv"]
        assert self._take(cstore, clock, limit=1) == ["/m/new.mkv"]
        assert self._take(cstore, clock, limit=1) == []
        # A day later both are due again (neither ran): the one taken first goes first.
        clock["t"] = self.NOW + timedelta(days=1, minutes=1)
        assert self._take(cstore, clock, limit=1) == ["/m/old.mkv"]
        self._file(cstore, "/m/never.mkv")  # answered just now: not due
        assert self._take(cstore, clock, limit=5) == ["/m/new.mkv"]

    def test_a_file_never_taken_goes_before_one_taken_before_whose_server_still_had_nothing(self, cstore, clock):
        # The one taken before may be gone from disk or from the server's library: it mustn't starve the others.
        clock["t"] = self.NOW - timedelta(days=3)
        self._file(cstore, "/m/unrefreshable.mkv")
        clock["t"] = self.NOW - timedelta(days=1, minutes=5)
        assert self._take(cstore, clock) == ["/m/unrefreshable.mkv"]
        clock["t"] = self.NOW - timedelta(days=2)
        self._file(cstore, "/m/waiting.mkv")
        clock["t"] = self.NOW
        assert self._take(cstore, clock, limit=1) == ["/m/waiting.mkv"]
        assert self._take(cstore, clock, limit=1) == ["/m/unrefreshable.mkv"]

    def test_a_file_asked_of_two_servers_is_listed_once_and_each_pair_counts(self, cstore, clock):
        self._file(cstore, "/m/a.mkv", answers={"jf-1": [], "emby-1": []})
        self._file(cstore, "/m/b.mkv", answers={"jf-1": []})
        clock["t"] = self.NOW
        assert self._take(cstore, clock, servers=("jf-1", "emby-1"), limit=2) == ["/m/a.mkv"]
        assert self._take(cstore, clock, servers=("jf-1", "emby-1"), limit=2) == ["/m/b.mkv"]

    def test_no_servers_takes_nothing(self, cstore, clock):
        self._file(cstore, "/m/a.mkv")
        clock["t"] = self.NOW
        assert self._take(cstore, clock, servers=()) == []

    def test_a_changed_file_forgets_when_it_was_taken(self, cstore, clock):
        self._file(cstore, "/m/a.mkv")
        clock["t"] = self.NOW
        assert self._take(cstore, clock) == ["/m/a.mkv"]
        assert cstore._conn.execute("SELECT COUNT(*) FROM server_marker_rereads").fetchone()[0] == 1
        cstore.upsert_file(FileIdentity("/m/a.mkv", 2, 2), duration_ms=1_000_000, season_key=None, is_movie=True)
        assert cstore._conn.execute("SELECT COUNT(*) FROM server_marker_rereads").fetchone()[0] == 0


class TestGoneItemsAndDriftTurns:
    MARKER = Marker(MarkerType.INTRO, 1_000, 30_000, ("chapters",))

    def test_a_gone_item_leaves_published_items_until_this_app_writes_it_again(self, store):
        v1 = store.set_item_publish_state("jf-1", "x", [self.MARKER], "written")
        store.mark_item_gone("jf-1", "x")
        row = store.get_item_publish_state("jf-1", "x")
        assert (row.status, row.markers, row.version > v1) == ("gone", (self.MARKER,), True)
        assert store.published_items("jf-1") == []
        store.mark_item_gone("jf-1", "missing")  # no row: nothing to do
        store.set_item_publish_state("jf-1", "x", [self.MARKER], "written")
        assert [r.item_id for r in store.published_items("jf-1")] == ["x"]

    @pytest.mark.parametrize("status", ["failed", "gone"])
    def test_only_a_written_item_is_marked_gone(self, store, status):
        store.set_item_publish_state("jf-1", "x", [self.MARKER], "written")
        if status == "failed":
            store.set_item_publish_state("jf-1", "x", None, "failed")
        else:
            store.mark_item_gone("jf-1", "x")
        before = store.get_item_publish_state("jf-1", "x")
        store.mark_item_gone("jf-1", "x")
        assert store.get_item_publish_state("jf-1", "x") == before

    def test_drift_listing_times_per_server(self, tmp_path):
        times = iter([datetime(2026, 9, 15, tzinfo=UTC), datetime(2026, 9, 16, tzinfo=UTC)])
        store = MarkerStore(str(tmp_path / "t.db"), clock=lambda: next(times))
        try:
            store.record_drift_listed([("jf-1", "a"), ("plex-1", "a")])
            store.record_drift_listed([("jf-1", "b")])
            assert store.drift_listed_at("jf-1", ["a", "b", "c"]) == {
                "a": "2026-09-15T00:00:00+00:00",
                "b": "2026-09-16T00:00:00+00:00",
            }
            assert store.drift_listed_at("plex-1", ["b"]) == {}
        finally:
            store.close()


def test_a_just_unlocked_type_leaves_the_replaced_files_marker_to_be_carried(store):
    """Its "the next job decides this" placeholder is no decision of "no marker"."""

    def file(size):
        return store.upsert_file(_ident(size=size), duration_ms=1_000_000, season_key=None, is_movie=False)

    rec = file(100)
    store.save_decisions(rec.id, {T.INTRO: _decided(T.INTRO, 1_000, 30_000)}, settings_fingerprint="f")
    file(200)
    lock_marker(store, rec.id, (Marker(T.INTRO, 2_000, 31_000, ("user",), locked=True),))
    store.unlock_markers(rec.id, [T.INTRO])

    assert store.previous_decisions_of(rec.id) == []
    file(300)

    assert [(d.type, d.spans) for d in store.replaced_in_place(rec.id)] == [(T.INTRO, ((1_000, 30_000),))]


class TestUseOurs:
    """The per-file choice to send this app's markers whatever the server's setting is."""

    def _file(self, store, path="/m/a.mkv", **identity):
        return store.upsert_file(_ident(path, **identity), duration_ms=1_000_000, season_key=None, is_movie=True)

    def test_round_trip_and_per_file(self, store):
        rec, other = self._file(store), self._file(store, "/m/b.mkv")
        assert store.is_use_ours(rec.id) is False

        store.set_use_ours(rec.id, True)
        store.set_use_ours(rec.id, True)  # setting it again changes nothing

        assert (store.is_use_ours(rec.id), store.is_use_ours(other.id)) == (True, False)
        store.set_use_ours(rec.id, False)
        assert store.is_use_ours(rec.id) is False

    def test_it_survives_a_replaced_file_like_a_lock(self, store):
        rec = self._file(store)
        store.set_use_ours(rec.id, True)

        self._file(store, size=999)

        assert store.is_use_ours(rec.id) is True

    def test_it_goes_with_the_file_row(self, store):
        rec = self._file(store)
        store.set_use_ours(rec.id, True)
        with store._lock:
            store._conn.execute("DELETE FROM files WHERE id=?", (rec.id,))
            store._conn.commit()
        assert count_rows(store, "file_use_ours") == 0


# Tables with a file_id (or file_a/file_b) column that forget_file leaves alone, and why. A new table with one of those
# columns fails the test below until it is listed here or cleared by forget_file.
_KEPT_BY_FORGET = {
    "publish_state": "what was sent, needed to replace or remove it",
    "file_use_ours": "a preference, not an answer",
}
_FILE_COLUMNS = ("file_id", "file_a", "file_b")


class TestForgetFile:
    @staticmethod
    def _file_tables(store):
        with store._lock:
            names = [r[0] for r in store._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            return {
                name: [c for c in store._conn.execute(f"PRAGMA table_info({name})")]
                for name in names
                if any(c[1] in _FILE_COLUMNS for c in store._conn.execute(f"PRAGMA table_info({name})"))
            }

    @staticmethod
    def _insert(store, table, columns, **given):
        """One row with every NOT NULL column filled by a value of its type, ``given`` columns overriding."""
        values = {}
        for _, name, kind, notnull, default, pk in columns:
            if name in given:
                values[name] = given[name]
            elif name != "id" and (notnull and default is None or pk):
                values[name] = (
                    1 if "INT" in kind.upper() else 1.0 if kind.upper() == "REAL" else b"x" if kind == "BLOB" else "x"
                )
        with store._lock:
            store._conn.execute(
                f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                tuple(values.values()),
            )
            store._conn.commit()

    def _fill(self, store, x, y, z):
        for table, columns in self._file_tables(store).items():
            names = {c[1] for c in columns}
            if "file_id" in names:
                for rec in (x, y):
                    self._insert(store, table, columns, file_id=rec.id)
            else:
                self._insert(store, table, columns, file_a=x.id, file_b=y.id)
                self._insert(store, table, columns, file_a=y.id, file_b=z.id)
        for table in store_mod._IDENTITY_FAILURE_TABLES:
            columns = [c for c in store._conn.execute(f"PRAGMA table_info({table})")]
            for rec in (x, y):
                self._insert(store, table, columns, canonical_path=rec.canonical_path)

    def _count(self, store, table, where="1", args=()):
        with store._lock:
            return store._conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]

    def test_every_per_file_table_is_cleared_unless_kept_on_purpose(self, store):
        x, y, z = (
            store.upsert_file(_ident(p), duration_ms=1_000_000, season_key=None, is_movie=True)
            for p in ("/m/x.mkv", "/m/y.mkv", "/m/z.mkv")
        )
        self._fill(store, x, y, z)
        tables = self._file_tables(store)

        store.forget_file(x.id)

        for table, columns in tables.items():
            names = {c[1] for c in columns}
            if table in _KEPT_BY_FORGET:
                assert self._count(store, table, "file_id=?" if "file_id" in names else "file_a=?", (x.id,)) == 1, table
                continue
            mine = " OR ".join(f"{n}=?" for n in names & set(_FILE_COLUMNS))
            assert self._count(store, table, mine, (x.id,) * len(names & set(_FILE_COLUMNS))) == 0, table
            # Another file's rows stay (a pair row that doesn't name x included).
            theirs = "file_id=?" if "file_id" in names else "file_a=?"
            assert self._count(store, table, theirs, (y.id,)) == 1, table
        for table in store_mod._IDENTITY_FAILURE_TABLES:
            assert self._count(store, table, "canonical_path=?", (x.canonical_path,)) == 0, table
            assert self._count(store, table, "canonical_path=?", (y.canonical_path,)) == 1, table

    def test_the_answer_goes_with_locked_markers_and_the_kept_rows_stay(self, store):
        rec = store.upsert_file(_ident(), duration_ms=1_000_000, season_key=None, is_movie=True)
        store.replace_evidence(rec.id, Source.SKIPDB, [Candidate(T.CREDITS, 900_000, None, Source.SKIPDB)])
        store.save_decisions(rec.id, {T.CREDITS: _decided(T.CREDITS, 900_000, 1_000_000)}, settings_fingerprint="f")
        lock_marker(store, rec.id, (Marker(T.INTRO, 1000, 30_000, ("user",), locked=True),))
        published = [Marker(T.CREDITS, 900_000, 1_000_000, ("chapters",))]
        store.set_publish_state(rec.id, "plex-1", item_id="7", markers=published, status="written")
        store.set_publish_basis(rec.id, "plex-1", decided_hash="h", item_version=1)
        store.set_item_publish_state("plex-1", "7", published, "written")
        store.set_use_ours(rec.id, True)

        store.forget_file(rec.id)

        assert (store.get_evidence(rec.id), store.get_decisions(rec.id), store.get_markers(rec.id)) == ([], {}, {})
        assert store.locked_at(rec.id) == {}
        assert store.get_publish_basis(rec.id, "plex-1") is None
        assert store.get_publish_state(rec.id, "plex-1").markers == tuple(published)
        assert store.get_item_publish_state("plex-1", "7").markers == tuple(published)
        assert store.is_use_ours(rec.id) is True
        assert store.get_file(rec.canonical_path) is not None

    def test_an_unknown_file_does_nothing(self, store):
        rec = store.upsert_file(_ident(), duration_ms=1_000_000, season_key=None, is_movie=True)
        store.save_decisions(rec.id, {T.CREDITS: _decided(T.CREDITS, 900_000, 1_000_000)}, settings_fingerprint="f")
        before = (store.get_decisions(rec.id), store.get_markers(rec.id))

        store.forget_file(rec.id + 1)

        assert (store.get_decisions(rec.id), store.get_markers(rec.id)) == before
        assert before[1][T.CREDITS]


class TestDurationRemeasured:
    """A stored length is measured again at most once for a file as it is."""

    def test_a_new_file_was_not_remeasured(self, store):
        rec = store.upsert_file(_ident(), duration_ms=1, season_key=None, is_movie=False)

        assert duration_remeasured(store, rec.id) is False

    def test_marked_stays_marked_for_the_same_file_and_leaves_chapters_alone(self, store):
        rec = store.upsert_file(_ident(), duration_ms=1, season_key=None, is_movie=False)
        store.replace_evidence(rec.id, Source.CHAPTERS, [], version=7)

        store.mark_duration_remeasured(rec.id)
        same = store.upsert_file(_ident(), duration_ms=2, season_key=None, is_movie=False)

        assert duration_remeasured(store, same.id) is True
        assert store.evidence_version(rec.id, Source.CHAPTERS) == 7
        assert len(store.get_evidence(rec.id)) == 0

    def test_a_stamp_from_the_first_rule_is_not_current(self, store):
        rec = store.upsert_file(_ident(), duration_ms=1, season_key=None, is_movie=False)
        with patch("media_preview_generator.markers.store.DURATION_REMEASURE_VERSION", 1):
            store.mark_duration_remeasured(rec.id)

        assert duration_remeasured(store, rec.id) is False
        assert store.duration_remeasure_stamp(rec.id) == 1
        store.mark_duration_remeasured(rec.id)
        assert duration_remeasured(store, rec.id) is True
        assert store.duration_remeasure_stamp(rec.id) == 2

    def test_the_season_step_stamps_a_new_file_and_leaves_a_stored_one_to_the_repair(self, store):
        member = {"duration_ms": 5, "season_key": "/m", "chapters": [], "chapter_version": 1, "frame_rate": None}
        fresh = _ident()
        store.record_member(fresh, **member)
        assert store.duration_remeasure_stamp(store.get_file(fresh.canonical_path).id) == 2

        other = _ident(path="/m/b.mkv")
        stored = store.upsert_file(other, duration_ms=1, season_key=None, is_movie=False)
        store.record_member(other, **member)
        assert store.duration_remeasure_stamp(stored.id) is None

    def test_the_season_step_forgets_credit_text_answers_only_for_a_new_length(self, store):
        ident = _ident()
        rec = store.upsert_file(ident, duration_ms=3_070_859, season_key=None, is_movie=False)
        credits = Candidate(MarkerType.CREDITS, 2_862_000, None, Source.CREDITS_TEXT)
        store.replace_evidence(rec.id, Source.CREDITS_TEXT, [credits], version=5)
        member = {"season_key": "/m", "chapters": [], "chapter_version": 1, "frame_rate": None}

        def held():
            return [r for r in store.evidence_rows(rec.id) if r.source is Source.CREDITS_TEXT]

        store.record_member(ident, duration_ms=3_070_859, **member)
        assert held()
        store.record_member(ident, duration_ms=7_497_792, **member)
        assert not held()
        assert store.evidence_version(rec.id, Source.CREDITS_TEXT) is None

    def test_a_replaced_file_is_not_marked(self, store):
        rec = store.upsert_file(_ident(), duration_ms=1, season_key=None, is_movie=False)
        store.mark_duration_remeasured(rec.id)

        replaced = store.upsert_file(_ident(size=101), duration_ms=2, season_key=None, is_movie=False)

        assert duration_remeasured(store, replaced.id) is False
