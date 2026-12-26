"""The Plex direct-webhook routes: who may call them, which token and URL they use, and what plex.tv is told."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from plexapi.exceptions import Unauthorized

from media_preview_generator.web.auth import get_auth_token
from media_preview_generator.web.routes import api_settings
from media_preview_generator.web.settings_manager import get_settings_manager

STATUS = "/api/settings/plex_webhook/status"
REGISTER = "/api/settings/plex_webhook/register"
UNREGISTER = "/api/settings/plex_webhook/unregister"


class _Account:
    """A plex.tv account's webhook list."""

    def __init__(self, urls: list[str] | None = None, error: Exception | None = None) -> None:
        self.urls = list(urls or [])
        self.error = error

    def webhooks(self) -> list[str]:
        if self.error:
            raise self.error
        return list(self.urls)

    def addWebhook(self, url: str) -> None:
        self.urls.append(url)

    def deleteWebhook(self, url: str) -> None:
        self.urls.remove(url)


@pytest.fixture
def plex_tv(monkeypatch) -> dict:
    """plex.tv's accounts by token. An exception in place of an account is raised when signing in."""
    accounts: dict = {"TOKEN-A": _Account(), "TOKEN-B": _Account()}

    def sign_in(token: str):
        account = accounts[token]
        if isinstance(account, Exception):
            raise account
        return account

    monkeypatch.setattr("plexapi.myplex.MyPlexAccount", sign_in)
    return accounts


def _server(server_id: str, token: str = "", url: str = "") -> dict:
    return {
        "id": server_id,
        "type": "plex",
        "name": server_id,
        "enabled": True,
        "url": "http://plex:32400",
        "auth": {"method": "token", "token": token} if token else {},
        "output": {"adapter": "plex_bundle", "webhook_public_url": url},
    }


def _seed(*servers: dict) -> None:
    get_settings_manager().set("media_servers", list(servers))


def _stored_url(server_id: str) -> str:
    entry = next(s for s in get_settings_manager().get("media_servers") if s["id"] == server_id)
    return entry["output"]["webhook_public_url"]


def _lock_is_held() -> bool:
    """Whether the settings lock is taken, asked from another thread because the lock is re-entrant."""
    free: list[bool] = []

    def probe() -> None:
        lock = get_settings_manager()._lock
        got = lock.acquire(blocking=False)
        if got:
            lock.release()
        free.append(got)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()
    return not free[0]


@pytest.mark.parametrize(("method", "url"), [("GET", STATUS), ("POST", REGISTER), ("POST", UNREGISTER)])
def test_a_signed_out_caller_is_refused_even_before_setup(flask_app, client, plex_tv, monkeypatch, method, url):
    _seed(_server("plex-a", "TOKEN-A"))
    monkeypatch.setattr(get_settings_manager(), "is_setup_complete", lambda: False)
    # A signed-out caller can fetch a CSRF token from /setup, so only the sign-in check may stand in the way.
    monkeypatch.setitem(flask_app.config, "WTF_CSRF_ENABLED", False)

    response = client.open(
        url,
        method=method,
        headers={"Host": "evil.example"},
        json=None if method == "GET" else {"public_url": "http://evil.example/x"},
    )

    assert response.status_code == 401
    assert plex_tv["TOKEN-A"].urls == []
    assert not get_settings_manager().get("webhook_secret")


def test_registering_without_a_webhook_secret_makes_one_and_never_sends_the_access_token(client, auth_headers, plex_tv):
    _seed(_server("plex-a", "TOKEN-A"))

    response = client.post(REGISTER, headers=auth_headers, json={"server_id": "plex-a"})

    assert response.status_code == 200
    secret = get_settings_manager().get("webhook_secret")
    assert len(secret) >= 32
    assert secret != get_auth_token()
    assert plex_tv["TOKEN-A"].urls == [f"http://localhost/api/webhooks/server/plex-a?token={secret}"]


def test_registering_uses_the_webhook_secret_already_saved(client, auth_headers, plex_tv):
    _seed(_server("plex-a", "TOKEN-A"))
    get_settings_manager().set("webhook_secret", "my-secret")

    assert client.post(REGISTER, headers=auth_headers, json={"server_id": "plex-a"}).status_code == 200

    assert plex_tv["TOKEN-A"].urls == ["http://localhost/api/webhooks/server/plex-a?token=my-secret"]
    assert get_settings_manager().get("webhook_secret") == "my-secret"


def test_registering_uses_a_webhook_secret_saved_as_a_number(client, auth_headers, plex_tv):
    _seed(_server("plex-a", "TOKEN-A"))
    get_settings_manager().set("webhook_secret", 12345)

    assert client.post(REGISTER, headers=auth_headers, json={"server_id": "plex-a"}).status_code == 200

    assert plex_tv["TOKEN-A"].urls == ["http://localhost/api/webhooks/server/plex-a?token=12345"]


def test_a_second_server_without_a_token_does_not_borrow_the_first_servers_account(client, auth_headers, plex_tv):
    _seed(_server("plex-a", "TOKEN-A"), _server("plex-b"))

    status = client.get(STATUS, headers=auth_headers, query_string={"server_id": "plex-b"}).get_json()
    register = client.post(REGISTER, headers=auth_headers, json={"server_id": "plex-b"})

    assert status["error_reason"] == "missing_token"
    assert (register.status_code, register.get_json()["reason"]) == (400, "missing_token")
    assert plex_tv["TOKEN-A"].urls == []


@pytest.mark.parametrize(
    ("registered", "expected"),
    [
        ([], False),
        (["http://host/api/webhooks/server/plex-a?token=s"], True),
        (["http://host/api/webhooks/incoming?token=s"], True),
        (["http://other/api/webhooks/server/plex-a"], False),
    ],
    ids=["none", "recommended-url", "stored-legacy-url", "another-host"],
)
def test_status_says_whether_plex_lists_the_webhook(client, auth_headers, plex_tv, registered, expected):
    _seed(_server("plex-a", "TOKEN-A", "http://host/api/webhooks/incoming"))
    plex_tv["TOKEN-A"].urls = registered

    body = client.get(STATUS, headers=auth_headers).get_json()

    assert (body["registered_in_plex"], body["has_plex_pass"], body["error"]) == (expected, True, None)


@pytest.mark.parametrize(
    ("account", "reason", "has_pass"),
    [
        (_Account(error=Unauthorized("(401) unauthorized")), "plex_pass_required", False),
        (Unauthorized("(401) unauthorized"), "unauthorized", None),
        (ConnectionError("no route to plex.tv"), "network_error", None),
    ],
    ids=["no-plex-pass", "rejected-token", "unreachable"],
)
def test_status_reports_why_plex_tv_could_not_be_checked(client, auth_headers, plex_tv, account, reason, has_pass):
    _seed(_server("plex-a", "TOKEN-A"))
    plex_tv["TOKEN-A"] = account

    body = client.get(STATUS, headers=auth_headers).get_json()

    assert (body["error_reason"], body["has_plex_pass"], body["registered_in_plex"]) == (reason, has_pass, False)
    assert body["error"]


def test_registering_at_a_new_address_removes_this_servers_old_webhook(client, auth_headers, plex_tv):
    _seed(_server("plex-a", "TOKEN-A", "http://old-host/api/webhooks/server/plex-a"))
    plex_tv["TOKEN-A"].urls = ["http://old-host/api/webhooks/server/plex-a?token=s", "http://tool/hook"]

    response = client.post(REGISTER, headers=auth_headers, json={"public_url": "http://new-host"})

    secret = get_settings_manager().get("webhook_secret")
    assert response.status_code == 200
    assert plex_tv["TOKEN-A"].urls == ["http://tool/hook", f"http://new-host/api/webhooks/server/plex-a?token={secret}"]
    assert _stored_url("plex-a") == "http://new-host/api/webhooks/server/plex-a"


@pytest.mark.parametrize("typed", ["", "https://new.example/anything"], ids=["saved-host", "typed-host"])
@pytest.mark.parametrize("listed", ["incoming", "plex"])
def test_registering_keeps_a_saved_every_server_address(client, auth_headers, plex_tv, listed, typed):
    """Plex must not send every event twice, and Emby and Jellyfin must not stop getting them."""
    _seed(_server("plex-a", "TOKEN-A", "https://app.example/api/webhooks/incoming"))
    get_settings_manager().set("webhook_secret", "my-secret")
    plex_tv["TOKEN-A"].urls = [f"https://app.example/api/webhooks/{listed}?token=old"]
    host = "https://new.example" if typed else "https://app.example"

    shown = client.get(STATUS, headers=auth_headers, query_string={"server_id": "plex-a"}).get_json()["public_url"]
    response = client.post(REGISTER, headers=auth_headers, json={"server_id": "plex-a", "public_url": typed or shown})

    assert response.status_code == 200
    assert shown == "https://app.example/api/webhooks/incoming"
    assert plex_tv["TOKEN-A"].urls == [f"{host}/api/webhooks/incoming?token=my-secret"]
    assert _stored_url("plex-a") == f"{host}/api/webhooks/incoming"


def test_a_webhook_another_server_still_uses_is_kept(client, auth_headers, plex_tv):
    shared = "http://host/api/webhooks/incoming"
    _seed(_server("plex-a", "TOKEN-A", shared), _server("plex-b", "TOKEN-A", shared))
    plex_tv["TOKEN-A"].urls = [f"{shared}?token=s"]

    get_settings_manager().set("webhook_secret", "my-secret")

    body = {"server_id": "plex-a", "public_url": "http://other/api/webhooks/incoming"}
    client.post(REGISTER, headers=auth_headers, json=body)

    assert plex_tv["TOKEN-A"].urls == [f"{shared}?token=s", "http://other/api/webhooks/incoming?token=my-secret"]


def test_the_registration_stands_when_the_old_webhook_cannot_be_removed(client, auth_headers, plex_tv, monkeypatch):
    _seed(_server("plex-a", "TOKEN-A", "http://old-host/api/webhooks/server/plex-a"))
    plex_tv["TOKEN-A"].urls = ["http://old-host/api/webhooks/server/plex-a?token=s"]

    def refuse(url: str) -> None:
        raise ConnectionError("plex.tv went away")

    monkeypatch.setattr(plex_tv["TOKEN-A"], "deleteWebhook", refuse)

    response = client.post(REGISTER, headers=auth_headers, json={"public_url": "http://new-host"})

    assert response.status_code == 200
    assert _stored_url("plex-a") == "http://new-host/api/webhooks/server/plex-a"


def test_the_registered_url_is_saved_under_the_settings_lock(client, auth_headers, plex_tv, monkeypatch):
    _seed(_server("plex-a", "TOKEN-A"))
    settings = get_settings_manager()
    held: list[bool] = []
    save = settings.set

    def recording_save(key: str, value: object) -> None:
        if key == "media_servers":
            held.append(_lock_is_held())
        save(key, value)

    monkeypatch.setattr(settings, "set", recording_save)

    assert client.post(REGISTER, headers=auth_headers, json={}).status_code == 200

    assert held == [True]


def test_saving_a_plex_field_reads_the_server_list_under_the_settings_lock(client, auth_headers, monkeypatch):
    _seed(_server("plex-a", "TOKEN-A"))
    held: list[bool] = []
    route_fields = api_settings._route_legacy_plex_fields_into_media_servers

    def recording(settings, updates):
        held.append(_lock_is_held())
        return route_fields(settings, updates)

    monkeypatch.setattr(api_settings, "_route_legacy_plex_fields_into_media_servers", recording)

    moved = {"plex_url": "http://new:32400", "plex_token": "TOKEN-B"}  # a new address needs its token
    response = client.post("/api/settings", headers=auth_headers, json=moved)

    assert response.status_code == 200
    assert held == [True]
    assert get_settings_manager().get("media_servers")[0]["url"] == "http://new:32400"


def test_status_shows_a_legacy_entry_that_still_fires(client, auth_headers, plex_tv):
    _seed(_server("plex-a", "TOKEN-A", "http://host/api/webhooks/incoming"))
    plex_tv["TOKEN-A"].urls = ["http://host/api/webhooks/plex?token=s"]

    assert client.get(STATUS, headers=auth_headers).get_json()["registered_in_plex"] is True


def test_status_does_not_count_the_legacy_entry_another_server_stores(client, auth_headers, plex_tv):
    theirs = "http://host/api/webhooks/incoming"
    _seed(
        _server("plex-a", "TOKEN-A", theirs),
        _server("plex-b", "TOKEN-A", "http://host/api/webhooks/server/plex-b"),
    )
    plex_tv["TOKEN-A"].urls = [f"{theirs}?token=s"]

    body = client.get(STATUS, headers=auth_headers, query_string={"server_id": "plex-b"}).get_json()

    assert body["registered_in_plex"] is False


def test_saving_a_new_secret_changes_only_the_token_of_an_entry_on_the_oldest_path(client, auth_headers, plex_tv):
    _seed(_server("plex-a", "TOKEN-A", "http://host/api/webhooks/incoming"))
    plex_tv["TOKEN-A"].urls = ["http://host/api/webhooks/plex?token=old"]

    response = client.post("/api/settings", headers=auth_headers, json={"webhook_secret": "rotated"})

    assert response.get_json()["plex_webhooks_reregistered"] == ["plex-a"]
    assert plex_tv["TOKEN-A"].urls == ["http://host/api/webhooks/plex?token=rotated"]


def test_deleting_a_server_removes_its_legacy_entry_and_keeps_the_other_servers(client, auth_headers, plex_tv):
    theirs = "http://host/api/webhooks/incoming"
    _seed(
        _server("plex-a", "TOKEN-A", "http://host/api/webhooks/server/plex-a"),
        _server("plex-b", "TOKEN-A", theirs),
    )
    plex_tv["TOKEN-A"].urls = [
        "http://host/api/webhooks/server/plex-a?token=s",
        "http://host/api/webhooks/plex?token=s",
        f"{theirs}?token=s",
    ]

    assert client.delete("/api/servers/plex-a", headers=auth_headers).status_code == 200

    assert plex_tv["TOKEN-A"].urls == [f"{theirs}?token=s"]


def test_the_token_comes_from_the_global_setting_only_without_a_server_entry(monkeypatch):
    from media_preview_generator.web.plex_webhook_registration import server_token

    monkeypatch.setattr(
        "media_preview_generator.web.settings_manager.get_settings_manager",
        lambda: SimpleNamespace(plex_token="GLOBAL"),
    )

    assert server_token(None) == "GLOBAL"
    assert server_token({"auth": {}}) == ""
    assert server_token({"auth": {"token": " T "}}) == "T"
