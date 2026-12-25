"""Tests for the Plex webhook registration helper.

Mocks plexapi.MyPlexAccount entirely — no network is touched.
"""

from unittest.mock import MagicMock, patch

import pytest
from plexapi.exceptions import BadRequest, Unauthorized

from media_preview_generator.web import plex_webhook_registration as pwh


@pytest.fixture
def fake_account():
    account = MagicMock()
    account.webhooks.return_value = []
    account.subscriptionActive = True
    return account


def test_register_adds_url_when_not_present(fake_account):
    fake_account.webhooks.side_effect = [
        [],
        ["http://host:8080/api/webhooks/plex?token=secret"],
    ]

    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        result = pwh.register("token", "http://host:8080/api/webhooks/plex", auth_token="secret")

    fake_account.addWebhook.assert_called_once_with("http://host:8080/api/webhooks/plex?token=secret")
    assert "http://host:8080/api/webhooks/plex?token=secret" in result


def test_register_removes_legacy_plex_endpoint_when_targeting_incoming(fake_account):
    """Re-registering against /api/webhooks/incoming should also remove a
    stale /api/webhooks/plex registration (one-time migration so installs
    upgraded from the per-vendor URL don't end up double-firing every
    event).
    """
    fake_account.webhooks.side_effect = [
        ["http://host/api/webhooks/plex?token=OLD"],
        ["http://host/api/webhooks/incoming?token=NEW"],
    ]
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        pwh.register("token", "http://host/api/webhooks/incoming", auth_token="NEW")
    fake_account.deleteWebhook.assert_called_once_with("http://host/api/webhooks/plex?token=OLD")
    fake_account.addWebhook.assert_called_once_with("http://host/api/webhooks/incoming?token=NEW")


def test_register_replaces_stale_url_with_old_token(fake_account):
    """Re-registering after rotating the secret should remove the old URL and add a fresh one."""
    fake_account.webhooks.side_effect = [
        ["http://host/api/webhooks/plex?token=OLD"],
        ["http://host/api/webhooks/plex?token=NEW"],
    ]
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        pwh.register("token", "http://host/api/webhooks/plex", auth_token="NEW")
    fake_account.deleteWebhook.assert_called_once_with("http://host/api/webhooks/plex?token=OLD")
    fake_account.addWebhook.assert_called_once_with("http://host/api/webhooks/plex?token=NEW")


def test_register_is_idempotent_when_url_already_present(fake_account):
    fake_account.webhooks.return_value = ["http://host:8080/api/webhooks/plex?token=secret"]
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        result = pwh.register("token", "http://host:8080/api/webhooks/plex", auth_token="secret")
    fake_account.addWebhook.assert_not_called()
    assert "http://host:8080/api/webhooks/plex?token=secret" in result


def test_register_strips_trailing_slash(fake_account):
    fake_account.webhooks.side_effect = [[], ["http://host/api/webhooks/plex?token=t"]]
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        result = pwh.register("token", "http://host/api/webhooks/plex/", auth_token="t")
    assert "http://host/api/webhooks/plex?token=t" in result
    fake_account.addWebhook.assert_called_once_with("http://host/api/webhooks/plex?token=t")


def test_register_missing_token_raises():
    with pytest.raises(pwh.PlexWebhookError) as exc_info:
        pwh.register("", "http://host/api/webhooks/plex")
    assert exc_info.value.reason == "missing_token"


def test_register_missing_url_raises():
    with pytest.raises(pwh.PlexWebhookError) as exc_info:
        pwh.register("token", "")
    assert exc_info.value.reason == "missing_url"


def test_register_no_plex_pass_surfaces_clean_error(fake_account):
    fake_account.webhooks.side_effect = Exception("401 Unauthorized")
    fake_account.subscriptionActive = False
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        with pytest.raises(pwh.PlexWebhookError) as exc_info:
            pwh.register("token", "http://host/api/webhooks/plex")
    assert exc_info.value.reason == "plex_pass_required"


def test_unregister_removes_existing_webhook_with_token(fake_account):
    """unregister should match the base URL even if the registered URL has ?token=…"""
    fake_account.webhooks.side_effect = [["http://host/api/webhooks/plex?token=abc"], []]
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        pwh.unregister("token", "http://host/api/webhooks/plex")
    fake_account.deleteWebhook.assert_called_once_with("http://host/api/webhooks/plex?token=abc")


def test_unregister_url_not_present_is_noop(fake_account):
    fake_account.webhooks.return_value = []
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        pwh.unregister("token", "http://host/api/webhooks/plex")
    fake_account.deleteWebhook.assert_not_called()


def test_is_registered_returns_true_for_url_with_embedded_token(fake_account):
    """The base URL should match a registered URL that has ?token=… appended."""
    fake_account.webhooks.return_value = ["http://host/api/webhooks/plex?token=secret"]
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        assert pwh.is_registered("token", "http://host/api/webhooks/plex") is True


def test_build_authenticated_url_appends_token():
    url = pwh._build_authenticated_url("http://host/api/webhooks/plex", "abc")
    assert url == "http://host/api/webhooks/plex?token=abc"


def test_build_authenticated_url_replaces_existing_token():
    url = pwh._build_authenticated_url("http://host/api/webhooks/plex?token=OLD", "NEW")
    assert url == "http://host/api/webhooks/plex?token=NEW"


def test_build_authenticated_url_empty_token_returns_base():
    url = pwh._build_authenticated_url("http://host/api/webhooks/plex", "")
    assert url == "http://host/api/webhooks/plex"


def test_is_registered_swallows_errors():
    """is_registered is a UI status probe — must never raise."""
    with patch("plexapi.myplex.MyPlexAccount", side_effect=Exception("network down")):
        assert pwh.is_registered("token", "http://host/api/webhooks/plex") is False


def test_has_plex_pass_true_when_subscription_active(fake_account):
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        assert pwh.has_plex_pass("token") is True


def test_has_plex_pass_false_when_no_subscription_and_webhooks_fail(fake_account):
    fake_account.subscriptionActive = False
    fake_account.hasPlexPass = False
    fake_account.webhooks.side_effect = Exception("401")
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        assert pwh.has_plex_pass("token") is False


def test_has_plex_pass_swallows_missing_token():
    assert pwh.has_plex_pass("") is False


def test_list_webhooks_normalizes_urls(fake_account):
    fake_account.webhooks.return_value = [
        "http://host/api/webhooks/plex/",
        "http://host:8080/other/",
    ]
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        urls = pwh.list_webhooks("token")
    assert urls == ["http://host/api/webhooks/plex", "http://host:8080/other"]


@pytest.mark.parametrize(
    ("error", "reason"),
    [(Unauthorized, "unauthorized"), (BadRequest, "unknown"), (ConnectionError, "network_error")],
)
def test_a_failed_sign_in_to_plex_tv_reports_why(error, reason):
    with patch("plexapi.myplex.MyPlexAccount", side_effect=error("nope")):
        with pytest.raises(pwh.PlexWebhookError) as exc_info:
            pwh.register("token", "http://host/api/webhooks/plex")
    assert exc_info.value.reason == reason


def test_register_still_adds_the_url_when_the_old_one_cannot_be_removed(fake_account):
    fake_account.webhooks.return_value = ["http://host/api/webhooks/plex?token=OLD"]
    fake_account.deleteWebhook.side_effect = Exception("plex.tv 500")
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        pwh.register("token", "http://host/api/webhooks/plex", auth_token="NEW")
    fake_account.addWebhook.assert_called_once_with("http://host/api/webhooks/plex?token=NEW")


def test_unregister_reports_a_failed_delete(fake_account):
    fake_account.webhooks.return_value = ["http://host/api/webhooks/plex?token=abc"]
    fake_account.deleteWebhook.side_effect = Exception("plex.tv 500")
    with patch("plexapi.myplex.MyPlexAccount", return_value=fake_account):
        with pytest.raises(pwh.PlexWebhookError) as exc_info:
            pwh.unregister("token", "http://host/api/webhooks/plex")
    assert exc_info.value.reason == "unknown"
