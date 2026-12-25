"""The bell as a whole: which card ids exist, which can be hidden for good, and what one failing source does."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from loguru import logger

from media_preview_generator.jobs.gpu_fallback import notification_id
from media_preview_generator.web import notifications as notif
from media_preview_generator.web.notifications import build_active_notifications, is_known_notification_id

NODE_ID = "0123456789abcdef" * 2
GPU_KEYS = ("cuda:0", "/dev/dri/renderD128", f"node:{NODE_ID}:/dev/dri/renderD128")

# Every id a card can have: the fixed ones by their constant, the others as their builders make them.
FIXED_IDS = sorted(value for name, value in vars(notif).items() if name.endswith("_ID") and isinstance(value, str))
PER_DEVICE_IDS = [
    *(notification_id(key) for key in GPU_KEYS),
    *(notif._credits_on_cpu_notification_id(key) for key in GPU_KEYS),
    *(notif.node_notification_id(NODE_ID, kind) for kind in (*notif.NODE_CARD_KINDS, notif.NODE_UNCONFIRMED)),
]
SESSION_ONLY_FIXED_IDS = {"media_mount_unhealthy", "library_health_check_failed", "results_versions"}

BUILDERS = sorted(name for name in vars(notif) if name.startswith("_build_"))


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(notif, "_FAILING_SOURCES", set())
    notif.reset_session()
    yield
    notif.reset_session()


class TestCardIds:
    @pytest.mark.parametrize("card_id", [*FIXED_IDS, *PER_DEVICE_IDS])
    def test_every_id_a_card_can_have_is_known(self, card_id):
        """The dismiss routes answer "Unknown notification" for any other id, and the card stays in the bell."""
        assert is_known_notification_id(card_id)

    @pytest.mark.parametrize(
        "card_id",
        [
            "",
            "nope",
            "nvidia_driver_missing\n",
            "credits_on_cpu_a b",
            "credits_on_cpu_<b>",
            "credits_on_cpu_" + "a" * 128,
            "gpu_keeps_failing_../../x",
            f"node:{NODE_ID}:ready",
            "node:../../x:offline",
        ],
    )
    def test_any_other_id_is_not(self, card_id):
        assert not is_known_notification_id(card_id)

    @pytest.mark.parametrize("card_id", [*FIXED_IDS, *PER_DEVICE_IDS])
    def test_the_card_says_whether_it_can_be_hidden_for_good(self, monkeypatch, card_id):
        session_only = card_id in SESSION_ONLY_FIXED_IDS or card_id in PER_DEVICE_IDS
        monkeypatch.setattr(notif, "_notification_sources", lambda: [{"id": card_id}])

        assert build_active_notifications() == [{"id": card_id, "permanent_dismissable": not session_only}]
        # A dismissal an older version stored for good hides only a card that can be hidden for good.
        assert bool(build_active_notifications(dismissed_permanent=[card_id])) is session_only


class TestAFailingSource:
    @pytest.fixture
    def one_card_per_builder(self, monkeypatch):
        for name in BUILDERS:
            # A builder named in the plural returns a list of cards.
            built = [{"id": name}] if name.endswith("_notifications") else {"id": name}
            monkeypatch.setattr(notif, name, lambda built=built: built)

    @pytest.mark.parametrize("failing", BUILDERS)
    def test_every_other_sources_card_still_shows(self, one_card_per_builder, monkeypatch, failing):
        def fail():
            raise RuntimeError("boom")

        monkeypatch.setattr(notif, failing, fail)

        assert sorted(card["id"] for card in build_active_notifications()) == [b for b in BUILDERS if b != failing]

    def test_warns_when_it_starts_failing_and_not_on_every_poll(self, one_card_per_builder, monkeypatch):
        def fail():
            raise RuntimeError("no such folder")

        def works():
            return None

        lines: list[tuple[str, str]] = []
        sink = logger.add(lambda m: lines.append((m.record["level"].name, m.record["message"])), level="DEBUG")
        try:
            for builder in (fail, fail, works, fail):
                monkeypatch.setattr(notif, "_build_unhealthy_media_mounts_notification", builder)
                build_active_notifications()
        finally:
            logger.remove(sink)

        message = (
            "Couldn't load the notification about the media folders: RuntimeError: no such folder. "
            "The other notifications still show."
        )
        assert [line for line in lines if line[1] == message] == [
            ("WARNING", message),
            ("DEBUG", message),
            ("WARNING", message),
        ]


def test_the_settings_upgrade_card_shows_notes_and_the_backup_path_as_text(tmp_path, monkeypatch):
    folder = tmp_path / "a<i>b"
    folder.mkdir()
    backup = folder / "settings.json.pre-v25.bak"
    backup.write_text("{}")
    notice = {"from": 25, "to": 26, "backup": str(backup), "notes": ["Files under <1 MB & others"]}
    monkeypatch.setattr(
        "media_preview_generator.web.settings_manager.get_settings_manager",
        lambda: SimpleNamespace(
            get=lambda key, default=None: notice if key == "_pending_migration_notice" else default
        ),
    )

    body = notif._build_schema_migration_notification()["body_html"]

    assert "<li>Files under &lt;1 MB &amp; others</li>" in body
    assert "a&lt;i&gt;b" in body and "<i>" not in body
