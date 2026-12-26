"""The inspect module's capability cache, and the time limit on a check a page waits for."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers import inspect
from media_preview_generator.markers.publishers.base import Capability, CapabilityReport
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import server_config
from tests.markers.inspect_helpers import PATH, _plex_markers, _registry, factory, store  # noqa: F401 - fixtures


@pytest.fixture
def clock(monkeypatch):
    now = [1_000.0]
    monkeypatch.setattr(inspect, "_CAPABILITY_CACHE", inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0]))
    return now


def test_status_capability_is_reused_for_60_seconds(factory, clock):
    cfg = server_config("jf", ServerType.JELLYFIN)
    server = MagicMock()
    first = inspect.server_status_payload(server, cfg)["capability"]
    clock[0] += 59.9
    assert inspect.server_status_payload(server, cfg)["capability"] == first
    assert len(factory.calls) == 1
    clock[0] += 0.2
    inspect.server_status_payload(server, cfg)
    assert len(factory.calls) == 2


def test_cached_capability_is_a_copy(factory, clock):
    cfg = server_config("plex", ServerType.PLEX)
    factory.reports[ServerType.PLEX] = CapabilityReport(
        Capability.READY, "ok", {"plex_version": "1", "plex_pass": True}
    )
    for _ in range(2):  # a miss, then a hit: neither answer may change what the cache holds
        inspect.server_status_payload(MagicMock(), cfg)["capability"]["details"]["plex_version"] = "changed"
    assert inspect.server_status_payload(MagicMock(), cfg)["capability"]["details"]["plex_version"] == "1"
    assert len(factory.calls) == 1


def test_saved_server_settings_miss_the_cache(factory, clock):
    cfg = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=False))
    inspect.server_status_payload(MagicMock(), cfg)
    saved = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True))
    inspect.server_status_payload(MagicMock(), saved)
    moved = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True))
    moved.output["plex_config_folder"] = "/elsewhere"
    inspect.server_status_payload(MagicMock(), moved)
    assert len(factory.calls) == 3
    inspect.server_status_payload(MagicMock(), moved)
    assert len(factory.calls) == 3


def test_cache_is_per_server_and_separate_for_status_and_inspector(store, factory, clock):
    plex, jf = server_config("plex", ServerType.PLEX), server_config("jf", ServerType.JELLYFIN)
    registry = _registry(plex, jf)
    inspect.item_payload(PATH, registry=registry, store=store)
    inspect.item_payload(PATH, registry=registry, store=store)
    assert [c["config"].id for c in factory.calls] == ["plex", "jf"]
    # The Edit tab checks as if on, the Inspector with the stored settings: never each other's answer.
    inspect.server_status_payload(registry.get("plex"), plex)
    assert [(c["config"].id, "settings" in c) for c in factory.calls] == [
        ("plex", False),
        ("jf", False),
        ("plex", True),
    ]
    clock[0] += 61
    inspect.item_payload(PATH, registry=registry, store=store)
    assert len(factory.calls) == 5


def test_concurrent_requests_check_a_server_once(monkeypatch, clock):
    calls = []

    def slow_factory(server, config, **kwargs):
        pub = MagicMock()

        def capability():
            calls.append(config.id)
            time.sleep(0.05)
            return CapabilityReport(Capability.READY, "ok")

        pub.capability.side_effect = capability
        return pub

    monkeypatch.setattr(inspect, "publisher_for", slow_factory)
    cfg = server_config("jf", ServerType.JELLYFIN)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(inspect.server_status_payload(MagicMock(), cfg)["capability"]))
        for _ in range(5)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls == ["jf"]
    assert len(results) == 5 and all(r["state"] == "ready" for r in results)


def test_clear_capability_cache(factory):
    cfg = server_config("jf", ServerType.JELLYFIN)
    inspect.server_status_payload(MagicMock(), cfg)
    inspect.clear_capability_cache()
    inspect.server_status_payload(MagicMock(), cfg)
    assert len(factory.calls) == 2


def test_clear_forgets_entries_and_locks():
    cache = inspect.CapabilityCache(clock=lambda: 0.0)
    configs = [server_config(sid, ServerType.JELLYFIN) for sid in ("a", "b")]
    for cfg in configs:
        cache.get(cfg, "status", lambda: "ready")
    assert set(cache._locks) == {("a", "status"), ("b", "status")}
    cache.clear()
    # The private dict is read because get() can't show that a dropped key's lock is gone too, only leaked memory would.
    assert cache._locks == {}
    assert [cache.get(cfg, "status", lambda: "again") for cfg in configs] == ["again", "again"]


def test_fingerprint_change_computes_that_key_again():
    cache = inspect.CapabilityCache(clock=lambda: 0.0)
    before = server_config("a", ServerType.JELLYFIN, markers={"enabled": False, "library_ids": None})
    after = server_config("a", ServerType.JELLYFIN, markers={"enabled": True, "library_ids": None})
    other = server_config("b", ServerType.JELLYFIN)
    cache.get(before, "status", lambda: "old")
    cache.get(other, "status", lambda: "other")
    assert cache.get(after, "status", lambda: "new") == "new"
    assert cache.get(after, "status", lambda: "unused") == "new"
    assert cache.get(other, "status", lambda: "unused") == "other"  # other keys keep theirs


class TestAUiCheckIsBounded:
    """A Servers-page or Inspector load must not wait a job's lock budget.

    ``capability()`` spends ``plex_db.locks.BUSY_TIMEOUT_S`` twice (the lock probe, then the read-only checks), and a
    not-ready answer is cached only ``NOT_READY_TTL_S``, so an unhealthy Plex re-probed on nearly every load.
    """

    def test_the_edit_tab_check_gives_plex_the_ui_deadline(self, factory):
        inspect.server_status_payload(
            MagicMock(), server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True))
        )
        assert factory.calls[0]["db_timeout_s"] == inspect.UI_DB_WAIT_S

    def test_the_inspectors_state_check_gives_plex_the_ui_deadline_too(self, factory):
        cfg = server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True))
        inspect._checked_state(MagicMock(), cfg)
        assert factory.calls[0]["db_timeout_s"] == inspect.UI_DB_WAIT_S

    def test_it_is_shorter_than_a_jobs_budget(self):
        from media_preview_generator.plex_db import locks

        assert 0 < inspect.UI_DB_WAIT_S < locks.BUSY_TIMEOUT_S

    def test_a_second_load_is_served_the_stale_answer_rather_than_queueing(self):
        """The queueing this fixes: 8 gunicorn threads all waiting on one slow server's check."""

        now = [0.0]
        cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0], lock_wait_s=0.05)
        cfg = server_config("plex", ServerType.PLEX)
        cache.get(cfg, "status", lambda: "ready")
        now[0] = 100.0  # the entry is long past its TTL, so a second caller would normally recompute

        in_check, release = threading.Event(), threading.Event()

        def slow():
            in_check.set()
            release.wait(5)
            return "fresh"

        first = threading.Thread(target=lambda: cache.get(cfg, "status", slow))
        first.start()
        assert in_check.wait(5)
        computed = []

        def second():
            computed.append("ran")
            return "second"

        assert cache.get(cfg, "status", second) == "ready"  # the stale answer, not a queued 30 s wait
        assert computed == [], "a caller that gave up on the lock must not start its own check"
        release.set()
        first.join(5)
        assert cache.get(cfg, "status", lambda: "unused") == "fresh"

    def test_a_check_that_raises_still_releases_the_lock(self):
        """Both call sites let the exception out of ``get``, so a server whose check throws hits this on every
        load. A lost release would wedge that server's key: later callers wait ``lock_wait_s`` and get a stale
        answer, and a server never checked before would block on the retry acquire forever."""
        cache = inspect.CapabilityCache(clock=lambda: 0.0, lock_wait_s=0.05)
        cfg = server_config("plex", ServerType.PLEX)  # unchanged config: the saved-since branch never runs

        def boom():
            raise RuntimeError("Plex is down")

        with pytest.raises(RuntimeError):
            cache.get(cfg, "status", boom)

        # In a thread: a key never checked waits for its lock without a timeout, so a lost release would hang here.
        answers = []
        retry = threading.Thread(target=lambda: answers.append(cache.get(cfg, "status", lambda: "ready")), daemon=True)
        retry.start()
        retry.join(5)
        assert answers == ["ready"]

    def test_a_server_never_checked_still_waits_for_the_check(self):
        """There is nothing stale to serve, so the alternative would be an answer invented out of nothing."""

        cache = inspect.CapabilityCache(clock=lambda: 0.0, lock_wait_s=0.05)
        cfg = server_config("plex", ServerType.PLEX)
        in_check, release = threading.Event(), threading.Event()

        def slow():
            in_check.set()
            release.wait(5)
            return "ready"

        first = threading.Thread(target=lambda: cache.get(cfg, "status", slow))
        first.start()
        assert in_check.wait(5)
        answers = []
        second = threading.Thread(target=lambda: answers.append(cache.get(cfg, "status", lambda: "unused")))
        second.start()
        second.join(0.3)
        assert second.is_alive(), "with nothing cached the second caller has to wait"
        release.set()
        first.join(5)
        second.join(5)
        assert answers == ["ready"]

    def test_a_saved_server_is_checked_again_rather_than_served_its_old_answer(self):
        """The fingerprint is the whole point: the stale answer describes settings the user has just changed."""

        now = [0.0]
        cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0], lock_wait_s=0.05)
        before = server_config("plex", ServerType.PLEX, markers={"enabled": False, "library_ids": None})
        after = server_config("plex", ServerType.PLEX, markers={"enabled": True, "library_ids": None})
        cache.get(before, "status", lambda: "old")
        now[0] = 100.0  # past the TTL, so the first caller really runs a check
        in_check, release = threading.Event(), threading.Event()

        def slow():
            in_check.set()
            release.wait(5)
            return "ready"

        first = threading.Thread(target=lambda: cache.get(before, "status", slow))
        first.start()
        assert in_check.wait(5)
        answers = []
        second = threading.Thread(target=lambda: answers.append(cache.get(after, "status", lambda: "new")))
        second.start()
        second.join(0.3)
        assert second.is_alive(), "a saved server must not be served the answer from before the save"
        release.set()
        first.join(5)
        second.join(5)
        assert answers == ["new"]


def test_failed_check_after_a_save_still_evicts_the_old_answer_and_lock():
    cache = inspect.CapabilityCache(clock=lambda: 0.0)
    before = server_config("a", ServerType.JELLYFIN, markers={"enabled": False, "library_ids": None})
    after = server_config("a", ServerType.JELLYFIN, markers={"enabled": True, "library_ids": None})
    cache.get(before, "status", lambda: "old")

    def failing():
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        cache.get(after, "status", failing)
    # Saving the old settings back must check again, not revive the answer from before the save.
    assert cache.get(before, "status", lambda: "fresh") == "fresh"


@pytest.mark.parametrize(
    ("variant", "ready", "problem"),
    [
        (
            "status",
            {"state": "ready", "message": "", "details": {}},
            {"state": "needs_plugin", "message": "", "details": {}},
        ),
        ("inspector", "ready", "unreachable"),
    ],
)
def test_answers_other_than_ready_are_reused_for_5_seconds_only(variant, ready, problem):
    now = [0.0]
    cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0])
    cfg, other = server_config("jf", ServerType.JELLYFIN), server_config("jf2", ServerType.JELLYFIN)
    computed = []

    def compute(answer):
        def run():
            computed.append(answer)
            return answer

        return run

    cache.get(cfg, variant, compute(problem))
    cache.get(other, variant, compute(ready))
    now[0] = 4.9
    assert cache.get(cfg, variant, compute(ready)) == problem
    now[0] = 5.1
    assert cache.get(cfg, variant, compute(ready)) == ready  # Jellyfin is back after its restart
    assert cache.get(other, variant, compute(problem)) == ready  # a ready answer still lasts 60 s
    now[0] = 59.0
    assert cache.get(cfg, variant, compute(problem)) == ready
    assert computed == [problem, ready, ready]


def test_a_ready_status_with_a_warning_is_reused_for_5_seconds_only():
    now = [0.0]
    cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0])
    cfg = server_config("plex", ServerType.PLEX)
    unchecked = {"state": "ready", "message": "", "details": {"plex_pass": None}, "warning": "Plex Pass unchecked"}
    checked = {"state": "ready", "message": "", "details": {"plex_pass": True}, "warning": ""}
    cache.get(cfg, "status", lambda: unchecked)
    now[0] = 4.9
    assert cache.get(cfg, "status", lambda: checked) == unchecked
    now[0] = 5.1
    assert cache.get(cfg, "status", lambda: checked) == checked  # Plex is back after its restart
    now[0] = 60.0
    assert cache.get(cfg, "status", lambda: unchecked) == checked


def test_forget_capability_drops_one_servers_answers():
    now = [0.0]
    cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: now[0])
    jf, plex = server_config("jf", ServerType.JELLYFIN), server_config("plex", ServerType.PLEX)
    for cfg in (jf, plex):
        for variant in ("status", "inspector"):
            cache.get(cfg, variant, lambda: "ready")
    cache.forget("jf")
    for variant in ("status", "inspector"):
        assert cache.get(jf, variant, lambda: "needs_plugin") == "needs_plugin"
        assert cache.get(plex, variant, lambda: "unused") == "ready"


@pytest.mark.parametrize("how", ["forget", "clear"])
def test_a_check_running_when_its_server_is_forgotten_doesnt_store_its_answer(how):
    # A check against a node's old address came back after its address changed (``forget_node_capability``): its
    # answer was served for up to a minute.
    cache = inspect.CapabilityCache(ttl_s=60.0, clock=lambda: 0.0)
    cfg = server_config("plex", ServerType.PLEX)

    def old_address_check():
        cache.forget("plex") if how == "forget" else cache.clear()
        return "ready"

    assert cache.get(cfg, "status", old_address_check) == "ready"
    assert cache.get(cfg, "status", lambda: "agent_unavailable") == "agent_unavailable"
    assert cache.get(cfg, "status", lambda: "unused") == "agent_unavailable"


def test_forget_capability_uses_the_shared_cache(factory):
    cfg = server_config("jf", ServerType.JELLYFIN)
    inspect.server_status_payload(MagicMock(), cfg)
    inspect.server_status_payload(MagicMock(), cfg)
    inspect.forget_capability("other")
    inspect.server_status_payload(MagicMock(), cfg)
    assert len(factory.calls) == 1
    inspect.forget_capability("jf")
    inspect.server_status_payload(MagicMock(), cfg)
    assert len(factory.calls) == 2
