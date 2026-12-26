"""A node's on/off switch, which the app holds: the Nodes page and the node's own machine both flip it here."""

from __future__ import annotations

from .registry import get_registry
from .settings import find_node


def after_change(node_id: str) -> None:
    """Have the app act on a saved change to how a node is reached or whether it gets work.

    Args:
        node_id: The node.
    """
    from ..markers.inspect import forget_node_capability

    get_registry().report_unavailable(node_id)
    # The servers' configs name only the node, so their cached Intro & Credits answers don't see the change.
    forget_node_capability(node_id)


def set_enabled(node_id: str, enabled: bool) -> bool:
    """Turn a node's switch on or off. Files already running on it are left to finish.

    Args:
        node_id: The node.
        enabled: False pauses it: it gets no more files.

    Returns:
        False when there is no such node.

    Raises:
        ValueError: The stored node list can't be saved.
    """
    from ..web.settings_manager import get_settings_manager

    sm = get_settings_manager()
    with sm.locked():
        nodes = sm.nodes
        record = find_node(nodes, node_id)
        if record is None:
            return False
        if bool(record.get("enabled", True)) == enabled:
            return True
        record["enabled"] = enabled
        sm.update_nodes(nodes)
    after_change(node_id)
    return True
