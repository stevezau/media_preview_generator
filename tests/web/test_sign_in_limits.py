"""How many wrong access tokens the two sign-in routes take, and from whom."""

from __future__ import annotations

import pytest

SHARED_FLASK_APP = "signed_in"
TOKEN = "test-token-12345678"

ROUTES = {
    # The page shows the form again (200) where the API answers 401.
    "page": ("/login", "data", 5, 200, 302),
    "api": ("/api/auth/login", "json", 10, 401, 200),
}


def _attempt(client, route: str, token: str, forwarded_for: str | None = None) -> int:
    url, body, *_ = ROUTES[route]
    headers = {"X-Forwarded-For": forwarded_for} if forwarded_for else {}
    return client.post(url, **{body: {"token": token}}, headers=headers).status_code


@pytest.fixture
def client(shared_flask_app):
    return shared_flask_app.test_client()


@pytest.mark.parametrize("route", ROUTES)
def test_a_right_token_is_never_counted(client, route):
    *_, limit, _refused, signed_in = ROUTES[route]

    assert [_attempt(client, route, TOKEN) for _ in range(limit * 2)] == [signed_in] * (limit * 2)


@pytest.mark.parametrize("route", ROUTES)
def test_a_client_over_its_limit_leaves_the_others_alone(client, route):
    *_, limit, refused, signed_in = ROUTES[route]

    assert [_attempt(client, route, "wrong", "203.0.113.1") for _ in range(limit)] == [refused] * limit
    # Held back even with the right token, or a guess would show through the limit.
    assert _attempt(client, route, TOKEN, "203.0.113.1") == 429
    assert _attempt(client, route, TOKEN, "203.0.113.2") == signed_in


@pytest.mark.parametrize("route", ROUTES)
def test_writing_somebody_elses_address_does_not_lock_them_out(client, route):
    """Without a proxy the header is anybody's to write, and names whoever they like."""
    url, *_, limit, refused, signed_in = ROUTES[route]
    owner = "192.0.2.7"
    assert [_attempt(client, route, "wrong", owner) for _ in range(limit)] == [refused] * limit

    body = {"json": {"token": TOKEN}} if route == "api" else {"data": {"token": TOKEN}}
    response = client.post(url, environ_base={"REMOTE_ADDR": owner}, **body)

    assert response.status_code == signed_in


def test_a_new_forwarded_address_per_guess_still_runs_out(client):
    """The header is the client's to write, so 60 wrong tokens on one connection address end it on both routes."""
    for attempt in range(60):
        route = "page" if attempt % 2 else "api"
        assert _attempt(client, route, "wrong", f"203.0.113.{attempt}") == ROUTES[route][3], attempt

    assert [_attempt(client, route, TOKEN, "198.51.100.1") for route in ROUTES] == [429, 429]


def test_another_connection_address_has_its_own_allowance(client):
    for attempt in range(60):
        _attempt(client, "api", "wrong", f"203.0.113.{attempt}")

    url = ROUTES["api"][0]
    response = client.post(url, json={"token": TOKEN}, environ_base={"REMOTE_ADDR": "192.0.2.7"})

    assert response.status_code == 200
