"""A ``requests.Session`` that reaches a linked node through its mailbox (``hub``), so ``NodeClient`` calls it as it
calls a node by address, with the same errors."""

from __future__ import annotations

import json
from typing import Any

import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict
from urllib3.exceptions import ProtocolError, ReadTimeoutError

from .. import protocol
from ..client import NotCallingError
from .hub import Answer, Dropped, NoAnswer, NodeLinks, NotCalling, get_links

SCHEME = "node:"


def link_address(node_id: str) -> str:
    """The address ``NodeClient`` has for a linked node."""
    return f"{SCHEME}{node_id}"


class _Body:
    """A response's ``raw``, with what ``NodeClient`` uses of urllib3's: ``read1`` and its errors."""

    def __init__(self, answer: Answer, read_timeout: float) -> None:
        self._answer = answer
        self._read_timeout = read_timeout

    def read1(self, amount: int) -> bytes:
        try:
            return self._answer.read(amount, self._read_timeout)
        except NoAnswer as exc:
            raise ReadTimeoutError(None, "", "the node stopped sending") from exc  # type: ignore[arg-type]
        except Dropped as exc:
            raise ProtocolError("the node was removed") from exc

    def set_read_timeout(self, seconds: float) -> None:
        self._read_timeout = seconds

    def close(self) -> None:
        self._answer.close()


class _LinkAdapter(BaseAdapter):
    def __init__(self, node_id: str, links: NodeLinks) -> None:
        super().__init__()
        self._node_id = node_id
        self._links = links

    def send(
        self,
        request: requests.PreparedRequest,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = True,
        cert: Any = None,
        proxies: Any = None,
    ) -> requests.Response:
        connect_timeout, read_timeout = timeout
        url = str(request.url)
        try:
            answer = self._links.send(
                self._node_id,
                str(request.method),
                url[url.index("/") :],
                json.loads(request.body) if isinstance(request.body, bytes | str) and request.body else None,
                int(request.headers[protocol.PROTOCOL_HEADER]),
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
            )
        except NotCalling as exc:
            raise NotCallingError(request=request) from exc
        except NoAnswer as exc:
            raise requests.ReadTimeout(request=request) from exc
        except Dropped as exc:
            raise requests.ConnectionError(ProtocolError("the node was removed"), request=request) from exc
        response = requests.Response()
        response.status_code = answer.status
        response.headers = CaseInsensitiveDict({"Content-Type": answer.content_type})
        response.raw = _Body(answer, read_timeout)
        response.url = url
        response.request = request
        return response

    def close(self) -> None:
        pass


def link_session(node_id: str, links: NodeLinks | None = None) -> requests.Session:
    """A session whose requests to ``node:<id>/...`` go to that node's mailbox.

    Args:
        node_id: The app's id of the node.
        links: The mailboxes; the process-wide ones by default.

    Returns:
        The session. It holds no cookies or connections, so threads may share it.
    """
    session = requests.Session()
    session.trust_env = False
    session.mount(SCHEME, _LinkAdapter(node_id, links or get_links()))
    return session
