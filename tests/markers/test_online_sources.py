from unittest.mock import MagicMock, create_autospec

import pytest
import requests

from media_preview_generator.markers.models import Candidate, MarkerType, MediaIds, Source
from media_preview_generator.markers.sources import online
from media_preview_generator.markers.sources import theintrodb as theintrodb_mod
from media_preview_generator.markers.sources.introdb import IntroDbClient
from media_preview_generator.markers.sources.ratelimit import Acquire, SourceLimiter
from media_preview_generator.markers.sources.skipdb import SkipDbClient
from media_preview_generator.markers.sources.theintrodb import (
    API_ROOT,
    BASE_URL,
    TheIntroDbClient,
    id_param,
    is_forbidden,
    series_key,
)

T = MarkerType
RM_S01E01 = MediaIds("episode", tmdb="60625", imdb="tt2861424", tvdb="275274", season=1, episode=1)
TOY_STORY = MediaIds("movie", tmdb="862", imdb="tt0114709")
SECRET = "tidb-SECRET-9f8e7d6c"
# Echo fields every real 200 carries.
TIDB_EP = {"tvdb_id": 275274, "type": "tv", "season": 1, "episode": 1}
IDB_EP = {"imdb_id": "tt2861424", "season": 1, "episode": 1, "intro": None, "recap": None, "outro": None}


def _resp(status=200, body=None, headers=None):
    r = MagicMock(status_code=status, headers=headers or {})
    r.json.return_value = body
    return r


def _limiter(result=Acquire.ALLOWED):
    lim = create_autospec(SourceLimiter, instance=True)
    lim.acquire.return_value = result
    return lim


def _session(*responses, error=None):
    session = MagicMock()
    if error is not None:
        session.get.side_effect = error
    else:
        session.get.side_effect = list(responses)
    return session


class TestTheIntroDb:
    def test_episode_request_params_and_parsing(self):
        session = MagicMock()
        session.get.return_value = _resp(
            200,
            {
                "tvdb_id": 275274,
                "type": "tv",
                "season": 1,
                "episode": 1,
                "intro": [{"start_ms": 127894, "end_ms": 156824}],
                "recap": [],
                "preview": [],
                "credits": [{"start_ms": 1298000, "end_ms": None}],
            },
            {"x-usagelimit-remaining": "417"},
        )
        lim = _limiter()
        result = TheIntroDbClient("", limiter=lim, session=session).lookup(RM_S01E01, duration_ms=1_321_472, priority=2)
        args, kwargs = session.get.call_args
        assert args[0] == "https://api.theintrodb.org/v4/media"
        assert kwargs["params"] == {"tvdb_id": "275274", "season": 1, "episode": 1, "duration_ms": 1_321_472}
        assert "Authorization" not in kwargs["headers"] and kwargs["timeout"] == 15
        lim.acquire.assert_called_once()
        assert lim.acquire.call_args.kwargs["priority"] == 2
        lim.record.assert_called_once_with(200, {"x-usagelimit-remaining": "417"})
        assert result.status == "ok"
        assert result.candidates == (
            Candidate(T.INTRO, 127_894, 156_824, Source.THEINTRODB),
            Candidate(T.CREDITS, 1_298_000, None, Source.THEINTRODB),
        )

    def test_key_sent_as_bearer_and_null_start_is_zero(self):
        session = MagicMock()
        session.get.return_value = _resp(
            200, {**TIDB_EP, "intro": [{"start_ms": None, "end_ms": 30000}], "credits": []}
        )
        result = TheIntroDbClient("k-123", limiter=_limiter(), session=session).lookup(
            RM_S01E01, duration_ms=1_318_496, priority=3
        )
        assert session.get.call_args.kwargs["headers"]["Authorization"] == "Bearer k-123"
        assert result.candidates == (Candidate(T.INTRO, 0, 30_000, Source.THEINTRODB),)

    def test_blank_key_is_not_sent(self):
        session = _session(_resp(200, {}))
        result = TheIntroDbClient("   ", limiter=_limiter(), session=session).lookup(
            RM_S01E01, duration_ms=1, priority=2
        )
        assert "Authorization" not in session.get.call_args.kwargs["headers"]
        assert result == online.LookupResult("unavailable", detail="TheIntroDB returned an unexpected response")

    @pytest.mark.parametrize(
        "key",
        [
            SECRET + "\u200b",  # zero-width space pasted from a web page
            "\u201c" + SECRET + "\u201d",  # curly quotes
            "tidb-S\u00e9CRET",  # Latin-1 but not ASCII
            "tidb SECRET",
            "tidb\tSECRET",
            "tidb-SECRET\n9f",
        ],
    )
    def test_key_with_invalid_characters_is_refused_before_any_request(self, key):
        session = MagicMock()
        lim = _limiter()
        result = TheIntroDbClient(key, limiter=lim, session=session).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2
        )
        assert result == online.LookupResult("unavailable", detail="TheIntroDB API key contains invalid characters")
        session.get.assert_not_called()
        lim.acquire.assert_not_called()

    def test_surrounding_whitespace_is_stripped_from_a_valid_key(self):
        session = _session(_resp(404, {"error": "media not found"}))
        TheIntroDbClient("  k-123\n", limiter=_limiter(), session=session).lookup(RM_S01E01, duration_ms=1, priority=2)
        assert session.get.call_args.kwargs["headers"]["Authorization"] == "Bearer k-123"

    @pytest.mark.parametrize(
        ("ids", "param"),
        [
            (MediaIds("episode", tvdb="275274", season=1, episode=1), {"tvdb_id": "275274"}),
            (MediaIds("episode", imdb="tt2861424", season=1, episode=1), {"imdb_id": "tt2861424"}),
            (MediaIds("episode", imdb="tt2861424", tvdb="275274", season=1, episode=1), {"tvdb_id": "275274"}),
            (MediaIds("episode", tmdb="60625", imdb="tt2861424", season=1, episode=1), {"tmdb_id": "60625"}),
            (TOY_STORY, {"tmdb_id": "862"}),
            (MediaIds("movie", imdb="tt0114709"), {"imdb_id": "tt0114709"}),
        ],
    )
    def test_id_preference(self, ids, param):
        session = MagicMock()
        session.get.return_value = _resp(404, {"error": "not found"})
        result = TheIntroDbClient(limiter=_limiter(), session=session).lookup(ids, duration_ms=1000, priority=2)
        params = session.get.call_args.kwargs["params"]
        assert {k: v for k, v in params.items() if k.endswith("_id")} == param
        assert ("season" in params) is ids.is_episode
        assert ("episode" in params) is ids.is_episode
        assert params["duration_ms"] == 1000
        assert result.status == "no_data"

    @pytest.mark.parametrize(
        "ids",
        [
            MediaIds("episode", season=1, episode=1),
            MediaIds("episode", tmdb="1"),
            MediaIds("episode", tmdb="1", season=1),
            MediaIds("episode", tmdb="1", episode=1),
            MediaIds("episode", tmdb="1", season=0, episode=1),
            MediaIds("episode", tmdb="1", season=1, episode=0),
            MediaIds("episode", imdb="tt12", season=1, episode=1),
            MediaIds("movie", tvdb="275274"),
            MediaIds("unknown", tmdb="862", imdb="tt0114709"),
            MediaIds(),
        ],
    )
    def test_not_applicable_without_ids_makes_no_request(self, ids):
        session = MagicMock()
        lim = _limiter()
        assert (
            TheIntroDbClient(limiter=lim, session=session).lookup(ids, duration_ms=1, priority=2).status
            == "not_applicable"
        )
        session.get.assert_not_called()
        lim.acquire.assert_not_called()

    @pytest.mark.parametrize("duration_ms", [None, 0, -5])
    def test_not_applicable_without_file_duration(self, duration_ms):
        session = MagicMock()
        lim = _limiter()
        result = TheIntroDbClient(limiter=lim, session=session).lookup(RM_S01E01, duration_ms=duration_ms, priority=2)
        assert result.status == "not_applicable" and "duration" in result.detail
        session.get.assert_not_called()
        lim.acquire.assert_not_called()

    @pytest.mark.parametrize(
        ("status", "detail"), [(401, "API key"), (403, "API key"), (500, "HTTP 500"), (429, "HTTP 429")]
    )
    def test_error_statuses_are_unavailable(self, status, detail):
        session = MagicMock()
        session.get.return_value = _resp(status, {})
        result = TheIntroDbClient(SECRET, limiter=_limiter(), session=session).lookup(
            RM_S01E01, duration_ms=1, priority=2
        )
        assert result.status == "unavailable" and detail in result.detail
        assert SECRET not in result.detail  # never echo the key

    @pytest.mark.parametrize("status", [401, 403])
    def test_auth_refusal_without_a_key_says_a_key_is_needed(self, status):
        session = _session(_resp(status, {}))
        result = TheIntroDbClient(limiter=_limiter(), session=session).lookup(RM_S01E01, duration_ms=1, priority=2)
        assert result.status == "unavailable"
        assert "requires an API key" in result.detail and str(status) in result.detail

    @pytest.mark.parametrize(
        ("key", "responses", "warning"),
        [
            (SECRET + "\u200b", [], "TheIntroDB API key contains invalid characters"),
            (SECRET, [_resp(401, {}), _resp(403, {})], "TheIntroDB rejected the API key (HTTP 401)"),
            ("", [_resp(401, {}), _resp(401, {})], "TheIntroDB requires an API key (HTTP 401)"),
        ],
        ids=["invalid-characters", "rejected", "key-now-required"],
    )
    def test_a_key_problem_is_a_warning_once_per_client_not_only_debug(self, key, responses, warning, loguru_caplog):
        # Settings accept keys the client refuses (a pasted zero-width space) and a revoked key answers 401 on every
        # file: at DEBUG only, TheIntroDB would silently stop contributing to every job.
        client = TheIntroDbClient(key, limiter=_limiter(), session=_session(*responses))
        for _ in range(2):
            assert client.lookup(RM_S01E01, duration_ms=1_321_000, priority=2).status == "unavailable"
        warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1 and warnings[0].startswith(warning)
        assert SECRET not in loguru_caplog.text

    @pytest.mark.parametrize("status", [429, 500, 503])
    def test_other_refusals_are_not_key_warnings(self, status, loguru_caplog):
        client = TheIntroDbClient(SECRET, limiter=_limiter(), session=_session(_resp(status, {})))
        client.lookup(RM_S01E01, duration_ms=1_321_000, priority=2)
        assert not [r for r in loguru_caplog.records if r.levelname == "WARNING"]

    def test_the_key_warning_is_logged_once_across_threads(self, loguru_caplog, monkeypatch):
        import threading
        import time

        class SlowFlag:
            """Widens the check-then-set gap so threads interleave there; only the lock keeps the warning single."""

            def __get__(self, obj, owner):
                if obj is None:
                    return self
                value = obj.__dict__.get("_slow_flag", False)
                time.sleep(0.005)  # other threads read the same value before this one acts on it
                return value

            def __set__(self, obj, value):
                obj.__dict__["_slow_flag"] = value

        monkeypatch.setattr(TheIntroDbClient, "_key_warned", SlowFlag(), raising=False)
        session = MagicMock()
        session.get.side_effect = lambda *a, **kw: _resp(401, {})
        client = TheIntroDbClient(SECRET, limiter=_limiter(), session=session)
        threads = [
            threading.Thread(target=client.lookup, args=(RM_S01E01,), kwargs={"duration_ms": 1, "priority": 2})
            for _ in range(16)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert session.get.call_count == 16
        assert len([r for r in loguru_caplog.records if r.levelname == "WARNING"]) == 1

    def test_each_job_s_client_warns_again(self, loguru_caplog):
        # One client per job: a key still refused in the next job is worth its own warning there.
        for _ in range(2):
            client = TheIntroDbClient(SECRET, limiter=_limiter(), session=_session(_resp(401, {}), _resp(401, {})))
            client.lookup(RM_S01E01, duration_ms=1, priority=2)
            client.lookup(RM_S01E01, duration_ms=1, priority=2)
        assert len([r for r in loguru_caplog.records if r.levelname == "WARNING"]) == 2

    def test_network_error_records_failure(self):
        session = MagicMock()
        session.get.side_effect = requests.ConnectionError("dns")
        lim = _limiter()
        result = TheIntroDbClient(limiter=lim, session=session).lookup(RM_S01E01, duration_ms=1, priority=2)
        assert result.status == "unavailable"
        lim.record.assert_called_once_with(None, None)

    @pytest.mark.parametrize("acq", [Acquire.BLOCKED, Acquire.BUDGET_EXHAUSTED, Acquire.CANCELLED])
    def test_limiter_refusal_is_unavailable_without_request(self, acq):
        session = MagicMock()
        result = TheIntroDbClient(limiter=_limiter(acq), session=session).lookup(RM_S01E01, duration_ms=1, priority=3)
        assert result.status == "unavailable" and acq.value in result.detail
        session.get.assert_not_called()

    def test_200_with_no_segments_is_no_data(self):
        session = MagicMock()
        session.get.return_value = _resp(200, {**TIDB_EP, "intro": [], "credits": [], "recap": [], "preview": []})
        assert (
            TheIntroDbClient(limiter=_limiter(), session=session).lookup(RM_S01E01, duration_ms=1, priority=2).status
            == "no_data"
        )

    def test_all_four_segment_types_in_order_with_several_per_type(self):
        body = {
            **TIDB_EP,
            "preview": [{"start_ms": 1_300_000, "end_ms": 1_320_000}],
            "credits": [{"start_ms": 1_250_000, "end_ms": 1_290_000}, {"start_ms": 1_295_000, "end_ms": None}],
            "recap": [{"start_ms": 0, "end_ms": 20_000, "confidence": 0.4}],
            "intro": [{"start_ms": 20_000, "end_ms": 50_000}],
        }
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2
        )
        assert result.candidates == (
            Candidate(T.INTRO, 20_000, 50_000, Source.THEINTRODB),
            Candidate(T.RECAP, 0, 20_000, Source.THEINTRODB, confidence=0.4),
            Candidate(T.CREDITS, 1_250_000, 1_290_000, Source.THEINTRODB),
            Candidate(T.CREDITS, 1_295_000, None, Source.THEINTRODB),
            Candidate(T.PREVIEW, 1_300_000, 1_320_000, Source.THEINTRODB),
        )

    @pytest.mark.parametrize(
        "segment",
        [
            {"start_ms": None, "end_ms": None},  # "whole file" is never a skip
            {},
            {"start_ms": 50_000, "end_ms": 20_000},  # end before start
            {"start_ms": 20_000, "end_ms": 20_000},  # zero length
            {"start_ms": -1, "end_ms": 20_000},
            {"start_ms": 0, "end_ms": -20_000},
            {"start_ms": "12", "end_ms": 20_000},
            {"start_ms": True, "end_ms": 20_000},
            {"start_ms": 0, "end_ms": float("nan")},
            {"start_ms": float("inf"), "end_ms": None},
            # JSON integers have no size limit; one too large for a float must drop the segment, not raise.
            {"start_ms": 10**400, "end_ms": None},
            {"start_ms": 0, "end_ms": 10**400},
            "not-a-dict",
            None,
        ],
    )
    def test_malformed_segments_are_dropped(self, segment):
        body = {**TIDB_EP, "intro": [segment]}
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2
        )
        assert (result.status, result.candidates) == ("no_data", ())

    def test_non_list_segment_collection_is_ignored(self):
        body = {
            **TIDB_EP,
            "intro": {"start_ms": 1, "end_ms": 5000},
            "credits": [{"start_ms": 1_300_000, "end_ms": None}],
        }
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2
        )
        assert result.candidates == (Candidate(T.CREDITS, 1_300_000, None, Source.THEINTRODB),)

    def test_float_milliseconds_are_rounded_to_integers(self):
        body = {**TIDB_EP, "intro": [{"start_ms": 1000.6, "end_ms": 30000.4}]}
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2
        )
        assert result.candidates == (Candidate(T.INTRO, 1001, 30000, Source.THEINTRODB),)
        assert all(isinstance(v, int) for v in (result.candidates[0].start_ms, result.candidates[0].end_ms))

    @pytest.mark.parametrize(
        ("ids", "body"),
        [
            (RM_S01E01, {**TIDB_EP, "type": "movie", "intro": [{"start_ms": 0, "end_ms": 30000}]}),
            (TOY_STORY, {"tvdb_id": 252, "type": "tv", "intro": [{"start_ms": 0, "end_ms": 30000}]}),
            (RM_S01E01, {**TIDB_EP, "season": 2, "intro": [{"start_ms": 0, "end_ms": 30000}]}),
            (RM_S01E01, {**TIDB_EP, "episode": 7, "intro": [{"start_ms": 0, "end_ms": 30000}]}),
            (
                MediaIds("episode", tvdb="275274", season=1, episode=1),
                {**TIDB_EP, "tvdb_id": 121361, "intro": [{"start_ms": 0, "end_ms": 30000}]},
            ),
        ],
    )
    def test_answer_for_a_different_item_is_not_used(self, ids, body):
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            ids, duration_ms=1_321_000, priority=2
        )
        assert result.status == "unavailable" and result.candidates == ()
        assert "different" in result.detail

    def test_matching_echo_fields_are_accepted_for_a_movie(self):
        body = {"tvdb_id": 252, "type": "movie", "season": None, "credits": [{"start_ms": 4_700_000, "end_ms": None}]}
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            TOY_STORY, duration_ms=4_866_050, priority=2
        )
        assert result.candidates == (Candidate(T.CREDITS, 4_700_000, None, Source.THEINTRODB),)

    def test_tvdb_echo_is_not_compared_when_queried_by_another_id(self):
        body = {**TIDB_EP, "tvdb_id": 121361, "intro": [{"start_ms": 0, "end_ms": 30000}]}
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            MediaIds("episode", tmdb="60625", season=1, episode=1), duration_ms=1_321_000, priority=2
        )
        assert result.status == "ok"

    def test_matching_tvdb_echo_is_accepted_when_queried_by_tvdb(self):
        body = {**TIDB_EP, "intro": [{"start_ms": 0, "end_ms": 30000}]}
        ids = MediaIds("episode", tvdb="275274", season=1, episode=1)
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            ids, duration_ms=1_321_000, priority=2
        )
        assert result.status == "ok"

    @pytest.mark.parametrize(
        ("ids", "body"),
        [
            (RM_S01E01, {}),
            (RM_S01E01, {"error": "x"}),
            (TOY_STORY, {}),
            (TOY_STORY, {"error": "x", "credits": [{"start_ms": 4_700_000, "end_ms": None}]}),
            (RM_S01E01, {"tvdb_id": 275274, "season": 1, "episode": 1, "intro": [{"start_ms": 0, "end_ms": 30000}]}),
            (RM_S01E01, {"tvdb_id": 275274, "type": "tv", "episode": 1, "intro": [{"start_ms": 0, "end_ms": 30000}]}),
            (RM_S01E01, {"tvdb_id": 275274, "type": "tv", "season": 1, "intro": [{"start_ms": 0, "end_ms": 30000}]}),
            (RM_S01E01, {**TIDB_EP, "season": None, "intro": [{"start_ms": 0, "end_ms": 30000}]}),
        ],
    )
    def test_200_without_the_echo_fields_is_unexpected_not_no_data(self, ids, body):
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            ids, duration_ms=1_321_000, priority=2
        )
        assert result == online.LookupResult("unavailable", detail="TheIntroDB returned an unexpected response")

    def test_an_episode_asks_by_tvdb_before_tmdb(self):
        session = MagicMock()
        session.get.return_value = _resp(404, {"error": "x"})
        TheIntroDbClient(limiter=_limiter(), session=session).lookup(RM_S01E01, duration_ms=1000, priority=2)
        params = session.get.call_args.kwargs["params"]
        assert (params["tvdb_id"], "tmdb_id" in params, "imdb_id" in params) == ("275274", False, False)

    def test_a_movie_asks_by_tmdb_then_imdb_never_tvdb(self):
        assert id_param(MediaIds("movie", tmdb="862", imdb="tt0114709", tvdb="9")) == ("tmdb_id", "862")
        assert id_param(MediaIds("movie", imdb="tt0114709", tvdb="9")) == ("imdb_id", "tt0114709")
        assert id_param(MediaIds("movie", tvdb="9")) is None

    def test_series_key_prefers_tvdb(self):
        assert series_key(RM_S01E01) == "tvdb:275274"
        assert series_key(MediaIds("episode", tmdb="60625", imdb="tt2861424", season=1, episode=1)) == "tmdb:60625"
        assert series_key(MediaIds("episode", imdb="tt2861424", season=1, episode=1)) == "imdb:tt2861424"
        assert series_key(TOY_STORY) is None

    @pytest.mark.parametrize(("imdb", "sent"), [("tt1234567", True), ("tt12345678", True), ("tt123456789", False)])
    def test_a_nine_digit_imdb_id_is_not_sent(self, imdb, sent):
        assert (id_param(MediaIds("movie", imdb=imdb)) is not None) is sent

    def test_present_types_include_zero_zero_null_null_and_backwards_rows(self):
        body = {
            **TIDB_EP,
            "intro": [{"start_ms": 0, "end_ms": 0}],
            "recap": [{"start_ms": None, "end_ms": None}],
            "credits": [{"start_ms": 900_000, "end_ms": 800_000}],
            "preview": [],
        }
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2
        )
        assert result.status == "no_data"
        assert result.candidates == ()
        assert result.present == frozenset({T.INTRO, T.RECAP, T.CREDITS})

    def test_zero_zero_rows_are_not_candidates_and_still_count_as_present(self):
        body = {**TIDB_EP, "intro": [{"start_ms": 0, "end_ms": 0}, {"start_ms": 1000, "end_ms": 30_000}]}
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2
        )
        assert result.candidates == (Candidate(T.INTRO, 1000, 30_000, Source.THEINTRODB),)
        assert result.present == frozenset({T.INTRO})

    @pytest.mark.parametrize("key", ["credits", "preview"])
    def test_credits_and_preview_starting_at_zero_are_no_segment(self, key):
        body = {**TIDB_EP, key: [{"start_ms": 0, "end_ms": None}]}
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2
        )
        assert result.candidates == ()
        assert result.present == frozenset({MarkerType(key)})

    def test_an_intro_starting_at_zero_is_still_a_segment(self):
        body = {**TIDB_EP, "intro": [{"start_ms": 0, "end_ms": 30_000}]}
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2
        )
        assert result.candidates == (Candidate(T.INTRO, 0, 30_000, Source.THEINTRODB),)

    def test_an_episode_list_answer_is_no_data(self):
        body = {"tvdb_id": 275274, "type": "tv", "episodes": [{"season": 1, "episode": 1, "submission_count": 2}]}
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2
        )
        assert result == online.LookupResult("no_data")

    def test_an_episode_list_answer_for_another_series_is_not_used(self):
        body = {"tvdb_id": 1, "type": "tv", "episodes": []}
        result = TheIntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2
        )
        assert result.status == "unavailable"

    @pytest.mark.parametrize(
        ("ids", "expect_mapping"),
        [
            (RM_S01E01, True),
            (MediaIds("episode", tmdb="60625", season=1, episode=1), False),
            (TOY_STORY, False),
        ],
        ids=["tvdb", "tmdb", "movie"],
    )
    def test_mapping_goes_only_with_a_tvdb_addressed_episode(self, ids, expect_mapping):
        session = MagicMock()
        session.get.return_value = _resp(404, {"error": "x"})
        TheIntroDbClient(limiter=_limiter(), session=session).lookup(ids, duration_ms=1000, priority=2, mapping="dvd")
        params = session.get.call_args.kwargs["params"]
        assert params.get("mapping") == ("dvd" if expect_mapping else None)

    def _own(self, rows):
        calls = []

        def own_sent(**identity):
            calls.append(identity)
            return rows

        return own_sent, calls

    def _run(self, body, rows, ids=RM_S01E01):
        own_sent, calls = self._own(rows)
        session = _session(_resp(200, body))
        client = TheIntroDbClient("k", limiter=_limiter(), session=session, own_sent=own_sent)
        result = client.lookup(ids, duration_ms=1_321_000, priority=2)
        return result, calls, session

    EP_CALL = {"tvdb": "275274", "season": 1, "episode": 1}

    @pytest.mark.parametrize(
        ("key", "mtype", "row", "sent"),
        [
            ("intro", T.INTRO, {"start_ms": 1000, "end_ms": 30_000}, (T.INTRO, 1500, 30_500)),
            ("credits", T.CREDITS, {"start_ms": 900_000, "end_ms": None}, (T.CREDITS, 900_500, None)),
        ],
    )
    def test_a_row_matching_a_sent_span_is_dropped(self, key, mtype, row, sent):
        body = {**TIDB_EP, key: [{**row, "confidence": 0.9}]}
        result, calls, session = self._run(body, [sent])
        assert result.candidates == ()
        assert result.present == frozenset({mtype})
        assert calls == [self.EP_CALL]
        assert "details" not in session.get.call_args.kwargs["params"]

    def test_a_row_with_several_submissions_is_dropped_too(self):
        body = {**TIDB_EP, "intro": [{"start_ms": 1000, "end_ms": 30_000, "submission_count": 7}]}
        result, _, _ = self._run(body, [(T.INTRO, 1000, 30_000)])
        assert result.candidates == ()

    @pytest.mark.parametrize("sent", [(T.INTRO, 2100, 30_000), (T.INTRO, 1000, 31_100), (T.RECAP, 1000, 30_000)])
    def test_a_row_1100_ms_off_or_of_another_type_is_kept(self, sent):
        body = {**TIDB_EP, "intro": [{"start_ms": 1000, "end_ms": 30_000}]}
        result, _, _ = self._run(body, [sent])
        assert len(result.candidates) == 1

    def test_a_null_end_does_not_match_a_real_end(self):
        body = {**TIDB_EP, "credits": [{"start_ms": 900_000, "end_ms": None}]}
        result, _, _ = self._run(body, [(T.CREDITS, 900_000, 1_300_000)])
        assert len(result.candidates) == 1

    def test_another_episodes_sent_span_is_not_dropped(self):
        body = {**TIDB_EP, "intro": [{"start_ms": 1000, "end_ms": 30_000}]}
        result, calls, _ = self._run(body, [])
        assert len(result.candidates) == 1
        assert calls == [self.EP_CALL]

    def test_a_dvd_order_submission_is_dropped_by_the_default_order_numbers_it_was_stored_under(self, tmp_path):
        from media_preview_generator.markers.models import FileIdentity
        from media_preview_generator.markers.store import SHARE_SENT, MarkerStore

        store = MarkerStore(str(tmp_path / "m.db"))
        try:
            rec = store.upsert_file(
                FileIdentity("/m/a.mkv", 1, 1), duration_ms=2_400_000, season_key="s", is_movie=False
            )
            ids = MediaIds("episode", tvdb="275274", season=3, episode=9)
            store.queue_share(
                rec.id,
                T.INTRO,
                ids=ids,
                episode_tvdb="9001",
                mapping="dvd",
                log_title="t",
                start_ms=1000,
                end_ms=30_000,
                duration_ms=2_400_000,
                locked=True,
                ready_at="2026-01-01T00:00:00+00:00",
            )
            sent = store.share_rows(rec.id)[T.INTRO]
            store.record_share_result(rec.id, T.INTRO, SHARE_SENT, row=sent, tidb=("275274", 1, 1))
            body = {**TIDB_EP, "intro": [{"start_ms": 1200, "end_ms": 30_200}]}
            client = TheIntroDbClient(
                "k", limiter=_limiter(), session=_session(_resp(200, body)), own_sent=store.sent_share_spans
            )
            result = client.lookup(RM_S01E01, duration_ms=1_321_000, priority=2)
            assert result.candidates == ()
        finally:
            store.close()

    def test_a_tmdb_addressed_episode_drops_nothing(self):
        body = {**TIDB_EP, "intro": [{"start_ms": 1000, "end_ms": 30_000}]}
        result, calls, _ = self._run(
            body, [(T.INTRO, 1000, 30_000)], ids=MediaIds("episode", tmdb="60625", season=1, episode=1)
        )
        assert len(result.candidates) == 1
        assert calls == []

    @pytest.mark.parametrize(
        ("ids", "call"),
        [
            (TOY_STORY, {"tmdb": "862"}),
            (MediaIds("movie", imdb="tt0114709"), {"imdb": "tt0114709"}),
        ],
    )
    def test_a_movie_looks_up_its_own_spans_by_the_id_it_asked_by(self, ids, call):
        body = {"tvdb_id": 252, "type": "movie", "credits": [{"start_ms": 4_700_000, "end_ms": None}]}
        result, calls, _ = self._run(body, [(T.CREDITS, 4_700_000, None)], ids=ids)
        assert result.candidates == ()
        assert calls == [call]

    def test_without_own_sent_details_is_not_forced(self):
        session = MagicMock()
        session.get.return_value = _resp(200, TIDB_EP)
        TheIntroDbClient("k", limiter=_limiter(), session=session).lookup(RM_S01E01, duration_ms=1000, priority=2)
        assert "details" not in session.get.call_args.kwargs["params"]

    def test_the_parser_version_moved_on(self):
        assert theintrodb_mod.PARSER_VERSION == 2

    @pytest.mark.parametrize(
        ("detail", "expected"),
        [
            ("TheIntroDB rejected the API key (HTTP 403)", True),
            ("TheIntroDB rejected the API key (HTTP 401)", False),
            ("TheIntroDB requires an API key (HTTP 403)", True),
            ("TheIntroDB HTTP 403", False),
        ],
    )
    def test_is_forbidden(self, detail, expected):
        assert is_forbidden(detail) is expected

    def test_secret_key_never_reaches_logs_details_or_params(self, loguru_caplog):
        outcomes = [
            _session(_resp(200, {**TIDB_EP, "intro": [{"start_ms": 0, "end_ms": 30000}]})),
            _session(_resp(200, {"type": "movie"})),
            _session(_resp(401, {"error": f"bad key {SECRET}"})),
            _session(_resp(403, {})),
            _session(_resp(500, {})),
            _session(_resp(404, {})),
            _session(error=requests.ConnectionError(f"boom Authorization: Bearer {SECRET}")),
            _session(error=UnicodeEncodeError("latin-1", f"Bearer {SECRET}", 7, 8, f"bad {SECRET}")),
            _session(error=ValueError(f"header Authorization: Bearer {SECRET}")),
        ]
        bad_json = _resp(200)
        bad_json.json.side_effect = ValueError(SECRET)
        outcomes.append(_session(bad_json))
        for session in outcomes:
            client = TheIntroDbClient(SECRET, limiter=_limiter(), session=session)
            result = client.lookup(RM_S01E01, duration_ms=1_321_000, priority=2)
            assert SECRET not in repr(result)
            assert SECRET not in repr(client)
            assert SECRET not in str(session.get.call_args.kwargs["params"])
            assert session.get.call_args.kwargs["headers"]["Authorization"] == f"Bearer {SECRET}"
        bad_key = SECRET + "\u200b"
        session = MagicMock()
        client = TheIntroDbClient(bad_key, limiter=_limiter(), session=session)
        result = client.lookup(RM_S01E01, duration_ms=1_321_000, priority=2)
        assert result.status == "unavailable"
        assert SECRET not in repr(result) and SECRET not in repr(client)
        assert SECRET not in str(vars(client))  # an unusable key isn't kept where a later change could send it
        session.get.assert_not_called()
        assert loguru_caplog.records, "lookups should log at debug level"
        assert all(SECRET not in r.getMessage() for r in loguru_caplog.records)
        assert SECRET not in loguru_caplog.text


class TestIntroDb:
    def test_request_and_parsing(self):
        session = MagicMock()
        session.get.return_value = _resp(
            200,
            {
                "imdb_id": "tt2861424",
                "season": 1,
                "episode": 1,
                "intro": {"start_ms": 128000, "end_ms": 160000, "confidence": 1},
                "recap": None,
                "outro": {"start_ms": 1295000, "end_ms": 1321000, "confidence": 0.5},
            },
        )
        lim = _limiter()
        result = IntroDbClient(limiter=lim, session=session).lookup(RM_S01E01, duration_ms=1_321_472, priority=2)
        assert session.get.call_args.args[0] == "https://api.introdb.app/segments"
        assert session.get.call_args.kwargs["params"] == {"imdb_id": "tt2861424", "season": 1, "episode": 1}
        assert session.get.call_args.kwargs["timeout"] == 15
        assert "Authorization" not in session.get.call_args.kwargs["headers"]
        assert lim.acquire.call_args.kwargs["priority"] == 2
        assert result.status == "ok"
        assert result.candidates == (
            Candidate(T.INTRO, 128_000, 160_000, Source.INTRODB, confidence=1.0),
            Candidate(T.CREDITS, 1_295_000, 1_321_000, Source.INTRODB, confidence=0.5),
        )

    @pytest.mark.parametrize(
        "ids",
        [
            TOY_STORY,
            MediaIds("episode", tmdb="60625", season=1, episode=1),
            MediaIds("episode", imdb="tt2861424", season=1),
            MediaIds("episode", imdb="tt2861424", episode=1),
            MediaIds("episode", imdb="tt2861424", season=0, episode=1),
            MediaIds("episode", imdb="tt2861424", season=1, episode=0),
            MediaIds("episode", imdb="2861424", season=1, episode=1),
            MediaIds("unknown", imdb="tt2861424", season=1, episode=1),
        ],
    )
    def test_movies_and_missing_imdb_not_applicable(self, ids):
        session = MagicMock()
        lim = _limiter()
        assert (
            IntroDbClient(limiter=lim, session=session).lookup(ids, duration_ms=1, priority=2).status
            == "not_applicable"
        )
        session.get.assert_not_called()
        lim.acquire.assert_not_called()

    def test_recap_maps_to_recap_and_missing_confidence_defaults_to_one(self):
        body = {**IDB_EP, "recap": {"start_ms": 0, "end_ms": 25_000, "confidence": None}}
        result = IntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=None, priority=2
        )
        assert result.candidates == (Candidate(T.RECAP, 0, 25_000, Source.INTRODB, confidence=1.0),)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [(1.7, 1.0), (-0.2, 0.0), (0.0, 0.0), ("high", 1.0), (True, 1.0), (10**400, 1.0), (-(10**400), 1.0)],
        # An int too large for a float is not finite, like an infinity: the default, whatever its sign.
        ids=["above-one", "negative", "zero", "string", "bool", "int-too-large-for-a-float", "int-too-small"],
    )
    def test_confidence_is_clamped_to_zero_one(self, raw, expected):
        body = {**IDB_EP, "intro": {"start_ms": 10_000, "end_ms": 40_000, "confidence": raw}}
        result = IntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=None, priority=2
        )
        assert result.candidates[0].confidence == expected

    @pytest.mark.parametrize(
        "segment",
        [
            {"start_ms": 10_000},  # no end: IntroDB never documents "to the end of the file"
            {"start_ms": 10_000, "end_ms": None},
            {"end_ms": 40_000},
            {"start_ms": 40_000, "end_ms": 10_000},
            {"start_ms": 10_000, "end_ms": 10_000},
            {"start_sec": 10, "end_sec": 40},  # seconds only: not the documented shape
            [10_000, 40_000],
        ],
    )
    def test_incomplete_segments_are_dropped(self, segment):
        result = IntroDbClient(limiter=_limiter(), session=_session(_resp(200, {**IDB_EP, "intro": segment}))).lookup(
            RM_S01E01, duration_ms=None, priority=2
        )
        assert result == online.LookupResult("no_data")

    @pytest.mark.parametrize(
        "echo",
        [{"imdb_id": "tt0000001"}, {"season": 2}, {"episode": 9}],
    )
    def test_answer_for_a_different_episode_is_not_used(self, echo):
        body = {"imdb_id": "tt2861424", "season": 1, "episode": 1, "intro": {"start_ms": 0, "end_ms": 30_000}}
        body.update(echo)
        result = IntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=None, priority=2
        )
        assert result.status == "unavailable" and "different" in result.detail

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"error": "x"},
            {"season": 1, "episode": 1, "intro": {"start_ms": 0, "end_ms": 30_000}, "recap": None, "outro": None},
            {"imdb_id": "tt2861424", "episode": 1, "intro": {"start_ms": 0, "end_ms": 30_000}},
            {"imdb_id": "tt2861424", "season": 1, "intro": {"start_ms": 0, "end_ms": 30_000}},
            {"imdb_id": "tt2861424", "season": 1, "episode": 1},
            {"imdb_id": "tt2861424", "season": 1, "episode": 1, "error": "x"},
        ],
    )
    def test_200_without_the_documented_fields_is_unexpected_not_no_data(self, body):
        result = IntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=None, priority=2
        )
        assert result == online.LookupResult("unavailable", detail="IntroDB returned an unexpected response")

    def test_one_segment_key_is_enough_for_a_valid_answer(self):
        body = {"imdb_id": "tt2861424", "season": 1, "episode": 1, "outro": None}
        result = IntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=None, priority=2
        )
        assert result == online.LookupResult("no_data")

    def test_imdb_echo_is_case_insensitive(self):
        body = {"imdb_id": "TT2861424", "season": 1, "episode": 1, "intro": {"start_ms": 0, "end_ms": 30_000}}
        result = IntroDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=None, priority=2
        )
        assert result.status == "ok"


class TestSkipDb:
    def test_episode_request_params_and_match_filter(self):
        session = MagicMock()
        session.get.return_value = _resp(
            200,
            {
                "segments": {
                    "intro": {"start_ms": 129000, "end_ms": 157800, "match": "exact", "confidence": 0.93},
                    "recap": {"start_ms": 0, "end_ms": 20000, "match": "out-of-range", "confidence": 0.2},
                    "outro": {"start_ms": 1296000, "end_ms": 1320000, "match": "shifted", "confidence": 0.8},
                    "preview": None,
                }
            },
        )
        lim = _limiter()
        result = SkipDbClient(limiter=lim, session=session).lookup(RM_S01E01, duration_ms=1_321_472, priority=2)
        assert session.get.call_args.args[0] == "https://api.skipdb.tv/api/segments"
        assert session.get.call_args.kwargs["params"] == {
            "imdb_id": "tt2861424",
            "season": 1,
            "episode": 1,
            "duration": 1321.472,
            "adjust": "conservative",
        }
        assert session.get.call_args.kwargs["timeout"] == 15
        assert lim.acquire.call_args.kwargs["priority"] == 2
        assert result.candidates == (
            Candidate(T.INTRO, 129_000, 157_800, Source.SKIPDB, confidence=0.93),
            Candidate(T.CREDITS, 1_296_000, 1_320_000, Source.SKIPDB, confidence=0.8),
        )

    def test_movie_has_no_season_params(self):
        session = MagicMock()
        session.get.return_value = _resp(
            200, {"segments": {"intro": None, "recap": None, "outro": None, "preview": None}}
        )
        result = SkipDbClient(limiter=_limiter(), session=session).lookup(TOY_STORY, duration_ms=4_866_050, priority=2)
        assert session.get.call_args.kwargs["params"] == {
            "imdb_id": "tt0114709",
            "duration": 4866.05,
            "adjust": "conservative",
        }
        assert result.status == "no_data"

    @pytest.mark.parametrize("duration_ms", [None, 0, -1])
    def test_requires_duration(self, duration_ms):
        session = MagicMock()
        lim = _limiter()
        assert (
            SkipDbClient(limiter=lim, session=session).lookup(RM_S01E01, duration_ms=duration_ms, priority=2).status
            == "not_applicable"
        )
        session.get.assert_not_called()
        lim.acquire.assert_not_called()

    @pytest.mark.parametrize(
        "ids",
        [
            MediaIds("episode", tmdb="60625", tvdb="275274", season=1, episode=1),
            MediaIds("episode", imdb="tt2861424", season=1),
            MediaIds("episode", imdb="tt2861424", episode=1),
            MediaIds("episode", imdb="tt2861424", season=-1, episode=1),
            MediaIds("episode", imdb="tt28", season=1, episode=1),
            MediaIds("unknown", imdb="tt0114709"),
            MediaIds(),
        ],
    )
    def test_not_applicable_ids(self, ids):
        session = MagicMock()
        lim = _limiter()
        assert (
            SkipDbClient(limiter=lim, session=session).lookup(ids, duration_ms=1_000_000, priority=2).status
            == "not_applicable"
        )
        session.get.assert_not_called()
        lim.acquire.assert_not_called()

    def test_specials_season_zero_is_queried(self):
        session = _session(_resp(404, {}))
        ids = MediaIds("episode", imdb="tt2861424", season=0, episode=0)
        result = SkipDbClient(limiter=_limiter(), session=session).lookup(ids, duration_ms=600_000, priority=2)
        assert session.get.call_args.kwargs["params"]["season"] == 0
        assert session.get.call_args.kwargs["params"]["episode"] == 0
        assert result.status == "no_data"

    @pytest.mark.parametrize(("duration_ms", "seconds"), [(1_000, 1.0), (1_234_567, 1234.567), (1_320_001, 1320.001)])
    def test_duration_is_sent_in_seconds_to_the_millisecond(self, duration_ms, seconds):
        session = _session(_resp(404, {}))
        SkipDbClient(limiter=_limiter(), session=session).lookup(TOY_STORY, duration_ms=duration_ms, priority=2)
        assert session.get.call_args.kwargs["params"]["duration"] == seconds

    @pytest.mark.parametrize(
        "segment",
        [
            {"start_ms": 61000, "end_ms": 91000, "match": "agnostic", "confidence": 0.9},
            {"start_ms": 61000, "end_ms": 91000, "match": "out-of-range", "confidence": 0.9},
            {"start_ms": 61000, "end_ms": 91000, "confidence": 0.9},
            {"start_ms": 61000, "end_ms": 91000, "match": "EXACT", "confidence": 0.9},
            {"start_ms": 0, "end_ms": 0, "match": "exact"},  # confirmed "no segment of this type"
            {"start_ms": 91000, "end_ms": 61000, "match": "exact"},
            {"start_ms": 61000, "end_ms": None, "match": "exact"},
            {"start_ms": None, "end_ms": 91000, "match": "exact"},
            {"start_ms": -5, "end_ms": 91000, "match": "shifted"},
        ],
    )
    def test_unconfirmed_or_malformed_segments_are_dropped(self, segment):
        body = {"segments": {"intro": segment, "recap": None, "outro": None, "preview": None}}
        result = SkipDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_472, priority=2
        )
        assert result == online.LookupResult("no_data")

    def test_recap_and_preview_types(self):
        body = {
            "segments": {
                "intro": None,
                "recap": {"start_ms": 0, "end_ms": 21000, "match": "exact"},
                "outro": None,
                "preview": {"start_ms": 1_300_000, "end_ms": 1_320_000, "match": "shifted", "confidence": 0.7},
            }
        }
        result = SkipDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_472, priority=2
        )
        assert result.candidates == (
            Candidate(T.RECAP, 0, 21_000, Source.SKIPDB, confidence=1.0),
            Candidate(T.PREVIEW, 1_300_000, 1_320_000, Source.SKIPDB, confidence=0.7),
        )

    @pytest.mark.parametrize("body", [{}, {"segments": None}, {"segments": []}, {"error": "x"}])
    def test_unexpected_shape_is_unavailable_not_no_data(self, body):
        result = SkipDbClient(limiter=_limiter(), session=_session(_resp(200, body))).lookup(
            RM_S01E01, duration_ms=1_321_472, priority=2
        )
        assert result.status == "unavailable"


def _lookup(client_cls, lim, session):
    return client_cls(limiter=lim, session=session).lookup(RM_S01E01, duration_ms=1_321_472, priority=2)


ALL_CLIENTS = pytest.mark.parametrize(
    ("client_cls", "label"),
    [(TheIntroDbClient, "TheIntroDB"), (IntroDbClient, "IntroDB"), (SkipDbClient, "SkipDB")],
    ids=["theintrodb", "introdb", "skipdb"],
)


class TestSharedBehaviour:
    @ALL_CLIENTS
    @pytest.mark.parametrize("acq", [Acquire.BLOCKED, Acquire.BUDGET_EXHAUSTED, Acquire.CANCELLED])
    def test_limiter_refusal_sends_nothing(self, client_cls, label, acq):
        session = MagicMock()
        lim = _limiter(acq)
        cancel = MagicMock(return_value=False)
        result = client_cls(limiter=lim, session=session).lookup(
            RM_S01E01, duration_ms=1_321_472, priority=3, cancel_check=cancel
        )
        assert result == online.LookupResult("unavailable", detail=f"{label} {acq.value}")
        assert lim.acquire.call_args.kwargs == {"priority": 3, "cancel_check": cancel}
        session.get.assert_not_called()
        lim.record.assert_not_called()

    @ALL_CLIENTS
    @pytest.mark.parametrize("error", [requests.ConnectionError("x"), requests.Timeout("x"), requests.HTTPError()])
    def test_network_errors_are_recorded_as_failures(self, client_cls, label, error):
        lim = _limiter()
        result = _lookup(client_cls, lim, _session(error=error))
        assert result.status == "unavailable"
        assert result.detail == f"{label} network error: {type(error).__name__}"
        lim.record.assert_called_once_with(None, None)

    @ALL_CLIENTS
    @pytest.mark.parametrize("body", [{"error": "media not found"}, {}])
    def test_json_404_is_no_data(self, client_cls, label, body):
        lim = _limiter()
        headers = {"x-ratelimit-remaining": "5"}
        assert _lookup(client_cls, lim, _session(_resp(404, body, headers))) == online.LookupResult("no_data")
        lim.record.assert_called_once_with(404, headers)

    @ALL_CLIENTS
    @pytest.mark.parametrize(
        ("body", "code"),
        [
            ({"code": "no_submissions"}, "no_submissions"),
            ({"code": "episode_not_found", "error": "x"}, "episode_not_found"),
            ({"code": "media_not_found"}, "media_not_found"),
            ({"error": "x"}, ""),
            ({"code": 5}, ""),
        ],
    )
    def test_json_404_carries_its_code(self, client_cls, label, body, code):
        result = _lookup(client_cls, _limiter(), _session(_resp(404, body)))
        assert result == online.LookupResult("no_data", code=code)

    @ALL_CLIENTS
    @pytest.mark.parametrize("body", [None, [], "<html>Not Found</html>", "invalid-json"])
    def test_404_without_a_json_object_is_unavailable(self, client_cls, label, body):
        lim = _limiter()
        resp = _resp(404, body)
        if body == "invalid-json":
            resp.json.side_effect = requests.JSONDecodeError("bad", "doc", 0)
        assert _lookup(client_cls, lim, _session(resp)) == online.LookupResult(
            "unavailable", detail=f"{label} HTTP 404"
        )
        lim.record.assert_called_once_with(404, {})

    @ALL_CLIENTS
    @pytest.mark.parametrize(
        "error",
        [
            UnicodeEncodeError("latin-1", "Bearer k\u200b", 8, 9, "ordinal not in range(256)"),
            ValueError("bad header"),
            requests.exceptions.InvalidHeader("bad header"),
            requests.exceptions.InvalidURL("bad url"),
        ],
    )
    def test_request_that_cannot_be_built_refunds_the_slot_and_is_not_a_failure(self, client_cls, label, error):
        lim = _limiter()
        result = _lookup(client_cls, lim, _session(error=error))
        assert result == online.LookupResult(
            "unavailable", detail=f"{label} request could not be sent: {type(error).__name__}"
        )
        lim.refund.assert_called_once_with()
        lim.record.assert_not_called()

    @ALL_CLIENTS
    def test_refund_reaches_a_real_limiter(self, client_cls, label):
        lim = SourceLimiter(label.lower(), min_interval_s=0.0, utc_day=lambda: "2026-09-14")
        error = UnicodeEncodeError("latin-1", "Bearer k\u200b", 8, 9, "ordinal not in range(256)")
        _lookup(client_cls, lim, _session(error=error))
        assert lim.usage()["used"] == 0

    @ALL_CLIENTS
    def test_429_through_a_real_limiter_blocks_the_next_lookup(self, client_cls, label):
        clock = {"t": 1000.0}
        lim = SourceLimiter(
            label.lower(),
            min_interval_s=0.0,
            clock=lambda: clock["t"],
            sleep=lambda s: clock.update(t=clock["t"] + s),
            utc_day=lambda: "2026-09-14",
        )
        session = MagicMock()
        session.get.return_value = _resp(429, {}, {"Retry-After": "300"})
        first = _lookup(client_cls, lim, session)
        second = _lookup(client_cls, lim, session)
        assert first == online.LookupResult("unavailable", detail=f"{label} HTTP 429")
        assert second == online.LookupResult("unavailable", detail=f"{label} blocked")
        session.get.assert_called_once()
        assert lim.usage()["blocked_until_s"] == pytest.approx(300.0)

    @pytest.mark.parametrize(("client_cls", "label"), [(IntroDbClient, "IntroDB"), (SkipDbClient, "SkipDB")])
    @pytest.mark.parametrize("status", [401, 403])
    def test_auth_statuses_are_plain_http_errors_for_keyless_sources(self, client_cls, label, status):
        lim = _limiter()
        result = _lookup(client_cls, lim, _session(_resp(status, {})))
        assert result == online.LookupResult("unavailable", detail=f"{label} HTTP {status}")
        lim.record.assert_called_once_with(status, {})

    @ALL_CLIENTS
    @pytest.mark.parametrize("status", [400, 429, 500, 502, 503, 201, 204])
    def test_other_statuses_are_unavailable_and_recorded(self, client_cls, label, status):
        lim = _limiter()
        result = _lookup(client_cls, lim, _session(_resp(status, {})))
        assert result == online.LookupResult("unavailable", detail=f"{label} HTTP {status}")
        lim.record.assert_called_once_with(status, {})

    @ALL_CLIENTS
    def test_invalid_json_is_unavailable(self, client_cls, label):
        resp = _resp(200)
        resp.json.side_effect = requests.JSONDecodeError("bad", "doc", 0)
        result = _lookup(client_cls, _limiter(), _session(resp))
        assert result == online.LookupResult("unavailable", detail=f"{label} returned invalid JSON")

    @ALL_CLIENTS
    @pytest.mark.parametrize("body", [None, [], "text", 5])
    def test_non_object_json_is_unavailable(self, client_cls, label, body):
        result = _lookup(client_cls, _limiter(), _session(_resp(200, body)))
        assert result == online.LookupResult("unavailable", detail=f"{label} returned an unexpected response")

    @ALL_CLIENTS
    def test_accept_header_and_timeout(self, client_cls, label):
        session = _session(_resp(404, {}))
        _lookup(client_cls, _limiter(), session)
        assert session.get.call_args.kwargs["headers"]["Accept"] == "application/json"
        assert session.get.call_args.kwargs["timeout"] == online.REQUEST_TIMEOUT_S == 15

    @ALL_CLIENTS
    def test_default_limiter_and_session_are_the_shared_ones(self, client_cls, label):
        from media_preview_generator.markers.sources.ratelimit import get_limiter

        client = client_cls()
        assert client._limiter is get_limiter(label.lower())
        assert client._session is online.http_session()


class TestHttpSession:
    def test_shared_session_identifies_the_app(self):
        from media_preview_generator import __version__

        session = online.http_session()
        assert session is online.http_session()
        assert session.headers["User-Agent"].startswith(f"MediaPreviewGenerator/{__version__} ")
        assert "Authorization" not in session.headers


class TestIsBudgetExhausted:
    """``is_budget_exhausted`` picks the daily-budget refusal out of every other ``unavailable`` detail."""

    def test_true_for_a_limiter_budget_refusal(self):
        assert online.is_budget_exhausted(f"TheIntroDB {Acquire.BUDGET_EXHAUSTED.value}") is True

    @pytest.mark.parametrize(
        "detail",
        [
            f"TheIntroDB {Acquire.BLOCKED.value}",
            f"TheIntroDB {Acquire.CANCELLED.value}",
            "TheIntroDB HTTP 503",
            "TheIntroDB network error: ConnectionError",
            "TheIntroDB returned an unexpected response",
            "",
        ],
        ids=["blocked", "cancelled", "http-error", "network-error", "bad-response", "empty"],
    )
    def test_false_for_every_other_unavailable_detail(self, detail):
        assert online.is_budget_exhausted(detail) is False


class TestShareLookupSupport:
    def test_lookup_sends_details_true_only_when_asked(self):
        session = MagicMock()
        session.get.return_value = _resp(200, TIDB_EP)
        client = TheIntroDbClient("k", limiter=_limiter(), session=session)
        client.lookup(RM_S01E01, duration_ms=1_000_000, priority=3)
        assert "details" not in session.get.call_args.kwargs["params"]
        client.lookup(RM_S01E01, duration_ms=1_000_000, priority=3, details=True)
        assert session.get.call_args.kwargs["params"]["details"] == "true"

    def test_api_root_and_media_url(self):
        assert API_ROOT == "https://api.theintrodb.org/v4"
        assert BASE_URL == f"{API_ROOT}/media"

    @pytest.mark.parametrize(
        ("ids", "expected"),
        [
            (TOY_STORY, ("tmdb_id", "862")),
            (RM_S01E01, ("tvdb_id", "275274")),
            (MediaIds("movie", imdb="tt0114709"), ("imdb_id", "tt0114709")),
            (MediaIds("movie", tvdb="123"), None),
            (MediaIds("episode", tvdb="275274", season=1, episode=1), ("tvdb_id", "275274")),
            (MediaIds("episode", season=1, episode=1), None),
        ],
    )
    def test_id_param_matrix(self, ids, expected):
        assert id_param(ids) == expected


class TestPacedPostJson:
    @staticmethod
    def _post(session, limiter, **kw):
        return online.paced_post_json(
            "theintrodb",
            "https://example.test/v4/submit",
            limiter=limiter,
            session=session,
            body={"a": 1},
            priority=3,
            cancel_check=None,
            headers={"Authorization": "Bearer k"},
            **kw,
        )

    def test_returns_status_and_body_and_records_the_response(self):
        limiter = MagicMock()
        limiter.acquire.return_value = Acquire.ALLOWED
        session = MagicMock()
        session.post.return_value = MagicMock(status_code=409, headers={"x": "y"}, json=lambda: {"message": "dup"})
        assert self._post(session, limiter) == online.PostResponse(409, {"message": "dup"})
        kw = session.post.call_args.kwargs
        assert kw["json"] == {"a": 1}
        assert kw["headers"] == {"Accept": "application/json", "Authorization": "Bearer k"}
        limiter.record.assert_called_once_with(409, {"x": "y"})

    def test_a_non_object_body_is_empty(self):
        limiter = MagicMock()
        limiter.acquire.return_value = Acquire.ALLOWED
        session = MagicMock()
        session.post.return_value = MagicMock(status_code=200, headers={}, json=lambda: [1])
        assert self._post(session, limiter) == online.PostResponse(200, {})

    @pytest.mark.parametrize("acquired", [Acquire.BUDGET_EXHAUSTED, Acquire.CANCELLED])
    def test_a_refused_slot_sends_nothing(self, acquired):
        limiter = MagicMock()
        limiter.acquire.return_value = acquired
        session = MagicMock()
        result = self._post(session, limiter)
        assert result == online.PacedFailure(f"theintrodb {acquired.value}", acquired)
        session.post.assert_not_called()

    def test_a_network_error_is_recorded_as_a_failure(self):
        limiter = MagicMock()
        limiter.acquire.return_value = Acquire.ALLOWED
        session = MagicMock()
        session.post.side_effect = requests.ConnectionError("x")
        assert self._post(session, limiter).detail == "theintrodb network error: ConnectionError"
        limiter.record.assert_called_once_with(None, None)

    def test_an_unsendable_request_gives_the_slot_back(self):
        limiter = MagicMock()
        limiter.acquire.return_value = Acquire.ALLOWED
        session = MagicMock()
        session.post.side_effect = ValueError("bad header")
        assert self._post(session, limiter).detail == "theintrodb request could not be sent: ValueError"
        limiter.refund.assert_called_once()
        limiter.record.assert_not_called()


class TestRound2Reads:
    @staticmethod
    def _lookup(body, **kw):
        session = _session(_resp(200, body))
        result = TheIntroDbClient("k", limiter=_limiter(), session=session).lookup(
            RM_S01E01, duration_ms=1_321_000, priority=2, **kw
        )
        return result, session.get.call_args.kwargs["params"]

    @pytest.mark.parametrize(
        ("rows", "none"),
        [
            ([{"start_ms": 0, "end_ms": 0}], True),
            ([{"start_ms": None, "end_ms": None}], True),
            ([{"start_ms": 0, "end_ms": 0}, {"start_ms": None, "end_ms": None}], True),
            ([{"start_ms": 9000, "end_ms": 1000}], False),
            ([{"start_ms": 0, "end_ms": 0}, {"start_ms": 9000, "end_ms": 1000}], False),
            ([{"start_ms": 1000, "end_ms": 5000}], False),
        ],
    )
    def test_marked_none_is_read_from_the_raw_rows(self, rows, none):
        result, _ = self._lookup({**TIDB_EP, "intro": rows})
        assert (T.INTRO in result.marked_none) is none
        assert T.INTRO in result.present

    def test_a_credits_row_starting_at_zero_is_marked_none(self):
        result, _ = self._lookup({**TIDB_EP, "credits": [{"start_ms": 0, "end_ms": None}]})
        assert T.CREDITS in result.marked_none

    def test_a_pinned_episode_id_ignores_the_echoed_numbers(self):
        body = {**TIDB_EP, "season": 4, "episode": 7, "tvdb_episode_id": 9001, "intro": [{"start_ms": 1, "end_ms": 9}]}
        result, params = self._lookup(body, tvdb_episode_id="9001", mapping="dvd")
        assert params["tvdb_episode_id"] == 9001
        assert result.status == "ok"

    def test_a_pinned_episode_id_the_answer_contradicts_is_a_different_item(self):
        body = {**TIDB_EP, "tvdb_episode_id": 5, "intro": [{"start_ms": 1, "end_ms": 9}]}
        result, _ = self._lookup(body, tvdb_episode_id="9001")
        assert result.status == "unavailable" and "different" in result.detail

    def test_a_pinned_episode_id_without_an_echo_checks_the_series_only(self):
        body = {**TIDB_EP, "season": 4, "intro": [{"start_ms": 1, "end_ms": 9}]}
        result, _ = self._lookup(body, tvdb_episode_id="9001")
        assert result.status == "ok"

    @pytest.mark.parametrize("junk", ["abc", "12a", "", None, "-3"])
    def test_a_junk_episode_id_is_not_sent(self, junk):
        _, params = self._lookup({**TIDB_EP, "intro": []}, tvdb_episode_id=junk)
        assert "tvdb_episode_id" not in params

    def test_a_junk_show_id_is_not_asked(self):
        ids = MediaIds("episode", tvdb="abc", season=1, episode=1)
        result = TheIntroDbClient("k", limiter=_limiter(), session=_session()).lookup(ids, duration_ms=1000, priority=2)
        assert result.status == "not_applicable"

    def test_a_pinned_read_drops_a_span_sent_under_other_numbers_by_episode_id(self, tmp_path):
        from media_preview_generator.markers.models import FileIdentity
        from media_preview_generator.markers.store import SHARE_SENT, MarkerStore

        store = MarkerStore(str(tmp_path / "m.db"))
        try:
            rec = store.upsert_file(
                FileIdentity("/m/a.mkv", 1, 1), duration_ms=2_400_000, season_key="s", is_movie=False
            )
            store.queue_share(
                rec.id,
                T.INTRO,
                ids=MediaIds("episode", tvdb="275274", season=3, episode=9),
                episode_tvdb="9001",
                mapping="dvd",
                log_title="t",
                start_ms=1000,
                end_ms=30_000,
                duration_ms=2_400_000,
                locked=True,
                ready_at="2026-01-01T00:00:00+00:00",
            )
            sent = store.share_rows(rec.id)[T.INTRO]
            store.record_share_result(rec.id, T.INTRO, SHARE_SENT, row=sent, tidb=("275274", 1, 1))
            body = {**TIDB_EP, "tvdb_episode_id": 9001, "intro": [{"start_ms": 1200, "end_ms": 30_200}]}
            client = TheIntroDbClient(
                "k", limiter=_limiter(), session=_session(_resp(200, body)), own_sent=store.sent_share_spans
            )
            result = client.lookup(RM_S01E01, duration_ms=1_321_000, priority=2, tvdb_episode_id="9001")
            assert result.candidates == ()
        finally:
            store.close()
