"""The routes a worker node that calls this app uses (``nodes.link``): its messages, its answers, its goodbye and its
on/off switch.

Only the node's own key opens them, never the access token or a signed-in session, and it opens nothing else. The key is
checked before anything of the body is read.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from functools import wraps
from typing import Any

from flask import g, jsonify, request
from loguru import logger
from werkzeug.exceptions import RequestEntityTooLarge, TooManyRequests

from ...nodes import switch
from ...nodes.link import wire
from ...nodes.link.hub import get_links
from ...nodes.settings import is_linked, node_record
from ..auth import tokens_match
from ..sign_in_limits import check_credentials
from . import api
from ._helpers import refuse_node

# Where wrong node keys are counted, apart from wrong access tokens and webhook secrets.
_WRONG_KEYS = "failed-node-keys"
_JSON_MAX_BYTES = 64 * 1024
_MESSAGE_ID_MAX = 64
_GOT_MAX = 1000
_CONTENT_TYPE_MAX = 200
_NUMBER = re.compile(r"[0-9]{1,9}")


def _malformed(what: str) -> wire.Refused:
    return wire.Refused(wire.KIND_REQUEST, f"Not a request this app can read: {what}")


def _require(ok: bool, what: str) -> None:
    if not ok:
        raise _malformed(what)


def _node_key_required(view: Callable) -> Callable:
    """Run ``view(record, ...)`` for the linked node whose key was sent, and answer a ``wire.Refused`` it raises."""

    @wraps(view)
    def checked(*args: Any, **kwargs: Any) -> Any:
        node_id = request.headers.get(wire.NODE_HEADER)
        g.link_generation = get_links().generation(str(node_id))
        record = node_record(node_id)
        header = request.headers.get("Authorization", "")
        key = header[7:].strip() if header.startswith("Bearer ") else ""

        def matches() -> bool:
            return record is not None and is_linked(record) and bool(key) and tokens_match(key, record.get("key"))

        try:
            # The right key first: a stranger may use up the limit, or send the node's address as their own.
            if not matches() and not check_credentials(matches, scope=_WRONG_KEYS):
                return refuse_node(wire.KIND_AUTH, wire.UNKNOWN_KEY)
        except TooManyRequests:
            return refuse_node(wire.KIND_RATE_LIMITED, "Too many wrong keys from this address. Wait a minute")
        try:
            return view(record, *args, **kwargs)
        except wire.Refused as exc:
            if exc.kind == wire.KIND_OTHER_MACHINE:
                return refuse_node(exc.kind, wire.other_machine(str((record or {}).get("name"))))
            return refuse_node(exc.kind, str(exc))

    # Read by create_app's CSRF setup: a node sends no session and couldn't send a CSRF token.
    checked.checks_own_credential = True  # type: ignore[attr-defined]
    return checked


def _body(limit: int) -> bytes:
    request.max_content_length = limit
    try:
        return request.get_data(cache=False)
    except RequestEntityTooLarge:
        raise wire.Refused(wire.KIND_REQUEST, f"The request is over {limit} bytes") from None


def _process(value: object) -> str:
    _require(isinstance(value, str) and 0 < len(value) <= wire.PROCESS_MAX_LEN and value.isprintable(), "process")
    return str(value)


def _json_from_node() -> dict:
    """The body of a request in JSON, from a node that speaks this link."""
    try:
        data = json.loads(_body(_JSON_MAX_BYTES))
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise _malformed("the body isn't a JSON object")
    _require(type(data.get("link")) is int, "link")
    if data["link"] != wire.LINK_VERSION:
        raise wire.Refused(
            wire.KIND_LINK_VERSION, "This node and this app are different versions. Update both to the same one."
        )
    return data


@api.route(wire.ROUTE_NEXT.removeprefix("/api"), methods=["POST"])
@_node_key_required
def node_link_next(record: dict):
    """Messages for the node, held for a while when there are none."""
    data = _json_from_node()
    process = _process(data.get("process"))
    got = data.get("got")
    if not isinstance(got, list) or len(got) > _GOT_MAX:
        raise _malformed("got")
    _require(all(isinstance(i, str) and len(i) <= _MESSAGE_ID_MAX for i in got), "got")
    raw_url = data.get("app_url")
    app_url = wire.clean_app_url(raw_url)[0] if isinstance(raw_url, str) else None
    _require(app_url is not None, "app_url")
    messages = get_links().next(record["id"], process, got, str(app_url), generation=g.link_generation)
    # Read now, not from ``record``: the switch may have been flipped while the request was held.
    saved = node_record(record["id"]) or record
    return jsonify({"messages": messages, "enabled": bool(saved.get("enabled", True))})


@api.route(wire.ROUTE_ENABLED.removeprefix("/api"), methods=["POST"])
@_node_key_required
def node_link_enabled(record: dict):
    """The node's own machine pauses or resumes it."""
    enabled = _json_from_node().get("enabled")
    if type(enabled) is not bool:
        raise _malformed("enabled")
    try:
        found = switch.set_enabled(record["id"], enabled)
    except ValueError as exc:
        raise wire.Refused(wire.KIND_REQUEST, f"Couldn't save the change: {exc}") from exc
    if not found:
        raise wire.Refused(wire.KIND_GONE, "This node was removed from the app")
    logger.info("{} {} from its own machine", "Resumed" if enabled else "Paused", record.get("name") or record["id"])
    return jsonify({"enabled": enabled})


@api.route(f"{wire.ROUTE_ANSWER.removeprefix('/api')}/<message_id>", methods=["POST"])
@_node_key_required
def node_link_answer(record: dict, message_id: str):
    """One piece of the node's answer to a message."""
    headers = request.headers
    process = _process(headers.get(wire.PROCESS_HEADER))
    piece = headers.get(wire.PIECE_HEADER, "")
    _require(_NUMBER.fullmatch(piece) is not None, wire.PIECE_HEADER)
    last = headers.get(wire.LAST_HEADER, "0")
    _require(last in ("0", "1"), wire.LAST_HEADER)
    status = None
    if int(piece) == 0:
        raw = headers.get(wire.STATUS_HEADER, "")
        _require(_NUMBER.fullmatch(raw) is not None and 200 <= int(raw) <= 599, wire.STATUS_HEADER)
        status = int(raw)
    content_type = request.content_type or ""
    _require(len(content_type) <= _CONTENT_TYPE_MAX, "Content-Type")
    data = _body(wire.PIECE_BYTES)
    get_links().answer(record["id"], process, message_id, int(piece), last == "1", status, content_type, data)
    return jsonify({})


@api.route(wire.ROUTE_BYE.removeprefix("/api"), methods=["POST"])
@_node_key_required
def node_link_bye(record: dict):
    """The node is stopping."""
    get_links().bye(record["id"], _process(_json_from_node().get("process")))
    return jsonify({})
