"""EmbyServer's Media Preview Bridge calls: URLs, bodies and answer shapes."""

from __future__ import annotations

from unittest.mock import MagicMock, call, patch

import pytest
import requests

from media_preview_generator.servers import EmbyServer, JellyfinServer, ServerConfig, ServerType
from media_preview_generator.servers import emby as emby_module


@pytest.fixture(autouse=True)
def _fresh_catalog_cache():
    emby_module.clear_catalog_cache()
    yield
    emby_module.clear_catalog_cache()


def _server(cls=EmbyServer, stype=ServerType.EMBY):
    return cls(ServerConfig(id="e1", type=stype, name="Emby", enabled=True, url="http://emby:8096",
                            auth={"method": "api_key", "api_key": "k"}, libraries=[]))  # fmt: skip


def _resp(status=200, body=None):
    r = MagicMock(status_code=status)
    r.json.return_value = body
    return r


@pytest.mark.parametrize(("configured", "waited"), [(8, 8), (30, 10)])
@pytest.mark.parametrize("probe", ["get_plugin_names", "get_bridge_info", "get_bridge_markers_access"])
def test_a_probe_never_waits_longer_than_the_servers_timeout(probe, configured, waited):
    server = _server()
    server._config.timeout = configured
    with patch.object(server, "_request", return_value=_resp(404)) as req:
        getattr(server, probe)()
    assert req.call_args.kwargs["timeout"] == waited


class TestBridgeInfoShared:
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ({"Ok": True, "Version": "1.0.0.0", "Features": ["markers"]}, {"installed": True, "version": "1.0.0.0", "features": ["markers"]}),
            ({"ok": True, "version": "10.11.1.0", "features": ["trickplay", "markers"]}, {"installed": True, "version": "10.11.1.0", "features": ["trickplay", "markers"]}),
        ],
    )  # fmt: skip
    def test_ping_is_read_in_emby_and_jellyfin_casing(self, body, expected):
        server = _server()
        with patch.object(server, "_request", return_value=_resp(200, body)) as req:
            assert server.get_bridge_info() == expected
        assert req.call_args.args == ("GET", "/MediaPreviewBridge/Ping")

    @pytest.mark.parametrize(
        ("body", "status"),
        [({"Ok": True, "Version": "1.0.0.0", "Features": ["markers"]}, 200), (None, 404)],
        ids=["installed", "no-plugin"],
    )
    def test_the_cached_ping_asks_once_per_server(self, body, status, monkeypatch):
        # The markers reader asks per item when a store read fails; on a broken server that would be a ping each time.
        # The answer is only kept for a while, so a Bridge installed or updated later is noticed without a restart.
        now = [1_000.0]
        monkeypatch.setattr(emby_module, "_monotonic", lambda: now[0])
        server, other = _server(), _server()
        other._config = ServerConfig(id="e2", type=ServerType.EMBY, name="Emby 2", enabled=True,
                                     url="http://emby-2:8096", auth={}, libraries=[])  # fmt: skip
        expected = (
            {"installed": True, "version": "1.0.0.0", "features": ["markers"]}
            if status == 200
            else {"installed": False, "version": None, "features": []}
        )
        with patch.object(server, "_request", return_value=_resp(status, body)) as req:
            assert server.get_bridge_info_cached() == expected
            now[0] += emby_module.BRIDGE_PING_TTL_S - 1
            assert server.get_bridge_info_cached() == expected
        assert req.call_count == 1
        updated = _resp(200, {"Ok": True, "Version": "2.0.0.0", "Features": []})
        with patch.object(other, "_request", return_value=updated) as other_req:
            assert other.get_bridge_info_cached()["version"] == "2.0.0.0"  # another Emby, its own answer
        assert other_req.call_count == 1
        now[0] += 2
        with patch.object(server, "_request", return_value=updated) as again:
            assert server.get_bridge_info_cached() == {"installed": True, "version": "2.0.0.0", "features": []}
        assert again.call_count == 1

    def test_access_probe_uses_each_vendors_own_unused_id(self):
        emby, jellyfin = _server(), _server(JellyfinServer, ServerType.JELLYFIN)
        with patch.object(
            emby, "_request", return_value=_resp(200, {"Found": False, "Error": "item not found"})
        ) as req:
            assert emby.get_bridge_markers_access() == "ok"
        assert req.call_args.args == ("GET", "/MediaPreviewBridge/Markers/999999999999")
        with patch.object(jellyfin, "_request", return_value=_resp(404, {"error": "item not found"})) as req:
            assert jellyfin.get_bridge_markers_access() == "ok"
        assert req.call_args.args == ("GET", "/MediaPreviewBridge/Markers/ffffffffffffffffffffffffffffffff")

    @pytest.mark.parametrize(
        ("status", "access"), [(401, "unauthorized"), (403, "forbidden"), (404, None), (500, None)]
    )
    def test_emby_access_answers(self, status, access):
        server = _server()
        with patch.object(server, "_request", return_value=_resp(status, None)):
            assert server.get_bridge_markers_access() == access


class TestEmbyMarkers:
    def test_native_credits_end_and_in_flight_replacement_are_read(self):
        # Newer Bridge versions return the end boundary of both the stored and replacing marker sets.
        body = {
            "Found": True,
            "CreditsStartTicks": 1_000_000_000,
            "CreditsEndTicks": 1_200_000_000,
            "ReplacingCreditsStartTicks": 950_000_000,
            "ReplacingCreditsEndTicks": 1_180_000_000,
        }
        server = _server()
        with patch.object(server, "_request", return_value=_resp(200, body)):
            state = server.get_emby_marker_state("42")
        assert state["credits_start_ticks"] == 1_000_000_000
        assert state["credits_end_ticks"] == 1_200_000_000
        assert state["replacing_credits_start_ticks"] == 950_000_000
        assert state["replacing_credits_end_ticks"] == 1_180_000_000

    def test_native_credits_end_null_fields_are_preserved(self):
        # Emby may return explicit null fields; older Bridges omit these keys entirely.
        server = _server()
        with patch.object(
            server,
            "_request",
            return_value=_resp(200, {"Found": True, "CreditsEndTicks": None, "ReplacingCreditsEndTicks": None}),
        ):
            state = server.get_emby_marker_state("42")
        assert "credits_end_ticks" in state and state["credits_end_ticks"] is None
        assert "replacing_credits_end_ticks" in state and state["replacing_credits_end_ticks"] is None

    def test_state_is_read_from_the_plugin_answer(self):
        body = {"Id": "42", "Found": True, "Error": None, "IntroStartTicks": 100_000_000, "IntroEndTicks": 400_000_000,
                "CreditsStartTicks": None, "FileSize": 1234, "Stale": False, "Stored": 0,
                "ReplacingIntroStartTicks": 90_000_000, "ReplacingIntroEndTicks": 390_000_000}  # fmt: skip
        server = _server()
        with patch.object(server, "_request", return_value=_resp(200, body)) as req:
            state = server.get_emby_marker_state("42")
        assert req.call_args.args == ("GET", "/MediaPreviewBridge/Markers/42")
        # The set a write under way is replacing: rows of it can still be on the item, and they are ours too.
        assert state == {"intro_start_ticks": 100_000_000, "intro_end_ticks": 400_000_000,
                         "credits_start_ticks": None, "file_size": 1234, "stale": False,
                         "replacing_intro_start_ticks": 90_000_000, "replacing_intro_end_ticks": 390_000_000,
                         "replacing_credits_start_ticks": None}  # fmt: skip

    def test_fields_emby_leaves_out_read_as_none(self):
        # Emby omits null fields: an item with nothing stored answers only Id, Found, Stale and Stored.
        server = _server()
        with patch.object(server, "_request", return_value=_resp(200, {"Id": "42", "Found": True, "Stale": True})):
            state = server.get_emby_marker_state("42")
        assert state == {"intro_start_ticks": None, "intro_end_ticks": None, "credits_start_ticks": None,
                         "file_size": None, "stale": True, "replacing_intro_start_ticks": None,
                         "replacing_intro_end_ticks": None, "replacing_credits_start_ticks": None}  # fmt: skip

    @pytest.mark.parametrize(
        "answer",
        [
            _resp(200, {"Found": False, "Error": "item not found"}),
            _resp(500, {"Found": True, "Error": "couldn't read the item's markers (IOException)"}),
            # The plugin's failure answer keeps HTTP 200 when Emby gives it no response object to set 500 on.
            _resp(200, {"Found": True, "Error": "couldn't read the item's markers (IOException)"}),
            _resp(404, None),
            _resp(200, ["not", "an", "object"]),
        ],
    )
    def test_unknown_answers_read_as_none(self, answer):
        server = _server()
        with patch.object(server, "_request", return_value=answer):
            assert server.get_emby_marker_state("42") is None

    def test_transport_errors_read_as_none(self):
        server = _server()
        with patch.object(server, "_request", side_effect=requests.ConnectionError("down")):
            assert server.get_emby_marker_state("42") is None

    def test_no_markers_route_reads_as_nothing_stored_when_asked(self):
        # Emby's own 404 for a route no plugin serves (lab Emby 4.10): nothing there can be ours.
        server = _server()
        answer = _resp(404, None)
        answer.json.side_effect = ValueError("not JSON")
        with patch.object(server, "_request", return_value=answer) as req:
            state = server.get_emby_marker_state("42", missing_route_is_empty=True)
        assert req.call_args.args == ("GET", "/MediaPreviewBridge/Markers/42")
        assert state == emby_module.NOTHING_STORED

    @pytest.mark.parametrize(
        "answer",
        [
            _resp(200, {"Found": False, "Error": "item not found"}),
            _resp(500, {"Found": True, "Error": "couldn't read the item's markers (IOException)"}),
            _resp(200, {"Found": True, "Error": "couldn't read the item's markers (IOException)"}),
            # The route is there but for administrators only: what it stores can't be told.
            _resp(401, None),
            _resp(403, None),
        ],
        ids=["unknown-item", "store-error-500", "store-error-200", "no-token", "not-an-administrator"],
    )
    def test_the_plugin_s_own_failures_stay_unknown_with_a_missing_route_read_as_empty(self, answer):
        server = _server()
        with patch.object(server, "_request", return_value=answer):
            assert server.get_emby_marker_state("42", missing_route_is_empty=True) is None

    @pytest.mark.parametrize("replace_own", [True, False])
    def test_put_sends_the_pascal_case_body(self, replace_own):
        server = _server()
        with patch.object(server, "_request", return_value=_resp(200, {})) as req:
            server.put_emby_markers(
                "42", intro_start_ticks=1, intro_end_ticks=2, credits_start_ticks=None, file_size=9,
                replace_own=replace_own,
            )  # fmt: skip
        assert req.call_args.args == ("POST", "/MediaPreviewBridge/Markers/42")
        assert req.call_args.kwargs["json_body"] == {
            "IntroStartTicks": 1, "IntroEndTicks": 2, "CreditsStartTicks": None, "FileSize": 9, "ReplaceOwn": replace_own,
        }  # fmt: skip

    def test_put_includes_native_credits_end_when_supplied(self):
        server = _server()
        with patch.object(server, "_request", return_value=_resp(200, {})) as req:
            server.put_emby_markers(
                "42",
                intro_start_ticks=None,
                intro_end_ticks=None,
                credits_start_ticks=1_000_000_000,
                credits_end_ticks=1_200_000_000,
                file_size=123,
                replace_own=False,
            )
        assert req.call_args.args == ("POST", "/MediaPreviewBridge/Markers/42")
        assert req.call_args.kwargs["json_body"] == {
            "IntroStartTicks": None,
            "IntroEndTicks": None,
            "CreditsStartTicks": 1_000_000_000,
            "CreditsEndTicks": 1_200_000_000,
            "FileSize": 123,
            "ReplaceOwn": False,
        }

    def test_ids_are_quoted_into_the_url(self):
        server = _server()
        with patch.object(server, "_request", return_value=_resp(200, {})) as req:
            server.delete_emby_markers("../System/Restart")
        assert req.call_args.args == ("DELETE", "/MediaPreviewBridge/Markers/..%2FSystem%2FRestart")


# Emby 4.9 and 4.10 with an API key: item 53's own version, then another version of it (lab, 2026-09-15).
_GROUPED_ITEM = {
    "Id": "53",
    "Chapters": [
        {"StartPositionTicks": 0, "MarkerType": "Chapter", "Name": "Chapter 1"},
        {"StartPositionTicks": 100_000_000, "MarkerType": "IntroStart", "Name": "Intro"},
    ],
    "MediaSources": [
        {"Id": "mediasource_55", "ItemId": "55", "Path": "/media/S01E01 - Extended.webm"},
        {"Id": "mediasource_53", "ItemId": "53", "Path": "/media/S01E01.webm"},
        {"Id": "mediasource_x", "Path": ""},  # no file: left out
        {"Id": "mediasource_y", "Path": "/media/S01E01 - Copy.webm"},  # no ItemId
    ],
}


class TestChaptersAndVersions:
    @pytest.mark.parametrize("user_id", [None, "u1"], ids=["api-key", "per-user"])
    def test_one_read_answers_chapters_and_every_version_with_its_item(self, user_id):
        server = _server()
        server._config.auth["user_id"] = user_id
        answer = {"Items": [_GROUPED_ITEM]} if user_id is None else _GROUPED_ITEM
        with patch.object(server, "_request", return_value=_resp(200, answer)) as req:
            chapters, versions = server.get_chapters_and_versions("53")
        assert req.call_count == 1
        if user_id is None:
            assert req.call_args.args == ("GET", "/Items")
            assert req.call_args.kwargs["params"] == {
                "Ids": "53",
                "Fields": "Chapters,MediaSources,AlternateMediaSources",
            }
        else:
            assert req.call_args.args == ("GET", "/Users/u1/Items/53")
            assert req.call_args.kwargs["params"] == {"Fields": "Chapters,MediaSources,AlternateMediaSources"}
        assert chapters == [
            {"marker_type": "Chapter", "start_ms": 0, "name": "Chapter 1"},
            {"marker_type": "IntroStart", "start_ms": 10_000, "name": "Intro"},
        ]
        assert versions == [
            ("/media/S01E01 - Extended.webm", "55"),
            ("/media/S01E01.webm", "53"),
            ("/media/S01E01 - Copy.webm", None),
        ]

    def test_an_item_that_cant_be_read_is_none(self):
        server = _server()
        with patch.object(server, "_request", side_effect=requests.ConnectionError("down")):
            assert server.get_chapters_and_versions("53") is None


class TestCatalogCache:
    @staticmethod
    def _catalog(listed=True):
        return _resp(200, [{"Name": "Media Preview Bridge for Emby" if listed else "TimeMarkEdit"}])

    def test_the_answer_is_reused_for_an_hour_per_catalog_url(self, monkeypatch):
        now = [1_000.0]
        monkeypatch.setattr(emby_module, "_monotonic", lambda: now[0])
        server, other = _server(), _server()
        other._config = ServerConfig(id="e2", type=ServerType.EMBY, name="Emby 2", enabled=True,
                                     url="http://emby-2:8096/", auth={}, libraries=[])  # fmt: skip
        with patch.object(server, "_request", return_value=self._catalog(True)) as req:
            assert server.bridge_catalog_listed() is True
            now[0] += 3_599
            assert server.bridge_catalog_listed() is True
        assert req.call_count == 1
        with patch.object(other, "_request", return_value=self._catalog(False)) as other_req:
            assert other.bridge_catalog_listed() is False  # another Emby, another catalog URL
        assert other_req.call_count == 1
        with patch.object(server, "_request", return_value=self._catalog(False)) as req:
            now[0] += 2
            assert server.bridge_catalog_listed() is False  # an hour on: read again
        assert req.call_count == 1

    @pytest.mark.parametrize(("age_s", "answer"), [(3_601, True), (86_399, True), (86_401, None)])
    def test_a_failed_read_keeps_the_last_answer_for_a_day(self, monkeypatch, age_s, answer):
        now = [1_000.0]
        monkeypatch.setattr(emby_module, "_monotonic", lambda: now[0])
        server = _server()
        with patch.object(server, "_request", return_value=self._catalog(True)):
            assert server.bridge_catalog_listed() is True
        now[0] += age_s
        with patch.object(server, "_request", side_effect=requests.ConnectionError("catalog down")) as req:
            assert server.bridge_catalog_listed() is answer
        assert req.call_count == 1

    def test_a_failed_read_with_nothing_cached_is_unknown_and_not_cached(self):
        server = _server()
        with patch.object(server, "_request", return_value=_resp(500, None)):
            assert server.bridge_catalog_listed() is None
        with patch.object(server, "_request", return_value=self._catalog(True)) as req:
            assert server.bridge_catalog_listed() is True
        assert req.call_count == 1


class TestIntroSkipRegistration:
    @pytest.mark.parametrize("registered", [True, False])
    def test_reads_is_registered_from_the_dvr_registration(self, registered):
        server = _server()
        body = {"Name": "dvr", "IsTrial": False, "IsRegistered": registered}
        with patch.object(server, "_request", return_value=_resp(200, body)) as req:
            assert server.intro_skip_registered() is registered
        req.assert_called_once_with("GET", "/Registrations/dvr", timeout=emby_module.REGISTRATION_TIMEOUT_S)

    def test_the_answer_is_reused_for_an_hour_per_server_url(self, monkeypatch):
        now = [1_000.0]
        monkeypatch.setattr(emby_module, "_monotonic", lambda: now[0])
        server, other = _server(), _server()
        other._config = ServerConfig(id="e2", type=ServerType.EMBY, name="Emby 2", enabled=True,
                                     url="http://emby-2:8096/", auth={}, libraries=[])  # fmt: skip
        with patch.object(server, "_request", return_value=_resp(200, {"IsRegistered": False})) as req:
            assert server.intro_skip_registered() is False
            now[0] += 3_599
            assert server.intro_skip_registered() is False
        assert req.call_count == 1
        with patch.object(other, "_request", return_value=_resp(200, {"IsRegistered": True})) as other_req:
            assert other.intro_skip_registered() is True  # another Emby, another key
        assert other_req.call_count == 1
        with patch.object(server, "_request", return_value=_resp(200, {"IsRegistered": True})) as req:
            now[0] += 2
            assert server.intro_skip_registered() is True  # an hour on: read again (a key was added)
        assert req.call_count == 1

    @pytest.mark.parametrize(
        "answer",
        [
            requests.ConnectionError("down"),
            requests.Timeout("hung"),
            _resp(404, None),
            _resp(401, {"IsRegistered": False}),
            _resp(200, ["not", "an", "object"]),
            _resp(200, {"Name": "dvr"}),
            _resp(200, {"IsRegistered": "false"}),
        ],
        ids=["network", "timeout", "no-route", "unauthorized", "not-an-object", "no-field", "not-a-bool"],
    )
    def test_an_answer_that_cant_be_read_is_unknown_and_kept_for_five_minutes(self, monkeypatch, answer):
        now = [1_000.0]
        monkeypatch.setattr(emby_module, "_monotonic", lambda: now[0])
        server = _server()
        kwargs = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
        with patch.object(server, "_request", **kwargs) as req:
            assert server.intro_skip_registered() is None
            now[0] += emby_module.REGISTRATION_ERROR_TTL_S - 1
            assert server.intro_skip_registered() is None  # a hanging Emby isn't asked on every tab load
        assert req.call_count == 1
        now[0] += 2
        with patch.object(server, "_request", return_value=_resp(200, {"IsRegistered": False})) as req:
            assert server.intro_skip_registered() is False  # five minutes on: asked again
            now[0] += emby_module.REGISTRATION_TTL_S - 1
            assert server.intro_skip_registered() is False
        assert req.call_count == 1

    def test_a_failed_read_after_an_hour_replaces_the_answer_for_five_minutes(self, monkeypatch):
        now = [1_000.0]
        monkeypatch.setattr(emby_module, "_monotonic", lambda: now[0])
        server = _server()
        with patch.object(server, "_request", return_value=_resp(200, {"IsRegistered": False})):
            assert server.intro_skip_registered() is False
        now[0] += emby_module.REGISTRATION_TTL_S + 1
        with patch.object(server, "_request", side_effect=requests.Timeout("hung")) as req:
            assert server.intro_skip_registered() is None
            assert server.intro_skip_registered() is None
        assert req.call_count == 1

    def test_a_body_that_isnt_json_is_unknown(self):
        server = _server()
        bad = _resp(200)
        bad.json.side_effect = ValueError("not json")
        with patch.object(server, "_request", return_value=bad):
            assert server.intro_skip_registered() is None


class TestCatalogInstall:
    def test_not_in_the_catalog_says_install_by_hand(self):
        server = _server()
        with patch.object(server, "_request", return_value=_resp(200, [{"Name": "TimeMarkEdit"}])) as req:
            result = server.install_plugin()
        assert req.call_count == 1 and req.call_args.args == ("GET", "/Packages")
        assert result["ok"] is False and result["manual"] is True and "by hand" in result["error"]

    @pytest.mark.parametrize("answer", [_resp(500, None), _resp(200, {"Items": []})])
    def test_unreadable_catalog_is_an_error_not_a_manual_install(self, answer):
        server = _server()
        with patch.object(server, "_request", return_value=answer):
            result = server.install_plugin()
        assert result["ok"] is False and result["manual"] is False
        assert result["error"] == "Couldn't read Emby's plugin catalog"

    def test_listed_package_is_installed_and_emby_restarted(self):
        server = _server()
        answers = [_resp(200, [{"Name": "Media Preview Bridge for Emby"}]), _resp(204, None), _resp(204, None)]
        with patch.object(server, "_request", side_effect=answers) as req:
            result = server.install_plugin()
        assert [c.args for c in req.call_args_list] == [
            ("GET", "/Packages"),
            ("POST", "/Packages/Installed/Media%20Preview%20Bridge%20for%20Emby"),
            ("POST", "/System/Restart"),
        ]
        assert result["ok"] is True and result["manual"] is False
        assert [s["step"] for s in result["steps"]] == ["catalog", "queue_install", "restart"]

    def test_a_failed_install_step_stops_before_the_restart(self):
        server = _server()
        failing = _resp(500, None)
        failing.raise_for_status.side_effect = requests.HTTPError("500")
        answers = [_resp(200, [{"Name": "Media Preview Bridge for Emby"}]), failing]
        with patch.object(server, "_request", side_effect=answers) as req:
            result = server.install_plugin()
        assert req.call_count == 2
        assert result["ok"] is False and result["error"] == "queue_install failed: HTTPError"


_ID_LOOKUP_ANSWERS = [
    ("gone", _resp(200, {"Items": []}), True),
    ("there", _resp(200, {"Items": [{"Id": "55"}]}), False),
    ("error-answer", _resp(500, {"error": "boom"}), None),
    ("unreadable-answer", _resp(200, ["not", "an", "object"]), None),
    ("no-connection", requests.ConnectionError("down"), None),
]


class TestItemMissing:
    """Check servers tells a deleted item (drift to fix) apart from a read that failed (a warning)."""

    @pytest.mark.parametrize(
        ("cls", "stype", "answer", "missing"),
        [
            pytest.param(cls, stype, answer, missing, id=f"{stype.value}-{name}")
            for cls, stype in ((EmbyServer, ServerType.EMBY), (JellyfinServer, ServerType.JELLYFIN))
            for name, answer, missing in _ID_LOOKUP_ANSWERS
            # Jellyfin checks an empty answer again by id (the next test).
            if not (stype is ServerType.JELLYFIN and name == "gone")
        ],
    )
    def test_api_key_servers_look_the_id_up(self, cls, stype, answer, missing):
        server = _server(cls, stype)
        kwargs = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
        with patch.object(server, "_request", **kwargs) as req:
            assert server.item_missing("55") is missing
        assert req.call_args_list == [call("GET", "/Items", params={"Ids": "55"})]

    @pytest.mark.parametrize(
        ("segments_answer", "missing"),
        [
            (_resp(404, {"title": "Not Found", "status": 404}), True),
            # Jellyfin 12 leaves an alternate version (an item another item owns) out of /Items?Ids= (v12.0
            # BaseItemRepository.TranslateQuery.cs:806-814), but finds it by id: 12.0 served our segments
            # through /MediaSegments/<version id>. No cassette of that yet.
            (_resp(200, {"Items": []}), False),
            (_resp(500, None), None),
            (requests.Timeout("slow"), None),
        ],
        ids=["gone", "alternate-version", "error-answer", "no-answer"],
    )
    def test_jellyfin_checks_an_empty_id_lookup_by_id(self, segments_answer, missing):
        server = _server(JellyfinServer, ServerType.JELLYFIN)
        answers = {"/Items": _resp(200, {"Items": []}), "/MediaSegments/0bad%2F1": segments_answer}

        def answer(method, path, **_kwargs):
            got = answers[path]
            if isinstance(got, Exception):
                raise got
            return got

        with patch.object(server, "_request", side_effect=answer) as req:
            assert server.item_missing("0bad/1") is missing
        assert req.call_args_list == [
            call("GET", "/Items", params={"Ids": "0bad/1"}),
            call("GET", "/MediaSegments/0bad%2F1"),
        ]

    def test_jellyfin_with_a_user_asks_only_for_that_users_item(self):
        server = JellyfinServer(ServerConfig(id="j1", type=ServerType.JELLYFIN, name="JF", enabled=True,
                                             url="http://jf:8096", auth={"method": "password", "user_id": "u1"},
                                             libraries=[]))  # fmt: skip
        with patch.object(server, "_request", return_value=_resp(404, None)) as req:
            assert server.item_missing("55") is True
        assert req.call_args_list == [call("GET", "/Users/u1/Items/55")]

    @pytest.mark.parametrize(
        ("answer", "missing"),
        [(_resp(404, None), True), (_resp(200, {"Id": "55"}), False), (_resp(503, None), None),
         (requests.Timeout("slow"), None)],
        ids=["gone", "there", "unavailable", "timeout"],
    )  # fmt: skip
    def test_a_server_with_a_user_asks_for_that_users_item(self, answer, missing):
        server = EmbyServer(ServerConfig(id="e1", type=ServerType.EMBY, name="Emby", enabled=True,
                                         url="http://emby:8096", auth={"method": "api_key", "api_key": "k",
                                                                       "user_id": "u1"}, libraries=[]))  # fmt: skip
        kwargs = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
        with patch.object(server, "_request", **kwargs) as req:
            assert server.item_missing("5/5") is missing
        assert req.call_args.args == ("GET", "/Users/u1/Items/5%2F5")
