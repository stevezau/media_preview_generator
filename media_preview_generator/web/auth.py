"""Sign-in for the web interface: the access token, browser sessions, and sign-in by a reverse proxy.

The access token comes from WEB_AUTH_TOKEN, or from auth.json in the config folder, which the app makes on first start.
"""

import hashlib
import hmac
import json
import os
import secrets
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import wraps
from typing import Any, NamedTuple, cast

from flask import current_app, jsonify, redirect, request, session, url_for
from loguru import logger

from ..utils import atomic_json_save, backup_file, get_config_dir
from .browser_sessions import SESSION_ID_KEY, BrowserSessions
from .sign_in_limits import check_credentials

# The folder is read once, unlike every other reader of it: AUTH_FILE and the token remembered for it stay on one file
# for the life of the process.
AUTH_FILE = os.path.join(get_config_dir(), "auth.json")

# Auth method constants (mirrors *arr ecosystem AuthenticationMethod convention)
AUTH_METHOD_INTERNAL = "internal"
AUTH_METHOD_EXTERNAL = "external"
AUTH_METHOD_PROXY = "proxy"
_AUTH_METHODS = (AUTH_METHOD_INTERNAL, AUTH_METHOD_PROXY, AUTH_METHOD_EXTERNAL)

# Where a signed-in session keeps the proof of the access token it signed in with.

# The shortest access token the app saves. WEB_AUTH_TOKEN may be shorter; the start-up log then warns about it.
MIN_TOKEN_LENGTH = 8

DEFAULT_PROXY_SECRET_HEADER = "X-MPG-Proxy-Secret"
DEFAULT_PROXY_USER_HEADER = "Remote-User"
MIN_PROXY_SECRET_LENGTH = 32

# What a signed-in session holds under this key: a fingerprint of the access token it signed in with.
_SESSION_KEY = "authenticated"


class ProxyAuthConfigError(RuntimeError):
    """AUTH_METHOD=proxy is set without a usable AUTH_PROXY_SECRET, or AUTH_PROXY_LOGOUT_URL is not an address."""


class TokenNotSavedError(OSError):
    """auth.json couldn't be written, so the access token is unchanged. The message is shown to the user."""


class _KnownToken(NamedTuple):
    """An access token held in memory for the times auth.json can't give one."""

    auth_file: str
    token: str
    saved: bool  # False: the app made it but couldn't write it to auth_file
    generated: bool  # the app made it for a new install, so nobody has chosen one yet; only known when not saved


_token_lock = threading.RLock()  # guards auth.json, and the two names below
_known_token: _KnownToken | None = None
_logged_unreadable = ""  # the auth.json already named in the log as unreadable, so one bad file is one line
_token_change_listener: Callable[[], None] | None = None
_sign_out_listener: Callable[[str], None] | None = None


def set_token_change_listener(listener: Callable[[], None]) -> None:
    """Call ``listener`` whenever the app finds the access token replaced, however it was replaced."""
    global _token_change_listener
    _token_change_listener = listener


def set_sign_out_listener(listener: Callable[[str], None]) -> None:
    """Call ``listener`` with the session's id whenever a browser signs out."""
    global _sign_out_listener
    _sign_out_listener = listener


def _remember_token(token: str, *, saved: bool, generated: bool = False) -> None:
    """Hold ``token`` as the one in use, and tell the listener when it replaces another."""
    global _known_token
    previous = _known_for_auth_file()
    _known_token = _KnownToken(AUTH_FILE, token, saved, generated)
    if previous is not None and previous.token != token and _token_change_listener is not None:
        _token_change_listener()


def generate_token() -> str:
    """Generate a cryptographically secure random token."""
    return secrets.token_urlsafe(32)


def mask_token(token: str) -> str:
    """The token as logs and the API show it: its last 4 characters, or none of them for a short token.

    What stays hidden is at least as long as the shortest token the app accepts.
    """
    return f"****{token[-4:]}" if len(token) - 4 >= MIN_TOKEN_LENGTH else "****"


def holds_token(data: Any) -> bool:
    """True when ``data`` is what auth.json must hold: an object whose ``token`` is text, not just spaces."""
    return isinstance(data, dict) and isinstance(data.get("token"), str) and bool(data["token"].strip())


def load_auth_config() -> dict:
    """Read auth.json.

    Returns:
        Its contents, or {} when there is no file yet.

    Raises:
        OSError: The file is there but can't be read now, so it may well hold the token in use.
        ValueError: The file was read, but it holds no access token (cut short, empty, not JSON, another shape).
    """
    try:
        with open(AUTH_FILE, encoding="utf-8") as f:
            config = json.load(f)
    except FileNotFoundError:
        return {}
    if not holds_token(config):
        raise ValueError("it has no access token in it")
    return config


def save_auth_config(config: dict) -> None:
    """Write auth.json, readable by the app's user only.

    Raises:
        OSError: It couldn't be written; the file is as it was.
    """
    atomic_json_save(AUTH_FILE, config, permissions=0o600)


_logged_env_token = False


def _env_token() -> str | None:
    """Return the WEB_AUTH_TOKEN env value, stripped, or None.

    Whitespace is trimmed because incoming tokens are stripped in
    :func:`check_token_headers`; a trailing space/newline in the env var
    (common when pasting into Unraid's masked field) would otherwise make the
    stored token never match the one the user types — presenting as the token
    being "ignored". A whitespace-only value is treated as unset rather than
    locking the app to an unusable token.
    """
    raw = os.environ.get("WEB_AUTH_TOKEN")
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


def get_auth_token() -> str | None:
    """Get the access token: WEB_AUTH_TOKEN, else the one in auth.json, else a new one saved there.

    auth.json is read on every call, because users change it while the app runs. When it gives no token (it can't be
    read, or is half written), the token in use stays until the app stops. Without one, a file that holds no token is
    replaced and a copy is kept; a file that can't be read is never written over, since it may hold a good token.

    Returns:
        The token, never empty. None when auth.json can't be read and no token was read from it before: no token signs
        in until it can be read.
    """
    global _logged_env_token, _logged_unreadable
    env_token = _env_token()
    if env_token:
        if not _logged_env_token:
            logger.info("Using the access token from the WEB_AUTH_TOKEN environment variable")
            _logged_env_token = True
        return env_token

    damage = None
    with _token_lock:
        known = _known_for_auth_file()
        try:
            config = load_auth_config()
        except (OSError, ValueError) as e:
            if known is not None or not isinstance(e, ValueError):
                if _logged_unreadable != AUTH_FILE:
                    _log_unreadable_auth_file(e, token_known=known is not None)
                    _logged_unreadable = AUTH_FILE
                return known.token if known else None
            config, damage = {}, e
        _logged_unreadable = ""
        if config:
            token = config["token"].strip()
            _remember_token(token, saved=True)
            return token
        if known and not known.saved:
            return known.token
        token, saved = _make_token(first=damage is None)
    # Outside the lock: what it says depends on the settings, whose lock is taken before this one elsewhere.
    if saved:
        _log_new_token(token, damage)
    return token


def _known_for_auth_file() -> _KnownToken | None:
    return _known_token if _known_token is not None and _known_token.auth_file == AUTH_FILE else None


def _make_token(*, first: bool) -> tuple[str, bool]:
    """Make the access token for an auth.json that is missing or holds none, and save it there.

    When it can't be saved, it is kept in memory, so every check until the app stops compares with the same token.

    Args:
        first: There was no auth.json. A damaged one may have held a token somebody chose, so a new one in its place
            isn't the first visitor's to replace.

    Returns:
        The token, and whether it was saved.
    """
    token = generate_token()
    try:
        _save_token(token, generated=first)
    except TokenNotSavedError as e:
        _remember_token(token, saved=False, generated=first)
        logger.error(
            "{} Until then the app uses a token nobody can read, and makes another one at each start. To choose the "
            "token yourself, set the WEB_AUTH_TOKEN environment variable.",
            e,
        )
        return token, False
    return token, True


def _log_new_token(token: str, damage: ValueError | None) -> None:
    """Log that the app made and saved a token. ``damage`` is what was wrong with the auth.json there was, if any."""
    if damage is not None:
        logger.warning(
            "Couldn't use the access token file {} ({}), so a new token ({}) was made and saved there. The old file is "
            "kept beside it, with a date and .bak added to its name. Scripts and webhooks that use the old token need "
            "the new one.",
            AUTH_FILE,
            damage,
            mask_token(token),
        )
    elif needs_first_token():
        return  # nobody will sign in with this one: the first visitor chooses, as log_token_on_startup says
    else:
        logger.info("Made a new access token ({}) and saved it to {}", mask_token(token), AUTH_FILE)
    _log_where_to_read_token()


def _save_token(token: str, *, generated: bool = False) -> None:
    """Make ``token`` the one in auth.json, first keeping a copy of a file that can't be read as one.

    Args:
        token: The access token.
        generated: The app made it by itself, so nobody has chosen one yet (the first visitor is asked to).

    Raises:
        TokenNotSavedError: The file couldn't be copied or written. It is as it was.
    """
    with _token_lock:
        try:
            try:
                config = load_auth_config()
            except (OSError, ValueError):
                backup_file(AUTH_FILE)
                config = {}
            save_auth_config({**config, "token": token, "generated": generated})
        except OSError as e:
            raise TokenNotSavedError(
                f"Couldn't save the access token to {AUTH_FILE}: {e.strerror or e}. "
                "Check that the app can read and write that file and its folder."
            ) from e
        _remember_token(token, saved=True)


def _log_unreadable_auth_file(error: OSError | ValueError, *, token_known: bool) -> None:
    effect = (
        "The token in use works until the app restarts."
        if token_known
        else "No access token can sign in until it can be read."
    )
    logger.error(
        "Couldn't read the access token from {}: {}. {} Check the file, its owner and its permissions, or set the "
        "WEB_AUTH_TOKEN environment variable.",
        AUTH_FILE,
        getattr(error, "strerror", None) or error,
        effect,
    )


def _log_where_to_read_token() -> None:
    if needs_first_token():
        logger.info("Open the app in a browser to choose your access token.")
        return
    logger.info(
        "Read the full token with: docker exec <container name> cat {} (that path is inside the container)", AUTH_FILE
    )


def regenerate_token() -> str:
    """Replace the saved access token with a new random one.

    Returns:
        The token now in use: the new one, or WEB_AUTH_TOKEN's, which always wins.

    Raises:
        TokenNotSavedError: The new token couldn't be saved. The old one stays in use.
    """
    # Read once: another thread (e.g. a test) could change the environment between two reads.
    env_token = _env_token()
    if env_token:
        logger.warning(
            "The access token wasn't regenerated: the WEB_AUTH_TOKEN environment variable sets it. To regenerate it, "
            "remove WEB_AUTH_TOKEN from your docker-compose / docker run command, restart the container and try again."
        )
        return env_token

    new_token = generate_token()
    _save_token(new_token)
    logger.info("Regenerated the access token")
    return new_token


def tokens_match(supplied: Any, expected: Any) -> bool:
    """Constant-time comparison that is False, not an exception, for non-str input.

    Compares bytes: ``compare_digest`` raises TypeError for non-ASCII ``str``, which would turn a bad token into a 500.
    So would encoding half of a surrogate pair, which JSON can carry.
    """
    if not isinstance(supplied, str) or not isinstance(expected, str):
        return False
    return secrets.compare_digest(supplied.encode(errors="surrogatepass"), expected.encode(errors="surrogatepass"))


def validate_token(token: Any) -> bool:
    """True when ``token`` is the access token, ignoring spaces around it as every token header does."""
    return isinstance(token, str) and tokens_match(token.strip(), get_auth_token())


def is_token_env_controlled() -> bool:
    """Check if the token is controlled by WEB_AUTH_TOKEN environment variable."""
    return _env_token() is not None


def _saved_token() -> str | None:
    """The token in auth.json, or None when the file is missing, can't be read or holds none.

    Only reports: unlike :func:`get_auth_token` it ignores WEB_AUTH_TOKEN and never makes a token.
    """
    try:
        config = load_auth_config()
    except (OSError, ValueError):
        return None
    return config["token"].strip() if config else None


def token_typed_twice(token: Any, confirm_token: Any) -> Any | None:
    """The new token when both fields hold the same one, else None.

    Without the spaces around it, which the saved token loses. Anything but text is left as it is, for
    :func:`set_auth_token` to refuse.
    """
    if isinstance(token, str) and isinstance(confirm_token, str):
        token, confirm_token = token.strip(), confirm_token.strip()
    return token if token == confirm_token else None


def set_auth_token(new_token: Any) -> dict:
    """Save an access token the user chose, without the spaces around it.

    Args:
        new_token: The new token, at least MIN_TOKEN_LENGTH characters.

    Returns:
        ``{"success": True}``, or ``{"success": False, "error": "..."}`` when nothing was changed.
    """
    if is_token_env_controlled():
        return {
            "success": False,
            "error": "Token is controlled by WEB_AUTH_TOKEN environment variable and cannot be changed.",
        }

    if not isinstance(new_token, str):
        return {"success": False, "error": "Token must be text."}
    new_token = new_token.strip()
    if len(new_token) < MIN_TOKEN_LENGTH:
        return {"success": False, "error": f"Token must be at least {MIN_TOKEN_LENGTH} characters long."}

    if new_token == get_auth_token():
        return {
            "success": False,
            "error": "New token must be different from the current one.",
        }

    try:
        _save_token(new_token)
    except TokenNotSavedError as e:
        return {"success": False, "error": str(e)}
    logger.info("The access token was changed by the user")

    return {"success": True}


def needs_first_token() -> bool:
    """True on a new install until somebody chooses its access token, which the first page then asks for.

    Whoever opens the app first chooses, so every doubt answers False: setup finished or its state unreadable, a token
    file that can't be read or doesn't say who chose its token, and a token or a sign-in that comes from the
    container's settings.
    """
    from .settings_manager import get_settings_manager

    if get_auth_method() != AUTH_METHOD_INTERNAL or is_token_env_controlled():
        return False
    if get_settings_manager().is_setup_complete() or get_auth_token() is None:
        return False
    return _token_is_generated()


def choose_first_token(new_token: Any) -> dict:
    """Save the access token the first visitor chose, unless somebody else was quicker.

    Returns:
        As :func:`set_auth_token`.
    """
    from .settings_manager import get_settings_manager

    # The settings lock first, as saving settings does: it compares a new webhook secret with the access token.
    with get_settings_manager().locked(), _token_lock:
        if not needs_first_token():
            return {"success": False, "error": "An access token was already chosen. Sign in with it."}
        return set_auth_token(new_token)


def get_auth_method() -> str:
    """Get the configured authentication method.

    Returns:
        'internal' (default), 'external' (no sign-in at all: a proxy or VPN guards every route), or 'proxy'
        (the proxy's user header signs a request in when it also carries AUTH_PROXY_SECRET).
    """
    method = _auth_method_setting().lower()
    return method if method in _AUTH_METHODS else AUTH_METHOD_INTERNAL


def _auth_method_setting() -> str:
    return os.environ.get("AUTH_METHOD", "").strip()


def is_auth_external() -> bool:
    """Check if authentication is handled externally (reverse proxy, VPN, etc.)."""
    return get_auth_method() == AUTH_METHOD_EXTERNAL


def _proxy_secret() -> str:
    return os.environ.get("AUTH_PROXY_SECRET", "").strip()


def _proxy_header_name(env_var: str, default: str) -> str:
    return os.environ.get(env_var, "").strip() or default


def proxy_logout_url() -> str:
    """The proxy's sign-out page from AUTH_PROXY_LOGOUT_URL, or "" when unset."""
    return os.environ.get("AUTH_PROXY_LOGOUT_URL", "").strip()


def signed_in_by_proxy() -> bool:
    """True when the proxy or VPN signs this request in, so clearing this app's session cannot sign it out."""
    return is_auth_external() or proxy_user() is not None


def validate_proxy_auth_config() -> None:
    """Refuse to start when proxy or external sign-in is set up wrong, rather than run without it.

    Raises:
        ProxyAuthConfigError: AUTH_METHOD=proxy and AUTH_PROXY_SECRET is unset or shorter than 32 characters, or
            AUTH_METHOD is proxy or external and AUTH_PROXY_LOGOUT_URL is set but is not an address.
    """
    method = get_auth_method()
    if method == AUTH_METHOD_INTERNAL:
        return
    logout_url = proxy_logout_url()
    # Without a scheme, "auth.example.com/logout" would redirect to a path on this app and 404.
    if logout_url and not logout_url.startswith(("https://", "http://", "/")):
        raise ProxyAuthConfigError(
            "AUTH_PROXY_LOGOUT_URL must start with https://, http:// or /, for example https://auth.example.com/logout"
        )
    if method != AUTH_METHOD_PROXY:
        return
    secret = _proxy_secret()
    if not secret:
        raise ProxyAuthConfigError(
            "AUTH_METHOD=proxy needs AUTH_PROXY_SECRET: a long random string your reverse proxy adds to every "
            "request it forwards. Set it on this container and on the proxy, or set AUTH_METHOD back to internal."
        )
    if len(secret) < MIN_PROXY_SECRET_LENGTH:
        raise ProxyAuthConfigError(
            f"AUTH_PROXY_SECRET is {len(secret)} characters; AUTH_METHOD=proxy needs at least "
            f"{MIN_PROXY_SECRET_LENGTH}. Generate one with: openssl rand -hex 32"
        )


def proxy_user() -> str | None:
    """Return the user the reverse proxy signed in for this request, or None.

    The user header is read only when the request also carries the proxy's secret: anyone can send ``Remote-User``
    straight to the app's port, but only the proxy knows the secret.
    """
    if get_auth_method() != AUTH_METHOD_PROXY:
        return None
    secret = _proxy_secret()
    if not secret:
        return None
    supplied = request.headers.get(_proxy_header_name("AUTH_PROXY_SECRET_HEADER", DEFAULT_PROXY_SECRET_HEADER), "")
    if not tokens_match(supplied.strip(), secret):
        return None
    user = request.headers.get(_proxy_header_name("AUTH_PROXY_USER_HEADER", DEFAULT_PROXY_USER_HEADER), "")
    return user.strip() or None


def _token_is_generated() -> bool:
    """True while the token in use is one the app made by itself: nobody has chosen one yet."""
    if is_token_env_controlled():
        return False
    known = _known_for_auth_file()
    if known and not known.saved:
        return known.generated
    try:
        # Only the app writes this. A file without it was written by hand or by an older version: it may hold a token
        # somebody uses.
        return bool(load_auth_config().get("generated"))
    except (OSError, ValueError):
        return False


# Sec-Fetch-Site values of a request one of this app's own pages made ("none": the user typed or bookmarked it).
_OWN_FETCH_SITES = frozenset({"same-origin", "none"})


def is_cross_site_request() -> bool:
    """True when the browser says another origin made this request (``Sec-Fetch-Site``, which pages can't set).

    No header says nothing: scripts and older browsers don't send it, and no browser sends it to a plain http address
    other than localhost, which is how most installs are opened. The CSRF token is what guards those.
    """
    fetch_site = request.headers.get("Sec-Fetch-Site")
    return fetch_site is not None and fetch_site not in _OWN_FETCH_SITES


def is_authenticated() -> bool:
    """Check if the current session is authenticated."""
    if is_auth_external():
        return True
    if proxy_user():
        return True
    return _session_is_signed_in()


def _token_fingerprint(token: str) -> str:
    """A keyed digest of ``token``. Whoever holds the session cookie can read it, so it can't hold the token."""
    key = current_app.secret_key
    if key is None:
        raise RuntimeError("The app has no secret key to sign sessions with")
    key_bytes = key.encode() if isinstance(key, str) else key
    return hmac.new(key_bytes, token.encode(errors="surrogatepass"), hashlib.sha256).hexdigest()


def _browser_sessions() -> BrowserSessions:
    return cast(BrowserSessions, current_app.session_interface)


def _session_is_signed_in() -> bool:
    """True when this browser's session signed in with the access token that is in use now and hasn't been signed out.

    A session without an id couldn't be signed out, so it doesn't count. A web request never brings a signed-out one
    (:class:`BrowserSessions` opens an empty one in its place), but a live-updates connection keeps the session it
    opened with.
    """
    stamp = session.get(_SESSION_KEY)
    session_id = session.get(SESSION_ID_KEY)
    if not stamp or not session_id or session_id in _browser_sessions().ended:
        return False
    token = get_auth_token()
    return token is not None and tokens_match(stamp, _token_fingerprint(token))


def start_signed_in_session() -> None:
    """Mark this browser's session signed in, starting it afresh.

    Nothing from before the sign-in carries over, the CSRF secret above all: another app on this host (a different
    port is the same site for cookies) can plant a ``session`` cookie whose token it read from /login. Kept, that token
    would stay valid for the whole signed-in session. A session this browser was already signed in with ends: signing
    out later could only reach the new one.
    """
    end_session()
    session[_SESSION_KEY] = _token_fingerprint(get_auth_token() or "")
    session[SESSION_ID_KEY] = secrets.token_hex(16)
    session.permanent = True


def end_session() -> None:
    """Sign this browser out: its session ends for good, whoever still holds the cookie, and its live updates stop."""
    session_id = session.get(SESSION_ID_KEY)
    session.clear()
    if not session_id:
        return
    _browser_sessions().ended.add(session_id)
    if _sign_out_listener:
        _sign_out_listener(session_id)


@contextmanager
def keeping_session_signed_in() -> Iterator[None]:
    """Keep this browser signed in through a change of the access token that it makes itself.

    A browser that wasn't signed in before the change stays signed out. The rest of the session is left as it is, so
    the page's CSRF token still works for its next request.
    """
    signed_in = _session_is_signed_in()
    yield
    if signed_in:
        session[_SESSION_KEY] = _token_fingerprint(get_auth_token() or "")


def login_required(f):
    """Decorator to require authentication for a route."""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not is_authenticated():
            if request.is_json or request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required"}), 401
            return redirect(url_for("main.login"))
        return f(*args, **kwargs)

    return decorated_function


# This request's answer: the CSRF check and the route both ask, and one wrong token must count once.
_TOKEN_HEADER_ANSWER = "media_preview_generator.token_header_ok"


def check_token_headers() -> bool:
    """Validate Authorization Bearer or X-Auth-Token headers against the app token.

    Returns:
        True if a valid token was found in the request headers.

    Raises:
        TooManyRequests: A token was sent by an address that has sent too many wrong ones.
    """
    if _TOKEN_HEADER_ANSWER not in request.environ:
        auth_header = request.headers.get("Authorization", "")
        bearer = auth_header[7:] if auth_header.startswith("Bearer ") else ""
        offered = [token for token in (bearer.strip(), request.headers.get("X-Auth-Token", "").strip()) if token]
        request.environ[_TOKEN_HEADER_ANSWER] = bool(offered) and check_credentials(
            lambda: any(validate_token(token) for token in offered)
        )
    return request.environ[_TOKEN_HEADER_ANSWER]


def api_token_required(f):
    """Decorator to require sign-in for API routes.

    Accepts a signed-in session, or the access token in an Authorization Bearer or X-Auth-Token header.
    """

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if is_authenticated():
            return f(*args, **kwargs)

        if check_token_headers():
            return f(*args, **kwargs)

        return jsonify({"error": "Authentication required"}), 401

    return decorated_function


def log_token_on_startup() -> None:
    """Log how to sign in, and any sign-in setting that isn't doing what it looks like.

    Tokens are never logged in full. With AUTH_METHOD=external there is none to log.
    """
    auth_method = _auth_method_setting()
    if auth_method and auth_method.lower() not in _AUTH_METHODS:
        logger.warning(
            "AUTH_METHOD is set to {!r}, which isn't a sign-in method, so the app uses its own sign-in page. "
            "Set it to internal, proxy or external.",
            auth_method,
        )

    if is_auth_external():
        logger.warning("=" * 60)
        logger.warning("AUTH_METHOD=external: built-in authentication DISABLED")
        logger.warning("Ensure a reverse proxy, VPN, or other external")
        logger.warning("mechanism is protecting access to this application.")
        logger.warning("=" * 60)
        return

    if get_auth_method() == AUTH_METHOD_PROXY:
        logger.info("=" * 60)
        logger.info("AUTH_METHOD=proxy: your reverse proxy signs users in")
        logger.info(
            "A request is signed in when it carries the {} header with AUTH_PROXY_SECRET and a {} header.",
            _proxy_header_name("AUTH_PROXY_SECRET_HEADER", DEFAULT_PROXY_SECRET_HEADER),
            _proxy_header_name("AUTH_PROXY_USER_HEADER", DEFAULT_PROXY_USER_HEADER),
        )
        logger.info("Anything else, such as a direct visit to this port, needs the access token below.")

    token = get_auth_token()
    if token is None:
        return  # get_auth_token has logged why, and what to do
    known = _known_for_auth_file()
    logger.info("=" * 60)
    if needs_first_token() and (known is None or known.saved):
        _log_where_to_read_token()
        logger.info("=" * 60)
        return
    logger.info("ACCESS TOKEN")
    logger.info("=" * 60)
    logger.info("Token: {}", mask_token(token))
    if is_token_env_controlled():
        logger.info("Source: WEB_AUTH_TOKEN environment variable (this overrides the saved token).")
        if len(token) < MIN_TOKEN_LENGTH:
            logger.warning(
                "WEB_AUTH_TOKEN is shorter than {} characters, which is easy to guess. Use a longer one, for example "
                "from: openssl rand -hex 16",
                MIN_TOKEN_LENGTH,
            )
        saved = _saved_token()
        if saved and saved != token:
            logger.warning(
                "A different token is also saved in {}: it is being IGNORED while "
                "WEB_AUTH_TOKEN is set. Unset WEB_AUTH_TOKEN to use the saved token instead.",
                AUTH_FILE,
            )
    elif known is not None and not known.saved:
        logger.info("Source: made by the app and not saved. The error above says what to do.")
    else:
        logger.info("Source: {}", AUTH_FILE)
        _log_where_to_read_token()
        logger.info("Set the WEB_AUTH_TOKEN environment variable to pin your own token.")
    logger.info("=" * 60)
