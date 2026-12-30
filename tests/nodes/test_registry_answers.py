"""NodeRegistry: what it keeps of a node's answer, and what it says about one it can't use."""

from __future__ import annotations

import pytest

from media_preview_generator.nodes import protocol
from media_preview_generator.nodes import registry as reg
from media_preview_generator.nodes.client import NodeAuthError, NodeProtocolError
from media_preview_generator.nodes.settings import normalise_key
from tests.helpers.sign_in import sign_in

from .registry_fakes import APP_VERSION, Nodes, gpu, node_info, record

SHARED_FLASK_APP = True

PLEX_DB_ONLY = (protocol.ROLE_PLEX_DB,)
# Every object in an answer whose fields the registry, the pages or Setup Health read.
BLOCKS = ("node", "platform", "agent", "plex_db", "worker", "worker.cpu", "worker.temp", "worker.ffmpeg")


def _with_junk(block: str, junk: object) -> dict:
    answer = node_info(uid="uid-bad", gpus=(gpu("cuda:0"),))
    holder, _, name = block.rpartition(".")
    (answer[holder] if holder else answer)[name] = junk
    return answer


@pytest.mark.parametrize("junk", [[1], "x", 5], ids=["list", "text", "number"])
@pytest.mark.parametrize("block", BLOCKS)
class TestABlockThatIsntAnObject:
    """A broken or hostile answer of one node made every reader of the node list raise, so no node was listed."""

    def test_every_node_can_still_be_read(self, block, junk):
        nodes = Nodes(record("good", name="good"), record("bad", name="bad"))
        nodes.check(node_info("uid-good"), "good")

        nodes.check(_with_junk(block, junk), "bad")

        assert [view.id for view in nodes.registry.views()] == ["good", "bad"]
        assert nodes.registry.view("good").state == reg.STATE_READY
        assert nodes.registry.details("good").cpu["cores"] == 8
        bad = nodes.registry.details("bad")
        assert isinstance(bad.platform, dict) and isinstance(bad.cpu, dict)

    def test_the_block_is_left_out_of_the_kept_answer(self, block, junk):
        nodes = Nodes(record("bad"))
        nodes.check(_with_junk(block, junk), "bad")

        kept = nodes.registry.details("bad").info
        holder, _, name = block.rpartition(".")
        assert name not in (kept[holder] if holder else kept)

    def test_the_nodes_page_lists_every_node(self, block, junk, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        added = {"added_at": "2026-10-15T00:00:00+00:00"}
        saved = [record("good", name="good", **added), record("bad", name="bad", **added)]
        settings = get_settings_manager()
        settings.update_nodes(saved)
        settings.complete_setup()
        sign_in(client)
        nodes = Nodes(*saved)
        nodes.check(node_info("uid-good"), "good")
        nodes.check(_with_junk(block, junk), "bad")
        reg.set_registry(nodes.registry)
        try:
            answer = client.get("/api/nodes")
        finally:
            reg.set_registry(None)

        assert answer.status_code == 200
        assert [row["id"] for row in answer.get_json()["nodes"]] == ["good", "bad"]


@pytest.mark.parametrize("junk", [[1], "x", None], ids=["list", "text", "null"])
def test_a_malformed_ffmpeg_block_isnt_read_as_a_node_without_ffmpeg(junk):
    assert Nodes().check(_with_junk("worker.ffmpeg", junk)).state == reg.STATE_READY


def test_an_answer_the_check_cant_read_is_offline_for_that_reason():
    """It had no cause, so Setup Health said "isn't answering" above a reason that says it answered."""
    nodes = Nodes()
    view = nodes.check(RecursionError("maximum recursion depth exceeded"))
    assert (view.state, view.cause) == (reg.STATE_OFFLINE, reg.OFFLINE_UNREADABLE)
    assert view.reason.startswith("nuc answered in a way this app couldn't read")
    assert nodes.registry.capacity("n1") == reg.NodeCapacity(False, False, "node offline")


def test_the_refused_key_message_says_where_a_macos_nodes_key_is():
    """A macOS node's key is in node.json and never in the node's log."""
    assert Nodes().check(NodeAuthError("401")).reason == (
        "nuc refused the key. Copy the key from the node's log (Docker) or node.json (Windows and macOS, where the "
        "installer also prints it) into this node's key field."
    )


def test_the_missing_key_message_says_where_a_macos_nodes_key_is():
    assert normalise_key("", stored="") == (
        None,
        "Enter the node's key. Find it in the node's log (Docker) or node.json (Windows and macOS, where the "
        "installer also prints it).",
    )


class TestGpuFacts:
    @staticmethod
    def _kept(**facts):
        nodes = Nodes()
        nodes.check(node_info(gpus=(gpu("cuda:0", **facts),)))
        (kept,) = nodes.registry.details("n1").gpus
        return kept

    @pytest.mark.parametrize(
        ("facts", "kept"),
        [
            ({"dv5_needs_vulkan": False}, False),
            ({"dv5_needs_vulkan": True}, True),
            ({"dv5_needs_vulkan": "no"}, True),
            # A node from before the field was renamed.
            ({"dv5_uses_cuda": True}, False),
        ],
    )
    def test_whether_dolby_vision_5_needs_vulkan_is_kept(self, facts, kept):
        """Dropped, a node that tone-maps it without Vulkan was said to need Vulkan for Dolby Vision 5."""
        vulkan = self._kept(vulkan={"ok": False, "title": "T", **facts})["vulkan"]
        assert vulkan["dv5_needs_vulkan"] is kept

    def test_where_the_credits_text_detection_runs_is_kept_with_a_one_line_reason(self):
        credit = {"on_gpu": False, "reason": "too slow\n" + "x" * reg.VULKAN_TEXT_MAX, "evil": "<script>"}
        kept = self._kept(credit_text=credit)["credit_text"]
        assert set(kept) == {"on_gpu", "reason"} and kept["on_gpu"] is False
        assert kept["reason"].startswith("too slow\\nxxx") and len(kept["reason"]) <= reg.VULKAN_TEXT_MAX
        assert self._kept(credit_text={"on_gpu": True, "reason": ""})["credit_text"] == {"on_gpu": True, "reason": ""}

    @pytest.mark.parametrize("junk", [None, "cpu", {}, {"on_gpu": "no", "reason": "x"}])
    def test_a_credits_text_answer_that_doesnt_say_where_is_left_out(self, junk):
        assert "credit_text" not in self._kept(credit_text=junk)


class TestAnotherNodeProtocol:
    """A node that refuses this app's node protocol: which of the two needs the update."""

    @staticmethod
    def _refused(protocols, *, version="9.10.0", roles=(protocol.ROLE_WORKER,), update=None):
        nodes = Nodes()
        block = {"id": "uid-1", "name": "nuc", "version": version, "protocols": protocols, "roles": list(roles)}
        return nodes, nodes.check(NodeProtocolError("another protocol", node=block, update=update))

    def test_a_worker_node_on_a_newer_protocol_says_to_update_this_app(self):
        nodes, view = self._refused([protocol.NODE_PROTOCOL + 1])
        assert (view.state, view.cause) == (reg.STATE_UPDATE_NEEDED, reg.UPDATE_APP_BEHIND)
        assert view.reason == (
            f"nuc runs version 9.10.0 and this app runs {APP_VERSION}, and they don't speak the same node protocol. "
            "Update this app to 9.10.0."
        )
        assert nodes.registry.capacity("n1").reason == "app needs an update"

    def test_a_worker_node_on_an_older_protocol_says_to_update_the_node(self):
        nodes, view = self._refused([protocol.NODE_PROTOCOL - 1], version="9.9.8")
        assert (view.state, view.cause) == (reg.STATE_UPDATE_NEEDED, "")
        assert view.reason == (
            f"nuc runs version 9.9.8 and this app runs {APP_VERSION}, and they don't speak the same node protocol. "
            f"Update the node to {APP_VERSION}."
        )
        assert nodes.registry.capacity("n1").reason == "node needs an update"

    def test_an_older_node_that_can_update_itself_is_asked_to(self):
        idle = {"state": "", "version": "", "message": ""}
        nodes, view = self._refused([protocol.NODE_PROTOCOL - 1], version="9.9.8", update=idle)
        details = nodes.registry.details("n1")
        assert details.info["update"] == idle and details.info["node"]["version"] == "9.9.8"
        assert (view.state, reg.update_refusal(details, "nuc", "a" * 40)) == (reg.STATE_UPDATE_NEEDED, "")

    def test_an_older_node_says_that_it_is_updating(self):
        running = {"state": "installing", "version": APP_VERSION, "message": ""}
        _nodes, view = self._refused([protocol.NODE_PROTOCOL - 1], version="9.9.8", update=running)
        assert (view.cause, view.reason) == (reg.UPDATE_UPDATING, f"nuc is updating to {APP_VERSION}.")

    @pytest.mark.parametrize("update", [None, "x", {"state": "something new"}])
    def test_an_older_node_without_a_usable_block_cant_update_itself(self, update):
        nodes, _view = self._refused([protocol.NODE_PROTOCOL - 1], version="9.9.8", update=update)
        details = nodes.registry.details("n1")
        assert "update" not in details.info
        assert "can't update itself" in reg.update_refusal(details, "nuc", "a" * 40)

    @pytest.mark.parametrize(
        ("step", "cause", "update"),
        [(1, reg.UPDATE_APP_BEHIND, "Update this app."), (-1, "", "Update the node.")],
        ids=["node-ahead", "node-behind"],
    )
    def test_a_plex_database_node_isnt_asked_to_run_this_apps_version(self, step, cause, update):
        """Its version is the app release it was built from, 0.0.0.dev0 for a local build, and need not match."""
        _nodes, view = self._refused([protocol.NODE_PROTOCOL + step], version="0.0.0.dev0", roles=PLEX_DB_ONLY)
        assert (view.state, view.cause) == (reg.STATE_UPDATE_NEEDED, cause)
        assert view.reason == f"nuc and this app don't speak the same node protocol. {update}"


@pytest.mark.parametrize(
    ("protocols", "cause", "reason"),
    [
        ([1], "", "nuc's Plex database role is version 1.4.0, too old for this app. Update the node."),
        (
            [3],
            reg.UPDATE_APP_BEHIND,
            "nuc's Plex database role is version 1.4.0, too new for this app. Update this app.",
        ),
    ],
    ids=["older", "newer"],
)
def test_a_plex_database_role_without_this_apps_protocol_names_the_side_to_update(protocols, cause, reason):
    """A role that moved past the protocol this app sends was called too old, and the user told to update the node."""
    view = Nodes().check(node_info(roles=PLEX_DB_ONLY, agent={"version": "1.4.0", "protocols": protocols}))
    assert (view.state, view.cause, view.reason) == (reg.STATE_UPDATE_NEEDED, cause, reason)


def test_the_access_problems_times_are_the_ones_the_registry_uses(monkeypatch):
    monkeypatch.setattr(reg, "NOT_VISIBLE_WINDOW_S", 1200.0)
    monkeypatch.setattr(reg, "ACCESS_PROBLEM_RECHECK_S", 90.0)
    nodes = Nodes(library_names=lambda paths: [])
    nodes.check()
    for name in "abc":
        nodes.registry.report_not_visible("n1", f"/data/{name}.mkv", protocol.NOT_VISIBLE_MISSING)
    reason = nodes.registry.view("n1").reason
    assert "3 different files in 20 minutes" in reason and "(checked every 1.5 minutes)" in reason


def test_the_temp_folders_own_name_doesnt_choose_the_advice():
    """A read-only folder under /mnt/quota was said to need more free space."""
    answer = node_info()
    answer["worker"]["temp"] = {
        "path": "/mnt/quota/mpg",
        "problem": "The node can't write to its temp folder /mnt/quota/mpg (Read-only file system)",
        "problem_kind": "read_only",
    }
    view = Nodes().check(answer)
    assert view.state == reg.STATE_TEMP_PROBLEM
    assert "Mount it writable" in view.reason and "Free up space" not in view.reason
