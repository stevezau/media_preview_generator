"""One wording for each way a connection to a server can fail, shared by every connection test."""

import ssl
from collections.abc import Iterator
from urllib.parse import urlsplit

import requests

from ..utils import is_docker_environment, redact_secrets

NOT_PLEX_DATA = "Server responded but did not return valid Plex data. The URL may not be pointing at a Plex server."


class NotPlexDataError(ValueError):
    """The address answered with something that isn't Plex's JSON, such as a web page."""


def plex_media_container(response: requests.Response) -> dict:
    """The ``MediaContainer`` of a Plex answer; ``{}`` when the JSON object has none.

    Raises:
        NotPlexDataError: The body isn't a JSON object holding one.
    """
    try:
        data = response.json()
    except ValueError as exc:
        raise NotPlexDataError(str(exc)) from exc
    container = data.get("MediaContainer", {}) if isinstance(data, dict) else None
    if not isinstance(container, dict):
        raise NotPlexDataError("the answer isn't a Plex MediaContainer")
    return container


def _errors_inside(error: object) -> Iterator[BaseException]:
    """``error`` and every error it wraps: requests and urllib3 put the one that says what happened deep inside."""
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop(0)
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend((*current.args, getattr(current, "reason", None), current.__cause__, current.__context__))


def _handshake_error(error: object) -> ssl.SSLError | None:
    """The TLS handshake's own error, if there is one."""
    return next((inner for inner in _errors_inside(error) if isinstance(inner, ssl.SSLError)), None)


def _plain_reason(error: object) -> str:
    """The system's words for a failed connection ("Connection refused"), else the error's own text."""
    system = (inner.strerror for inner in _errors_inside(error) if isinstance(inner, OSError) and inner.strerror)
    return next(system, str(error))


def _is_this_container(url: str) -> bool:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    return host in ("localhost", "::1") or host.startswith("127.")


def ssl_failed_message(reason: object) -> str:
    handshake = _handshake_error(reason)
    if isinstance(handshake, ssl.SSLCertVerificationError):
        problem = (handshake.verify_message or str(handshake)).rstrip(".")
        return (
            f"Couldn't verify the SSL certificate: {problem}. "
            "If the certificate is your own (self-signed, or from your own certificate authority), turn off "
            "Verify SSL certificate. To keep it checked, connect with an address the certificate covers and let "
            "this app trust it with REQUESTS_CA_BUNDLE."
        )
    # Not a refused certificate: most often an https:// URL on a port that only speaks http.
    return redact_secrets(
        f"Couldn't connect over HTTPS: {handshake or reason}. "
        "Check that the URL's http:// or https:// matches what the server uses on that port."
    )


def timed_out_message(name: str, url: str, seconds: float | None = None) -> str:
    after = f" after {seconds:g}s" if seconds else ""
    return redact_secrets(
        f"Connection to {name} at {url} timed out{after}. Check that it is running and not overloaded."
    )


def unreachable_message(name: str, url: str, reason: object) -> str:
    advice = (
        "Inside Docker, localhost is this app's own container. Use your server's IP address."
        if is_docker_environment() and _is_this_container(url)
        else "Check the URL, that the server is running, and that no firewall or VPN blocks it from this container."
    )
    return redact_secrets(f"Couldn't connect to {name} at {url}: {_plain_reason(reason)}. {advice}")
