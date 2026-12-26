"""The versions of the detectors that read the file itself, for deciding whether a stored answer is older.

Every detector and reader stores its version with each answer (``evidence_versions``). A file's next run asks the
chapters, the servers' markers and the online sources again where the answer is from another version
(``pipeline_currency.stale_evidence``, ``pipeline_facts.server_markers_due``). The detectors that read the file itself
(credit text and season audio), listed here, are not asked again for new code: the pipeline holds their older answers
until the user redoes them (``pipeline_facts.answer_counts_as_current``). The decision rules have a version too
(``decide.DECIDE_RULES_VERSION``).
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from loguru import logger

from ..marker_types import SEASON_AUDIO_SOURCES, MarkerType, Source
from ..sqlite_maintenance import open_readonly
from .audio.season_files import SEASON_AUDIO_ANSWER_VERSION
from .credits.detector_due import CREDITS_TEXT_VERSION, WINDOW_VERSION_STEP
from .decide_model import DecisionStatus
from .outcomes import is_kept_own
from .ownership import paths_with_markers
from .settings import GlobalMarkersSettings
from .store_rows import decision_said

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
    carries the user's window above ``WINDOW_VERSION_STEP`` (``credits.detector_due.credits_answer_version``).

    Returns:
        The detectors.
    """
    return (
        AnswerVersion(
            "credits_text",
            frozenset({Source.CREDITS_TEXT}),
            frozenset({MarkerType.CREDITS}),
            CREDITS_TEXT_VERSION,
            asked=lambda settings: settings.reads_credit_text,
            version_step=WINDOW_VERSION_STEP,
        ),
        AnswerVersion(
            "season_audio",
            SEASON_AUDIO_SOURCES,
            frozenset({MarkerType.INTRO}),
            SEASON_AUDIO_ANSWER_VERSION,
            asked=lambda settings: settings.matches_season_audio,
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
    return None if older is None else len(set().union(*older.values()))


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
    older = _files_with_older_answers(db_path, _asked_answers(settings))
    return None if older is None else len(paths_with_markers(set().union(*older.values()), configs))


def older_answer_paths(db_path: str, settings: GlobalMarkersSettings) -> dict[MarkerType, set[str]] | None:
    """Per marker type, the files with an older answer that a redo would read again.

    Args:
        db_path: Path to markers.db. It is opened read-only.
        settings: The Intro & Credits settings; only the detectors they run count.

    Returns:
        The paths for each type those detectors answer, leaving out a type that was left to the servers' own markers
        (a redo never reads it again), or None when the database is missing or unreadable.
    """
    return _files_with_older_answers(db_path, _asked_answers(settings), leave_kept_own=True)


def _asked_answers(settings: GlobalMarkersSettings) -> list[AnswerVersion]:
    return [answer for answer in answer_versions() if answer.asked(settings)]


def _files_with_older_answers(
    db_path: str, answers: list[AnswerVersion], *, leave_kept_own: bool = False
) -> dict[MarkerType, set[str]] | None:
    """The files still on disk with a stored answer older than its version now, whose marker type for that answer is not
    locked. A larger window part of a credit text version alone is not older (the user's setting, not the code).

    Args:
        db_path: Path to markers.db.
        answers: The detectors to look at.
        leave_kept_own: Also leave out a type whose decision is that every server keeps its own marker.

    Returns:
        Their paths per marker type the detectors answer, or None when the database is missing or unreadable.
    """
    if not os.path.isfile(db_path):
        return None
    by_source = {source.value: answer for answer in answers for source in answer.sources}
    marks = ",".join("?" for _ in by_source)
    try:
        conn = open_readonly(db_path)
        conn.row_factory = sqlite3.Row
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
            kept_own = set()
            if leave_kept_own:
                decisions = conn.execute(
                    "SELECT file_id, type, reason, rule, notes, shortening_servers FROM decisions WHERE status=?",
                    (DecisionStatus.DISABLED.value,),
                )
                kept_own = {
                    (row["file_id"], row["type"])
                    for row in decisions
                    if is_kept_own(DecisionStatus.DISABLED, decision_said(row).rule)
                }
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("Couldn't read markers.db at {}: {}", db_path, exc)
        return None
    older: dict[MarkerType, set[str]] = {mtype: set() for answer in answers for mtype in answer.types}
    for file_id, path, source, stored in rows:
        answer = by_source[source]
        if answer.is_older(stored) and not any((file_id, mtype.value) in locked for mtype in answer.types):
            for mtype in answer.types:
                if (file_id, mtype.value) not in kept_own:
                    older[mtype].add(path)
    return older
