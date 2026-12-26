"""Sharing with TheIntroDB: chained overlaps, whose ids a saved file is sent under, and waiting for another sender."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.markers import settings as markers_settings
from media_preview_generator.markers import share, store_rows
from media_preview_generator.markers.models import FileIdentity, Marker, MarkerType
from media_preview_generator.markers.sources.ratelimit import SourceLimiter
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.store_rows import PublishStateRow

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
DURATION_MS = 2_400_000
PATH = "/m/Show (2020)/Season 02/Show - S02E03.mkv"
EPISODE_IDS = {"kind": "episode", "tvdb": "275274", "season": 2, "episode": 3, "episode_tvdb": "9001"}
SETTINGS = markers_settings.load_global(
    {"sources": [{"id": "theintrodb", "enabled": True, "api_key": "a-key", "share": True}]}
)


def _chapter(mtype: MarkerType, start_ms: int, end_ms: int) -> Marker:
    return Marker(mtype, start_ms, end_ms, ("chapters",), False)


@pytest.fixture
def store(tmp_path):
    opened = MarkerStore(str(tmp_path / "markers.db"), clock=lambda: NOW)
    yield opened
    opened.close()


@pytest.fixture
def session():
    """TheIntroDB with no times for any title: it confirms the episode and takes every span."""

    def response(status: int, body: dict) -> MagicMock:
        answer = MagicMock(status_code=status, headers={})
        answer.json.return_value = body
        return answer

    def post(url, **_kwargs):
        if url.endswith("/map"):
            return response(200, {"tvdb_id": 275274, "tvdb_episode_id": 9001})
        return response(200, {"ok": True, "submissions": [{"id": "sub-1"}]})

    fake = MagicMock()
    fake.get.side_effect = lambda url, **_kwargs: response(404, {})
    fake.post.side_effect = post
    limiters: dict[str, SourceLimiter] = {}

    def limiter(name: str) -> SourceLimiter:
        return limiters.setdefault(name, SourceLimiter(name, min_interval_s=0.0))

    with patch.object(share, "http_session", return_value=fake), patch.object(share, "_limiter", side_effect=limiter):
        yield fake


@pytest.fixture
def saved_file(store):
    """A file whose intro the user has just set."""
    rec = store.upsert_file(FileIdentity(PATH, 100, 1), duration_ms=DURATION_MS, season_key="s", is_movie=False)
    marker = Marker(MarkerType.INTRO, 1000, 60_000, ("user",), True)
    store.save_user_markers(rec.id, [marker], settings_fingerprint="f")
    return rec


class TestChainedOverlap:
    MARKERS = {
        MarkerType.INTRO: (_chapter(MarkerType.INTRO, 0, 60_000),),
        MarkerType.RECAP: (_chapter(MarkerType.RECAP, 50_000, 110_000),),
        MarkerType.PREVIEW: (_chapter(MarkerType.PREVIEW, 100_000, 160_000),),
    }

    @pytest.mark.parametrize(
        ("mtype", "blocked_by"),
        [
            (MarkerType.INTRO, None),
            (MarkerType.RECAP, MarkerType.INTRO),
            # The recap it overlaps isn't sent itself, so nothing TheIntroDB gets is in the preview's way.
            (MarkerType.PREVIEW, None),
        ],
    )
    def test_a_type_that_is_skipped_itself_does_not_block_a_later_one(self, mtype, blocked_by):
        assert share.overlapping_type(mtype, self.MARKERS, [], DURATION_MS, "sure", {}) is blocked_by


class TestIdsFromTheServers:
    """A saved file is sent under the ids of the first server it was published to that can give them."""

    STATES = [
        PublishStateRow("first", "item1", (), "written", "", "t"),
        PublishStateRow("second", "item2", (), "written", "", "t"),
    ]

    def _save(self, store, rec, servers: dict) -> None:
        registry = MagicMock()
        registry.get.side_effect = servers.get
        with (
            patch.object(share, "get_marker_store", return_value=store),
            patch.object(share, "get_settings_manager", return_value=MagicMock(processing_paused=False)),
            patch.object(store, "publish_states", return_value=self.STATES),
            patch.object(share, "utcnow", return_value=NOW),
        ):
            share._send_soon(PATH, rec.id, registry, SETTINGS)

    @staticmethod
    def _server(name: str, **answer) -> MagicMock:
        server = MagicMock()
        server.name = name
        server.get_external_ids.configure_mock(**answer)
        return server

    @staticmethod
    def _assert_sent_with_the_second_servers_ids(store, rec, second) -> None:
        second.get_external_ids.assert_called_once_with("item2")
        row = store.share_rows(rec.id)[MarkerType.INTRO]
        assert (row.tvdb, row.season, row.episode, row.episode_tvdb) == ("275274", 2, 3, "9001")
        assert row.status == store_rows.SHARE_SENT

    @pytest.mark.parametrize(
        "answer", [{"side_effect": ConnectionError("down")}, {"return_value": None}], ids=["raises", "no-item"]
    )
    def test_the_next_server_is_asked_when_the_first_cannot_answer(self, store, session, saved_file, answer):
        second = self._server("Living room", return_value=EPISODE_IDS)
        self._save(store, saved_file, {"first": self._server("Attic", **answer), "second": second})
        self._assert_sent_with_the_second_servers_ids(store, saved_file, second)

    def test_a_removed_server_is_skipped_without_a_failure_in_the_log(self, store, session, saved_file, loguru_caplog):
        second = self._server("Living room", return_value=EPISODE_IDS)
        self._save(store, saved_file, {"second": second})
        self._assert_sent_with_the_second_servers_ids(store, saved_file, second)
        assert "External ids for sharing" not in loguru_caplog.text

    def test_a_failed_request_names_its_server(self, store, session, saved_file, loguru_caplog):
        first = self._server("Attic", side_effect=ConnectionError("down"))
        self._save(store, saved_file, {"first": first, "second": self._server("Living room", return_value=EPISODE_IDS)})
        failed = [r.getMessage() for r in loguru_caplog.records if "External ids for sharing" in r.getMessage()]
        assert failed == ["External ids for sharing couldn't be read from Attic: ConnectionError('down')"]


class TestWaitingForAnotherSender:
    """One job sends at a time; the ones behind it wait, but not past their own cancel or pause."""

    @pytest.fixture
    def held(self, monkeypatch):
        """Another job is sending."""
        monkeypatch.setattr(share, "_TURN_POLL_S", 0.01)
        assert share._send_lock.acquire(timeout=1)
        yield
        if share._send_lock.locked():
            share._send_lock.release()

    @pytest.fixture
    def due(self, store, saved_file):
        """The saved file's intro is queued and ready to send."""
        identity = share.server_identity(EPISODE_IDS)
        share.queue_file(
            store,
            saved_file,
            store.get_locked(saved_file.id),
            mode="sure",
            ref=lambda: share.share_ref(PATH, identity),
            log_title="Show S02E03",
            now=NOW,
        )
        return saved_file

    @staticmethod
    def _start(store, **checks) -> tuple[threading.Thread, list]:
        returned: list = []

        def send() -> None:
            kwargs = {"cancel_check": None, "pause_check": None, **checks}
            returned.append(share.send_ready(store=store, settings=SETTINGS, now=NOW, **kwargs))

        thread = threading.Thread(target=send, daemon=True)
        thread.start()
        return thread, returned

    @pytest.mark.parametrize("check", ["cancel_check", "pause_check"])
    def test_a_cancelled_or_paused_job_stops_waiting(self, store, session, due, held, check):
        stopped = threading.Event()
        thread, returned = self._start(store, **{check: stopped.is_set})
        thread.join(0.1)
        assert thread.is_alive()  # the other sender isn't done and nobody stopped this job: it waits its turn
        stopped.set()
        thread.join(5)
        assert returned == [[]]
        assert share._send_lock.locked()  # still the other sender's
        assert session.get.call_count == 0
        assert store.share_rows(due.id)[MarkerType.INTRO].status == store_rows.SHARE_WAITING

    def test_it_sends_once_the_other_is_done(self, store, session, due, held):
        thread, returned = self._start(store, cancel_check=lambda: False)
        thread.join(0.1)
        assert thread.is_alive() and session.get.call_count == 0
        share._send_lock.release()
        thread.join(5)
        assert returned == [[]]
        assert store.share_rows(due.id)[MarkerType.INTRO].status == store_rows.SHARE_SENT
        assert not share._send_lock.locked()
