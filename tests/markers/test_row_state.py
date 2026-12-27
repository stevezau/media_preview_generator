"""An evidence row's state is stored as an id beside its sentence; a row without one is read from the sentence."""

import sqlite3

import pytest

from media_preview_generator.marker_types import Candidate, MarkerType, Source
from media_preview_generator.markers.decision_rules import RowState
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.store_files import FileIdentity

# The sentences 5.6.1 and older stored, word for word. Those rows have no id, so these never change.
SENTENCES = {
    "made_for_earlier_file": "Made for an earlier file at this path (the file was replaced since); not a second opinion",
    "staleness_unknown": "Plex couldn't tell yet whether these markers were made for this file; asked again",
    "unusable": (
        "Couldn't read this server's markers, they may describe another cut, or its library hides a type in Plex"
    ),
    "plugins_unknown": "Couldn't read this server's plugins, so its markers aren't used",
    "ours_shown": "This server shows our markers now; what an older version read from it isn't used",
    "ours_on_item": "This server's item may show our markers now; what an older version read from it isn't used",
    "credit_roll": "The credit roll: the last credits section the reader found",
    "name_shown": "The show's name is on screen",
    "name_not_shown": "No frame shows the show's name on its own",
}
FLAGS = {
    "made_for_earlier_file": {"stale": True},
    "credit_roll": {"credit_roll": True},
    "name_shown": {"shows_name": True},
    "name_not_shown": {"shows_name": False},
}


def _candidate(**fields) -> Candidate:
    return Candidate(MarkerType.CREDITS, 900_000, 950_000, Source.CREDITS_TEXT, **fields)


def _file(store: MarkerStore) -> int:
    identity = FileIdentity("/media/a.mkv", size=1, mtime_ns=1)
    return store.upsert_file(identity, duration_ms=1_000_000, season_key=None, is_movie=False).id


def _fill(store: MarkerStore) -> int:
    """One row per state (keyed by the state's id), plus a lookup's own words and a plain candidate."""
    file_id = _file(store)
    for state in RowState:
        if state.value in FLAGS:
            store.replace_evidence(file_id, Source.CREDITS_TEXT, [_candidate(**FLAGS[state.value])], origin=state.value)
        else:
            store.replace_evidence(file_id, Source.SERVER_MARKERS, [], origin=state.value, state=state)
    store.replace_evidence(file_id, Source.INTRODB, [], detail="IntroDB has no entry for this episode")
    store.replace_evidence(file_id, Source.CHAPTERS, [_candidate()])
    return file_id


def _sql(path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(path)
    with conn:
        rows = conn.execute(sql).fetchall()
    conn.close()
    return rows


def test_every_state_keeps_its_sentence_and_id():
    assert {state.value: state.phrase for state in RowState} == SENTENCES


def test_each_state_is_stored_as_its_id_beside_the_same_sentence(tmp_path):
    path = tmp_path / "markers.db"
    store = MarkerStore(str(path))
    file_id = _fill(store)

    stored = set(_sql(path, "SELECT origin, state, detail FROM evidence"))

    assert stored == {(value, value, sentence) for value, sentence in SENTENCES.items()} | {
        ("", None, "IntroDB has no entry for this episode"),
        ("", None, ""),
    }
    flagged = {c.origin: c for c in store.get_evidence(file_id) if c.origin}
    assert flagged == {value: _candidate(**flags, origin=value) for value, flags in FLAGS.items()}


def test_a_database_from_before_the_column_reads_the_same_and_is_not_rewritten(tmp_path):
    path = tmp_path / "markers.db"
    store = MarkerStore(str(path))
    file_id = _fill(store)
    rows, candidates = store.evidence_rows(file_id), store.get_evidence(file_id)
    _sql(path, "ALTER TABLE evidence DROP COLUMN state")
    before = _sql(path, "SELECT * FROM evidence ORDER BY id")

    reopened = MarkerStore(str(path))

    # Every reader takes these two lists, so nothing is due, changed or published because of the column.
    assert reopened.evidence_rows(file_id) == rows
    assert reopened.get_evidence(file_id) == candidates
    assert {row.state for row in rows} == {*RowState, None}
    assert _sql(path, "SELECT state FROM evidence") == [(None,)] * len(before)
    assert [row[:-1] for row in _sql(path, "SELECT * FROM evidence ORDER BY id")] == before


@pytest.mark.parametrize("sentence", ["", "made for an earlier file", "The show's name is on screen."])
def test_an_older_row_with_other_words_has_no_state(tmp_path, sentence):
    store = MarkerStore(str(tmp_path / "markers.db"))
    file_id = _file(store)
    store.replace_evidence(file_id, Source.INTRODB, [], detail=sentence)

    assert [row.state for row in store.evidence_rows(file_id)] == [None]


def test_an_id_from_a_newer_version_is_left_out(tmp_path):
    path = tmp_path / "markers.db"
    file_id = _fill(MarkerStore(str(path)))
    _sql(path, "UPDATE evidence SET state = 'from_the_future' WHERE state IS NOT NULL")

    assert {row.state for row in MarkerStore(str(path)).evidence_rows(file_id)} == {None}
