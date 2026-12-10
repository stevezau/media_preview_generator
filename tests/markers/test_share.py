from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests
from loguru import logger

from media_preview_generator.markers import settings as ms
from media_preview_generator.markers import share
from media_preview_generator.markers import store as store_mod
from media_preview_generator.markers.decide import DecisionStatus, TypeDecision
from media_preview_generator.markers.models import Candidate, FileIdentity, Marker, MarkerType, MediaIds, Source
from media_preview_generator.markers.sources.ratelimit import Acquire, SourceLimiter
from media_preview_generator.markers.store import MarkerStore

T = MarkerType
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
DURATION = 2_400_000
KEY = "tidb-SECRET-9f8e7d6c"
EP_IDS = MediaIds("episode", tmdb="60625", imdb="tt2861424", tvdb="275274", season=2, episode=3)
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
        too_long = _marker(T.CREDITS, 0, DURATION - 500)
        assert share.verdict([too_long], [], DURATION, "sure") == ("out_of_range", "credits")

    def test_an_intro_ending_at_the_end_is_not_to_end(self):
        marker = _marker(T.INTRO, DURATION - 100_000, DURATION)
        assert share.verdict([marker], [], DURATION, "sure") is None


class TestShareRef:
    def test_an_episode_needs_season_and_episode_in_its_path(self):
        server = MediaIds("episode", tmdb="60625", season=2, episode=3)
        assert share.share_ref("/m/Show/Season 02/Pilot.mkv", server, "Pilot") is None

    def test_an_episode_takes_the_path_season_and_episode_over_the_servers(self):
        server = MediaIds("episode", tmdb="60625", season=9, episode=9)
        ref = share.share_ref(EP_PATH, server, "Pilot")
        assert (ref.ids.season, ref.ids.episode, ref.ids.tmdb, ref.episode_title) == (2, 3, "60625", "Pilot")

    def test_an_episode_without_a_usable_id_has_no_ref(self):
        assert (
            share.share_ref("/m/Show/Season 02/Show - S02E03.mkv", MediaIds("episode", season=2, episode=3), "x")
            is None
        )

    def test_a_movie_needs_the_movie_kind_and_a_tmdb_or_imdb_id(self):
        assert share.share_ref("/m/Toy Story.mkv", MOVIE_IDS, None).ids == MOVIE_IDS
        assert share.share_ref("/m/Toy Story.mkv", MediaIds("unknown", tmdb="862"), None) is None
        assert share.share_ref("/m/Toy Story.mkv", MediaIds("movie", tvdb="5"), None) is None
        assert share.share_ref("/m/Toy Story.mkv", MediaIds("movie", imdb="tt0114709"), None) is not None

    def test_a_movie_never_carries_an_episode_title(self):
        assert share.share_ref("/m/Toy Story.mkv", MOVIE_IDS, "ignored").episode_title is None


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


def _queue(store, rec, marker=None, *, ids=EP_IDS, title="Pilot", ready_at=None, **kw):
    marker = marker or _marker()
    end = kw.pop("end_ms", marker.end_ms)
    store.queue_share(
        rec.id,
        marker.type,
        ids=ids,
        episode_title=title,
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
            store, rec, markers, mode="sure", ref=lambda: share.ShareRef(EP_IDS, "Pilot"), log_title="t", now=NOW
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
            store, rec, markers, mode="sure", ref=lambda: share.ShareRef(EP_IDS, "Pilot"), log_title="t", now=NOW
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
            ref=lambda: share.ShareRef(EP_IDS, "Pilot"),
            log_title="t",
            now=NOW,
        )
        ref = MagicMock(return_value=share.ShareRef(EP_IDS, "Pilot"))
        share.queue_file(store, rec, {T.INTRO: (_marker(start=2000),)}, mode="sure", ref=ref, log_title="t", now=NOW)
        ref.assert_called_once()
        assert store.share_rows(rec.id)[T.INTRO].start_ms == 2000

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
            ref=lambda: share.ShareRef(EP_IDS, "Pilot"),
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
            ref=lambda: share.ShareRef(EP_IDS, "Pilot"),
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


class Net:
    """A mocked TheIntroDB: records every request and answers from queues."""

    def __init__(self):
        self.lookup = [_resp(404, {})]
        self.map = [_resp(200, {"episode_title": "Pilot"})]
        self.submit = [_resp(200, {"ok": True})]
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
        share.reset_for_tests()
        yield n
        share.reset_for_tests()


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
        _queue(store, rec, marker, ids=MOVIE_IDS, title=None, end_ms=None)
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

    def test_an_episode_maps_then_submits_the_same_body(self, store, net, log):
        rec = _ready_episode(store)
        _send(store)
        mapped, submitted = net.posts("/map")[0][2]["json"], net.posts("/submit")[0][2]["json"]
        assert (
            mapped
            == submitted
            == {
                "type": "tv",
                "segment": "intro",
                "tmdb_id": 60625,
                "season": 2,
                "episode": 3,
                "start_ms": 1000,
                "end_ms": 60_000,
                "video_duration_ms": DURATION,
            }
        )
        assert _status(store, rec) == store_mod.SHARE_SENT
        assert (
            "INFO",
            "Show S02E03 · sent intro 0:01 → 1:00 to TheIntroDB",
        ) in log
        assert ("INFO", "Shared with TheIntroDB: 1 sent, 0 already there, 0 skipped") in log

    def test_no_path_or_server_name_in_any_request(self, store, net):
        _ready_episode(store)
        _send(store)
        text = repr(net.requests)
        assert "/m/" not in text and "Season 02" not in text and "Show -" not in text

    @pytest.mark.parametrize(
        ("mapped", "stored"),
        [({"episode_title": "Other"}, "Pilot"), ({}, "Pilot"), ({"episode_title": "Pilot"}, None)],
    )
    def test_title_mismatch_is_not_sent(self, store, net, log, mapped, stored):
        net.map = [_resp(200, mapped)]
        rec = _ready_episode(store, title=stored)
        _send(store)
        assert net.posts("/submit") == []
        assert _status(store, rec) == store_mod.SHARE_EPISODE_MISMATCH
        assert ("WARNING", "Show S02E03 · not sent, TheIntroDB's episode title doesn't match your server's") in log

    def test_titles_are_compared_without_case_punctuation_or_spaces(self, store, net):
        net.map = [_resp(200, {"episode_title": "The  Pilot, Part 1!"})]
        rec = _ready_episode(store, title="the pilot part 1")
        _send(store)
        assert _status(store, rec) == store_mod.SHARE_SENT

    def test_a_type_theintrodb_has_skips_map_and_submit(self, store, net, log):
        body = {"type": "tv", "season": 2, "episode": 3, "intro": [{"start_ms": 0, "end_ms": 50_000}]}
        net.lookup = [_resp(200, body)]
        rec = _ready_episode(store)
        _send(store)
        assert net.posts("/map") == [] and net.posts("/submit") == []
        assert net.requests[0][2]["params"]["details"] == "true"
        assert _status(store, rec) == store_mod.SHARE_ALREADY_THERE
        assert ("INFO", "Show S02E03 · intro not sent, TheIntroDB already has one") in log

    def test_409_is_already_there(self, store, net):
        net.submit = [_resp(409, {"message": "duplicate"})]
        rec = _ready_episode(store)
        _send(store)
        assert _status(store, rec) == store_mod.SHARE_ALREADY_THERE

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

    @pytest.mark.parametrize("where", ["lookup", "map", "submit"])
    @pytest.mark.parametrize("status", [401, 403])
    def test_a_refused_key_stops_the_job_and_leaves_the_rest_waiting(self, store, net, where, status):
        setattr(net, where, [_resp(status, {})])
        first = _ready_episode(store)
        other = store.upsert_file(
            FileIdentity("/m/Show (2020) {tmdb-60625}/Season 02/Show - S02E04.mkv", 1, 1),
            duration_ms=DURATION,
            season_key="s",
            is_movie=False,
        )
        _decide(store, other, _marker())
        _queue(store, other, ids=MediaIds("episode", tmdb="60625", season=2, episode=4))
        warnings = _send(store)
        assert warnings == [share.KEY_REFUSED_WARNING]
        assert _status(store, first) == store_mod.SHARE_WAITING
        assert _status(store, other) == store_mod.SHARE_WAITING

    def test_a_usage_limit_stops_for_the_day_then_resumes(self, store, net, log):
        net.submit = [_resp(429, {"code": "usage_limit_exceeded"})]
        rec = _ready_episode(store)
        assert _send(store) == []
        assert share.stopped_today()
        assert ("WARNING", share.DAILY_LIMIT_WARNING) in log
        assert _status(store, rec) == store_mod.SHARE_WAITING
        net.requests.clear()
        net.limiters.clear()
        _send(store)
        assert net.requests == []
        net.submit = [_resp(200, {})]
        with patch.object(share, "utcnow", return_value=NOW + timedelta(days=1)):
            assert not share.stopped_today()
            share.send_ready(
                store=store, settings=_settings(), cancel_check=None, pause_check=None, now=NOW + timedelta(days=1)
            )
        assert _status(store, rec) == store_mod.SHARE_SENT

    def test_another_429_ends_the_step_without_stopping_the_day(self, store, net):
        net.submit = [_resp(429, {"code": "rate_limited"})]
        rec = _ready_episode(store)
        _send(store)
        assert not share.stopped_today()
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
            _queue(store, rec, ids=MediaIds("episode", tmdb="60625", season=2, episode=n + 1))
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
        net.submit = [_resp(400, {"message": "no"}), requests.ConnectionError("down")]
        _ready_episode(store)
        sink: list[str] = []
        handler = logger.add(lambda m: sink.append(str(m)), level="DEBUG")
        try:
            _send(store)
            _send(store)
        finally:
            logger.remove(handler)
        assert KEY not in "".join(sink)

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
    _queue(store, other, ids=MediaIds("episode", tmdb="60625", season=2, episode=4))
    return other


def _two_rows(store):
    return _ready_episode(store), _second_episode(store)


def _budget_limiter(name="theintrodb"):
    limiter = MagicMock()
    limiter.acquire.return_value = Acquire.BUDGET_EXHAUSTED
    return limiter


DIFFERENT_ITEM = {"type": "tv", "season": 9, "episode": 9}
HAS_ONE = {"type": "tv", "season": 2, "episode": 3, "intro": [{"start_ms": 0, "end_ms": 50_000}]}


class TestSendLoopAnswers:
    @pytest.mark.parametrize(
        ("where", "response", "expected"),
        [
            ("submit", _resp(400, {"message": "bad"}), store_mod.SHARE_REFUSED),
            ("submit", _resp(409, {}), store_mod.SHARE_ALREADY_THERE),
            ("map", _resp(400, {"message": "bad"}), store_mod.SHARE_REFUSED),
            ("map", _resp(409, {}), store_mod.SHARE_ALREADY_THERE),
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
        assert not share.stopped_today()

    def test_a_map_title_mismatch_keeps_the_episode_wording(self, store, net, log):
        net.map = [_resp(200, {"episode_title": "Other"})]
        rec = _ready_episode(store)
        _send(store)
        assert ("WARNING", f"Show S02E03 · not sent, {share.MISMATCH_TEXT}") in log
        assert store.share_rows(rec.id)[T.INTRO].detail == ""


class TestSendLoopStops:
    def test_a_lookup_budget_refusal_ends_this_job_only(self, store, net, log):
        net.limiters["theintrodb"] = _budget_limiter()
        first, second = _two_rows(store)
        assert _send(store) == []
        assert not share.stopped_today()
        assert share.DAILY_LIMIT_WARNING not in [text for _, text in log]
        assert ("INFO", share.BUDGET_WAIT_NOTE) in log
        assert _status(store, first) == _status(store, second) == store_mod.SHARE_WAITING
        assert net.requests == []

    @pytest.mark.parametrize("limiter_name", ["theintrodb_map", "theintrodb_submit"])
    def test_a_post_budget_refusal_stops_for_the_day(self, store, net, log, limiter_name):
        net.limiters[limiter_name] = _budget_limiter()
        first, second = _two_rows(store)
        assert _send(store) == []
        assert share.stopped_today()
        assert ("WARNING", share.DAILY_LIMIT_WARNING) in log
        assert _status(store, first) == _status(store, second) == store_mod.SHARE_WAITING

    @pytest.mark.parametrize("where", ["map", "submit"])
    def test_a_usage_limit_stops_for_the_day(self, store, net, where):
        setattr(net, where, [_resp(429, {"code": "usage_limit_exceeded"})])
        first, second = _two_rows(store)
        _send(store)
        assert share.stopped_today()
        assert _status(store, first) == _status(store, second) == store_mod.SHARE_WAITING
        assert len(net.posts("/map")) == 1

    def test_another_rate_limit_ends_the_step_with_an_info_line(self, store, net, log):
        net.map = [_resp(429, {})]
        first, second = _two_rows(store)
        _send(store)
        assert not share.stopped_today()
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
        net.submit = [_resp(500, {}), _resp(200, {})]
        first, second = _two_rows(store)
        _send(store)
        assert store.share_rows(first.id)[T.INTRO].ready_at == (NOW + timedelta(hours=6)).isoformat()
        assert _status(store, second) == store_mod.SHARE_SENT

    def test_a_postponed_row_is_not_due_until_the_delay_is_over(self, store, net):
        net.submit = [_resp(500, {})]
        _ready_episode(store)
        _send(store)
        net.requests.clear()
        net.submit = [_resp(200, {})]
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
        _queue(store, third, ids=MediaIds("episode", tmdb="60625", season=2, episode=5))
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
        _queue(store, third, ids=MediaIds("episode", tmdb="60625", season=2, episode=5))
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
        _queue(store, third, ids=MediaIds("episode", tmdb="60625", season=2, episode=5))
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
            "episode_title": "Pilot",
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
        }
        assert result[T.RECAP.value] == {"status": "from_source", "at": None, "detail": "TheIntroDB"}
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
