"""One wording for each way a connection to a server can fail, shared by every connection test."""


def ssl_failed_message(reason: object) -> str:
    return (
        f"Couldn't verify the SSL certificate: {reason}. "
        "If the server uses a self-signed certificate, turn off Verify SSL or use an http:// URL."
    )


def timed_out_message(name: str, url: str, seconds: float | None = None) -> str:
    after = f" after {seconds:g}s" if seconds else ""
    return f"Connection to {name} at {url} timed out{after}. Check that it is running and not overloaded."


def unreachable_message(name: str, url: str, reason: object) -> str:
    return (
        f"Couldn't connect to {name} at {url}: {reason}. "
        "Check the URL, that the server is running, and that no firewall or VPN blocks it from this container."
    )
