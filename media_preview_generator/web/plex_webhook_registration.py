"""Programmatic registration of Plex Pass webhooks via plex.tv account API.

Wraps :class:`plexapi.myplex.MyPlexAccount` so the app can register and
unregister its own webhook (``/api/webhooks/server/<id>``) with Plex without
the user having to copy-paste the URL into the Plex Web Settings page.
Old installs that registered the legacy ``/api/webhooks/plex`` URL keep
working (the inbound endpoint stays mounted), and ``register()`` removes
that variant on the same host.

The plex.tv webhook endpoint requires a Plex Pass subscription on the
server-owner account.  All helpers raise :class:`PlexWebhookError` with a
human-readable message when registration fails for any reason
(missing token, no Plex Pass, network error, etc.).
"""

from __future__ import annotations

from urllib.parse import urlencode, urlparse, urlunparse

from loguru import logger

from ..utils import redact_secrets

_TOKEN_REJECTED = (
    "Plex token was rejected by plex.tv. Sign in to Plex again in Edit server, Connection tab, then try again."
)


class PlexWebhookError(Exception):
    """Raised when a Plex webhook registration call fails.

    The :attr:`reason` attribute carries a short, machine-readable code
    so the API layer can drive UI behaviour without re-parsing the
    message string:

    * ``"missing_token"`` — no Plex token configured
    * ``"missing_url"`` — caller passed an empty webhook URL
    * ``"plex_pass_required"`` — account does not have Plex Pass
    * ``"unauthorized"`` — token rejected by plex.tv
    * ``"network_error"`` — connection / TLS / timeout failure
    * ``"unknown"`` — anything else
    """

    def __init__(self, message: str, reason: str = "unknown") -> None:
        super().__init__(message)
        self.reason = reason


def _account(token: str):
    """Build a :class:`MyPlexAccount` from a Plex token.

    Raises:
        PlexWebhookError: When the token is missing/invalid or plex.tv
            cannot be reached.
    """
    if not token or not str(token).strip():
        raise PlexWebhookError("Plex token is not configured", reason="missing_token")

    try:
        from plexapi.exceptions import BadRequest, Unauthorized
        from plexapi.myplex import MyPlexAccount
    except ImportError as exc:
        raise PlexWebhookError(f"plexapi is not available: {exc}", reason="unknown") from exc

    try:
        return MyPlexAccount(token=str(token).strip())
    except Unauthorized as exc:
        raise PlexWebhookError(_TOKEN_REJECTED, reason="unauthorized") from exc
    except BadRequest as exc:
        raise PlexWebhookError(
            f"plex.tv rejected the account request: {redact_secrets(str(exc))}", reason="unknown"
        ) from exc
    except Exception as exc:  # network / TLS / timeout
        raise PlexWebhookError(f"Could not reach plex.tv: {redact_secrets(str(exc))}", reason="network_error") from exc


def _webhook_error(account, exc: Exception, action: str) -> PlexWebhookError:
    """Turn a failed webhook call into a :class:`PlexWebhookError`.

    plexapi raises ``BadRequest`` for every status it has no type for (403, 429, 5xx), so the error alone can't say
    whether the account has Plex Pass. The account's own subscription flag does. Only when plex.tv sent no flag is a
    401 or 403 read as a missing Plex Pass.

    Args:
        account: The signed-in ``MyPlexAccount``.
        exc: What the webhook call raised.
        action: What failed, completing "Couldn't ...".
    """
    from plexapi.exceptions import Unauthorized

    text = str(exc)
    token_rejected = isinstance(exc, Unauthorized) or "(401)" in text
    subscribed = getattr(account, "subscriptionActive", None)
    if subscribed is False or (subscribed is None and (token_rejected or "(403)" in text)):
        return PlexWebhookError(
            "Webhooks require an active Plex Pass subscription on the server-owner account.",
            reason="plex_pass_required",
        )
    if token_rejected:
        return PlexWebhookError(_TOKEN_REJECTED, reason="unauthorized")
    return PlexWebhookError(f"Couldn't {action}: {redact_secrets(text)}", reason="unknown")


def _read_webhooks(account) -> list[str]:
    """Return the account's webhook URLs exactly as plex.tv stores them (``deleteWebhook`` needs the exact text)."""
    return [str(u) for u in (account.webhooks() or []) if u]


def _normalize_url(url: str) -> str:
    """Trim whitespace and a trailing slash so URL comparisons are stable."""
    if not url:
        return ""
    return str(url).strip().rstrip("/")


def _base_url(url: str) -> str:
    """Return the URL without its query string or fragment.

    Used for matching the user-facing base URL against URLs Plex has
    stored — those may have a ``?token=...`` query param appended for
    authentication.  Trailing slashes are stripped so the result is
    stable for equality comparisons.
    """
    if not url:
        return ""
    parsed = urlparse(str(url).strip())
    base = urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, "", ""))
    return base.rstrip("/")


def _build_authenticated_url(url: str, auth_token: str | None) -> str:
    """Append ``?token=<auth_token>`` so Plex can authenticate.

    Plex's webhook UI does not allow custom headers, so the only way to
    authenticate POSTs from Plex Media Server is to embed the token in
    the URL. Any query already on ``url`` is replaced. When ``auth_token``
    is empty no token is added (the endpoint will then 401, which is what
    we want).
    """
    base = _base_url(url)
    if not base or not auth_token:
        return base
    return f"{base}?{urlencode({'token': auth_token})}"


def has_plex_pass(token: str) -> bool:
    """Return ``True`` when the account has an active Plex Pass subscription.

    Returns ``False`` for any failure mode (missing token, network error,
    no subscription) so callers can use this as a quick UI gate without
    needing to handle exceptions.
    """
    try:
        account = _account(token)
    except PlexWebhookError:
        return False

    try:
        sub_active = bool(getattr(account, "subscriptionActive", False))
    except Exception:
        sub_active = False

    if sub_active:
        return True

    # Some plexapi versions expose the flag as ``hasPlexPass``; fall back
    # to that, then to a final probe of the webhooks endpoint, which
    # plex.tv only allows for Plex Pass accounts.
    try:
        if bool(getattr(account, "hasPlexPass", False)):
            return True
    except Exception:
        pass

    try:
        account.webhooks()
        return True
    except Exception:
        return False


def list_webhooks(token: str) -> list[str]:
    """Return all webhook URLs currently registered on the account.

    Raises:
        PlexWebhookError: On any failure (missing token, no Plex Pass,
            network error).
    """
    account = _account(token)
    try:
        urls = _read_webhooks(account)
    except Exception as exc:
        raise _webhook_error(account, exc, "list Plex webhooks") from exc
    return [_normalize_url(u) for u in urls]


def is_registered(token: str, url: str) -> bool:
    """Return ``True`` when a webhook with this base URL is registered.

    Match is performed on the base URL only — query strings (the
    ``?token=...`` we attach for auth) are stripped before comparison so
    the UI status probe works regardless of whether the registered URL
    has the token embedded.

    Returns ``False`` for any failure mode so this can be used as a
    cheap UI status probe.
    """
    target_base = _base_url(url)
    if not target_base:
        return False
    try:
        return any(_base_url(u) == target_base for u in list_webhooks(token))
    except PlexWebhookError:
        return False


def register(token: str, url: str, auth_token: str | None = None) -> list[str]:
    """Register ``url`` as a Plex webhook (idempotent).

    The new URL is added before any old entry is removed, so a failed call never leaves the account without the
    webhook it had.

    Args:
        token: Plex token (account-level) used to talk to plex.tv.
        url: Fully-qualified webhook URL Plex will POST to.  May be the
            user-facing base URL — the auth token is appended below.
        auth_token: Webhook authentication secret to embed in the
            registered URL as a ``?token=`` query parameter.  Plex's
            webhook UI does not support custom headers, so this is the
            only way for Plex to authenticate against the receiving
            endpoint.

    Returns:
        The list of registered webhook URLs after the call.

    Raises:
        PlexWebhookError: On any failure.
    """
    target_base = _base_url(url)
    if not target_base:
        raise PlexWebhookError("Webhook URL is empty", reason="missing_url")

    target_with_auth = _build_authenticated_url(target_base, auth_token)

    account = _account(token)

    try:
        current = _read_webhooks(account)
    except Exception as exc:
        raise _webhook_error(account, exc, "read the existing Plex webhooks") from exc

    # Stale: the same base URL with another (or no) token, for example after a secret change, and the legacy
    # ``/api/webhooks/plex`` URL on the same host. Both would fire next to the new one.
    target_parsed = urlparse(target_base)
    legacy_target = urlunparse((target_parsed.scheme, target_parsed.netloc, "/api/webhooks/plex", "", "", ""))
    stale = [u for u in current if u != target_with_auth and _base_url(u) in (target_base, legacy_target)]
    present = target_with_auth in current
    if present and not stale:
        logger.debug("Plex webhook already registered: {}", target_base)
        return current

    if not present:
        try:
            account.addWebhook(target_with_auth)
        except Exception as exc:
            raise _webhook_error(account, exc, "register the Plex webhook") from exc
        logger.info("Registered Plex webhook (token embedded in URL): {}", target_base)

    for stale_url in stale:
        try:
            account.deleteWebhook(stale_url)
            logger.info("Removed stale Plex webhook with old auth: {}", _base_url(stale_url))
        except Exception as exc:
            logger.warning(
                "Could not remove the old Plex webhook entry {} on plex.tv ({}). "
                "The new one is registered, but Plex keeps calling the old URL until you delete it at https://app.plex.tv/desktop#!/account → Webhooks.",
                _base_url(stale_url),
                redact_secrets(str(exc)),
            )

    try:
        return _read_webhooks(account)
    except Exception:
        return current if present else [*current, target_with_auth]


def unregister(token: str, url: str) -> list[str]:
    """Remove the webhook for ``url`` from the account.

    Matches by base URL so that any registered variants — with or
    without the ``?token=...`` query param — are all removed in a
    single call.

    Args:
        token: Plex authentication token.
        url: Webhook URL to remove (base URL is fine).

    Returns:
        The list of registered webhook URLs after the call.

    Raises:
        PlexWebhookError: On any failure other than "not registered",
            which is treated as a no-op success.
    """
    target_base = _base_url(url)
    if not target_base:
        raise PlexWebhookError("Webhook URL is empty", reason="missing_url")

    account = _account(token)

    try:
        current = _read_webhooks(account)
    except Exception as exc:
        raise _webhook_error(account, exc, "read the existing Plex webhooks") from exc

    matches = [u for u in current if _base_url(u) == target_base]
    if not matches:
        logger.debug("Plex webhook not registered (no-op): {}", target_base)
        return current

    for match in matches:
        try:
            account.deleteWebhook(match)
        except Exception as exc:
            raise _webhook_error(account, exc, "remove the Plex webhook") from exc
        logger.info("Removed Plex webhook: {}", target_base)

    try:
        return _read_webhooks(account)
    except Exception:
        return [u for u in current if u not in matches]
