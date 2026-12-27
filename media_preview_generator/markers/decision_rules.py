"""The ids of the rules behind a marker decision and of a stored answer's state, and the sentence each stands for.

Code asks a decision for its rule and notes, and a stored answer for its state, never for the words of the sentence:
the sentence is written here once and can change without changing a rule. markers.db stores the ids, so an id never
changes meaning.
"""

from __future__ import annotations

from enum import StrEnum


class Rule(StrEnum):
    """How a type was decided, or why it wasn't: what its reason starts with.

    ``phrase`` is that start of the reason. A phrase with ``{placeholders}`` is filled in where the decision is made.
    """

    phrase: str

    def __new__(cls, value: str, phrase: str) -> Rule:
        member = str.__new__(cls, value)
        member._value_ = value
        member.phrase = phrase
        return member

    # Set by the user, by settings, or by a run that leaves the type alone.
    LOCKED = "locked", "locked by user"
    UNLOCKED = "unlocked", "unlocked; the next job decides this type again"
    DETECTION_OFF = "detection_off", "detection off"
    KEPT_OWN = "kept_own", "kept {owners} own marker{plural}"
    CARRIED_OVER = "carried_over", "carried over from the file it replaced (same length)"
    # A decided type whose published marker today's rules would leave without one keeps it, until new or changed
    # evidence contradicts it (``decide.keep_published``).
    KEPT_BEFORE_RULE_CHANGE = "kept_before_rule_change", "kept: published before a rule change"

    # Nothing to go on.
    NO_EVIDENCE = "no_evidence", "no evidence"
    SANITY_FAILED = (
        "sanity_failed",
        "{count} {answers} failed the sanity checks: {their} times can't be right for this file",
    )
    # An intro whose every answer is refused only for starting after 35% of the file, and nothing else proves it.
    LATE_NEEDS_PROOF = "late_needs_proof", "an intro after {percent}% of the file needs a second proof"

    # Chapters (rule 3).
    CHAPTERS = "chapters", "chapters"
    CHAPTERS_CONFIRMED = "chapters_confirmed", "chapters, {labels} agrees"
    CHAPTERS_CONTRADICTED = "chapters_contradicted", "chapters contradicted by agreeing sources"
    # A SkipDB answer against a credits chapter nothing else agrees with has credit text read the file's frames; credit
    # text with an independent source outvotes the chapter.
    TEXT_CHECKS_CHAPTER = (
        "text_checks_chapter",
        "chapters contradicted by SkipDB; waiting for credit text to check them",
    )
    TEXT_OVER_CHAPTER = "text_over_chapter", "credit text and agreeing sources contradict the chapters: "
    TEXT_MOVES_CHAPTER = "text_moves_chapter", "chapters, the start moved to the credit roll the frames show"
    # The same for an intro chapter: an online answer ending inside it (one release's ran 28 s into the episode, where
    # IntroDB ended at the title card) has season audio read the file, and season audio with an independent source
    # outvotes the chapter wherever it lies.
    AUDIO_CHECKS_CHAPTER = (
        "audio_checks_chapter",
        "chapters contradicted by an online answer; waiting for season audio to check them",
    )
    AUDIO_OVER_CHAPTER = "audio_over_chapter", "season audio and agreeing sources contradict the chapters: "
    LONG_INTRO_CHAPTER = "long_intro_chapter", "Intro chapter is much longer than the rest of the season's"
    # A credits chapter gives no credits when people talk behind the names on it until they end
    # (``decide_chapters.chapter_over_story``).
    CHAPTER_OVER_STORY = (
        "chapter_over_story",
        "people talk over the credits chapter until it ends, so there are no credits to skip",
    )

    # Sources (rules 4 to 8).
    SOURCES_AGREE = "sources_agree", "sources agree: "
    SINGLE_SOURCE = "single_source", "single source ({source})"
    LONE_ANSWER = "lone_answer", "only {names} {found} the {type}; {why}"
    SOURCE_DISAGREES_WITH_ITSELF = "source_disagrees_with_itself", "source disagrees with itself"
    OTHER_EDGE_DISAGREES = "other_edge_disagrees", "sources disagree on the other edge"
    AGREEING_OTHER_EDGE_DISAGREES = "agreeing_other_edge_disagrees", "agreeing sources disagree on the other edge"
    SOURCES_CONFLICT = "sources_conflict", "agreeing sources conflict"
    SOURCES_DISAGREE = "sources_disagree", "sources disagree: "
    AUDIO_AND_SERVER_ONLY = (
        "audio_and_server_only",
        "Season audio and a server's own marker agree, but both come from matching audio; needs another source",
    )
    RESULT_CONTRADICTED = "result_contradicted", "agreeing sources contradict the result"
    # An intro season audio and another source have, but start or end apart.
    SHARED_PART = (
        "shared_part",
        "sources disagree on where the titles start or end, so only the part they share counts",
    )
    # Credits whose agreeing sources and chapter start apart.
    LATEST_START = "latest_start", "sources disagree on where the credits start, so the latest start counts"
    CREDIT_SECTIONS = "credit_sections", "credits: {n} sections from credit text"

    # A short opening at the file's start, confirmed.
    SEASON_CONFIRMED = "season_confirmed", "two other episodes of the season confirm the opening"
    # A listing that runs on past it.
    LISTED_PAST = (
        "listed_past",
        "IntroDB or TheIntroDB lists an opening that runs on a few seconds past the one season audio found",
    )
    # Its own frames (``Candidate.shows_name``).
    NAME_SHOWN = "name_shown", "the show's name is on screen during or just after the opening season audio found"
    # Where else its sound plays (``DecisionContext.opening_plays_later``).
    PLAYS_LATER = "plays_later", "two other episodes of the show play the same sound after their opening scene"
    # Two other episodes playing the sound of a listing (``DecisionContext.heard_opening``).
    HEARD_OPENING = (
        "heard_opening",
        "two other episodes of the season play the sound of the opening IntroDB or TheIntroDB lists",
    )
    UNCONFIRMED_OPENING = (
        "unconfirmed_opening",
        "only season audio found an intro, {shortest} to {longest} s at the very start of the file, which can be a logo;"
        " the show's name on screen, IntroDB, TheIntroDB or the show's other episodes need to confirm it",
    )
    # An opening left out because no other episode of the season has its sound.
    COPIED_OPENING = (
        "copied_opening",
        "SkipDB has exactly the same intro times as IntroDB or TheIntroDB, so one copied the other,"
        " and no other episode of the season has that sound",
    )

    # Intros told by the season's and the show's other episodes, or by listings.
    # Titles nothing in the file settles, told by other episodes that have them as their intro.
    KNOWN_TITLES = "known_titles", "two other episodes of the show have the same sound as their intro"
    # The same, told by their pictures.
    KNOWN_PICTURES = "known_pictures", "another episode of the season has the same pictures as its intro"
    # Titles only online listings give, which other episodes play too.
    LISTED_TITLES = "listed_titles", "two other episodes of the show play the sound of the titles listed online"
    # A late intro that season audio heard where only the file's own intro chapter lists it.
    LISTED_CHAPTER = "listed_chapter", "two other episodes of the show play the sound of this file's intro chapter"
    # An intro season audio heard, where people list another part of the file.
    HEARD_OVER_LISTED = (
        "heard_over_listed",
        "season audio heard the titles elsewhere, so the times listed online don't count",
    )
    # A late intro two separate sources agree on; the sources follow.
    LATE_SOURCES = "late_sources", "two separate sources agree on an intro later in the file: "
    # A late intro where season audio read the show's name on a card of its own at a listing.
    LATE_NAME = "late_name", "the show's name is on screen where an intro is listed"
    # An intro decided by an online listing moved to where the season's files play it.
    LISTING_MOVED = (
        "listing_moved",
        "the times listed online are off by the same amount here and in two other episodes of the season",
    )

    # The recap (rule 9).
    INTRO_RECAP_OVERLAP = "intro_recap_overlap", "intro and recap overlap"
    RECAP_BACK = "recap_back", "the intro it overlapped gave way to one later in the file"


class Note(StrEnum):
    """What a reason says besides how it starts: a phrase anywhere in it that code asks about.

    A decision holds every note whose phrase its reason contains, the one its rule's own phrase carries included, so a
    reason wrapped in a longer one keeps its notes.
    """

    phrase: str

    def __new__(cls, value: str, phrase: str) -> Note:
        member = str.__new__(cls, value)
        member._value_ = value
        member.phrase = phrase
        return member

    SHARED_PART = "shared_part", Rule.SHARED_PART.phrase
    LATEST_START = "latest_start", Rule.LATEST_START.phrase
    AUDIO_OVER_CHAPTER = "audio_over_chapter", Rule.AUDIO_OVER_CHAPTER.phrase
    # Every late intro: what tells it from an earlier one decided the same way.
    LATE_INTRO = "late_intro", "an intro later in the file"
    # Credit text supplied the start of agreeing answers over another source's (rule 4).
    START_FROM_TEXT = "start_from_text", "start from credit text"
    # A server's own marker moved the start later (rule 7); the servers are ``shortening_servers``.
    SHORTENED = "shortened", "start shortened to the server's own marker"
    LATER_SECTIONS = "later_sections", "plus {n} later {sections} from server markers"


class RowState(StrEnum):
    """What a stored answer (an ``evidence`` row) says about itself, when code asks it.

    ``phrase`` is the row's whole ``detail``, which the Inspector shows. A row is in at most one state.

    Never reword a phrase: rows stored before 5.7.0 have no state id and are known by this sentence alone.
    """

    phrase: str

    def __new__(cls, value: str, phrase: str) -> RowState:
        member = str.__new__(cls, value)
        member._value_ = value
        member.phrase = phrase
        return member

    # A server's own marker made for an earlier file at this path (``Candidate.stale``).
    MADE_FOR_EARLIER_FILE = (
        "made_for_earlier_file",
        "Made for an earlier file at this path (the file was replaced since); not a second opinion",
    )
    # A Plex answer stored while Plex couldn't tell which of its markers were made for an earlier file (a busy
    # database): counted as before, and asked again like an unusable answer until Plex can tell.
    STALENESS_UNKNOWN = (
        "staleness_unknown",
        "Plex couldn't tell yet whether these markers were made for this file; asked again",
    )
    UNUSABLE = (
        "unusable",
        "Couldn't read this server's markers, they may describe another cut, or its library hides a type in Plex",
    )
    PLUGINS_UNKNOWN = "plugins_unknown", "Couldn't read this server's plugins, so its markers aren't used"
    # What a reader older than ``PLEX_CHECKED_SINCE`` stored from a Plex server that shows our markers now: it can't
    # be read again (Plex can't tell ours from its own), so it is never checked for markers made for an earlier file,
    # and counts for nothing.
    OURS_SHOWN = "ours_shown", "This server shows our markers now; what an older version read from it isn't used"
    # The same, where only the server's item may show our markers.
    OURS_ON_ITEM = (
        "ours_on_item",
        "This server's item may show our markers now; what an older version read from it isn't used",
    )
    # The credits reader's roll candidate (``Candidate.credit_roll``).
    CREDIT_ROLL = "credit_roll", "The credit roll: the last credits section the reader found"
    # Titles whose frames were read (``Candidate.shows_name``).
    NAME_SHOWN = "name_shown", "The show's name is on screen"
    NAME_NOT_SHOWN = "name_not_shown", "No frame shows the show's name on its own"
