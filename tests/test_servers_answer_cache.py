"""AnswerCache, and the Emby Bridge ping kept in one: how long answers and failures last, and what drops them."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.markers.publishers.base import PublishError
from media_preview_generator.markers.publishers.emby import EmbyMarkerPublisher
from media_preview_generator.markers.settings import load_server
from media_preview_generator.servers import EmbyServer, ServerType
from media_preview_generator.servers import emby as emby_module
from media_preview_generator.servers._answer_cache import AnswerCache
from tests.markers.fakes import server_config

INTRO = Marker(MarkerType.INTRO, 10_000, 40_000, ("chapters",))


@pytest.fixture
def clock():
    """A monotonic clock the test moves: ``clock[0] += seconds``."""
    return [1_000.0]


class TestAnswerCache:
    def test_an_answer_is_reused_until_it_is_too_old(self, clock):
        cache = AnswerCache(60, clock=lambda: clock[0])
        read = MagicMock(side_effect=["first", "second"])

        assert cache.get("a", read) == "first"
        clock[0] += 59
        assert cache.get("a", read) == "first"
        clock[0] += 1
        assert cache.get("a", read) == "second"

    def test_each_key_has_its_own_answer(self, clock):
        cache = AnswerCache(60, clock=lambda: clock[0])

        assert cache.get("a", lambda: "a's") == "a's"
        assert cache.get("b", lambda: "b's") == "b's"
        assert cache.get("a", lambda: "read again") == "a's"

    def test_false_is_an_answer(self, clock):
        cache = AnswerCache(60, clock=lambda: clock[0])
        read = MagicMock(return_value=False)

        assert cache.get("a", read) is False
        assert cache.get("a", read) is False
        assert read.call_count == 1

    def test_a_failed_read_is_asked_again_once_its_own_lifetime_is_over(self, clock):
        cache = AnswerCache(60, failure_ttl_s=5, clock=lambda: clock[0])
        read = MagicMock(side_effect=[None, "back"])

        assert cache.get("a", read) is None
        clock[0] += 4
        assert cache.get("a", read) is None
        assert read.call_count == 1
        clock[0] += 1
        assert cache.get("a", read) == "back"

    @pytest.mark.parametrize(("age_s", "expected"), [(299, "old"), (300, None)])
    def test_the_last_answer_stands_in_for_a_failed_read_up_to_its_limit(self, clock, age_s, expected):
        cache = AnswerCache(60, failure_ttl_s=5, keep_on_failure_s=300, clock=lambda: clock[0])
        cache.put("a", "old")
        clock[0] += age_s
        read = MagicMock(return_value=None)

        assert cache.get("a", read) == expected
        assert cache.get("a", read) == expected  # and while the failure itself is remembered
        assert read.call_count == 1

    def test_a_put_replaces_a_remembered_failure(self, clock):
        cache = AnswerCache(60, failure_ttl_s=5, clock=lambda: clock[0])
        assert cache.get("a", lambda: None) is None

        cache.put("a", "seen elsewhere")

        assert cache.get("a", lambda: "read again") == "seen elsewhere"

    def test_an_answer_read_across_a_forget_is_not_kept(self, clock):
        cache = AnswerCache(60, clock=lambda: clock[0])

        def read_while_forgotten():
            cache.forget("a")
            return "from before the change"

        assert cache.get("a", read_while_forgotten) == "from before the change"
        assert cache.get("a", lambda: "after the change") == "after the change"

    def test_callers_that_miss_together_send_one_request(self):
        cache = AnswerCache(60)
        reading, finish = threading.Event(), threading.Event()
        reads: list[int] = []

        def slow_read():
            reads.append(1)
            reading.set()
            assert finish.wait(5)
            return "answer"

        answers: list[str | None] = []
        callers = [threading.Thread(target=lambda: answers.append(cache.get("a", slow_read))) for _ in range(4)]
        callers[0].start()
        assert reading.wait(5)
        for caller in callers[1:]:
            caller.start()
        # A second key isn't held up by the read under way.
        assert cache.get("b", lambda: "other") == "other"
        finish.set()
        for caller in callers:
            caller.join(5)

        assert answers == ["answer"] * 4
        assert len(reads) == 1


class FakeBridge:
    """Answers an EmbyServer's requests: a Bridge that can be down or old, and records what was sent."""

    def __init__(self, features=("markers",)):
        self.down = False
        self.features = list(features)
        self.pings = 0
        self.deleted: list[str] = []

    def __call__(self, method, path, **_kwargs):
        if path == "/MediaPreviewBridge/Ping":
            self.pings += 1
            if self.down:
                raise requests.ConnectionError("Emby is restarting")
            return self._ok({"Ok": True, "Version": "1.1.0.0", "Features": self.features})
        if method == "DELETE":
            self.deleted.append(path)
            return self._ok({"Found": True, "Stored": 0})
        if path == "/Packages":
            return self._ok([{"Name": EmbyServer.PLUGIN_NAME}])
        if path.startswith("/Packages/Installed/") or path == "/System/Restart":
            return self._ok({})
        raise AssertionError(f"unexpected request: {method} {path}")

    @staticmethod
    def _ok(body):
        return MagicMock(status_code=200, **{"json.return_value": body})


class TestBridgePing:
    @pytest.fixture(autouse=True)
    def _fresh_caches(self, clock, monkeypatch):
        monkeypatch.setattr(emby_module, "_monotonic", lambda: clock[0])
        emby_module.clear_catalog_cache()
        yield
        emby_module.clear_catalog_cache()

    @pytest.fixture
    def bridge(self):
        return FakeBridge()

    @pytest.fixture
    def server(self, bridge):
        server = EmbyServer(server_config("emby-1", ServerType.EMBY, root="/"))
        with patch.object(server, "_request", side_effect=bridge):
            yield server

    def test_markers_can_be_written_again_seconds_after_one_failed_ping(self, clock, bridge, server):
        config = server_config("emby-1", ServerType.EMBY, root="/")
        publisher = EmbyMarkerPublisher(server, config, load_server(config.markers, "emby"))

        def remove_markers():
            return publisher.write("42", [], previous=[INTRO], duration_ms=1_000_000, canonical_path="/tv/a.mkv")

        bridge.down = True
        with pytest.raises(PublishError, match="Couldn't reach the Media Preview Bridge plugin on Emby"):
            remove_markers()
        bridge.down = False
        clock[0] += emby_module.BRIDGE_PING_ERROR_TTL_S

        assert remove_markers().ours == []
        assert bridge.deleted == ["/MediaPreviewBridge/Markers/42"]

    def test_a_server_that_does_not_answer_is_not_pinged_for_every_item(self, clock, bridge, server):
        bridge.down = True

        for _ in range(5):
            assert server.get_bridge_info_cached() is None
        assert bridge.pings == 1
        clock[0] += emby_module.BRIDGE_PING_ERROR_TTL_S
        assert server.get_bridge_info_cached() is None
        assert bridge.pings == 2

    def test_an_answer_is_reused_for_five_minutes(self, clock, bridge, server):
        server.get_bridge_info_cached()
        clock[0] += emby_module.BRIDGE_PING_TTL_S - 1
        server.get_bridge_info_cached()
        assert bridge.pings == 1
        clock[0] += 1
        server.get_bridge_info_cached()
        assert bridge.pings == 2

    def test_a_page_that_pings_the_bridge_renews_the_kept_answer(self, bridge, server):
        assert server.get_bridge_info_cached()["features"] == ["markers"]
        bridge.features = ["markers", "credits_end"]

        assert server.get_bridge_info()["features"] == ["markers", "credits_end"]

        assert server.get_bridge_info_cached()["features"] == ["markers", "credits_end"]
        assert bridge.pings == 2

    def test_a_page_that_cannot_reach_the_bridge_leaves_the_kept_answer(self, bridge, server):
        kept = server.get_bridge_info_cached()
        bridge.down = True

        assert server.get_bridge_info() is None

        assert server.get_bridge_info_cached() == kept

    @pytest.mark.parametrize("restart_answers", [True, False], ids=["restarted", "went-down-before-answering"])
    def test_installing_the_plugin_asks_the_bridge_again(self, bridge, server, restart_answers):
        server.get_bridge_info_cached()
        bridge.features = ["markers", "credits_end"]

        def request(method, path, **kwargs):
            if path == "/System/Restart" and not restart_answers:
                raise requests.ConnectionError("Remote end closed connection without response")
            return bridge(method, path, **kwargs)

        with patch.object(server, "_request", side_effect=request):
            assert server.install_plugin()["ok"] is restart_answers

        assert server.get_bridge_info_cached()["features"] == ["markers", "credits_end"]
