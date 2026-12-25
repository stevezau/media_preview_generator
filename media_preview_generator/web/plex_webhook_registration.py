"""Programmatic registration of Plex Pass webhooks via plex.tv account API.

Wraps :class:`plexapi.myplex.MyPlexAccount` so the app can register and
unregister its own webhook (``/api/webhooks/server/<id>``) with Plex without
the user having to copy-paste the URL into the Plex Web Settings page.
Old installs that registered the legacy ``/api/webhooks/plex`` or
``/api/webhooks/incoming`` URL keep working (the inbound endpoints stay
mounted), and :func:`app_webhooks` recognises those entries as this app's.

The plex.tv webhook endpoint requires a Plex Pass subscription on the
server-owner account.  All helpers raise :class:`PlexWebhookError` with a
human-readable message when registration fails for any reason
(missing token, no Plex Pass, network error, etc.).
"""

from __future__ import annotations

import secrets
from collections.abc import Iterable
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

from flask import request
from loguru import logger

from ..utils import is_docker_environment, redact_secrets

# The address that covers every server. People add it in Plex by hand, so it is never replaced by one server's own.
_INCOMING_PATH = "/api/webhooks/incoming"
# Where earlier versions told Plex to post. Plex keeps calling such an entry until it is removed.
_LEGACY_PATHS = ("/api/webhooks/plex", _INCOMING_PATH)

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


def base_url(url: str) -> str:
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
    base = base_url(url)
    if not base or not auth_token:
        return base
    return f"{base}?{urlencode({'token': auth_token})}"


def _path_prefix(url: str) -> str:
    """The path a reverse proxy puts this app under in ``url``, or ``""``."""
    path = urlparse(base_url(url)).path
    return path[: path.find("/api/webhooks/")] if "/api/webhooks/" in path else ""


def is_incoming(url: str, *saved: str) -> bool:
    """Whether ``url`` is this app's address that covers every server.

    Args:
        url: A webhook URL.
        saved: The URLs the server stores; their path prefixes are this app's. None means no prefix.
    """
    prefixes = {_path_prefix(other) for other in saved if other} or {""}
    return urlparse(base_url(url)).path in {prefix + _INCOMING_PATH for prefix in prefixes}


def has_token(url: str, auth_token: str | None) -> bool:
    """Whether ``url`` carries ``auth_token`` as its ``?token=``. Never true for an empty token."""
    return bool(auth_token) and parse_qs(urlparse(url).query).get("token") == [auth_token]


def _with_token(url: str, auth_token: str | None) -> str:
    """``url`` with ``auth_token`` as its ``?token=``, the rest of its query kept."""
    if not auth_token or has_token(url, auth_token):
        return url
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True)) | {"token": auth_token}
    return urlunparse(parsed._replace(query=urlencode(query)))


def incoming_entries(registered: Iterable[str], urls: Iterable[str]) -> list[str]:
    """The ``registered`` entries at the every-server address on the host of one of ``urls``."""
    saved = [(urlparse(base_url(url))[:2], url) for url in urls if url]
    return [url for url in registered if any(urlparse(url)[:2] == host and is_incoming(url, o) for host, o in saved)]


def _replace(account, current: list[str], wanted: list[str], stale: list[str]) -> list[str]:
    """Add the ``wanted`` entries plex.tv doesn't list yet, then delete the ``stale`` ones.

    Raises:
        PlexWebhookError: An entry couldn't be added. Nothing has been deleted then.
    """
    missing = [url for url in wanted if url not in current]
    for url in missing:
        try:
            account.addWebhook(url)
        except Exception as exc:
            raise _webhook_error(account, exc, "register the Plex webhook") from exc
        logger.info("Registered Plex webhook (token embedded in URL): {}", base_url(url))

    for stale_url in stale:
        try:
            account.deleteWebhook(stale_url)
            logger.info("Removed stale Plex webhook with old auth: {}", base_url(stale_url))
        except Exception as exc:
            logger.warning(
                "Could not remove the old Plex webhook entry {} on plex.tv ({}). "
                "The new one is registered, but Plex keeps calling the old URL until you delete it at https://app.plex.tv/desktop#!/account → Webhooks.",
                base_url(stale_url),
                redact_secrets(str(exc)),
            )

    try:
        return _read_webhooks(account)
    except Exception:
        return [*current, *missing]


def swap_token(token: str, urls: Iterable[str], auth_token: str) -> bool:
    """Give every entry at an address of this app the token ``auth_token``. No entry's address changes.

    Args:
        token: Plex token used to talk to plex.tv.
        urls: The webhook URLs of the server (``app_webhooks``).
        auth_token: The webhook secret.

    Returns:
        True when there was an entry to change.

    Raises:
        PlexWebhookError: On any failure to read or add.
    """
    account = _account(token)
    try:
        current = _read_webhooks(account)
    except Exception as exc:
        raise _webhook_error(account, exc, "read the existing Plex webhooks") from exc
    stale = [u for u in app_webhooks(current, urls) if not has_token(u, auth_token)]
    if not stale:
        return False
    _replace(account, current, list(dict.fromkeys(_with_token(u, auth_token) for u in stale)), stale)
    return True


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


def app_webhooks(registered: Iterable[str], urls: Iterable[str], *, keep: Iterable[str] = ()) -> list[str]:
    """The entries on plex.tv that are this app's webhook for one server.

    An entry is the server's when it is at the host of one of ``urls``, on the path of one of them or on a path earlier
    versions registered, under the same path prefix. The host alone never decides: other tools' webhooks share it.

    Args:
        registered: The account's webhook URLs, as plex.tv stores them.
        urls: The webhook URLs the server uses or used.
        keep: URLs other Plex servers store. Servers on one account share its webhook list, so these are never matched.

    Returns:
        The matching entries, as given.
    """
    urls = [url for url in urls if url]
    bases = [urlparse(base_url(url)) for url in urls]
    paths = {base.path for base in bases}
    paths |= {_path_prefix(url) + legacy for url in urls if url for legacy in _LEGACY_PATHS}
    mine = {urlunparse((base.scheme, base.netloc, path, "", "", "")) for base in bases for path in paths}
    mine -= {base_url(url) for url in keep}
    return [url for url in registered if base_url(url) in mine]


def register(
    token: str, url: str, auth_token: str | None = None, *, previous: str = "", keep: Iterable[str] = ()
) -> list[str]:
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
        previous: The URL the server was registered at before, if any.
        keep: URLs other Plex servers store, which are left alone.

    Returns:
        The list of registered webhook URLs after the call.

    Raises:
        PlexWebhookError: On any failure.
    """
    target_base = base_url(url)
    if not target_base:
        raise PlexWebhookError("Webhook URL is empty", reason="missing_url")

    target_with_auth = _build_authenticated_url(target_base, auth_token)

    account = _account(token)

    try:
        current = _read_webhooks(account)
    except Exception as exc:
        raise _webhook_error(account, exc, "read the existing Plex webhooks") from exc

    # Every-server entries people added keep their address and take the new token. The one at the saved address is the
    # app's own, so the new address replaces it.
    theirs = {base_url(other) for other in keep}
    saved = base_url(previous)
    every_server = [u for u in incoming_entries(current, [target_base, previous]) if base_url(u) not in theirs]
    incoming = [u for u in every_server if base_url(u) not in {target_base, saved}]
    wanted = list(dict.fromkeys([target_with_auth, *(_with_token(u, auth_token) for u in incoming)]))
    # Stale: the same base URL with another (or no) token, for example after a secret change, and this server's
    # entries at its earlier address or a legacy path. All of them would fire next to the new one.
    replaced = {*app_webhooks(current, [target_base, previous], keep=keep), *every_server}
    stale = [u for u in current if u not in wanted and (base_url(u) == target_base or u in replaced)]
    if not stale and all(u in current for u in wanted):
        logger.debug("Plex webhook already registered: {}", target_base)
        return current

    return _replace(account, current, wanted, stale)


def unregister(token: str, url: str, *, keep: Iterable[str] = (), auth_token: str = "") -> list[str]:
    """Remove the webhook for ``url`` from the account.

    Removes every entry :func:`app_webhooks` matches: with or without
    the ``?token=...`` query param, and at a legacy path on the same host.
    An every-server entry at another address than ``url`` was added by the user: it stays, and takes ``auth_token``.

    Args:
        token: Plex authentication token.
        url: Webhook URL to remove (base URL is fine).
        keep: URLs other Plex servers store, which are left alone.
        auth_token: The webhook secret.

    Returns:
        The list of registered webhook URLs after the call.

    Raises:
        PlexWebhookError: On any failure other than "not registered",
            which is treated as a no-op success.
    """
    target_base = base_url(url)
    if not target_base:
        raise PlexWebhookError("Webhook URL is empty", reason="missing_url")

    account = _account(token)

    try:
        current = _read_webhooks(account)
    except Exception as exc:
        raise _webhook_error(account, exc, "read the existing Plex webhooks") from exc

    matches = app_webhooks(current, [target_base], keep=keep)
    theirs = [u for u in matches if is_incoming(u, target_base) and base_url(u) != target_base]
    matches = [u for u in matches if u not in theirs]
    moved = [u for u in theirs if auth_token and not has_token(u, auth_token)]
    if moved:
        current = _replace(account, current, list(dict.fromkeys(_with_token(u, auth_token) for u in moved)), moved)
    if not matches:
        logger.debug("Plex webhook not registered (no-op): {}", target_base)
        return current

    for match in matches:
        try:
            account.deleteWebhook(match)
        except Exception as exc:
            raise _webhook_error(account, exc, "remove the Plex webhook") from exc
        logger.info("Removed Plex webhook: {}", base_url(match))

    try:
        return _read_webhooks(account)
    except Exception:
        return [u for u in current if u not in matches]


def webhook_url(server_id: str | None = None) -> str:
    """Webhook URL a media server should POST to, on the host the browser is using.

    ``request.host_url`` makes a session connected via http://10.0.0.5:8080 get a URL the
    media server can reach from its own network. With ``server_id`` the per-server route
    (:func:`webhook_router.webhook_per_server`) is returned, which routes unambiguously
    between servers of the same type; without it, the universal ``/incoming`` route.
    """
    base = request.host_url.rstrip("/")
    if server_id:
        return f"{base}/api/webhooks/server/{server_id}"
    return f"{base}/api/webhooks/incoming"


def rebuild_path_preserving_host(url: str | None, server_id: str | None) -> str:
    """Rewrite ``url``'s path to ``/api/webhooks/server/<id>`` while keeping scheme+host.

    Existing installs persisted ``output.webhook_public_url`` pointing
    at the legacy ``/api/webhooks/incoming`` route. The user's custom
    host (e.g. a reverse-proxy domain like ``previews.example.com``) is
    the load-bearing bit — Plex Media Server has to be able to reach
    it. The path is ours to migrate. So: keep the host the user
    configured, swap the path for the per-server form.

    When ``url`` is empty or unparseable, falls back to
    :func:`webhook_url`. When ``server_id`` is empty,
    falls back to the legacy ``/incoming`` path because we have nothing
    to pin to.
    """
    if not url:
        return webhook_url(server_id)
    parsed = urlparse(url.strip())
    if not parsed.scheme or not parsed.netloc:
        return webhook_url(server_id)
    new_path = f"/api/webhooks/server/{server_id}" if server_id else "/api/webhooks/incoming"
    return urlunparse((parsed.scheme, parsed.netloc, new_path, "", "", ""))


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _url_has_loopback_host(url: str) -> bool:
    """True when the URL's hostname resolves to the local loopback interface."""
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except (ValueError, AttributeError):
        return False
    return host in _LOOPBACK_HOSTS


def loopback_in_docker_warning(url: str) -> str | None:
    """Return a user-facing warning when `url` points at localhost from a container.

    Inside a Docker container, `localhost` refers to the container itself —
    not the host — so any URL the user configured against `localhost` will be
    unreachable from the running app. Outside Docker (native install) we
    stay out of the way because loopback URLs work fine there.
    """
    if _url_has_loopback_host(url) and is_docker_environment():
        return (
            f"The webhook URL '{url}' points to localhost, which inside a Docker "
            "container is the container itself, not the host. Use the "
            "Docker host's LAN IP or a DNS name reachable from both this "
            "container and your Plex Media Server "
            "(e.g. http://192.168.1.50:9191/api/webhooks/incoming)."
        )
    return None


def server_token(server_entry: dict | None) -> str:
    """The Plex token a server entry stores (``auth.token``).

    The global token is the first enabled Plex server's, so it stands in only when there is no server entry at all:
    a second server without its own token must not act on the first server's Plex account.
    """
    from .settings_manager import get_settings_manager

    if server_entry is None:
        return (get_settings_manager().plex_token or "").strip()
    return str((server_entry.get("auth") or {}).get("token") or "").strip()


def stored_webhook_url(server_entry: dict | None) -> str:
    """The webhook URL saved on a server entry, or ``""``."""
    if not server_entry:
        return ""
    return str((server_entry.get("output") or {}).get("webhook_public_url") or "").strip()


def own_webhook_urls(server_entry: dict) -> list[str]:
    """The addresses a webhook of this server may be at: the stored URL and its per-server form."""
    url = stored_webhook_url(server_entry)
    return [url, rebuild_path_preserving_host(url, server_entry.get("id"))]


def other_webhook_urls(server_entry: dict | None) -> list[str]:
    """The webhook URLs the other Plex servers store: the ones an action on this server leaves on plex.tv."""
    from .settings_manager import get_settings_manager

    own_id = server_entry.get("id") if server_entry else None
    return [
        stored_webhook_url(other)
        for other in get_settings_manager().get("media_servers") or []
        if isinstance(other, dict) and (other.get("type") or "").lower() == "plex" and other.get("id") != own_id
    ]


def plex_webhook_auth_token() -> str:
    """The webhook secret to embed in the registered Plex webhook URL, generated and saved if there is none.

    Plex's webhook UI offers no way to set headers or HTTP Basic credentials, so the only way for Plex Media Server
    to authenticate against this app is a ``?token=`` query parameter. The URL is stored at plex.tv, so it must never
    carry the access token. Every Plex server shares the one global ``webhook_secret``.
    """
    from .settings_manager import get_settings_manager

    settings = get_settings_manager()
    with settings.locked():
        secret = str(settings.get("webhook_secret") or "").strip()
        if not secret:
            secret = secrets.token_urlsafe(32)
            settings.set("webhook_secret", secret)
            logger.info("Generated a webhook secret for the Plex webhook (Automation → Triggers → Settings).")
    return secret


def reregister_plex_webhooks_after_secret_rotation(settings) -> list[str]:
    """Re-register each Plex server's direct webhook that is still on plex.tv, so Plex picks up the new token.

    Rotating ``webhook_secret`` invalidates the ``?token=`` query embedded in
    every previously-registered Plex webhook URL. Without re-registering, Plex
    Media Server keeps posting with the stale token and we silently start
    rejecting all of its events.

    Only the token of an entry changes, never its address: that is for the Register button.

    A saved ``webhook_public_url`` outlives Unregister (it pre-fills the user's
    host on the server card), so only a webhook plex.tv still lists is
    re-registered: one the user removed stays removed (#438).

    Best-effort per server — one failed registration shouldn't block the
    others or the save itself. Each failure logs a traceback so the operator
    can re-register manually from Servers → Edit → Webhook & Scanner.

    Returns:
        The names of the servers whose webhook was re-registered.
    """
    reregistered: list[str] = []
    try:
        for entry in settings.get("media_servers") or []:
            if not isinstance(entry, dict) or (entry.get("type") or "").lower() != "plex":
                continue
            token = server_token(entry)
            if not token or not stored_webhook_url(entry):
                continue
            name = entry.get("name") or entry.get("id")
            try:
                urls = own_webhook_urls(entry)
                if not app_webhooks(list_webhooks(token), urls):
                    logger.info("Plex webhook for {!r} isn't registered on plex.tv; leaving it unregistered", name)
                    continue
                if swap_token(token, urls, plex_webhook_auth_token()):
                    reregistered.append(str(name))
                    logger.info("Plex webhook re-registered for {!r} after secret rotation", name)
            except Exception:
                logger.opt(exception=True).warning(
                    "Could not re-register Plex webhook for {!r} after secret rotation. "
                    "Plex will keep posting with the old token until you re-register from "
                    "Servers → Edit → Webhook & Scanner.",
                    name,
                )
    except Exception:
        logger.opt(exception=True).warning(
            "Webhook secret rotation re-registration failed unexpectedly.",
        )
    return reregistered
