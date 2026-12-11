from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests
from loguru import logger

from media_preview_generator.markers import settings as ms
from media_preview_generator.markers import share
from media_preview_generator.markers import store as store_mod
from media_preview_generator.markers.decide import DecisionStatus, TypeDecision
from media_preview_generator.markers.external_ids import ServerIdentity, server_identity
from media_preview_generator.markers.models import Candidate, FileIdentity, Marker, MarkerType, MediaIds, Source
from media_preview_generator.markers.sources.ratelimit import Acquire, SourceLimiter
from media_preview_generator.markers.store import MarkerStore

T = MarkerType
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
DURATION = 2_400_000
KEY = "tidb-SECRET-9f8e7d6c"
EP_IDS = MediaIds("episode", tvdb="275274", season=2, episode=3)
EP_SERVER_IDS = MediaIds("episode", tmdb="60625", imdb="tt2861424", tvdb="275274", season=2, episode=3)
EP_TVDB = "9001"
MOVIE_IDS = MediaIds("movie", tmdb="862", imdb="tt0114709")
EP_PATH = "/m/Show (2020) {tmdb-60625}/Season 02/Show - S02E03.mkv"


def _settings(mode="sure", share_on=True, key=KEY):
    source = {"id": "theintrodb", "enabled": True, "api_key": key, "share": share_on, "share_mode": mode}
    return ms.load_global({"sources": [source]})


def _marker(mtype=T.INTRO, start=1000, end=60_000, by=("chapters",), locked=False):
    return Marker(mtype, start, end, by, locked)


class TestOwnEvidence:
    @pytest.mark.parametrize(
        ("by", "expected"),
        [
            (("chapters",), True),
            (("season_audio",), True),
            (("season_audio_previous",), True),
            (("credits_text",), True),
            (("user",), True),
            (("theintrodb",), False),
            (("introdb",), False),
            (("skipdb",), False),
            (("server_markers",), False),
            (("server_markers_imported",), False),
            (("chapters", "theintrodb"), False),
            ((), False),
        ],
    )
    def test_matrix(self, by, expected):
        assert share.own_evidence(_marker(by=by)) is expected


class TestIsSure:
    @pytest.mark.parametrize("mode", ["sure", "mine"])
    @pytest.mark.parametrize(
        ("by", "locked", "sure_expected"),
        [
            (("chapters",), False, True),
            (("season_audio",), False, False),
            (("credits_text",), False, False),
            (("season_audio", "credits_text"), False, False),
            (("user",), True, True),
            (("season_audio",), True, True),
        ],
    )
    def test_matrix(self, mode, by, locked, sure_expected):
        expected = locked or (mode == "sure" and sure_expected)
        assert share.is_sure(_marker(by=by, locked=locked), mode) is expected


class TestCopiedFrom:
    @pytest.mark.parametrize(
        "source", [Source.THEINTRODB, Source.INTRODB, Source.SKIPDB, Source.SERVER_MARKERS_IMPORTED]
    )
    def test_each_copy_source_within_a_second(self, source):
        marker = _marker(by=("user",), locked=True)
        row = Candidate(T.INTRO, 1500, 60_900, source)
        assert share.copied_from(marker, [row], DURATION) is source

    def test_1100_ms_off_is_not_a_copy(self):
        marker = _marker(by=("user",), locked=True)
        assert share.copied_from(marker, [Candidate(T.INTRO, 2100, 60_000, Source.THEINTRODB)], DURATION) is None
        assert share.copied_from(marker, [Candidate(T.INTRO, 1000, 61_100, Source.THEINTRODB)], DURATION) is None

    def test_other_type_and_other_sources_are_not_copies(self):
        marker = _marker(by=("user",), locked=True)
        assert share.copied_from(marker, [Candidate(T.CREDITS, 1000, 60_000, Source.THEINTRODB)], DURATION) is None
        assert share.copied_from(marker, [Candidate(T.INTRO, 1000, 60_000, Source.CHAPTERS)], DURATION) is None

    def test_an_unlocked_marker_is_never_a_copy(self):
        assert share.copied_from(_marker(), [Candidate(T.INTRO, 1000, 60_000, Source.THEINTRODB)], DURATION) is None

    def test_an_open_end_row_runs_to_the_file_duration(self):
        marker = _marker(T.CREDITS, 2_000_000, DURATION, ("user",), True)
        row = Candidate(T.CREDITS, 2_000_000, None, Source.SKIPDB)
        assert share.copied_from(marker, [row], DURATION) is Source.SKIPDB


class TestVerdict:
    def test_a_chapter_intro_in_range_is_shareable(self):
        assert share.verdict([_marker()], [], DURATION, "sure") is None

    def test_several_spans(self):
        spans = [_marker(T.CREDITS, 100_000, 200_000), _marker(T.CREDITS, 2_000_000, 2_100_000)]
        assert share.verdict(spans, [], DURATION, "sure") == ("several_spans", "")

    def test_from_source_names_it(self):
        assert share.verdict([_marker(by=("theintrodb",))], [], DURATION, "sure") == ("from_source", "TheIntroDB")

    def test_copied(self):
        marker = _marker(by=("user",), locked=True)
        row = Candidate(T.INTRO, 1000, 60_000, Source.INTRODB)
        assert share.verdict([marker], [row], DURATION, "sure") == ("copied", "IntroDB")

    def test_mine_only(self):
        assert share.verdict([_marker()], [], DURATION, "mine") == ("mine_only", "")

    def test_not_sure(self):
        assert share.verdict([_marker(by=("season_audio",))], [], DURATION, "sure") == ("not_sure", "")

    @pytest.mark.parametrize(
        ("mtype", "length", "ok"),
        [
            (T.INTRO, 4999, False),
            (T.INTRO, 5000, True),
            (T.INTRO, 300_000, True),
            (T.INTRO, 300_001, False),
            (T.RECAP, 1_200_000, True),
            (T.RECAP, 1_200_001, False),
            (T.CREDITS, 1_800_000, True),
            (T.CREDITS, 1_800_001, False),
            (T.PREVIEW, 1_800_001, False),
        ],
    )
    def test_out_of_range_per_type(self, mtype, length, ok):
        marker = _marker(mtype, 100_000, 100_000 + length)
        result = share.verdict([marker], [], 10_000_000, "sure")
        assert (result is None) is ok
        if not ok:
            assert result == ("out_of_range", mtype.value)

    def test_credits_to_end_are_measured_to_the_end_of_the_file(self):
        marker = _marker(T.CREDITS, DURATION - 600_000, DURATION - 500)
        assert share.verdict([marker], [], DURATION, "sure") is None
        too_long = _marker(T.CREDITS, 1000, DURATION - 500)
        assert share.verdict([too_long], [], DURATION, "sure") == ("out_of_range", "credits")

    def test_an_intro_ending_at_the_end_is_not_to_end(self):
        marker = _marker(T.INTRO, DURATION - 100_000, DURATION)
        assert share.verdict([marker], [], DURATION, "sure") is None

    @pytest.mark.parametrize("mtype", [T.CREDITS, T.PREVIEW])
    def test_credits_or_preview_starting_at_zero_are_out_of_range(self, mtype):
        marker = _marker(mtype, 0, 100_000)
        assert share.verdict([marker], [], DURATION, "sure") == ("out_of_range", "start")

    @pytest.mark.parametrize("mtype", [T.INTRO, T.RECAP])
    def test_an_intro_or_recap_starting_at_zero_is_fine(self, mtype):
        assert share.verdict([_marker(mtype, 0, 60_000)], [], DURATION, "sure") is None


class TestOverlap:
    def _rows(self, store, rec, sent):
        for mtype, start, end in sent:
            _queue(store, rec, _marker(mtype, start, end), end_ms=end)
            store.record_share_result(rec.id, mtype, store_mod.SHARE_SENT)
        return store.share_rows(rec.id)

    def test_a_preview_inside_the_credits_is_skipped(self):
        markers = {
            T.CREDITS: (_marker(T.CREDITS, 2_000_000, 2_395_000),),
            T.PREVIEW: (_marker(T.PREVIEW, 2_300_000, 2_380_000),),
        }
        assert share.overlapping_type(T.PREVIEW, markers, [], DURATION, "sure", {}) is T.CREDITS
        assert share.overlapping_type(T.CREDITS, markers, [], DURATION, "sure", {}) is None

    def test_a_sent_type_wins_over_a_new_one(self, store):
        rec = _file(store)
        rows = self._rows(store, rec, [(T.RECAP, 0, 30_000)])
        markers = {T.INTRO: (_marker(T.INTRO, 20_000, 60_000),), T.RECAP: (_marker(T.RECAP, 0, 30_000),)}
        assert share.overlapping_type(T.INTRO, markers, [], DURATION, "sure", rows) is T.RECAP

    def test_touching_spans_do_not_overlap(self, store):
        rec = _file(store)
        rows = self._rows(store, rec, [(T.RECAP, 0, 30_000)])
        markers = {T.INTRO: (_marker(T.INTRO, 30_000, 60_000),)}
        assert share.overlapping_type(T.INTRO, markers, [], DURATION, "sure", rows) is None

    def test_an_earlier_span_that_is_not_shareable_does_not_count(self):
        markers = {
            T.INTRO: (_marker(T.INTRO, 1000, 60_000, ("season_audio",)),),
            T.RECAP: (_marker(T.RECAP, 10_000, 40_000),),
        }
        assert share.overlapping_type(T.RECAP, markers, [], DURATION, "sure", {}) is None

    def test_a_credits_span_to_the_end_overlaps_a_preview_after_it_starts(self):
        markers = {
            T.CREDITS: (_marker(T.CREDITS, DURATION - 600_000, DURATION - 500),),
            T.PREVIEW: (_marker(T.PREVIEW, DURATION - 300_000, DURATION - 100_000),),
        }
        assert share.overlapping_type(T.PREVIEW, markers, [], DURATION, "sure", {}) is T.CREDITS


SERVER_EP = MediaIds("episode", tmdb="60625", imdb="tt2861424", tvdb="275274", season=2, episode=3)


def _identity(order=None, *, ids=SERVER_EP, episode_tvdb=EP_TVDB, multi=False):
    return ServerIdentity(ids, episode_tvdb, order, multi)


class TestShareRef:
    def test_an_episode_needs_season_and_episode_in_its_path(self):
        assert share.share_ref("/m/Show/Season 02/Pilot.mkv", _identity()) is None

    def test_an_episode_uses_the_servers_numbers_not_the_paths(self):
        server = _identity(ids=MediaIds("episode", tvdb="275274", season=9, episode=8))
        ref = share.share_ref(EP_PATH, server)
        assert ref == share.ShareRef(MediaIds("episode", tvdb="275274", season=9, episode=8), EP_TVDB, None)

    def test_the_paths_ids_are_ignored(self):
        server = _identity(ids=MediaIds("episode", tvdb="275274", season=2, episode=3))
        ref = share.share_ref(EP_PATH, server)
        assert ref.ids.tmdb is None

    def test_no_server_episode_tvdb_means_no_ref(self):
        assert share.share_ref(EP_PATH, _identity(episode_tvdb=None)) is None
        assert share.share_ref(EP_PATH, None) is None

    def test_an_episode_tvdb_equal_to_the_series_id_means_no_ref(self):
        assert share.share_ref(EP_PATH, _identity(episode_tvdb="275274")) is None

    @pytest.mark.parametrize(
        ("order", "expected"),
        [
            (None, ("tvdb", None)),
            ("aired", ("tvdb", None)),
            ("dvd", ("tvdb", "dvd")),
            ("absolute", ("tvdb", "absolute")),
            ("tmdbAiring", ("tmdb", None)),
            ("", ("tvdb", None)),
            ("Official", ("tvdb", None)),
            ("altdvd", ("tvdb", "dvd")),
            ("alttwo", ("tvdb", "alternate")),
            ("regional", ("tvdb", "regional")),
            ("storyArc", "none"),
            ("Aired", ("tvdb", None)),
            ("Dvd", ("tvdb", "dvd")),
            ("Absolute", ("tvdb", "absolute")),
            (" DVD-Order ", ("tvdb", "dvd")),
            ("Air_Date", ("tvdb", None)),
        ],
    )
    def test_order_matrix(self, order, expected):
        ref = share.share_ref(EP_PATH, _identity(order))
        if expected == "none":
            assert ref is None
            return
        space, mapping = expected
        assert ref.mapping == mapping
        assert (ref.ids.tvdb, ref.ids.tmdb) == (("275274", None) if space == "tvdb" else (None, "60625"))
        assert (ref.ids.season, ref.ids.episode, ref.episode_tvdb) == (2, 3, EP_TVDB)

    def test_an_order_the_server_couldnt_read_means_no_ref(self):
        from media_preview_generator.markers.external_ids import ORDER_UNKNOWN

        assert share.share_ref(EP_PATH, _identity(ORDER_UNKNOWN)) is None

    def test_tmdb_order_without_a_series_tmdb_means_no_ref(self):
        server = _identity("tmdbAiring", ids=MediaIds("episode", tvdb="275274", season=2, episode=3))
        assert share.share_ref(EP_PATH, server) is None

    def test_tvdb_order_without_a_series_tvdb_means_no_ref(self):
        server = _identity("dvd", ids=MediaIds("episode", tmdb="60625", season=2, episode=3))
        assert share.share_ref(EP_PATH, server) is None

    @pytest.mark.parametrize(("season", "episode"), [(0, 1), (1, 0), (None, 1), (1, None)])
    def test_specials_have_no_ref(self, season, episode):
        ids = MediaIds("episode", tvdb="275274", season=season, episode=episode)
        assert share.share_ref("/m/Show/Season 00/Show - S00E01.mkv", _identity(ids=ids)) is None

    @pytest.mark.parametrize("name", ["Show - S02E03-E04.mkv", "Show - S02E03E04.mkv", "Show - S02E03-04.mkv"])
    def test_multi_episode_by_name_or_server_has_no_ref(self, name):
        assert share.share_ref(f"/m/Show/Season 02/{name}", _identity()) is None
        assert share.share_ref(EP_PATH, _identity(multi=True)) is None

    def test_a_dated_episode_has_no_ref(self):
        assert share.share_ref("/m/Show/Season 2024/Show - 2024-01-15.mkv", _identity()) is None

    def test_a_server_that_calls_it_a_film_has_no_episode_ref(self):
        assert share.share_ref(EP_PATH, _identity(ids=MOVIE_IDS)) is None

    def test_a_movie_needs_the_movie_kind_and_a_tmdb_or_imdb_id(self):
        assert share.share_ref("/m/Toy Story.mkv", ServerIdentity(MOVIE_IDS)).ids == MOVIE_IDS
        assert share.share_ref("/m/Toy Story.mkv", ServerIdentity(MediaIds("unknown", tmdb="862"))) is None
        assert share.share_ref("/m/Toy Story.mkv", ServerIdentity(MediaIds("movie", tvdb="5"))) is None
        assert share.share_ref("/m/Toy Story.mkv", ServerIdentity(MediaIds("movie", imdb="tt0114709"))) is not None

    @pytest.mark.parametrize(
        ("path", "server_ids", "expected"),
        [
            ("/m/Toy Story (1995) {tmdb-862}/Toy Story.mkv", MediaIds("movie", tmdb="862"), True),
            ("/m/Toy Story (1995) {tmdb-999}/Toy Story.mkv", MediaIds("movie", tmdb="862"), False),
            (
                "/m/Toy Story (1995) {imdb-tt0000001}/Toy Story.mkv",
                MediaIds("movie", tmdb="862", imdb="tt0114709"),
                False,
            ),
            ("/m/Toy Story (1995) {tmdb-862}/Toy Story.mkv", MediaIds("movie", imdb="tt0114709"), True),
            ("/m/Toy Story.mkv", MediaIds("movie", tmdb="862"), True),
        ],
        ids=["agree", "tmdb-differs", "imdb-differs", "other-key-only", "path-has-none"],
    )
    def test_a_film_whose_path_and_server_ids_disagree_has_no_ref(self, path, server_ids, expected):
        assert (share.share_ref(path, ServerIdentity(server_ids)) is not None) is expected

    def test_a_movie_never_carries_an_episode_id_or_order(self):
        ref = share.share_ref("/m/Toy Story.mkv", ServerIdentity(MOVIE_IDS, "5", "dvd"))
        assert (ref.episode_tvdb, ref.mapping) == (None, None)


class TestSharingKey:
    def test_off(self):
        assert share.sharing_key(_settings(share_on=False)) is None

    def test_no_key(self):
        assert share.sharing_key(_settings(key="")) is None

    def test_a_key_that_cannot_be_sent(self):
        settings = _settings()
        bad = ms.GlobalMarkersSettings(
            True, True, False, (ms.SourceSetting("theintrodb", True, "bad key​", True, "sure"),)
        )
        assert settings is not bad
        assert share.sharing_key(bad) is None

    @pytest.mark.parametrize("mode", ["sure", "mine"])
    def test_on(self, mode):
        assert share.sharing_key(_settings(mode)) == (KEY, mode)


@pytest.fixture
def clock():
    return {"now": NOW}


@pytest.fixture
def store(tmp_path, clock):
    s = MarkerStore(str(tmp_path / "markers.db"), clock=lambda: clock["now"])
    yield s
    s.close()


def _file(store, path=EP_PATH, size=100):
    return store.upsert_file(FileIdentity(path, size, 1), duration_ms=DURATION, season_key="s", is_movie=False)


def _decide(store, rec, marker):
    decision = TypeDecision(marker.type, DecisionStatus.DECIDED, (marker,), None, "chapters")
    store.save_decisions(rec.id, {marker.type: decision}, settings_fingerprint="f")


def _queue(store, rec, marker=None, *, ids=EP_IDS, episode_tvdb=EP_TVDB, mapping=None, ready_at=None, **kw):
    marker = marker or _marker()
    end = kw.pop("end_ms", marker.end_ms)
    store.queue_share(
        rec.id,
        marker.type,
        ids=ids,
        episode_tvdb=episode_tvdb,
        mapping=mapping,
        log_title="Show S02E03",
        start_ms=marker.start_ms,
        end_ms=end,
        duration_ms=DURATION,
        locked=marker.locked,
        ready_at=(ready_at or NOW).isoformat(),
    )


class TestQueueFile:
    def test_queues_each_eligible_type_with_its_ready_time(self, store):
        rec = _file(store)
        markers = {
            T.INTRO: (_marker(),),
            T.CREDITS: (_marker(T.CREDITS, 2_000_000, 2_399_500, ("user",), True),),
            T.RECAP: (_marker(T.RECAP, 0, 10_000, ("season_audio",)),),
        }
        share.queue_file(
            store, rec, markers, mode="sure", ref=lambda: share.ShareRef(EP_IDS, EP_TVDB, None), log_title="t", now=NOW
        )
        rows = store.share_rows(rec.id)
        assert set(rows) == {T.INTRO, T.CREDITS}
        assert rows[T.INTRO].ready_at == (NOW + timedelta(hours=24)).isoformat()
        assert rows[T.CREDITS].ready_at == NOW.isoformat()
        assert rows[T.CREDITS].end_ms is None

    def test_an_ineligible_file_gets_no_row_and_ref_is_not_called(self, store):
        rec = _file(store)
        ref = MagicMock()
        share.queue_file(
            store, rec, {T.INTRO: (_marker(by=("theintrodb",)),)}, mode="sure", ref=ref, log_title="t", now=NOW
        )
        assert store.share_rows(rec.id) == {}
        ref.assert_not_called()

    def test_ref_is_not_called_when_the_times_are_unchanged(self, store):
        rec = _file(store)
        markers = {T.INTRO: (_marker(),)}
        share.queue_file(
            store, rec, markers, mode="sure", ref=lambda: share.ShareRef(EP_IDS, EP_TVDB, None), log_title="t", now=NOW
        )
        ref = MagicMock()
        share.queue_file(store, rec, markers, mode="sure", ref=ref, log_title="t", now=NOW + timedelta(hours=1))
        ref.assert_not_called()
        assert store.share_rows(rec.id)[T.INTRO].ready_at == (NOW + timedelta(hours=24)).isoformat()

    def test_ref_is_called_again_when_the_times_changed(self, store):
        rec = _file(store)
        share.queue_file(
            store,
            rec,
            {T.INTRO: (_marker(),)},
            mode="sure",
            ref=lambda: share.ShareRef(EP_IDS, EP_TVDB, None),
            log_title="t",
            now=NOW,
        )
        ref = MagicMock(return_value=share.ShareRef(EP_IDS, EP_TVDB, None))
        share.queue_file(store, rec, {T.INTRO: (_marker(start=2000),)}, mode="sure", ref=ref, log_title="t", now=NOW)
        ref.assert_called_once()
        assert store.share_rows(rec.id)[T.INTRO].start_ms == 2000

    def test_a_legacy_episode_row_is_requeued_with_the_new_identity(self, store):
        rec = _file(store)
        _queue(store, rec, episode_tvdb=None)
        ref = MagicMock(return_value=share.ShareRef(EP_IDS, EP_TVDB, "dvd"))
        share.queue_file(store, rec, {T.INTRO: (_marker(),)}, mode="sure", ref=ref, log_title="t", now=NOW)
        ref.assert_called_once()
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.episode_tvdb, row.mapping, row.identity_complete) == (EP_TVDB, "dvd", True)

    def test_a_row_whose_ref_is_now_none_is_dropped(self, store):
        rec = _file(store)
        _queue(store, rec, episode_tvdb=None)
        share.queue_file(store, rec, {T.INTRO: (_marker(),)}, mode="sure", ref=lambda: None, log_title="t", now=NOW)
        assert store.share_rows(rec.id) == {}

    def test_a_sent_row_is_never_dropped_for_a_missing_ref(self, store):
        rec = _file(store)
        _queue(store, rec)
        store.record_share_result(rec.id, T.INTRO, store_mod.SHARE_SENT)
        share.queue_file(
            store, rec, {T.INTRO: (_marker(start=5000),)}, mode="sure", ref=lambda: None, log_title="t", now=NOW
        )
        assert store.share_rows(rec.id)[T.INTRO].status == store_mod.SHARE_SENT

    def test_an_overlapping_span_is_not_queued(self, store):
        rec = _file(store)
        markers = {
            T.CREDITS: (_marker(T.CREDITS, 2_000_000, 2_395_000),),
            T.PREVIEW: (_marker(T.PREVIEW, 2_300_000, 2_380_000),),
        }
        share.queue_file(
            store, rec, markers, mode="sure", ref=lambda: share.ShareRef(EP_IDS, EP_TVDB, None), log_title="t", now=NOW
        )
        assert set(store.share_rows(rec.id)) == {T.CREDITS}

    def test_a_known_ref_replaces_the_ids_of_an_unsent_row_without_a_request(self, store):
        rec = _file(store)
        _queue(store, rec)
        new = share.ShareRef(MediaIds("episode", tvdb="275274", season=5, episode=6), "9002", "dvd")
        ref = MagicMock(return_value=new)
        share.queue_file(
            store, rec, {T.INTRO: (_marker(),)}, mode="sure", ref=ref, ref_is_free=True, log_title="t", now=NOW
        )
        ref.assert_called_once()
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.season, row.episode, row.episode_tvdb, row.mapping, row.status) == (5, 6, "9002", "dvd", "waiting")

    def test_a_known_ref_that_is_now_none_drops_the_unsent_row(self, store):
        rec = _file(store)
        _queue(store, rec)
        share.queue_file(
            store,
            rec,
            {T.INTRO: (_marker(),)},
            mode="sure",
            ref=lambda: None,
            ref_is_free=True,
            log_title="t",
            now=NOW,
        )
        assert store.share_rows(rec.id) == {}

    def test_a_sent_row_is_left_alone_by_a_known_ref(self, store):
        rec = _file(store)
        _queue(store, rec)
        store.record_share_result(rec.id, T.INTRO, store_mod.SHARE_SENT)
        share.queue_file(
            store,
            rec,
            {T.INTRO: (_marker(),)},
            mode="sure",
            ref=lambda: None,
            ref_is_free=True,
            log_title="t",
            now=NOW,
        )
        assert store.share_rows(rec.id)[T.INTRO].status == store_mod.SHARE_SENT

    def test_no_ref_means_no_row(self, store):
        rec = _file(store)
        share.queue_file(store, rec, {T.INTRO: (_marker(),)}, mode="sure", ref=lambda: None, log_title="t", now=NOW)
        assert store.share_rows(rec.id) == {}

    def test_locking_a_waiting_span_makes_it_ready_now(self, store):
        rec = _file(store)
        share.queue_file(
            store,
            rec,
            {T.INTRO: (_marker(),)},
            mode="sure",
            ref=lambda: share.ShareRef(EP_IDS, EP_TVDB, None),
            log_title="t",
            now=NOW,
        )
        locked = _marker(by=("user",), locked=True)
        share.queue_file(store, rec, {T.INTRO: (locked,)}, mode="sure", ref=MagicMock(), log_title="t", now=NOW)
        assert store.share_rows(rec.id)[T.INTRO].ready_at == NOW.isoformat()

    def test_a_queued_span_that_stops_qualifying_is_dropped(self, store):
        rec = _file(store)
        share.queue_file(
            store,
            rec,
            {T.INTRO: (_marker(),)},
            mode="sure",
            ref=lambda: share.ShareRef(EP_IDS, EP_TVDB, None),
            log_title="t",
            now=NOW,
        )
        share.queue_file(
            store, rec, {T.INTRO: (_marker(by=("skipdb",)),)}, mode="sure", ref=MagicMock(), log_title="t", now=NOW
        )
        assert store.share_rows(rec.id) == {}


def _resp(status=200, body=None, headers=None):
    r = MagicMock(status_code=status, headers=headers or {})
    r.json.return_value = body if body is not None else {}
    return r


MAPPED = {"tvdb_id": 275274, "tvdb_episode_id": int(EP_TVDB), "season": 2, "episode": 3}
ACCEPTED = {"ok": True, "submissions": [{"id": "sub-1", "tvdbId": 275274, "season": 2, "episode": 3}]}


class Net:
    """A mocked TheIntroDB: records every request and answers from queues."""

    def __init__(self):
        self.lookup = [_resp(404, {})]
        self.map = [_resp(200, MAPPED)]
        self.submit = [_resp(200, ACCEPTED)]
        self.requests: list[tuple[str, str, dict]] = []
        self.limiters: dict[str, SourceLimiter] = {}
        self.session = MagicMock()
        self.session.get.side_effect = self._get
        self.session.post.side_effect = self._post

    @staticmethod
    def _next(queue):
        item = queue[0] if len(queue) == 1 else queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def _get(self, url, **kw):
        self.requests.append(("GET", url, kw))
        return self._next(self.lookup)

    def _post(self, url, **kw):
        self.requests.append(("POST", url, kw))
        return self._next(self.map if url.endswith("/map") else self.submit)

    def posts(self, suffix):
        return [r for r in self.requests if r[0] == "POST" and r[1].endswith(suffix)]


@pytest.fixture
def net():
    n = Net()
    limiters = n.limiters

    def limiter(name):
        return limiters.setdefault(name, SourceLimiter(name, min_interval_s=0.0))

    with (
        patch.object(share, "http_session", return_value=n.session),
        patch.object(share, "_limiter", side_effect=limiter),
        patch("media_preview_generator.markers.sources.theintrodb.get_limiter", side_effect=limiter),
    ):
        yield n


@pytest.fixture
def log():
    lines: list[tuple[str, str]] = []
    with patch.object(share.job_log, "write_line", side_effect=lambda text, level="INFO": lines.append((level, text))):
        yield lines


def _ready_episode(store, marker=None, **kw):
    marker = marker or _marker()
    rec = _file(store)
    _decide(store, rec, marker)
    _queue(store, rec, marker, **kw)
    return rec


def _send(store, mode="sure", **kw):
    return share.send_ready(
        store=store,
        settings=_settings(mode),
        cancel_check=kw.pop("cancel_check", None),
        pause_check=kw.pop("pause_check", None),
        now=NOW,
        **kw,
    )


def _status(store, rec, mtype=T.INTRO):
    return store.share_rows(rec.id)[mtype].status


class TestSendReady:
    def test_movie_body_is_exact_with_a_to_end_credit(self, store, net, log):
        rec = _file(store, "/m/Toy Story (1995) {tmdb-862}/Toy Story.mkv")
        marker = _marker(T.CREDITS, 2_000_000, DURATION, ("chapters",))
        _decide(store, rec, marker)
        _queue(store, rec, marker, ids=MOVIE_IDS, episode_tvdb=None, end_ms=None)
        assert _send(store) == []
        ((_, url, kw),) = net.posts("/submit")
        assert url == "https://api.theintrodb.org/v4/submit"
        assert kw["json"] == {
            "type": "movie",
            "segment": "credits",
            "tmdb_id": 862,
            "start_ms": 2_000_000,
            "video_duration_ms": DURATION,
        }
        assert kw["headers"]["Authorization"] == f"Bearer {KEY}"
        assert net.posts("/map") == []
        assert _status(store, rec, T.CREDITS) == store_mod.SHARE_SENT

    @pytest.mark.parametrize("duration", [299_999, 21_600_001])
    def test_duration_is_omitted_out_of_range(self, store, net, duration):
        _ready_episode(store)
        with store._tx() as conn:
            conn.execute("UPDATE theintrodb_shares SET duration_ms=?", (duration,))
        _send(store)
        assert "video_duration_ms" not in net.posts("/submit")[0][2]["json"]

    @pytest.mark.parametrize(
        ("ids", "mapping", "key", "value"),
        [
            (EP_IDS, None, "tvdb_id", 275274),
            (EP_IDS, "dvd", "tvdb_id", 275274),
            (MediaIds("episode", tmdb="60625", season=2, episode=3), None, "tmdb_id", 60625),
        ],
        ids=["tvdb", "tvdb-dvd", "tmdb"],
    )
    def test_an_episode_maps_without_times_then_submits_with_the_tvdb_episode_id(
        self, store, net, log, ids, mapping, key, value
    ):
        rec = _ready_episode(store, ids=ids, mapping=mapping)
        net.map = [_resp(200, {**MAPPED, "tvdb_id": 275274})]
        _send(store)
        mapped, submitted = net.posts("/map")[0][2]["json"], net.posts("/submit")[0][2]["json"]
        extra = {"mapping": mapping} if mapping else {}
        assert mapped == {"type": "tv", key: value, "season": 2, "episode": 3, **extra}
        assert submitted == {
            "type": "tv",
            "segment": "intro",
            key: value,
            "season": 2,
            "episode": 3,
            **extra,
            "tvdb_episode_id": 9001,
            "start_ms": 1000,
            "end_ms": 60_000,
            "video_duration_ms": DURATION,
        }
        assert net.requests[0][2]["params"].get("mapping") == (mapping if key == "tvdb_id" else None)
        assert _status(store, rec) == store_mod.SHARE_SENT
        assert ("INFO", "Show S02E03 · sent intro 0:01 → 1:00 to TheIntroDB") in log
        assert ("INFO", "Shared with TheIntroDB: 1 sent, 0 already there, 0 skipped") in log

    def test_no_path_or_server_name_in_any_request(self, store, net):
        _ready_episode(store, mapping="dvd")
        _send(store)
        text = repr(net.requests)
        assert "/m/" not in text and "Season 02" not in text and "Show -" not in text
        assert {url for _, url, _ in net.requests} == {
            "https://api.theintrodb.org/v4/media",
            "https://api.theintrodb.org/v4/map",
            "https://api.theintrodb.org/v4/submit",
        }

    @pytest.mark.parametrize(
        "mapped",
        [{**MAPPED, "tvdb_episode_id": 4242}, {**MAPPED, "tvdb_episode_id": None}, {"tvdb_id": 275274}, {}],
        ids=["other-episode", "null-id", "no-id", "empty"],
    )
    def test_map_episode_id_mismatch_is_not_sent(self, store, net, log, mapped):
        net.map = [_resp(200, mapped)]
        rec = _ready_episode(store)
        _send(store)
        assert net.posts("/submit") == []
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.status, row.detail) == (store_mod.SHARE_EPISODE_MISMATCH, "different_episode")
        assert (
            "WARNING",
            "Show S02E03 · intro not sent, TheIntroDB matches these numbers to a different episode",
        ) in log

    def test_map_without_an_episode_id_is_not_sent(self, store, net):
        net.map = [_resp(200, {"tvdb_id": 275274, "season": 2})]
        rec = _ready_episode(store)
        _send(store)
        assert net.posts("/submit") == []
        assert _status(store, rec) == store_mod.SHARE_EPISODE_MISMATCH

    def test_map_series_mismatch_is_not_sent(self, store, net):
        net.map = [_resp(200, {**MAPPED, "tvdb_id": 1})]
        rec = _ready_episode(store)
        _send(store)
        assert net.posts("/submit") == []
        assert _status(store, rec) == store_mod.SHARE_EPISODE_MISMATCH

    def test_a_tmdb_addressed_map_does_not_compare_the_series(self, store, net):
        net.map = [_resp(200, {**MAPPED, "tvdb_id": 1})]
        rec = _ready_episode(store, ids=MediaIds("episode", tmdb="60625", season=2, episode=3))
        _send(store)
        assert _status(store, rec) == store_mod.SHARE_SENT

    @pytest.mark.parametrize("mtype", [T.INTRO, T.CREDITS])
    def test_zero_zero_on_theintrodb_blocks_map_and_submit(self, store, net, log, mtype):
        body = {"type": "tv", "season": 2, "episode": 3, mtype.value: [{"start_ms": 0, "end_ms": 0}]}
        net.lookup = [_resp(200, body)]
        rec = _ready_episode(store, _marker(mtype, 100_000, 160_000))
        _send(store)
        assert net.posts("/map") == [] and net.posts("/submit") == []
        assert _status(store, rec, mtype) == store_mod.SHARE_ALREADY_THERE

    def test_a_legacy_episode_row_is_dropped_unsent(self, store, net):
        rec = _ready_episode(store, episode_tvdb=None)
        _send(store)
        assert net.requests == []
        assert store.share_rows(rec.id) == {}

    def test_the_lookup_carries_the_ids_numbers_and_mapping(self, store, net):
        _ready_episode(store, mapping="dvd")
        _send(store)
        assert net.requests[0][2]["params"] == {
            "tvdb_id": "275274",
            "season": 2,
            "episode": 3,
            "duration_ms": DURATION,
            "details": "true",
            "mapping": "dvd",
            "tvdb_episode_id": 9001,
        }

    def test_a_film_lookup_has_no_episode_id(self, store, net):
        rec = _file(store, "/m/Toy Story (1995) {tmdb-862}/Toy Story.mkv")
        marker = _marker(T.CREDITS, 2_000_000, DURATION)
        _decide(store, rec, marker)
        _queue(store, rec, marker, ids=MOVIE_IDS, episode_tvdb=None, end_ms=None)
        _send(store)
        assert "tvdb_episode_id" not in net.requests[0][2]["params"]

    def test_the_answers_numbers_are_not_compared_when_an_order_is_sent(self, store, net):
        body = {"tvdb_id": 275274, "type": "tv", "season": 1, "episode": 9, "intro": [{"start_ms": 1, "end_ms": 5000}]}
        net.lookup = [_resp(200, body)]
        rec = _ready_episode(store, mapping="dvd")
        _send(store)
        assert _status(store, rec) == store_mod.SHARE_ALREADY_THERE

    @pytest.mark.parametrize("status", [400, 422])
    def test_a_rejected_pre_check_is_refused_for_good_and_the_next_row_goes_on(self, store, net, log, status):
        first, second = _two_rows(store)
        net.lookup = [_resp(status, {"error": "Invalid  season"}), _resp(404, {})]
        _send(store)
        row = store.share_rows(first.id)[T.INTRO]
        assert (row.status, row.detail) == (store_mod.SHARE_REFUSED, "Invalid season")
        assert _status(store, second) == store_mod.SHARE_SENT
        assert len(net.posts("/map")) == 1

    def test_rejected_pre_checks_do_not_count_toward_the_two_failure_stop(self, store, net):
        first, second = _two_rows(store)
        third = store.upsert_file(
            FileIdentity("/m/Show (2020) {tmdb-60625}/Season 02/Show - S02E05.mkv", 1, 1),
            duration_ms=DURATION,
            season_key="s",
            is_movie=False,
        )
        _decide(store, third, _marker())
        _queue(store, third, ids=MediaIds("episode", tvdb="275274", season=2, episode=5))
        net.lookup = [_resp(400, {"error": "bad"}), _resp(422, {}), _resp(404, {})]
        _send(store)
        assert _status(store, first) == _status(store, second) == store_mod.SHARE_REFUSED
        assert _status(store, third) == store_mod.SHARE_SENT

    def test_four_types_of_one_file_make_one_lookup_and_one_map(self, store, net):
        rec = _file(store)
        spans = {
            T.INTRO: (1000, 60_000),
            T.RECAP: (70_000, 100_000),
            T.CREDITS: (2_000_000, 2_300_000),
            T.PREVIEW: (2_350_000, 2_390_000),
        }
        decisions = {}
        for mtype, (start, end) in spans.items():
            marker = _marker(mtype, start, end)
            decisions[mtype] = TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, "chapters")
            _queue(store, rec, marker)
        store.save_decisions(rec.id, decisions, settings_fingerprint="f")
        _send(store)
        assert len([r for r in net.requests if r[0] == "GET"]) == 1
        assert len(net.posts("/map")) == 1
        assert len(net.posts("/submit")) == 4

    @pytest.mark.parametrize(("kind", "word"), [("episode", "episode"), ("film", "film")])
    def test_a_zero_zero_row_is_already_there_with_the_no_segment_detail(self, store, net, log, kind, word):
        if kind == "episode":
            body = {"type": "tv", "season": 2, "episode": 3, "intro": [{"start_ms": 0, "end_ms": 0}]}
            rec = _ready_episode(store)
        else:
            body = {"type": "movie", "intro": [{"start_ms": 0, "end_ms": 0}]}
            rec = _file(store, "/m/Toy Story (1995) {tmdb-862}/Toy Story.mkv")
            _decide(store, rec, _marker())
            _queue(store, rec, ids=MOVIE_IDS, episode_tvdb=None)
        net.lookup = [_resp(200, body)]
        _send(store)
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.status, row.detail) == (store_mod.SHARE_ALREADY_THERE, "no_segment")
        assert ("INFO", f"Show S02E03 · intro not sent, TheIntroDB has this {word} marked as having none") in log
        assert store.share_counts("2026-12-11")["already_there"] == 1

    def test_a_type_theintrodb_has_skips_map_and_submit(self, store, net, log):
        body = {"type": "tv", "season": 2, "episode": 3, "intro": [{"start_ms": 0, "end_ms": 50_000}]}
        net.lookup = [_resp(200, body)]
        rec = _ready_episode(store)
        _send(store)
        assert net.posts("/map") == [] and net.posts("/submit") == []
        assert net.requests[0][2]["params"]["details"] == "true"
        assert _status(store, rec) == store_mod.SHARE_ALREADY_THERE
        assert ("INFO", "Show S02E03 · intro not sent, TheIntroDB already has one") in log

    def test_409_is_refused_as_own_overlap_and_not_counted(self, store, net, log):
        net.submit = [_resp(409, {"message": "overlaps"})]
        rec = _ready_episode(store)
        _send(store)
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.status, row.detail) == (store_mod.SHARE_REFUSED, "own_overlap")
        assert ("WARNING", "Show S02E03 · intro not sent, it overlaps times you sent to TheIntroDB before") in log
        assert store.share_counts("2026-12-11")["already_there"] == 0
        assert store.ready_shares(now=NOW + timedelta(days=400), recheck_before=NOW, limit=10) == []

    @pytest.mark.parametrize(
        ("body", "reason"),
        [
            ({"message": "Segment too short"}, "Segment too short"),
            ({"error": "bad"}, "bad"),
            ({}, "HTTP 400"),
            ({"message": "x" * 300}, "x" * 120),
        ],
    )
    def test_400_is_refused_with_its_reason(self, store, net, body, reason):
        net.submit = [_resp(400, body)]
        rec = _ready_episode(store)
        _send(store)
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.status, row.detail) == (store_mod.SHARE_REFUSED, reason)

    def _two_waiting(self, store):
        first = _ready_episode(store)
        other = store.upsert_file(
            FileIdentity("/m/Show (2020) {tmdb-60625}/Season 02/Show - S02E04.mkv", 1, 1),
            duration_ms=DURATION,
            season_key="s",
            is_movie=False,
        )
        _decide(store, other, _marker())
        _queue(store, other, ids=MediaIds("episode", tvdb="275274", season=2, episode=4))
        return first, other

    @pytest.mark.parametrize("where", ["lookup", "map", "submit"])
    def test_401_says_the_key_was_refused(self, store, net, where):
        setattr(net, where, [_resp(401, {})])
        first, other = self._two_waiting(store)
        assert _send(store) == [share.KEY_REFUSED_WARNING]
        assert _status(store, first) == _status(store, other) == store_mod.SHARE_WAITING

    @pytest.mark.parametrize("where", ["lookup", "map", "submit"])
    def test_403_says_the_account_is_locked(self, store, net, where):
        setattr(net, where, [_resp(403, {"error": "Your account has been locked"})])
        first, other = self._two_waiting(store)
        warnings = _send(store)
        assert warnings == [share.ACCOUNT_LOCKED_WARNING]
        assert warnings[0] == "Couldn't share with TheIntroDB: your TheIntroDB account is locked."
        assert _status(store, first) == _status(store, other) == store_mod.SHARE_WAITING

    @pytest.mark.parametrize("body", [{}, {"ok": False, "submissions": [{"id": "x"}]}, {"ok": True, "submissions": []}])
    def test_submit_200_without_ok_or_submissions_stays_waiting(self, store, net, body):
        net.submit = [_resp(200, body)]
        rec = _ready_episode(store)
        _send(store)
        assert _status(store, rec) == store_mod.SHARE_WAITING

    def test_sent_records_submission_id_and_theintrodb_identity(self, store, net):
        net.submit = [
            _resp(200, {"ok": True, "submissions": [{"id": "sub-77", "tvdbId": 275274, "season": 1, "episode": 4}]})
        ]
        rec = _ready_episode(store, mapping="dvd")
        _send(store)
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.status, row.detail) == (store_mod.SHARE_SENT, "sub-77")
        assert store.sent_share_spans(tvdb="275274", season=1, episode=4) == [(T.INTRO, 1000, 60_000)]

    def test_episode_not_found_is_refused_without_map(self, store, net, log):
        net.lookup = [_resp(404, {"code": "episode_not_found"})]
        rec = _ready_episode(store)
        _send(store)
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.status, row.detail) == (store_mod.SHARE_REFUSED, "episode_not_found")
        assert net.posts("/map") == [] and net.posts("/submit") == []
        assert ("WARNING", "Show S02E03 · intro not sent, TheIntroDB can't find this episode") in log

    def test_media_not_found_by_tvdb_still_maps(self, store, net):
        net.lookup = [_resp(404, {"code": "media_not_found"})]
        rec = _ready_episode(store)
        _send(store)
        assert len(net.posts("/map")) == 1
        assert _status(store, rec) == store_mod.SHARE_SENT

    def test_media_not_found_by_tmdb_is_refused(self, store, net, log):
        net.lookup = [_resp(404, {"code": "media_not_found"})]
        rec = _ready_episode(store, ids=MediaIds("episode", tmdb="60625", season=2, episode=3))
        _send(store)
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.status, row.detail) == (store_mod.SHARE_REFUSED, "media_not_found")
        assert net.posts("/map") == []
        assert ("WARNING", "Show S02E03 · intro not sent, TheIntroDB can't find this title") in log

    def test_an_exhausted_map_budget_makes_no_request_either(self, store, net, log):
        limiter = net.limiters.setdefault("theintrodb_map", SourceLimiter("theintrodb_map", min_interval_s=0.0))
        limiter.record(200, {"x-usagelimit-limit": "1500", "x-usagelimit-remaining": "0"})
        rec = _ready_episode(store)
        assert _send(store) == []
        assert net.requests == []
        assert ("WARNING", share.daily_limit_line(None)) in log
        assert _status(store, rec) == store_mod.SHARE_WAITING

    def test_an_exhausted_submit_budget_makes_no_request(self, store, net, log):
        limiter = net.limiters.setdefault("theintrodb_submit", SourceLimiter("theintrodb_submit", min_interval_s=0.0))
        limiter.record(200, {"x-usagelimit-limit": "1000", "x-usagelimit-remaining": "0"})
        rec = _ready_episode(store)
        assert _send(store) == []
        assert net.requests == []
        assert ("WARNING", share.daily_limit_line(None)) in log
        assert _status(store, rec) == store_mod.SHARE_WAITING

    def test_post_budget_refusal_only_at_zero_remaining(self, store, net):
        limiter = net.limiters.setdefault(
            "theintrodb_submit", SourceLimiter("theintrodb_submit", min_interval_s=0.0, reserve_fraction=0.0)
        )
        limiter.record(200, {"x-usagelimit-limit": "1000", "x-usagelimit-remaining": "100"})
        rec = _ready_episode(store)
        _send(store)
        assert _status(store, rec) == store_mod.SHARE_SENT

    @pytest.mark.parametrize(
        ("reset", "expected"),
        [
            (datetime(2026, 12, 11, 14, 32, tzinfo=UTC), "after it resets at 2026-12-11 14:32 UTC"),
            (None, "after it resets"),
        ],
    )
    def test_daily_limit_line_names_the_reset_time(self, store, net, log, reset, expected):
        limiter = MagicMock()
        limiter.exhausted.return_value = True
        limiter.resets_at.return_value = reset
        net.limiters["theintrodb_submit"] = limiter
        _ready_episode(store)
        _send(store)
        assert ("WARNING", f"TheIntroDB's daily sharing limit was reached. The rest are sent {expected}.") in log

    def test_a_usage_limit_stops_the_job_and_nothing_is_sent_until_it_resets(self, store, net, log):
        net.submit = [_resp(429, {"code": "usage_limit_exceeded"})]
        rec = _ready_episode(store)
        assert _send(store) == []
        assert net.limiters["theintrodb_submit"].exhausted()
        assert ("WARNING", share.daily_limit_line(None)) in log
        assert _status(store, rec) == store_mod.SHARE_WAITING
        net.requests.clear()
        _send(store)
        assert net.requests == []
        net.limiters.clear()
        net.submit = [_resp(200, ACCEPTED)]
        _send(store)
        assert _status(store, rec) == store_mod.SHARE_SENT

    def test_a_daily_429_without_headers_shows_the_limit_in_the_inspector(self, store, net):
        net.map = [_resp(429, {"code": "usage_limit_exceeded"})]
        rec = _ready_episode(store)
        _send(store)
        assert net.limiters["theintrodb_map"].exhausted()
        result = share.inspector_sharing(store, rec, {T.INTRO: (_marker(),)}, [], _settings())
        assert result[T.INTRO.value]["detail"] == "daily_limit"

    def test_another_429_ends_the_step_without_using_up_the_day(self, store, net):
        net.submit = [_resp(429, {"code": "rate_limited"})]
        rec = _ready_episode(store)
        _send(store)
        assert not net.limiters["theintrodb_submit"].exhausted()
        assert _status(store, rec) == store_mod.SHARE_WAITING

    @pytest.mark.parametrize("failure", [_resp(500, {}), _resp(503, {}), requests.ConnectionError("down")])
    def test_a_transient_failure_leaves_the_span_waiting(self, store, net, failure):
        net.submit = [failure]
        rec = _ready_episode(store)
        assert _send(store) == []
        assert _status(store, rec) == store_mod.SHARE_WAITING

    def test_the_cap_limits_a_job(self, store, net):
        recs = []
        for n in range(3):
            rec = store.upsert_file(
                FileIdentity(f"/m/Show (2020) {{tmdb-60625}}/Season 02/Show - S02E0{n}.mkv", 1, 1),
                duration_ms=DURATION,
                season_key="s",
                is_movie=False,
            )
            _decide(store, rec, _marker())
            _queue(store, rec, ids=MediaIds("episode", tvdb="275274", season=2, episode=n + 1))
            recs.append(rec)
        _send(store, cap=2)
        assert len(net.posts("/submit")) == 2

    def test_cancel_and_pause_stop_between_rows(self, store, net):
        rec = _ready_episode(store)
        _send(store, cancel_check=lambda: True)
        _send(store, pause_check=lambda: True)
        assert net.requests == []
        assert _status(store, rec) == store_mod.SHARE_WAITING

    @pytest.mark.parametrize("change", ["changed", "unlocked", "mode_mine"])
    def test_a_row_is_dropped_when_its_marker_no_longer_qualifies(self, store, net, change):
        rec = _file(store)
        _queue(store, rec, _marker(by=("user",), locked=True) if change == "unlocked" else _marker())
        if change == "changed":
            _decide(store, rec, _marker(start=9000))
        elif change == "unlocked":
            _decide(store, rec, _marker(by=("season_audio",)))
        else:
            _decide(store, rec, _marker())
        _send(store, "mine" if change == "mode_mine" else "sure")
        assert store.share_rows(rec.id) == {}
        assert net.requests == []

    def test_sharing_off_makes_no_request(self, store, net):
        _ready_episode(store)
        share.send_ready(store=store, settings=_settings(share_on=False), cancel_check=None, pause_check=None, now=NOW)
        assert net.requests == []

    def test_the_key_is_never_logged(self, store, net):
        net.map = [_resp(400, {"message": "no"}), requests.ConnectionError("down"), _resp(200, MAPPED)]
        net.submit = [_resp(400, {"message": "no"}), requests.ConnectionError("down")]
        _ready_episode(store)
        sink: list[str] = []
        handler = logger.add(lambda m: sink.append(str(m)), level="DEBUG")
        try:
            _send(store)
            _send(store)
            _send(store)
        finally:
            logger.remove(handler)
        assert KEY not in "".join(sink)
        assert KEY not in repr([r[2].get("json") for r in net.requests]) and KEY not in repr(
            [r[2].get("params") for r in net.requests]
        )

    def test_a_180_day_old_already_there_is_asked_again_and_sent_when_missing(self, store, net, clock):
        rec = _ready_episode(store)
        clock["now"] = NOW - timedelta(days=181)
        store.record_share_result(rec.id, T.INTRO, store_mod.SHARE_ALREADY_THERE)
        _send(store)
        assert _status(store, rec) == store_mod.SHARE_SENT

    def test_one_sender_at_a_time(self, store, net):
        _ready_episode(store)
        inside = []
        original = net.session.post.side_effect

        def slow(url, **kw):
            inside.append(share._send_lock.locked())
            return original(url, **kw)

        net.session.post.side_effect = slow
        _send(store)
        assert inside and all(inside)


def _second_episode(store):
    other = store.upsert_file(
        FileIdentity("/m/Show (2020) {tmdb-60625}/Season 02/Show - S02E04.mkv", 1, 1),
        duration_ms=DURATION,
        season_key="s",
        is_movie=False,
    )
    _decide(store, other, _marker())
    _queue(store, other, ids=MediaIds("episode", tvdb="275274", season=2, episode=4))
    return other


def _two_rows(store):
    return _ready_episode(store), _second_episode(store)


def _budget_limiter(name="theintrodb"):
    limiter = MagicMock()
    limiter.acquire.return_value = Acquire.BUDGET_EXHAUSTED
    limiter.exhausted.return_value = False
    limiter.resets_at.return_value = None
    return limiter


DIFFERENT_ITEM = {"type": "tv", "season": 9, "episode": 9, "tvdb_episode_id": 424242}
HAS_ONE = {"type": "tv", "season": 2, "episode": 3, "intro": [{"start_ms": 0, "end_ms": 50_000}]}


class TestSendLoopAnswers:
    @pytest.mark.parametrize(
        ("where", "response", "expected"),
        [
            ("submit", _resp(400, {"message": "bad"}), store_mod.SHARE_REFUSED),
            ("submit", _resp(409, {}), store_mod.SHARE_REFUSED),
            ("map", _resp(400, {"message": "bad"}), store_mod.SHARE_REFUSED),
            ("map", _resp(409, {}), store_mod.SHARE_REFUSED),
            ("lookup", _resp(200, HAS_ONE), store_mod.SHARE_ALREADY_THERE),
            ("lookup", _resp(200, DIFFERENT_ITEM), store_mod.SHARE_EPISODE_MISMATCH),
        ],
    )
    def test_a_rows_own_answer_is_recorded_and_the_next_row_is_still_sent(self, store, net, where, response, expected):
        first, second = _two_rows(store)
        # Only the first row meets the answer: the queue pops it, then the default answers.
        setattr(net, where, [response, getattr(net, where)[0]])
        _send(store)
        assert _status(store, first) == expected
        assert _status(store, second) == store_mod.SHARE_SENT

    def test_not_applicable_lookup_is_refused_and_the_next_row_is_still_sent(self, store, net):
        first, second = _two_rows(store)
        with store._tx() as conn:
            conn.execute("UPDATE theintrodb_shares SET duration_ms=NULL WHERE file_id=?", (first.id,))
        _send(store)
        assert _status(store, first) == store_mod.SHARE_REFUSED
        assert _status(store, second) == store_mod.SHARE_SENT

    def test_different_item_lookup_logs_the_mismatch_warning(self, store, net, log):
        net.lookup = [_resp(200, DIFFERENT_ITEM)]
        rec = _ready_episode(store)
        assert _send(store) == []
        assert ("WARNING", "Show S02E03 · intro not sent, TheIntroDB answered for a different title") in log
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.status, row.detail) == (store_mod.SHARE_EPISODE_MISMATCH, "different_title")


class TestSendLoopStops:
    def test_a_lookup_budget_refusal_ends_this_job_only(self, store, net, log):
        net.limiters["theintrodb"] = _budget_limiter()
        first, second = _two_rows(store)
        assert _send(store) == []
        assert share.daily_limit_line(None) not in [text for _, text in log]
        assert ("INFO", share.BUDGET_WAIT_NOTE) in log
        assert _status(store, first) == _status(store, second) == store_mod.SHARE_WAITING
        assert net.requests == []

    @pytest.mark.parametrize("limiter_name", ["theintrodb_map", "theintrodb_submit"])
    def test_a_post_budget_refusal_stops_the_step(self, store, net, log, limiter_name):
        net.limiters[limiter_name] = _budget_limiter()
        first, second = _two_rows(store)
        assert _send(store) == []
        assert ("WARNING", share.daily_limit_line(None)) in log
        assert _status(store, first) == _status(store, second) == store_mod.SHARE_WAITING

    @pytest.mark.parametrize("where", ["map", "submit"])
    def test_a_usage_limit_stops_the_step(self, store, net, where, log):
        setattr(net, where, [_resp(429, {"code": "usage_limit_exceeded"})])
        first, second = _two_rows(store)
        _send(store)
        assert ("WARNING", share.daily_limit_line(None)) in log
        assert _status(store, first) == _status(store, second) == store_mod.SHARE_WAITING
        assert len(net.posts("/map")) == 1

    def test_another_rate_limit_ends_the_step_with_an_info_line(self, store, net, log):
        net.map = [_resp(429, {})]
        first, second = _two_rows(store)
        _send(store)
        assert ("INFO", share.SLOW_DOWN_NOTE) in log
        assert _status(store, first) == _status(store, second) == store_mod.SHARE_WAITING
        assert len(net.posts("/map")) == 1

    def test_cancel_after_the_first_submit_leaves_the_second_waiting(self, store, net):
        first, second = _two_rows(store)
        _send(store, cancel_check=lambda: len(net.posts("/submit")) >= 1)
        assert len(net.posts("/submit")) == 1
        assert _status(store, first) == store_mod.SHARE_SENT
        assert _status(store, second) == store_mod.SHARE_WAITING


class TestTransientFailures:
    @pytest.mark.parametrize(
        "failure",
        [_resp(200, {}), _resp(500, {}), _resp(503, {}), requests.ConnectionError("down")],
        ids=["unexpected", "500", "503", "network"],
    )
    def test_a_failed_lookup_is_postponed_and_the_next_row_is_sent(self, store, net, failure):
        first, second = _two_rows(store)
        net.lookup = [failure, _resp(404, {})]
        _send(store)
        row = store.share_rows(first.id)[T.INTRO]
        assert row.status == store_mod.SHARE_WAITING
        assert row.ready_at == (NOW + share.TRANSIENT_DELAY).isoformat()
        assert _status(store, second) == store_mod.SHARE_SENT

    def test_a_failed_submit_is_postponed_six_hours_and_the_next_row_is_sent(self, store, net):
        net.submit = [_resp(500, {}), _resp(200, ACCEPTED)]
        first, second = _two_rows(store)
        _send(store)
        assert store.share_rows(first.id)[T.INTRO].ready_at == (NOW + timedelta(hours=6)).isoformat()
        assert _status(store, second) == store_mod.SHARE_SENT

    def test_a_postponed_row_is_not_due_until_the_delay_is_over(self, store, net):
        net.submit = [_resp(500, {})]
        _ready_episode(store)
        _send(store)
        net.requests.clear()
        net.submit = [_resp(200, ACCEPTED)]
        _send(store)
        assert net.requests == []
        share.send_ready(
            store=store,
            settings=_settings(),
            cancel_check=None,
            pause_check=None,
            now=NOW + timedelta(hours=6, minutes=1),
        )
        assert len(net.posts("/submit")) == 1

    def test_two_failures_in_a_row_end_the_step(self, store, net):
        net.lookup = [_resp(500, {})]
        first, second = _two_rows(store)
        third = store.upsert_file(
            FileIdentity("/m/Show (2020) {tmdb-60625}/Season 02/Show - S02E05.mkv", 1, 1),
            duration_ms=DURATION,
            season_key="s",
            is_movie=False,
        )
        _decide(store, third, _marker())
        _queue(store, third, ids=MediaIds("episode", tvdb="275274", season=2, episode=5))
        _send(store)
        assert len([r for r in net.requests if r[0] == "GET"]) == 2
        assert _status(store, third) == store_mod.SHARE_WAITING
        assert store.share_rows(third.id)[T.INTRO].ready_at == NOW.isoformat()

    def test_an_answer_between_failures_resets_the_count(self, store, net):
        net.lookup = [_resp(500, {}), _resp(404, {}), _resp(500, {})]
        first, second = _two_rows(store)
        third = store.upsert_file(
            FileIdentity("/m/Show (2020) {tmdb-60625}/Season 02/Show - S02E05.mkv", 1, 1),
            duration_ms=DURATION,
            season_key="s",
            is_movie=False,
        )
        _decide(store, third, _marker())
        _queue(store, third, ids=MediaIds("episode", tvdb="275274", season=2, episode=5))
        _send(store)
        assert len([r for r in net.requests if r[0] == "GET"]) == 3
        assert _status(store, second) == store_mod.SHARE_SENT

    def test_a_cancelled_failure_is_not_postponed(self, store, net):
        net.lookup = [_resp(500, {})]
        first = _ready_episode(store)
        _send(store, cancel_check=lambda: bool(net.requests))
        assert store.share_rows(first.id)[T.INTRO].ready_at == NOW.isoformat()


class TestRecheckRowsDoNotBlock:
    def test_failing_recheck_rows_are_skipped_next_run_and_a_waiting_row_is_sent(self, store, net):
        first, second = _two_rows(store)
        for rec in (first, second):
            store.record_share_result(rec.id, T.INTRO, store_mod.SHARE_ALREADY_THERE)
        old = (NOW - timedelta(days=200)).isoformat()
        with store._tx() as conn:
            conn.execute("UPDATE theintrodb_shares SET checked_at=?", (old,))
        net.lookup = [_resp(500, {})]
        _send(store)
        net.requests.clear()
        net.lookup = [_resp(404, {})]
        third = store.upsert_file(
            FileIdentity("/m/Show (2020) {tmdb-60625}/Season 02/Show - S02E05.mkv", 1, 1),
            duration_ms=DURATION,
            season_key="s",
            is_movie=False,
        )
        _decide(store, third, _marker())
        _queue(store, third, ids=MediaIds("episode", tvdb="275274", season=2, episode=5))
        _send(store)
        assert _status(store, first) == _status(store, second) == store_mod.SHARE_ALREADY_THERE
        assert _status(store, third) == store_mod.SHARE_SENT
        assert len([r for r in net.requests if r[0] == "GET"]) == 1


class TestSendRace:
    def test_times_queued_while_sending_keep_the_row_waiting(self, store, net):
        rec = _ready_episode(store)
        original = net.session.post.side_effect

        def requeue_then_answer(url, **kw):
            if url.endswith("/submit"):
                _queue(store, rec, _marker(start=2000, end=70_000))
            return original(url, **kw)

        net.session.post.side_effect = requeue_then_answer
        _send(store)
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.status, row.start_ms, row.end_ms) == (store_mod.SHARE_WAITING, 2000, 70_000)


class TestSharingGate:
    def test_a_disabled_source_has_no_key(self):
        source = {"id": "theintrodb", "enabled": False, "api_key": KEY, "share": True}
        assert share.sharing_key(ms.load_global({"sources": [source]})) is None

    def test_unknown_decided_by_names_do_not_crash(self):
        assert share.own_evidence(_marker(by=("chapters", "from_the_future"))) is True
        assert share.verdict([_marker(by=("from_the_future",))], [], DURATION, "sure") == (
            "from_source",
            "another source",
        )


class TestSendSoonPause:
    def test_a_paused_app_sends_nothing(self, store, net):
        rec = _ready_episode(store)
        marker = _marker(by=("user",), locked=True)
        store.save_user_markers(rec.id, [marker], settings_fingerprint="f")
        manager = MagicMock(processing_paused=True)
        with (
            patch.object(share, "get_marker_store", return_value=store),
            patch.object(share, "get_settings_manager", return_value=manager),
            patch.object(share, "utcnow", return_value=NOW),
        ):
            share._send_soon(EP_PATH, rec.id, MagicMock(), _settings())
        assert net.requests == []


class TestSendSoon:
    def test_off_starts_no_thread(self):
        with (
            patch.object(share.threading, "Thread") as thread,
            patch(
                "media_preview_generator.markers.settings.get_global_settings", return_value=_settings(share_on=False)
            ),
        ):
            share.send_soon(EP_PATH, 1, MagicMock())
        thread.assert_not_called()

    def test_on_starts_a_daemon_thread(self):
        with (
            patch.object(share.threading, "Thread") as thread,
            patch("media_preview_generator.markers.settings.get_global_settings", return_value=_settings()),
        ):
            share.send_soon(EP_PATH, 1, "registry")
        assert thread.call_args.kwargs["daemon"] is True
        assert thread.call_args.kwargs["args"][:3] == (EP_PATH, 1, "registry")
        thread.return_value.start.assert_called_once()

    def _locked(self, store):
        rec = _file(store)
        marker = _marker(by=("user",), locked=True)
        store.save_user_markers(rec.id, [marker], settings_fingerprint="f")
        return rec

    def test_uses_the_stored_identity(self, store, net, log):
        rec = self._locked(store)
        _queue(store, rec, _marker(by=("user",), locked=True), ready_at=NOW + timedelta(days=1))
        registry = MagicMock()
        with (
            patch.object(share, "get_marker_store", return_value=store),
            patch.object(share, "utcnow", return_value=NOW),
        ):
            share._send_soon(EP_PATH, rec.id, registry, _settings())
        registry.get.assert_not_called()
        assert _status(store, rec) == store_mod.SHARE_SENT

    def test_fetches_ids_from_a_publish_state_item(self, store, net, log):
        rec = self._locked(store)
        server = MagicMock()
        server.get_external_ids.return_value = {
            "kind": "episode",
            "tmdb": "60625",
            "season": 2,
            "episode": 3,
            "tvdb": "275274",
            "episode_tvdb": EP_TVDB,
        }
        registry = MagicMock()
        registry.get.return_value = server
        states = [store_mod.PublishStateRow("srv1", "item9", (), "written", "", "t")]
        with (
            patch.object(share, "get_marker_store", return_value=store),
            patch.object(store, "publish_states", return_value=states),
            patch.object(share, "utcnow", return_value=NOW),
        ):
            share._send_soon(EP_PATH, rec.id, registry, _settings())
        server.get_external_ids.assert_called_once_with("item9")
        assert _status(store, rec) == store_mod.SHARE_SENT

    def test_the_server_is_asked_first_and_a_sent_rows_old_ids_are_not_reused(self, store, net, log):
        rec = _file(store)
        store.save_user_markers(
            rec.id,
            [_marker(by=("user",), locked=True), _marker(T.CREDITS, 2_000_000, 2_395_000, ("user",), True)],
            settings_fingerprint="f",
        )
        _queue(store, rec, _marker(by=("user",), locked=True), ids=MediaIds("episode", tvdb="111", season=1, episode=1))
        store.record_share_result(rec.id, T.INTRO, store_mod.SHARE_SENT)
        server = MagicMock()
        server.get_external_ids.return_value = {
            "kind": "episode",
            "tvdb": "275274",
            "season": 2,
            "episode": 3,
            "episode_tvdb": EP_TVDB,
        }
        registry = MagicMock()
        registry.get.return_value = server
        states = [store_mod.PublishStateRow("srv1", "item9", (), "written", "", "t")]
        with (
            patch.object(share, "get_marker_store", return_value=store),
            patch.object(store, "publish_states", return_value=states),
            patch.object(share, "utcnow", return_value=NOW),
        ):
            share._send_soon(EP_PATH, rec.id, registry, _settings())
        credits_row = store.share_rows(rec.id)[T.CREDITS]
        assert (credits_row.tvdb, credits_row.season, credits_row.episode) == ("275274", 2, 3)

    def test_a_lock_without_changed_times_rechecks_the_identity_with_the_server(self, store, net, log):
        rec = self._locked(store)
        _queue(
            store,
            rec,
            _marker(by=("user",), locked=True),
            ids=MediaIds("episode", tvdb="111", season=1, episode=1),
            ready_at=NOW + timedelta(days=1),
        )
        server = MagicMock()
        server.get_external_ids.return_value = {
            "kind": "episode",
            "tvdb": "275274",
            "season": 2,
            "episode": 3,
            "episode_tvdb": EP_TVDB,
        }
        registry = MagicMock()
        registry.get.return_value = server
        states = [store_mod.PublishStateRow("srv1", "item9", (), "written", "", "t")]
        with (
            patch.object(share, "get_marker_store", return_value=store),
            patch.object(store, "publish_states", return_value=states),
            patch.object(share, "utcnow", return_value=NOW),
        ):
            share._send_soon(EP_PATH, rec.id, registry, _settings())
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.tvdb, row.season, row.episode) == ("275274", 2, 3)

    def test_an_error_never_escapes(self):
        with patch.object(share, "get_marker_store", side_effect=RuntimeError("x")):
            share._send_soon(EP_PATH, 1, MagicMock(), _settings())


class TestInspectorSharing:
    def test_none_when_off(self, store):
        rec = _file(store)
        assert share.inspector_sharing(store, rec, {}, [], _settings(share_on=False)) is None

    def test_status_per_code(self, store):
        rec = _file(store)
        markers = {
            T.INTRO: (_marker(),),
            T.RECAP: (_marker(T.RECAP, 0, 10_000, ("theintrodb",)),),
            T.CREDITS: (_marker(T.CREDITS, 2_000_000, 2_395_000, ("season_audio",)),),
        }
        _queue(store, rec, markers[T.INTRO][0], ready_at=NOW + timedelta(hours=3))
        result = share.inspector_sharing(store, rec, markers, [], _settings())
        assert result[T.INTRO.value] == {
            "status": "waiting",
            "at": (NOW + timedelta(hours=3)).isoformat(),
            "detail": "",
            "resets_at": None,
        }
        assert result[T.RECAP.value] == {
            "status": "from_source",
            "at": None,
            "detail": "TheIntroDB",
            "resets_at": None,
        }
        assert result[T.CREDITS.value]["status"] == "not_sure"

    def test_a_stored_answer_wins(self, store, clock):
        rec = _file(store)
        _queue(store, rec)
        store.record_share_result(rec.id, T.INTRO, store_mod.SHARE_REFUSED, "too short")
        result = share.inspector_sharing(store, rec, {T.INTRO: (_marker(),)}, [], _settings())
        assert result[T.INTRO.value]["status"] == "refused"
        assert result[T.INTRO.value]["detail"] == "too short"
        assert result[T.INTRO.value]["at"] == NOW.isoformat()

    def test_no_row_and_nothing_to_say_for_a_shareable_type_yet(self, store):
        rec = _file(store)
        assert share.inspector_sharing(store, rec, {T.INTRO: (_marker(),)}, [], _settings()) == {}

    def test_waiting_shows_the_daily_limit_and_reset(self, store, net):
        limiter = net.limiters.setdefault(
            "theintrodb_submit", SourceLimiter("theintrodb_submit", min_interval_s=0.0, trust_usage_reset=True)
        )
        limiter.record(200, {"x-usagelimit-remaining": "0", "x-usagelimit-reset": "3600"})
        rec = _file(store)
        _queue(store, rec)
        result = share.inspector_sharing(store, rec, {T.INTRO: (_marker(),)}, [], _settings())
        assert result[T.INTRO.value]["detail"] == "daily_limit"
        assert datetime.fromisoformat(result[T.INTRO.value]["resets_at"]) > datetime.now(UTC)

    def test_waiting_with_a_limit_and_no_known_reset(self, store, net):
        limiter = net.limiters.setdefault("theintrodb_submit", SourceLimiter("theintrodb_submit", min_interval_s=0.0))
        limiter.record(200, {"x-usagelimit-remaining": "0"})
        rec = _file(store)
        _queue(store, rec)
        result = share.inspector_sharing(store, rec, {T.INTRO: (_marker(),)}, [], _settings())
        assert (result[T.INTRO.value]["detail"], result[T.INTRO.value]["resets_at"]) == ("daily_limit", None)

    def test_a_sent_row_with_other_current_times_is_changed(self, store):
        rec = _file(store)
        _queue(store, rec)
        store.record_share_result(rec.id, T.INTRO, store_mod.SHARE_SENT, "sub-1")
        same = share.inspector_sharing(store, rec, {T.INTRO: (_marker(),)}, [], _settings())
        assert (same[T.INTRO.value]["status"], same[T.INTRO.value]["detail"]) == ("sent", "")
        other = share.inspector_sharing(store, rec, {T.INTRO: (_marker(start=9000),)}, [], _settings())
        assert (other[T.INTRO.value]["status"], other[T.INTRO.value]["detail"]) == ("sent", "changed")

    def test_overlaps_names_the_other_type(self, store):
        rec = _file(store)
        markers = {
            T.CREDITS: (_marker(T.CREDITS, 2_000_000, 2_395_000),),
            T.PREVIEW: (_marker(T.PREVIEW, 2_300_000, 2_380_000),),
        }
        result = share.inspector_sharing(store, rec, markers, [], _settings())
        assert (result[T.PREVIEW.value]["status"], result[T.PREVIEW.value]["detail"]) == ("overlaps", "credits")
        assert T.CREDITS.value not in result


class TestRound2:
    def test_a_type_with_only_unusable_rows_is_already_there_without_the_none_wording(self, store, net, log):
        body = {"type": "tv", "season": 2, "episode": 3, "intro": [{"start_ms": 9000, "end_ms": 1000}]}
        net.lookup = [_resp(200, body)]
        rec = _ready_episode(store)
        _send(store)
        row = store.share_rows(rec.id)[T.INTRO]
        assert (row.status, row.detail) == (store_mod.SHARE_ALREADY_THERE, "")
        assert ("INFO", "Show S02E03 · intro not sent, TheIntroDB already has one") in log

    def test_a_junk_episode_id_has_no_ref(self):
        junk = server_identity({"kind": "episode", "tvdb": "275274", "season": 2, "episode": 3, "episode_tvdb": "abc"})
        assert share.share_ref(EP_PATH, junk) is None

    def test_an_unreadable_order_has_no_address(self):
        assert share.episode_address(share.ORDER_UNKNOWN) is None
        assert share.share_ref(EP_PATH, _identity(share.ORDER_UNKNOWN)) is None

    def test_a_junk_row_does_not_stop_the_next_row(self, store, net):
        first, second = _two_rows(store)
        with store._tx() as conn:
            conn.execute("UPDATE theintrodb_shares SET episode_tvdb='abc' WHERE file_id=?", (first.id,))
        _send(store)
        assert _status(store, second) == store_mod.SHARE_SENT

    def test_a_pre_check_usage_limit_stops_the_job_as_daily(self, store, net, log):
        net.lookup = [_resp(429, {"code": "usage_limit_exceeded"})]
        rec = _ready_episode(store)
        assert _send(store) == []
        assert net.limiters["theintrodb"].exhausted()
        assert ("WARNING", share.daily_limit_line(None)) in log
        assert _status(store, rec) == store_mod.SHARE_WAITING

    def test_a_used_up_lookup_budget_holds_the_next_job_too(self, store, net, log):
        net.lookup = [_resp(429, {"code": "usage_limit_exceeded"})]
        _ready_episode(store)
        _send(store)
        sent_before = len(net.requests)
        assert _send(store) == []
        assert len(net.requests) == sent_before
        assert share._sharing_limit()[0] is True

    def test_another_pre_check_429_pauses_without_a_transient_count(self, store, net):
        net.lookup = [_resp(429, {"code": "rate_limited"})]
        rec = _ready_episode(store)
        _send(store)
        assert not net.limiters["theintrodb"].exhausted()
        assert _status(store, rec) == store_mod.SHARE_WAITING

    def test_a_rejected_pre_check_names_the_reason(self, store, net, log):
        net.lookup = [_resp(422, {"error": "bad season"})]
        _ready_episode(store)
        _send(store)
        assert any("can't take this title" in text and "bad season" in text for _, text in log)

    def test_a_film_uses_the_servers_ids_when_the_path_has_one_the_server_lacks(self):
        ref = share.share_ref(
            "/m/Toy Story (1995) {imdb-tt0114709}/Toy Story.mkv", ServerIdentity(MediaIds("movie", tmdb="862"))
        )
        assert (ref.ids.tmdb, ref.ids.imdb) == ("862", None)

    def test_a_send_soon_without_a_server_answer_does_not_ask_the_free_ref_to_drop_rows(self, store, net):
        rec = _ready_episode(store)
        with (
            patch.object(share, "get_marker_store", return_value=store),
            patch.object(share, "utcnow", return_value=NOW),
            patch.object(share, "queue_file") as queue,
            patch.object(share, "send_ready"),
            patch.object(share, "sharing_key", return_value=(KEY, "sure")),
        ):
            share._send_soon(EP_PATH, rec.id, MagicMock(), _settings())
        assert queue.call_args.kwargs["ref_is_free"] is False

    def test_a_row_is_kept_when_the_order_could_not_be_read(self, store):
        rec = _file(store)
        _queue(store, rec)
        share.queue_file(
            store,
            rec,
            {T.INTRO: (_marker(),)},
            mode="sure",
            ref=lambda: None,
            ref_is_free=False,
            log_title="t",
            now=NOW,
        )
        assert T.INTRO in store.share_rows(rec.id)

    def test_the_identity_definite_check(self):
        assert share.identity_is_definite(_identity())
        assert not share.identity_is_definite(_identity(share.ORDER_UNKNOWN))
        assert not share.identity_is_definite(None)
