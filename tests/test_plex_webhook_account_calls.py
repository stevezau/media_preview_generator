"""What the webhook helpers send to plex.tv, and how they read its failures.

The fake account keeps a list the way plexapi does: ``deleteWebhook`` needs the exact stored text.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from loguru import logger
from plexapi.exceptions import BadRequest, Unauthorized

from media_preview_generator.web import plex_webhook_registration as pwh

BASE = "http://app:8080/api/webhooks/server/abc"


class FakeAccount:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.subscriptionActive: bool | None = True
        self.errors: dict[str, Exception] = {}
        self.added: list[str] = []

    def _fail(self, call: str) -> None:
        if call in self.errors:
            raise self.errors[call]

    def webhooks(self) -> list[str]:
        self._fail("webhooks")
        return list(self.urls)

    def addWebhook(self, url: str) -> None:
        self._fail("add")
        self.added.append(url)
        self.urls.append(url)

    def deleteWebhook(self, url: str) -> None:
        self._fail("delete")
        if url not in self.urls:
            raise BadRequest(f"Webhook does not exist: {url}")
        self.urls.remove(url)


@pytest.fixture
def account():
    fake = FakeAccount()
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake):
        yield fake


@pytest.fixture
def log_lines():
    lines: list[str] = []
    sink = logger.add(lines.append, level="DEBUG", format="{message}")
    yield lines
    logger.remove(sink)


@pytest.mark.parametrize("call", ["list", "register_read", "register_add", "unregister_read", "unregister_delete"])
@pytest.mark.parametrize(
    ("error", "subscribed", "reason"),
    [
        pytest.param(BadRequest("(429) too_many_requests; u"), True, "unknown", id="429-with-pass"),
        pytest.param(BadRequest("(503) service_unavailable; u"), True, "unknown", id="503-with-pass"),
        pytest.param(BadRequest("(403) forbidden; u"), True, "unknown", id="403-with-pass"),
        pytest.param(Unauthorized("(401) unauthorized; u"), True, "unauthorized", id="401-with-pass"),
        pytest.param(BadRequest("(403) forbidden; u"), False, "plex_pass_required", id="403-without-pass"),
        pytest.param(BadRequest("(403) forbidden; u"), None, "plex_pass_required", id="403-flag-missing"),
        pytest.param(BadRequest("(500) internal_server_error; u"), None, "unknown", id="500-flag-missing"),
    ],
)
def test_plex_tv_failure_reason_follows_the_account_and_status(account, call, error, subscribed, reason):
    calls = {
        "list": ([], "webhooks", lambda: pwh.list_webhooks("t")),
        "register_read": ([], "webhooks", lambda: pwh.register("t", BASE, auth_token="s")),
        "register_add": ([], "add", lambda: pwh.register("t", BASE, auth_token="s")),
        "unregister_read": ([], "webhooks", lambda: pwh.unregister("t", BASE)),
        "unregister_delete": ([BASE], "delete", lambda: pwh.unregister("t", BASE)),
    }
    urls, failing, run = calls[call]
    account.subscriptionActive = subscribed
    account.urls = list(urls)
    account.errors[failing] = error

    with pytest.raises(pwh.PlexWebhookError) as caught:
        run()

    assert caught.value.reason == reason


def test_a_failed_add_keeps_the_old_entry(account):
    old = f"{BASE}?token=OLD"
    other = "https://elsewhere.example/hook/"
    account.urls = [old, other]
    account.errors["add"] = BadRequest("(503) service_unavailable; u")

    with pytest.raises(pwh.PlexWebhookError):
        pwh.register("t", BASE, auth_token="NEW")

    assert account.urls == [old, other]


def test_register_replaces_the_old_entry_and_leaves_others_as_stored(account):
    other = "https://elsewhere.example/hook/"
    account.urls = [f"{BASE}?token=OLD", other]

    assert pwh.register("t", BASE, auth_token="NEW") == [other, f"{BASE}?token=NEW"]


_STORED = "http://old-host:8080/api/webhooks/server/old-id"
_REPLACED = [
    "http://app:8080/api/webhooks/incoming?token=OLD",
    "http://app:8080/api/webhooks/plex",
    "http://old-host:8080/api/webhooks/incoming",
    f"{_STORED}?token=OLD",
    "http://old-host:8080/api/webhooks/server/abc",
]
_NOT_OURS = [
    "http://app:8080/api/webhooks/server/another",
    "http://app:8080/hook",
    "http://elsewhere:8080/api/webhooks/incoming",
    "https://app:8080/api/webhooks/plex",
]


def test_register_removes_every_earlier_entry_of_this_server_and_no_other(account):
    account.urls = [*_REPLACED, *_NOT_OURS]

    pwh.register("t", BASE, auth_token="NEW", previous=_STORED)

    # An /incoming entry covers every server, so it keeps its address and only takes the new secret.
    moved = [f"http://{host}:8080/api/webhooks/incoming?token=NEW" for host in ("app", "old-host")]
    assert sorted(account.urls) == sorted([*_NOT_OURS, f"{BASE}?token=NEW", *moved])


_INCOMING_WITH_SECRET = "http://app:8080/api/webhooks/incoming?token=NEW&delay=30"


def test_register_leaves_an_incoming_entry_with_the_secret_alone(account):
    account.urls = [_INCOMING_WITH_SECRET]

    pwh.register("t", BASE, auth_token="NEW")

    assert account.urls == [_INCOMING_WITH_SECRET, f"{BASE}?token=NEW"]


def test_unregister_leaves_an_incoming_entry_with_the_secret_alone(account):
    account.urls = [_INCOMING_WITH_SECRET, f"{BASE}?token=NEW"]

    pwh.unregister("t", BASE, auth_token="NEW")

    assert account.urls == [_INCOMING_WITH_SECRET]


def test_register_keeps_a_legacy_entry_another_server_stores(account):
    theirs = "http://app:8080/api/webhooks/incoming?token=OLD"
    account.urls = [theirs]

    pwh.register("t", BASE, auth_token="NEW", keep=["http://app:8080/api/webhooks/incoming"])

    assert account.urls == [theirs, f"{BASE}?token=NEW"]


def test_unregister_removes_the_legacy_entries_on_the_same_host_and_nothing_else(account):
    theirs = "http://app:8080/api/webhooks/incoming?token=s"
    account.urls = [f"{BASE}?token=s", "http://app:8080/api/webhooks/plex", theirs, *_NOT_OURS]

    pwh.unregister("t", BASE, keep=["http://app:8080/api/webhooks/incoming"])

    assert account.urls == [theirs, *_NOT_OURS]


def test_register_does_not_add_an_entry_that_is_already_there(account):
    current = f"{BASE}?token=NEW"
    account.urls = [f"{BASE}?token=OLD", current]

    assert pwh.register("t", BASE, auth_token="NEW") == [current]
    assert account.added == []


@pytest.mark.parametrize("operation", ["register", "unregister"])
def test_an_entry_stored_with_a_trailing_slash_is_removed(account, operation):
    account.urls = [f"{BASE}/"]

    if operation == "register":
        assert pwh.register("t", BASE, auth_token="s") == [f"{BASE}?token=s"]
    else:
        assert pwh.unregister("t", BASE) == []


def test_the_secret_is_in_no_log_line_or_error(account, log_lines):
    account.urls = [f"{BASE}?token=OLDSECRET"]
    account.errors["delete"] = BadRequest(f"Webhook does not exist: {BASE}?token=OLDSECRET")

    pwh.register("t", BASE, auth_token="NEWSECRET")
    pwh.register("t", BASE, auth_token="NEWSECRET")
    with pytest.raises(pwh.PlexWebhookError) as caught:
        pwh.unregister("t", BASE)
    del account.errors["delete"]
    pwh.unregister("t", BASE)

    text = "".join(log_lines) + str(caught.value)
    assert "Removed Plex webhook" in text
    assert "SECRET" not in text


_USERS_INCOMING = "http://app:8080/api/webhooks/incoming"


@pytest.mark.parametrize(("secret", "token"), [("NEW", "NEW"), ("", "access")], ids=["a-secret", "no-secret"])
def test_unregister_keeps_an_incoming_entry_at_another_address(account, secret, token):
    account.urls = [f"{_USERS_INCOMING}?token=access", f"{BASE}?token=x"]

    pwh.unregister("t", BASE, auth_token=secret)

    assert account.urls == [f"{_USERS_INCOMING}?token={token}"]


def test_unregister_removes_the_incoming_entry_at_the_saved_address(account):
    account.urls = [f"{_USERS_INCOMING}?token=NEW"]

    pwh.unregister("t", _USERS_INCOMING, auth_token="NEW")

    assert account.urls == []


def test_another_copy_of_the_app_under_a_path_is_left_alone(account):
    others = [f"http://app:8080/other/api/webhooks/{path}?token=theirs" for path in ("incoming", "plex")]
    account.urls = list(others)

    pwh.register("t", BASE, auth_token="NEW")
    pwh.unregister("t", BASE, auth_token="NEW")

    assert account.urls == others


def test_the_saved_addresses_own_path_prefix_is_followed(account):
    saved = "http://app:8080/previews/api/webhooks/server/abc"
    root = "http://app:8080/api/webhooks/incoming?token=theirs"
    account.urls = [root, "http://app:8080/previews/api/webhooks/incoming?token=old"]

    pwh.swap_token("t", [saved], "NEW")

    assert account.urls == [root, "http://app:8080/previews/api/webhooks/incoming?token=NEW"]


@pytest.mark.parametrize(
    ("saved", "registered"), [(_USERS_INCOMING, True), (BASE, False)], ids=["saved-address", "another-address"]
)
def test_an_incoming_entry_counts_as_registered_only_at_the_saved_address(account, saved, registered):
    from media_preview_generator.web.routes.api_plex_webhook import listed_in_plex

    account.urls = [f"{_USERS_INCOMING}?token=NEW"]

    assert listed_in_plex("t", BASE, saved, keep=[]) is registered
