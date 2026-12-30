"""Which stored answers a new version of a detector can change (``markers.changes``)."""

from __future__ import annotations

import pytest

from media_preview_generator.markers import changes, versions
from media_preview_generator.markers.changes import EVERYTHING, Change, Step, can_change, codecs_to_check

SCENE_ONLY = Change(steps=frozenset({Step.SCENE}))
HEVC = frozenset({"hevc"})


@pytest.mark.parametrize(
    ("change", "steps", "found_nothing", "reached"),
    [
        (SCENE_ONLY, {Step.SCENE, Step.LARGER_FRAMES}, False, True),
        (SCENE_ONLY, {Step.LARGER_FRAMES}, False, False),
        (SCENE_ONLY, set(), False, False),
        (SCENE_ONLY, set(), True, False),
        (SCENE_ONLY, None, False, True),
        (Change(steps=frozenset({Step.SCENE}), unrecorded=False), None, False, False),
        (Change(steps=frozenset({Step.SCENE}), unrecorded=False, found_nothing=True), None, True, True),
        (Change(found_nothing=True), {Step.SCENE}, True, True),
        (Change(unrecorded=False, codecs=HEVC), None, False, True),
        (Change(unrecorded=False, codecs=HEVC), set(), False, True),
        (EVERYTHING, set(), False, True),
        (EVERYTHING, None, False, True),
    ],
    ids=[
        "went-through-the-step",
        "went-through-another",
        "went-through-none",
        "found-nothing-without-the-step",
        "steps-not-saved",
        "steps-not-saved-and-measured",
        "steps-not-saved-found-nothing",
        "found-nothing",
        "a-codec-steps-not-saved",
        "a-codec",
        "everything",
        "everything-steps-not-saved",
    ],
)
def test_what_a_change_reaches(change, steps, found_nothing, reached):
    assert change.reaches(steps, found_nothing=found_nothing) is reached


@pytest.mark.parametrize(
    ("stored", "steps", "expected"),
    [
        (4, set(), False),
        (3, {Step.SCENE}, True),
        (3, {Step.LARGER_FRAMES}, False),
        (2, {Step.LARGER_FRAMES}, True),
        (2, set(), False),
        (1, set(), True),
    ],
    ids=["current", "one-behind", "one-behind-untouched", "two-behind", "two-behind-untouched", "past-an-unnamed-one"],
)
def test_every_version_since_counts_and_an_unnamed_one_changes_everything(stored, steps, expected):
    table = {3: Change(steps=frozenset({Step.LARGER_FRAMES})), 4: SCENE_ONLY}

    assert can_change(table, stored, 4, steps, found_nothing=False) is expected


@pytest.mark.parametrize(
    ("stored", "steps", "found_nothing", "codecs"),
    [
        (2, None, False, HEVC),
        (2, set(), False, HEVC),
        (2, {Step.SCENE}, False, frozenset()),
        (2, None, True, frozenset()),
        (1, None, False, frozenset()),
        (3, None, False, frozenset()),
        (4, None, False, frozenset()),
    ],
    ids=[
        "only-the-codec",
        "only-the-codec-with-steps",
        "the-step-too",
        "found-nothing",
        "past-an-unnamed-one",
        "since-the-codec",
        "current",
    ],
)
def test_a_file_is_looked_at_only_when_nothing_but_its_codec_decides(stored, steps, found_nothing, codecs):
    table = {
        3: Change(steps=frozenset({Step.SCENE}), found_nothing=True, unrecorded=False, codecs=HEVC),
        4: Change(unrecorded=False),
    }

    assert codecs_to_check(table, stored, 4, steps, found_nothing=found_nothing) == codecs


@pytest.mark.parametrize("answer", versions.answer_versions(), ids=lambda answer: answer.key)
def test_each_detectors_version_says_what_it_can_change(answer):
    """Raising a version without an entry would offer everyone a redo of every file: say what it changes, or
    ``EVERYTHING``."""
    assert answer.version in answer.changes
    assert max(answer.changes) == answer.version


@pytest.mark.parametrize("steps", [None, set(), {Step.SCENE}, {Step.SCENE, Step.LARGER_FRAMES}])
def test_steps_survive_being_stored(steps):
    assert changes.steps_from_text(changes.steps_to_text(steps)) == steps
