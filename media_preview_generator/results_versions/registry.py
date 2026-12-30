"""The current results version of each feature.

A developer bumps a version here (or at its owner, for Intro & Credits) when a change makes finished results better
enough that a user may want them redone. An Intro & Credits bump also says which answers it can change
(``markers/changes.py``), so a redo reads only those files. No expensive finished result (previews, chapter thumbnails,
loudness, the Intro & Credits answers that read the file itself) is redone for a version reason unless the user asks.
The cheap Intro & Credits re-checks (server markers, online parsers, chapter rules, decision rules) still run again
automatically.

The module top level imports nothing heavy so the owners of a version can import its constant.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from types import ModuleType

PREVIEWS_VERSION = 1
CHAPTER_THUMBNAILS_VERSION = 1
LOUDNESS_VERSION = 1
VOICE_VERSION = 1

Version = tuple[int, ...]

# The module holding each counted feature's record of which version made a result (``forget_older``, ``count_older``).
_RECORD_STORES = {"loudness": "..loudness.measured", "voice": "..voice.written"}


RECORD_STORE_KEYS = tuple(_RECORD_STORES)


def record_store(key: str) -> ModuleType:
    """The module that records the version of each of a feature's results.

    Args:
        key: ``"loudness"`` or ``"voice"``.

    Returns:
        The module, imported when asked: the top level of this one imports nothing heavy.
    """
    return import_module(_RECORD_STORES[key], __package__)


#: Config key a redo job (and each of its retries) carries so the end of the chain can mark the feature redone and a
#: second Redo finds the job.
REDO_MARKER = "results_versions_redo"
#: Config key for a warning of a job's first run that no file's outcome holds (a library that couldn't be listed). The
#: retry chain writes its own error over the job's, so the warning is kept here.
HEAD_WARNING_KEY = "head_warning"

#: The features whose job option ``redo_older`` is a list of feature keys (the others have their own option).
REDO_SCOPE_KEYS = ("previews", "chapter_thumbnails")


def redo_scope(value: object) -> list[str]:
    """Clean a job's ``redo_older`` list.

    Args:
        value: What a request or a saved job config holds.

    Returns:
        The known feature keys in it, in order and without repeats; empty for anything that is not a list.
    """
    if not isinstance(value, list | tuple | set | frozenset):
        return []
    return [key for key in REDO_SCOPE_KEYS if key in value]


@dataclass(frozen=True)
class Feature:
    """A feature whose finished results can be older than the app's code.

    Attributes:
        key: Its name in settings and in the API.
        label: Its name as a user reads it.
        improvement: What the latest bump improves, as a sentence fragment without a final period (card text).
        baseline: The version at which ``improvement`` may be empty; None when it may never be empty.
    """

    key: str
    label: str
    improvement: str
    baseline: Version | None


FEATURES: dict[str, Feature] = {
    feature.key: feature
    for feature in (
        Feature("previews", "Previews", "", (1,)),
        Feature("chapter_thumbnails", "Chapter thumbnails", "", (1,)),
        Feature(
            "intro_credits",
            "Intro & Credits",
            "finds more title sequences, including short ones that open an episode, ones a presenter talks over and ones "
            "that follow a scene. An episode's credits start after a closing scene that still plays behind the names. "
            "They are left out where people talk to the very end, and signs in the story don't count as credits. Credits "
            "in H.265 videos are found more often and start closer to the right time",
            None,
        ),
        Feature("loudness", "Loudness analysis", "", (1,)),
        Feature("voice", "Voice activity", "", (1,)),
    )
}


def current_version(key: str) -> Version:
    """Return a feature's version in this build.

    Args:
        key: A key of :data:`FEATURES`.

    Returns:
        Its version, one number per part that can be bumped on its own.

    Raises:
        KeyError: When ``key`` is not a feature.
    """
    if key == "previews":
        return (PREVIEWS_VERSION,)
    if key == "chapter_thumbnails":
        return (CHAPTER_THUMBNAILS_VERSION,)
    if key == "loudness":
        return (LOUDNESS_VERSION,)
    if key == "voice":
        return (VOICE_VERSION,)
    if key == "intro_credits":
        from ..markers.audio.season_files import SEASON_AUDIO_ANSWER_VERSION
        from ..markers.credits.detector_due import CREDITS_TEXT_VERSION

        return (CREDITS_TEXT_VERSION, SEASON_AUDIO_ANSWER_VERSION)
    raise KeyError(key)
