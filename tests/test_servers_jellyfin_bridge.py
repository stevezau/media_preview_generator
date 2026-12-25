"""Jellyfin's Media Preview Bridge: how its answers are read, and what an unanswered request leads to."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests
from loguru import logger

from media_preview_generator.output.jellyfin_trickplay import normalize_trickplay_root
from media_preview_generator.servers import JellyfinServer, Library, ServerConfig, ServerType
from media_preview_generator.servers import jellyfin as jellyfin_module
from media_preview_generator.servers.base import ServerNoAnswerError

PING = "/MediaPreviewBridge/Ping"
RESOLVE = "/MediaPreviewBridge/ResolvePath"
SCAN = "ExtractTrickplayImagesDuringLibraryScan"

NO_ANSWERS = [requests.Timeout("timed out"), requests.ConnectionError("refused")]


def _server(*, output: dict | None = None, libraries: list[Library] | None = None) -> JellyfinServer:
    return JellyfinServer(
        ServerConfig(
            id="jf-1",
            type=ServerType.JELLYFIN,
            name="Attic Jellyfin",
            enabled=True,
            url="http://jellyfin-bridge:8096",
            auth={"method": "api_key", "api_key": "k"},
            libraries=libraries or [],
            output=output or {},
        )
    )


def _response(status: int = 200, body: Any = None, text: str = "") -> MagicMock:
    response = MagicMock(status_code=status, text=text)
    if body is None:
        response.json.side_effect = ValueError("no body")
    else:
        response.json.return_value = body
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}")
    return response


def _urls(request: MagicMock) -> list[str]:
    return [c.args[1] for c in request.call_args_list]


@pytest.fixture
def log_lines():
    lines: list[tuple[str, str]] = []
    # Only the server clients' own records: whatever else this worker's threads log meanwhile isn't under test.
    package = jellyfin_module.__name__.rsplit(".", 1)[0] + "."
    sink = logger.add(
        lambda m: lines.append((m.record["level"].name, m.record["message"])),
        level="DEBUG",
        filter=lambda record: record["name"].startswith(package),
    )
    yield lines
    logger.remove(sink)


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(jellyfin_module, "_monotonic", lambda: now[0])
    return now


class TestPluginState:
    @pytest.mark.parametrize(
        "answer",
        [*NO_ANSWERS, _response(503)],
        ids=["timeout", "refused", "503"],
    )
    def test_an_unanswered_ping_is_not_remembered_as_not_installed(self, answer, clock):
        server = _server()
        ok = _response(200, {"ok": True, "version": "1.0"})
        with patch.object(JellyfinServer, "_request", side_effect=[answer, ok]) as request:
            assert server.plugin_installed() is None
            clock[0] += 11
            assert server.plugin_installed() is True
        assert _urls(request) == [PING, PING]

    def test_a_hung_server_is_not_pinged_again_straight_away(self, clock):
        server = _server()
        with patch.object(JellyfinServer, "_request", side_effect=requests.Timeout("t")) as request:
            first = server.check_plugin_installed()
            clock[0] += 9
            second = server.check_plugin_installed()
        assert request.call_count == 1
        assert request.call_args.kwargs == {"timeout": 10}
        assert first == second
        assert first["installed"] is False and first["unknown"] is True

    @pytest.mark.parametrize(
        ("answer", "installed"),
        [(_response(404), False), (_response(200, {"ok": False}), False), (_response(200, {"ok": True}), True)],
        ids=["no-route", "not-ok", "ok"],
    )
    def test_a_definite_answer_is_kept(self, answer, installed):
        server = _server()
        with patch.object(JellyfinServer, "_request", return_value=answer) as request:
            assert server.plugin_installed() is installed
            assert server.plugin_installed() is installed
        assert request.call_count == 1

    @pytest.mark.parametrize("flags", [None, [SCAN]], ids=["all", "scan-only"])
    def test_recommended_settings_are_not_applied_while_the_plugin_is_unknown(self, flags):
        server = _server()
        with patch.object(JellyfinServer, "_request", side_effect=requests.Timeout("t")) as request:
            results = server.apply_recommended_settings(flags=flags)
        assert set(results) == {"_global"}
        assert "Nothing was changed" in results["_global"]
        assert _urls(request) == [PING]

    def test_recommended_settings_ask_the_plugin_state_themselves(self):
        server = _server()
        answers = {PING: _response(200, {"ok": True})}
        with patch.object(JellyfinServer, "_request", side_effect=lambda method, url, **kw: answers[url]):
            recommended = {s.flag: s.recommended for s in server._recommended_settings()}
        assert recommended[SCAN] is False

    def test_no_scan_extraction_advice_while_the_plugin_is_unknown(self):
        server = _server()
        with patch.object(JellyfinServer, "_request", side_effect=requests.Timeout("t")):
            assert SCAN not in {s.flag for s in server._recommended_settings()}

    def test_fix_all_stops_when_the_plugin_is_unknown(self):
        server = _server()
        with patch.object(JellyfinServer, "_request", side_effect=requests.Timeout("t")) as request:
            result = server.trickplay_fix_all()
        assert result["ok"] is False
        assert [(s["step"], s["ok"]) for s in result["steps"]] == [("check_plugin", False)]
        assert _urls(request) == [PING]


class TestReportedTrickplayRoot:
    @pytest.mark.parametrize(
        ("reported", "kept"),
        [
            ("data/trickplay", "data/trickplay"),
            ("data\\trickplay", "data/trickplay"),
            ("cache/trickplay/", "cache/trickplay"),
            ("../../etc/x", None),
            ("data/../../x", None),
            ("data\\..\\..\\x", None),
            ("/abs/trickplay", None),
            ("D:\\trickplay", None),
            ("\\\\nas\\share", None),
        ],
    )
    def test_only_a_folder_inside_the_config_folder_is_taken(self, reported, kept):
        server = _server()
        ping = _response(200, {"ok": True, "trickplayRoot": reported})
        with patch.object(JellyfinServer, "_request", return_value=ping):
            server.check_plugin_installed()
        # Kept as sent; the publisher's check is what stands between it and a write.
        assert server.offmedia_trickplay_root == reported
        if kept is None:
            with pytest.raises(ValueError, match="isn't a folder inside its config folder"):
                normalize_trickplay_root(server.offmedia_trickplay_root)
        else:
            assert normalize_trickplay_root(server.offmedia_trickplay_root) == kept

    def test_off_media_reading_the_root_asks_the_plugin_once(self):
        server = _server(output={"save_with_media": False})
        ping = _response(200, {"ok": True, "trickplayRoot": "cache/trickplay"})
        with patch.object(JellyfinServer, "_request", return_value=ping) as request:
            assert server.offmedia_trickplay_root == "cache/trickplay"
            assert server.offmedia_trickplay_root == "cache/trickplay"
        assert _urls(request) == [PING]

    def test_media_adjacent_reading_the_root_sends_nothing(self):
        server = _server()
        with patch.object(JellyfinServer, "_request") as request:
            assert server.offmedia_trickplay_root is None
        request.assert_not_called()


class TestRegistration:
    @pytest.mark.parametrize(
        ("status", "body", "text", "said"),
        [
            (404, {"error": "tile folder does not exist"}, "", "tile folder does not exist"),
            (400, {"error": "width must be positive"}, "", "width must be positive"),
            (401, None, "Unauthorized", "Unauthorized"),
            (500, None, "boom", "boom"),
        ],
    )
    def test_a_refused_registration_is_a_warning_that_says_why(self, log_lines, status, body, text, said):
        server = _server()
        with patch.object(JellyfinServer, "_request", return_value=_response(status, body, text)):
            registered = server.register_preview("abc")
        # A server error means it has to be sent again; a refusal would be refused again.
        assert registered is (status < 500)
        warnings = [message for level, message in log_lines if level == "WARNING"]
        assert len(warnings) == 1
        assert said in warnings[0]
        assert "Attic Jellyfin" in warnings[0]
        assert str(status) in warnings[0]

    def test_a_missing_route_is_not_a_warning(self, log_lines):
        server = _server()
        with patch.object(JellyfinServer, "_request", return_value=_response(404)):
            assert server.register_preview("abc") is True
        assert not [message for level, message in log_lines if level == "WARNING"]

    def test_registration_uses_the_geometry_the_adapter_writes(self, set_frame_interval):
        set_frame_interval(5)
        server = _server(output={"width": 480, "save_with_media": False})
        with patch.object(JellyfinServer, "_request", return_value=_response(204)) as request:
            server.register_preview("abc")
        assert request.call_args_list[0].kwargs["params"] == {
            "width": 480,
            "intervalMs": 5000,
            "saveWithMedia": "false",
        }


class TestNoAnswer:
    @pytest.mark.parametrize("error", NO_ANSWERS, ids=["timeout", "refused"])
    def test_an_unanswered_path_nudge_does_not_fall_back_to_a_full_refresh(self, error):
        server = _server()
        with patch.object(JellyfinServer, "_request", side_effect=error) as request:
            server.trigger_refresh(item_id=None, remote_path="/tv/a.mkv")
        assert _urls(request) == ["/Library/Media/Updated"]

    @pytest.mark.parametrize("error", NO_ANSWERS, ids=["timeout", "refused"])
    def test_an_unanswered_registration_sends_nothing_more(self, error):
        server = _server()
        with patch.object(JellyfinServer, "_request", side_effect=error) as request:
            assert server.register_preview("abc") is False
            server.trigger_refresh(item_id="abc", remote_path="/tv/a.mkv")
        assert _urls(request) == ["/MediaPreviewBridge/Trickplay/abc"]

    def test_an_unanswered_item_refresh_does_not_fall_back_to_a_full_refresh(self):
        server = _server()
        with patch.object(JellyfinServer, "_request", side_effect=requests.Timeout("t")) as request:
            server.trigger_refresh(item_id="abc", remote_path=None)
        assert _urls(request) == ["/Items/abc/Refresh"]


class TestLogLinesNameTheServer:
    def test_every_warning_and_the_full_refresh_reason(self, log_lines):
        server = _server()
        answers = [_response(204), _response(500), _response(204)]
        with patch.object(JellyfinServer, "_request", side_effect=answers):
            server.register_preview("abc")
            server._trigger_item_refresh("abc")
        assert ("INFO", "[Attic Jellyfin] Triggered full library refresh (item refresh failed)") in log_lines
        # DEBUG lines of whatever this worker loads for the first time are not about this server.
        assert all("Attic Jellyfin" in message for level, message in log_lines if level != "DEBUG")


class TestResolvePath:
    PATH = "/tv/Show/Season 01/Show S01E01.mkv"

    def test_the_plugins_no_item_answer_is_final_inside_a_library(self):
        server = _server(libraries=[Library("2", "TV", ("/tv",), enabled=True)])
        none_there = _response(404, {"error": f"no item with path {self.PATH}"})
        with patch.object(JellyfinServer, "_request", return_value=none_there) as request:
            assert server.resolve_remote_path_to_item_id(self.PATH) is None
        assert _urls(request) == [RESOLVE]

    @pytest.mark.parametrize(
        ("libraries", "body"),
        [([], {"error": "no item with path x"}), ([Library("2", "TV", ("/tv",), enabled=True)], None)],
        ids=["no-saved-libraries", "no-route"],
    )
    def test_otherwise_the_public_search_still_runs(self, libraries, body):
        server = _server(libraries=libraries)

        def answer(method: str, url: str, **kwargs: Any) -> MagicMock:
            return _response(404, body) if url == RESOLVE else _response(200, {"Items": []})

        with patch.object(JellyfinServer, "_request", side_effect=answer) as request:
            server.resolve_remote_path_to_item_id(self.PATH)
        assert "/Items" in _urls(request)


@pytest.mark.parametrize(
    ("value", "phrase"), [(False, "disable trickplay"), (True, None)], ids=["turning-off", "turning-on"]
)
def test_the_typed_phrase_is_the_one_the_dialog_asks_for(value, phrase):
    flag = "EnableTrickplayImageExtraction"
    assert JellyfinServer.destructive_confirm_phrase(flag, value) == phrase
    assert JellyfinServer._FLAG_METADATA[flag]["disable_phrase"] == "disable trickplay"


@pytest.mark.parametrize("save_with_media", [True, False], ids=["beside-media", "off-media"])
@pytest.mark.parametrize("current", [True, False], ids=["is-on", "is-off"])
def test_the_location_confirm_text_matches_where_this_server_saves(save_with_media, current):
    server = _server()
    server._config.output["save_with_media"] = save_with_media
    actions = server._flag_actions("SaveTrickplayWithMedia", current, "m")
    body = actions["disable" if current else "enable"]["confirm"]["body"]
    said_off_media = "data folder" in body
    assert said_off_media is not save_with_media


class TestSilentServerIsLeftAlone:
    """After a lookup or a refresh got no answer, the next files don't each wait out the same timeout."""

    CALLS = [
        lambda server: server._uncached_resolve_remote_path_to_item_id("/tv/a.mkv"),
        lambda server: server._trigger_item_refresh("abc"),
        lambda server: server._trigger_path_refresh("/tv/a.mkv"),
    ]

    @pytest.mark.parametrize("call", CALLS, ids=["resolve", "item-refresh", "path-refresh"])
    def test_nothing_more_is_sent_while_the_silence_is_fresh(self, call, clock):
        server = _server()
        with patch.object(JellyfinServer, "_request", side_effect=requests.Timeout("t")) as request:
            with pytest.raises(ServerNoAnswerError):
                call(server)
            clock[0] += 9
            for other in self.CALLS:
                with pytest.raises(ServerNoAnswerError):
                    other(server)
            assert request.call_count == 1
            clock[0] += 2
            with pytest.raises(ServerNoAnswerError):
                call(server)
            assert request.call_count == 2
