"""Every source the app creates jobs with: its words in the job log, and whether a sender just reported its files."""

from types import SimpleNamespace

import pytest

from media_preview_generator.job_sources import (
    JOB_SOURCES,
    RECENTLY_ADDED_SOURCE,
    sent_by_a_sender,
    source_label,
    source_words,
)
from media_preview_generator.library_health.runner import CATCH_UP_SOURCE
from media_preview_generator.markers import job_runner, triggers
from media_preview_generator.markers.reconcile import RECONCILE_SOURCE
from media_preview_generator.web.routes.job_runner import RECENTLY_ADDED_JOB_SOURCE

# A webhook URL's own name, or the kind of server whose webhook it is (web/webhooks.py).
SENDERS = ["radarr", "sonarr", "sportarr", "tdarr", "custom", "plex", "emby", "jellyfin", "webhook"]
# The user, a schedule, or something in the app that listed the files itself.
NOT_SENDERS = [
    "manual",
    "schedule",
    "results_versions",
    triggers._REDETECT_SOURCE,
    triggers._SEASON_PUBLISH_SOURCE,
    CATCH_UP_SOURCE,
    RECENTLY_ADDED_SOURCE,
    RECENTLY_ADDED_JOB_SOURCE,
    RECONCILE_SOURCE,
]
# What a retry or a later check of a job without a source is saved with.
STAND_INS = ["retry", "verify"]
# No job is created with these any more; history can still hold them.
RETIRED = ["scheduled", "theintrodb_recheck", "version_rerun"]


def test_the_table_holds_every_source_the_app_creates_jobs_with():
    assert set(JOB_SOURCES) == {*SENDERS, *NOT_SENDERS, *STAND_INS, *RETIRED}


@pytest.mark.parametrize(
    ("source", "sender"),
    [
        *((source, True) for source in SENDERS),
        *((source, False) for source in NOT_SENDERS),
        # A job saved without a source, and what its retry and its later check are then created with.
        (None, True),
        ("", True),
        *((source, True) for source in STAND_INS),
        *((source, False) for source in RETIRED),
        ("a_newer_versions_source", True),
    ],
)
class TestWhichFilesASenderReported:
    def test_the_source_says_it(self, source, sender):
        assert sent_by_a_sender(source) is sender

    def test_a_retry_of_the_jobs_files_gets_the_same_answer(self, source, sender):
        # A listing's retry lists files too (``file_paths``), which its first run didn't.
        retry = {"source": source, "file_paths": ["/m/a.mkv"], "retry_attempt": 1, "parent_job_id": "head-1"}
        assert job_runner._sends_files(retry) is sender
        assert job_runner._retries_missing_files(retry) is sender


@pytest.mark.parametrize("source", sorted(JOB_SOURCES))
def test_the_job_log_names_no_source_by_its_key(source):
    words = source_words(source)
    assert words and "_" not in words
    job = SimpleNamespace(parent_schedule_id="")
    for cfg in ({"source": source}, {"source": source, "follows_job_id": "c7ca6327-aaaa"}):
        assert "_" not in job_runner.trigger_words(job, cfg)


@pytest.mark.parametrize(
    ("source", "words"),
    [
        ("results_versions", "redo of older results"),
        ("sportarr", "Sportarr import"),
        ("custom", "custom webhook"),
    ],
)
def test_words_of_sources_that_showed_their_key(source, words):
    assert job_runner.trigger_words(SimpleNamespace(parent_schedule_id=""), {"source": source}) == words


@pytest.mark.parametrize("source", sorted(JOB_SOURCES))
def test_every_source_has_a_name_in_the_web_ui(source):
    assert source_label(source)


def test_a_job_without_a_source_is_a_manual_run():
    assert job_runner.trigger_words(SimpleNamespace(parent_schedule_id=""), {}) == "manual run"
