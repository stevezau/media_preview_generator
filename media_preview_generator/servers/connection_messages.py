"""One wording for each way a connection to a server can fail, shared by every connection test."""


def ssl_failed_message(reason: object) -> str:
    return (
        f"Couldn't verify the SSL certificate: {reason}. "
        "If the server uses a self-signed certificate, turn off Verify SSL or use an http:// URL."
    )


def timed_out_message(name: str, url: str) -> str:
    return f"Connection to {name} at {url} timed out. Check that it is running and not overloaded."


def unreachable_message(name: str, url: str) -> str:
    return f"Couldn't connect to {name} at {url}. Check the URL and that the server is running and reachable from this app."
