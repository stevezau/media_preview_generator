"""The registry and the executor with a node that calls the app."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from media_preview_generator.nodes import executor, protocol
from media_preview_generator.nodes import registry as reg
from media_preview_generator.nodes.client import UNREACHABLE_NOT_CALLING, NodeAddress, NodeUnreachableError
from media_preview_generator.nodes.executor import NodeUnavailableError
from media_preview_generator.nodes.link import wire
from media_preview_generator.nodes.link.session import link_address
from media_preview_generator.nodes.settings import linked_record
from tests.helpers.waiting import wait_for
from tests.nodes.executor_fakes import NODE_ID, NODE_NAME, FakeRegistry, ScriptedClient, finished, running, unreachable
from tests.nodes.link_hub_fakes import APP_URL, CALLED_AT, FakeClock
from tests.nodes.registry_fakes import FakeNode, node_info, record
from tests.nodes.registry_harness import Harness, check_now

pytest_plugins = ["tests.helpers.node_link_fixtures"]


def _linked(**fields):
    return {**linked_record(name="gaming-pc", key="k" * 40, node_uid="uid-1"), "id": "n1", **fields}


def _harness(
    records: list[dict], node: FakeNode, built: list[dict] | None = None, pings: list | None = None
) -> Harness:
    def client_factory(saved: dict):
        if built is not None:
            built.append(dict(saved))
        return node

    harness = Harness(
        nodes=records,
        client_factory=client_factory,
        legacy_ping=lambda url, key: (pings if pings is not None else []).append(url) or ("unreachable", ""),
    )
    harness.registry._submit = lambda fn, *args: fn(*args)
    return harness


def _not_calling() -> NodeUnreachableError:
    return NodeUnreachableError("gaming-pc isn't calling this app", reason=UNREACHABLE_NOT_CALLING)


class TestClientFor:
    def test_a_linked_node_gets_a_client_over_the_link(self, links):
        client = reg.client_for(_linked())

        assert client.gone_after_s == reg.LINKED_GONE_AFTER_S
        assert client._address == NodeAddress(link_address("n1"), "", label="gaming-pc")
        with pytest.raises(NodeUnreachableError, match="gaming-pc isn't calling"):
            client.info()

    def test_a_node_by_address_gets_the_client_it_had(self):
        client = reg.client_for(record())

        assert client.gone_after_s is None
        assert client._address == NodeAddress("http://n1:9494", "k")


class TestLinkedNode:
    def test_one_that_never_called_says_so_and_nothing_else_is_asked(self, links):
        node, pings = FakeNode(), []
        node.answer = _not_calling()
        registry = _harness([_linked()], node, pings=pings).registry

        view = check_now(registry, "n1")

        assert view.state == reg.STATE_OFFLINE
        assert (
            view.reason == "gaming-pc hasn't called since this app started. Check that it's on and can reach this app."
        )
        assert pings == []

    @pytest.mark.parametrize(("today", "shown"), [(True, "%H:%M"), (False, "%Y-%m-%d %H:%M")])
    def test_one_that_stopped_calling_names_the_time_and_address(self, links, monkeypatch, today, shown):
        monkeypatch.setenv("TZ", "Asia/Kathmandu")  # the app's clock, not this process's
        called = datetime.fromtimestamp(CALLED_AT, ZoneInfo("Asia/Kathmandu"))

        class Now(datetime):
            @classmethod
            def now(cls, tz=None):
                return called if today else called + timedelta(days=1)

        monkeypatch.setattr(reg, "datetime", Now)
        links.next("n1", "p", [], APP_URL, generation=0)
        node = FakeNode()
        node.answer = _not_calling()
        registry = _harness([_linked()], node).registry
        since = called.strftime(shown)

        assert check_now(registry, "n1").reason == (
            f"gaming-pc hasn't called since {since}. Check that it's on and can reach {APP_URL}."
        )

    def test_connecting_checks_it_at_once(self, links):
        node = FakeNode()
        node.answer = _not_calling()
        registry = _harness([_linked()], node).registry
        assert check_now(registry, "n1").state == reg.STATE_OFFLINE
        node.answer = node_info()
        registry.start()
        try:
            links.next("n1", "p", [], APP_URL, generation=0)

            assert wait_for(lambda: registry.view("n1").state == reg.STATE_READY)
        finally:
            registry.stop()

    def test_a_check_begun_before_it_connected_is_followed_by_another(self, links):
        class ConnectsMidCheck(FakeNode):
            def info(self):
                if self.answer is None:
                    self.answer = node_info()
                    registry.node_connected("n1")
                    raise _not_calling()
                return super().info()

        node = ConnectsMidCheck()
        node.answer = None
        registry = _harness([_linked()], node).registry

        check_now(registry, "n1")

        # The harness's clock stands still: only a check that is due at once can run now.
        registry.start()
        try:
            assert wait_for(lambda: registry.view("n1").state == reg.STATE_READY)
        finally:
            registry.stop()

    def test_an_answer_that_is_not_a_nodes_never_pings_an_old_helper(self, links):
        node, pings = FakeNode(), []
        node.answer = reg.NodeProtocolError("gaming-pc didn't answer as a node")
        registry = _harness([_linked()], node, pings=pings).registry

        view = check_now(registry, "n1")

        assert (view.state, pings) == (reg.STATE_OFFLINE, [])

    def test_moving_to_the_link_is_a_change_of_address(self, links):
        node, built = FakeNode(), []
        harness = _harness([record("n1", key="k" * 40)], node, built=built)
        registry = harness.registry
        check_now(registry, "n1")
        harness.change(connects="node")

        assert registry.view("n1").state == reg.STATE_CONNECTING
        assert [r.get("connects") for r in built] == [None, "node"]

    def test_a_rename_reaches_the_clients_messages(self, links):
        node, built = FakeNode(), []
        harness = _harness([_linked()], node, built=built)
        harness.registry.view("n1")
        harness.change(name="attic")
        harness.registry.view("n1")

        assert [r["name"] for r in built] == ["gaming-pc", "attic"]


class TestExecutorGiveUp:
    """20 s of silence: a linked node keeps its task, one by address has lost it after 12 s."""

    @pytest.mark.parametrize(("gone_after_s", "kept"), [(reg.LINKED_GONE_AFTER_S, True), (None, False)])
    def test_silence(self, tmp_path, monkeypatch, gone_after_s, kept):
        media = tmp_path / "a.mkv"
        media.write_bytes(b"x")
        monkeypatch.setattr(executor, "time", FakeClock())
        monkeypatch.setattr(executor, "_pending_deletes", {})
        silence = [unreachable() for _ in range(20)]
        client = ScriptedClient([running(), *silence, finished(protocol.STATUS_DONE, result={"ok": 1})])
        client.gone_after_s = gone_after_s
        reg.set_registry(FakeRegistry({NODE_ID: client}))

        def call() -> dict:
            with executor.placed_on(executor.Placement(NODE_ID, NODE_NAME)):
                return executor.run_on_node(protocol.OP_INTRO_FINGERPRINT, str(media), {}, gpu=None, cancel_check=None)

        if kept:
            assert call() == {"ok": 1}
        else:
            with pytest.raises(NodeUnavailableError, match="stopped answering"):
                call()


def test_a_linked_nodes_silence_is_given_up_after_the_link_and_before_the_node():
    """Its task must outlive a lost connection, and the node drops a task nobody asks after."""
    assert wire.GONE_S < reg.LINKED_GONE_AFTER_S < protocol.TASK_UNPOLLED_EXPIRY_S
