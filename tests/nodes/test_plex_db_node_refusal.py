"""Nothing reaches a Plex database node that is turned off (or that the server has no record of), nor one the
registry holds back (a new id it can't confirm, or an id no check has heard yet since the app started).

Every path that resolves a server's Plex database node is covered: markers (``plex_database``), chapters
(``plex_chapters._context``), loudness (``create_loudness_db``) and Library Health (``library_health.plex._open_db``).
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from media_preview_generator.library_health import plex as health_plex
from media_preview_generator.loudness import plex_db as loudness_db
from media_preview_generator.loudness.guard import RemoteLoudnessDb, create_loudness_db, loudness_capability
from media_preview_generator.loudness.job import LoudnessContext
from media_preview_generator.markers import pipeline_facts
from media_preview_generator.markers.publishers import plex_chapters
from media_preview_generator.markers.settings import load_server
from media_preview_generator.nodes import registry as reg
from media_preview_generator.nodes.client import NodeProtocolError, NodeUnreachableError
from media_preview_generator.nodes.protocol import KIND_WRONG_NODE, NODE_UID_HEADER, ROLE_PLEX_DB
from media_preview_generator.nodes.registry import get_registry
from media_preview_generator.plex_db import errors
from media_preview_generator.plex_db.database import LOUDNESS_CAPABILITY
from media_preview_generator.plex_db.errors import Capability, PublishError
from media_preview_generator.plex_db.remote import (
    AGENT_DISABLED,
    AGENT_NO_NODE,
    AGENT_UNCONFIRMED_NODE,
    AGENT_UNREACHABLE,
    AgentClient,
    AgentError,
    AgentUnreachableError,
    RemotePlexDb,
    plex_database,
)
from tests.loudness.plex_fixture import FIELDS
from tests.markers.pipeline_helpers import _ctx
from tests.nodes import plex_db_refusal_harness
from tests.nodes.fake_answers import fake_answer
from tests.nodes.plex_db_harness import plex_server
from tests.nodes.plex_db_refusal_harness import CELLS, MARKERS, MESSAGES, NODE, OTHER_NODE, REPOINTED, _cfg
from tests.nodes.registry_harness import Harness, _info, check_now

held = plex_db_refusal_harness.held
node = plex_db_refusal_harness.node

# A paused node, or one still to be checked, reads as one that doesn't answer: the job waits for it.
WAITS = (AGENT_DISABLED, AGENT_UNREACHABLE)


def _assert_says_nothing_was_sent(report: errors.CapabilityReport, refused: str) -> None:
    """Every feature's report has the same keys, whichever of them its reader looks at."""
    said = {key: report.details.get(key, False) for key in ("node_refused", "node_waits")}
    assert said == {"node_refused": True, "node_waits": refused in WAITS}


@pytest.mark.parametrize(("enabled", "refused"), CELLS)
def test_markers(node, enabled, refused):
    node(enabled=enabled[0], held=enabled[1])
    session = MagicMock()
    db = plex_database(load_server(MARKERS, "plex"), path_provider=lambda: "/local/db", label="Home", session=session)
    assert isinstance(db, RemotePlexDb)
    if refused is None:
        assert db._client.refusal() is None
        return
    report = db.file_checks(deadline=1e12)
    assert report.state is Capability.AGENT_UNAVAILABLE
    assert report.message.startswith(MESSAGES[refused])
    assert report.details["agent"]["state"] == refused
    _assert_says_nothing_was_sent(report, refused)
    session.post.assert_not_called()
    session.get.assert_not_called()


@pytest.mark.parametrize(("enabled", "refused"), CELLS)
def test_chapters(node, monkeypatch, enabled, refused):
    node(enabled=enabled[0], held=enabled[1])
    monkeypatch.setattr(plex_chapters, "_server_identity", lambda server, plex, reuse_recent: ("machine", "1.43"))
    config = SimpleNamespace(markers=MARKERS, output={})
    if refused is None:
        backend, *_ = plex_chapters._context(MagicMock(), config)
        assert isinstance(backend, AgentClient) and backend.url == NODE["url"]
        return
    with pytest.raises(errors.ChapterError) as caught:
        plex_chapters._context(MagicMock(), config)
    assert str(caught.value).startswith(MESSAGES[refused])
    assert caught.value.state is Capability.AGENT_UNAVAILABLE


@pytest.mark.parametrize(("enabled", "refused"), CELLS)
def test_loudness(node, tmp_path, monkeypatch, enabled, refused):
    node(enabled=enabled[0], held=enabled[1])
    sent = MagicMock(side_effect=AssertionError("nothing may be sent"))
    monkeypatch.setattr("requests.Session.post", sent)
    monkeypatch.setattr("requests.Session.get", sent)
    server = plex_server()
    cfg = _cfg(tmp_path)
    db = create_loudness_db(cfg, server)
    assert isinstance(db, RemoteLoudnessDb)
    if refused is None:
        assert db._remote._client.refusal() is None
        return
    report = loudness_capability(server, cfg)
    assert report.state is (Capability.UNREACHABLE if refused in WAITS else Capability.AGENT_UNAVAILABLE)
    assert report.message.startswith(MESSAGES[refused])
    _assert_says_nothing_was_sent(report, refused)
    sent.assert_not_called()


@pytest.mark.parametrize(("enabled", "refused"), CELLS)
def test_library_health(node, tmp_path, monkeypatch, enabled, refused):
    node(enabled=enabled[0], held=enabled[1])
    sent = MagicMock(side_effect=AssertionError("nothing may be sent"))
    monkeypatch.setattr("requests.Session.post", sent)
    monkeypatch.setattr("requests.Session.get", sent)
    db = health_plex._open_db(_cfg(tmp_path))
    assert isinstance(db, RemotePlexDb)
    if refused is None:
        assert db._client.refusal() is None
        return
    assert health_plex._node_refusal(db).startswith(MESSAGES[refused])
    sent.assert_not_called()


def test_a_node_record_that_is_gone_is_refused_with_a_message_naming_the_fix(node, tmp_path):
    from media_preview_generator.web.settings_manager import get_settings_manager

    node(enabled=True)
    get_settings_manager().set("nodes", [])
    db = plex_database(load_server(MARKERS, "plex"), path_provider=lambda: "/local/db", label="Home")
    report = db.file_checks(deadline=1e12)
    assert report.state is Capability.AGENT_UNAVAILABLE
    assert report.message == "This server has no Plex database node on the Nodes page. Choose one in Edit → Connection."
    assert report.details["agent"]["state"] == AGENT_NO_NODE


class TestLoudnessWithoutANode:
    """What the user sees when loudness is switched on through a node that can't be resolved."""

    def test_switched_on_without_a_node_chosen(self, node, tmp_path):
        node(enabled=True)
        cfg = _cfg(tmp_path)
        cfg.markers = {"plex": {"agent": {"enabled": True}}}
        report = loudness_capability(MagicMock(), cfg)
        # Kept switched on with no node (as v24 leaves a helper it couldn't move): refused like a removed node.
        assert report.state is Capability.AGENT_UNAVAILABLE
        assert report.message == (
            "This server has no Plex database node on the Nodes page. Choose one in Edit → Connection."
        )

    def test_switched_on_with_a_node_that_was_removed(self, node, tmp_path):
        from media_preview_generator.web.settings_manager import get_settings_manager

        node(enabled=True)
        get_settings_manager().set("nodes", [])
        server = plex_server()
        report = loudness_capability(server, _cfg(tmp_path))
        assert report.state is Capability.AGENT_UNAVAILABLE
        assert report.message.startswith("This server has no Plex database node on the Nodes page.")


class TestTurnedOffAfterTheDatabaseWasOpened:
    """A job keeps its database for its whole run: turning the node off mid-job has to stop the very next request,
    not the next job's."""

    @pytest.fixture
    def nothing_sent(self, monkeypatch):
        sent = MagicMock(side_effect=AssertionError("nothing may be sent"))
        monkeypatch.setattr("requests.Session.post", sent)
        monkeypatch.setattr("requests.Session.get", sent)
        return sent

    def test_markers(self, node, nothing_sent):
        node(enabled=True)
        db = plex_database(load_server(MARKERS, "plex"), path_provider=lambda: "/local/db", label="Home")
        node(enabled=False)
        report = db.file_checks(deadline=1e12)
        assert report.state is Capability.AGENT_UNAVAILABLE and report.message.startswith(MESSAGES[AGENT_DISABLED])
        assert report.details["agent"]["state"] == AGENT_DISABLED
        nothing_sent.assert_not_called()

    def test_chapters(self, node, nothing_sent, monkeypatch):
        node(enabled=True)
        monkeypatch.setattr(plex_chapters, "_server_identity", lambda server, plex, reuse_recent: ("machine", "1.43"))
        backend, *_ = plex_chapters._context(MagicMock(), SimpleNamespace(markers=MARKERS, output={}))
        node(enabled=False)
        with pytest.raises(AgentError) as caught:
            backend.post("/v1/chapters/write", {}, timeout=1)
        assert str(caught.value).startswith(MESSAGES[AGENT_DISABLED])
        nothing_sent.assert_not_called()

    def test_loudness(self, node, nothing_sent, tmp_path):
        node(enabled=True)
        server = plex_server()
        db = create_loudness_db(_cfg(tmp_path), server)
        node(enabled=False)
        with pytest.raises(PublishError) as caught:
            loudness_db.write_stream(db, 11, FIELDS, deadline=time.monotonic() + 5)
        assert str(caught.value).startswith(MESSAGES[AGENT_DISABLED])
        assert caught.value.state is Capability.UNREACHABLE  # the job tries the file again (loudness/job.py)
        nothing_sent.assert_not_called()

    def test_library_health(self, node, nothing_sent, tmp_path):
        node(enabled=True)
        db = health_plex._open_db(_cfg(tmp_path))
        node(enabled=False)
        assert health_plex._node_refusal(db).startswith(MESSAGES[AGENT_DISABLED])
        nothing_sent.assert_not_called()

    def test_turned_back_on_it_is_used_again(self, node, nothing_sent):
        node(enabled=False)
        db = plex_database(load_server(MARKERS, "plex"), path_provider=lambda: "/local/db", label="Home")
        assert db.file_checks(deadline=1e12).details["agent"]["state"] == AGENT_DISABLED
        node(enabled=True)
        assert db._client.refusal() is None


def _ok_answer(capabilities: tuple[str, ...] = ()) -> requests.Response:
    agent = {"version": "1.3.0", "protocols": [1, 2], "capabilities": list(capabilities)}
    body = {"ok": True, "agent": agent, "result": {}}
    return fake_answer(200, json.dumps(body).encode())


class TestNodeEditedAfterTheDatabaseWasOpened:
    """Editing a node's address or key clears its saved id. A job that opened the database before the edit sends its
    next request to the new address with the new key: one without the id at the old address would run on any machine
    there that has the key."""

    EDITED = {"url": "http://new-host.lan:9494", "key": "new-key", "node_uid": None}

    def _edit(self) -> None:
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set("nodes", [{**NODE, **self.EDITED}])

    def _assert_sent_to_the_edited_node(self, session: MagicMock) -> None:
        assert [c.args[0] for c in session.post.call_args_list if c.args[0].startswith(NODE["url"])] == []
        sent = session.post.call_args
        assert sent.args[0].startswith(self.EDITED["url"])
        assert sent.kwargs["headers"]["Authorization"] == f"Bearer {self.EDITED['key']}"
        assert NODE_UID_HEADER not in sent.kwargs["headers"]

    def test_markers(self, node):
        node(enabled=True)
        session = MagicMock()
        session.post.return_value = _ok_answer()
        session.get.return_value = _ok_answer()
        db = plex_database(
            load_server(MARKERS, "plex"), path_provider=lambda: "/local/db", label="Home", session=session
        )
        self._edit()
        db._client.post("/v1/item/read", {}, timeout=1)
        self._assert_sent_to_the_edited_node(session)

    def test_chapters(self, node, monkeypatch):
        node(enabled=True)
        monkeypatch.setattr(plex_chapters, "_server_identity", lambda server, plex, reuse_recent: ("machine", "1.43"))
        backend, *_ = plex_chapters._context(MagicMock(), SimpleNamespace(markers=MARKERS, output={}))
        session = MagicMock()
        session.post.return_value = _ok_answer()
        session.get.return_value = _ok_answer()
        backend._session = session
        self._edit()
        backend.post("/v1/chapters/check", {}, timeout=1)
        self._assert_sent_to_the_edited_node(session)


class TestServerRepointedAfterTheDatabaseWasOpened:
    """A job opens a server's database through the node the server named when the job started. Choosing another node
    (or none) in Edit → Connection while it runs sends nothing more through the old one: its work waits for a run that
    opens the new choice. The old node's Plex identifier can't be relied on to refuse it, as a node beside a Plex in a
    custom folder reports none."""

    CHOICES = [
        pytest.param({"enabled": True, "node_id": "n2"}, id="another-node"),
        pytest.param({"enabled": False, "node_id": "n1"}, id="no-node"),
    ]

    @pytest.fixture
    def repoint(self, node):
        from media_preview_generator.web.settings_manager import get_settings_manager

        node(enabled=True)
        sm = get_settings_manager()
        sm.set("nodes", [NODE, OTHER_NODE])

        def save(agent: dict) -> None:
            markers = {**MARKERS, "plex": {**MARKERS["plex"], "agent": agent}}
            sm.set("media_servers", [{"id": "p1", "type": "plex", "name": "Home", "enabled": True, "markers": markers}])

        save(MARKERS["plex"]["agent"])
        return save

    @staticmethod
    def _saved_settings():
        from media_preview_generator.web.settings_manager import get_settings_manager

        return load_server(get_settings_manager().get("media_servers")[0]["markers"], "plex")

    @pytest.mark.parametrize("agent", CHOICES)
    def test_markers(self, repoint, tmp_path, agent):
        from media_preview_generator.markers.publishers.factory import publisher_for

        publisher = publisher_for(MagicMock(), _cfg(tmp_path), settings_provider=self._saved_settings)
        session = MagicMock()
        session.post.return_value = _ok_answer()
        session.get.return_value = _ok_answer()
        publisher._db._client._session = session
        publisher._db._client.post("/v1/item/read", {}, timeout=1)
        assert session.post.call_args.args[0].startswith(NODE["url"])

        repoint(agent)
        with pytest.raises(AgentUnreachableError) as caught:
            publisher._db._client.post("/v1/item/read", {}, timeout=1)
        assert str(caught.value).startswith(REPOINTED)
        assert session.post.call_count == 1

    @pytest.mark.parametrize("agent", CHOICES)
    def test_chapters(self, repoint, monkeypatch, agent):
        monkeypatch.setattr(plex_chapters, "_server_identity", lambda server, plex, reuse_recent: ("machine", "1.43"))
        server = MagicMock()
        server.server_config = SimpleNamespace(id="p1", markers=MARKERS, output={})
        backend, *_ = plex_chapters._context(server)
        session = MagicMock()
        session.post.return_value = _ok_answer()
        session.get.return_value = _ok_answer()
        backend._session = session
        backend.post("/v1/chapters/check", {}, timeout=1)
        assert session.post.call_args.args[0].startswith(NODE["url"])

        repoint(agent)
        with pytest.raises(AgentUnreachableError) as caught:
            backend.post("/v1/chapters/register", {}, timeout=1)
        assert str(caught.value).startswith(REPOINTED)
        assert session.post.call_count == 1
        # The job's next file opens through the same (old) settings: refused before anything is sent.
        with pytest.raises(errors.ChapterError) as caught:
            plex_chapters._context(server)
        assert str(caught.value).startswith(REPOINTED)

    @pytest.mark.parametrize("agent", CHOICES)
    def test_loudness(self, repoint, monkeypatch, tmp_path, agent):
        from media_preview_generator.loudness.job import LoudnessContext

        sent = MagicMock(return_value=_ok_answer(capabilities=(LOUDNESS_CAPABILITY,)))
        monkeypatch.setattr("requests.Session.post", sent)
        monkeypatch.setattr("requests.Session.get", sent)
        registry = MagicMock()
        registry.get.return_value = plex_server()
        db, _why = LoudnessContext(registry=registry, ffmpeg="ffmpeg").db(_cfg(tmp_path))
        assert sent.call_args.args[0].startswith(NODE["url"])
        before = sent.call_count

        repoint(agent)
        with pytest.raises(PublishError) as caught:
            loudness_db.write_stream(db, 11, FIELDS, deadline=time.monotonic() + 5)
        assert str(caught.value).startswith(REPOINTED)
        assert sent.call_count == before

    def test_the_same_node_kept_is_used(self, repoint, tmp_path):
        from media_preview_generator.markers.publishers.factory import publisher_for

        publisher = publisher_for(MagicMock(), _cfg(tmp_path), settings_provider=self._saved_settings)
        repoint({"enabled": True, "node_id": "n1"})
        assert publisher._db._client.refusal() is None

    def test_a_check_of_settings_not_saved_yet_is_not_refused(self, repoint, tmp_path):
        """The Edit tab checks the node the user just picked, before it is saved."""
        from media_preview_generator.markers.publishers.factory import publisher_for

        picked = {**MARKERS, "plex": {**MARKERS["plex"], "agent": {"enabled": True, "node_id": "n2"}}}
        publisher = publisher_for(MagicMock(), _cfg(tmp_path), settings=load_server(picked, "plex"))
        assert publisher._db._client.refusal() is None
        assert publisher._db._client.url == OTHER_NODE["url"]


@pytest.mark.parametrize(
    ("enabled", "held", "state"),
    [(True, AGENT_UNREACHABLE, AGENT_UNREACHABLE), (False, None, AGENT_DISABLED)],
    ids=["still-to-be-checked", "paused"],
)
def test_a_node_checked_or_resumed_later_is_refused_as_not_answering_so_the_work_waits(node, enabled, held, state):
    """Each feature waits for a node that doesn't answer (loudness waits, chapters retry); a refusal fails the file."""
    node(enabled=enabled, held=held)
    session = MagicMock()
    db = plex_database(load_server(MARKERS, "plex"), path_provider=lambda: "/local/db", label="Home", session=session)
    with pytest.raises(AgentUnreachableError) as caught:
        db._client.post("/v1/item/read", {}, timeout=1)
    assert str(caught.value).startswith(MESSAGES[state])
    assert db._client.state == state
    session.post.assert_not_called()


def _wrong_node_answer() -> requests.Response:
    body = {"ok": False, "agent": {"version": "1.3.0", "protocols": [1, 2]}, "error": {"kind": KIND_WRONG_NODE}}
    return fake_answer(409, json.dumps(body).encode())


def test_markers_name_the_saved_id_and_another_machine_there_has_the_node_checked_again(node):
    node(enabled=True)
    session = MagicMock()
    session.post.return_value = _wrong_node_answer()
    session.get.return_value = _ok_answer()
    db = plex_database(load_server(MARKERS, "plex"), path_provider=lambda: "/local/db", label="Home", session=session)

    with pytest.raises(AgentUnreachableError):
        db.item_exists(7, deadline=time.monotonic() + 5)

    assert session.post.call_args.kwargs["headers"][NODE_UID_HEADER] == NODE["node_uid"]
    get_registry().report_unavailable.assert_called_once_with(NODE["id"])


def test_chapters_name_the_saved_id_and_another_machine_there_has_the_node_checked_again(node, monkeypatch):
    node(enabled=True)
    monkeypatch.setattr(plex_chapters, "_server_identity", lambda server, plex, reuse_recent: ("machine", "1.43"))
    backend, *_ = plex_chapters._context(MagicMock(), SimpleNamespace(markers=MARKERS, output={}))
    session = MagicMock()
    session.post.return_value = _wrong_node_answer()
    session.get.return_value = _ok_answer()
    backend._session = session

    with pytest.raises(AgentUnreachableError):
        backend.post("/v1/chapters/check", {}, timeout=1)

    assert session.post.call_args.kwargs["headers"][NODE_UID_HEADER] == NODE["node_uid"]
    get_registry().report_unavailable.assert_called_once_with(NODE["id"])


class TestAHeldNodeIsUsedOnceACheckConfirmsIt:
    """A Plex database node that was down (the Plex host rebooted) is held after it answers again, until the
    registry's check hears its saved id, at most ``WAITING_RECHECK_S`` later. A markers job that asked in that window
    was told "Checking ... nothing is lost", and kept that answer for the capability cache's five minutes: every file
    was skipped although the node was confirmed seconds later."""

    def test_a_markers_job_writes_once_the_check_confirms_the_node_it_asked_about_while_held(self, held):
        harness, config, publisher, _session = held
        client = harness.client()
        client.default_info = NodeUnreachableError("down")
        check_now(harness.registry, "n1")  # the Plex host rebooted: no answer, the node's next check is backed off
        back = _info(uid="uid-1", roles=(ROLE_PLEX_DB,))
        back["plex_db"] = {"machine_identifier": ""}
        client.default_info = back  # it answers again, with the saved id

        ctx = _ctx(MagicMock(), MagicMock())
        first = pipeline_facts.cached_capability(ctx, config, publisher)  # the job's first file, before that check
        assert first.state is Capability.AGENT_UNAVAILABLE
        assert "nothing is lost" in first.message

        harness.clock.now += reg.WAITING_RECHECK_S
        check_now(harness.registry, "n1")  # the check the hold brought forward hears the saved id
        assert harness.registry.plex_db_hold("n1") is None

        again = pipeline_facts.cached_capability(ctx, config, publisher)  # the job's next file
        assert again.ready, f"still the held answer: {again.state.value}: {again.message}"

    def test_a_node_that_did_not_answer_is_asked_again_for_the_job_s_next_file(self, held):
        harness, config, publisher, session = held
        check_now(harness.registry, "n1")  # heard with its saved id: nothing held
        session.stopped = True  # the node's host is unplugged
        ctx = _ctx(MagicMock(), MagicMock())
        down = pipeline_facts.cached_capability(ctx, config, publisher)
        assert down.state is Capability.AGENT_UNAVAILABLE and "nothing is lost" in down.message

        session.stopped = False  # back before the registry's next check
        assert pipeline_facts.cached_capability(ctx, config, publisher).ready


def _plex_db_info(uid: str, machine: str) -> dict:
    info = _info(uid=uid, roles=(ROLE_PLEX_DB,))
    info["plex_db"] = {"machine_identifier": machine}
    info["agent"] = {"version": "1.3.0", "protocols": [1, 2], "capabilities": []}
    return info


def _save_node(harness: Harness, **fields) -> None:
    """Change the node's record in settings and in the registry's copy, as the Nodes page does."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    sm = get_settings_manager()
    nodes = sm.nodes
    nodes[0].update(fields)
    sm.update_nodes(nodes)
    harness.change(**fields)


# What stops the node's work, and how the user (or the registry's next check) lifts it.
REFUSALS = {
    "another-machine-at-its-address-then-it-left": AGENT_UNCONFIRMED_NODE,
    "rolled-back-to-1.1.2-then-updated": AGENT_UNCONFIRMED_NODE,
    "turned-off-then-on": AGENT_DISABLED,
    "recreated-then-its-key-typed-again": AGENT_UNCONFIRMED_NODE,
}


def _refuse(harness: Harness, refusal: str) -> None:
    client = harness.client()
    if refusal == "turned-off-then-on":
        _save_node(harness, enabled=False)
    elif refusal == "rolled-back-to-1.1.2-then-updated":
        client.default_info = NodeProtocolError("no /v1/info")  # 1.1.2 has no /v1/info, so it gives no id
        harness.legacy = ("connected", "1.1.2")
    else:  # another machine took the address with the same key, or the node lost its /config: a new id
        client.default_info = _plex_db_info("uid-2", "plex-b")
    check_now(harness.registry, "n1")


def _lift(harness: Harness, refusal: str) -> None:
    client = harness.client()
    if refusal == "turned-off-then-on":
        _save_node(harness, enabled=True)
    elif refusal == "recreated-then-its-key-typed-again":
        _save_node(harness, node_uid=None)
    else:
        client.default_info = _plex_db_info("uid-1", "plex-a")  # the saved machine answers there again
        harness.clock.now += reg.WAITING_RECHECK_S
    check_now(harness.registry, "n1")


class TestARefusalLiftedWhileAJobRunsReachesItsNextFile:
    """A node this app refuses (turned off, or a new id or none held until the saved machine answers or its key is
    typed again) is lifted by the Nodes page or the registry's next check, not by the node. A job that kept the
    refusal (markers' capability cache, loudness's recheck delay) skipped or failed files after it was lifted."""

    @pytest.fixture
    def refused(self, held, request):
        harness, config, publisher, _session = held
        harness.client().default_info = _plex_db_info("uid-1", "plex-a")
        check_now(harness.registry, "n1")
        assert harness.registry.plex_db_hold("n1") is None
        _refuse(harness, request.param)
        return harness, config, publisher, request.param

    @pytest.mark.parametrize("refused", list(REFUSALS), indirect=True)
    def test_a_markers_job_writes_the_next_file(self, refused):
        harness, config, publisher, refusal = refused
        ctx = _ctx(MagicMock(), MagicMock())
        first = pipeline_facts.cached_capability(ctx, config, publisher)
        assert first.state is Capability.AGENT_UNAVAILABLE
        assert first.details["agent"]["state"] == REFUSALS[refusal]

        _lift(harness, refusal)
        assert harness.registry.plex_db_hold("n1") is None

        again = pipeline_facts.cached_capability(ctx, config, publisher)
        assert again.ready, f"still the lifted refusal: {again.state.value}: {again.message}"

    @pytest.mark.parametrize("refused", list(REFUSALS), indirect=True)
    def test_a_loudness_job_writes_the_next_file(self, refused):
        harness, config, publisher, refusal = refused
        ctx = LoudnessContext(registry=MagicMock(), ffmpeg="ffmpeg")
        ctx._dbs[config.id] = RemoteLoudnessDb(MagicMock(), publisher._db, server_name="Plex")
        _db, why = ctx.db(config)
        paused = REFUSALS[refusal] == AGENT_DISABLED  # the file waits; another refusal fails it
        assert why and ctx._states[config.id] is (Capability.UNREACHABLE if paused else Capability.AGENT_UNAVAILABLE)

        _lift(harness, refusal)

        _db, why = ctx.db(config)
        assert why == "", f"still the lifted refusal: {why}"
