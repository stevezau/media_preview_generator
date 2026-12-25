"""How a route reads what the caller sent: text in a JSON body, whole numbers in the query."""

from __future__ import annotations

from flask import abort, jsonify, make_response, request


def json_str(data: dict, key: str) -> str:
    """A text value from a JSON body, without its surrounding space.

    Args:
        data: The body.
        key: The key to read.

    Returns:
        The text, or "" when the key is missing or null.

    Raises:
        HTTPException: The value isn't text. Flask answers it with a JSON 400.
    """
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        abort(make_response(jsonify({"error": f"{key} must be text"}), 400))
    return value.strip()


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
