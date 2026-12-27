"""Pairing: the Add node dialog's two routes, and the one a node calls with a code.

``POST /api/node-link/pair`` answers without a sign-in: the code a signed-in user made is what lets the node in.
"""

from __future__ import annotations

import os

from flask import jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge, TooManyRequests

from ...app_release import is_release
from ...nodes import protocol
from ...nodes.link import pairing, wire
from ...nodes.registry import app_version, get_registry
from ...nodes.settings import find_node
from ..auth import api_token_required
from ..settings_manager import get_settings_manager
from ..sign_in_limits import check_credentials
from . import api
from ._helpers import read_json_object, refuse_node

# Its own count, so a node retrying an old code doesn't use up what scripts with a wrong token have.
WRONG_CODES = "failed-node-codes"
# Far more than a node says about itself; a caller that isn't signed in gets no more read.
PAIR_BODY_MAX = 16 * 1024
# The longest each of a node's own words may be.
TEXT_MAX = {"node_uid": 100, "process": wire.PROCESS_MAX_LEN, "name": 500, "version": 64, "build": 100}
ROLES_MAX = 8
ROLE_MAX = 40
COMMIT_LEN = 40


def _own_id(variable: str, default: int) -> int:
    """This app's PUID or PGID, which the command for a node starts with."""
    value = os.environ.get(variable, "").strip()
    return int(value) if value.isascii() and value.isdigit() and len(value) < 10 else default


@api.route("/nodes/pairing", methods=["POST"])
@api_token_required
def create_pairing():
    """Make a one-time code, for a new node or (``node_id``) a saved one, with what the command is built from."""
    node_id = read_json_object(may_be_empty=True).get("node_id")
    if node_id is not None and not isinstance(node_id, str):
        return jsonify({"error": "node_id must be text"}), 400
    if node_id and find_node(get_settings_manager().nodes, node_id) is None:
        return jsonify({"error": "This node was removed in another tab."}), 404
    offer = pairing.get_pairings().offer(node_id or None)
    version = app_version()
    commit = protocol.build_sha()
    body = {
        "id": offer.id,
        "code": offer.code,
        "expires_at": offer.expires_at,
        "version": version,
        "released": is_release(version),
        # GitHub finds a build's files by its full commit only.
        "commit": commit if len(commit) == COMMIT_LEN else "",
        "puid": _own_id("PUID", os.getuid()),
        "pgid": _own_id("PGID", os.getgid()),
    }
    return jsonify(body), 201


@api.route("/nodes/pairing/<pairing_id>", methods=["GET"])
@api_token_required
def pairing_state(pairing_id: str):
    """What the dialog shows while it waits for the node."""
    state = pairing.get_pairings().state(pairing_id)
    record = find_node(get_settings_manager().nodes, state["node_id"])
    details = get_registry().details(state["node_id"]) if state["state"] == pairing.STATE_CONNECTED else None
    gpus = details.gpus if details else ()
    state["name"] = str(record.get("name") or "") if record else ""
    state["gpu"] = next((str(g.get("name") or "") for g in gpus if g.get("status") == "ok"), "")
    return jsonify(state)


def _text(body: dict, field: str, *, may_be_empty: bool = False) -> str:
    value = body.get(field)
    if not isinstance(value, str) or len(value) > TEXT_MAX[field] or not (value or may_be_empty):
        raise ValueError(field)
    # The name is made printable when the node is saved; the rest must arrive that way.
    if field != "name" and not value.isprintable():
        raise ValueError(field)
    return value


def _read_hello() -> pairing.Hello:
    """The body as a :class:`pairing.Hello`.

    Raises:
        ValueError: A field is missing, of the wrong type or too long; the message names it.
    """
    request.max_content_length = PAIR_BODY_MAX
    try:
        body = request.get_json(silent=True)
    except (RequestEntityTooLarge, RecursionError) as exc:
        raise ValueError("body") from exc
    if not isinstance(body, dict):
        raise ValueError("body")
    link, code, roles = body.get("link"), body.get("code"), body.get("roles")
    if type(link) is not int:
        raise ValueError("link")
    if not isinstance(code, str):
        raise ValueError("code")
    if not (
        isinstance(roles, list)
        and 0 < len(roles) <= ROLES_MAX
        and all(isinstance(r, str) and len(r) <= ROLE_MAX for r in roles)
    ):
        raise ValueError("roles")
    return pairing.Hello(
        link=link,
        code=wire.clean_code(code),
        node_uid=_text(body, "node_uid"),
        process=_text(body, "process"),
        name=_text(body, "name", may_be_empty=True),
        version=_text(body, "version"),
        build=_text(body, "build", may_be_empty=True),
        roles=tuple(roles),
    )


@api.route(wire.ROUTE_PAIR.removeprefix("/api"), methods=["POST"])
def pair_node():
    """A node shows its code and gets the key it calls this app with."""
    try:
        hello = _read_hello()
    except ValueError as exc:
        return refuse_node(wire.KIND_REQUEST, f"The request's {exc} is missing or not valid")
    pairings = pairing.get_pairings()
    try:
        # A wrong code is counted and answered before anything about this app is told.
        if not check_credentials(lambda: pairings.knows(hello.code, hello.node_uid), scope=WRONG_CODES):
            return refuse_node(wire.KIND_CODE, wire.CODE_GONE)
    except TooManyRequests:
        return refuse_node(wire.KIND_RATE_LIMITED, "Too many wrong codes. Try again in a minute.")
    try:
        joined = pairings.join(hello)
    except wire.Refused as exc:
        return refuse_node(exc.kind, str(exc))
    return jsonify({"node_id": joined.node_id, "key": joined.key})


# The CSRF guard leaves this route alone: a node has no session, and its code isn't a wrong access token.
pair_node.checks_own_credential = True  # type: ignore[attr-defined]
