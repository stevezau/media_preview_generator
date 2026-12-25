"""Sign a test client in through the login page, for tests that open the app's HTML pages."""

from __future__ import annotations

from flask.testing import FlaskClient

from media_preview_generator.web.auth import get_auth_token


def sign_in(client: FlaskClient) -> FlaskClient:
    """Give ``client`` a session cookie and return it. The app needs CSRF off, as ``SHARED_FLASK_APP = "signed_in"``
    has."""
    assert client.post("/login", data={"token": get_auth_token()}).status_code == 302
    return client
