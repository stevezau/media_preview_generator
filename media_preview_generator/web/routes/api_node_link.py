"""The routes a worker node that calls this app uses (``nodes.link``): its messages, its answers and its goodbye.

Only the node's own key opens them, never the access token or a signed-in session, and it opens nothing else. The key is
checked before anything of the body is read.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from functools import wraps
from typing import Any

from flask import jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge, TooManyRequests

from ...nodes.link import wire
from ...nodes.link.hub import LinkRefused, get_links
from ...nodes.settings import is_linked, node_record
from ..auth import tokens_match
from ..sign_in_limits import check_credentials
from . import api

# Where wrong node keys are counted, apart from wrong access tokens and webhook secrets.
_WRONG_KEYS = "failed-node-keys"
_JSON_MAX_BYTES = 64 * 1024
_ID_MAX = 64
_GOT_MAX = 1000
_CONTENT_TYPE_MAX = 200
_NUMBER = re.compile(r"[0-9]{1,9}")


def _refused(kind: str, message: str) -> tuple[Any, int]:
    return jsonify(wire.error_body(kind, message)), wire.KIND_STATUS[kind]


def _malformed(what: str) -> LinkRefused:
    return LinkRefused(wire.KIND_REQUEST, f"Not a request this app can read: {what}")


def _require(ok: bool, what: str) -> None:
    if not ok:
        raise _malformed(what)


def _node_key_required(view: Callable) -> Callable:
    """Run ``view(record, ...)`` for the linked node whose key was sent, and answer a ``LinkRefused`` it raises."""

    @wraps(view)
    def checked(*args: Any, **kwargs: Any) -> Any:
        record = node_record(request.headers.get(wire.NODE_HEADER))
        header = request.headers.get("Authorization", "")
        key = header[7:].strip() if header.startswith("Bearer ") else ""

        def matches() -> bool:
            return record is not None and is_linked(record) and bool(key) and tokens_match(key, record.get("key"))

        try:
            if not check_credentials(matches, scope=_WRONG_KEYS):
                return _refused(wire.KIND_AUTH, "This app doesn't know this node's key")
        except TooManyRequests:
            return _refused(wire.KIND_RATE_LIMITED, "Too many wrong keys from this address. Wait a minute")
        try:
            return view(record, *args, **kwargs)
        except LinkRefused as exc:
            if exc.kind == wire.KIND_OTHER_MACHINE:
                return _refused(
                    exc.kind,
                    f"Another machine is already connected as {(record or {}).get('name')}. Give this one its own config "
                    "folder and a new command.",
                )
            return _refused(exc.kind, str(exc))

    # Read by create_app's CSRF setup: a node sends no session and couldn't send a CSRF token.
    checked.checks_own_credential = True  # type: ignore[attr-defined]
    return checked


def _body(limit: int) -> bytes:
    request.max_content_length = limit
    try:
        return request.get_data(cache=False)
    except RequestEntityTooLarge:
        raise LinkRefused(wire.KIND_REQUEST, f"The request is over {limit} bytes") from None


def _process(value: object) -> str:
    _require(isinstance(value, str) and 0 < len(value) <= _ID_MAX and value.isprintable(), "process")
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
        raise LinkRefused(
            wire.KIND_LINK_VERSION, "This node and this app are different versions. Update both to the same one"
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
    _require(all(isinstance(i, str) and len(i) <= _ID_MAX for i in got), "got")
    raw_url = data.get("app_url")
    app_url = wire.clean_app_url(raw_url)[0] if isinstance(raw_url, str) else None
    _require(app_url is not None, "app_url")
    return jsonify({"messages": get_links().next(record["id"], process, got, str(app_url))})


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
