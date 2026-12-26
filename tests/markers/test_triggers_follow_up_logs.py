"""What Intro & Credits and audio follow-ups do with a broken server entry, and what they write to the log."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import follow_ups
from media_preview_generator.job_kinds import JOB_KIND_INTRO_CREDITS
from media_preview_generator.loudness.job import LOUDNESS_KIND
from media_preview_generator.markers import triggers

LIBRARY = {"id": "1", "name": "Movies", "remote_paths": ["/media/movies"], "enabled": True}
GOOD = {"id": "jf-1", "type": "jellyfin", "name": "JF", "markers": {"enabled": True}, "libraries": [LIBRARY]}


@pytest.fixture
def settings(monkeypatch):
    state = {"media_servers": [GOOD]}
    sm = MagicMock()
    sm.get.side_effect = lambda key, default=None: state.get(key, default)
    monkeypatch.setattr(triggers, "get_settings_manager", lambda: sm)
    return state


@pytest.mark.parametrize(
    "broken", [{"output": "text"}, {"path_mappings": 5}, {"exclude_paths": True}], ids=["output", "maps", "excludes"]
)
def test_a_server_entry_that_cannot_be_read_leaves_the_other_servers_their_jobs(settings, broken):
    settings["media_servers"] = [{"id": "bad", "type": "jellyfin", **broken}, GOOD]
    assert triggers.marker_owned_paths(["/media/movies/a.mkv"]) == ["/media/movies/a.mkv"]


@pytest.mark.parametrize(
    ("waiting_source", "joining_source", "folder", "wording"),
    [
        ("radarr", "radarr", "movies", "1 file(s) join job waiting- from the same sender"),
        ("sonarr", "radarr", "tv/Show/Season 01", "1 episode(s) join job waiting- of the same season"),
    ],
    ids=["same-sender", "same-season"],
)
def test_the_join_log_says_why_the_files_joined(
    settings, monkeypatch, loguru_caplog, waiting_source, joining_source, folder, wording
):
    settings["media_servers"] = [{**GOOD, "libraries": [{**LIBRARY, "remote_paths": ["/media"]}]}]
    listed, joining = (f"/media/{folder}/Show S01E0{n}.mkv" for n in (1, 2))
    waiting = MagicMock(id="waiting-1", kind=JOB_KIND_INTRO_CREDITS, started_at=None)
    waiting.config = {"webhook_files": True, "source": waiting_source, "file_paths": [listed]}
    jm = MagicMock()
    jm.get_pending_jobs.return_value = [waiting]
    jm.get_job.return_value = waiting
    monkeypatch.setattr(triggers, "get_job_manager", lambda: jm)

    assert triggers.submit_webhook_follow_up(preview_job_id=None, paths=[joining], source=joining_source) == "waiting-1"

    assert wording in loguru_caplog.text


def test_a_failed_loudness_follow_up_is_logged_with_its_traceback(monkeypatch, loguru_caplog):
    monkeypatch.setattr(follow_ups, "saved_server_configs", MagicMock(side_effect=KeyError("libraries")))

    assert follow_ups.submit_audio_follow_up(LOUDNESS_KIND, None, ["/m/a.mkv"], "sonarr", None) == []

    (record,) = [r for r in loguru_caplog.records if "Couldn't create the Plex loudness job" in r.getMessage()]
    assert record.levelname == "ERROR"
    assert record.exc_info is not None and record.exc_info[0] is KeyError
