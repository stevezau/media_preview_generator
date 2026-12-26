"""A stored node says how it connects: by address (nothing stored), or by calling the app."""

import copy

from media_preview_generator.nodes.settings import (
    CONNECTS_NODE,
    is_linked,
    linked_record,
    validate_node,
    validate_nodes,
)

BY_ADDRESS = {
    "id": "a1",
    "node_uid": "uid-a",
    "name": "gaming-pc",
    "url": "http://nuc:9494",
    "key": "k" * 40,
    "enabled": False,
    "path_mappings": [{"app_prefix": "/media", "node_prefix": "/mnt/media"}],
    "added_at": "2026-10-01T10:00:00+00:00",
}


def test_a_node_by_address_is_stored_as_before():
    assert validate_nodes([BY_ADDRESS], [BY_ADDRESS]) == ([BY_ADDRESS], "")
    assert not is_linked(BY_ADDRESS)


def test_a_linked_node_has_no_address_and_survives_a_save():
    record = linked_record(name="gaming-pc", key="s" * 43, node_uid="uid-b")

    assert is_linked(record)
    assert (record["connects"], record["url"], record["key"]) == (CONNECTS_NODE, "", "s" * 43)
    assert (record["enabled"], record["path_mappings"]) == (True, [])
    assert validate_nodes([record], []) == ([record], "")


def test_moving_a_node_changes_only_how_it_connects():
    moved = linked_record(name="another name", key="s" * 43, node_uid="uid-a", existing=BY_ADDRESS)

    assert moved == {**BY_ADDRESS, "connects": CONNECTS_NODE, "url": "", "key": "s" * 43}


def test_a_linked_node_can_be_renamed_and_mapped_but_not_given_an_address():
    record = linked_record(name="gaming-pc", key="s" * 43, node_uid="uid-b")

    edited, err = validate_node({"name": "den", "enabled": False}, existing=record, others=[])
    assert err == ""
    assert edited == {**record, "name": "den", "enabled": False}

    refused, err = validate_node({"url": "http://nuc:9494"}, existing=record, others=[])
    assert refused is None
    assert err == "This node connects to the app, so it has no address"


def test_a_name_already_taken_gets_a_number():
    others = [BY_ADDRESS, {**copy.deepcopy(BY_ADDRESS), "id": "a2", "name": "Gaming-PC 2"}]

    assert linked_record(name="gaming-pc", key="s" * 43, node_uid="u", others=others)["name"] == "gaming-pc 3"


def test_a_name_no_node_can_have_becomes_one_it_can():
    assert linked_record(name="  \u202eden\n\tpc ", key="s" * 43, node_uid="u")["name"] == "den pc"
    assert linked_record(name="", key="s" * 43, node_uid="u")["name"] == "Node"
    assert len(linked_record(name="x" * 300, key="s" * 43, node_uid="u")["name"]) == 80


def test_only_node_is_a_way_to_connect_that_is_stored():
    odd = {**BY_ADDRESS, "connects": "carrier pigeon"}

    assert not is_linked(odd)
    assert validate_nodes([odd], []) == ([BY_ADDRESS], "")
