"""The versions of the detectors and readers whose stored answers carry one, for deciding whether an answer is older.

Every detector and reader stores its version with each answer (``evidence_versions``), and a file's run asks again an
answer from another version (``pipeline._detector_pending``, ``_stale_evidence``, ``_server_markers_due``). Files are
refreshed by their next manual or scheduled run.

A detector that reads the file itself and checks what other sources decided (credit text moves a credits chapter's
start and wins an online start, season audio checks an intro chapter and a lone online answer) marks its version
``checks_others``: its older answer matters for an unlocked decided type whatever decided it. The decision rules have a
version too (``decide.DECIDE_RULES_VERSION``).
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
from .models import SERVER_SOURCES, MarkerType, Source
from .ownership import paths_with_markers
from .pipeline import PARSER_VERSIONS
from .sources.chapters import CHAPTER_RULES_VERSION
from .sources.server_markers import READER_VERSION

if TYPE_CHECKING:
    from ..servers.base import ServerConfig
    from .settings import GlobalMarkersSettings

_EVERY_TYPE = frozenset(MarkerType)

# The answers of the detectors that read the file itself, which a new version of the code doesn't ask again on its own:
# an upgrade holds them until the user redoes them (``PipelineContext.redo_older``).
EXPENSIVE_KEYS = frozenset({"credits_text", "season_audio"})


@dataclass(frozen=True)
class AnswerVersion:
    """A detector or reader that stores its version with every answer.

    Attributes:
        key: Its name in ``version_reruns``.
        sources: The sources its answers are stored under, which a decided marker names when it rests on one.
        types: The marker types it answers.
        version: Its version now.
        version_step: A stored version is compared modulo this; 0 compares it whole.
        asked: Whether a run asks it with these settings.
        checks_others: Its answer checks decisions other sources made, so its older answer lists a file whatever
            decided the type (credit text and season audio).
    """

    key: str
    sources: frozenset[Source]
    types: frozenset[MarkerType]
    version: int
    version_step: int = 0
    asked: Callable[[GlobalMarkersSettings], bool] | None = None
    checks_others: bool = False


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
            checks_others=True,
        ),
        AnswerVersion(
            "season_audio",
            frozenset({Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS}),
            frozenset({MarkerType.INTRO}),
            SEASON_AUDIO_ANSWER_VERSION,
            asked=lambda settings: settings.detect_intro and settings.source_enabled(Source.SEASON_AUDIO.value),
            checks_others=True,
        ),
        AnswerVersion("server_markers", SERVER_SOURCES, _EVERY_TYPE, READER_VERSION),
        AnswerVersion("chapters", frozenset({Source.CHAPTERS}), _EVERY_TYPE, CHAPTER_RULES_VERSION),
        *(
            AnswerVersion(source.value, frozenset({source}), _EVERY_TYPE, version)
            for source, version in PARSER_VERSIONS.items()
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
    older = _files_with_older_answers(db_path, _expensive_answers())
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
    answers = [answer for answer in _expensive_answers() if answer.asked is None or answer.asked(settings)]
    older = _files_with_older_answers(db_path, answers)
    return None if older is None else len(paths_with_markers(older, configs))


def _expensive_answers() -> list[AnswerVersion]:
    return [answer for answer in answer_versions() if answer.key in EXPENSIVE_KEYS]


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
        code = stored % answer.version_step if answer.version_step else stored
        current = answer.version % answer.version_step if answer.version_step else answer.version
        if code < current and not any((file_id, mtype.value) in locked for mtype in answer.types):
            older.add(path)
    return older
