"""The rules for text, numbers and protocol numbers a node sends."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from media_preview_generator import __file__ as package_file
from media_preview_generator.nodes import protocol
from media_preview_generator.nodes.registry import STATES_NOT_ANSWERING


class TestRelayedJson:
    LIMITS = {"text_max": 5, "entries_max": 2, "depth_max": 2}

    def test_text_is_one_short_line_and_long_lists_and_objects_are_cut(self):
        sent = {"a": "x\ny", "b": ["one two", 2, 3], "c": 4}
        assert protocol.relayed_json(sent, **self.LIMITS) == {"a": "x\\ny", "b": ["one t", 2]}

    def test_a_name_in_an_object_is_one_short_line_too(self):
        assert list(protocol.relayed_json({"a\nb": 1, "abcdefgh": 2}, **self.LIMITS)) == ["a\\nb", "abcde"]

    def test_what_is_nested_too_deep_is_null(self):
        assert protocol.relayed_json({"a": {"b": {"c": 1}, "d": 2}}, **self.LIMITS) == {"a": {"b": None, "d": 2}}

    @pytest.mark.parametrize("value", [None, True, False, 0, 1.5, 10**300])
    def test_what_json_can_carry_is_kept_as_it_is(self, value):
        assert protocol.relayed_json(value, **self.LIMITS) is value

    @pytest.mark.parametrize("value", ["1e400", "-1e400", "NaN", "1" + "0" * 400])
    def test_a_number_a_float_cant_hold_is_null(self, value):
        assert protocol.relayed_json([json.loads(value)], **self.LIMITS) == [None]


@pytest.mark.parametrize("value", [True, "8", None, [8], float("inf"), float("nan"), 10**400])
def test_finite_number_refuses_everything_that_isnt_one(value):
    assert protocol.finite_number(value) is None
    assert protocol.finite_number(8) == 8 and protocol.finite_number(0.25) == 0.25


@pytest.mark.parametrize(
    ("spoken", "older"),
    [
        ([1], True),
        ([1, 2], True),
        ([1, 4], False),
        ([4], False),
        ([], False),
        (None, False),
        ("1", False),
        ([True], False),
        (["1"], False),
    ],
)
def test_a_node_is_the_older_side_only_when_every_protocol_it_lists_is_older(spoken, older):
    """Anything else has moved past this app: "update the node" again would send the user in a circle."""
    assert protocol.only_older(spoken, 3) is older


@pytest.mark.parametrize(
    ("script", "name", "states"),
    [
        ("node_update.js", "RUNNING", protocol.UPDATE_RUNNING),
        ("node_command.js", "OLD_FACTS", STATES_NOT_ANSWERING),
    ],
)
def test_the_page_knows_the_same_states(script, name, states):
    text = (Path(package_file).parent / "web/static/js" / script).read_text(encoding="utf-8")
    listed = re.search(rf"const {name} = \[(.*?)\];", text)
    assert set(re.findall(r"'(\w+)'", listed.group(1))) == states
