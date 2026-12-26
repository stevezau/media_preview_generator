"""The card for worker groups this app can't use: it says what is wrong and keeps their settings."""

import json

import pytest

from media_preview_generator.web import notifications
from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager

BAD = {"id": "bad", "name": "Night <b>", "members": [{"id": "m1", "resource": "cpu", "count": 0}]}


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    (tmp_path / "settings.json").write_text(json.dumps({"worker_groups": [BAD]}))
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    reset_settings_manager()
    yield tmp_path
    reset_settings_manager()


def _card():
    cards = notifications.build_active_notifications()
    return next((c for c in cards if c["id"] == notifications.WORKER_GROUPS_SWITCHED_OFF_ID), None)


def test_the_card_names_the_group_and_what_is_wrong(config_dir):
    card = _card()

    assert "Night &lt;b&gt;" in card["body_html"]
    assert "worker count" in card["body_html"]
    assert notifications.is_known_notification_id(card["id"])


def test_dismissing_the_card_hides_it_and_keeps_the_settings(config_dir):
    notifications.dismiss_switched_off_worker_groups()

    assert _card() is None
    assert get_settings_manager().get("worker_groups_switched_off")[0]["group"] == BAD
