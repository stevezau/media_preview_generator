"""Tests for the Job-at-batch-open + early partial-scan webhook flow.

When a Sonarr/Radarr webhook arrives, the app now:

1. Creates a Job immediately (state = PENDING) so logs have somewhere to land.
2. Fires a path-only ``trigger_refresh`` on each owning server on a daemon
   thread, with the Job ID in scope so the log lines attribute to the Job.
3. Lets the existing 60s debounce timer carry on as today — when it fires,
   ``_execute_webhook_job`` looks up the pre-existing Job rather than
   creating a new one.

These tests pin the contract for that flow: Job timing, per-path scans on
batch merge, dedup-skip not creating a Job, and the helper's call shape.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.servers.registry import saved_server_configs

pytest_plugins = ["tests.helpers.webhook_fixtures"]
pytestmark = pytest.mark.usefixtures("clean_webhook_state", "previews_on_for_every_path")


def _deliver(wh, source: str, title: str, path: str) -> list[str | None]:
    """One delivery of one file to a batching address."""
    found = wh.Resolution(files=[(path, {})], title=title)
    return wh.queue_webhook_files(source, found, grouping=wh.Grouping.BATCHED)


# ---------------------------------------------------------------------------
# Job-at-batch-open behavior
# ---------------------------------------------------------------------------


def test_fresh_batch_creates_job_at_webhook_receipt_not_at_debounce_fire(webhook_mocks):
    """``_schedule_webhook_job`` creates the Job, so the early refresh has a job log to write to."""
    from media_preview_generator.web import webhook_batching

    webhook_batching.schedule_webhook_job("radarr", "Test Movie", "/movies/test.mkv")

    webhook_mocks.jobs.create_job.assert_called_once()
    call = webhook_mocks.jobs.create_job.call_args
    assert call.kwargs["library_name"] == "Test Movie"
    assert call.kwargs["config"]["source"] == "radarr"
    assert call.kwargs["config"]["path_count"] == 1
    assert call.kwargs["config"]["webhook_basenames"] == ["test.mkv"]


def test_batch_merge_updates_existing_job_does_not_create_a_second(webhook_mocks):
    """A second webhook joining the same debounce batch updates the existing Job."""
    from media_preview_generator.web import webhook_batching

    webhook_batching.schedule_webhook_job("sonarr", "Show S01E01", "/tv/show/s01e01.mkv")
    webhook_batching.schedule_webhook_job("sonarr", "Show S01E02", "/tv/show/s01e02.mkv")

    webhook_mocks.jobs.create_job.assert_called_once()
    # Library_name flips to "N files" once paths > 1.
    update_calls = webhook_mocks.jobs.update_job_library_name.call_args_list
    assert any(c.args[1] == "2 files" for c in update_calls), update_calls
    # Config update fires for the batch-merge so the UI sees the new path count.
    cfg_updates = webhook_mocks.jobs.merge_job_config.call_args_list
    assert any(c.args[1]["path_count"] == 2 for c in cfg_updates), cfg_updates


def test_kick_early_scan_called_per_webhook_with_job_id(webhook_mocks):
    """Each webhook refreshes its own path, and both log to the batch's one Job."""
    from media_preview_generator.web import webhooks as wh

    _deliver(wh, "sonarr", "Show S01E01", "/tv/s01e01.mkv")
    _deliver(wh, "sonarr", "Show S01E02", "/tv/s01e02.mkv")

    assert webhook_mocks.kick.call_count == 2
    paths = sorted(c.args[0] for c in webhook_mocks.kick.call_args_list)
    assert paths == ["/tv/s01e01.mkv", "/tv/s01e02.mkv"]
    assert {c.args[2] for c in webhook_mocks.kick.call_args_list} == {"batch-job"}


def test_dedup_skip_does_not_create_job_or_fire_scan(webhook_mocks):
    """A duplicate webhook within dedup TTL must not produce a second Job or early refresh."""
    from media_preview_generator.web import webhooks as wh

    accepted = _deliver(wh, "radarr", "Movie", "/m/x.mkv")
    deduped = _deliver(wh, "radarr", "Movie", "/m/x.mkv")

    assert accepted == ["/m/x.mkv"]
    assert deduped == []
    webhook_mocks.jobs.create_job.assert_called_once()
    webhook_mocks.kick.assert_called_once()


# ---------------------------------------------------------------------------
# _execute_webhook_job uses the pre-created Job, not a new one
# ---------------------------------------------------------------------------


def test_execute_uses_existing_batch_job_does_not_call_create_job(webhook_mocks):
    """When the debounce timer fires, the Job is looked up, not re-created."""
    from media_preview_generator.web import webhook_batching

    webhook_batching.schedule_webhook_job("radarr", "Movie", "/m/x.mkv")
    webhook_batching._execute_webhook_job(webhook_batching._debounce_key("radarr"))

    webhook_mocks.jobs.create_job.assert_called_once()
    webhook_mocks.jobs.get_job.assert_called_with("batch-job")
    assert webhook_mocks.start.call_args.args[0] == "batch-job"


def test_execute_does_not_recreate_job_if_existing_was_deleted(webhook_mocks):
    """Deleting a waiting job prevents its timer from recreating or dispatching it."""
    from media_preview_generator.web import webhook_batching

    webhook_mocks.jobs.get_job.return_value = None

    webhook_batching.schedule_webhook_job("radarr", "Movie", "/m/x.mkv")
    webhook_batching._execute_webhook_job(webhook_batching._debounce_key("radarr"))

    webhook_mocks.jobs.create_job.assert_called_once()
    webhook_mocks.start.assert_not_called()
    assert webhook_batching._debounce_key("radarr") not in webhook_batching._pending_batches


# ---------------------------------------------------------------------------
# _kick_early_scan helper behavior
# ---------------------------------------------------------------------------


def _drain_thread(name_prefix: str) -> None:
    """Wait for daemon threads matching ``name_prefix`` to finish."""
    import threading
    import time

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        live = [t for t in threading.enumerate() if t.name.startswith(name_prefix) and t.is_alive()]
        if not live:
            return
        for t in live:
            t.join(timeout=0.1)


@patch("media_preview_generator.web.webhook_batching.get_settings_manager")
@patch("media_preview_generator.web.webhook_batching.get_job_manager")
def test_kick_early_scan_calls_trigger_refresh_and_logs_to_job(mock_job_mgr, mock_settings):
    """The daemon thread fires ``trigger_refresh(item_id=None, remote_path=...)``
    on each owning server and logs success/failure to the Job."""
    from media_preview_generator.web import webhook_batching

    fake_server = MagicMock()
    fake_server.name = "PlexLocal"
    fake_server.trigger_refresh.return_value = True

    fake_match = MagicMock()
    fake_match.server_id = "plex-1"

    fake_registry = MagicMock()
    fake_registry.configs.return_value = []
    fake_registry.get.return_value = fake_server

    mock_settings.return_value.get.side_effect = lambda key, default=None: default

    with (
        patch("media_preview_generator.servers.registry.ServerRegistry.from_settings", return_value=fake_registry),
        patch(
            "media_preview_generator.jobs.orchestrator.resolve_webhook_path_to_canonical",
            return_value=("/data/movies/test.mkv", [fake_match]),
        ),
    ):
        webhook_batching._kick_early_scan("/movies/test.mkv", server_id_filter=None, job_id="job-1")
        _drain_thread("early-scan-")

    fake_server.trigger_refresh.assert_called_once()
    call_kw = fake_server.trigger_refresh.call_args.kwargs
    assert call_kw["item_id"] is None
    assert call_kw["remote_path"] == "/data/movies/test.mkv"

    log_calls = mock_job_mgr.return_value.add_log.call_args_list
    assert any("INFO - Early library refresh sent to PlexLocal" in c.args[1] for c in log_calls), log_calls


@patch("media_preview_generator.web.webhook_batching.get_settings_manager")
@patch("media_preview_generator.web.webhook_batching.get_job_manager")
def test_kick_early_scan_logs_when_no_owners(mock_job_mgr, mock_settings):
    """If no configured server owns the path, the helper logs a skip and exits cleanly."""
    from media_preview_generator.web import webhook_batching

    fake_registry = MagicMock()
    fake_registry.configs.return_value = []
    mock_settings.return_value.get.side_effect = lambda key, default=None: default

    with (
        patch("media_preview_generator.servers.registry.ServerRegistry.from_settings", return_value=fake_registry),
        patch(
            "media_preview_generator.jobs.orchestrator.resolve_webhook_path_to_canonical",
            return_value=("/orphan/x.mkv", []),
        ),
    ):
        webhook_batching._kick_early_scan("/orphan/x.mkv", server_id_filter=None, job_id="job-no-owners")
        _drain_thread("early-scan-")

    log_calls = mock_job_mgr.return_value.add_log.call_args_list
    assert any("INFO - Early library refresh: no configured server owns" in c.args[1] for c in log_calls), log_calls


@pytest.mark.parametrize("pin", [None, "emby-1"])
@patch("media_preview_generator.web.webhook_batching.get_settings_manager")
@patch("media_preview_generator.web.webhook_batching.get_job_manager")
def test_kick_early_scan_gives_each_server_the_file_under_its_own_mount(mock_job_mgr, mock_settings, pin, tmp_path):
    from media_preview_generator.web import webhook_batching

    servers, entries = {}, []
    for server_id, kind in (("plex-1", "plex"), ("emby-1", "emby")):
        mount = tmp_path / server_id
        mount.mkdir()
        (mount / "x.mkv").write_bytes(b"")
        servers[server_id] = MagicMock()
        servers[server_id].name = server_id
        entries.append(
            {
                "id": server_id,
                "type": kind,
                "libraries": [{"id": "1", "name": "Movies", "remote_paths": [str(mount)]}],
                "path_mappings": [{"remote_prefix": "/srv", "local_prefix": str(mount), "webhook_prefixes": ["/data"]}],
            }
        )
    registry = MagicMock()
    registry.configs.return_value = saved_server_configs(entries)
    registry.get.side_effect = servers.get

    with patch("media_preview_generator.servers.registry.ServerRegistry.from_settings", return_value=registry):
        webhook_batching._kick_early_scan("/data/x.mkv", server_id_filter=pin, job_id="job-mounts")
        _drain_thread("early-scan-")

    for server_id, server in servers.items():
        if pin in (None, server_id):
            server.trigger_refresh.assert_called_once_with(
                item_id=None, remote_path=str(tmp_path / server_id / "x.mkv")
            )
        else:
            server.trigger_refresh.assert_not_called()


@patch("media_preview_generator.web.webhook_batching.get_settings_manager")
@patch("media_preview_generator.web.webhook_batching.get_job_manager")
def test_kick_early_scan_respects_server_id_filter(mock_job_mgr, mock_settings):
    """server_id_filter narrows the scan to a single pinned server."""
    from media_preview_generator.web import webhook_batching

    plex_server = MagicMock()
    plex_server.name = "Plex"
    emby_server = MagicMock()
    emby_server.name = "Emby"

    match_plex = MagicMock()
    match_plex.server_id = "plex-1"
    match_emby = MagicMock()
    match_emby.server_id = "emby-1"

    fake_registry = MagicMock()
    fake_registry.configs.return_value = []
    fake_registry.get.side_effect = lambda sid: {"plex-1": plex_server, "emby-1": emby_server}.get(sid)
    mock_settings.return_value.get.side_effect = lambda key, default=None: default

    with (
        patch("media_preview_generator.servers.registry.ServerRegistry.from_settings", return_value=fake_registry),
        patch(
            "media_preview_generator.jobs.orchestrator.resolve_webhook_path_to_canonical",
            return_value=("/data/x.mkv", [match_plex, match_emby]),
        ),
    ):
        webhook_batching._kick_early_scan("/data/x.mkv", server_id_filter="plex-1", job_id="job-pinned")
        _drain_thread("early-scan-")

    plex_server.trigger_refresh.assert_called_once()
    emby_server.trigger_refresh.assert_not_called()


@patch("media_preview_generator.web.webhook_batching.get_settings_manager")
@patch("media_preview_generator.web.webhook_batching.get_job_manager")
def test_kick_early_scan_swallows_per_server_failures(mock_job_mgr, mock_settings):
    """A failing trigger_refresh on one server must not abort the rest of the fan-out."""
    from media_preview_generator.web import webhook_batching

    good_server = MagicMock()
    good_server.name = "Good"
    bad_server = MagicMock()
    bad_server.name = "Bad"
    bad_server.trigger_refresh.side_effect = RuntimeError("network down")

    match_good = MagicMock()
    match_good.server_id = "good"
    match_bad = MagicMock()
    match_bad.server_id = "bad"

    fake_registry = MagicMock()
    fake_registry.configs.return_value = []
    fake_registry.get.side_effect = lambda sid: {"good": good_server, "bad": bad_server}.get(sid)
    mock_settings.return_value.get.side_effect = lambda key, default=None: default

    with (
        patch("media_preview_generator.servers.registry.ServerRegistry.from_settings", return_value=fake_registry),
        patch(
            "media_preview_generator.jobs.orchestrator.resolve_webhook_path_to_canonical",
            return_value=("/data/x.mkv", [match_bad, match_good]),
        ),
    ):
        webhook_batching._kick_early_scan("/data/x.mkv", server_id_filter=None, job_id="job-fanout")
        _drain_thread("early-scan-")

    good_server.trigger_refresh.assert_called_once()
    bad_server.trigger_refresh.assert_called_once()
    log_calls = [c.args[1] for c in mock_job_mgr.return_value.add_log.call_args_list]
    assert any("WARNING - Early library refresh on Bad failed" in m for m in log_calls), log_calls
    assert any("INFO - Early library refresh sent to Good" in m for m in log_calls), log_calls


@patch("media_preview_generator.web.webhook_batching.get_settings_manager")
@patch("media_preview_generator.web.webhook_batching.get_job_manager")
def test_kick_early_scan_logs_an_error_before_any_server_is_reached(mock_job_mgr, mock_settings):
    """A failure while loading the servers is written to the job log."""
    from media_preview_generator.web import webhook_batching

    with patch(
        "media_preview_generator.servers.registry.ServerRegistry.from_settings",
        side_effect=RuntimeError("bad server list"),
    ):
        webhook_batching._kick_early_scan("/data/x.mkv", server_id_filter=None, job_id="job-broken")
        _drain_thread("early-scan-")

    mock_job_mgr.return_value.add_log.assert_called_once_with(
        "job-broken", "WARNING - Early library refresh stopped by an error: bad server list"
    )


# ---------------------------------------------------------------------------
# webhook_paths is saved in job.config when the batch opens and on every merge: a restart during the debounce revives
# the job from that config, and without the paths it would run a full-library scan.
# ---------------------------------------------------------------------------


def test_fresh_batch_persists_webhook_paths_in_job_config(webhook_mocks):
    """``create_job`` receives ``webhook_paths``, so a requeue after a restart still has the paths."""
    from media_preview_generator.web import webhook_batching

    webhook_batching.schedule_webhook_job("sonarr", "Show S01E01", "/tv/show/s01e01.mkv")

    config = webhook_mocks.jobs.create_job.call_args.kwargs["config"]
    assert config["webhook_paths"] == ["/tv/show/s01e01.mkv"]


def test_batch_merge_persists_full_webhook_paths_list(webhook_mocks):
    """A merge saves every path the batch has gathered, not only the basenames and the count."""
    from media_preview_generator.web import webhook_batching

    webhook_batching.schedule_webhook_job("sonarr", "Show S01E01", "/tv/s01e01.mkv")
    webhook_batching.schedule_webhook_job("sonarr", "Show S01E02", "/tv/s01e02.mkv")
    webhook_batching.schedule_webhook_job("sonarr", "Show S01E03", "/tv/s01e03.mkv")

    last_update_config = webhook_mocks.jobs.merge_job_config.call_args_list[-1].args[1]
    assert sorted(last_update_config["webhook_paths"]) == [
        "/tv/s01e01.mkv",
        "/tv/s01e02.mkv",
        "/tv/s01e03.mkv",
    ]


@patch("media_preview_generator.web.webhook_batching.get_settings_manager")
@patch("media_preview_generator.web.webhook_batching.get_job_manager")
def test_kick_early_scan_does_not_say_sent_when_no_request_went_out(mock_job_mgr, mock_settings):
    from media_preview_generator.web import webhook_batching

    server = MagicMock()
    server.name = "PlexLocal"
    server.trigger_refresh.return_value = False
    fake_registry = MagicMock()
    fake_registry.configs.return_value = []
    fake_registry.get.return_value = server
    mock_settings.return_value.get.side_effect = lambda key, default=None: default

    with (
        patch("media_preview_generator.servers.registry.ServerRegistry.from_settings", return_value=fake_registry),
        patch(
            "media_preview_generator.jobs.orchestrator.resolve_webhook_path_to_canonical",
            return_value=("/data/x.mkv", [MagicMock(server_id="plex")]),
        ),
    ):
        webhook_batching._kick_early_scan("/data/x.mkv", server_id_filter=None, job_id="job-unsent")
        _drain_thread("early-scan-")

    lines = [c.args[1] for c in mock_job_mgr.return_value.add_log.call_args_list]
    assert lines == ["INFO - PlexLocal couldn't be asked to scan /data/x.mkv ahead of the job"]
