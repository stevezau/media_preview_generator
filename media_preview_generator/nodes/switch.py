"""What follows a saved change to a node, and the on/off switch its own machine may flip."""

from __future__ import annotations

from loguru import logger

from .registry import get_registry
from .settings import find_node

# What decides how a node is reached and whether it gets work.
_RECONNECTS = ("url", "key", "path_mappings", "enabled")


def after_change(before: dict, after: dict, where: str) -> None:
    """Have the app act on a saved change to a node record.

    Args:
        before: The record as it was.
        after: The record as saved.
        where: Where it was changed, for the log ("on the Nodes page").
    """
    from ..markers.inspect import forget_node_capability

    if before.get("enabled", True) != after["enabled"]:
        logger.info("{} {} {}", "Resumed" if after["enabled"] else "Paused", after.get("name"), where)
    if any(before.get(field) != after.get(field) for field in _RECONNECTS):
        get_registry().report_unavailable(after["id"])
        # The servers' configs name only the node, so their cached Intro & Credits answers don't see the change.
        forget_node_capability(after["id"])


def set_enabled(node: dict, enabled: bool, where: str) -> bool:
    """Turn a node's switch on or off, for its own machine. Files already running on it are left to finish.

    The Nodes page saves the switch with the rest of the record, in ``PUT /api/nodes/<id>``.

    Args:
        node: The node's record, as it was when the request's key was checked against it.
        enabled: False pauses it: it gets no more files.
        where: Where it was flipped, for the log.

    Returns:
        False when the node was removed, or given another key, since.

    Raises:
        ValueError: The stored node list can't be saved.
    """
    from ..web.settings_manager import get_settings_manager

    sm = get_settings_manager()
    with sm.locked():
        nodes = sm.nodes
        record = find_node(nodes, node["id"])
        if record is None or record.get("key") != node.get("key"):
            return False
        if record.get("enabled", True) == enabled:
            return True
        before = dict(record)
        record["enabled"] = enabled
        sm.update_nodes(nodes)
    after_change(before, record, where)
    return True
