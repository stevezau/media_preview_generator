"""Every way a voice activity job starts: webhooks, Recently Added, preview follow-ups and schedule ticks."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import follow_ups
from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.jobs import orchestrator
from media_preview_generator.loudness import job as loudness_job
from media_preview_generator.markers import triggers
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.voice import job as voice_job
from media_preview_generator.web import jobs

A = "/media/movies/a.mkv"
B = "/media/movies/b.mkv"


def _server(sid="plex", server_type=ServerType.PLEX, voice=None, loudness=None):
    return ServerConfig(
        id=sid,
        name=sid,
        type=server_type,
        enabled=True,
        url="http://x.invalid",
        auth={},
        voice={"enabled": True} if voice is None else voice,
        loudness=loudness or {},
        libraries=[Library("movie", "Movies", ("/media/movies",), kind="movie")],
    )


@pytest.fixture
def world(tmp_path, monkeypatch):
    manager = jobs.JobManager(config_dir=str(tmp_path))
    for module in (triggers, follow_ups, audio_runner, jobs):
        monkeypatch.setattr(module, "get_job_manager", lambda: manager)
    monkeypatch.setattr(voice_job, "start_voice_job_async", lambda *_: None)
    monkeypatch.setattr(loudness_job, "start_loudness_job_async", lambda *_: None)
    monkeypatch.setattr(triggers, "markers_enabled_anywhere", lambda: False)
    configs = [_server()]
    _serve(monkeypatch, configs)
    return SimpleNamespace(manager=manager, configs=configs)


def _serve(monkeypatch, configs):
    monkeypatch.setattr(triggers, "_server_configs", lambda: configs)
    monkeypatch.setattr(follow_ups, "saved_server_configs", lambda _entries: configs)


def _voice(manager):
    return [entry for entry in manager.get_all_jobs() if entry.kind == "voice"]


@pytest.mark.parametrize(
    "configs,expected",
    [
        ([_server()], 1),
        ([_server(voice={"enabled": False})], 0),
        ([_server("emby", ServerType.EMBY, voice={})], 0),
        ([_server("jf", ServerType.JELLYFIN, voice={})], 0),
        ([_server("emby", ServerType.EMBY, voice={}), _server()], 1),
    ],
    ids=["plex-on", "plex-off", "emby", "jellyfin", "emby-and-plex-on"],
)
def test_webhook_queues_voice_only_where_on(world, monkeypatch, configs, expected):
    _serve(monkeypatch, configs)
    triggers.submit_webhook_jobs(paths=[A], source="sonarr", pin=None)
    queued = _voice(world.manager)
    assert len(queued) == expected
    if expected:
        assert queued[0].config["file_paths"] == [A]
        assert queued[0].config["source"] == "sonarr"
        assert queued[0].config["webhook_files"] is True
    assert [entry.kind for entry in world.manager.get_all_jobs() if entry.kind == "loudness"] == []


def test_webhook_joins_pending_voice_job(world):
    first = triggers.submit_webhook_jobs(paths=[A], source="sonarr", pin=None)
    second = triggers.submit_webhook_jobs(paths=[B], source="sonarr", pin=None)
    assert first == second
    (only,) = _voice(world.manager)
    assert only.config["file_paths"] == [A, B]
    assert only.library_name == "Plex voice activity · 2 files"
    other = triggers.submit_webhook_jobs(paths=[A], source="radarr", pin=None)
    assert other != first and len(_voice(world.manager)) == 2


@pytest.mark.parametrize(
    ("joins_at", "due_at"), [(58, 118), (90, 150), (580, 600)], ids=["during-the-countdown", "after-it", "capped"]
)
def test_a_file_joining_a_waiting_audio_job_gets_its_delay_too(world, monkeypatch, joins_at, due_at):
    triggers.submit_webhook_jobs(paths=[A], source="sonarr", pin=None, delay_s=60)
    (job,) = _voice(world.manager)
    created = datetime.fromisoformat(job.created_at)
    job.config["retry_not_before"] = (created + timedelta(seconds=60)).isoformat()
    monkeypatch.setattr(follow_ups, "_utcnow", lambda: created + timedelta(seconds=joins_at))

    triggers.submit_webhook_jobs(paths=[B], source="sonarr", pin=None, delay_s=60)

    cfg = _voice(world.manager)[0].config
    assert cfg["file_paths"] == [A, B]
    assert datetime.fromisoformat(cfg["retry_not_before"]) == created + timedelta(seconds=due_at)


def test_webhook_does_not_join_a_loudness_job(world):
    world.configs[0].loudness = {"enabled": True}
    triggers.submit_webhook_jobs(paths=[A], source="sonarr", pin=None)
    triggers.submit_webhook_jobs(paths=[B], source="sonarr", pin=None)
    kinds = sorted(entry.kind for entry in world.manager.get_all_jobs())
    assert kinds == ["loudness", "voice"]
    assert _voice(world.manager)[0].config["file_paths"] == [A, B]


@pytest.mark.parametrize(
    "pin,second_voice,expected,pinned_to",
    [
        (None, {"enabled": True}, 1, None),
        ("plex", {"enabled": True}, 1, "plex"),
        ("plex-off", {"enabled": False}, 0, None),
        ("emby", {"enabled": True}, 1, None),
        ("ghost", {"enabled": True}, 0, None),
    ],
)
def test_webhook_pin_respected(world, monkeypatch, pin, second_voice, expected, pinned_to):
    configs = [_server(), _server("plex-off", voice=second_voice), _server("emby", ServerType.EMBY, voice={})]
    if pin == "plex-off":
        configs[0] = _server(voice={"enabled": False})
    _serve(monkeypatch, configs)
    triggers.submit_webhook_jobs(paths=[A], source="sonarr", pin=pin)
    queued = _voice(world.manager)
    assert len(queued) == expected
    if expected:
        assert queued[0].config.get("server_id") == pinned_to


@pytest.fixture
def preview(world):
    return world.manager.create_job(kind="previews", library_name="Movies", config={"source": "schedule"})


@pytest.mark.parametrize(
    "kinds,voice_count,loudness_count",
    [(None, 1, 1), (["voice"], 1, 0), (["loudness"], 0, 1)],
)
def test_recently_added_follow_up_kinds(world, preview, kinds, voice_count, loudness_count):
    world.configs[0].loudness = {"enabled": True}
    queued = orchestrator._queue_follow_ups(preview.id, [ProcessableItem(A, "plex")], "plex", kinds=kinds)
    assert len(_voice(world.manager)) == voice_count
    assert len([e for e in world.manager.get_all_jobs() if e.kind == "loudness"]) == loudness_count
    assert ("voice" in queued) == (kinds is None or "voice" in kinds)
    if voice_count:
        assert queued["voice"] == [_voice(world.manager)[0].id]
        assert _voice(world.manager)[0].config["source"] == "recently_added"


@pytest.mark.parametrize(
    "config,queued",
    [
        ({"source": "schedule"}, True),
        ({"source": "sonarr"}, True),
        ({"source": "manual"}, False),
        ({"source": "schedule", "retry_attempt": 1}, False),
        ({"source": "sonarr", "webhook_paths": [A]}, False),
    ],
)
def test_preview_follow_up(world, config, queued):
    head = world.manager.create_job(kind="previews", library_name="Movies", config=config)
    result = orchestrator._queue_audio_follow_up(voice_job.VOICE_KIND, head.id, [ProcessableItem(A, "plex")], None)
    assert len(_voice(world.manager)) == int(queued)
    assert result == [entry.id for entry in _voice(world.manager)]
    if queued:
        assert _voice(world.manager)[0].config["follows_job_id"] == head.id
    again = orchestrator._queue_audio_follow_up(voice_job.VOICE_KIND, head.id, [ProcessableItem(A, "plex")], None)
    assert again == [] and len(_voice(world.manager)) == int(queued)


def test_execute_scheduled_job_runs_the_voice_kind(scheduler_manager, monkeypatch):
    from media_preview_generator.voice.job import VOICE_KIND
    from media_preview_generator.web.scheduler import execute_scheduled_job

    started = MagicMock(return_value=True)
    monkeypatch.setattr("media_preview_generator.web.scheduler._start_scheduled_audio_job", started)
    config = {"job_kinds": ["voice"], "job_type": "full_library", "sort_by": "newest"}
    schedule = scheduler_manager.create_schedule(name="v", cron_expression="0 3 * * *", config=config)
    execute_scheduled_job(schedule["id"], [], "All", config, 1, None)
    assert started.call_args.args[:6] == (VOICE_KIND, schedule["id"], [], "All", 1, None)
    assert started.call_args.kwargs["sort_by"] == "newest"
