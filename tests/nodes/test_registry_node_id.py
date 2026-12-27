"""NodeRegistry: two checks, or a check and a save, racing over one node id."""

from __future__ import annotations

import pytest

from media_preview_generator.nodes import registry as reg

from .registry_fakes import Nodes, node_info, record


class TestRecordingAnIdAnotherNodeHas:
    @pytest.fixture
    def sm(self, tmp_path):
        from media_preview_generator.web import settings_manager as sm_mod
        from media_preview_generator.web.settings_manager import SettingsManager

        manager = SettingsManager(config_dir=str(tmp_path))
        sm_mod._settings_manager = manager
        return manager

    @pytest.mark.parametrize("own", [None, "uid-own"], ids=["no-id-yet", "with-an-id"])
    def test_the_second_of_two_checks_to_finish_leaves_its_record_as_it_was(self, sm, own):
        """One machine added at two addresses: both checks can hear its id before either has saved it."""
        added = {"added_at": "2026-10-15T00:00:00+00:00"}
        sm.update_nodes(
            [record("n1", node_uid="uid-machine", **added), record("n2", name="nas", node_uid=own, **added)]
        )

        reg._default_record_uid("n2", "uid-machine", "http://n2:9494")

        assert [node["node_uid"] for node in sm.nodes] == ["uid-machine", own]


@pytest.mark.parametrize("change", [{"node_uid": "uid-restored"}, {"url": "http://moved:9494"}], ids=["id", "address"])
def test_a_node_that_changes_while_its_new_id_is_settled_wins_over_it(change):
    """The key typed again, a restore or a new address, while a check was still deciding whether to take the node's new
    id: the answer came from what was saved before."""
    nodes = Nodes(record(node_uid="uid-1"))
    settle = nodes.registry._new_uid_confirmed
    settled = []

    def changed_meanwhile(node_id, saved, outcome):
        settled.append(settle(node_id, saved, outcome))
        nodes.change(**change)
        nodes.registry.views()
        return settled[-1]

    nodes.registry._new_uid_confirmed = changed_meanwhile

    nodes.check(node_info("uid-2"))

    live = nodes.registry._nodes["n1"]
    assert settled == [True]
    assert nodes.recorded == []
    assert (live.heard_uid, live.unconfirmed_uid, live.untied_uid) == (None, "", "")
    assert live.next_check == 0.0
