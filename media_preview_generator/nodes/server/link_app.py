"""A node's requests to the app, and what one that failed means, in the words the node logs."""

from __future__ import annotations

import json
import threading
import urllib.parse
from dataclasses import dataclass
from typing import Any

import requests
from urllib3.exceptions import HTTPError

from .. import client, protocol
from ..link import wire

CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 10.0
# Far above what the app's largest answer (a few messages of tens of KB) takes; a wrong address can send anything.
MAX_APP_ANSWER_BYTES = 16 * 1024 * 1024

SIGN_IN_PAGE = (
    "A sign-in page answered instead of the app. Use the app's address on your network, such as "
    "http://192.168.1.10:8080."
)
_REASONS = {
    client.UNREACHABLE_REFUSED: "connection refused",
    client.UNREACHABLE_TIMEOUT: "no answer in time",
    client.UNREACHABLE_DNS: "no machine of that name was found",
    client.UNREACHABLE_TLS: "it doesn't answer over https",
}


@dataclass(frozen=True)
class Timing:
    """How long a node waits between tries; tests shorten them."""

    retry_delays_s: tuple[float, ...] = wire.RETRY_DELAYS_S
    # When the next try will most likely get the same answer: another version, or a key the app counts as wrong.
    refused_retry_s: float = 60.0
    # A piece of an answer is sent again for this long.
    piece_retry_s: float = 30.0
    piece_retry_delay_s: float = 1.0
    # A node just restarted is refused until the app has noticed the old process stopped asking.
    other_machine_after_s: float = 40.0
    bye_timeout_s: float = 1.0


class AppProblem(Exception):
    """A request the app didn't take.

    Args:
        message: What to log.
        kind: The app's ``wire.KIND_*`` when it refused the request; "" when whatever answered wasn't the app.
    """

    def __init__(self, message: str, *, kind: str = "") -> None:
        super().__init__(message)
        self.kind = kind


class AppUnreachable(AppProblem):
    """Nothing that could be the app answered at its address."""


class AppConnection:
    """Posts to the app, with a session per thread. Never follows a redirect.

    Args:
        app_url: The app's address, cleaned.
    """

    def __init__(self, app_url: str) -> None:
        self.url = app_url
        self._local = threading.local()
        self._generation = 0

    def _session(self) -> requests.Session:
        # After any failure every thread opens a new connection: the pooled ones may have died with the network this
        # machine was on, and nothing tells them.
        if getattr(self._local, "generation", None) != self._generation:
            old = getattr(self._local, "session", None)
            if old is not None:
                old.close()
            self._local.session, self._local.generation = client.new_session(), self._generation
        return self._local.session

    def post(
        self,
        route: str,
        *,
        body: dict | None = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: tuple[float, float] = (CONNECT_TIMEOUT_S, READ_TIMEOUT_S),
    ) -> dict[str, Any]:
        """The app's JSON answer to a POST.

        Raises:
            AppProblem: It couldn't be reached, refused the request, or something else answered.
        """
        try:
            response = self._session().post(
                self.url + route,
                json=body,
                data=data,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
                stream=True,
            )
            with response:
                raw = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    raw += chunk
                    if len(raw) > MAX_APP_ANSWER_BYTES:
                        raise AppProblem(f"{self.url} didn't answer as the app. Check the address in the command.")
        except (requests.RequestException, HTTPError, OSError, ValueError) as exc:
            self._generation += 1
            raise self._unreachable(exc) from exc
        return self._read(response, bytes(raw), route)

    def _unreachable(self, exc: Exception) -> AppProblem:
        reason = client.unreachable(self.url, exc).reason if isinstance(exc, requests.RequestException) else ""
        if reason == client.UNREACHABLE_TLS_CERTIFICATE:
            return AppProblem(
                f"This node doesn't trust the certificate of {self.url}. Use the app's http address, or set "
                "REQUESTS_CA_BUNDLE on the node to a file that has the certificate."
            )
        return AppUnreachable(f"Can't reach {self.url} ({_REASONS.get(reason, 'no connection')}).")

    def _read(self, response: requests.Response, raw: bytes, route: str) -> dict[str, Any]:
        status = response.status_code
        if 300 <= status < 400:
            raise AppProblem(self._redirected(response.headers.get("Location", ""), route))
        try:
            answer = json.loads(raw)
        except (ValueError, RecursionError):
            answer = None
        error = answer.get("error") if isinstance(answer, dict) else None
        if isinstance(error, dict) and error.get("kind"):
            kind = str(error["kind"])
            message = protocol.relayed_text(error.get("message")) or f"The app refused this node ({kind})."
            raise AppProblem(message, kind=kind)
        if status == 200 and isinstance(answer, dict):
            return answer
        # A proxy answers with a page of its own while the app is down: that is no sign-in page.
        if status < 500 and "html" in response.headers.get("Content-Type", "").lower():
            raise AppProblem(SIGN_IN_PAGE)
        raise AppUnreachable(f"Can't reach {self.url} (HTTP {status}).")

    def _redirected(self, location: str, route: str) -> str:
        here = urllib.parse.urlsplit(self.url)
        try:
            there = urllib.parse.urlsplit(location)
            port = there.port
        except ValueError:
            return SIGN_IN_PAGE
        to_https = here.scheme == "http" and there.scheme == "https" and there.hostname == here.hostname
        if not to_https or not there.path.endswith(route):
            return SIGN_IN_PAGE
        host = f"[{there.hostname}]" if ":" in str(there.hostname) else str(there.hostname)
        address = f"https://{host}{f':{port}' if port else ''}{there.path[: -len(route)]}"
        return f"{self.url} sends this node to {address}. Use that address in APP_URL."
