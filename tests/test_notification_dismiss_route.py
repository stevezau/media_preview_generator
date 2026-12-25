"""Every card the bell can show can be dismissed through the routes its buttons call."""

from __future__ import annotations

import pytest

from media_preview_generator.gpu import detect
from media_preview_generator.jobs import gpu_fallback
from media_preview_generator.markers.credits import textdet_helper
from media_preview_generator.web import notifications as notif
from media_preview_generator.web.routes import api_system

SHARED_FLASK_APP = True

# Every module-level ``*_ID`` constant, so a new card is covered without editing this list.
FIXED_IDS = sorted(getattr(notif, name) for name in dir(notif) if name.endswith("_ID"))
PER_DEVICE_IDS = [
    notif._credits_on_cpu_notification_id("cuda:0"),
    notif._credits_on_cpu_notification_id("/dev/dri/renderD128"),
    notif._credits_on_cpu_notification_id("node:abc123:cuda:0"),
    gpu_fallback.notification_id("cuda:0"),
]
NODE_IDS = [notif.node_notification_id("abc123", kind) for kind in (*notif.NODE_CARD_KINDS, notif.NODE_UNCONFIRMED)]


@pytest.fixture(autouse=True)
def _fresh_dismissals():
    notif.reset_session()
    yield
    notif.reset_session()


def _assert_dismissable(client, auth_headers, card_id: str) -> None:
    session = client.post(f"/api/system/notifications/{card_id}/dismiss", headers=auth_headers)
    assert session.status_code == 200, (card_id, session.get_json())

    permanent = client.post(f"/api/system/notifications/{card_id}/dismiss-permanent", headers=auth_headers)
    if notif.is_session_only_dismissal(card_id):
        assert permanent.status_code == 400
        assert "until the next restart" in permanent.get_json()["error"]
    else:
        assert permanent.status_code == 200, (card_id, permanent.get_json())


@pytest.mark.parametrize("card_id", [*FIXED_IDS, *PER_DEVICE_IDS, *NODE_IDS])
def test_the_routes_accept_every_card_id(client, auth_headers, card_id):
    _assert_dismissable(client, auth_headers, card_id)


def test_the_nvidia_driver_and_credits_cards_that_are_built_can_be_dismissed(client, auth_headers, monkeypatch):
    monkeypatch.setattr(detect, "nvidia_gpu_without_driver", lambda: True)
    monkeypatch.setattr(
        textdet_helper, "credits_on_cpu_devices", lambda: [{"key": "/dev/dri/renderD128", "reason": "it misread"}]
    )
    cards = [notif._build_nvidia_driver_missing_notification(), *notif._build_credits_on_cpu_notifications()]

    assert len(cards) == 2
    for card in cards:
        _assert_dismissable(client, auth_headers, card["id"])


@pytest.mark.parametrize(
    "card_id",
    [
        "nvidia_driver_missing_too",
        notif.CREDITS_ON_CPU_ID_PREFIX + "a" * 200,
        notif.CREDITS_ON_CPU_ID_PREFIX + "bad%20key",
    ],
)
def test_an_id_no_card_has_is_still_refused(client, auth_headers, card_id):
    for route in ("dismiss", "dismiss-permanent"):
        response = client.post(f"/api/system/notifications/{card_id}/{route}", headers=auth_headers)
        assert response.status_code == 400
        assert response.get_json()["error"] == "Unknown notification"
    assert not api_system._is_known_notification_id(card_id.replace("%20", " "))
