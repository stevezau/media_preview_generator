"""One wording for each way a connection to a server can fail, shared by every connection test."""

import ssl


def _certificate_problem(error: object) -> str:
    """The handshake's own reason (``IP address mismatch, ...``) from under requests' and urllib3's wrappers."""
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return (current.verify_message or str(current)).rstrip(".")
        if isinstance(current, BaseException):
            pending.extend((*current.args, getattr(current, "reason", None), current.__cause__, current.__context__))
    return str(error)


def ssl_failed_message(reason: object) -> str:
    return (
        f"Couldn't verify the SSL certificate: {_certificate_problem(reason)}. "
        "If the certificate is your own (self-signed, or from your own certificate authority), turn off "
        "Verify SSL certificate. To keep it checked, connect with an address the certificate covers and let "
        "this app trust it with REQUESTS_CA_BUNDLE."
    )


def timed_out_message(name: str, url: str, seconds: float | None = None) -> str:
    after = f" after {seconds:g}s" if seconds else ""
    return f"Connection to {name} at {url} timed out{after}. Check that it is running and not overloaded."


def unreachable_message(name: str, url: str, reason: object) -> str:
    return (
        f"Couldn't connect to {name} at {url}: {reason}. "
        "Check the URL, that the server is running, and that no firewall or VPN blocks it from this container."
    )
