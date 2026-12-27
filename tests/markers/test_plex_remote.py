"""The Plex marker agent's wire protocol and the app's side of it.

The agent's own side (the node's Plex database role) lives in ``tests/nodes/test_plex_db_role.py``, including the two
containers' round trip.
"""

from __future__ import annotations

import io
import json
import os
import threading
import time
import tracemalloc
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from urllib3.exceptions import ProtocolError
from urllib3.response import HTTPResponse

from media_preview_generator.marker_types import FileLimits, Marker, MarkerType
from media_preview_generator.markers import settings as settings_mod
from media_preview_generator.markers.publishers.plex_db import PlexMarkerPublisher
from media_preview_generator.markers.settings import ServerMarkersSettings
from media_preview_generator.nodes.protocol import KIND_WRONG_NODE, NODE_UID_HEADER, RELAY_LINE_MAX
from media_preview_generator.plex_db import remote as remote_mod
from media_preview_generator.plex_db.database import LocalPlexDb, PlexDatabase
from media_preview_generator.plex_db.errors import (
    AgentUnreachableError,
    Capability,
    CapabilityReport,
    DatabaseBusyError,
    ItemNotFoundError,
    PublishError,
    raise_unless_ready,
)
from media_preview_generator.plex_db.plan import (
    ItemRead,
    ItemRecord,
    Part,
    RemoveOwnRequest,
    Shown,
    ShownAnswer,
    ShownAsk,
    ShownBatch,
    SiblingResult,
    SiblingState,
    WriteRequest,
    WriteResult,
)
from media_preview_generator.plex_db.remote import AgentError, RemotePlexDb, plex_database
from media_preview_generator.servers.base import ServerConfig, ServerType
from tests.nodes.recording import recording
from tests.nodes.slow_answers import answering_late, dripping_server, headers_dripping_server

T = MarkerType
TOKEN = "s3cret-key-nobody-should-see"
URL = "http://plex-host.lan:9494"
INTRO = Marker(T.INTRO, 11_000, 37_000, ("chapters",))
CREDITS = Marker(T.CREDITS, 1_299_000, 1_320_000, ("chapters", "user"), locked=True)
PART = Part(1, 1, "/plexmedia/tv/S01E01.mkv", '{"pv:intros":"x","url":"y"}', None)


FULL_PART = Part(1, 2, "/plexmedia/tv/S01E01.mkv", '{"url":"y"}', 42, 1_790_207_382, 1_129_000, 1_500_000_000)


def _records(value):
    """``value`` and every named tuple inside it."""
    if hasattr(value, "_field_defaults"):
        yield value
    if isinstance(value, tuple | list):
        for item in value:
            yield from _records(item)


def _deadline(seconds: float = 8.0) -> float:
    return time.monotonic() + seconds


class FakeResponse:
    """A streamed ``requests`` response: a payload that is an exception stands for a body that isn't JSON."""

    def __init__(self, status_code: int, payload: object, *, headers: dict | None = None, body: bytes | None = None):
        self.status_code = status_code
        self.headers = headers or {}
        self.closed = False
        if body is None:
            body = b"not json" if isinstance(payload, Exception) else json.dumps(payload).encode()
        self.body = body
        self.raw = HTTPResponse(body=io.BytesIO(body), preload_content=False)

    def unread(self) -> FakeResponse:
        """The same answer not yet read, for a test that shares one between cases: a body is read once."""
        return FakeResponse(self.status_code, None, headers=self.headers, body=self.body)

    def close(self) -> None:
        self.closed = True


class FakeSession:
    """A ``requests.Session`` that answers from a script and records what it was sent."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.calls: list[dict] = []

    def post(self, url, json=None, headers=None, timeout=None, **kwargs):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout, **kwargs})
        answer = self.answers.pop(0) if self.answers else FakeResponse(200, {})
        if isinstance(answer, Exception):
            raise answer
        return answer

    def get(self, url, headers=None, timeout=None, **kwargs):
        return self.post(url, headers=headers, timeout=timeout, **kwargs)


NO_PARTS = {"exists": True, "parts": [], "stale_types": [], "siblings": []}
WRITTEN = {
    "changed": True,
    "ours": [],
    "kept_types": [],
    "replaced_own": [],
    "replaced_stale": [],
    "siblings": [],
}


def _envelope(result: dict, *, version: str = "1.3.0", protocols=(1,)) -> FakeResponse:
    return FakeResponse(
        200, {"ok": True, "agent": {"version": version, "protocols": list(protocols)}, "result": result}
    )


def _refusal(error: dict, *, version: str = "1.3.0", protocols=(1,)) -> FakeResponse:
    return FakeResponse(409, {"ok": False, "agent": {"version": version, "protocols": list(protocols)}, "error": error})


def _remote(*answers) -> tuple[RemotePlexDb, FakeSession]:
    """A node that answered before (its version is known, so a request goes straight to its route)."""
    session = FakeSession(*answers)
    remote = RemotePlexDb(URL, TOKEN, session=session)
    remote._client.version = remote_mod.MIN_AGENT_VERSION
    return remote, session


class TestCodec:
    """Every payload the two sides exchange survives the round trip unchanged."""

    @pytest.mark.parametrize("marker", [INTRO, CREDITS, Marker(T.CREDITS, 0, 1, ())])
    def test_a_marker_round_trips(self, marker):
        assert remote_mod.marker_from_json(remote_mod.marker_to_json(marker)) == marker

    @pytest.mark.parametrize(
        "part",
        [PART, Part(3, 4, "/x.mkv", None, 42), Part(5, 6, "/y.mkv", "pv%3Aintros=%7B%7D", None)],
        ids=["json-extra", "optimized-copy", "url-form-extra"],
    )
    def test_a_part_round_trips(self, part):
        assert remote_mod.part_from_json(remote_mod.part_to_json(part)) == part

    @pytest.mark.parametrize(
        ("to_json", "from_json", "value"),
        [
            pytest.param(
                remote_mod.write_request_to_json,
                remote_mod.write_request_from_json,
                WriteRequest(
                    rating_key=7,
                    parts=[FULL_PART],
                    wanted=[INTRO, CREDITS],
                    prior=[INTRO],
                    duration_ms=1_320_000,
                    own_prior=[CREDITS],
                    calling_part_ids=(1, 2),
                    kept_types=frozenset({T.CREDITS}),
                    keep_plex=True,
                    limits=FileLimits(2_498_304, 1_500_000_000),
                    siblings=(SiblingState(8, [INTRO], frozenset({T.CREDITS})),),
                ),
                id="write-request",
            ),
            pytest.param(
                remote_mod.remove_request_to_json,
                remote_mod.remove_request_from_json,
                RemoveOwnRequest(7, [FULL_PART], frozenset({T.INTRO}), [CREDITS]),
                id="remove-request",
            ),
            pytest.param(
                remote_mod.write_result_to_json,
                remote_mod.write_result_from_json,
                WriteResult(
                    True,
                    [INTRO],
                    frozenset({T.INTRO}),
                    frozenset({T.CREDITS}),
                    frozenset({T.INTRO}),
                    (SiblingResult(8, True, [INTRO], frozenset({T.CREDITS})),),
                ),
                id="write-result",
            ),
            pytest.param(
                remote_mod.item_read_to_json,
                remote_mod.item_read_from_json,
                ItemRead(True, [FULL_PART], frozenset({T.INTRO}), (8, 9)),
                id="item-read",
            ),
            pytest.param(
                remote_mod.shown_ask_to_json,
                remote_mod.shown_ask_from_json,
                ShownAsk(7, [INTRO], frozenset({T.CREDITS}), ("/a.mkv",)),
                id="shown-ask",
            ),
            pytest.param(
                remote_mod.shown_batch_to_json,
                remote_mod.shown_batch_from_json,
                ShownBatch([ShownAnswer(Shown.OURS, ("/a.mkv",), (8,))], True),
                id="shown-batch",
            ),
            pytest.param(remote_mod.part_to_json, remote_mod.part_from_json, FULL_PART, id="part"),
        ],
    )
    def test_every_field_survives_the_round_trip(self, to_json, from_json, value):
        # A field with a default that the codec forgets arrives as that default, so none may hold its default here.
        for record in _records(value):
            for name, default in record._field_defaults.items():
                assert getattr(record, name) != default, f"give {type(record).__name__}.{name} a value"

        assert from_json(to_json(value)) == value

    def test_a_write_request_with_nothing_set_round_trips(self):
        request = WriteRequest(7, [], [], [], None, [], (), frozenset(), False)
        assert remote_mod.write_request_from_json(remote_mod.write_request_to_json(request)) == request

    def test_the_files_limits_travel_with_a_write(self):
        # The agent runs "Keep Plex's": a kept Plex marker must fit the same limits the app checks.
        request = WriteRequest(
            7, [PART], [INTRO], [], 2_498_304, [], (1,), frozenset(), True, FileLimits(2_498_304, 1_500_000_000)
        )

        body = remote_mod.write_request_to_json(request)

        assert body["limits"] == {"duration_ms": 2_498_304, "size": 1_500_000_000}
        assert remote_mod.write_request_from_json(body) == request

    def test_limits_from_an_older_app_have_no_size(self):
        assert remote_mod._limits_from_json({"duration_ms": 5}) == FileLimits(5, None)

    def test_a_write_from_an_app_without_limits_checks_nothing(self):
        body = remote_mod.write_request_to_json(WriteRequest(7, [PART], [INTRO], [], 1, [], (1,), frozenset(), True))
        body.pop("limits", None)
        assert remote_mod.write_request_from_json(body).limits is None

    @pytest.mark.parametrize(
        "limits",
        ["text", {"duration_ms": "1"}, {}, {"duration_ms": True}],
        ids=["not-an-object", "text-number", "no-duration", "bool-for-int"],
    )
    def test_limits_that_arent_limits_are_refused(self, limits):
        body = remote_mod.write_request_to_json(WriteRequest(7, [PART], [INTRO], [], 1, [], (1,), frozenset(), True))
        with pytest.raises(ValueError):
            remote_mod.write_request_from_json({**body, "limits": limits})

    @pytest.mark.parametrize("stale", [frozenset(), frozenset({T.INTRO}), frozenset({T.INTRO, T.CREDITS})])
    def test_an_item_reads_stale_types_and_file_times(self, stale):
        item = ItemRead(True, [PART._replace(updated_at=1_790_207_382)], stale, ())
        body = remote_mod.item_read_to_json(item)
        assert body["stale_types"] == sorted(t.value for t in stale)
        assert body["parts"][0]["updated_at"] == 1_790_207_382
        assert remote_mod.item_read_from_json(body) == item

    @pytest.mark.parametrize("updated_at", ["2026-09-23", True, 1.5, {}], ids=["text", "bool", "float", "object"])
    def test_a_file_time_that_isnt_a_number_reads_as_unknown(self, updated_at):
        body = remote_mod.part_to_json(PART)
        body["updated_at"] = updated_at
        assert remote_mod.part_from_json(body).updated_at is None

    def test_a_write_result_says_which_stale_types_it_replaced(self):
        result = WriteResult(True, [INTRO], frozenset(), frozenset(), frozenset({T.INTRO}))
        body = remote_mod.write_result_to_json(result)
        assert body["replaced_stale"] == ["intro"]
        assert remote_mod.write_result_from_json(body) == result

    @pytest.mark.parametrize("missing", ["parts", "stale_types", "siblings"])
    def test_an_answer_that_leaves_something_out_isnt_an_item(self, missing):
        body = remote_mod.item_read_to_json(ItemRead(True, [PART], frozenset({T.INTRO}), ()))
        body.pop(missing)
        with pytest.raises(ValueError):
            remote_mod.item_read_from_json(body)

    @pytest.mark.parametrize("files", [None, (), ("/a.mkv", "/b.mkv")], ids=["not-recorded", "empty", "two"])
    def test_a_read_back_ask_round_trips(self, files):
        ask = ShownAsk(7, [INTRO], frozenset({T.CREDITS}), files)
        assert remote_mod.shown_ask_from_json(remote_mod.shown_ask_to_json(ask)) == ask

    def test_the_records_of_the_items_sharing_its_file_travel_with_a_write(self):
        request = WriteRequest(
            7, [PART], [INTRO], [], 1, [], (1,), frozenset(), True,
            siblings=(SiblingState(8, [INTRO], frozenset({T.CREDITS})), SiblingState(9, [], frozenset())),
        )  # fmt: skip
        body = remote_mod.write_request_to_json(request)
        assert body["siblings"][0] == {"rating_key": 8, "prior": [remote_mod.marker_to_json(INTRO)],
                                       "kept_types": ["credits"]}  # fmt: skip
        assert remote_mod.write_request_from_json(body) == request
        body.pop("siblings")  # an app older than this field
        assert remote_mod.write_request_from_json(body).siblings == ()

    def test_a_write_result_says_what_each_item_sharing_its_file_was_left_with(self):
        result = WriteResult(
            True, [INTRO], frozenset(), frozenset(),
            siblings=(SiblingResult(8, True, [INTRO], frozenset()), SiblingResult(9, False, [], frozenset({T.INTRO}))),
        )  # fmt: skip
        body = remote_mod.write_result_to_json(result)
        assert remote_mod.write_result_from_json(body) == result

    def test_an_item_read_names_the_items_sharing_its_file(self):
        item = ItemRead(True, [PART], frozenset(), (8, 9))
        body = remote_mod.item_read_to_json(item)
        assert body["siblings"] == [8, 9]
        assert remote_mod.item_read_from_json(body) == item

    def test_a_read_back_answer_names_the_items_sharing_its_file(self):
        batch = ShownBatch([ShownAnswer(Shown.OURS, ("/a.mkv",), (8,)), ShownAnswer(None, ())], False)
        body = remote_mod.shown_batch_to_json(batch)
        assert remote_mod.shown_batch_from_json(body) == batch

    @pytest.mark.parametrize("siblings", ["8", [{"rating_key": "x", "prior": []}], [{"prior": []}]])
    def test_sibling_records_that_arent_records_are_refused(self, siblings):
        body = remote_mod.write_request_to_json(WriteRequest(7, [PART], [INTRO], [], 1, [], (1,), frozenset(), True))
        with pytest.raises(ValueError):
            remote_mod.write_request_from_json({**body, "siblings": siblings})

    @pytest.mark.parametrize("shown", list(Shown) + [None])
    def test_a_read_back_batch_round_trips_every_answer(self, shown):
        batch = ShownBatch([ShownAnswer(shown, ("/a.mkv",)), ShownAnswer(None, ())], True)
        assert remote_mod.shown_batch_from_json(remote_mod.shown_batch_to_json(batch)) == batch

    @pytest.mark.parametrize("state", list(Capability))
    def test_a_capability_report_round_trips_every_state(self, state):
        report = CapabilityReport(state, "message", {"db_path": "/p/db", "lock_holder": True})
        assert remote_mod.report_from_json(remote_mod.report_to_json(report)) == report

    @pytest.mark.parametrize(
        ("error", "kind", "state"),
        [
            (PublishError("busy", state=Capability.UNREACHABLE), PublishError, Capability.UNREACHABLE),
            (ItemNotFoundError("gone"), ItemNotFoundError, None),
            (
                PublishError("odd schema", state=Capability.UNSUPPORTED_SCHEMA),
                PublishError,
                Capability.UNSUPPORTED_SCHEMA,
            ),
            (PublishError("no state"), PublishError, None),
            # The agent's write gave up on Plex's busy database: the app's job retries it minutes later.
            (
                DatabaseBusyError("Plex's database was busy (held by another program) for 121 s; trying again on the next job",
                                  state=Capability.UNREACHABLE),
                DatabaseBusyError,
                Capability.UNREACHABLE,
            ),
        ],
        ids=["publish-with-state", "item-not-found", "schema", "stateless", "plex-db-busy"],
    )  # fmt: skip
    def test_a_refusal_comes_back_as_the_very_same_exception(self, error, kind, state):
        rebuilt = remote_mod.error_from_json(remote_mod.error_to_json(error))
        assert type(rebuilt) is kind
        assert str(rebuilt) == str(error)
        assert rebuilt.state is state

    @pytest.mark.parametrize(
        "raw",
        [None, "text", {"type": "nope", "start_ms": 1, "end_ms": 2}, {"type": "intro", "start_ms": "1", "end_ms": 2},
         {"type": "intro", "start_ms": True, "end_ms": 2}],
        ids=["none", "text", "unknown-type", "text-number", "bool-for-int"],
    )  # fmt: skip
    def test_a_marker_that_isnt_one_is_refused(self, raw):
        with pytest.raises(ValueError):
            remote_mod.marker_from_json(raw)

    @pytest.mark.parametrize("raw", [None, [], {"rating_key": 7}, {"rating_key": "7", "parts": [], "wanted": []}])
    def test_a_write_request_that_isnt_one_is_refused(self, raw):
        with pytest.raises(ValueError):
            remote_mod.write_request_from_json(raw)


def _every_refusal() -> list[PublishError]:
    from media_preview_generator.plex_db.errors import ChapterCode, ChapterError, NotAnalysedError, SourceChangedError

    state = Capability.UNREACHABLE
    return [
        SourceChangedError("the file changed", state=state),
        NotAnalysedError("an extra", plex_type=12, state=state),
        ChapterError("no chapters", code=ChapterCode.UNSUPPORTED, state=state),
        ItemNotFoundError("gone", state=state),
        DatabaseBusyError("busy", state=state),
        remote_mod.NodeFullError("full", state=state),
    ]


@pytest.mark.parametrize("error", _every_refusal(), ids=lambda error: type(error).__name__)
def test_every_kind_of_refusal_keeps_its_type_and_fields_over_the_wire(error):
    wire = json.loads(json.dumps(remote_mod.error_to_json(error)))
    rebuilt = remote_mod.error_from_json(wire)
    assert type(rebuilt) is type(error)
    assert (str(rebuilt), vars(rebuilt)) == (str(error), vars(error))


def test_the_wire_table_has_no_refusal_the_round_trip_misses():
    tested = {type(error) for error in _every_refusal()}
    assert {cls for cls, _name, _fields in remote_mod._error_kinds()} <= tested


@pytest.mark.parametrize("plex_type", [None, "12", True], ids=["missing", "text", "bool"])
def test_a_not_analysed_refusal_without_a_whole_number_type_is_a_plain_one(plex_type):
    rebuilt = remote_mod.error_from_json({"kind": "not_analysed", "plex_type": plex_type, "message": "an extra"})
    assert type(rebuilt) is PublishError


def test_a_saved_server_type_in_any_case_names_its_node(monkeypatch):
    agent = {"enabled": True, "node_id": "n1"}
    plex = {"db_write_confirmed_at": "2026-01-01", "on_plex_redetect": "restore", "agent": agent}
    entry = {"id": "p1", "type": " Plex ", "markers": {"enabled": True, "library_ids": None, "plex": plex}}
    settings = {"media_servers": [entry], "nodes": []}
    monkeypatch.setattr(
        "media_preview_generator.web.settings_manager.get_settings_manager",
        lambda *_a: SimpleNamespace(get=lambda key, default=None: settings.get(key, default)),
    )
    assert settings_mod.saved_server_node_id("p1") == "n1"


class TestOneClientForAJobsThreads:
    """Loudness and voice activity jobs call one client from many threads."""

    def test_an_answer_that_isnt_the_nodes_keeps_what_the_node_last_said(self):
        node = _envelope({}, version="1.3.0")
        remote, session = _remote(
            FakeResponse(200, {**json.loads(node.body), "agent": {"version": "1.3.0", "capabilities": ["x_v1"]}}),
            FakeResponse(502, {}),
        )
        remote._client.ping(timeout=1)
        with pytest.raises(AgentError):
            remote._client.ping(timeout=1)
        assert remote.can("x_v1")
        assert remote._client.version == "1.3.0" and len(session.calls) == 2

    def test_a_request_never_sends_one_addresss_key_to_another(self, monkeypatch):
        remote, session = _remote(_envelope({}))
        client = remote._client

        real_monotonic = time.monotonic

        def edited_meanwhile() -> float:
            client._set_address("http://new:9494", "new-key")
            return real_monotonic()

        monkeypatch.setattr(remote_mod, "time", SimpleNamespace(monotonic=edited_meanwhile))
        client.ping(timeout=1)

        sent = session.calls[0]
        assert (sent["url"], sent["headers"]["Authorization"]) == (f"{URL}/v1/ping", f"Bearer {TOKEN}")

    def test_each_thread_has_its_own_session(self, monkeypatch):
        sessions: list[tuple[FakeSession, int]] = []

        def session_for_this_thread() -> FakeSession:
            session = FakeSession(_envelope({}), _envelope({}))
            sessions.append((session, threading.get_ident()))
            return session

        monkeypatch.setattr(remote_mod, "new_session", session_for_this_thread)
        client = remote_mod.AgentClient(URL, TOKEN)
        client.ping(timeout=1)
        client.ping(timeout=1)
        other = threading.Thread(target=client.ping, kwargs={"timeout": 1})
        other.start()
        other.join(5)

        assert [len(session.calls) for session, _ in sessions] == [2, 1]
        assert len({thread for _, thread in sessions}) == 2


class TestVersionSkew:
    """An agent and an app that don't match refuse each other by name, and never write."""

    @pytest.mark.parametrize(
        ("version", "too_old"),
        [
            ("0.9.0", True),
            ("1.2.3", True),
            ("1.3.0", False),
            ("1.3.1", False),
            ("2.0.0", False),
            ("", False),
            ("dev", False),
            # A digit to str.isdigit() that int() refuses, and a number past int()'s digit limit: unreadable.
            ("0.²", False),
            ("0." + "9" * 5000, False),
        ],
        ids=lambda v: repr(v)[:12],
    )
    def test_only_a_lower_readable_version_counts_as_too_old(self, version, too_old):
        assert remote_mod.agent_too_old(version) is too_old

    @pytest.mark.parametrize(
        ("version", "needed", "older"),
        [
            # A :dev image (setuptools-scm: 3 commits after 5.1.0, heading for 5.1.1) and a local build.
            ("4.4.3.dev5", "9.9.0", True),
            ("9.9.0", "4.4.3.dev5", False),
            ("5.1.0", "5.1.1.dev3", True),
            ("5.1.1.dev3", "5.1.0", False),
            ("5.1.1.dev3+g1234abc", "5.1.0", False),
            # A dev build of a release comes before that release, and two of them order by their dev number.
            ("5.1.1.dev3", "5.1.1", True),
            ("5.1.1", "5.1.1.dev3", False),
            ("5.1.1.dev3", "5.1.1.dev5", True),
            ("5.1.1.dev5", "5.1.1.dev3", False),
            ("5.1.1.dev3", "5.1.1.dev3", False),
            ("5.1.1rc1", "5.1.1", True),
            ("5.1.1rc1", "5.1.0", False),
            ("5.1.0+local", "5.1.0", False),
            ("dev", "5.1.0", False),
            ("5.1.0", "dev", False),
        ],
    )
    def test_a_dev_or_local_build_is_ordered_by_its_release(self, version, needed, older):
        assert remote_mod.agent_older_than(version, needed) is older

    def test_an_agent_ahead_of_this_app_says_to_update_the_app(self):
        remote, _ = _remote(FakeResponse(409, {"agent": {"version": "2.0.0", "protocols": [2]}, "error": {}}))
        with pytest.raises(AgentError) as ei:
            remote.read_item(7, deadline=_deadline())
        message = str(ei.value)
        assert "2.0.0" in message and "protocol 2" in message and f"speaks {remote_mod.AGENT_PROTOCOL}" in message
        assert "Update this app" in message and "Update the node" not in message
        assert ei.value.state is Capability.AGENT_UNAVAILABLE

    @pytest.mark.parametrize(
        ("version", "protocols"),
        # An agent that names no protocols at all is given the benefit of the doubt (its own answer decides), so
        # there is no skew refusal to word in that case.
        [("2.0.0", [2]), ("", [2]), ("dev", [2])],
        ids=["newer", "no-version", "unreadable-version"],
    )
    def test_an_agent_that_isnt_provably_old_never_says_update_the_node(self, version, protocols):
        # Telling the user to update a node that has moved PAST this app sends them in a circle.
        remote, _ = _remote(FakeResponse(409, {"agent": {"version": version, "protocols": protocols}, "error": {}}))
        with pytest.raises(AgentError) as ei:
            remote.read_item(7, deadline=_deadline())
        assert "Update the node" not in str(ei.value)
        assert "Update this app" in str(ei.value)

    def test_an_agent_behind_this_app_says_to_update_the_node(self):
        remote, _ = _remote(FakeResponse(409, {"agent": {"version": "0.3.0", "protocols": [1]}, "error": {}}))
        with pytest.raises(AgentError) as ei:
            remote.read_item(7, deadline=_deadline())
        assert "0.3.0" in str(ei.value) and remote_mod.MIN_AGENT_VERSION in str(ei.value)
        assert "Update the node." in str(ei.value)

    def test_an_agent_older_than_this_app_is_refused_even_when_it_answers(self):
        remote, _ = _remote(_envelope({"item": NO_PARTS}, version="0.3.0"))
        with pytest.raises(AgentError) as ei:
            remote.read_item(7, deadline=_deadline())
        assert "0.3.0" in str(ei.value) and remote_mod.MIN_AGENT_VERSION in str(ei.value)

    def test_every_request_says_which_protocol_it_speaks(self):
        remote, session = _remote(_envelope({"item": NO_PARTS}))
        remote.read_item(7, deadline=_deadline())
        assert session.calls[0]["headers"][remote_mod.PROTOCOL_HEADER] == str(remote_mod.AGENT_PROTOCOL)

    def test_a_skewed_agent_reads_as_a_capability_problem_not_a_crash(self):
        remote, _ = _remote(FakeResponse(409, {"agent": {"version": "0.1.0", "protocols": [1]}, "error": {}}))
        report = remote.file_checks(deadline=_deadline())
        assert report.state is Capability.AGENT_UNAVAILABLE
        assert report.details["agent"]["state"] == "incompatible"


_CAPABILITIES = ["loudness_v1", "library_health_v1"]
_WRITE = WriteRequest(7, [PART], [INTRO], [], 1, [], (1,), frozenset(), False)
_REMOVE = RemoveOwnRequest(7, [PART], frozenset({T.INTRO}), None)


class TestANodeTooOldIsSentNothing:
    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(lambda r: r.write_item(_WRITE, deadline=_deadline()), id="write"),
            pytest.param(lambda r: r.remove_own_rows(_REMOVE, deadline=_deadline()), id="remove-own"),
            pytest.param(lambda r: r.loudness("write", {}, deadline=_deadline()), id="loudness"),
            pytest.param(lambda r: r.voice("write", {}, deadline=_deadline()), id="voice"),
            pytest.param(lambda r: _library_health_rows(r), id="library-health"),
        ],
    )
    def test_only_the_ping_goes_out_and_it_says_to_update_the_node(self, call):
        session = FakeSession(_envelope({}, version="1.2.3"), _envelope({}, version="1.2.3"))
        remote = RemotePlexDb(URL, TOKEN, session=session)

        for _ in range(2):
            with pytest.raises(AgentError) as ei:
                call(remote)
            assert str(ei.value).endswith("is version 1.2.3; this app needs 1.3.0 or newer. Update the node.")

        assert [c["url"] for c in session.calls] == [f"{URL}/v1/ping"] * 2

    def test_a_node_not_heard_from_yet_is_asked_once_and_then_takes_requests(self):
        session = FakeSession(_envelope({}), _envelope({"exists": True}), _envelope({"exists": False}))
        remote = RemotePlexDb(URL, TOKEN, session=session)

        assert remote.item_exists(7, deadline=_deadline()) is True
        assert remote.item_exists(8, deadline=_deadline()) is False
        assert [c["url"].removeprefix(URL) for c in session.calls] == ["/v1/ping", "/v1/item/exists", "/v1/item/exists"]


def _answer_of(size: int, result: dict) -> FakeResponse:
    """An agent's answer with ``result``, exactly ``size`` bytes long (padded with whitespace, which JSON allows)."""
    agent = {"version": "1.3.0", "protocols": [1], "capabilities": _CAPABILITIES}
    body = json.dumps({"ok": True, "agent": agent, "result": result}).encode()
    return FakeResponse(200, {}, body=body + b" " * (size - len(body)))


def _answering(answer: FakeResponse) -> RemotePlexDb:
    """A node that answered before (its capabilities are known, so a request goes straight to its route)."""
    remote, _ = _remote(answer)
    remote._client.capabilities = list(_CAPABILITIES)
    return remote


def _outcome(call, remote: RemotePlexDb) -> str:
    """What the call said: the refusal it raised, or the message of the report it returned."""
    try:
        answer = call(remote)
    except PublishError as exc:
        return str(exc)
    return str(getattr(answer, "message", ""))


def _library_health_rows(remote: RemotePlexDb) -> dict:
    return remote.library_health_rows([1], want_markers=False, want_chapters=False, deadline=_deadline())


def test_what_a_node_can_do_goes_by_its_last_answer():
    remote = _answering(_answer_of(0, {"capability": "library_health_v1", "rows": {"parts": []}}))
    remote._client.capabilities = ["library_health_v1", "gone_since"]

    _library_health_rows(remote)

    assert remote.can("loudness_v1")
    assert not remote.can("gone_since")


_REPORT = {"report": {"state": "ready", "message": "", "details": {}}}
_SMALL_ANSWER_CALLS = [
    pytest.param(lambda r: r.read_item(7, deadline=_deadline()), {"item": NO_PARTS}, id="read"),
    pytest.param(
        lambda r: r.write_item(
            WriteRequest(7, [PART], [INTRO], [], 1, [], (1,), frozenset(), False), deadline=_deadline()
        ),
        {"write": WRITTEN},
        id="write",
    ),
    pytest.param(lambda r: r.item_exists(7, deadline=_deadline()), {"exists": True}, id="exists"),
    pytest.param(
        lambda r: r.loudness("streams", {}, deadline=_deadline()),
        {"capability": "loudness_v1"},
        id="loudness",
    ),
    pytest.param(lambda r: r.node_machine_identifier(), {"machine_identifier": "m1"}, id="ping"),
    pytest.param(lambda r: r.file_checks(deadline=_deadline()), _REPORT, id="file-checks"),
    pytest.param(lambda r: r.db_checks(deadline=_deadline()), _REPORT, id="db-checks"),
]


class TestVoiceAndLoudnessShareTheirCall:
    def test_loudness_call_unchanged(self):
        remote, session = _remote(_answer_of(1000, {"capability": "loudness_v1", "streams": []}))
        remote._client.capabilities = ["loudness_v1"]
        result = remote.loudness("streams", {"plex_paths": ["/a"], "pms_version": "1.43.4.1-x"}, deadline=_deadline())
        assert result["streams"] == []
        call = session.calls[0]
        assert call["url"] == f"{URL}/v1/loudness/streams"
        assert call["json"]["plex_paths"] == ["/a"] and 0 < call["json"]["deadline_s"] <= 10

    def test_a_loudness_answer_without_its_capability_is_unreadable(self):
        remote, _ = _remote(_answer_of(1000, {"capability": "voice_v1"}))
        remote._client.capabilities = ["loudness_v1"]
        with pytest.raises(PublishError, match="sent an answer this app can't read"):
            remote.loudness("streams", {}, deadline=_deadline())

    def test_voice_goes_to_its_own_route_and_capability(self):
        remote, session = _remote(_answer_of(1000, {"capability": "voice_v1", "part_ids": []}))
        remote._client.capabilities = ["voice_v1"]
        assert remote.voice("blob_ids", {}, deadline=_deadline())["part_ids"] == []
        assert session.calls[0]["url"] == f"{URL}/v1/voice/blob_ids"


class TestANodesFailureRaisesWhatALocalDatabaseDoes:
    """Whatever goes wrong, the app sees the same exception shape it sees from a local database."""

    def test_a_refusal_from_the_agent_is_raised_unchanged(self):
        remote, _ = _remote(
            _refusal({"kind": "publish", "message": "Plex is busy writing its database", "state": "unreachable"})
        )
        with pytest.raises(PublishError) as ei:
            remote.write_item(
                WriteRequest(7, [PART], [INTRO], [], 1, [], (1,), frozenset(), False), deadline=_deadline()
            )
        assert str(ei.value) == "Plex is busy writing its database"
        assert ei.value.state is Capability.UNREACHABLE and type(ei.value) is PublishError

    @pytest.mark.parametrize(
        ("call", "says"),
        [
            (lambda r: r.read_item(7, deadline=_deadline()), "Markers wait here until it answers again"),
            (
                lambda r: r.loudness("streams", {}, deadline=_deadline()),
                "Loudness waits until it answers again",
            ),
            (
                lambda r: r.library_health_rows([1], want_markers=True, want_chapters=False, deadline=_deadline()),
                "Library Health counts these once it answers again",
            ),
        ],
        ids=["markers", "loudness", "library-health"],
    )
    def test_a_node_that_does_not_answer_is_worded_for_the_feature_that_asked(self, call, says):
        remote, _ = _remote(requests.ConnectionError("connection refused"))
        # The node answered earlier, so each request goes straight to its route.
        remote._client.capabilities = ["loudness_v1", "library_health_v1"]
        with pytest.raises(remote_mod.AgentUnreachableError) as ei:
            call(remote)
        assert ei.value.state is Capability.AGENT_UNAVAILABLE
        assert str(ei.value).startswith(f"Can't reach the Plex database node at {URL} (ConnectionError). {says}")

    def test_an_item_the_agent_cant_find_stays_an_item_not_found(self):
        remote, _ = _remote(_refusal({"kind": "item_not_found", "message": "Plex item 7 not found", "state": None}))
        with pytest.raises(ItemNotFoundError):
            remote.read_item(7, deadline=_deadline())

    def test_an_unreachable_agent_is_a_capability_answer_with_the_wait_here_wording(self):
        remote, _ = _remote(requests.ConnectionError("connection refused"))
        remote._client.version = ""  # not heard from yet
        report = remote.file_checks(deadline=_deadline())
        assert report.state is Capability.AGENT_UNAVAILABLE
        assert "Can't reach the Plex database node" in report.message and "nothing is lost" in report.message
        assert report.details["agent"] == {
            "url": URL,
            "name": "",
            "version": "",
            "state": "unreachable",
            "machine_identifier": "",
        }
        # A write that starts with this check waits for the node too, instead of failing.
        with pytest.raises(AgentUnreachableError, match="Can't reach the Plex database node"):
            raise_unless_ready(report)

    def test_an_agent_that_goes_away_mid_publish_fails_the_write_and_says_so(self):
        remote, _ = _remote(requests.ReadTimeout("timed out"))
        with pytest.raises(AgentError) as ei:
            remote.write_item(
                WriteRequest(7, [PART], [INTRO], [], 1, [], (1,), frozenset(), False), deadline=_deadline()
            )
        assert ei.value.state is Capability.AGENT_UNAVAILABLE and URL in str(ei.value)

    def test_a_node_asking_this_apps_address_to_wait_is_a_wait_not_a_refused_key(self):
        remote, _ = _remote(FakeResponse(429, {"ok": False, "error": {"kind": "rate_limited"}}))
        with pytest.raises(remote_mod.AgentUnreachableError) as ei:
            remote.read_item(7, deadline=_deadline())
        assert "too many wrong keys" in str(ei.value) and "Markers wait here until it answers again" in str(ei.value)
        assert remote._client.state == "unreachable"

    def test_a_wrong_key_is_refused_and_named(self):
        remote, _ = _remote(FakeResponse(401, {"agent": {"version": "1.0.0", "protocols": [1]}, "error": {}}))
        report = remote.file_checks(deadline=_deadline())
        assert report.details["agent"]["state"] == "rejected"
        assert "refused this app's key" in report.message

    @pytest.mark.parametrize(
        "answer",
        [FakeResponse(500, {}), FakeResponse(200, {"ok": True}), FakeResponse(200, ValueError("not json")),
         FakeResponse(200, [1, 2]),
         # Deeper than Python's JSON parser goes: RecursionError, not ValueError.
         FakeResponse(200, {}, body=b"[" * 200_000 + b"]" * 200_000)],
        ids=["server-error", "no-result", "not-json", "not-an-object", "nested-too-deep"],
    )  # fmt: skip
    def test_an_answer_this_app_cant_read_never_looks_like_success(self, answer):
        remote, _ = _remote(answer)
        with pytest.raises(PublishError):
            remote.read_item(7, deadline=_deadline())

    @pytest.mark.parametrize(
        "answer",
        [requests.ConnectionError("refused"), FakeResponse(401, {}), FakeResponse(500, {}),
         _refusal({"kind": "publish", "message": "busy", "state": "unreachable"})],
        ids=["unreachable", "wrong-key", "server-error", "refusal"],
    )  # fmt: skip
    def test_the_shared_key_is_never_in_an_error_message(self, answer):
        remote, _ = _remote(answer)
        with pytest.raises(PublishError) as ei:
            remote.read_item(7, deadline=_deadline())
        assert TOKEN not in str(ei.value)

    def test_the_key_goes_in_the_header_and_never_in_the_body(self):
        remote, session = _remote(_envelope({"item": NO_PARTS}))
        remote.read_item(7, deadline=_deadline())
        call = session.calls[0]
        assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"
        assert TOKEN not in str(call["json"])

    def test_no_address_is_a_refusal_rather_than_a_request(self):
        session = FakeSession()
        remote = RemotePlexDb("", TOKEN, session=session)
        report = remote.file_checks(deadline=_deadline())
        assert session.calls == []
        assert report.message == remote_mod.NO_NODE_REFUSAL.message
        assert report.details["node_refused"] is True
        assert report.state is Capability.AGENT_UNAVAILABLE

    def test_a_redirect_is_never_followed_and_says_so(self):
        moved = FakeResponse(307, {}, headers={"Location": "http://elsewhere.example/v1/item/write"})
        remote, session = _remote(moved)
        with pytest.raises(AgentError, match="redirect") as ei:
            remote.read_item(7, deadline=_deadline())
        assert ei.value.state is Capability.AGENT_UNAVAILABLE
        assert session.calls[0]["allow_redirects"] is False and moved.closed

    def test_a_compressed_answer_is_refused_unread(self):
        # requests would inflate it: a megabyte on the wire can become gigabytes here.
        bomb = FakeResponse(200, {}, headers={"Content-Encoding": "gzip"}, body=b"\x1f\x8b" + b"\0" * 64)
        remote, session = _remote(bomb)
        with pytest.raises(AgentError, match="compressed"):
            remote.read_item(7, deadline=_deadline())
        assert session.calls[0]["headers"]["Accept-Encoding"] == "identity" and session.calls[0]["stream"] is True

    @pytest.mark.parametrize(("call", "result"), _SMALL_ANSWER_CALLS)
    def test_every_answer_but_library_health_rows_is_refused_past_1_mb(self, call, result):
        # JSON parses into ~25x its size: one 512 MB cap for every answer let any of them cost the app gigabytes.
        assert _outcome(call, _answering(_answer_of(1024 * 1024, result))) == ""  # read, and no refusal
        big = _answer_of(1024 * 1024 + 1, result)
        assert "too large" in _outcome(call, _answering(big))
        assert big.closed

    def test_library_health_rows_read_past_1_mb_up_to_their_own_cap(self, monkeypatch):
        monkeypatch.setattr(remote_mod, "MAX_ANSWER_BYTES", 2 * 1024 * 1024)
        rows = {"capability": "library_health_v1", "rows": {"parts": []}}
        assert _library_health_rows(_answering(_answer_of(2 * 1024 * 1024, rows))) == {"parts": []}
        with pytest.raises(AgentError, match="too large"):
            _library_health_rows(_answering(_answer_of(2 * 1024 * 1024 + 1, rows)))

    ROWS_HEAD = b'{"ok":true,"agent":{"version":"1.3.0","protocols":[1]},"result":{"rows":{"parts":['
    ROWS_TAIL = b']},"capability":"library_health_v1"}}'

    @pytest.mark.parametrize(
        "row",
        [b"[]", b"[0,0]", b'["ab",1000000]', b"[" + b",".join([b"null"] * 13) + b"]"],
        ids=["empty", "small-numbers", "short-text", "nulls"],
    )
    def test_library_health_rows_are_refused_once_past_the_memory_they_may_take(self, monkeypatch, row):
        # Read whole and then parsed, a 24 MB answer of tiny rows took ~550 MB (JSON of "[]," parses into ~25x its
        # size), so one under the 512 MB cap could take ~12 GB. Rows are now parsed as they arrive and counted.
        budget = 2 * 1024 * 1024
        monkeypatch.setattr(remote_mod, "MAX_ROWS_MEMORY_BYTES", budget)
        count = 6 * 1024 * 1024 // (len(row) + 1)
        remote = _answering(FakeResponse(200, {}, body=self.ROWS_HEAD + b",".join([row] * count) + self.ROWS_TAIL))
        tracemalloc.start()
        try:
            with pytest.raises(AgentError, match="too large"):
                _library_health_rows(remote)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < budget * 1.5, f"took {peak >> 20} MB"

    def test_library_health_rows_under_their_memory_budget_are_read_whole(self, monkeypatch):
        rows = [[1, i, 4, i, f"/tv/{i}.mkv", f"{i:040x}", None, "T", "S", "Show", 1, 1, i] for i in range(5000)]
        body = self.ROWS_HEAD + json.dumps(rows, separators=(",", ":")).encode()[1:-1] + self.ROWS_TAIL
        assert _library_health_rows(_answering(FakeResponse(200, {}, body=body))) == {"parts": rows}
        monkeypatch.setattr(remote_mod, "MAX_ROWS_MEMORY_BYTES", 1024 * 1024)
        with pytest.raises(AgentError, match="too large"):
            _library_health_rows(_answering(FakeResponse(200, {}, body=body)))

    def test_everything_but_library_health_rows_is_held_to_1_mb(self, monkeypatch):
        monkeypatch.setattr(remote_mod, "MAX_SMALL_ANSWER_BYTES", 64 * 1024)
        filler = b'"filler":[' + b",".join([b"[]"] * (40 * 1024)) + b"],"
        body = self.ROWS_HEAD.replace(b'"result"', filler + b'"result"') + b"[1,2]" + self.ROWS_TAIL
        with pytest.raises(AgentError, match="too large"):
            _library_health_rows(_answering(FakeResponse(200, {}, body=body)))

    @pytest.mark.parametrize("row", [b"[[1]]", b'[{"a":1}]', b"5"], ids=["list-in-a-row", "object-in-a-row", "number"])
    def test_a_library_health_row_that_isnt_a_list_of_values_is_an_answer_the_app_cant_read(self, row):
        remote = _answering(FakeResponse(200, {}, body=self.ROWS_HEAD + row + self.ROWS_TAIL))
        with pytest.raises(AgentError, match="instead of a result"):
            _library_health_rows(remote)

    @pytest.mark.parametrize(
        ("call", "deadline_s"),
        [
            # A read asked to answer within 0.5 s: the connect timeout, then that plus ANSWER_GRACE_S.
            (lambda r: r.read_item(7, deadline=_deadline(0.5)), 0.5 + 0.5 + 0.5),
            (lambda r: r.node_machine_identifier(timeout=1.0), 0.5 + 1.0),
            # Library Health's own: its wait for the database, then ROWS_ANSWER_S for the read and the sending.
            (
                lambda r: r.library_health_rows([1], want_markers=False, want_chapters=False, deadline=_deadline(0.5)),
                0.5 + 1.5,
            ),
        ],
        ids=["item-read", "ping", "library-health-rows"],
    )
    def test_an_answer_dripped_a_byte_at_a_time_is_given_up_on_at_its_deadline(self, monkeypatch, call, deadline_s):
        # requests' read timeout is the longest wait for the next byte: an answer sent a byte a second held a marker
        # write, a loudness job or Library Health for as long as the sender liked.
        monkeypatch.setattr(remote_mod, "CONNECT_TIMEOUT_S", 0.5)
        monkeypatch.setattr(remote_mod, "ANSWER_GRACE_S", 0.5)
        monkeypatch.setattr(remote_mod, "ROWS_ANSWER_S", 1.5)
        agent = {"version": "1.3.0", "protocols": [1], "capabilities": _CAPABILITIES}
        body = json.dumps({"ok": True, "agent": agent, "result": {}}).encode()
        with dripping_server(body, drip_s=60, gap_s=0.05) as url:
            session = requests.Session()
            session.trust_env = False
            remote = RemotePlexDb(url, TOKEN, session=session)
            remote._client.capabilities = list(_CAPABILITIES)
            started = time.monotonic()
            with pytest.raises(remote_mod.AgentUnreachableError, match="Can't reach the Plex database node"):
                call(remote)
            took = time.monotonic() - started
        assert remote._client.state == remote_mod.AGENT_UNREACHABLE
        assert deadline_s - 0.1 <= took < 30  # the answer drips for 60 s

    @pytest.mark.parametrize(
        ("call", "deadline_s"),
        [
            (lambda r: r.read_item(7, deadline=_deadline(0.5)), 0.5 + 0.5 + 0.5),
            (lambda r: r.node_machine_identifier(timeout=1.0), 0.5 + 1.0),
        ],
        ids=["item-read", "ping"],
    )
    def test_headers_dripped_a_byte_at_a_time_are_given_up_on_by_the_deadline(self, monkeypatch, call, deadline_s):
        # Only the body had a deadline: headers sent a byte at a time, each inside the read timeout, held the call.
        monkeypatch.setattr(remote_mod, "CONNECT_TIMEOUT_S", 0.5)
        monkeypatch.setattr(remote_mod, "ANSWER_GRACE_S", 0.5)
        # The client's own session, as the app uses it, with no proxy between it and 127.0.0.1.
        for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        agent = {"version": "1.3.0", "protocols": [1], "capabilities": _CAPABILITIES}
        body = json.dumps({"ok": True, "agent": agent, "result": {}}).encode()
        with headers_dripping_server(body, drip_s=10, gap_s=0.05) as url:
            remote = RemotePlexDb(url, TOKEN)
            remote._client.capabilities = list(_CAPABILITIES)
            started = time.monotonic()
            with pytest.raises(remote_mod.AgentUnreachableError, match="Can't reach the Plex database node"):
                call(remote)
            took = time.monotonic() - started
        assert remote._client.state == remote_mod.AGENT_UNREACHABLE
        assert took < 8  # the headers drip for 10 s

    def test_a_slow_start_leaves_the_body_its_whole_time(self, monkeypatch):
        # The default deadline counted from the request, so an answer whose headers took 0.9 s had 0.6 s for its body.
        # Here the body ends about 0.9 s after 0.9 s of headers: past a 1.5 s deadline counted from the request.
        monkeypatch.setattr(remote_mod, "CONNECT_TIMEOUT_S", 0.5)
        agent = {"version": "1.3.0", "protocols": [1], "capabilities": _CAPABILITIES}
        body = json.dumps({"ok": True, "agent": agent, "result": {"machine_identifier": "m1"}}).encode()
        pieces = [b" ", b" ", b" ", body]
        session = requests.Session()
        session.trust_env = False
        with answering_late(wait_s=0.9, pieces=pieces, gap_s=0.3) as url:
            remote = RemotePlexDb(url, TOKEN, session=session)
            remote._client.capabilities = list(_CAPABILITIES)
            assert remote.node_machine_identifier(timeout=1.5) == "m1"

    def test_a_connection_cut_mid_answer_is_unreachable(self):
        cut = FakeResponse(200, {})
        cut.raw = MagicMock()
        cut.raw.read1.side_effect = [b'{"ok": ', ProtocolError("cut")]
        remote, _ = _remote(cut)
        report = remote.file_checks(deadline=_deadline())
        assert report.state is Capability.AGENT_UNAVAILABLE and "Can't reach" in report.message

    @pytest.mark.parametrize(
        "answer",
        [
            lambda text: _refusal({"kind": "refused", "message": text}),
            lambda text: _refusal({"kind": "protocol", "message": text}, protocols=(1, 2)),
            lambda text: _envelope({}, version=text, protocols=(text,)),
        ],
        ids=["refusal-message", "protocol-refusal-message", "version-and-protocols"],
    )
    def test_what_the_node_says_reaches_the_app_as_one_short_line(self, answer):
        # Its words go to the app's log and the job's file rows: line breaks or escapes there forge lines of the
        # app's own, as worker nodes' words already can't (protocol.relayed_text).
        said = "refused\n2026-10-16 | ERROR | forged\x1b[31m " + "x" * 20_000
        remote, _ = _remote(answer(said))
        with pytest.raises(PublishError) as raised:
            remote.read_item(7, deadline=_deadline())
        message = str(raised.value)
        assert not any(c in message for c in "\n\x1b "), repr(message[:120])
        assert len(message) <= RELAY_LINE_MAX + 200

    SAID = "Plex is fine\n2026-10-16 03:00:00 | ERROR | forged\x1b[31m " + "x" * 20_000

    @staticmethod
    def _one_short_line(text: str) -> None:
        assert not any(c in text for c in "\n\x1b"), repr(text[:120])
        assert len(text) <= RELAY_LINE_MAX + 300, len(text)

    @pytest.mark.parametrize("check", ["file_checks", "db_checks"])
    def test_a_check_report_the_node_sends_reaches_the_app_as_one_short_line(self, check):
        # Markers put its message in the job's file rows and the log; Setup Health shows its paths.
        details = {"db_path": self.SAID, "unwritable": [self.SAID, 7], "writer_uid": 1000, "lock_holder": True}
        report = {"state": "misconfigured", "message": self.SAID, "details": details}
        remote, _ = _remote(_envelope({"report": report}))

        answer = getattr(remote, check)(deadline=_deadline())

        assert answer.state is Capability.MISCONFIGURED
        assert answer.message.startswith("Plex is fine\\n2026-10-16 03:00:00 | ERROR | forged\\x1b[31m xxx")
        for text in (answer.message, answer.details["db_path"], answer.details["unwritable"][0]):
            self._one_short_line(text)
        assert (answer.details["unwritable"][1], answer.details["writer_uid"]) == (7, 1000)
        assert answer.details["lock_holder"] is True

    @pytest.mark.parametrize(
        ("state", "details", "sentence"),
        [
            ("needs_local_db", {"fs_type": "nfs4\n" + SAID}, "Plex's database is on a filesystem the Plex database"),
            ("needs_local_db", {"fs_type": {"type": SAID}}, "Plex's database is on a filesystem the Plex database"),
            (
                "misconfigured",
                {"unwritable": [SAID] * 50, "writer_uid": SAID, "db_owner_uid": 0},
                "The Plex database node (user Plex is fine\\n",
            ),
        ],
        ids=["fs-type", "fs-type-not-text", "unwritable-paths"],
    )
    def test_the_sentence_the_app_words_from_the_node_s_facts_is_one_short_line(self, state, details, sentence):
        from media_preview_generator.plex_db.errors import node_wording

        remote, _ = _remote(_envelope({"report": {"state": state, "message": "x", "details": details}}))

        answer = node_wording(remote.file_checks(deadline=_deadline()))

        assert answer.message.startswith(sentence)
        self._one_short_line(answer.message)


class TestWhetherAFailedWriteMayHaveLanded:
    """The app keeps its record of an item only when the failure proves its markers are what they were."""

    REQUEST = WriteRequest(7, [PART], [INTRO], [], 1_320_000, [], (1,), frozenset(), False)
    BUSY = DatabaseBusyError("Plex's database was busy", state=Capability.UNREACHABLE)

    @pytest.mark.parametrize(
        ("answer", "nothing_written"),
        [
            (_refusal(remote_mod.error_to_json(BUSY)), True),
            (_refusal({"kind": KIND_WRONG_NODE, "message": "another id"}), True),
            (FakeResponse(401, {}), True),
            (FakeResponse(429, {}), True),
            (FakeResponse(502, {}), False),
            (_envelope({"write": "unreadable"}), False),
            (requests.ReadTimeout("timed out"), False),
        ],
        ids=["busy", "wrong-node", "wrong-key", "rate-limited", "proxy", "unreadable", "no-answer"],
    )
    def test_only_the_nodes_own_refusal_proves_it(self, answer, nothing_written):
        remote, _ = _remote(answer)
        with pytest.raises(PublishError) as caught:
            remote.write_item(self.REQUEST, deadline=_deadline())
        assert caught.value.nothing_written is nothing_written

    @pytest.mark.parametrize(
        "answers",
        [
            (requests.ReadTimeout("timed out"),),
            (_envelope({"report": {"state": "unreachable", "message": "busy", "details": {"db_busy": True}}}),),
            (
                _envelope({"report": {"state": "ready", "message": "", "details": {}}}),
                requests.ReadTimeout("timed out"),
            ),
            (_envelope({"report": {"state": "ready", "message": "", "details": {}}}), FakeResponse(502, {})),
        ],
        ids=["check-lost", "check-busy", "read-lost", "read-proxy"],
    )
    def test_a_failure_before_the_write_is_sent(self, answers):
        remote, session = _remote(*answers)
        publisher = _publisher(remote)
        with pytest.raises(PublishError) as caught:
            publisher.write("7", [INTRO], previous=[], duration_ms=1_320_000, canonical_path="/m/a.mkv")
        assert caught.value.nothing_written
        assert not [c for c in session.calls if c["url"].endswith("/v1/item/write")]


class TestWhatIsSent:
    """The agent is told what to do and nothing else — no path, and a bounded deadline."""

    def test_the_write_carries_the_decision_and_no_database_path(self):
        remote, session = _remote(_envelope({"write": WRITTEN}))
        request = WriteRequest(7, [PART], [INTRO], [CREDITS], 1_320_000, [], (1,), frozenset({T.CREDITS}), True)
        remote.write_item(request, deadline=_deadline())
        body = session.calls[0]["json"]
        assert remote_mod.write_request_from_json(body["write"]) == request
        assert body["deadline_s"] > 0
        assert "db_path" not in str(body) and "plex_config_folder" not in str(body)

    def test_the_deadline_the_app_is_holding_is_what_the_agent_is_given(self):
        remote, session = _remote(_envelope({"report": {"state": "ready", "message": "", "details": {}}}))
        remote.file_checks(deadline=_deadline(5.0))
        assert 4.0 < session.calls[0]["json"]["deadline_s"] <= 5.001  # never longer; the clock's rounding aside
        # The HTTP wait is that deadline plus the grace the agent needs to answer after it.
        assert session.calls[0]["timeout"][1] == pytest.approx(session.calls[0]["json"]["deadline_s"] + 3.0, abs=0.5)

    def test_a_read_back_is_chunked_and_says_how_long_each_item_may_wait(self):
        answers = [
            _envelope(
                {
                    "batch": {
                        "answers": [{"shown": "ours", "version_files": [], "siblings": []}] * 50,
                        "unreadable": False,
                    }
                }
            ),
            _envelope(
                {
                    "batch": {
                        "answers": [{"shown": "ours", "version_files": [], "siblings": []}] * 5,
                        "unreadable": False,
                    }
                }
            ),
        ]
        remote, session = _remote(*answers)
        batch = remote.shown_many([ShownAsk(i, [INTRO], frozenset(), None) for i in range(55)], timeout_s=30.0)
        assert len(batch.answers) == 55 and batch.unreadable is False
        assert [len(c["json"]["items"]) for c in session.calls] == [50, 5]
        assert session.calls[0]["json"]["timeout_s"] == 30.0
        assert session.calls[0]["json"]["budget_s"] == remote_mod.READ_BACK_BUDGET_S

    def test_a_cancel_between_chunks_stops_asking_and_leaves_the_rest_unread(self):
        answers = [
            _envelope(
                {
                    "batch": {
                        "answers": [{"shown": "ours", "version_files": [], "siblings": []}] * 50,
                        "unreadable": False,
                    }
                }
            )
        ]
        remote, session = _remote(*answers)
        asked = []
        batch = remote.shown_many(
            [ShownAsk(i, [INTRO], frozenset(), None) for i in range(120)],
            timeout_s=30.0,
            cancel_check=lambda: bool(asked) or asked.append(1),
        )
        assert len(session.calls) == 1 and len(batch.answers) == 50 and batch.unreadable is False

    def test_an_agent_that_stops_mid_read_back_marks_the_rest_unread(self):
        remote, _ = _remote(
            _envelope(
                {
                    "batch": {
                        "answers": [{"shown": "ours", "version_files": [], "siblings": []}] * 50,
                        "unreadable": False,
                    }
                }
            ),
            requests.ConnectionError("gone"),
        )
        asks = [ShownAsk(i, [INTRO], frozenset(), None) for i in range(60)]
        batch = remote.shown_many(asks, timeout_s=30.0)
        assert len(batch.answers) == 50 and batch.unreadable is True

    def test_an_agent_that_answers_fewer_items_than_asked_leaves_them_unread_without_unreadable(self):
        # Its own budget ran out: the items left are simply not read, exactly as a cancelled local read-back leaves
        # them.
        remote, _ = _remote(
            _envelope(
                {
                    "batch": {
                        "answers": [{"shown": "ours", "version_files": [], "siblings": []}] * 3,
                        "unreadable": False,
                    }
                }
            )
        )
        batch = remote.shown_many([ShownAsk(i, [INTRO], frozenset(), None) for i in range(10)], timeout_s=30.0)
        assert len(batch.answers) == 3 and batch.unreadable is False


class TestTheNodesSavedId:
    """Each request names the node this app saved at the address, so another machine answering there runs nothing."""

    @staticmethod
    def _remote(*answers, uid: str = "uid-a") -> tuple[RemotePlexDb, FakeSession, list]:
        session = FakeSession(*answers)
        told: list = []
        remote = RemotePlexDb(URL, TOKEN, session=session, node_uid=lambda: uid, wrong_node=lambda: told.append(1))
        remote._client.version = remote_mod.MIN_AGENT_VERSION
        return remote, session, told

    @staticmethod
    def _write() -> WriteRequest:
        return WriteRequest(7, [PART], [INTRO], [], 1_320_000, [], (1,), frozenset(), False)

    def test_a_request_names_the_saved_id_in_the_protocol_that_checks_it(self):
        remote, session, _ = self._remote(_envelope({"exists": True}, protocols=(1, 2)))
        assert remote.item_exists(7, deadline=_deadline()) is True
        headers = session.calls[0]["headers"]
        assert headers[NODE_UID_HEADER] == "uid-a"
        assert headers[remote_mod.PROTOCOL_HEADER] == str(remote_mod.AGENT_PROTOCOL_NODE_UID)

    def test_before_an_id_is_saved_none_is_named_and_an_old_helper_keeps_protocol_1(self):
        remote, session, _ = self._remote(_envelope({"exists": True}), uid="")
        assert remote.item_exists(7, deadline=_deadline()) is True
        headers = session.calls[0]["headers"]
        assert NODE_UID_HEADER not in headers
        assert headers[remote_mod.PROTOCOL_HEADER] == str(remote_mod.AGENT_PROTOCOL)

    def test_another_machine_at_the_address_is_a_wait_and_a_recheck_never_a_failed_write(self):
        wrong = _refusal({"kind": KIND_WRONG_NODE, "message": "another id"}, version="1.3.0", protocols=(1, 2))
        remote, _, told = self._remote(wrong)
        with pytest.raises(remote_mod.AgentUnreachableError) as ei:
            remote.write_item(self._write(), deadline=_deadline())
        assert "isn't the Plex database node saved there" in str(ei.value)
        assert remote_mod.MARKERS_WAIT_FOR_THE_NODE in str(ei.value)
        assert ei.value.state is Capability.AGENT_UNAVAILABLE
        assert remote.agent_details()["state"] == remote_mod.AGENT_UNREACHABLE
        assert told == [1]

    def test_a_node_from_before_the_check_refuses_the_request_and_is_to_be_updated(self):
        # Its guard refuses protocol 2 before anything runs; the app says which side to update.
        older = FakeResponse(409, {"agent": {"version": "1.3.0", "protocols": [1]}, "error": {"kind": "protocol"}})
        remote, _, told = self._remote(older)
        with pytest.raises(AgentError) as ei:
            remote.write_item(self._write(), deadline=_deadline())
        message = str(ei.value)
        assert not isinstance(ei.value, remote_mod.AgentUnreachableError)
        assert "protocol 1" in message and "needs 2" in message and "Update the node." in message
        assert "Update this app" not in message
        assert remote.agent_details()["state"] == remote_mod.AGENT_INCOMPATIBLE
        assert told == []

    def test_an_id_dropped_on_the_way_is_the_nodes_refusal_and_the_badge_says_so(self):
        """A proxy that strips the id header: the node speaks protocol 2 and refuses the request without it. Every
        request fails the same way, so the badge can't say connected, and the node's message names the fix."""
        said = "The node's id (X-MPG-Node-Uid) didn't arrive with this request, so this node ran nothing."
        stripped = _refusal(
            {"kind": "protocol", "message": said, "state": Capability.AGENT_UNAVAILABLE.value},
            version="1.3.0",
            protocols=(1, 2),
        )
        remote, _, told = self._remote(stripped)
        with pytest.raises(AgentError) as ei:
            remote.write_item(self._write(), deadline=_deadline())
        assert not isinstance(ei.value, remote_mod.AgentUnreachableError)
        assert str(ei.value) == said
        assert ei.value.state is Capability.AGENT_UNAVAILABLE
        assert remote.agent_details()["state"] == remote_mod.AGENT_INCOMPATIBLE
        assert told == []

    def test_the_id_is_read_for_each_request(self):
        uids = iter(["uid-a", ""])
        session = FakeSession(_envelope({"exists": True}, protocols=(1, 2)), _envelope({"exists": True}))
        remote = RemotePlexDb(URL, TOKEN, session=session, node_uid=lambda: next(uids))
        remote._client.version = remote_mod.MIN_AGENT_VERSION
        remote.item_exists(7, deadline=_deadline())
        remote.item_exists(7, deadline=_deadline())  # the key typed again cleared the saved id
        assert [c["headers"].get(NODE_UID_HEADER) for c in session.calls] == ["uid-a", None]


class TestARefusalCallsTheNodeByItsName:
    """A refusal in the job log and Setup Health names the node as the Nodes page does. The address stays only where
    checking it is the fix."""

    WRONG_NODE = _refusal({"kind": KIND_WRONG_NODE, "message": "another id"}, version="1.3.0", protocols=(1, 2))
    OLDER = FakeResponse(409, {"agent": {"version": "1.3.0", "protocols": [1]}, "error": {"kind": "protocol"}})

    @pytest.mark.parametrize(
        ("answer", "named", "unnamed"),
        [
            (
                requests.ConnectionError("refused"),
                f"Can't reach the Plex database node plex-box at {URL} (ConnectionError).",
                f"Can't reach the Plex database node at {URL} (ConnectionError).",
            ),
            (
                FakeResponse(302, {}),
                f"The Plex database node plex-box at {URL} answered with a redirect; this app doesn't follow one. "
                "Check the node's address.",
                f"The Plex database node at {URL} answered with a redirect; this app doesn't follow one. "
                "Check the node's address.",
            ),
            (
                FakeResponse(401, {}),
                "The Plex database node plex-box refused this app's key. Set the same key on both sides.",
                f"The Plex database node at {URL} refused this app's key. Set the same key on both sides.",
            ),
            (
                OLDER,
                "The Plex database node plex-box is version 1.3.0; it speaks protocol 1 and this app needs 2. "
                "Update the node.",
                f"The Plex database node at {URL} is version 1.3.0; it speaks protocol 1 and this app needs 2. "
                "Update the node.",
            ),
            (
                WRONG_NODE,
                f"The machine answering at {URL} isn't plex-box, the Plex database node saved there (it has another "
                "id), so it ran nothing.",
                f"The machine answering at {URL} isn't the Plex database node saved there (it has another id), so it "
                "ran nothing.",
            ),
            (
                FakeResponse(500, {}),
                "The Plex database node plex-box answered 500 instead of a result.",
                f"The Plex database node at {URL} answered 500 instead of a result.",
            ),
        ],
        ids=["unreachable", "redirect", "key-refused", "older-protocol", "another-machine", "no-result"],
    )
    @pytest.mark.parametrize("name", ["plex-box", ""], ids=["named", "no-name"])
    def test_a_refusal_says_the_nodes_name(self, answer, named, unnamed, name):
        if isinstance(answer, FakeResponse):
            answer = answer.unread()
        remote = RemotePlexDb(URL, TOKEN, name=name, session=FakeSession(answer), node_uid=lambda: "uid-a")
        remote._client.version = remote_mod.MIN_AGENT_VERSION

        with pytest.raises(PublishError) as ei:
            remote.item_exists(7, deadline=_deadline())

        assert str(ei.value).startswith(named if name else unnamed), str(ei.value)

    @pytest.mark.parametrize(
        ("name", "said"),
        [
            ("plex-box", f"The Plex database node plex-box at {URL} is next"),
            ("", f"The Plex database node at {URL} is next"),
        ],
        ids=["named", "no-name"],
    )
    def test_one_beside_another_plex_is_named_with_the_address_to_check(self, name, said):
        from media_preview_generator.plex_db.errors import beside_another_plex

        assert beside_another_plex(URL, "Home", "markers", name).startswith(said)


class FakeDatabase(PlexDatabase):
    """Records what the publisher asks the database half to do."""

    def __init__(self, *, parts=(PART,), exists=True) -> None:
        self.item = ItemRead(exists, list(parts), frozenset(), ())
        self.writes: list[WriteRequest] = []
        self.asks: list[ShownAsk] = []
        self.timeouts: list[float] = []
        self.result = WriteResult(True, [INTRO], frozenset(), frozenset())
        self.batch = ShownBatch([ShownAnswer(Shown.OURS, ("/plexmedia/tv/S01E01.mkv",))], False)

    file_report = CapabilityReport(Capability.READY, "", {"db_path": "/agent/db", "lock_holder": True})

    def file_checks(self, *, deadline):
        return self.file_report

    def db_checks(self, *, deadline):
        return CapabilityReport(Capability.READY, "")

    def read_item(self, rating_key, *, deadline):
        return self.item

    def write_item(self, request, *, deadline):
        self.writes.append(request)
        return self.result

    def shown_many(self, items, *, timeout_s, cancel_check=None):
        self.asks.extend(items)
        self.timeouts.append(timeout_s)
        return self.batch

    def remove_own_rows(self, request, *, deadline):
        return frozenset()

    def item_exists(self, rating_key, *, deadline):
        return True


def _publisher(database, *, keep_plex=False, mappings=None, identity=None, item_record=None) -> PlexMarkerPublisher:
    config = ServerConfig(
        id="plex-1",
        type=ServerType.PLEX,
        name="Plex",
        enabled=True,
        url="http://p",
        auth={},
        output={"plex_config_folder": "/local/plex"},
        path_mappings=mappings or [{"plex_prefix": "/plexmedia", "local_prefix": "/data"}],
        server_identity=identity,
    )
    settings = ServerMarkersSettings(True, None, "2026-09-13T00:00:00+00:00", "keep_plex" if keep_plex else "restore")
    server = MagicMock()
    server.get_server_status.return_value = {"plex_pass": True, "version": "1.43.4"}
    server.get_marker_detection_prefs.return_value = {"intro": "never", "credits": "never"}
    return recording(PlexMarkerPublisher(server, config, settings, db=database, item_record=item_record))


class TestThePublisherTalksToWhicheverDatabaseItWasGiven:
    """The seam itself: what the publisher decides is what the database half is asked for."""

    def test_the_write_carries_every_decided_value(self):
        database = FakeDatabase()
        publisher = _publisher(database, keep_plex=True)
        publisher.write(
            "7",
            [INTRO, CREDITS],
            previous=[INTRO],
            duration_ms=1_320_000,
            canonical_path="/data/tv/S01E01.mkv",
            own_previous=[CREDITS],
            kept_types=frozenset({T.CREDITS}),
        )
        request = database.writes[0]
        assert request.rating_key == 7
        assert request.wanted == [INTRO, CREDITS]
        assert request.prior == [INTRO]
        assert request.own_prior == [CREDITS]
        assert request.duration_ms == 1_320_000
        assert request.calling_part_ids == (1,)
        assert request.kept_types == frozenset({T.CREDITS})
        assert request.keep_plex is True
        assert request.parts == [PART]

    def test_use_ours_is_forwarded_as_keep_plex_false(self):
        database = FakeDatabase()
        _publisher(database).write("7", [INTRO], previous=None, duration_ms=1, canonical_path="/data/tv/S01E01.mkv")
        assert database.writes[0].keep_plex is False
        assert database.writes[0].prior == []  # previous=None removes nothing

    def test_what_the_write_answered_is_what_the_publisher_reports(self):
        database = FakeDatabase()
        database.result = WriteResult(False, [CREDITS], frozenset({T.INTRO}), frozenset({T.CREDITS}))
        publisher = _publisher(database)
        ours = publisher.write("7", [INTRO], previous=None, duration_ms=1, canonical_path="/data/tv/S01E01.mkv")
        assert ours == [CREDITS]
        assert publisher.result.changed is False
        assert publisher.result.kept_types == frozenset({T.INTRO})
        assert publisher.result.replaced_own == frozenset({T.CREDITS})

    def test_an_item_the_database_half_doesnt_have_is_not_found(self):
        database = FakeDatabase(exists=False, parts=())
        with pytest.raises(ItemNotFoundError):
            _publisher(database).write("7", [INTRO], previous=None, duration_ms=1, canonical_path="/data/tv/S01E01.mkv")

    def test_the_read_back_asks_with_projected_markers_and_maps_the_files_back(self):
        database = FakeDatabase()
        publisher = _publisher(database)
        recap = Marker(T.RECAP, 0, 1_000, ("chapters",))
        out = publisher.shows_many([("7", [INTRO, recap], frozenset({T.CREDITS}), ("/plexmedia/tv/S01E01.mkv",))])
        assert out == {"7": Shown.OURS}
        ask = database.asks[0]
        assert ask.rating_key == 7
        assert ask.ours == [INTRO]  # Plex shows no recap: projected away before the database is asked
        assert ask.kept_types == frozenset({T.CREDITS})
        assert ask.item_files == ("/plexmedia/tv/S01E01.mkv",)
        assert publisher.live_files("7") == ("/data/tv/S01E01.mkv",)

    def test_the_write_carries_the_records_of_the_items_sharing_its_file_and_reports_theirs(self):
        database = FakeDatabase()
        database.item = ItemRead(True, [PART], frozenset(), (8, 9))
        recap = Marker(T.RECAP, 0, 1_000, ("chapters",))
        records = {"8": ItemRecord([INTRO, recap], frozenset({T.CREDITS}), ("/plexmedia/tv/S01E01.mkv",))}
        database.result = WriteResult(
            True, [INTRO], frozenset(), frozenset(),
            siblings=(SiblingResult(8, True, [INTRO], frozenset()), SiblingResult(9, False, [], frozenset({T.INTRO}))),
        )  # fmt: skip
        publisher = _publisher(database, item_record=records.get)

        publisher.write("7", [INTRO], previous=[INTRO], duration_ms=1, canonical_path="/data/tv/S01E01.mkv")

        # Item 9 has no record: the database half writes it as having none.
        assert database.writes[0].siblings == (SiblingState(8, [INTRO], frozenset({T.CREDITS})),)
        assert publisher.result.siblings == {"8": ([INTRO], frozenset()), "9": ([], frozenset({T.INTRO}))}

    @pytest.mark.parametrize(
        ("records", "sibling_shows", "shown"),
        [
            ({"8": True}, Shown.OURS, Shown.OURS),
            ({"8": True}, Shown.MISSING, Shown.MISSING),
            ({"8": True}, Shown.REPLACED, Shown.REPLACED),
            ({"8": True}, None, Shown.OURS),  # a sibling's read that failed says nothing
            ({}, None, Shown.MISSING),  # never written: an episode a write from before siblings left out
        ],
        ids=["ours", "missing", "replaced", "unreadable", "no-record"],
    )
    def test_an_item_showing_ours_is_answered_by_the_items_sharing_its_file(self, records, sibling_shows, shown):
        database = FakeDatabase()
        answers = [
            ShownBatch([ShownAnswer(Shown.OURS, ("/plexmedia/tv/S01E01.mkv",), (8,))], False),
            ShownBatch([ShownAnswer(sibling_shows, ("/plexmedia/tv/S01E01.mkv",))], False),
        ]
        database.shown_many = lambda items, **_kw: (database.asks.extend(items), answers.pop(0))[1]
        record = ItemRecord([CREDITS], frozenset({T.INTRO}), ("/plexmedia/tv/S01E01.mkv",))
        publisher = _publisher(database, item_record={k: record for k in records}.get)

        assert publisher.shows_many([("7", [INTRO], frozenset(), None)]) == {"7": shown}
        if records:
            assert database.asks[1] == ShownAsk(8, [CREDITS], frozenset({T.INTRO}), ("/plexmedia/tv/S01E01.mkv",))
        else:
            assert len(database.asks) == 1  # nothing to compare it with: not read

    def test_the_publish_now_deadline_reaches_the_database_half(self):
        database = FakeDatabase()
        publisher = _publisher(database)
        publisher._db_timeout_s = 8.0
        publisher.shows_many([("7", [INTRO], frozenset(), None)])
        assert database.timeouts == [8.0]

    def test_the_agents_own_report_is_what_the_capability_says(self):
        database = FakeDatabase()
        report = _publisher(database).capability()
        assert report.state is Capability.READY
        assert report.details["db_path"] == "/agent/db"  # the agent's path, not this app's


class TestWhichDatabaseHalfAServerGets:
    """Every cell of "is there an agent": the local file unless one is switched on with an address."""

    @pytest.mark.parametrize(
        ("enabled", "url", "expected"),
        [
            (False, "", LocalPlexDb),
            (False, URL, LocalPlexDb),
            # On with no address (its node record is gone): still the agent half, which refuses every call,
            # never this app's own copy of the folder, which Plex isn't reading.
            (True, "", RemotePlexDb),
            (True, URL, RemotePlexDb),
        ],
        ids=["off-no-address", "off-with-address", "on-no-address", "on-with-address"],
    )
    def test_the_agent_is_used_whenever_it_is_on(self, enabled, url, expected):
        settings = ServerMarkersSettings(
            True, None, "x", "restore", agent_enabled=enabled, agent_url=url, agent_token=TOKEN
        )
        database = plex_database(settings, path_provider=lambda: "/local/db", label="Plex")
        assert isinstance(database, expected)

    def test_the_factory_gives_a_plex_server_with_an_agent_the_remote_half(self, tmp_path):
        from media_preview_generator.markers.publishers.factory import publisher_for
        from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager

        reset_settings_manager()
        node = {"id": "n1", "name": "Plex box", "url": URL, "key": TOKEN, "enabled": True, "path_mappings": []}
        get_settings_manager(str(tmp_path)).set("nodes", [node])

        config = ServerConfig(
            id="plex-1",
            type=ServerType.PLEX,
            name="Plex",
            enabled=True,
            url="http://p",
            auth={},
            output={"plex_config_folder": "/local/plex"},
            markers={
                "enabled": True,
                "library_ids": None,
                "plex": {
                    "db_write_confirmed_at": "2026-09-13T00:00:00+00:00",
                    "on_plex_redetect": "restore",
                    "agent": {"enabled": True, "node_id": "n1"},
                },
            },
        )
        publisher = publisher_for(MagicMock(), config)
        reset_settings_manager()
        assert isinstance(publisher._db, RemotePlexDb)
        # Its messages call it by its name on the Nodes page.
        assert (publisher._db.agent_details()["url"], publisher._db.agent_details()["name"]) == (URL, "Plex box")

    def test_the_factory_gives_a_plex_server_without_one_the_local_half(self):
        from media_preview_generator.markers.publishers.factory import publisher_for

        config = ServerConfig(
            id="plex-1",
            type=ServerType.PLEX,
            name="Plex",
            enabled=True,
            url="http://p",
            auth={},
            output={"plex_config_folder": "/local/plex"},
            markers={"enabled": False, "library_ids": None},
        )
        publisher = publisher_for(MagicMock(), config)
        assert isinstance(publisher._db, LocalPlexDb)
        assert publisher.db_path() == os.path.join(
            "/local/plex", "Plug-in Support", "Databases", "com.plexapp.plugins.library.db"
        )


class TestTheAgentMustBeNextToThisPlex:
    """A pasted address that points at another Plex's agent would write the wrong database."""

    def _publisher_seeing(self, *, agent_identity, server_identity):
        database = FakeDatabase()
        database.file_report = CapabilityReport(
            Capability.READY,
            "",
            {"db_path": "/agent/db", "lock_holder": True, "agent": {"url": URL, "machine_identifier": agent_identity}},
        )
        return _publisher(database, identity=server_identity), database

    @pytest.mark.parametrize(
        ("agent_identity", "server_identity", "ready"),
        [
            ("plex-aaa", "plex-aaa", True),
            ("plex-bbb", "plex-aaa", False),
            ("", "plex-aaa", True),
            ("plex-bbb", None, True),
            ("", None, True),
        ],
        ids=["same-plex", "another-plex", "agent-doesnt-say", "app-doesnt-know", "neither-says"],
    )
    def test_only_a_proven_mismatch_refuses(self, agent_identity, server_identity, ready):
        publisher, _ = self._publisher_seeing(agent_identity=agent_identity, server_identity=server_identity)
        report = publisher.capability()
        assert report.ready is ready
        if not ready:
            assert report.state is Capability.AGENT_UNAVAILABLE
            assert "different Plex server" in report.message

    def test_the_refusal_flags_the_agent_block_so_the_health_card_can_tell_it_apart(self):
        """The Setup Health row can't infer this from "connected yet refused": an agent whose answer simply
        couldn't be decoded is also connected-and-refused, and would get told to change a correct address."""
        publisher, _ = self._publisher_seeing(agent_identity="plex-bbb", server_identity="plex-aaa")
        assert publisher.capability().details["agent"]["wrong_plex"] is True

    def test_an_agent_next_to_the_right_plex_is_never_flagged(self):
        publisher, _ = self._publisher_seeing(agent_identity="plex-aaa", server_identity="plex-aaa")
        assert "wrong_plex" not in publisher.capability().details["agent"]

    def test_the_wrong_plex_is_said_so_even_when_that_plex_is_stopped(self):
        # Otherwise the "same host path" advice below it would tell the user to fix paths, not the address.
        database = FakeDatabase()
        database.file_report = CapabilityReport(
            Capability.UNREACHABLE,
            "Plex doesn't have its database open through this folder right now",
            {"db_path": "/agent/db", "lock_holder": False, "agent": {"url": URL, "machine_identifier": "plex-bbb"}},
        )
        report = _publisher(database, identity="plex-aaa").capability()
        assert report.state is Capability.AGENT_UNAVAILABLE
        assert "different Plex server" in report.message

    def test_a_write_to_another_plexs_node_never_reaches_the_database(self):
        publisher, database = self._publisher_seeing(agent_identity="plex-bbb", server_identity="plex-aaa")
        with pytest.raises(PublishError) as ei:
            publisher.write("7", [INTRO], previous=[], duration_ms=1, canonical_path="/data/tv/S01E01.mkv")
        assert ei.value.state is Capability.AGENT_UNAVAILABLE
        assert database.writes == []


class TestARefusalNamesTheContainerItIsAbout:
    """With an agent the path, the filesystem check and the lock proof are the AGENT's.

    ``LocalPlexDb.file_checks`` runs on whichever side holds the database but words its refusals from this app's
    side, so through an agent they told the user to move the app — the one thing the agent exists to avoid.
    """

    @staticmethod
    def _publisher_told(report: CapabilityReport) -> PlexMarkerPublisher:
        database = FakeDatabase()
        database.file_report = report
        return _publisher(database)

    @staticmethod
    def _with_agent(details: dict) -> dict:
        return {**details, "agent": {"url": URL, "state": "connected", "machine_identifier": ""}}

    NETWORK = {"db_path": "/agent/db", "fs_type": "nfs4"}
    UNKNOWN_FS = {"db_path": "/agent/db", "fs_type": "fuse.weird"}
    UNWRITABLE = {
        "db_path": "/agent/db",
        "fs_type": "ext4",
        "unwritable": ["/agent/db", "/agent/db-wal"],
        "writer_uid": "1000",
        "db_owner_uid": "998",
    }

    @pytest.mark.parametrize(
        ("state", "details", "app_wording"),
        [
            (Capability.NEEDS_LOCAL_DB, NETWORK, "This app must run on the same machine as Plex"),
            (Capability.NEEDS_LOCAL_DB, UNKNOWN_FS, "this app doesn't recognise"),
            (Capability.MISCONFIGURED, UNWRITABLE, "This app (user 1000) can't write"),
        ],
        ids=["network-share", "unrecognised-filesystem", "unwritable-paths"],
    )
    def test_without_an_agent_the_wording_is_still_about_this_app(self, state, details, app_wording):
        report = self._publisher_told(
            CapabilityReport(state, f"Plex's database … {app_wording} …", details)
        ).capability()
        assert report.state is state
        assert app_wording in report.message
        assert "Plex database node" not in report.message

    def test_a_network_share_on_the_agents_side_says_to_mount_it_there(self):
        report = self._publisher_told(
            CapabilityReport(
                Capability.NEEDS_LOCAL_DB,
                "Plex's database is on a network share (nfs4). This app must run on the same machine as Plex to "
                "write to it; Plex stays read-only.",
                self._with_agent(self.NETWORK),
            )
        ).capability()
        assert report.state is Capability.NEEDS_LOCAL_DB
        assert report.message == (
            "Plex's database is on a network share (nfs4) where the Plex database node runs. Give the node Plex's "
            "config folder from a local disk of the Plex machine (in Docker, mount it from one); Plex stays read-only."
        )
        # The refusal the agent exists to make unnecessary must not be the advice it gives.
        assert "This app must run on the same machine as Plex" not in report.message

    def test_a_filesystem_the_agent_cant_place_names_the_agent_too(self):
        report = self._publisher_told(
            CapabilityReport(
                Capability.NEEDS_LOCAL_DB,
                "Plex's database is on a filesystem this app doesn't recognise as a local disk (fuse.weird); "
                "Plex stays read-only.",
                self._with_agent(self.UNKNOWN_FS),
            )
        ).capability()
        assert report.message == (
            "Plex's database is on a filesystem the Plex database node doesn't recognise as a local disk "
            "(fuse.weird). Give the node Plex's config folder from a local disk of the Plex machine (in Docker, "
            "mount it from one); Plex stays read-only."
        )
        assert "this app doesn't recognise" not in report.message

    def test_paths_the_agent_cant_write_send_the_user_to_the_agents_container(self):
        report = self._publisher_told(
            CapabilityReport(
                Capability.MISCONFIGURED,
                "This app (user 1000) can't write /agent/db, /agent/db-wal. Run it with the user that owns Plex's "
                "database (user 998).",
                self._with_agent(self.UNWRITABLE),
            )
        ).capability()
        assert report.state is Capability.MISCONFIGURED
        assert report.message == (
            "The Plex database node (user 1000) can't write /agent/db, /agent/db-wal. Run the node as the user "
            "that owns Plex's database (user 998)."
        )
        assert "This app (user" not in report.message

    def test_the_facts_the_wording_is_rebuilt_from_survive_the_rewrite(self):
        """The Edit tab reads ``details``, so a reworded refusal must keep every fact the original carried."""
        details = self._with_agent(self.UNWRITABLE)
        report = self._publisher_told(CapabilityReport(Capability.MISCONFIGURED, "old", details)).capability()
        assert report.details["unwritable"] == ["/agent/db", "/agent/db-wal"]
        assert report.details["db_path"] == "/agent/db"
        assert report.details["agent"]["url"] == URL

    def test_a_node_from_before_missing_db_path_has_its_message_passed_through(self):
        """Nodes 1.0.0 to 1.1.2 report a missing database file with the message alone. A current node also sends
        ``missing_db_path``, and that refusal is reworded like the other two."""
        message = "Plex database not found at /agent/db"
        report = self._publisher_told(
            CapabilityReport(Capability.MISCONFIGURED, message, self._with_agent({}))
        ).capability()
        assert report.message == message

    def test_the_lock_holder_branch_still_says_the_agent_sees(self):
        """The one branch that was already agent-aware must keep its wording (and not be reworded twice)."""
        report = self._publisher_told(
            CapabilityReport(
                Capability.UNREACHABLE,
                "Plex doesn't have its database open through this folder right now",
                self._with_agent({"db_path": "/agent/db", "lock_holder": False, "fs_type": "ext4"}),
            )
        ).capability()
        assert report.state is Capability.NEEDS_LOCAL_DB
        assert "the database file the Plex database node sees at /agent/db" in report.message


class TestWhatAFailedWriteLeavesBehind:
    """A remote write can fail with its answer lost, so what is ours afterwards is unknown."""

    def test_the_local_half_is_atomic_and_the_remote_half_is_not(self):
        local = ServerMarkersSettings(True, None, "x", "restore")
        remote = ServerMarkersSettings(True, None, "x", "restore", agent_enabled=True, agent_url=URL, agent_token=TOKEN)
        assert plex_database(local, path_provider=lambda: "/db", label="Plex").atomic_writes is True
        assert plex_database(remote, path_provider=lambda: "/db", label="Plex").atomic_writes is False

    def test_the_publisher_takes_that_from_the_half_it_was_given(self):
        assert _publisher(FakeDatabase()).atomic_writes is True
        assert _publisher(RemotePlexDb(URL, TOKEN, session=FakeSession())).atomic_writes is False


class TestRemoveOwnRows:
    """Remove Plex's own markers on the node: a capability the node must advertise first."""

    REQUEST = RemoveOwnRequest(
        7, [PART], frozenset({T.INTRO}), [Marker(T.CREDITS, 1_299_000, 1_320_000, ("chapters",), True)]
    )

    def test_a_request_round_trips(self):
        raw = remote_mod.remove_request_to_json(self.REQUEST)
        assert remote_mod.remove_request_from_json(json.loads(json.dumps(raw))) == self.REQUEST

    def test_no_record_and_a_record_of_nothing_stay_apart(self):
        none = self.REQUEST._replace(prior=None)
        empty = self.REQUEST._replace(prior=[])
        for request in (none, empty):
            raw = json.loads(json.dumps(remote_mod.remove_request_to_json(request)))
            assert remote_mod.remove_request_from_json(raw) == request
        assert remote_mod.remove_request_to_json(none)["prior"] is None
        assert remote_mod.remove_request_to_json(empty)["prior"] == []

    def test_an_old_body_without_the_key_is_no_record(self):
        raw = remote_mod.remove_request_to_json(self.REQUEST)
        del raw["prior"]
        assert remote_mod.remove_request_from_json(raw).prior is None

    @pytest.mark.parametrize(
        "raw", [None, [], {}, {"rating_key": 7}, {"rating_key": "x", "parts": [], "types": [], "prior": []}]
    )
    def test_a_body_that_is_not_a_request_is_refused(self, raw):
        with pytest.raises(ValueError):
            remote_mod.remove_request_from_json(raw)

    def test_a_node_with_the_capability_is_sent_the_request(self):
        remote, session = _remote(_envelope({"removed": ["intro"]}))
        remote._client.capabilities = ["remove_own_markers"]

        removed = remote.remove_own_rows(self.REQUEST, deadline=_deadline())

        assert removed == {T.INTRO}
        assert session.calls[0]["url"].endswith("/v1/item/remove-own")
        assert session.calls[0]["json"]["remove"] == remote_mod.remove_request_to_json(self.REQUEST)

    def test_an_answer_without_the_removed_list_is_unreadable(self):
        remote, _ = _remote(_envelope({}))
        remote._client.capabilities = ["remove_own_markers"]
        with pytest.raises(AgentError):
            remote.remove_own_rows(self.REQUEST, deadline=_deadline())

    def test_the_publisher_goes_through_the_node(self):
        def answer(result):
            agent = {"version": "1.3.0", "protocols": [1], "capabilities": ["remove_own_markers"]}
            return FakeResponse(200, {"ok": True, "agent": agent, "result": result})

        remote, session = _remote(
            answer({"item": {**NO_PARTS, "parts": [remote_mod.part_to_json(PART)]}}),
            answer({"removed": ["intro"]}),
        )
        remote.file_checks = lambda *, deadline: CapabilityReport(Capability.READY, "")  # type: ignore[method-assign]
        pub = _publisher(remote)

        assert pub.remove_server_markers("7", {T.INTRO}, previous=[]) == {T.INTRO}
        assert [c["url"].rsplit("/", 1)[-1] for c in session.calls] == ["read", "remove-own"]
