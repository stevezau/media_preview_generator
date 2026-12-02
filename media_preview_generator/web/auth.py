"""Token-based authentication for the web interface.

Generates and validates authentication tokens, with support for
environment variable override and persistent storage.
"""

import json
import os
import secrets
from functools import wraps

from flask import jsonify, redirect, request, session, url_for
from loguru import logger

# Default config directory
CONFIG_DIR = os.environ.get("CONFIG_DIR", "/config")
AUTH_FILE = os.path.join(CONFIG_DIR, "auth.json")

# Auth method constants (mirrors *arr ecosystem AuthenticationMethod convention)
AUTH_METHOD_INTERNAL = "internal"
AUTH_METHOD_EXTERNAL = "external"
AUTH_METHOD_PROXY = "proxy"

DEFAULT_PROXY_SECRET_HEADER = "X-MPG-Proxy-Secret"
DEFAULT_PROXY_USER_HEADER = "Remote-User"
MIN_PROXY_SECRET_LENGTH = 32


class ProxyAuthConfigError(RuntimeError):
    """AUTH_METHOD=proxy is set without a usable AUTH_PROXY_SECRET, or AUTH_PROXY_LOGOUT_URL is not an address."""


def get_config_dir() -> str:
    """Get the configuration directory path."""
    return CONFIG_DIR


def generate_token() -> str:
    """Generate a cryptographically secure random token."""
    return secrets.token_urlsafe(32)


def load_auth_config() -> dict:
    """Load authentication configuration from file."""
    if os.path.exists(AUTH_FILE):
        try:
            with open(AUTH_FILE) as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(
                "Could not read the saved authentication config at {} ({}: {}). "
                "A new auth token will be generated on first use: your previous token (and anything that "
                "still has it stored, like Plex/Sonarr/Radarr webhook configs) will stop working until "
                "you re-paste the new one. Set WEB_AUTH_TOKEN as an env var to make the token fixed.",
                AUTH_FILE,
                type(e).__name__,
                e,
            )
    return {}


def save_auth_config(config: dict) -> None:
    """Save authentication configuration to file."""
    from ..utils import atomic_json_save

    os.makedirs(os.path.dirname(AUTH_FILE), exist_ok=True)
    try:
        atomic_json_save(AUTH_FILE, config, permissions=0o600)
    except OSError as e:
        logger.error(
            "Could not save the authentication config to {} ({}: {}). "
            "Token changes will not survive a restart: check the config directory is writable "
            "(Docker: confirm volume mount permissions and PUID/PGID). "
            "The web UI will keep working with the current in-memory token until then.",
            AUTH_FILE,
            type(e).__name__,
            e,
        )


_logged_env_token = False


def _env_token() -> str | None:
    """Return the WEB_AUTH_TOKEN env value, stripped, or None.

    Whitespace is trimmed because incoming tokens are stripped in
    :func:`_check_token_headers`; a trailing space/newline in the env var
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


def get_auth_token() -> str:
    """Get the authentication token.

    Priority:
    1. WEB_AUTH_TOKEN environment variable
    2. Token from /config/auth.json
    3. Generate new token and save it
    """
    global _logged_env_token  # noqa: PLW0603
    # Check environment variable first
    env_token = _env_token()
    if env_token:
        if not _logged_env_token:
            logger.info("Using authentication token from WEB_AUTH_TOKEN environment variable")
            _logged_env_token = True
        return env_token

    # Check saved config
    config = load_auth_config()
    if "token" in config:
        return config["token"]

    # Generate new token on first run
    new_token = generate_token()
    config["token"] = new_token
    save_auth_config(config)
    masked = "****" + new_token[-4:] if len(new_token) > 4 else "****"
    logger.info("=" * 60)
    logger.info("FIRST-RUN: Generated new authentication token")
    logger.info("Token: {}", masked)
    logger.info("Saved to: {}", AUTH_FILE)
    logger.info("Read the full token with: cat {} | jq -r .token", AUTH_FILE)
    logger.info("(Or set WEB_AUTH_TOKEN env var to use your own password.)")
    logger.info("=" * 60)
    return new_token


def regenerate_token() -> str:
    """Regenerate the authentication token."""
    # Don't regenerate if using environment variable.
    # Read the env var once into a local — between the two reads of
    # os.environ.get(...) another thread (e.g. a test) could mutate the
    # environment, leaving the second .get() returning None and the
    # `-> str` contract violated.
    env_token = _env_token()
    if env_token:
        logger.warning(
            "Token regeneration was requested but ignored: the token is being set by the "
            "WEB_AUTH_TOKEN environment variable, which always wins. "
            "To regenerate, unset WEB_AUTH_TOKEN (remove it from your docker-compose / docker run "
            "command) and restart the container, then try again."
        )
        return env_token

    new_token = generate_token()
    config = load_auth_config()
    config["token"] = new_token
    save_auth_config(config)
    logger.info("Regenerated authentication token (hidden)")
    return new_token


def tokens_match(supplied: str, expected: str) -> bool:
    """Constant-time comparison that is False, not an exception, for non-str input.

    Compares bytes: ``compare_digest`` raises TypeError for non-ASCII ``str``, which would turn a bad token into a 500.
    """
    if not isinstance(supplied, str) or not isinstance(expected, str):
        return False
    return secrets.compare_digest(supplied.encode(), expected.encode())


def validate_token(token: str) -> bool:
    """Validate the provided token against the stored token."""
    return tokens_match(token, get_auth_token())


def is_token_env_controlled() -> bool:
    """Check if the token is controlled by WEB_AUTH_TOKEN environment variable."""
    return _env_token() is not None


def _saved_token() -> str | None:
    """Return the token persisted in auth.json, or None.

    Unlike :func:`get_auth_token`, this never falls back to the env var and
    never generates/saves a new token — it only reports what is on disk. Used
    by the startup banner to tell the operator when a saved token is being
    shadowed by ``WEB_AUTH_TOKEN``.
    """
    return load_auth_config().get("token")


def set_auth_token(new_token: str) -> dict:
    """Set a custom authentication token.

    Args:
        new_token: The new token to set (minimum 8 characters)

    Returns:
        dict with 'success' bool and optional 'error' message

    """
    # Check if controlled by environment variable
    if is_token_env_controlled():
        return {
            "success": False,
            "error": "Token is controlled by WEB_AUTH_TOKEN environment variable and cannot be changed.",
        }

    # Validate minimum length
    if len(new_token) < 8:
        return {"success": False, "error": "Token must be at least 8 characters long."}

    # Reject re-using the current token. Setup wizard step 5 forces the
    # user to pick a new token (away from the auto-generated one printed
    # in Docker logs); this is the server-side guarantee of that.
    if new_token == get_auth_token():
        return {
            "success": False,
            "error": "New token must be different from the current one.",
        }

    # Save the new token
    config = load_auth_config()
    config["token"] = new_token
    save_auth_config(config)
    logger.info("Authentication token updated by user")

    return {"success": True}


def get_auth_method() -> str:
    """Get the configured authentication method.

    Returns:
        'internal' (default), 'external' (no sign-in at all: a proxy or VPN guards every route), or 'proxy'
        (the proxy's user header signs a request in when it also carries AUTH_PROXY_SECRET).
    """
    method = os.environ.get("AUTH_METHOD", AUTH_METHOD_INTERNAL).lower().strip()
    if method in (AUTH_METHOD_EXTERNAL, AUTH_METHOD_PROXY):
        return method
    return AUTH_METHOD_INTERNAL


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


def get_token_info() -> dict:
    """Get information about the current token for display in setup wizard.

    Returns:
        dict with token info (masked for security), control status, and auth method

    """
    env_controlled = is_token_env_controlled()
    auth_method = get_auth_method()
    token = get_auth_token()

    masked_token = "****" + token[-4:] if len(token) > 4 else "****"
    return {
        "env_controlled": env_controlled,
        "token": masked_token,
        "token_length": len(token),
        "source": "environment" if env_controlled else "config",
        "auth_method": auth_method,
    }


# Sec-Fetch-Site values of a request one of this app's own pages made ("none": the user typed or bookmarked it).
_OWN_FETCH_SITES = frozenset({"same-origin", "none"})


def is_cross_site_request() -> bool:
    """True when the browser says another origin made this request (``Sec-Fetch-Site``, which pages can't set).

    Older browsers and scripts send no such header, so its absence is not cross-site.
    """
    fetch_site = request.headers.get("Sec-Fetch-Site")
    return fetch_site is not None and fetch_site not in _OWN_FETCH_SITES


def is_authenticated() -> bool:
    """Check if the current session is authenticated."""
    if is_auth_external():
        return True
    if proxy_user():
        return True
    return session.get("authenticated", False)


def start_signed_in_session() -> None:
    """Mark this browser's session signed in, starting it afresh.

    Nothing from before the sign-in carries over, the CSRF secret above all: another app on this host (a different
    port is the same site for cookies) can plant a ``session`` cookie whose token it read from /login. Kept, that token
    would stay valid for the whole signed-in session.
    """
    session.clear()
    session["authenticated"] = True
    session.permanent = True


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


def _check_token_headers() -> bool:
    """Validate Authorization Bearer or X-Auth-Token headers against the app token.

    Returns:
        True if a valid token was found in the request headers.

    """
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if token and validate_token(token):
            return True

    x_token = request.headers.get("X-Auth-Token", "").strip()
    if x_token and validate_token(x_token):
        return True

    return False


def api_token_required(f):
    """Decorator to require API token for API routes.

    Accepts session cookies, Authorization Bearer, or X-Auth-Token headers.
    """

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if is_authenticated():
            return f(*args, **kwargs)

        if _check_token_headers():
            return f(*args, **kwargs)

        return jsonify({"error": "Authentication required"}), 401

    return decorated_function


def setup_or_auth_required(f):
    """Decorator that allows unauthenticated access during setup, requires auth after.

    If the setup wizard has not been completed, the request is allowed without
    authentication (the wizard needs open access to configure the app).
    Once setup is complete, falls through to the same logic as
    ``api_token_required`` -- checking session, Bearer token, and X-Auth-Token.
    """

    @wraps(f)
    def decorated_function(*args, **kwargs):
        from .settings_manager import get_settings_manager

        settings = get_settings_manager()
        if not settings.is_setup_complete():
            return f(*args, **kwargs)

        if is_authenticated():
            return f(*args, **kwargs)

        if _check_token_headers():
            return f(*args, **kwargs)

        return jsonify({"error": "Authentication required"}), 401

    return decorated_function


def log_token_on_startup() -> None:
    """Log authentication token information on startup.

    Tokens are never logged in full for security reasons.
    When AUTH_METHOD=external, logs a warning instead of token info.
    """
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
        logger.info("Anything else, such as a direct visit to this port, needs the token below.")

    token = get_auth_token()
    masked = "****" + token[-4:] if len(token) > 4 else "****"
    logger.info("=" * 60)
    logger.info("WEB AUTHENTICATION TOKEN")
    logger.info("=" * 60)
    logger.info("Token: {}", masked)
    if is_token_env_controlled():
        logger.info("Source: WEB_AUTH_TOKEN environment variable (this overrides the saved token).")
        saved = _saved_token()
        if saved and saved != token:
            logger.warning(
                "A different token is also saved in {}: it is being IGNORED while "
                "WEB_AUTH_TOKEN is set. Unset WEB_AUTH_TOKEN to use the saved token instead.",
                AUTH_FILE,
            )
    else:
        logger.info("Source: {} (auto-generated or set via the setup wizard).", AUTH_FILE)
        logger.info("Read the full token with: cat {} | jq -r .token", AUTH_FILE)
        logger.info("Set the WEB_AUTH_TOKEN environment variable to pin your own token.")
    logger.info("=" * 60)
