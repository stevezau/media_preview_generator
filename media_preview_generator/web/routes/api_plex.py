"""Plex OAuth, server discovery, and connection test API routes."""

from urllib.parse import quote

from flask import jsonify, request
from loguru import logger

from ... import __version__
from ...servers.base import ServerConfig, ServerType
from ...servers.plex import PlexServer
from ...utils import redact_secrets
from ..auth import setup_or_auth_required
from . import api
from ._helpers import _param_to_bool, read_json_object, resolve_plex_credentials

# The name plex.tv shows for this app, on the sign-in page and in the account's device list.
_PRODUCT = "Media Preview Generator"

PLEX_HEADERS = {
    "X-Plex-Product": _PRODUCT,
    "X-Plex-Version": __version__,
    "X-Plex-Platform": "Web",
    "Accept": "application/json",
}


@api.route("/plex/auth/pin", methods=["POST"])
@setup_or_auth_required
def create_plex_pin():
    """Create a new PIN for Plex OAuth authentication."""
    import requests

    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    client_id = settings.get_client_identifier()

    headers = {
        **PLEX_HEADERS,
        "X-Plex-Client-Identifier": client_id,
    }

    try:
        response = requests.post(
            "https://plex.tv/api/v2/pins",
            headers=headers,
            data={"strong": "true"},
            timeout=10,
        )
        response.raise_for_status()
        pin_data = response.json()

        auth_url = f"https://app.plex.tv/auth#?clientID={client_id}&code={pin_data['code']}&context%5Bdevice%5D%5Bproduct%5D={quote(_PRODUCT)}"

        return jsonify(
            {
                "id": pin_data["id"],
                "code": pin_data["code"],
                "auth_url": auth_url,
            }
        )
    except requests.RequestException as e:
        logger.error(
            "Plex sign-in: could not create a Plex PIN ({}: {}). "
            "The Setup Wizard's 'Sign in with Plex' button won't work until this is resolved. "
            "Check this app can reach https://plex.tv (no firewall blocking outbound HTTPS), "
            "and try again.",
            type(e).__name__,
            e,
        )
        return jsonify({"error": "Couldn't start Plex sign-in"}), 500


@api.route("/plex/auth/pin/<int:pin_id>", methods=["POST"])
@setup_or_auth_required
def check_plex_pin(pin_id: int):
    """Check if a PIN has been authenticated.

    A POST because it can store a token, so the CSRF check covers it. The token is saved only while the Setup Wizard
    is unfinished; after that it goes back to the page, which puts it on the server being added.
    """
    import requests

    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    client_id = settings.get_client_identifier()

    headers = {
        **PLEX_HEADERS,
        "X-Plex-Client-Identifier": client_id,
    }

    try:
        response = requests.get(
            f"https://plex.tv/api/v2/pins/{pin_id}",
            headers=headers,
            timeout=10,
        )
        response.raise_for_status()
        pin_data = response.json()

        auth_token = pin_data.get("authToken")

        if auth_token and not settings.is_setup_complete():
            # Kept so reloading the wizard before the server is saved doesn't lose the sign-in.
            settings.plex_token = auth_token
            logger.info("Plex authentication successful, token saved")

        # The token goes back to the page so "Add Plex server" can put it in the new server's auth.token;
        # without it that server can't sign in.
        return jsonify(
            {
                "authenticated": bool(auth_token),
                "auth_token": auth_token if auth_token else None,
            }
        )
    except requests.RequestException as e:
        logger.error(
            "Plex sign-in: could not check the PIN status with plex.tv ({}: {}). "
            "If you're mid-way through the Setup Wizard, refresh and try again. "
            "If this keeps happening, verify this app can reach https://plex.tv from inside the container.",
            type(e).__name__,
            e,
        )
        return jsonify({"error": "Couldn't check Plex sign-in"}), 500


@api.route("/plex/servers")
@setup_or_auth_required
def get_plex_servers():
    """Get user's Plex servers."""
    import requests

    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    client_id = settings.get_client_identifier()

    token = request.headers.get("X-Plex-Token") or settings.plex_token
    if not token:
        return jsonify({"error": "No Plex token. Sign in to Plex first.", "servers": []}), 400

    headers = {
        **PLEX_HEADERS,
        "X-Plex-Client-Identifier": client_id,
        "X-Plex-Token": token,
    }

    try:
        response = requests.get(
            "https://plex.tv/api/v2/resources",
            headers=headers,
            params={"includeHttps": "1", "includeRelay": "1"},
            timeout=15,
        )
        response.raise_for_status()
        resources = response.json()

        servers = []
        for resource in resources:
            if resource.get("provides") != "server":
                continue
            connections = resource.get("connections", []) or []
            local_conn = next((c for c in connections if c.get("local")), None)
            any_conn = connections[0] if connections else None
            best_conn = local_conn or any_conn
            if not best_conn:
                continue

            # Full list of usable connections so the Settings page can
            # render a picker when a server publishes more than one
            # connection (local IP + public URI + relay, etc.).
            connection_list = []
            for c in connections:
                uri = c.get("uri") or ""
                host = c.get("address") or ""
                port = c.get("port", 32400)
                protocol = c.get("protocol") or ("https" if str(uri).startswith("https") else "http")
                if not uri and host:
                    uri = f"{protocol}://{host}:{port}"
                connection_list.append(
                    {
                        "uri": uri,
                        "address": host,
                        "port": port,
                        "protocol": protocol,
                        "ssl": protocol == "https",
                        "local": bool(c.get("local")),
                        "relay": bool(c.get("relay")),
                    }
                )

            servers.append(
                {
                    "name": resource.get("name"),
                    "machine_id": resource.get("clientIdentifier"),
                    "host": best_conn.get("address"),
                    "port": best_conn.get("port", 32400),
                    "ssl": best_conn.get("protocol") == "https",
                    "uri": best_conn.get("uri"),
                    "owned": bool(resource.get("owned", False)),
                    "local": bool(best_conn.get("local")),
                    "connections": connection_list,
                }
            )

        return jsonify({"servers": servers})
    except requests.RequestException as e:
        logger.error(
            "Plex server list: plex.tv request failed ({}: {}). "
            "The Setup Wizard's server picker will be empty until this is resolved. "
            "Check this app can reach https://plex.tv (outbound HTTPS) and that your Plex token is valid.",
            type(e).__name__,
            e,
        )
        return jsonify({"error": "Couldn't load Plex servers", "servers": []}), 500


@api.route("/plex/libraries", methods=["GET", "POST"])
@setup_or_auth_required
def get_plex_libraries():
    """Get libraries from a Plex server.

    Credentials come from the JSON body (POST, keeps the token out of URLs and access logs) or the query string (GET).
    """
    from ..settings_manager import get_settings_manager
    from .api_libraries import plex_libraries_or_error

    settings = get_settings_manager()

    params = read_json_object(may_be_empty=True) if request.method == "POST" else request.args
    plex_url, plex_token = resolve_plex_credentials(params.get("url"), params.get("token"), settings)
    verify_ssl = _param_to_bool(params.get("verify_ssl"), settings.plex_verify_ssl)

    if not plex_url or not plex_token:
        return jsonify({"error": "Enter the Plex URL and token.", "libraries": []}), 400

    libraries, err, status = plex_libraries_or_error(plex_url, plex_token, verify_ssl=verify_ssl)
    if err:
        return jsonify({"error": err, "libraries": []}), status
    return jsonify({"libraries": libraries})


@api.route("/plex/test", methods=["POST"])
@setup_or_auth_required
def test_plex_connection():
    """Test connection to a Plex server."""
    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    data = read_json_object()

    plex_url, plex_token = resolve_plex_credentials(data.get("url"), data.get("token"), settings)
    verify_ssl = _param_to_bool(data.get("verify_ssl"), settings.plex_verify_ssl)

    if not plex_url or not plex_token:
        return jsonify({"success": False, "error": "Enter the Plex URL and token."}), 400

    result = PlexServer(
        ServerConfig(
            id="plex-connection-test",
            type=ServerType.PLEX,
            name="Plex",
            enabled=True,
            url=plex_url,
            auth={"token": plex_token},
            verify_ssl=verify_ssl,
            timeout=10,
        )
    ).test_connection()

    if not result.ok:
        logger.error("Plex connection test failed for {}: {}", redact_secrets(plex_url), result.message)
        return jsonify({"success": False, "server_name": None, "error": result.message})
    return jsonify({"success": True, "server_name": result.server_name or "Unknown Server", "error": None})
