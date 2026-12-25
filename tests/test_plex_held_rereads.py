"""Held Plex re-reads: the durable list and the flush that sends them once Plex's window opens."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.processing import plex_held_rereads as held


@pytest.fixture(autouse=True)
def _config_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))


def _hold(server_id="plex-1", path="/media/a.mkv", **kwargs):
    fields = {"item_id": "42", "library_id": "1"}
    held.hold(server_id, path, **{**fields, **kwargs})


def test_hold_round_trips_every_field_through_the_file():
    _hold()
    [entry] = held.entries()
    assert (entry.server_id, entry.canonical_path, entry.item_id, entry.library_id) == (
        "plex-1",
        "/media/a.mkv",
        "42",
        "1",
    )
    assert entry.held_at > 0


def test_missing_optional_fields_round_trip_as_none():
    _hold(item_id=None, library_id=None)
    [entry] = held.entries()
    assert (entry.item_id, entry.library_id) == (None, None)


def test_a_request_held_by_an_older_version_still_reads(tmp_path):
    """Before #414 a held request also carried the Plex note's reminder; those fields are ignored now."""
    import json
    import sqlite3

    old = {"item_id": "42", "library_id": "1", "output_paths": ["/o.bif"], "token": "t", "source_fingerprint": [1]}
    with sqlite3.connect(tmp_path / "plex_held_rereads.db") as conn:
        conn.execute(held._SCHEMA)
        conn.execute("INSERT INTO held VALUES ('plex-1', '/media/a.mkv', ?, 1.0)", (json.dumps(old),))

    [entry] = held.entries()
    assert (entry.canonical_path, entry.item_id, entry.library_id) == ("/media/a.mkv", "42", "1")
    assert held.is_held("plex-1", "/media/a.mkv")


def test_hold_replaces_the_earlier_request_for_the_same_file():
    _hold(item_id="1")
    _hold(item_id="2")
    assert [e.item_id for e in held.entries()] == ["2"]


def test_is_held_is_per_server_and_file(tmp_path):
    _hold("plex-1", "/media/a.mkv")
    assert held.is_held("plex-1", "/media/a.mkv")
    assert not held.is_held("plex-2", "/media/a.mkv")
    assert not held.is_held("plex-1", "/media/b.mkv")
    held.release("plex-1", "/media/a.mkv")
    assert not held.is_held("plex-1", "/media/a.mkv")


def test_an_unreadable_list_holds_nothing(tmp_path):
    (tmp_path / "plex_held_rereads.db").write_text("not a database")
    assert not held.is_held("plex-1", "/media/a.mkv")


def test_release_forgets_only_that_file_and_ignores_unknown_ones():
    _hold(path="/media/a.mkv")
    _hold(path="/media/b.mkv")
    held.release("plex-1", "/media/a.mkv")
    held.release("plex-1", "/media/never-held.mkv")
    assert held.held_paths("plex-1") == {"/media/b.mkv"}


def test_entries_and_held_paths_are_per_server():
    _hold("plex-1", "/media/a.mkv")
    _hold("plex-2", "/media/b.mkv")
    assert held.held_paths("plex-1") == {"/media/a.mkv"}
    assert {e.server_id for e in held.entries()} == {"plex-1", "plex-2"}
    assert [e.server_id for e in held.entries("plex-2")] == ["plex-2"]


def test_held_requests_survive_reopening_the_database(tmp_path):
    _hold()
    assert (tmp_path / "plex_held_rereads.db").exists()
    assert held.held_paths("plex-1") == {"/media/a.mkv"}


def test_an_unreadable_file_counts_as_empty(tmp_path):
    (tmp_path / "plex_held_rereads.db").write_text("not a database")
    assert held.entries() == []


def _flush_with(monkeypatch, *, servers, hold_answers, slots, queued=(), run=held.flush_held_rereads, offline=()):
    """Run the flush (or ``run``) with a registry of ``servers`` ({id: enabled}) and per-server should_hold answers."""
    from media_preview_generator.servers import ServerType

    live = {sid: SimpleNamespace(id=sid, name=f"Plex {sid}") for sid in servers}
    registry = MagicMock()
    registry.get.side_effect = live.get
    registry.configs.return_value = [
        SimpleNamespace(id=sid, enabled=enabled, type=ServerType.PLEX) for sid, enabled in servers.items()
    ]
    enqueue = MagicMock(return_value=True)
    monkeypatch.setattr(held, "read_settings", lambda server, **_k: None if server.id in offline else object())
    monkeypatch.setattr("media_preview_generator.servers.ServerRegistry.from_settings", lambda _raw: registry)
    monkeypatch.setattr(
        "media_preview_generator.web.settings_manager.get_settings_manager",
        lambda: SimpleNamespace(get=lambda _key: []),
    )
    monkeypatch.setattr("media_preview_generator.processing.plex_refresh.enqueue_plex_refresh", enqueue)
    monkeypatch.setattr("media_preview_generator.processing.plex_refresh.free_plex_refresh_slots", lambda: slots)
    monkeypatch.setattr(
        "media_preview_generator.processing.plex_refresh.is_plex_refresh_queued",
        lambda server_id, path: (server_id, path) in queued,
    )
    monkeypatch.setattr(held, "should_hold", lambda server, _library: hold_answers[server.id])
    run()
    return enqueue


def test_flush_sends_only_servers_whose_hold_no_longer_applies(monkeypatch):
    _hold("plex-1", "/media/a.mkv")
    _hold("plex-2", "/media/b.mkv")

    enqueue = _flush_with(
        monkeypatch,
        servers={"plex-1": True, "plex-2": True},
        hold_answers={"plex-1": False, "plex-2": True},
        slots=100,
    )

    enqueue.assert_called_once()
    args, kwargs = enqueue.call_args
    assert (args[0].id, args[1], args[2]) == ("plex-1", "/media/a.mkv", "42")
    assert kwargs == {"library_id": "1"}
    # The worker releases an entry once Plex answers, so the flush leaves both in place.
    assert held.held_paths("plex-2") == {"/media/b.mkv"}
    assert held.held_paths("plex-1") == {"/media/a.mkv"}


def test_flush_sends_no_more_than_the_queue_has_room_for(monkeypatch):
    for name in "abc":
        _hold(path=f"/media/{name}.mkv")
    enqueue = _flush_with(monkeypatch, servers={"plex-1": True}, hold_answers={"plex-1": False}, slots=34)
    assert enqueue.call_count == 2
    assert len(held.entries()) == 3


def test_flush_sends_nothing_when_the_queue_is_full(monkeypatch):
    # More files than the headroom: a negative room used as a slice would still send some of them.
    for i in range(40):
        _hold(path=f"/media/{i}.mkv")
    enqueue = _flush_with(monkeypatch, servers={"plex-1": True}, hold_answers={"plex-1": False}, slots=0)
    enqueue.assert_not_called()


def test_flush_shares_the_queues_room_between_servers(monkeypatch):
    for server_id in ("plex-1", "plex-2"):
        _hold(server_id, "/media/a.mkv")
        _hold(server_id, "/media/b.mkv")
    enqueue = _flush_with(
        monkeypatch,
        servers={"plex-1": True, "plex-2": True},
        hold_answers={"plex-1": False, "plex-2": False},
        slots=35,
    )
    assert enqueue.call_count == 3


def test_flush_leaves_headroom_in_the_queue(monkeypatch):
    _hold()
    enqueue = _flush_with(monkeypatch, servers={"plex-1": True}, hold_answers={"plex-1": False}, slots=32)
    enqueue.assert_not_called()


def test_flush_skips_files_already_queued_so_a_newer_token_is_not_overwritten(monkeypatch):
    _hold(path="/media/a.mkv")
    _hold(path="/media/b.mkv")
    enqueue = _flush_with(
        monkeypatch,
        servers={"plex-1": True},
        hold_answers={"plex-1": False},
        slots=100,
        queued={("plex-1", "/media/a.mkv")},
    )
    assert [call.args[1] for call in enqueue.call_args_list] == ["/media/b.mkv"]


def test_flush_drops_requests_for_servers_that_are_gone_or_disabled(monkeypatch):
    _hold("gone", "/media/a.mkv")
    _hold("off", "/media/b.mkv")
    _hold("plex-1", "/media/c.mkv")
    enqueue = _flush_with(
        monkeypatch, servers={"off": False, "plex-1": True}, hold_answers={"off": False, "plex-1": True}, slots=100
    )
    enqueue.assert_not_called()
    assert held.held_paths("gone") == set()
    assert held.held_paths("off") == set()
    assert held.held_paths("plex-1") == {"/media/c.mkv"}


def test_flush_reads_settings_of_every_enabled_plex_server_even_with_nothing_held(monkeypatch):
    from media_preview_generator.servers import ServerType

    configs = [
        SimpleNamespace(id="plex-1", enabled=True, type=ServerType.PLEX),
        SimpleNamespace(id="plex-off", enabled=False, type=ServerType.PLEX),
        SimpleNamespace(id="jelly-1", enabled=True, type=ServerType.JELLYFIN),
        SimpleNamespace(id="plex-2", enabled=True, type=ServerType.PLEX),
    ]
    registry = MagicMock()
    registry.configs.return_value = configs
    registry.get.side_effect = lambda sid: SimpleNamespace(id=sid, name=sid)
    read = MagicMock()
    monkeypatch.setattr("media_preview_generator.servers.ServerRegistry.from_settings", lambda _raw: registry)
    monkeypatch.setattr(
        "media_preview_generator.web.settings_manager.get_settings_manager",
        lambda: SimpleNamespace(get=lambda _key: []),
    )
    monkeypatch.setattr(held, "read_settings", read)

    held.flush_held_rereads()

    assert [call.args[0].id for call in read.call_args_list] == ["plex-1", "plex-2"]
    assert all(call.kwargs == {"fresh": True} for call in read.call_args_list)


def test_a_drained_queue_sends_due_files_without_asking_plex_for_its_settings_again(monkeypatch):
    _hold("plex-1", "/media/a.mkv")
    _hold("plex-2", "/media/b.mkv")
    _hold("offline", "/media/c.mkv")
    read = MagicMock()

    def run():
        monkeypatch.setattr(held, "read_settings", read)
        held.send_due_rereads({"plex-1", "plex-2"})

    # No answer for "offline": asking whether it holds files would contact a Plex that isn't answering.
    enqueue = _flush_with(
        monkeypatch,
        servers={"plex-1": True, "plex-2": True, "offline": True},
        hold_answers={"plex-1": False, "plex-2": True},
        slots=100,
        run=run,
    )
    assert [call.args[1] for call in enqueue.call_args_list] == ["/media/a.mkv"]
    assert held.held_paths("offline") == {"/media/c.mkv"}
    read.assert_not_called()


def test_a_drained_queue_with_nothing_held_reads_no_settings(monkeypatch):
    load = MagicMock()
    monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", load)
    held.send_due_rereads({"plex-1"})
    load.assert_not_called()


def test_flush_keeps_an_offline_servers_files_and_still_sends_the_others(monkeypatch, loguru_caplog):
    for n in range(100):
        _hold("offline", f"/media/{n}.mkv")
    _hold("plex-1", "/media/a.mkv")
    enqueue = _flush_with(
        monkeypatch,
        servers={"offline": True, "plex-1": True},
        hold_answers={"offline": False, "plex-1": False},
        slots=128,
        offline={"offline"},
    )
    assert [call.args[1] for call in enqueue.call_args_list] == ["/media/a.mkv"]
    assert len(held.entries("offline")) == 100
    assert any("Plex offline" in r.getMessage() and "100" in r.getMessage() for r in loguru_caplog.records)


def test_flush_checks_the_window_once_per_library(monkeypatch):
    for n in range(5):
        held.hold("plex-1", f"/media/{n}.mkv", item_id=str(n), library_id=str(n % 2))
    checked = []

    def run():
        monkeypatch.setattr(held, "should_hold", lambda server, library_id: checked.append(library_id) or True)
        held.flush_held_rereads()

    _flush_with(monkeypatch, servers={"plex-1": True}, hold_answers={}, slots=100, run=run)
    assert sorted(checked) == ["0", "1"]


@pytest.mark.parametrize("path", ["/media/a.mkv", "/media/\udce9.mkv"], ids=["disk-full", "name-not-utf8"])
def test_a_list_that_cant_be_written_is_logged_not_raised(monkeypatch, loguru_caplog, path):
    """A failed write must not fail the file's job or end the queue's worker."""
    if path == "/media/a.mkv":
        monkeypatch.setattr(
            held.sqlite3, "connect", MagicMock(side_effect=held.sqlite3.OperationalError("disk is full"))
        )
    held.hold("plex-1", path, item_id="1", library_id="1")
    assert held.release("plex-1", path) is False
    assert len([r for r in loguru_caplog.records if r.levelname == "WARNING"]) == 2
