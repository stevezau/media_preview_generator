"""Token-protected endpoints: any one valid credential grants access.

``api_token_required`` accepts a signed-in session, a Bearer token or an ``X-Auth-Token`` header. A wrong or unusable
credential beside a valid one must not lock the caller out: a browser or proxy can add an ``Authorization`` header of
its own to a request that carries the right ``X-Auth-Token``. Driven through ``GET /api/jobs`` with nothing mocked.
"""

from __future__ import annotations

import base64

import pytest

pytestmark = pytest.mark.journey


CORRECT_TOKEN = "correct-token-12345678"
WRONG_TOKEN = "wrong-token-87654321"
_BASIC = "Basic " + base64.b64encode(b"user:pw").decode()


@pytest.fixture
def client(make_journey_app):
    return make_journey_app({"setup_complete": True}, token=CORRECT_TOKEN).test_client()


@pytest.mark.parametrize(
    ("authorization", "x_auth_token"),
    [
        (f"Bearer {CORRECT_TOKEN}", CORRECT_TOKEN),
        (f"Bearer {CORRECT_TOKEN}", WRONG_TOKEN),
        (f"Bearer {WRONG_TOKEN}", CORRECT_TOKEN),
        (_BASIC, CORRECT_TOKEN),
        ("Bearer ", CORRECT_TOKEN),
    ],
    ids=["both-valid", "wrong-x-auth-token", "wrong-bearer", "basic-scheme", "empty-bearer"],
)
def test_one_valid_header_grants_access_whatever_the_other_says(client, authorization, x_auth_token):
    response = client.get("/api/jobs", headers={"Authorization": authorization, "X-Auth-Token": x_auth_token})

    assert response.status_code == 200, response.get_data(as_text=True)


def test_two_wrong_headers_are_rejected(client):
    response = client.get("/api/jobs", headers={"Authorization": f"Bearer {WRONG_TOKEN}", "X-Auth-Token": WRONG_TOKEN})

    assert response.status_code == 401
    assert response.get_json() == {"error": "Authentication required"}


def test_a_signed_in_session_is_not_refused_for_a_wrong_header(client):
    """A stale token saved in another tab must not sign the dashboard out."""
    with client.session_transaction() as session:
        session["authenticated"] = True

    response = client.get("/api/jobs", headers={"X-Auth-Token": WRONG_TOKEN})

    assert response.status_code == 200, response.get_data(as_text=True)
