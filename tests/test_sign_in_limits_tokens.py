"""Wrong access tokens in headers and wrong webhook secrets are limited like wrong tokens on the sign-in routes."""

from __future__ import annotations

import pytest

from tests.helpers.sign_in import sign_in

SHARED_FLASK_APP = "signed_in"
TOKEN = "test-token-12345678"
SECRET = "webhook-secret-12345"
CLIENT_LIMIT = 10


def _api(client, token: str, forwarded_for: str, header: str = "X-Auth-Token") -> int:
    value = f"Bearer {token}" if header == "Authorization" else token
    return client.get("/api/jobs", headers={header: value, "X-Forwarded-For": forwarded_for}).status_code


def _api_write(client, token: str, forwarded_for: str) -> int:
    """A POST, which the CSRF check looks at before the route does."""
    headers = {"X-Auth-Token": token, "X-Forwarded-For": forwarded_for}
    return client.post("/api/system/notifications/reset-dismissed", headers=headers).status_code


def _webhook(client, token: str, forwarded_for: str) -> int:
    headers = {"X-Auth-Token": token, "X-Forwarded-For": forwarded_for}
    return client.post("/api/webhooks/radarr", json={"eventType": "Test"}, headers=headers).status_code


SENDERS = {
    "bearer": lambda client, token, address: _api(client, token, address, "Authorization"),
    "x-auth-token": _api,
    "api-post": _api_write,
    "webhook": _webhook,
}
RIGHT = {"bearer": TOKEN, "x-auth-token": TOKEN, "api-post": TOKEN, "webhook": SECRET}


@pytest.fixture
def client(shared_flask_app):
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().set("webhook_secret", SECRET)
    shared_flask_app.config["WTF_CSRF_ENABLED"] = True
    return shared_flask_app.test_client()


@pytest.mark.parametrize("sender", SENDERS)
def test_a_right_credential_is_never_counted(client, sender):
    send = SENDERS[sender]

    assert {send(client, RIGHT[sender], "203.0.113.1") for _ in range(CLIENT_LIMIT * 3)} == {200}


@pytest.mark.parametrize("sender", SENDERS)
def test_each_wrong_one_counts_once_and_the_right_one_is_then_held_back(client, sender):
    send = SENDERS[sender]

    assert [send(client, "wrong-value", "203.0.113.1") for _ in range(CLIENT_LIMIT)] == [401] * CLIENT_LIMIT
    # The webhook secret is the one that still gets through.
    assert send(client, RIGHT[sender], "203.0.113.1") == (200 if sender == "webhook" else 429)
    assert send(client, TOKEN, "203.0.113.1") == 429
    assert send(client, RIGHT[sender], "203.0.113.2") == 200


def test_a_signed_in_browser_is_not_held_back_by_wrong_tokens_from_its_address(client):
    sign_in(client)
    other = client.application.test_client()
    for _ in range(CLIENT_LIMIT + 1):
        _api(other, "wrong-value", "203.0.113.1")

    assert client.get("/api/jobs", headers={"X-Forwarded-For": "203.0.113.1"}).status_code == 200


def test_one_connection_address_runs_out_over_headers_webhooks_and_sign_in_together(client):
    senders = list(SENDERS.values())
    for attempt in range(60):
        assert senders[attempt % len(senders)](client, "wrong-value", f"203.0.113.{attempt}") == 401, attempt

    assert [send(client, TOKEN, "198.51.100.1") for send in senders] == [429] * len(senders)
    assert _webhook(client, SECRET, "198.51.100.1") == 200
    client.application.config["WTF_CSRF_ENABLED"] = False  # the sign-in API asks for the page's CSRF token
    assert client.post("/api/auth/login", json={"token": TOKEN}).status_code == 429


def test_an_old_token_in_a_script_never_holds_up_a_webhook_with_the_right_secret(client):
    for _ in range(CLIENT_LIMIT + 1):
        _api(client, "old-token-value", "203.0.113.1")

    assert _webhook(client, SECRET, "203.0.113.1") == 200
    assert _webhook(client, TOKEN, "203.0.113.1") == 200


def test_the_webhook_secret_gets_through_after_too_many_wrong_ones(client):
    """A second sender on the same address with an old secret must not cost the right one its import."""
    wrong = [_webhook(client, "wrong-value", "203.0.113.1") for _ in range(CLIENT_LIMIT * 2)]

    assert wrong == [401] * CLIENT_LIMIT + [429] * CLIENT_LIMIT
    assert _webhook(client, SECRET, "203.0.113.1") == 200
    # The access token is also a person's password: it stays held back, so it can't be guessed here without limit.
    assert _webhook(client, TOKEN, "203.0.113.1") == 429
    assert _api(client, TOKEN, "203.0.113.1") == 200


def test_a_webhook_secret_equal_to_the_access_token_gives_no_unlimited_guesses(client):
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().set("webhook_secret", TOKEN)
    for _ in range(CLIENT_LIMIT):
        _webhook(client, "wrong-value", "203.0.113.1")

    assert _webhook(client, TOKEN, "203.0.113.1") == 429


def test_saving_the_access_token_as_the_webhook_secret_is_refused(client):
    from media_preview_generator.web.settings_manager import get_settings_manager

    client.application.config["WTF_CSRF_ENABLED"] = False

    response = client.post("/api/settings", json={"webhook_secret": f" {TOKEN} "}, headers={"X-Auth-Token": TOKEN})

    assert response.status_code == 400
    assert "different value" in response.get_json()["error"]
    assert get_settings_manager().get("webhook_secret") == SECRET
