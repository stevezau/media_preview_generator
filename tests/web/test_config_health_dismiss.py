"""Probe-level advisories + dismissing them.

Two things are pinned here:

1. ``fuse.shfs`` (Unraid user shares) produces an *Unraid-specific* advisory,
   not the "network filesystem" one — it is local storage, and telling an
   Unraid user otherwise is both wrong and the most common false alarm this
   check can raise. ``fuse.mergerfs`` (a local union) raises nothing at all.

2. The advisories are opinions, not errors — the app works. A user who has read
   one and decided their setup is fine can dismiss it forever. The *blocking*
   condition (``writable=False``) is deliberately NOT dismissible: nothing saves
   until it's fixed, so hiding it would hide the reason the app looks broken.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

from media_preview_generator.web.config_health import (
    filter_dismissed_warnings,
    probe_config_health,
)

SHARED_FLASK_APP = "api_token"


@pytest.fixture()
def app(shared_flask_app):
    return shared_flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


def _headers():
    return {"Authorization": "Bearer test-token-12345678"}


class TestUnraidAdvisory:
    def test_shfs_warns_as_an_unraid_share_not_a_network_share(self, tmp_path):
        with patch(
            "media_preview_generator.web.config_health.mount_type_and_read_only",
            return_value=("fuse.shfs", False),
        ):
            health = probe_config_health(str(tmp_path))

        kinds = [w["kind"] for w in health["warnings"]]
        assert "unraid_share" in kinds
        assert "network_fs" not in kinds, "Unraid user shares are local — not a network share"
        assert health["fs_advisory"] == "unraid_share"

    def test_the_unraid_message_names_the_actual_fix(self, tmp_path):
        with patch(
            "media_preview_generator.web.config_health.mount_type_and_read_only",
            return_value=("fuse.shfs", False),
        ):
            health = probe_config_health(str(tmp_path))
        msg = next(w["message"] for w in health["warnings"] if w["kind"] == "unraid_share")
        assert "/mnt/cache" in msg  # actionable
        assert "network share" not in msg.replace("not a network share", "")  # not mislabelled

    def test_mergerfs_raises_no_advisory_at_all(self, tmp_path):
        with patch(
            "media_preview_generator.web.config_health.mount_type_and_read_only",
            return_value=("fuse.mergerfs", False),
        ):
            health = probe_config_health(str(tmp_path))
        assert health["warnings"] == []
        assert health["fs_advisory"] is None


class TestFilterDismissedWarnings:
    def test_keeps_warnings_that_were_never_dismissed(self):
        warnings = [{"kind": "unraid_share", "message": "m"}, {"kind": "low_space", "message": "m"}]
        assert filter_dismissed_warnings(warnings, []) == warnings

    def test_drops_a_dismissed_kind(self):
        warnings = [{"kind": "unraid_share", "message": "m"}, {"kind": "low_space", "message": "m"}]
        kept = filter_dismissed_warnings(warnings, ["unraid_share"])
        assert [w["kind"] for w in kept] == ["low_space"]

    def test_tolerates_a_mangled_dismissal_value(self):
        # settings.json is user-editable; a hand-mangled value must not 500.
        warnings = [{"kind": "unraid_share", "message": "m"}]
        assert filter_dismissed_warnings(warnings, None) == warnings
        assert filter_dismissed_warnings(warnings, "unraid_share") == warnings


class TestDismissEndpoint:
    def test_dismissing_a_kind_hides_it_from_the_banner(self, client):
        with patch(
            "media_preview_generator.web.config_health.mount_type_and_read_only",
            return_value=("fuse.shfs", False),
        ):
            before = client.get("/api/system/config-health", headers=_headers()).get_json()
            assert any(w["kind"] == "unraid_share" for w in before["config"]["warnings"])

            resp = client.post(
                "/api/system/config-health/dismiss",
                json={"kind": "unraid_share"},
                headers=_headers(),
            )
            assert resp.status_code == 200

            after = client.get("/api/system/config-health", headers=_headers()).get_json()

        assert not any(w["kind"] == "unraid_share" for w in after["config"]["warnings"]), (
            "a dismissed advisory came back"
        )

    @pytest.mark.parametrize("kind", ["network_fs", "unraid_share", "low_space"])
    def test_every_dismissible_kind_round_trips(self, client, kind):
        """All three advisories must persist a dismissal, not just the Unraid one."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        resp = client.post("/api/system/config-health/dismiss", json={"kind": kind}, headers=_headers())
        assert resp.status_code == 200
        assert kind in get_settings_manager().get("dismissed_config_warnings", [])

    def test_the_list_is_read_and_written_under_the_settings_lock(self, client, monkeypatch):
        """Without it, a dismissal saved between the read and the write is lost."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        settings = get_settings_manager()
        held: list[bool] = []

        def another_thread_can_take_the_lock() -> bool:
            taken: list[bool] = []

            def attempt() -> None:
                taken.append(settings._lock.acquire(blocking=False))
                if taken[0]:
                    settings._lock.release()

            thread = threading.Thread(target=attempt)
            thread.start()
            thread.join()
            return taken[0]

        real_get, real_set = settings.get, settings.set

        def get(key, default=None):
            if key == "dismissed_config_warnings":
                held.append(not another_thread_can_take_the_lock())
            return real_get(key, default)

        def set_(key, value):
            held.append(not another_thread_can_take_the_lock())
            real_set(key, value)

        monkeypatch.setattr(settings, "get", get)
        monkeypatch.setattr(settings, "set", set_)

        resp = client.post("/api/system/config-health/dismiss", json={"kind": "low_space"}, headers=_headers())

        assert resp.status_code == 200
        assert held == [True, True]

    def test_dismissing_is_idempotent(self, client):
        for _ in range(2):
            client.post(
                "/api/system/config-health/dismiss",
                json={"kind": "unraid_share"},
                headers=_headers(),
            )
        from media_preview_generator.web.settings_manager import get_settings_manager

        assert get_settings_manager().get("dismissed_config_warnings", []).count("unraid_share") == 1

    @pytest.mark.parametrize(
        "body",
        [
            {"kind": "not_a_thing"},
            # writable=False isn't an advisory — hiding it would hide the reason
            # nothing saves.
            {"kind": "not_writable"},
            {"kind": "read_only_mount"},
            # Unhashable / wrong-typed values must 400, never 500: ``x in
            # frozenset`` raises TypeError on a list/dict, and this route is
            # reachable unauthenticated before setup.
            {"kind": ["network_fs"]},
            {"kind": {"a": 1}},
            {"kind": 123},
            {"kind": None},
            {},
        ],
    )
    def test_bad_kind_is_rejected_with_400_never_500(self, client, body):
        resp = client.post("/api/system/config-health/dismiss", json=body, headers=_headers())
        assert resp.status_code == 400, f"expected 400 for {body!r}, got {resp.status_code}"

    def test_dismissals_can_never_hide_the_blocking_writable_error(self, client, app, tmp_path):
        """The invariant: even with every advisory dismissed, an unwritable
        /config still reports writable=False with its detail + hint.

        True today by construction (advisories are only built when writable),
        but a refactor that moved the blocker into ``warnings`` would otherwise
        pass the whole suite. The folder sits under a regular file, so it is
        unwritable for root too.
        """
        for kind in ("network_fs", "unraid_share", "low_space"):
            client.post("/api/system/config-health/dismiss", json={"kind": kind}, headers=_headers())

        blocker = tmp_path / "blocker"
        blocker.write_text("not a directory")
        app.config["CONFIG_DIR"] = str(blocker / "config")

        payload = client.get("/api/system/config-health", headers=_headers()).get_json()

        assert payload["config"]["writable"] is False
        assert payload["config"]["detail"]
        assert payload["config"]["hint"]
