from datetime import UTC, datetime, timedelta

import pytest

from media_preview_generator.markers import store_rows
from media_preview_generator.markers.models import FileIdentity, MarkerType, MediaIds
from media_preview_generator.markers.store import MarkerStore

T = MarkerType
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
EP = MediaIds("episode", tmdb="60625", imdb="tt2861424", tvdb="275274", season=2, episode=3)


@pytest.fixture
def clock():
    return {"now": NOW}


@pytest.fixture
def store(tmp_path, clock):
    s = MarkerStore(str(tmp_path / "markers.db"), clock=lambda: clock["now"])
    yield s
    s.close()


def _file(store, path="/m/Show/S02E03.mkv", size=100):
    return store.upsert_file(FileIdentity(path, size, 1), duration_ms=2_400_000, season_key="s", is_movie=False)


def _queue(
    store,
    rec,
    mtype=T.INTRO,
    *,
    start=1000,
    end=30_000,
    locked=False,
    ready_at=None,
    ids=EP,
    episode_tvdb="9001",
    mapping=None,
):
    store.queue_share(
        rec.id,
        mtype,
        ids=ids,
        episode_tvdb=episode_tvdb,
        mapping=mapping,
        log_title="Show S02E03",
        start_ms=start,
        end_ms=end,
        duration_ms=2_400_000,
        locked=locked,
        ready_at=(ready_at or NOW + timedelta(hours=24)).isoformat(),
    )


def _row(store, rec, mtype=T.INTRO):
    return store.share_rows(rec.id).get(mtype)


class TestQueueShare:
    def test_inserts_a_waiting_row_with_its_ids_and_identity(self, store):
        rec = _file(store)
        _queue(store, rec)
        row = _row(store, rec)
        assert (row.status, row.start_ms, row.end_ms, row.locked) == (store_rows.SHARE_WAITING, 1000, 30_000, False)
        assert (row.kind, row.tmdb, row.imdb, row.tvdb, row.season, row.episode) == (
            "episode",
            "60625",
            "tt2861424",
            "275274",
            2,
            3,
        )
        assert (row.episode_tvdb, row.mapping) == ("9001", None)
        assert (row.log_title, row.duration_ms) == ("Show S02E03", 2_400_000)
        assert row.canonical_path == rec.canonical_path
        assert row.ids == EP

    def test_same_times_keep_the_ready_time(self, store):
        rec = _file(store)
        first = NOW + timedelta(hours=24)
        _queue(store, rec, ready_at=first)
        _queue(store, rec, ready_at=NOW + timedelta(hours=30))
        assert _row(store, rec).ready_at == first.isoformat()

    @pytest.mark.parametrize(
        "status",
        [
            store_rows.SHARE_WAITING,
            store_rows.SHARE_ALREADY_THERE,
            store_rows.SHARE_EPISODE_MISMATCH,
            store_rows.SHARE_REFUSED,
        ],
    )
    def test_changed_times_restart_the_clock(self, store, status):
        rec = _file(store)
        _queue(store, rec)
        if status != store_rows.SHARE_WAITING:
            store.record_share_result(rec.id, T.INTRO, status, "why")
        later = NOW + timedelta(hours=40)
        _queue(store, rec, start=2000, ready_at=later)
        row = _row(store, rec)
        assert (row.status, row.start_ms, row.ready_at) == (store_rows.SHARE_WAITING, 2000, later.isoformat())
        assert (row.detail, row.checked_at) == ("", None)

    @pytest.mark.parametrize(
        "status",
        [store_rows.SHARE_ALREADY_THERE, store_rows.SHARE_EPISODE_MISMATCH, store_rows.SHARE_REFUSED],
    )
    def test_same_times_leave_an_answered_row_as_it_was_answered(self, store, status):
        rec = _file(store)
        first = NOW + timedelta(hours=24)
        _queue(store, rec, ready_at=first)
        store.record_share_result(rec.id, T.INTRO, status, "why")
        answered = (status, NOW.isoformat(), first.isoformat())

        _queue(store, rec, ready_at=NOW + timedelta(hours=30))
        row = _row(store, rec)
        assert (row.status, row.checked_at, row.ready_at) == answered

        # Earlier than the stored time too: a waiting row would take it.
        _queue(store, rec, locked=True, ready_at=NOW)
        row = _row(store, rec)
        assert (row.status, row.checked_at, row.ready_at) == answered

    def test_a_sent_row_is_not_changed(self, store):
        rec = _file(store)
        _queue(store, rec)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT)
        _queue(store, rec, start=5000, end=40_000, locked=True)
        row = _row(store, rec)
        assert (row.status, row.start_ms, row.end_ms, row.locked) == (store_rows.SHARE_SENT, 1000, 30_000, False)

    def test_locking_the_same_times_makes_them_ready_now(self, store):
        rec = _file(store)
        _queue(store, rec)
        _queue(store, rec, locked=True, ready_at=NOW)
        row = _row(store, rec)
        assert (row.locked, row.ready_at) == (True, NOW.isoformat())

    def test_same_times_with_a_new_identity_start_over(self, store):
        rec = _file(store)
        _queue(store, rec, ready_at=NOW + timedelta(hours=24))
        later = NOW + timedelta(hours=40)
        _queue(store, rec, episode_tvdb="9002", mapping="dvd", ready_at=later)
        row = _row(store, rec)
        assert (row.status, row.episode_tvdb, row.mapping, row.ready_at) == (
            store_rows.SHARE_WAITING,
            "9002",
            "dvd",
            later.isoformat(),
        )

    def test_a_legacy_episode_row_has_no_share_identity(self, store):
        rec = _file(store)
        _queue(store, rec, episode_tvdb=None)
        row = _row(store, rec)
        assert row.identity_complete is False
        assert store.share_identity(rec.id) is None

    def test_a_movie_row_is_complete_without_an_episode_id(self, store):
        rec = _file(store)
        _queue(store, rec, ids=MediaIds("movie", tmdb="5"), episode_tvdb=None)
        assert _row(store, rec).identity_complete is True

    def test_a_to_end_span_is_stored_with_no_end(self, store):
        rec = _file(store)
        _queue(store, rec, T.CREDITS, start=2_000_000, end=None)
        assert _row(store, rec, T.CREDITS).end_ms is None


class TestReadyShares:
    def _ready(self, store, **kw):
        args = {"now": NOW, "recheck_before": NOW - timedelta(days=180), "limit": 10}
        return store.ready_shares(**{**args, **kw})

    def test_waiting_is_ready_only_from_its_ready_time(self, store):
        rec = _file(store)
        _queue(store, rec, ready_at=NOW + timedelta(seconds=1))
        assert self._ready(store) == []
        assert [r.type for r in self._ready(store, now=NOW + timedelta(seconds=1))] == [T.INTRO]

    def test_already_there_is_rechecked_after_180_days_not_179(self, store, clock):
        rec = _file(store)
        _queue(store, rec, ready_at=NOW - timedelta(days=400))
        clock["now"] = NOW - timedelta(days=179)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_ALREADY_THERE)
        before = NOW - timedelta(days=180)
        assert self._ready(store, recheck_before=before) == []
        clock["now"] = NOW - timedelta(days=181)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_ALREADY_THERE)
        assert [r.type for r in self._ready(store, recheck_before=before)] == [T.INTRO]

    def test_episode_mismatch_is_rechecked_too(self, store, clock):
        rec = _file(store)
        _queue(store, rec, ready_at=NOW - timedelta(days=400))
        clock["now"] = NOW - timedelta(days=181)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_EPISODE_MISMATCH)
        assert len(self._ready(store)) == 1

    @pytest.mark.parametrize("status", [store_rows.SHARE_SENT, store_rows.SHARE_REFUSED])
    def test_sent_and_refused_are_never_ready(self, store, clock, status):
        rec = _file(store)
        _queue(store, rec)
        clock["now"] = NOW - timedelta(days=400)
        store.record_share_result(rec.id, T.INTRO, status)
        assert self._ready(store) == []

    def test_skips_missing_files(self, store):
        rec = _file(store)
        _queue(store, rec, ready_at=NOW)
        store.mark_missing(rec)
        assert self._ready(store) == []

    def test_file_id_filter_and_limit_and_locked_first(self, store):
        a, b = _file(store, "/m/a.mkv"), _file(store, "/m/b.mkv")
        _queue(store, a, ready_at=NOW - timedelta(hours=2))
        _queue(store, b, ready_at=NOW - timedelta(hours=1), locked=True)
        assert [r.file_id for r in self._ready(store)] == [b.id, a.id]
        assert [r.file_id for r in self._ready(store, limit=1)] == [b.id]
        assert [r.file_id for r in self._ready(store, file_id=a.id)] == [a.id]


class TestResultsAndCounts:
    def test_record_result_sets_status_detail_and_checked_at(self, store):
        rec = _file(store)
        _queue(store, rec)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_REFUSED, "bad times")
        row = _row(store, rec)
        assert (row.status, row.detail, row.checked_at) == (store_rows.SHARE_REFUSED, "bad times", NOW.isoformat())

    def test_drop_share_removes_the_row(self, store):
        rec = _file(store)
        _queue(store, rec)
        store.drop_share(rec.id, T.INTRO)
        assert store.share_rows(rec.id) == {}

    def test_share_identity_comes_from_a_stored_row(self, store):
        rec = _file(store)
        assert store.share_identity(rec.id) is None
        _queue(store, rec)
        assert store.share_identity(rec.id) == (EP, "9001", None)

    def test_share_identity_ignores_sent_rows(self, store):
        rec = _file(store)
        _queue(store, rec)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT)
        assert store.share_identity(rec.id) is None

    def test_share_identity_skips_an_incomplete_row_for_a_complete_one(self, store):
        rec = _file(store)
        _queue(store, rec, T.INTRO)
        _queue(store, rec, T.CREDITS, start=2_000_000, end=None)
        with store._tx() as conn:
            conn.execute("UPDATE theintrodb_shares SET episode_tvdb=NULL WHERE type=?", (T.INTRO.value,))
        assert store.share_identity(rec.id) == (EP, "9001", None)

    def test_a_dvd_order_span_is_matched_by_its_episode_id(self, store):
        rec = _file(store)
        _queue(store, rec, T.INTRO)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT, row=_row(store, rec), tidb=("275274", 1, 1))
        assert store.sent_share_spans(episode_tvdb="9001") == [(T.INTRO, 1000, 30_000)]
        assert store.sent_share_spans(episode_tvdb="9002") == []
        assert store.sent_share_spans(episode_tvdb="abc") == []
        assert store.sent_share_spans(episode_tvdb="") == []

    def test_counts(self, store, clock):
        rec = _file(store)
        _queue(store, rec, T.INTRO)
        _queue(store, rec, T.CREDITS, start=2_000_000, end=None)
        _queue(store, rec, T.RECAP, start=0, end=10_000)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT)
        clock["now"] = NOW - timedelta(days=1)
        store.record_share_result(rec.id, T.CREDITS, store_rows.SHARE_SENT)
        other = _file(store, "/m/o.mkv")
        _queue(store, other)
        _queue(store, other, T.RECAP, start=0, end=10_000)
        store.record_share_result(other.id, T.RECAP, store_rows.SHARE_ALREADY_THERE)
        assert store.share_counts("2026-12-11") == {"sent_today": 1, "waiting": 2, "already_there": 1}


class TestSentIdentity:
    def test_record_sent_stores_theintrodbs_identity(self, store):
        rec = _file(store)
        _queue(store, rec)
        store.record_share_result(
            rec.id, T.INTRO, store_rows.SHARE_SENT, "sub1", row=_row(store, rec), tidb=("275274", 2, 3)
        )
        raw = store._conn.execute("SELECT tidb_tvdb, tidb_season, tidb_episode FROM theintrodb_shares").fetchone()
        assert tuple(raw) == ("275274", 2, 3)

    def test_record_sent_after_forget_keeps_the_identity(self, store):
        rec = _file(store)
        _queue(store, rec, mapping="dvd")
        sent = _row(store, rec)
        store.drop_share(rec.id, T.INTRO)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT, row=sent, tidb=("275274", 2, 3))
        row = _row(store, rec)
        assert (row.episode_tvdb, row.mapping) == ("9001", "dvd")
        raw = store._conn.execute("SELECT tidb_tvdb, tidb_season, tidb_episode FROM theintrodb_shares").fetchone()
        assert tuple(raw) == ("275274", 2, 3)

    def test_sent_share_spans_match_identity_and_skip_unsent(self, store):
        rec = _file(store)
        other = _file(store, "/m/Show/S02E04.mkv")
        _queue(store, rec, T.INTRO)
        _queue(store, rec, T.CREDITS, start=2_000_000, end=None)
        _queue(store, other, T.INTRO)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT, row=_row(store, rec), tidb=("275274", 2, 3))
        store.record_share_result(
            other.id, T.INTRO, store_rows.SHARE_SENT, row=_row(store, other), tidb=("275274", 2, 4)
        )
        assert store.sent_share_spans(tvdb="275274", season=2, episode=3) == [(T.INTRO, 1000, 30_000)]
        assert store.sent_share_spans(tvdb="275274", season=2, episode=4) == [(T.INTRO, 1000, 30_000)]
        assert store.sent_share_spans(tvdb="275274", season=2, episode=5) == []
        assert store.sent_share_spans(tvdb="1", season=2, episode=3) == []

    def test_a_movie_is_matched_by_its_tmdb_or_imdb_id(self, store):
        rec = _file(store)
        _queue(store, rec, ids=MediaIds("movie", tmdb="862", imdb="tt0114709"), episode_tvdb=None)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT, row=_row(store, rec), tidb=("77", None, None))
        # A show can have the same TMDb number as the film.
        other = _file(store, "/m/Show/S02E04.mkv")
        _queue(store, other, start=5000, end=50_000, ids=MediaIds("episode", tmdb="862", season=2, episode=4))
        store.record_share_result(other.id, T.INTRO, store_rows.SHARE_SENT, row=_row(store, other))
        assert store.sent_share_spans(tmdb="862") == [(T.INTRO, 1000, 30_000)]
        assert store.sent_share_spans(imdb="tt0114709") == [(T.INTRO, 1000, 30_000)]
        assert store.sent_share_spans(tmdb="1") == []

    def test_missing_values_never_match(self, store):
        rec = _file(store)
        _queue(store, rec, ids=MediaIds("movie", tmdb="862"), episode_tvdb=None)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT, row=_row(store, rec))
        assert store.sent_share_spans() == []
        assert store.sent_share_spans(tvdb="77") == []
        assert store.sent_share_spans(tvdb="77", season=None, episode=None) == []
        assert store.sent_share_spans(tvdb=None, season=1, episode=1) == []


class TestClearing:
    @pytest.mark.parametrize("how", ["forget", "replace"])
    def test_forget_blanks_the_log_title_of_sent_rows(self, store, how):
        rec = _file(store)
        _queue(store, rec)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT, row=_row(store, rec))
        if how == "forget":
            store.forget_file(rec.id)
        else:
            _file(store, size=200)
        row = _row(store, rec)
        assert (row.status, row.log_title) == (store_rows.SHARE_SENT, "")

    def test_a_sent_row_survives_a_replaced_file_and_the_others_go(self, store):
        rec = _file(store)
        _queue(store, rec, T.INTRO)
        _queue(store, rec, T.CREDITS, start=2_000_000, end=None)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT)
        _file(store, size=200)
        assert {k: v.status for k, v in store.share_rows(rec.id).items()} == {T.INTRO: store_rows.SHARE_SENT}

    def test_a_sent_row_survives_a_forgotten_file_and_the_others_go(self, store):
        rec = _file(store)
        _queue(store, rec, T.INTRO)
        _queue(store, rec, T.CREDITS, start=2_000_000, end=None)
        _queue(store, rec, T.RECAP, start=0, end=10_000)
        store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT)
        store.record_share_result(rec.id, T.RECAP, store_rows.SHARE_ALREADY_THERE)
        store.forget_file(rec.id)
        assert {k: v.status for k, v in store.share_rows(rec.id).items()} == {T.INTRO: store_rows.SHARE_SENT}


class TestRecordWithRow:
    def test_a_row_queued_again_with_new_times_is_left_as_it_is(self, store):
        rec = _file(store)
        _queue(store, rec)
        sent = _row(store, rec)
        _queue(store, rec, start=2000, end=40_000)
        assert store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT, row=sent) is False
        row = _row(store, rec)
        assert (row.status, row.start_ms, row.end_ms) == (store_rows.SHARE_WAITING, 2000, 40_000)

    def test_a_row_with_the_same_times_is_updated_including_a_to_end_span(self, store):
        rec = _file(store)
        _queue(store, rec, T.CREDITS, start=2_000_000, end=None)
        sent = store.share_rows(rec.id)[T.CREDITS]
        assert store.record_share_result(rec.id, T.CREDITS, store_rows.SHARE_SENT, row=sent) is True
        assert store.share_rows(rec.id)[T.CREDITS].status == store_rows.SHARE_SENT


class TestPostpone:
    def test_moves_a_waiting_row_and_keeps_it_waiting(self, store):
        rec = _file(store)
        _queue(store, rec)
        later = NOW + timedelta(hours=6)
        store.postpone_share(_row(store, rec), later.isoformat())
        row = _row(store, rec)
        assert (row.status, row.ready_at) == (store_rows.SHARE_WAITING, later.isoformat())
        assert store.ready_shares(now=NOW, recheck_before=NOW, limit=10) == []


class TestPostponeRecheckRows:
    @pytest.mark.parametrize("status", [store_rows.SHARE_ALREADY_THERE, store_rows.SHARE_EPISODE_MISMATCH])
    def test_a_due_recheck_row_is_not_due_until_postponed_time(self, store, clock, status):
        rec = _file(store)
        _queue(store, rec, ready_at=NOW - timedelta(days=400))
        clock["now"] = NOW - timedelta(days=181)
        store.record_share_result(rec.id, T.INTRO, status)
        before = NOW - timedelta(days=180)
        assert len(store.ready_shares(now=NOW, recheck_before=before, limit=10)) == 1
        later = NOW + timedelta(hours=6)
        store.postpone_share(_row(store, rec), later.isoformat())
        assert _row(store, rec).status == status
        assert store.ready_shares(now=NOW, recheck_before=before, limit=10) == []
        assert len(store.ready_shares(now=later, recheck_before=before, limit=10)) == 1


class TestRecordSentAfterForget:
    def test_a_sent_row_is_restored_when_the_file_was_forgotten_mid_send(self, store):
        rec = _file(store)
        _queue(store, rec)
        sent = _row(store, rec)
        store.drop_share(rec.id, T.INTRO)
        assert store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_SENT, row=sent) is True
        row = _row(store, rec)
        assert (row.status, row.start_ms, row.end_ms) == (store_rows.SHARE_SENT, 1000, 30_000)

    def test_a_non_sent_status_is_not_restored(self, store):
        rec = _file(store)
        _queue(store, rec)
        sent = _row(store, rec)
        store.drop_share(rec.id, T.INTRO)
        assert store.record_share_result(rec.id, T.INTRO, store_rows.SHARE_REFUSED, row=sent) is False
        assert _row(store, rec) is None
