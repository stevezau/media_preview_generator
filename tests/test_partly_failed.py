"""A file that one server got and another didn't is "partly failed", in every kind of job."""

from __future__ import annotations

import pytest

from media_preview_generator.audio_jobs.kind import settle
from media_preview_generator.audio_jobs.runner import _completion
from media_preview_generator.jobs.orchestrator import _outcome_for_multi_server_status, count_successes
from media_preview_generator.loudness import job as loudness_job
from media_preview_generator.markers.job_results import job_verdict
from media_preview_generator.markers.outcomes import OUTCOME_KEYS, file_outcome
from media_preview_generator.processing.multi_server import MultiServerStatus, PublisherResult, PublisherStatus
from media_preview_generator.voice import job as voice_job
from media_preview_generator.web.routes.job_runner import (
    _chain_leftover_warning,
    _classify_job_completion,
    _file_problem_clauses,
)

PARTLY = "partly_failed"
AUDIO = [loudness_job, voice_job]


def _row(status: PublisherStatus) -> PublisherResult:
    return PublisherResult(server_id="s", server_name="S", adapter_name="a", status=status, message="")


def _spec(module):
    return module.LOUDNESS_KIND if module is loudness_job else module.VOICE_KIND


@pytest.mark.parametrize(
    ("status", "other"),
    [
        (MultiServerStatus.PUBLISHED, PublisherStatus.PUBLISHED),
        (MultiServerStatus.FAILED, PublisherStatus.SKIPPED_OUTPUT_EXISTS),
    ],
    ids=["written-now", "written-earlier"],
)
def test_a_preview_one_server_got_and_another_did_not_is_partly_failed(status, other):
    result = _outcome_for_multi_server_status(status, [_row(other), _row(PublisherStatus.FAILED)])

    assert result.value == PARTLY


@pytest.mark.parametrize("other", [PublisherStatus.FAILED, PublisherStatus.SKIPPED_NOT_IN_LIBRARY])
def test_a_preview_no_server_got_is_failed(other):
    rows = [_row(other), _row(PublisherStatus.FAILED)]

    assert _outcome_for_multi_server_status(MultiServerStatus.FAILED, rows).value == "failed"


@pytest.mark.parametrize("other", ["markers_written", "markers_up_to_date"])
def test_markers_on_one_server_and_a_failure_on_another(other):
    assert file_outcome({"failed", other}).value == PARTLY
    assert file_outcome({"failed", "markers_waiting"}).value == "failed"
    assert PARTLY in OUTCOME_KEYS


@pytest.mark.parametrize("module", AUDIO, ids=["loudness", "voice"])
@pytest.mark.parametrize("other", ["written", "up_to_date"])
def test_audio_written_on_one_server_and_failed_on_another(module, other):
    spec = _spec(module)
    rows = [{"status": getattr(spec, other), "message": "ok"}, {"status": "failed", "message": "disk full"}]

    outcome = settle(rows, spec)

    assert (outcome.outcome_key, outcome.message, outcome.failed) == (PARTLY, "disk full", True)
    assert PARTLY in module.OUTCOME_KEYS


@pytest.mark.parametrize("module", AUDIO, ids=["loudness", "voice"])
def test_an_audio_job_with_a_partly_failed_file_ends_with_a_warning(module):
    successes, reason = _completion({PARTLY: 1}, [], _spec(module))

    assert successes == 1
    assert reason == "1 file(s) partly failed. Check the Files panel."


def test_a_preview_job_with_a_partly_failed_file_is_amber_and_says_so():
    outcome = {PARTLY: 1}

    assert count_successes(outcome) == 1
    assert _file_problem_clauses(1, outcome, retry_scheduled=False) == ["1 file(s) partly failed"]
    assert (
        _classify_job_completion(
            outcome=outcome,
            failures=[{"file": "a"}],
            total_paths=1,
            resolved_count=1,
            spawned_retry_id=None,
            is_retry=False,
            retry_paths=[],
        )
        == "warning"
    )
    assert _chain_leftover_warning(0, 0, 2) == "2 file(s) partly failed"


def test_a_markers_job_with_a_partly_failed_file_is_amber_and_says_so():
    verdict = job_verdict({PARTLY: 1}, [])

    assert (verdict.successes, verdict.failed, verdict.text) == (1, False, "1 file(s) partly failed")
    assert job_verdict({PARTLY: 1}, [], left={PARTLY: 1}).successes == 1
