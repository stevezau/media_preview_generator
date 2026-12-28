"""The versions of the detectors that read the file itself, for deciding whether a stored answer is older.

Every detector and reader stores its version with each answer (``evidence_versions``). A file's next run asks the
chapters, the servers' markers and the online sources again where the answer is from another version
(``pipeline_currency.stale_evidence``, ``pipeline_facts.server_markers_due``). The detectors that read the file itself
(credit text and season audio), listed here, are not asked again for new code: the pipeline holds their older answers
until the user redoes them (``pipeline_facts.answer_counts_as_current``). The decision rules have a version too
(``decide.DECIDE_RULES_VERSION``).
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from loguru import logger

from ..marker_types import SEASON_AUDIO_SOURCES, MarkerType, Source
from ..sqlite_maintenance import open_readonly
from .audio.season_files import SEASON_AUDIO_ANSWER_VERSION, SEASON_AUDIO_CHANGES
from .changes import Change, can_change, steps_from_text
from .credits.detector_due import CREDITS_TEXT_CHANGES, CREDITS_TEXT_VERSION, WINDOW_VERSION_STEP
from .ownership import paths_with_markers
from .settings import GlobalMarkersSettings

if TYPE_CHECKING:
    from ..servers.base import ServerConfig


@dataclass(frozen=True)
class AnswerVersion:
    """A detector that reads the file itself and stores its version with every answer.

    Attributes:
        key: The detector's name, which its steps are stored under (``detector_runs.source``).
        sources: The sources its answers are stored under, which a decided marker names when it rests on one.
        types: The marker types it answers.
        version: Its version now.
        changes: What each version can change (``changes``).
        asked: Whether a run asks it with these settings.
        version_step: A stored version is compared modulo this; 0 compares it whole.
    """

    key: str
    sources: frozenset[Source]
    types: frozenset[MarkerType]
    version: int
    changes: Mapping[int, Change]
    asked: Callable[[GlobalMarkersSettings], bool]
    version_step: int = 0

    def is_older(self, stored: int) -> bool:
        """Whether a stored version is an earlier one of the code. A window part (``version_step``) doesn't count."""
        code, current = self._code_versions(stored)
        return code < current

    def is_worth_a_redo(self, stored: int, steps: str | None, *, found_nothing: bool) -> bool:
        """Whether a version since ``stored`` can change an answer.

        Args:
            stored: The version it was stored at.
            steps: Its steps as stored (``changes.steps_to_text``).
            found_nothing: Whether it found nothing.
        """
        code, current = self._code_versions(stored)
        return can_change(self.changes, code, current, steps_from_text(steps), found_nothing=found_nothing)

    def _code_versions(self, stored: int) -> tuple[int, int]:
        """The code's part of a stored version, and of the version now."""
        step = self.version_step
        return (stored % step, self.version % step) if step else (stored, self.version)

    def older_sql(self, column: str) -> tuple[str, list[int]]:
        """:meth:`is_older` for a column of stored versions, as an SQL condition and its parameters."""
        if self.version_step:
            return f"{column} % ? < ?", [self.version_step, self.version % self.version_step]
        return f"{column} < ?", [self.version]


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
            CREDITS_TEXT_CHANGES,
            asked=lambda settings: settings.reads_credit_text,
            version_step=WINDOW_VERSION_STEP,
        ),
        AnswerVersion(
            "season_audio",
            SEASON_AUDIO_SOURCES,
            frozenset({MarkerType.INTRO}),
            SEASON_AUDIO_ANSWER_VERSION,
            SEASON_AUDIO_CHANGES,
            asked=lambda settings: settings.matches_season_audio,
        ),
    )


def count_files_with_older_answers(db_path: str) -> int | None:
    """Count the files whose credit text or season audio answer an earlier version of the code made and a version since
    can change, whatever is turned on now (:func:`count_files_to_redo` counts the ones a redo reads).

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
    older = older_answer_paths(db_path, settings)
    return None if older is None else len(paths_with_markers(set().union(*older.values()), configs))


def older_answer_paths(db_path: str, settings: GlobalMarkersSettings) -> dict[MarkerType, set[str]] | None:
    """Per marker type, the files with an older answer, from a detector these settings run, that a version since can
    change (``changes``).

    Args:
        db_path: Path to markers.db. It is opened read-only.
        settings: The Intro & Credits settings.

    Returns:
        The paths for each type those detectors answer, or None when the database is missing or unreadable.
    """
    answers = [answer for answer in answer_versions() if answer.asked(settings)]
    return _files_with_older_answers(db_path, answers)


def _files_with_older_answers(db_path: str, answers: list[AnswerVersion]) -> dict[MarkerType, set[str]] | None:
    """The files still on disk with a stored answer older than its version now that a version since can change, whose
    marker type for that answer is not locked. A larger window part of a credit text version alone is not older (the
    user's setting, not the code).

    Returns:
        Their paths per marker type the detectors answer, or None when the database is missing or unreadable.
    """
    if not os.path.isfile(db_path):
        return None
    older: dict[MarkerType, set[str]] = {mtype: set() for answer in answers for mtype in answer.types}
    try:
        conn = open_readonly(db_path)
        try:
            for answer in answers:
                for path in _worth_a_redo(conn, answer):
                    for mtype in answer.types:
                        older[mtype].add(path)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("Couldn't read markers.db at {}: {}", db_path, exc)
        return None
    return older


def _worth_a_redo(conn: sqlite3.Connection, answer: AnswerVersion) -> list[str]:
    """One detector's part of :func:`_files_with_older_answers`."""
    is_older, versions = answer.older_sql("v.version")
    sources = sorted(source.value for source in answer.sources)
    types = sorted(mtype.value for mtype in answer.types)
    # A markers.db no build with steps has opened yet has no column for them.
    has_steps = any(row[1] == "steps" for row in conn.execute("PRAGMA table_info(detector_runs)"))
    steps = "(SELECT steps FROM detector_runs r WHERE r.file_id = v.file_id AND r.source = ?)" if has_steps else "NULL"
    # Credit text's answer that a credits chapter sits on story starts at the file's end: it found no credits
    # (``store_rows.EvidenceRow.found_nothing``).
    found_nothing = (
        "NOT EXISTS (SELECT 1 FROM evidence e WHERE e.file_id = v.file_id AND e.origin = '' "
        f"AND e.source IN ({_marks(sources)}) AND e.start_ms IS NOT NULL AND e.start_ms IS NOT f.duration_ms)"
    )
    # A row per kind of answer: each row costs a turn of the GIL, so a row per file takes a minute while jobs run.
    kinds = conn.execute(
        f"SELECT v.version, {steps}, {found_nothing}, json_group_array(f.canonical_path) "
        "FROM evidence_versions v JOIN files f ON f.id = v.file_id "
        f"WHERE v.origin = '' AND f.missing_since IS NULL AND v.source IN ({_marks(sources)}) AND {is_older} "
        f"AND NOT EXISTS (SELECT 1 FROM markers m WHERE m.file_id = v.file_id AND m.locked = 1 "
        f"AND m.type IN ({_marks(types)})) GROUP BY 1, 2, 3",
        [*([answer.key] if has_steps else []), *sources, *sources, *versions, *types],
    )
    return [
        path
        for version, steps_text, nothing, paths in kinds
        if answer.is_worth_a_redo(version, steps_text, found_nothing=bool(nothing))
        for path in json.loads(paths)
    ]


def _marks(values: list[str]) -> str:
    return ",".join("?" for _ in values)
