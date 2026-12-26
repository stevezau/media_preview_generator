"""The rule ids behind a decision's reason: what each sentence stands for, and that they survive markers.db."""

import sqlite3

import pytest

from media_preview_generator.markers import pipeline_currency
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.decision_rules import Note, Rule
from media_preview_generator.markers.models import FileIdentity, Marker, MarkerType
from media_preview_generator.markers.outcomes import is_kept_own
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.store_rows import read_sentence

# Every sentence the rules write, and the wordings code accepts.
SENTENCES = [
    ("locked by user", Rule.LOCKED),
    ("unlocked; the next job decides this type again", Rule.UNLOCKED),
    ("detection off", Rule.DETECTION_OFF),
    ("kept Plex's own marker", Rule.KEPT_OWN),
    ("kept Plex's and Emby's own markers", Rule.KEPT_OWN),
    ("carried over from the file it replaced (same length)", Rule.CARRIED_OVER),
    ("kept: published before a rule change; today's rules: no evidence", Rule.KEPT_BEFORE_RULE_CHANGE),
    ("no evidence", Rule.NO_EVIDENCE),
    ("1 answer failed the sanity checks: its times can't be right for this file", Rule.SANITY_FAILED),
    ("3 answers failed the sanity checks: their times can't be right for this file", Rule.SANITY_FAILED),
    (
        f"{Rule.HEARD_OPENING.phrase}; 2 answers failed the sanity checks: their times can't be right for this file",
        Rule.HEARD_OPENING,
    ),
    ("an intro after 35% of the file needs a second proof", Rule.LATE_NEEDS_PROOF),
    ("chapters", Rule.CHAPTERS),
    ("chapters, credit text agrees", Rule.CHAPTERS_CONFIRMED),
    ("chapters contradicted by agreeing sources: introdb, skipdb", Rule.CHAPTERS_CONTRADICTED),
    ("chapters contradicted by SkipDB; waiting for credit text to check them", Rule.TEXT_CHECKS_CHAPTER),
    ("credit text and agreeing sources contradict the chapters: skipdb, credits_text", Rule.TEXT_OVER_CHAPTER),
    ("chapters, the start moved to the credit roll the frames show", Rule.TEXT_MOVES_CHAPTER),
    ("chapters contradicted by an online answer; waiting for season audio to check them", Rule.AUDIO_CHECKS_CHAPTER),
    ("Intro chapter is much longer than the rest of the season's", Rule.LONG_INTRO_CHAPTER),
    ("people talk over the credits chapter until it ends, so there are no credits to skip", Rule.CHAPTER_OVER_STORY),
    ("sources agree: introdb, season_audio", Rule.SOURCES_AGREE),
    ("single source (credits_text)", Rule.SINGLE_SOURCE),
    ("single source (credits_text); sources disagree on the other edge", Rule.SINGLE_SOURCE),
    ("single source (chapters); agreeing sources disagree on the other edge", Rule.SINGLE_SOURCE),
    ("single source (credits_text); sources disagree: skipdb, credits_text", Rule.SINGLE_SOURCE),
    ("only IntroDB has the intro; an online answer needs a check against the file", Rule.LONE_ANSWER),
    (
        "only season audio found the intro; matching audio needs another source to agree",
        Rule.LONE_ANSWER,
    ),
    ("source disagrees with itself", Rule.SOURCE_DISAGREES_WITH_ITSELF),
    ("sources disagree on the other edge", Rule.OTHER_EDGE_DISAGREES),
    ("agreeing sources disagree on the other edge", Rule.AGREEING_OTHER_EDGE_DISAGREES),
    ("agreeing sources conflict: IntroDB/TheIntroDB vs SkipDB", Rule.SOURCES_CONFLICT),
    ("sources disagree: chapters, introdb", Rule.SOURCES_DISAGREE),
    (
        "Season audio and a server's own marker agree, but both come from matching audio; needs another source",
        Rule.AUDIO_AND_SERVER_ONLY,
    ),
    ("agreeing sources contradict the result: SkipDB", Rule.RESULT_CONTRADICTED),
    ("two other episodes of the season confirm the opening; chapters", Rule.SEASON_CONFIRMED),
    (
        "IntroDB or TheIntroDB lists an opening that runs on a few seconds past the one season audio found; x",
        Rule.LISTED_PAST,
    ),
    ("the show's name is on screen during or just after the opening season audio found; x", Rule.NAME_SHOWN),
    ("two other episodes of the show play the same sound after their opening scene; x", Rule.PLAYS_LATER),
    ("two other episodes of the season play the sound of the opening IntroDB or TheIntroDB lists; x", Rule.HEARD_OPENING),
    (
        "only season audio found an intro, 10 to 20 s at the very start of the file, which can be a logo; the show's"
        " name on screen, IntroDB, TheIntroDB or the show's other episodes need to confirm it",
        Rule.UNCONFIRMED_OPENING,
    ),
    (
        "SkipDB has exactly the same intro times as IntroDB or TheIntroDB, so one copied the other, and no other"
        " episode of the season has that sound",
        Rule.COPIED_OPENING,
    ),
    ("two other episodes of the show have the same sound as their intro; x", Rule.KNOWN_TITLES),
    ("another episode of the season has the same pictures as its intro; x", Rule.KNOWN_PICTURES),
    ("intro and recap overlap", Rule.INTRO_RECAP_OVERLAP),
    ("the intro it overlapped gave way to one later in the file", Rule.RECAP_BACK),
    ("season audio heard the titles elsewhere, so the times listed online don't count; x", Rule.HEARD_OVER_LISTED),
    ("the times listed online are off by the same amount here and in two other episodes of the season; x",
     Rule.LISTING_MOVED),
]  # fmt: skip

NOTED = [
    (
        "sources disagree on where the titles start or end, so only the part they share counts: IntroDB and SkipDB",
        Rule.SHARED_PART,
        {Note.SHARED_PART},
        (),
    ),
    (
        "sources disagree on where the credits start, so the latest start counts: chapters and SkipDB",
        Rule.LATEST_START,
        {Note.LATEST_START},
        (),
    ),
    (
        "season audio and agreeing sources contradict the chapters: introdb, season_audio",
        Rule.AUDIO_OVER_CHAPTER,
        {Note.AUDIO_OVER_CHAPTER},
        (),
    ),
    (
        "two other episodes of the show play the sound of the titles listed online; an intro later in the file: introdb",
        Rule.LISTED_TITLES,
        {Note.LATE_INTRO},
        (),
    ),
    (
        "two other episodes of the show play the sound of this file's intro chapter; an intro later in the file: x",
        Rule.LISTED_CHAPTER,
        {Note.LATE_INTRO},
        (),
    ),
    (
        "two separate sources agree on an intro later in the file: introdb, skipdb",
        Rule.LATE_SOURCES,
        {Note.LATE_INTRO},
        (),
    ),
    (
        "the show's name is on screen where an intro is listed; an intro later in the file: season_audio",
        Rule.LATE_NAME,
        {Note.LATE_INTRO},
        (),
    ),
    (
        "sources agree: skipdb, credits_text; start from credit text",
        Rule.SOURCES_AGREE,
        {Note.START_FROM_TEXT},
        (),
    ),
    ("chapters; start shortened to the server's own marker", Rule.CHAPTERS, {Note.SHORTENED}, ()),
    (
        "chapters; start shortened to the server's own marker (plex-1, emby-2); plus 2 later sections from server"
        " markers",
        Rule.CHAPTERS,
        {Note.SHORTENED, Note.LATER_SECTIONS},
        ("plex-1", "emby-2"),
    ),
    ("chapters; plus 1 later section from server markers", Rule.CHAPTERS, {Note.LATER_SECTIONS}, ()),
    ("credits: 2 sections from credit text (directed)", Rule.CREDIT_SECTIONS, set(), ()),
    (
        "the times listed online are off by the same amount here and in two other episodes of the season; sources"
        " disagree on where the titles start or end, so only the part they share counts: IntroDB and SkipDB",
        Rule.LISTING_MOVED,
        {Note.SHARED_PART},
        (),
    ),
    (
        "kept: published before a rule change; today's rules: season audio and agreeing sources contradict the"
        " chapters: introdb, season_audio",
        Rule.KEPT_BEFORE_RULE_CHANGE,
        {Note.AUDIO_OVER_CHAPTER},
        (),
    ),
]


@pytest.mark.parametrize(("sentence", "rule"), SENTENCES)
def test_a_stored_sentence_reads_as_its_rule(sentence, rule):
    assert read_sentence(sentence).rule is rule


@pytest.mark.parametrize(("sentence", "rule", "notes", "servers"), NOTED)
def test_a_stored_sentence_reads_with_its_notes(sentence, rule, notes, servers):
    assert read_sentence(sentence) == (rule, frozenset(notes), servers)


def test_the_table_has_every_rule():
    assert {rule for _, rule in SENTENCES} | {rule for _, rule, _, _ in NOTED} == set(Rule)


@pytest.mark.parametrize(
    "sentence",
    [
        "no evidence yet",
        "intro and recap overlap; x",
        "chapters and more",
        "kept Plex's marker",
        "an older sentence nothing asks about",
    ],
)
def test_a_sentence_that_only_looks_like_a_rules_reads_as_none(sentence):
    assert read_sentence(sentence).rule is None


def test_ids_are_unique():
    assert len(Rule) == len({rule.phrase for rule in Rule}) == len(Rule.__members__)


@pytest.fixture
def store(tmp_path):
    return MarkerStore(str(tmp_path / "markers.db"))


@pytest.fixture
def file_id(store):
    return _add_file(store)


def _add_file(store):
    identity = FileIdentity("/media/a.mkv", size=1, mtime_ns=1)
    return store.upsert_file(identity, duration_ms=1_000_000, season_key=None, is_movie=False).id


def _shortened():
    marker = Marker(MarkerType.CREDITS, 900_000, 990_000, ("chapters", "server_markers"))
    return TypeDecision(
        MarkerType.CREDITS,
        DecisionStatus.DECIDED,
        (marker,),
        None,
        "chapters; start shortened to the server's own marker (plex-1)",
        rule=Rule.CHAPTERS,
        notes=frozenset({Note.SHORTENED}),
        shortening_servers=("plex-1",),
    )


def _set(store, sql, *args):
    conn = sqlite3.connect(store.db_path)
    with conn:
        conn.execute(sql, args)
    conn.close()


def test_the_ids_round_trip_through_the_store(store, file_id):
    store.save_decisions(file_id, {MarkerType.CREDITS: _shortened()}, settings_fingerprint="f")
    row = store.get_decisions(file_id)[MarkerType.CREDITS]
    assert (row.rule, row.notes, row.shortening_servers) == (Rule.CHAPTERS, {Note.SHORTENED}, ("plex-1",))


def test_the_ids_are_read_from_their_columns_not_the_sentence(store, file_id):
    store.save_decisions(file_id, {MarkerType.CREDITS: _shortened()}, settings_fingerprint="f")
    _set(store, "UPDATE decisions SET reason=?", "worded another way")
    row = store.get_decisions(file_id)[MarkerType.CREDITS]
    assert (row.rule, row.notes) == (Rule.CHAPTERS, {Note.SHORTENED})


def test_a_row_without_a_rule_is_read_from_its_sentence_and_doesnt_count_as_changed(store, file_id):
    decision = _shortened()
    store.save_decisions(file_id, {MarkerType.CREDITS: decision}, settings_fingerprint="f")
    _set(store, "UPDATE decisions SET rule=NULL, notes='[]', shortening_servers='[]'")
    rows = store.get_decisions(file_id)
    row = rows[MarkerType.CREDITS]
    assert (row.rule, row.notes, row.shortening_servers) == (Rule.CHAPTERS, {Note.SHORTENED}, ("plex-1",))
    assert not pipeline_currency.decisions_changed(store, file_id, rows, {MarkerType.CREDITS: decision}, "f")


def test_ids_a_newer_version_wrote_are_left_out(store, file_id):
    store.save_decisions(file_id, {MarkerType.CREDITS: _shortened()}, settings_fingerprint="f")
    _set(store, "UPDATE decisions SET rule='not_yet_invented', notes='[\"shortened\", \"nor_this\"]'")
    row = store.get_decisions(file_id)[MarkerType.CREDITS]
    assert (row.rule, row.notes) == (None, {Note.SHORTENED})


@pytest.mark.parametrize("write", ["lock", "unlock"])
def test_the_inspectors_writes_carry_their_rule(store, file_id, write):
    store.save_user_markers(file_id, [Marker(MarkerType.INTRO, 1_000, 9_000, ("user",))], settings_fingerprint="f")
    if write == "unlock":
        store.unlock_markers(file_id, [MarkerType.INTRO])
    conn = sqlite3.connect(store.db_path)
    stored = conn.execute("SELECT rule FROM decisions").fetchone()[0]
    conn.close()
    assert stored == (Rule.LOCKED if write == "lock" else Rule.UNLOCKED)


def test_a_database_from_before_the_columns_gains_them_and_its_kept_rows_read(tmp_path):
    path = str(tmp_path / "markers.db")
    old = MarkerStore(path)
    file_id = _add_file(old)
    kept = TypeDecision(MarkerType.INTRO, DecisionStatus.DISABLED, (), None, "kept Plex's own marker")
    old.save_decisions(file_id, {MarkerType.INTRO: kept}, settings_fingerprint="f")
    old.close()
    conn = sqlite3.connect(path)
    with conn:
        for column in ("rule", "notes", "shortening_servers"):
            conn.execute(f"ALTER TABLE decisions DROP COLUMN {column}")
    conn.close()

    row = MarkerStore(path).get_decisions(file_id)[MarkerType.INTRO]

    assert is_kept_own(row.status, row.rule)
