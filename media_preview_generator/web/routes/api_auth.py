"""Sign-in and access token API routes."""

from flask import Response, jsonify, session

from ..auth import (
    TokenNotSavedError,
    api_token_required,
    get_auth_method,
    is_authenticated,
    mask_token,
    regenerate_token,
    start_signed_in_session,
    validate_token,
)
from . import api
from ._helpers import api_error, limit_failed_sign_ins, note_failed_sign_in, read_json_object


@api.route("/auth/status")
def auth_status():
    """Check authentication status and auth method."""
    return jsonify(
        {
            "authenticated": is_authenticated(),
            "auth_method": get_auth_method(),
        }
    )


@api.route("/auth/login", methods=["POST"])
@limit_failed_sign_ins("10 per minute")
def api_login():
    """Sign in with the access token."""
    data = read_json_object()
    token = data.get("token", "")

    if isinstance(token, str) and validate_token(token):
        start_signed_in_session()
        return jsonify({"success": True})

    note_failed_sign_in()
    return jsonify({"success": False, "error": "Invalid access token"}), 401


@api.route("/auth/logout", methods=["POST"])
def api_logout():
    """API logout endpoint."""
    session.clear()
    return jsonify({"success": True})


def _token_env_controlled_response() -> tuple[Response, int] | None:
    """The 409 for changing a token that ``WEB_AUTH_TOKEN`` sets (the variable always wins); None otherwise."""
    from ..auth import is_token_env_controlled

    if not is_token_env_controlled():
        return None
    return jsonify(
        {
            "success": False,
            "error": (
                "The access token is currently set by the WEB_AUTH_TOKEN environment variable. "
                "Remove that variable from your docker-compose / docker run command and restart "
                "the container before setting a custom access token from the UI."
            ),
        }
    ), 409


@api.route("/token/regenerate", methods=["POST"])
@api_token_required
def api_regenerate_token():
    """Replace the access token and answer with the new one, the only time it is shown.

    The session is cleared, so every open tab has to sign in with it. 409 when ``WEB_AUTH_TOKEN`` sets the token, 500
    when the new one can't be saved (the old one stays, and so does the session).
    """
    refused = _token_env_controlled_response()
    if refused is not None:
        return refused
    try:
        new_token = regenerate_token()
    except TokenNotSavedError as e:
        return api_error(str(e), 500, success=False)
    session.clear()
    response = jsonify({"success": True, "token": new_token})
    response.headers["Cache-Control"] = "no-store"
    return response


@api.route("/token/set", methods=["POST"])
@api_token_required
def api_set_token():
    """Set a custom authentication token (post-setup).

    Requires the existing valid token in ``X-Auth-Token`` (enforced by
    ``@api_token_required``) so a passive observer can't take over the app
    by hitting this endpoint. Body shape mirrors the setup endpoint:
    ``{token, confirm_token}``. Validates length >=8 and rejects when
    ``WEB_AUTH_TOKEN`` env var is set (env always wins; tell the user to
    remove it first).

    On success the session is cleared so all open browser tabs land on the
    login page and have to re-enter the new token — same behaviour as
    /api/token/regenerate.
    """
    from ..auth import set_auth_token

    refused = _token_env_controlled_response()
    if refused is not None:
        return refused

    data = read_json_object()
    new_token = data.get("token") or ""
    confirm_token = data.get("confirm_token") or ""

    if not new_token:
        return jsonify({"success": False, "error": "Access token is required."}), 400
    # Compared without the spaces around them, which the saved token loses. Anything but text is left as it is,
    # for set_auth_token to refuse.
    if isinstance(new_token, str) and isinstance(confirm_token, str):
        new_token, confirm_token = new_token.strip(), confirm_token.strip()
    if new_token != confirm_token:
        return jsonify({"success": False, "error": "Access tokens do not match."}), 400

    result = set_auth_token(new_token)
    if not result.get("success"):
        return jsonify(result), 400

    session.clear()
    return jsonify({"success": True, "token": mask_token(new_token)})
