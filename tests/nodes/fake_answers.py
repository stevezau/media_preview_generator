"""A node's answer as ``requests`` hands it to the client, without a server: a real ``Response`` over urllib3's own."""

from __future__ import annotations

import io

import requests
from urllib3.response import HTTPResponse


def fake_answer(status: int, body: bytes, headers: dict[str, str] | None = None) -> requests.Response:
    """An unread streamed answer, read and failing the way one from a session does.

    Args:
        status: The HTTP status.
        body: The body's bytes.
        headers: The answer's headers (default: a JSON content type).

    Returns:
        The answer, for a stand-in session's ``request`` to return.
    """
    sent = {"Content-Type": "application/json"} if headers is None else headers
    answer = requests.Response()
    answer.status_code = status
    answer.headers.update(sent)
    answer.raw = HTTPResponse(body=io.BytesIO(body), headers=sent, status=status, preload_content=False)
    return answer
