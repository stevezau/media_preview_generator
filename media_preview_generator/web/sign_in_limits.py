"""Rate limits, and how many wrong access tokens, webhook secrets, node keys and codes the app takes, and from whom.

Every place that checks a credential counts a wrong one here: the two sign-in routes, the API's token headers and the
webhook receivers, and a node's requests. A right one is never counted. Over a limit, the address is answered 429 before
its credential is looked at, or a right guess would show through the limit. There are two exceptions. A webhook receiver
accepts the webhook secret before asking here, so another sender's old token can't cost an import. A node's own key
(32 random bytes, too many to guess) is accepted the same way, so a stranger at its address can't cut it off.
"""

import os
from collections.abc import Callable
from functools import wraps
from typing import Any

from flask import abort, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from limits import parse
from loguru import logger

# Routes add their own limits with ``limiter.limit``. Dashboard APIs have none since they poll frequently.
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[],
    storage_uri=os.environ.get("RATELIMIT_STORAGE_URL", "memory://"),
)

# Wrong tokens a minute from one network connection address, over every place that takes one. A client is stopped by
# its own limit first (5 on the sign-in page, 10 elsewhere), so one can't lock out the rest behind their proxy.
_FAILED_PER_PEER = parse("60 per minute")

# Token headers, and webhooks, each have an allowance for each client address, as large as the sign-in API's.
API_TOKENS = "failed-tokens"
WEBHOOKS = "failed-webhooks"
_SCRIPT_PER_CLIENT = "10 per minute"

# Where a sign-in route keeps its own allowance for note_failed_sign_in.
_SIGN_IN_ALLOWANCE = "media_preview_generator.sign_in_allowance"


def _connection_peer() -> str:
    """The address that opened the connection. A client can't change it, as it can the ``X-Forwarded-For`` header."""
    before_proxy_headers = request.environ.get("werkzeug.proxy_fix.orig") or {}
    return before_proxy_headers.get("REMOTE_ADDR") or get_remote_address()


def _allowances(scope: str, per_client: str) -> list[tuple[Any, ...]]:
    """``(limit, scope, *address)`` of each count this request's wrong credential goes into; none with limits off.

    A client's own count is kept under its connection as well: somebody who writes another client's address in
    ``X-Forwarded-For`` would otherwise use up that client's allowance and keep it from signing in.
    """
    if not (limiter.enabled and limiter.initialized):
        return []
    peer = _connection_peer()
    return [(parse(per_client), scope, peer, get_remote_address()), (_FAILED_PER_PEER, "failed-peer", peer)]


def _refuse_if_used_up(scope: str, per_client: str) -> None:
    for limit, *key in _allowances(scope, per_client):
        if not limiter.limiter.test(limit, *key):
            logger.warning(
                "Refused {} from {}: too many wrong access tokens, webhook secrets, node keys or codes ({}). Try again in a minute.",
                request.path,
                key[-1],
                limit,
            )
            abort(429, description=str(limit))


def _count_failure(scope: str, per_client: str) -> None:
    for limit, *key in _allowances(scope, per_client):
        limiter.limiter.hit(limit, *key)


def check_credentials(matches: Callable[[], bool], *, scope: str = API_TOKENS) -> bool:
    """Check the token or secret a script or webhook sent, counting a wrong one.

    Args:
        matches: Whether what was sent is right. Not called once the address is over its limit.
        scope: The count a wrong one goes into.

    Returns:
        What ``matches`` answered.

    Raises:
        TooManyRequests: This client or connection address has sent too many wrong ones.
    """
    _refuse_if_used_up(scope, _SCRIPT_PER_CLIENT)
    if matches():
        return True
    _count_failure(scope, _SCRIPT_PER_CLIENT)
    return False


def note_failed_sign_in() -> None:
    """Count a wrong token on a route under :func:`limit_failed_sign_ins`."""
    _count_failure(*request.environ[_SIGN_IN_ALLOWANCE])


def limit_failed_sign_ins(per_client: str) -> Callable[[Callable], Callable]:
    """Answer 429 once a sign-in route has seen too many wrong tokens.

    Args:
        per_client: The route's own limit for each client address (``"5 per minute"``).

    Returns:
        A decorator for the route, which reports each wrong token with :func:`note_failed_sign_in`.
    """

    def decorate(view: Callable) -> Callable:
        @wraps(view)
        def limited(*args, **kwargs):
            if request.method == "POST":
                allowance = (f"sign-in:{request.endpoint}", per_client)
                _refuse_if_used_up(*allowance)
                request.environ[_SIGN_IN_ALLOWANCE] = allowance
            return view(*args, **kwargs)

        return limited

    return decorate
