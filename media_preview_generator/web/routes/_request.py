"""How a route reads what the caller sent: a JSON object as the body, whole numbers in the query."""

from __future__ import annotations

from flask import abort, jsonify, make_response, request

BODY_NOT_AN_OBJECT = "Send a JSON object as the request body, with Content-Type: application/json."


def json_object(*, may_be_empty: bool = False) -> dict:
    """The JSON object in the request body.

    Args:
        may_be_empty: Read a request without a body as ``{}``, for a route that needs nothing from it.

    Returns:
        The object.

    Raises:
        HTTPException: The body is missing, can't be read as JSON or isn't an object. Flask answers it with a JSON 400.
    """
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    if may_be_empty and not request.get_data():
        return {}
    abort(make_response(jsonify({"error": BODY_NOT_AN_OBJECT}), 400))


def int_arg(name: str, default: int) -> int | None:
    """A whole number from the query string.

    Args:
        name: The query parameter.
        default: The answer when the parameter is missing or empty.

    Returns:
        The number, or None when the parameter isn't one.
    """
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return None
