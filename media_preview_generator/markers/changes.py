"""What a new version of a detector can change, so a redo of older results reads only those files.

The detectors that read the file itself (credit text, season audio) save with each answer the steps it went through
(``detector_runs.steps``). Each version of a detector says which of those steps it changed, in a table beside the
version (``credits.detector_due.CREDITS_TEXT_CHANGES``, ``audio.season_files.SEASON_AUDIO_CHANGES``). An older answer is
redone when any version since its own can change it; a version that isn't in the table can change every answer.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum


class Step(StrEnum):
    """A step of a detector that only some files go through. The values are stored: never rename one."""

    # Credit text: the ending was read again on larger frames.
    LARGER_FRAMES = "larger_frames"
    # Credit text: the frames were read again where online sources start the credits.
    ONLINE_START = "online_start"
    # Credit text: a server's own credits sections were checked.
    SERVER_SECTIONS = "server_sections"
    # Credit text: the ends of the episodes in a file holding several were checked.
    EPISODE_ENDS = "episode_ends"
    # Credit text: names were shown over a picture, so the scene under them was checked.
    SCENE = "scene"
    # Season audio: the episode was compared with the season before.
    PREVIOUS_SEASON = "previous_season"
    # Season audio: a stretch past the opening was listened to, where an intro is listed.
    LISTED_TIMES = "listed_times"
    # Season audio: frames were read for the show's name.
    SHOW_NAME = "show_name"
    # Season audio: the opening's pictures were compared with other episodes'.
    PICTURES = "pictures"


@dataclass(frozen=True)
class Change:
    """The answers one version of a detector can change.

    A version that changes *when* a step runs reaches answers that never went through it: that one is
    :data:`EVERYTHING`, as is one that changes what every file goes through.

    Attributes:
        steps: Answers that went through any of these.
        found_nothing: Also answers that found nothing.
        unrecorded: Also answers saved before steps were. False only when those left out were measured not to change.
        codecs: Also answers about a video in one of these codecs (ffprobe's names). No answer says which codec its file
            has, so a count holds every older answer and the redo looks at each file first (:func:`codecs_to_check`).
        everything: Every answer.
    """

    steps: frozenset[Step] = frozenset()
    found_nothing: bool = False
    unrecorded: bool = True
    codecs: frozenset[str] = frozenset()
    everything: bool = False

    def reaches(self, steps: Collection[str] | None, *, found_nothing: bool) -> bool:
        """Whether this version can change an answer, taking its file to be in one of ``codecs``.

        Args:
            steps: The steps saved with the answer; None when it was saved before steps were.
            found_nothing: Whether the answer found nothing.
        """
        if self.everything or self.codecs or (found_nothing and self.found_nothing):
            return True
        return self.unrecorded if steps is None else not self.steps.isdisjoint(steps)


EVERYTHING = Change(everything=True)


def code_version(version: int, step: int) -> int:
    """The code's part of an answer's version: a detector stores a setting of the user's above it, in multiples of
    ``step`` (credit text's window), or 0 for none."""
    return version % step if step else version


def can_change(
    changes: Mapping[int, Change],
    stored: int,
    current: int,
    steps: Collection[str] | None,
    *,
    found_nothing: bool,
) -> bool:
    """Whether a detector could answer differently now than when it saved an answer.

    Args:
        changes: The detector's table: what each version can change. One that is missing can change everything.
        stored: The version that made the answer.
        current: The detector's version now.
        steps: The steps saved with the answer; None when it was saved before steps were.
        found_nothing: Whether the answer found nothing.

    Returns:
        True when any version after ``stored`` reaches the answer.
    """
    return any(
        changes.get(version, EVERYTHING).reaches(steps, found_nothing=found_nothing)
        for version in range(stored + 1, current + 1)
    )


def codecs_to_check(
    changes: Mapping[int, Change],
    stored: int,
    current: int,
    steps: Collection[str] | None,
    *,
    found_nothing: bool,
) -> frozenset[str]:
    """The codecs an answer's file has to be in for :func:`can_change` to hold.

    Args:
        changes: As :func:`can_change` takes them, as the rest.
        stored: The version that made the answer.
        current: The detector's version now.
        steps: The steps saved with the answer.
        found_nothing: Whether the answer found nothing.

    Returns:
        The codecs; none when a version reaches the answer whatever its file is, or when no version reaches it.
    """
    since = [changes.get(version, EVERYTHING) for version in range(stored + 1, current + 1)]
    if any(replace(change, codecs=frozenset()).reaches(steps, found_nothing=found_nothing) for change in since):
        return frozenset()
    return frozenset().union(*(change.codecs for change in since))


def steps_to_text(steps: Collection[str] | None) -> str | None:
    """The stored form of an answer's steps: "" for none, None when they aren't known."""
    return None if steps is None else ",".join(sorted(steps))


def steps_from_text(text: str | None) -> frozenset[str] | None:
    """The steps :func:`steps_to_text` stored; None when the answer was saved without them."""
    return None if text is None else frozenset(filter(None, text.split(",")))
