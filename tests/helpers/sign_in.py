"""Sign a Flask test client in the way the app does, so tests don't depend on what a signed-in session holds."""

from flask import session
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
