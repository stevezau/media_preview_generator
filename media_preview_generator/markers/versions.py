"""The versions of the detectors and readers whose stored answers carry one, for deciding whether an answer is older.

Every detector and reader stores its version with each answer (``evidence_versions``). A file's next run asks the
chapters, the servers' markers and the online sources again where the answer is from another version
(``pipeline._stale_evidence``, ``_server_markers_due``). The detectors that read the file itself (credit text and season
audio) are not asked again for new code: the pipeline holds their older answers until the user redoes them
(``pipeline._answer_counts_as_current``). The decision rules have a version too (``decide.DECIDE_RULES_VERSION``).
"""

from __future__ import annotations

import os
import sqlite3
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass

from loguru import logger

from .audio.season import SEASON_AUDIO_ANSWER_VERSION
from .credits.detector import _WINDOW_VERSION_STEP, CREDITS_TEXT_VERSION
from .models import SERVER_SOURCES, MarkerType, Source
from .pipeline import PARSER_VERSIONS
from .settings import GlobalMarkersSettings, get_global_settings
from .sources.chapters import CHAPTER_RULES_VERSION
from .sources.server_markers import READER_VERSION

_EVERY_TYPE = frozenset(MarkerType)


@dataclass(frozen=True)
class AnswerVersion:
    """A detector or reader that stores its version with every answer.

    Attributes:
        key: The detector's or reader's name.
        sources: The sources its answers are stored under, which a decided marker names when it rests on one.
        types: The marker types it answers.
        version: Its version now.
        version_step: A stored version is compared modulo this; 0 compares it whole.
        asked: For a detector that reads the file itself, whether a run asks it with these settings; None for the
            readers, whose older answers the next run asks again without being told.
    """

    key: str
    sources: frozenset[Source]
    types: frozenset[MarkerType]
    version: int
    version_step: int = 0
    asked: Callable[[GlobalMarkersSettings], bool] | None = None


def answer_versions() -> tuple[AnswerVersion, ...]:
    """Every detector and reader whose answers carry a version, at its version now.

    Season audio's includes its end-picture check's (``SEASON_AUDIO_ANSWER_VERSION``), and credit text's stored version
    carries the user's window above ``_WINDOW_VERSION_STEP`` (``credits.detector.credits_answer_version``).

    Returns:
        The detectors and readers.
    """
    return (
        AnswerVersion(
            "credits_text",
            frozenset({Source.CREDITS_TEXT}),
            frozenset({MarkerType.CREDITS}),
            CREDITS_TEXT_VERSION,
            _WINDOW_VERSION_STEP,
            asked=lambda settings: settings.detect_credits and settings.source_enabled(Source.CREDITS_TEXT.value),
        ),
        AnswerVersion(
            "season_audio",
            frozenset({Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS}),
            frozenset({MarkerType.INTRO}),
            SEASON_AUDIO_ANSWER_VERSION,
            asked=lambda settings: settings.detect_intro and settings.source_enabled(Source.SEASON_AUDIO.value),
        ),
        AnswerVersion("server_markers", SERVER_SOURCES, _EVERY_TYPE, READER_VERSION),
        AnswerVersion("chapters", frozenset({Source.CHAPTERS}), _EVERY_TYPE, CHAPTER_RULES_VERSION),
        *(
            AnswerVersion(source.value, frozenset({source}), _EVERY_TYPE, version)
            for source, version in PARSER_VERSIONS.items()
        ),
    )


def count_files_with_older_answers(db_path: str) -> int | None:
    """Count the files whose credit text or season audio answer an earlier version of the code made.

    Counts what a ``redo_older`` job would read again: files still on disk with a stored answer older than the current
    version, from a detector the saved settings still ask, whose marker type for that answer is not locked. A larger
    window part of a credit text version alone is not older (the user's setting, not the code).

    Args:
        db_path: Path to markers.db. It is opened read-only.

    Returns:
        The number of files, or None when the database is missing or unreadable.
    """
    if not os.path.isfile(db_path):
        return None
    settings = get_global_settings()
    by_source = {
        source.value: answer
        for answer in answer_versions()
        if answer.asked is not None and answer.asked(settings)
        for source in answer.sources
    }
    if not by_source:
        return 0
    marks = ",".join("?" for _ in by_source)
    try:
        conn = sqlite3.connect(f"file:{urllib.parse.quote(os.path.abspath(db_path))}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute(
                "SELECT v.file_id, v.source, v.version FROM evidence_versions v JOIN files f ON f.id = v.file_id "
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
    for file_id, source, stored in rows:
        answer = by_source[source]
        code = stored % answer.version_step if answer.version_step else stored
        current = answer.version % answer.version_step if answer.version_step else answer.version
        if code < current and not any((file_id, mtype.value) in locked for mtype in answer.types):
            older.add(file_id)
    return len(older)
