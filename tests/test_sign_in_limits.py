"""How many wrong access tokens the two sign-in routes take, and from whom."""

from __future__ import annotations

import pytest

from media_preview_generator.web import auth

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


def test_a_new_forwarded_address_per_guess_still_runs_out(client, monkeypatch):
    """The header is the client's to write, so 60 wrong tokens on one connection address end it on both routes."""
    monkeypatch.setattr(auth, "_PEER_REFILL_S", 3600.0)  # no refill while the test runs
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


def _api_get(client, token: str, header: str = "X-Auth-Token"):
    value = f"Bearer {token}" if header == "Authorization" else token
    return client.get("/api/jobs", headers={header: value})


def _webhook(client, token: str, how: str = "header"):
    kwargs = {"headers": {"X-Auth-Token": token}} if how == "header" else {"query_string": {"token": token}}
    return client.post("/api/webhooks/radarr", json={"eventType": "Test"}, **kwargs)


GUESSES = {
    "bearer": lambda client, token: _api_get(client, token, "Authorization"),
    "x-auth-token": _api_get,
    "refused-csrf": lambda client, token: client.post("/api/jobs/clear", headers={"X-Auth-Token": token}),
    "webhook-header": _webhook,
    "webhook-query": lambda client, token: _webhook(client, token, "query"),
}


@pytest.mark.parametrize("way", GUESSES)
def test_wrong_tokens_in_requests_hold_the_address_back(client, way):
    guess = GUESSES[way]

    assert [guess(client, "wrong-token-value").status_code for _ in range(20)] == [401] * 20
    held = guess(client, TOKEN)

    assert held.status_code == 429, "the right token must not show through"
    assert 1 <= int(held.headers["Retry-After"]) <= 3


def test_wrong_tokens_of_every_kind_share_one_count(client):
    for way in list(GUESSES) * 4:
        assert GUESSES[way](client, "wrong-token-value").status_code == 401, way

    assert _attempt(client, "api", TOKEN) == 429
    assert _attempt(client, "page", TOKEN) == 429
    assert _api_get(client, TOKEN).status_code == 429


def test_requests_without_a_token_and_with_a_right_one_are_not_counted(client):
    for _ in range(30):
        assert client.get("/api/jobs").status_code == 401
        assert _api_get(client, TOKEN).status_code == 200


def test_a_right_webhook_secret_is_not_counted(client):
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().set("webhook_secret", "the-webhook-secret-123")

    # Sent in X-Auth-Token, so the CSRF check first compares it with the access token.
    assert {_webhook(client, "the-webhook-secret-123").status_code for _ in range(30)} == {200}
    assert _api_get(client, TOKEN).status_code == 200


def test_a_signed_in_browser_is_never_held_back(client, shared_flask_app):
    assert _attempt(client, "api", TOKEN) == 200
    stranger = shared_flask_app.test_client()
    for _ in range(20):
        _api_get(stranger, "wrong-token-value")
    assert _api_get(stranger, TOKEN).status_code == 429

    assert _api_get(client, "wrong-token-value").status_code == 200
    assert client.get("/api/jobs").status_code == 200
