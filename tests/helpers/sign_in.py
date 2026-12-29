"""Sign a Flask test client in the way the app does, so tests don't depend on what a signed-in session holds."""

from flask import Flask, session
from flask.testing import FlaskClient


def sign_in(client: FlaskClient) -> None:
    """Give ``client`` the session a browser has after signing in, without the sign-in form and its rate limit."""
    from media_preview_generator.web.auth import start_signed_in_session

    with client.application.test_request_context():
        start_signed_in_session()
        signed_in = dict(session)
    with client.session_transaction() as sess:
        sess.clear()
        sess.update(signed_in)


def signed_in_browser(app: Flask, cookie: str | None = None) -> FlaskClient:
    """A signed-in browser, or one that holds ``cookie``, another browser's session cookie."""
    client = app.test_client()
    if cookie is None:
        sign_in(client)
    else:
        client.set_cookie("session", cookie)
    return client


def session_cookie(client: FlaskClient) -> str:
    """The session cookie ``client`` holds, for a copy of it."""
    return client.get_cookie("session").value


def is_signed_in(client: FlaskClient) -> bool:
    """Whether the app takes ``client`` as signed in."""
    return client.get("/api/auth/status").get_json()["authenticated"]
