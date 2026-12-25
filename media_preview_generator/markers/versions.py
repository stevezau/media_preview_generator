"""The versions of the detectors that read the file itself, for deciding whether a stored answer is older.

Every detector and reader stores its version with each answer (``evidence_versions``). A file's next run asks the
chapters, the servers' markers and the online sources again where the answer is from another version
(``pipeline._stale_evidence``, ``_server_markers_due``). The detectors that read the file itself (credit text and season
audio), listed here, are not asked again for new code: the pipeline holds their older answers until the user redoes them
(``pipeline._answer_counts_as_current``). The decision rules have a version too (``decide.DECIDE_RULES_VERSION``).
"""

from __future__ import annotations

import os
import sqlite3
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from loguru import logger

from .audio.season import SEASON_AUDIO_ANSWER_VERSION
from .credits.detector import _WINDOW_VERSION_STEP, CREDITS_TEXT_VERSION
from .models import MarkerType, Source
from .ownership import paths_with_markers
from .settings import GlobalMarkersSettings

if TYPE_CHECKING:
    from ..servers.base import ServerConfig


@dataclass(frozen=True)
class AnswerVersion:
    """A detector that reads the file itself and stores its version with every answer.

    Attributes:
        key: The detector's name.
        sources: The sources its answers are stored under, which a decided marker names when it rests on one.
        types: The marker types it answers.
        version: Its version now.
        asked: Whether a run asks it with these settings.
        version_step: A stored version is compared modulo this; 0 compares it whole.
    """

    key: str
    sources: frozenset[Source]
    types: frozenset[MarkerType]
    version: int
    asked: Callable[[GlobalMarkersSettings], bool]
    version_step: int = 0

    def is_older(self, stored: int) -> bool:
        """Whether a stored version is an earlier one of the code. A window part (``version_step``) doesn't count."""
        if self.version_step:
            return stored % self.version_step < self.version % self.version_step
        return stored < self.version


def answer_versions() -> tuple[AnswerVersion, ...]:
    """The detectors that read the file itself, each at its version now.

    Season audio's includes its end-picture check's (``SEASON_AUDIO_ANSWER_VERSION``), and credit text's stored version
    carries the user's window above ``_WINDOW_VERSION_STEP`` (``credits.detector.credits_answer_version``).

    Returns:
        The detectors.
    """
    return (
        AnswerVersion(
            "credits_text",
            frozenset({Source.CREDITS_TEXT}),
            frozenset({MarkerType.CREDITS}),
            CREDITS_TEXT_VERSION,
            asked=lambda settings: settings.detect_credits and settings.source_enabled(Source.CREDITS_TEXT.value),
            version_step=_WINDOW_VERSION_STEP,
        ),
        AnswerVersion(
            "season_audio",
            frozenset({Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS}),
            frozenset({MarkerType.INTRO}),
            SEASON_AUDIO_ANSWER_VERSION,
            asked=lambda settings: settings.detect_intro and settings.source_enabled(Source.SEASON_AUDIO.value),
        ),
    )


def count_files_with_older_answers(db_path: str) -> int | None:
    """Count the files whose credit text or season audio answer an earlier version of the code made, whatever is turned
    on now (:func:`count_files_to_redo` counts the ones a redo reads).

    Args:
        db_path: Path to markers.db. It is opened read-only.

    Returns:
        The number of files, or None when the database is missing or unreadable.
    """
    older = _files_with_older_answers(db_path, list(answer_versions()))
    return None if older is None else len(older)


def count_files_to_redo(db_path: str, settings: GlobalMarkersSettings, configs: list[ServerConfig]) -> int | None:
    """Count the files a ``redo_older`` job over every library reads again.

    Those with an older answer from a detector these settings run, in a library Intro & Credits goes to. The job also
    leaves out a file whose servers all keep their own markers, which only those servers can tell: it stays counted.

    Args:
        db_path: Path to markers.db. It is opened read-only.
        settings: The Intro & Credits settings.
        configs: The configured servers.

    Returns:
        The number of files, or None when the database is missing or unreadable.
    """
    answers = [answer for answer in answer_versions() if answer.asked(settings)]
    older = _files_with_older_answers(db_path, answers)
    return None if older is None else len(paths_with_markers(older, configs))


def _files_with_older_answers(db_path: str, answers: list[AnswerVersion]) -> set[str] | None:
    """The files still on disk with a stored answer older than its version now, whose marker type for that answer is not
    locked. A larger window part of a credit text version alone is not older (the user's setting, not the code).

    Returns:
        Their paths, or None when the database is missing or unreadable.
    """
    if not os.path.isfile(db_path):
        return None
    by_source = {source.value: answer for answer in answers for source in answer.sources}
    marks = ",".join("?" for _ in by_source)
    try:
        conn = sqlite3.connect(f"file:{urllib.parse.quote(os.path.abspath(db_path))}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute(
                "SELECT v.file_id, f.canonical_path, v.source, v.version "
                "FROM evidence_versions v JOIN files f ON f.id = v.file_id "
                f"WHERE v.origin = '' AND f.missing_since IS NULL AND v.source IN ({marks})",
                list(by_source),
            ).fetchall()
            locked = {
                (file_id, mtype) for file_id, mtype in conn.execute("SELECT file_id, type FROM markers WHERE locked=1")
            }
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("Couldn't read markers.db at {}: {}", db_path, exc)
        return None
    older = set()
    for file_id, path, source, stored in rows:
        answer = by_source[source]
        if answer.is_older(stored) and not any((file_id, mtype.value) in locked for mtype in answer.types):
            older.add(path)
    return older
