"""The app's mailbox for each node that calls it: hand-outs, confirmations, numbered pieces and give-ups."""

from __future__ import annotations

import itertools

import pytest

from media_preview_generator.nodes.link import wire
from media_preview_generator.nodes.link.hub import Dropped, NoAnswer, NodeLinks, NotCalling
from tests.nodes.link_hub_fakes import APP_URL, NODE, PROCESS, Background, Waits, ask, fake_links, reply


def _send(links: NodeLinks, path: str = "/v1/info", *, connect: float = 3.0, read: float = 10.0):
    return links.send(NODE, "GET", path, None, 1, connect_timeout=connect, read_timeout=read)


def _asking():
    """A real-time hub whose node is asking, with nothing for it yet."""
    waits = Waits()
    links = NodeLinks(wait=waits)
    asking = Background(lambda: ask(links))
    waits.of(asking)
    return links, waits, asking


def _refusal(call) -> str:
    with pytest.raises(wire.Refused) as raised:
        call()
    return raised.value.kind


class TestHandingOut:
    def test_a_message_carries_the_call_and_is_handed_out_once(self):
        links, waits, asking = _asking()
        calling = Background(
            lambda: links.send(NODE, "POST", "/v1/tasks", {"op": "x"}, 1, connect_timeout=3, read_timeout=5)
        )

        [message] = asking.result()

        assert message == {
            "id": message["id"],
            "method": "POST",
            "path": "/v1/tasks",
            "body": {"op": "x"},
            "protocol": 1,
        }
        again = Background(lambda: ask(links, [message["id"]]))
        waits.of(again)
        links.bye(NODE, PROCESS)
        assert again.result() == []
        reply(links, message["id"])
        assert calling.result().status == 200

    def test_one_handed_into_a_dead_connection_outlasts_its_read_timeout(self):
        links, clock = fake_links()
        clock.real = waits = Waits()
        asking = Background(lambda: ask(links))
        waits.of(asking)
        calling = Background(lambda: _send(links, read=10.0))
        [message] = asking.result()

        # The node notices after its own read timeout and tries again a moment later.
        clock.now += wire.NEXT_READ_TIMEOUT_S + wire.RETRY_DELAYS_S[0]

        assert ask(links) == [message]
        reply(links, message["id"])
        assert calling.result().status == 200

    def test_messages_the_node_did_not_confirm_go_out_again_first_and_in_order(self):
        links, waits, asking = _asking()
        first = Background(lambda: _send(links, "/v1/first"))
        [one] = asking.result()
        second = Background(lambda: _send(links, "/v1/second"))
        waits.of(second)

        # The answer with the first one never arrived: the node asks again without naming it.
        handed = ask(links)

        assert handed[0] == one
        assert [m["path"] for m in handed] == ["/v1/first", "/v1/second"]
        for message in handed:
            reply(links, message["id"])
        assert [call.result().status for call in (first, second)] == [200, 200]

    def test_a_message_whose_caller_gave_up_is_never_handed_out(self):
        links, _clock = fake_links()
        ask(links)

        with pytest.raises(NotCalling):
            _send(links, connect=3)

        assert ask(links) == []

    @pytest.mark.parametrize("confirmed", [True, False])
    def test_one_handed_out_and_never_answered_may_have_run_and_is_forgotten(self, confirmed):
        links, clock = fake_links()
        clock.real = waits = Waits()
        asking = Background(lambda: ask(links))
        waits.of(asking)
        calling = Background(lambda: _send(links))
        waits.of(calling)
        [message] = asking.result()
        waits.of(calling)  # for the node to say it got it
        clock.real = None  # from here every wait passes at once
        if confirmed:
            ask(links, [message["id"]])
        else:
            clock.now += wire.GONE_S + 1
            assert ask(links) == [message]  # handed out again, which wakes the call past its time

        with pytest.raises(NoAnswer):
            calling.result()

        assert _refusal(lambda: reply(links, message["id"])) == wire.KIND_GONE
        assert ask(links) == []

    def test_a_newer_request_wakes_the_older_one_which_answers_nothing(self):
        links, waits, older = _asking()

        newer = Background(lambda: ask(links))

        assert older.result() == []
        waits.of(newer)
        links.bye(NODE, PROCESS)
        assert newer.result() == []

    def test_a_request_is_held_for_the_hold_time_and_answers_nothing(self):
        links, clock = fake_links()

        assert ask(links) == []

        assert clock.now == 1000.0 + wire.HOLD_S


class TestConnected:
    def test_a_node_that_is_not_calling_refuses_at_once(self):
        links, clock = fake_links()

        with pytest.raises(NotCalling):
            _send(links)

        assert clock.now == 1000.0

    def test_it_stays_connected_for_the_gone_time_after_its_last_request(self):
        links, clock = fake_links()
        ask(links)

        clock.now = 1000.0 + wire.GONE_S
        assert links.connected(NODE)
        clock.now += 0.001
        assert not links.connected(NODE)

    def test_a_waiting_request_counts_however_long_it_has_waited(self):
        links, clock = fake_links()
        clock.real = Waits()
        waiting = Background(lambda: ask(links))
        clock.real.of(waiting)
        clock.now += 10 * wire.GONE_S

        assert links.connected(NODE)

        links.bye(NODE, PROCESS)
        assert waiting.result() == []
        assert not links.connected(NODE)

    def test_a_second_process_is_refused_while_the_first_is_connected(self):
        links, _clock = fake_links()
        ask(links)

        assert _refusal(lambda: ask(links, process="other")) == wire.KIND_OTHER_MACHINE

    @pytest.mark.parametrize("how", ["bye", "silence"])
    def test_a_second_process_takes_over_once_the_first_is_gone(self, how):
        links, clock = fake_links()
        ask(links)
        if how == "bye":
            links.bye(NODE, PROCESS)
        else:
            clock.now += wire.GONE_S + 1

        assert ask(links, process="other") == []

    def test_bye_from_another_process_changes_nothing(self):
        links, _clock = fake_links()
        ask(links)

        links.bye(NODE, "other")

        assert links.connected(NODE)

    def test_the_listener_hears_each_time_a_node_connects(self):
        links, clock = fake_links()
        heard: list[str] = []
        links.on_connected(heard.append)
        links.on_connected(heard.append)

        ask(links)
        ask(links)
        assert heard == [NODE]

        clock.now += wire.GONE_S + 1
        ask(links)
        links.bye(NODE, PROCESS)
        ask(links, process="other")
        assert heard == [NODE, NODE, NODE]

    def test_it_remembers_when_the_node_last_called_and_where(self):
        ticks = itertools.count(0, 100)
        links = NodeLinks(clock=lambda: next(ticks), wall_clock=lambda: 5000.0, wait=lambda _cond, _seconds: None)
        assert (links.last_called(NODE), links.app_url(NODE)) == (None, "")

        ask(links)
        links.bye(NODE, PROCESS)

        assert (links.last_called(NODE), links.app_url(NODE)) == (5000.0, APP_URL)


def _handed(links, asking):
    """A call on its way, and the id of the message the node got for it."""
    calling = Background(lambda: _send(links))
    [message] = asking.result()
    return calling, message["id"]


class TestPieces:
    def test_the_answer_arrives_in_order_and_a_repeat_is_dropped(self):
        links, _waits, asking = _asking()
        calling, message_id = _handed(links, asking)

        reply(links, message_id, 0, b"ab", last=False)
        reply(links, message_id, 0, b"ab", last=False)
        reply(links, message_id, 1, b"cd")
        reply(links, message_id, 1, b"cd")
        answer = calling.result()

        assert (answer.status, answer.content_type) == (200, "application/json")
        assert [answer.read(n, 1) for n in (1, 10, 10, 10)] == [b"a", b"b", b"cd", b""]

    def test_a_piece_beyond_the_next_one_is_refused(self):
        links, _waits, asking = _asking()
        calling, message_id = _handed(links, asking)
        reply(links, message_id, 0, last=False)

        assert _refusal(lambda: reply(links, message_id, 2)) == wire.KIND_REQUEST
        calling.result().close()

    def test_full_up_the_node_waits_then_is_told_to_send_it_again(self):
        links, clock = fake_links()
        ask(links)
        clock.real = Waits()
        calling = Background(lambda: _send(links))
        clock.real.of(calling)
        [message] = ask(links)
        for number in range(wire.PIECES_AHEAD):
            reply(links, message["id"], number, b"x", last=False)
        answer = calling.result()
        clock.real = None
        before = clock.now

        assert _refusal(lambda: reply(links, message["id"], wire.PIECES_AHEAD, b"y")) == wire.KIND_BUSY

        assert clock.now - before == pytest.approx(wire.PIECE_HOLD_S)
        assert answer.read(10, 1) == b"x"
        reply(links, message["id"], wire.PIECES_AHEAD, b"y")

    def _blocked(self):
        """A node's piece waiting for room in a full mailbox."""
        links, waits, asking = _asking()
        calling, message_id = _handed(links, asking)
        for number in range(wire.PIECES_AHEAD):
            reply(links, message_id, number, b"x", last=False)
        answer = calling.result()
        blocked = Background(lambda: reply(links, message_id, wire.PIECES_AHEAD, b"y"))
        waits.of(blocked)
        return answer, blocked

    def test_reading_makes_room_for_a_waiting_piece(self):
        answer, blocked = self._blocked()

        answer.read(10, 1)

        assert blocked.result() is None

    def test_a_reader_that_closes_early_wakes_a_waiting_piece_as_gone(self):
        answer, blocked = self._blocked()

        answer.close()

        assert _refusal(blocked.result) == wire.KIND_GONE

    def test_a_reader_waits_no_longer_than_its_read_timeout(self):
        links, _waits, asking = _asking()
        calling, message_id = _handed(links, asking)
        reply(links, message_id, last=False, data=b"")
        answer = calling.result()

        with pytest.raises(NoAnswer):
            answer.read(10, 0.05)

    @pytest.mark.parametrize(("node", "process"), [("node-2", "p2"), (NODE, "other")])
    def test_only_the_node_and_process_it_was_handed_to_can_answer(self, node, process):
        links, _waits, asking = _asking()
        calling, message_id = _handed(links, asking)

        assert _refusal(lambda: reply(links, message_id, node=node, process=process)) == wire.KIND_GONE

        reply(links, message_id)
        assert calling.result().status == 200


class TestForget:
    def test_it_wakes_the_reader_and_the_waiting_request(self):
        links, waits, asking = _asking()
        calling, message_id = _handed(links, asking)
        reply(links, message_id, last=False)
        answer = calling.result()
        waiting = Background(lambda: ask(links, [message_id]))
        waits.of(waiting)

        links.forget(NODE)

        assert waiting.result() == []
        assert not links.connected(NODE)
        assert answer.read(10, 1) == b"{}"
        with pytest.raises(Dropped):
            answer.read(10, 1)
        assert _refusal(lambda: reply(links, message_id, 1)) == wire.KIND_GONE

    def test_a_request_whose_key_was_checked_before_it_opens_no_mailbox(self):
        links, _clock = fake_links()
        checked_at = links.generation(NODE)
        links.forget(NODE)

        with pytest.raises(wire.Refused) as refused:
            links.next(NODE, "old machine", [], APP_URL, generation=checked_at)

        assert refused.value.kind == wire.KIND_AUTH
        assert links.last_called(NODE) is None
        assert ask(links, process="new machine") == []  # not "another machine is connected"

    def test_a_call_still_queued_learns_nothing_ran(self):
        links, clock = fake_links()
        ask(links)
        clock.real = Waits()
        calling = Background(lambda: _send(links))
        clock.real.of(calling)

        links.forget(NODE)

        with pytest.raises(NotCalling):
            calling.result()
