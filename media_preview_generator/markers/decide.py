"""Decision rules for one file's markers (:func:`decide`).

Comments here, in the other markers modules and in the tests cite these rules by number:

1. A user's lock wins, even for a type that is turned off (:func:`_decide_types`).
2. Every answer has to pass the sanity checks (:func:`sanity_problem`): inside the file and at least 3 s long; an intro
   or recap in the first 35 %, at most 5 minutes long and ending before the file does; credits and previews in the last
   25 %, or in the credits window the user chose; a movie's credits in its last 15 minutes. An IntroDB or TheIntroDB
   intro under 20 s from the file's start is a logo.
3. A chapter decides (the first intro or recap, the last credits or preview) unless independent sources that agree with
   each other contradict it; one source never does. Where the detector that reads this file is one of them, they decide
   instead; where it agrees with the chapter, the chapter stays. A chapter only an online answer contradicts waits for
   that detector, and an intro chapter much longer than the season's needs another source
   (:func:`_decide_from_chapters`).
4. Without a chapter, two independent sources that agree decide: an intro's or recap's end within 5 s, the start of
   credits or a preview within 10 s. The other edge is the one that skips less (:func:`_compose_cluster`).
5. Groups of agreeing sources that conflict decide nothing unless credit text is in exactly one, and a result an
   agreeing pair contradicts is undone unless a read of this file backs it (:func:`_decide_from_cliques`,
   :func:`_undone_if_contradicted`).
6. One source decides alone only when it reads this file: chapters, credit text, or season audio for an intro. Credit
   text also wins against answers that disagree with it (:func:`_decide_from_single_source`).
7. Markers a server already has only back other sources: they never decide alone, nor supply the edge sources agree on.
   They can shorten a skip, and a server's own can start decided credits or a preview later
   (:func:`_shorten_to_server_markers`).
8. Sources that copy each other count as one (:func:`_group`): IntroDB and TheIntroDB, an importer plugin's copy and the
   database it imports, season audio and the previous season's.
9. An intro and a recap that overlap by more than 5 s are both left out, or only a chapter's recap where season audio
   overruled the file's intro chapter (:func:`_demote_overlapping_intro_and_recap`).
10. A preview marker is only ever the user's own: detection never decides one, so nothing here checks it against the
    credits.
11. A type nothing decides has no marker, and the reason says why. ``Marker.decided_by`` names the sources that supplied
    an edge and those that agree with them.
12. Online times from a release at the other speed of a PAL speed-up are read on this file's clock
    (:func:`_on_file_clock`).
13. An agreed intro's or recap's end comes from a source that reads this file, when one agrees
    (:func:`_compose_cluster`).
14. An IntroDB or TheIntroDB intro as long as season audio's but elsewhere in the file is another release's, and counts
    for nothing (:func:`_without_another_releases_intro`).
15. A file replaced by one of the same length keeps its marker of a type nothing answers for (``carry_over``).
16. A rule change alone never takes a published marker off (:func:`keep_published`).

The order they apply in, with the stages that have no number:

- The answers: a server's marker made for an earlier file is dropped, a listed intro moves to where the season's files
  play it (:func:`_moved_listings`), and the sound other episodes share with a listed opening joins as season audio's
  (``DecisionContext.heard_opening``).
- Each type by itself (:func:`_decide_types`): the lock (1), or the sane answers (2, 12, 14), for credits with an early
  start two sources agree on (:func:`_confirmed_early_credits`) and one start per source
  (:func:`_for_the_start_rules`). Then a chapter, agreeing sources or one source decide (:func:`_decide_type`: 3 to 8
  and 13), or the part of an intro two sources share (:func:`_part_both_have`).
- The types against each other (9, 10), and what settles agreeing sources that contradict a chapter or each other
  (:func:`_settle_a_contradiction`).
- Decided credits and previews: a server's later start (7), the sections credit text read (:func:`_credit_sections`) and
  a server's later ones (:func:`_server_sections_after`).
- An intro still undecided: a confirmed short opening (:func:`_decide_short_opening`), and only then what settles its
  contradiction.
- ``pipeline._decide_early`` calls :func:`decide` on different sets of the stored answers until one gives an intro:
  without the titles only the show's name tells, with them, with what the show's other episodes tell
  (``pipeline._decide_by_other_episodes``), without the times listed online
  (``pipeline._decide_over_other_listings``), and last with a contradicted intro settled.
- ``pipeline._with_a_late_intro`` then asks for an intro after 35 % of the file (:func:`late_intro`), and the pipeline
  applies rules 16 and 15.

Every result depends only on the set of candidates, never on the order they arrive in.
"""

from __future__ import annotations

import math
import os
import re
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from itertools import combinations
from typing import NamedTuple, cast

from loguru import logger

from .external_ids import episode_numbers
from .models import (
    ONLINE_SOURCES,
    SEASON_AUDIO_SOURCES,
    SERVER_SOURCES,
    SOURCE_LABELS,
    STALE_SERVER_MARKERS_DETAIL,
    Candidate,
    Marker,
    MarkerType,
    Source,
    ordered_spans,
    spans_problem,
)
from .speed import online_time_scale

# These rules' version: a change that can decide stored answers differently raises it, and every file decided under
# older rules is decided again from what it has stored (``markers.versions``; each run records the version a file was
# decided under in ``version_reruns``, under ``DECIDE_RULES``). The version also covers the carry-over: a replaced
# file's marker only content detectors decided isn't carried to a file they read now and found nothing in, so the
# version re-run lists the files holding a carried marker too.
DECIDE_RULES = "decide_rules"
DECIDE_RULES_VERSION = 25
# A decided type whose published marker today's rules would leave without one keeps it, until new or changed evidence
# contradicts it (``keep_published``); the reason starts with this.
KEPT_BEFORE_RULE_CHANGE = "kept: published before a rule change"
# How far apart two answers for an intro or recap may end and still agree (rule 4). It is how near the titles' end an
# answer had to be to count as right when season audio was measured on 118 episodes with studio chapters (91 right, 13
# wrong, 14 missed).
INTRO_END_TOLERANCE_MS = 5_000
# How near another source's start has to be to back an agreed intro's start (:func:`_backed_starts`).
INTRO_START_BACKED_MS = 5_000
# How much further from another source's start an intro may end up when its times are read at the other speed
# (:func:`_on_file_clock`): an early intro's start hardly moves, and may be a second or two off for other reasons.
SCALED_START_SLACK_MS = 2_000
# Season audio and an online listing with the same titles at another time are this close in length, where a shift is
# worked out from the two (:func:`listing_shift_ms`). Tighter than the end tolerance rule 14 only drops an answer on: a
# shift is the middle of the start's and the end's, so a 5 s length difference leaves it 2.5 s uncertain, more than two
# episodes' shifts may differ by (``audio.season.SAME_SHIFT_MS``).
SAME_TITLES_LENGTH_MS = 3_000
# How near a moved listing's start and end have to be to what season audio hears here (:func:`_moved_listings`).
MOVED_LISTING_HEARD_WITHIN_MS = 3_000
# How far apart two answers for credits or a preview may start and still agree (rule 4): what counted as right when
# credit text was measured on 80 files (its version 3: 66 right, 1 early, 5 late).
CREDITS_START_TOLERANCE_MS = 10_000
# An end this near the file's end is the file's end: a source's idea of the file's length can be a little off. A
# convention, not measured.
EOF_CLAMP_MS = 2_000
# How close an answer's edge is to a decided one to count as the same edge (:func:`answer_outcomes`).
SAME_EDGE_MS = 2_000
# The shortest marker worth a skip button. A convention, not measured.
MIN_SEGMENT_MS = 3_000
# The longest an intro or recap can be: a longer one is a mislabelled chapter, such as a film's whole opening. A
# convention, not measured.
MAX_INTRO_MS = 300_000
# How far before its end a movie's credits can start. In 102 movies with credits chapters the longest ran 852 s, and
# 95 % of them 563 s or less.
MOVIE_CREDITS_MAX_FROM_END_MS = 900_000
# Where in the file an intro or recap can start at the latest without a second proof, and credits or a preview at the
# earliest (rule 2). Season audio listens to the part before the first one (``audio.fingerprint.WINDOW_FRACTION``, which
# a test keeps equal to it). A credits window the user chose moves the second one, but never before the middle of the
# file: a window longer than a short file can't switch the rule off. Whole percents, so comparing is exact
# (0.35 * 1_320_000 == 461999.99999999994 in binary floating point).
LATEST_INTRO_START_PERCENT = 35
EARLIEST_CREDITS_PERCENT = 75
EARLIEST_CHOSEN_CREDITS_PERCENT = 50
# How far an intro may run into a recap (rule 9), and a preview into the credits (``carry_over``, where a replaced
# file's marker is checked against the other type's). Conventions, not measured: the distances at which two answers for
# the same edge still agree (rule 4).
INTRO_RECAP_MAX_OVERLAP_MS = 5_000
INTRO_RECAP_OVERLAP_REASON = "intro and recap overlap"
RECAP_BACK_REASON = "the intro it overlapped gave way to one later in the file"
PREVIEW_CREDITS_MAX_OVERLAP_MS = 10_000
# Streaming releases can label story "Intro" (one episode: 126 s against
# the season's 3-11 s). With at least this many other episodes of the season carrying an intro chapter, one lasting
# more than max(2 x their median, median + 30 s) needs an agreeing source.
SEASON_INTRO_CHAPTERS_MIN_OTHERS = 2
SEASON_INTRO_CHAPTER_MIN_MARGIN_MS = 30_000
LONG_INTRO_CHAPTER_REASON = "Intro chapter is much longer than the rest of the season's"
# Rule 3 for credits: a SkipDB answer against a credits chapter nothing else
# agrees with has credit text read the file's frames; credit text with an independent source outvotes the chapter.
TEXT_CHECKS_CHAPTER_REASON = "chapters contradicted by SkipDB; waiting for credit text to check them"
TEXT_OVER_CHAPTER_REASON = "credit text and agreeing sources contradict the chapters: "
TEXT_MOVES_CHAPTER_REASON = "chapters, the start moved to the credit roll the frames show"
# Why a credits chapter gives no credits when people talk behind the names on it until they end
# (:func:`chapter_over_story`).
CHAPTER_OVER_STORY_DETAIL = "people talk over the credits chapter until it ends"
CHAPTER_OVER_STORY_REASON = f"{CHAPTER_OVER_STORY_DETAIL}, so there are no credits to skip"
# The same for an intro chapter: an online answer ending inside it (one release's ran 28 s into the episode, where
# IntroDB ended at the title card) has season audio read the file, and season audio with an independent source outvotes
# the chapter wherever it lies.
AUDIO_CHECKS_CHAPTER_REASON = "chapters contradicted by an online answer; waiting for season audio to check them"
AUDIO_OVER_CHAPTER_REASON = "season audio and agreeing sources contradict the chapters: "
# Credit text reads this file's own frames; an online credits start was timed on whichever release its users had. In a
# cluster of agreeing credits answers, credit text supplies the start whenever the source-order winner starts further
# than this from it (one show's IntroDB, read on this file's clock, was 6-7 s into the roll where credit text had its
# first card).
TEXT_OVER_ONLINE_MS = 5_000
# On an episode an online database's start loses to credit text's from this much before it. In 64 shows whose online
# start was 1-5 s before credit text's, the online one cut the last scene in over 20 and credit text's in none. The
# frames are read a second apart, so a smaller gap says nothing.
EPISODE_TEXT_AFTER_ONLINE_MS = 1_000
# The note a credits decision's reason carries when credit text supplied the start of agreeing answers over another
# source that isn't a server's marker, by :func:`_text_starts_over` or by the user's order
# (:func:`took_start_from_text`). A server's marker may still move that start later afterwards (rule 7), which the
# reason then adds.
TEXT_START_NOTE = "start from credit text"
# IntroDB data looks partly seeded from other sources, so IntroDB and TheIntroDB are always one
# independence group -- never two votes, whether or not they agree with each other.
_INTRODB_GROUP = "introdb/theintrodb"
_INDEPENDENCE_GROUP = {
    Source.INTRODB: _INTRODB_GROUP,
    Source.THEINTRODB: _INTRODB_GROUP,
    # An importer plugin whose database can't be told (rule 8): the crowd group, as before the database was read.
    Source.SERVER_MARKERS_IMPORTED: _INTRODB_GROUP,
    # The previous season's audio is the same method on the same show: never a second opinion for season audio.
    Source.SEASON_AUDIO_PREVIOUS: Source.SEASON_AUDIO.value,
}
# Markers an importer plugin wrote on a Jellyfin/Emby server are the database it imports again (rule 8): a SkipDB
# importer's copy never agrees with SkipDB. AniSkip isn't a source yet and nothing has measured what it copies, so its
# copies stay with the crowd group (precision first). Only the SkipDB row
# changes a result today: the other two restate the default above, spelled out so the AniSkip choice is a visible
# decision, not a fallback someone "simplifies" away.
_IMPORTED_GROUP = {"introdb": _INTRODB_GROUP, "skipdb": Source.SKIPDB.value, "aniskip": _INTRODB_GROUP}
# At "Medium" a lone source publishes only when it reads this file itself (rule 6): chapters, credits text, which reads
# this file's own frames, and season audio's intros (alone 91 useful / 13 wrong / 14 missed on 118 episodes, against
# Plex's own 23 right / 15 wrong). IntroDB takes no duration and TheIntroDB answers the closest cut it has. SkipDB's
# duration match proves the cut, not the segment's edges (three episodes of one show alone covered 20 s of a 97 s
# title sequence, a season of another show ended 5-11 s late on 4 of 4 online cases), so it too waits for a check
# against the file. Markers already on servers never decide alone (rule 7). The previous season's audio stays a hint:
# alone it was 48 useful / 10 wrong / 24 missed (precision 83 %), so it needs a second source.
_AGREEMENT_ONLY = SERVER_SOURCES | {
    Source.INTRODB,
    Source.THEINTRODB,
    Source.SKIPDB,
    Source.SEASON_AUDIO_PREVIOUS,
}
# Season audio doesn't confirm markers already on a server on its own: a server's own intro detection matches audio
# across episodes too (precision first). Agreement needs a source outside these.
AUDIO_OR_SERVER = SERVER_SOURCES | SEASON_AUDIO_SOURCES
SEASON_AUDIO_WITH_SERVER_REASON = (
    "Season audio and a server's own marker agree, but both come from matching audio; needs another source"
)
# How a reason names a source, mid-sentence. A marker on a server is one thing that server holds ("only a server's own
# marker has the intro"), where the job log's lines speak of its markers.
_SOURCE_LABELS = SOURCE_LABELS | {
    Source.SERVER_MARKERS: "a server's own marker",
    Source.SERVER_MARKERS_IMPORTED: "a server's imported marker",
}
_READS_THE_FILE = SEASON_AUDIO_SOURCES | {Source.CHAPTERS, Source.CREDITS_TEXT}
# The file reads that win a disagreement with online or server answers: where those can't settle credits, credit text
# decides, and an agreeing pair of them doesn't overrule it. Season audio doesn't: an intro disagreement stays undecided
# by these rules, unless it is about a chapter, which season audio settles by agreeing with either side
# (:func:`_reads_that_agree`, :func:`_audio_over_chapter`); :func:`_settle_a_contradiction` comes after them.
# Measured: where season audio and an online or server
# intro disagreed, both sides were wrong 6/10; where credit text disagreed it was right or late 45/60 while the
# disagreeing Plex/SkipDB answer was early twice as often. Chapters are a release's labels, not a read of the file.
_WINS_A_DISAGREEMENT = frozenset({Source.CREDITS_TEXT})
# The detector that reads the file for a type agreeing sources can leave contradicted (:func:`_settle_a_contradiction`).
_DETECTOR_OF = {MarkerType.INTRO: Source.SEASON_AUDIO, MarkerType.CREDITS: Source.CREDITS_TEXT}
_NEEDS_ANOTHER_SOURCE = "it needs another source to agree"
_ONLINE_ALONE = "an online answer needs a check against the file"
_SERVER_ALONE = "a server's marker needs another source to agree"
# Why a lone answer from a source that never decides alone (rules 6 and 7) waits for a second one.
_WHY_NOT_ALONE = {
    Source.INTRODB: _ONLINE_ALONE,
    Source.THEINTRODB: _ONLINE_ALONE,
    Source.SKIPDB: _ONLINE_ALONE,
    Source.SEASON_AUDIO: "matching audio needs another source to agree",
    Source.SEASON_AUDIO_PREVIOUS: "matching audio needs another source to agree",
    Source.SERVER_MARKERS: _SERVER_ALONE,
    Source.SERVER_MARKERS_IMPORTED: _SERVER_ALONE,
}
_START_SEGMENTS = (MarkerType.INTRO, MarkerType.RECAP)
# IntroDB and TheIntroDB take no duration: their times come from whichever release their users timed, so on a file at
# the other speed of a PAL speed-up they run 4.3 % off (one episode, 25 fps: IntroDB 324-354 s from a 23.976 release,
# the file's own theme 310-338 s). An importer plugin's copy of them is the same times. SkipDB matches the file's
# duration, so its times are this file's.
_TIMED_ON_ANY_RELEASE = frozenset({Source.INTRODB, Source.THEINTRODB})
_TIMED_ON_ANY_RELEASE_COPY = "introdb"
# An IntroDB or TheIntroDB intro (or an importer plugin's copy of one) starting in the first 2 s and shorter than 20 s
# is a logo at the start of the file, not the show's intro (one show: IntroDB gives Netflix's "N", 0-7 s, for all
# 10 episodes, where season audio finds the theme at 263.0-284.8 s on E01). Season audio takes such a stretch of its
# own only when it finds nothing else (``audio.season``'s ``FILE_START_S`` and ``MIN_FILE_START_LENGTH_S``, which a
# test keeps equal to these); none of 43 verified online intros was shorter than 10 s there, and the 3 IntroDB and
# TheIntroDB intros of 10-20 s there on the labelled intro set were all wrong. Below 20 s neither counts unless
# confirmed (:func:`_decide_short_opening`).
ONLINE_LOGO_BEFORE_MS = 2_000
MIN_ONLINE_INTRO_AT_START_MS = 20_000
# A stretch at the file's start of 10-20 s is the show's title sequence only when confirmed
# (:func:`_decide_short_opening`).
MIN_SHORT_OPENING_MS = 10_000
# Two openings of one season are the same one when they end this close: season audio places the same sound to well under
# a second, and a logo of another length ends elsewhere.
SEASON_OPENING_TOLERANCE_MS = 1_000
MIN_SEASON_OPENINGS = 2
# An online listing can run on past season audio's opening, over the episode's own title card: up to this far it is the
# same opening, and season audio's part of it is safe to skip. Listings that run on for longer hold logos and a scene.
LISTED_PAST_OPENING_MS = 10_000
# How far past a confirmed short opening a listing may run and still be the same opening (:func:`_holds_the_opening`):
# one show's listing ran 13.7 s past, the channel's ident and card included.
HOLDS_OPENING_MS = 15_000
# Credits or a preview of IntroDB, TheIntroDB or an importer plugin's copy of them run to the end of the release their
# users timed, which can run a few seconds past this file's end (one show: IntroDB 2.8-4.8 s past on 20 episodes;
# two of those episodes start within 1 s of credit text). Up to this far past the end such an answer is clamped like any
# other; further, the release's clock is off by as much (one show's S12E15: 9.8 s past, starting 8 s after the file's
# credits; another show's S03E12 on the online set: 8 s past, 10 s early).
ONLINE_END_PAST_FILE_MS = 5_000
# An IntroDB or TheIntroDB intro with season audio's length (within the 5 s end tolerance) that starts more than this
# far from it is the same intro on another release's clock (one show's S03E03-E08: 50-80 s earlier, a release without
# the episode's recap), not a contradiction (rule 14). A shift of a few seconds is two answers disagreeing about one
# segment's edges (two other shows: season audio wrong), so it still disagrees.
OTHER_RELEASE_MIN_SHIFT_MS = 15_000
# A season audio intro one other episode supports may be only part of the opening when another source starts more than
# this before it (:func:`_partial_season_match`). The same length of time as ``OTHER_RELEASE_MIN_SHIFT_MS``, which asks
# whether two answers are one intro on two clocks.
PARTIAL_MATCH_EARLIER_START_MS = 15_000
# The least two sources must share for that part to count as the intro, where they start or end it too far apart to
# agree (:func:`_part_both_have`, :func:`_part_the_sides_share`): a shorter part can be a logo (the one wrong one in 67
# shows was a 13 s logo). The same length as ``MIN_ONLINE_INTRO_AT_START_MS``, which asks whether one answer is a logo.
# It is also the least an agreed intro is cut to where season audio hears longer titles (:func:`_compose_cluster`).
# Three limits say how far a listing is from season audio: within ``INTRO_END_TOLERANCE_MS`` (5 s) on the end they
# agree; further apart only the shared part counts, of this length; and an online intro of season audio's length more
# than ``OTHER_RELEASE_MIN_SHIFT_MS`` (15 s) away is the same intro on another release's clock, so it is left out.
MIN_SHARED_INTRO_MS = 20_000
# Both must be at least this long: a short card matches a stretch of another length by chance (one episode,
# a 16 s title card beside a 15 s season audio answer elsewhere). The show's name on screen in season audio's rules that
# out (Top Gear S04E04: 21 s from the file's start, listed 20 s long and 30 s later).
OTHER_RELEASE_MIN_LENGTH_MS = 30_000
SHORTENED_NOTE = "shortened to the server's own marker"
# The credits answer is the reader's sections (:func:`_credit_sections`). It replaces the start rules' reason, so it
# carries none of their notes (:func:`shortened_by` and :func:`took_start_from_text` read None and False from it).
SECTIONS_REASON = "credits: {n} sections from credit text"
SECTIONS_WORDS_SHOWN = 3
LATER_SECTIONS_REASON = "plus {n} later {sections} from server markers"
# The reason of a type no source gave a candidate of (not even one failing sanity): nothing to go on.
NO_EVIDENCE_REASON = "no evidence"
# The same, for a file whose only answer is season audio's short opening (:func:`without_audio_openings`).
UNCONFIRMED_OPENING_REASON = (
    f"only season audio found an intro, {MIN_SHORT_OPENING_MS // 1000} to {MIN_ONLINE_INTRO_AT_START_MS // 1000} s at the"
    " very start of the file, which can be a logo; the show's name on screen, IntroDB, TheIntroDB or the show's other"
    " episodes need to confirm it"
)
# A short opening decided by the season's other episodes (:func:`_season_confirms`); the reason starts with this, so it
# stays confirmed when they are deleted or can't be read (``audio.season``).
SEASON_CONFIRMED_REASON = "two other episodes of the season confirm the opening"
# A short opening decided by a listing that runs on past it (``LISTED_PAST_OPENING_MS``).
LISTED_PAST_REASON = "IntroDB or TheIntroDB lists an opening that runs on a few seconds past the one season audio found"
# A short opening decided by its own frames (``Candidate.shows_name``).
NAME_SHOWN_REASON = "the show's name is on screen during or just after the opening season audio found"
# A short opening decided by where else its sound plays (``DecisionContext.opening_plays_later``), and one decided by
# two other episodes playing the sound of a listing (``DecisionContext.heard_opening``). Both are read back by
# ``audio.season``: what the other episodes told stands when they are deleted or can't be read.
PLAYS_LATER_REASON = "two other episodes of the show play the same sound after their opening scene"
HEARD_OPENING_REASON = "two other episodes of the season play the sound of the opening IntroDB or TheIntroDB lists"
# Titles nothing in the file settles, told by other episodes that have them as their intro
# (``audio.season.known_titles``, which reads it back: such an intro is no proof for the next episode, and stays when
# the others are deleted).
KNOWN_TITLES_REASON = "two other episodes of the show have the same sound as their intro"
# The same, told by their pictures (``audio.season.pictured_titles``, which reads it back).
KNOWN_PICTURES_REASON = "another episode of the season has the same pictures as its intro"
# Titles only online listings give, which other episodes play too (``audio.season.listed_titles``, which reads it back).
LISTED_TITLES_REASON = "two other episodes of the show play the sound of the titles listed online"
# An intro season audio heard, where people list another part of the file.
HEARD_OVER_LISTED_REASON = "season audio heard the titles elsewhere, so the times listed online don't count"
# A late intro (:func:`late_intro`) that season audio heard where only the file's own intro chapter lists it; read back
# with ``LISTED_TITLES_REASON`` (``audio.season.listed_titles``).
LISTED_CHAPTER_REASON = "two other episodes of the show play the sound of this file's intro chapter"
# A late intro two separate sources agree on; the sources follow.
LATE_SOURCES_REASON = "two separate sources agree on an intro later in the file: "
# In the reason of every late intro: what tells it from an earlier one decided the same way.
LATE_INTRO_NOTE = "an intro later in the file"
# A late intro where season audio read the show's name on a card of its own at a listing.
LATE_NAME_REASON = "the show's name is on screen where an intro is listed"
# A title card this close before the credits is the end title (Foe: the name, then the credits; The Bad Guy S01E01: the
# name, the next episode's trailer, then the credits). False cards ended up to 35 s before the credits, the real ones
# found so far nine minutes or more, so the limit sits between the two.
END_TITLE_BEFORE_CREDITS_MS = 120_000
# A late intro may run this far into the credits: the sources that say where each is differ by a few seconds.
LATE_INTRO_PAST_CREDITS_MS = 5_000
# An intro whose every answer is refused only for starting after 35% of the file, and nothing else proves it.
LATE_NEEDS_PROOF_REASON = f"an intro after {LATEST_INTRO_START_PERCENT}% of the file needs a second proof"
# Two answers whose starts and ends are both this close are one answer copied, for a late intro and for a short opening
# (:func:`_copied_times`; Watchmen S01E09: IntroDB, SkipDB and Plex's marker are the same wrong scene). The limit sits
# in a clear gap: in a copy of one library's markers.db, 774 IntroDB and SkipDB intro pairs were under 50 ms apart and
# 27 from 50 to 100 ms. An intro in the first ``LATEST_INTRO_START_PERCENT`` of the file that two databases agree on is
# not asked: there such pairs agree with season audio, chapters and Plex's markers about as often as separate answers
# do, and 302 published intros rested on one alone.
COPIED_TIMES_MS = 60
# How many other episodes must play titles after a scene to outweigh a listing when neither shows the show's name: a
# name in script letters or drawn as a logo can't be read (The Cook of Castamar, ONE PIECE).
MIN_HEARD_OVER_LISTED = 3
# Sound this early in the file itself can be a logo or a rating card that every episode opens with, so it never
# outweighs a listing (:func:`heard_after_a_scene`). Season audio takes a start from 20 s on as after a scene where no
# listing is being outweighed (``audio.season.MIN_OPENING_SCENE_S``).
HEARD_AFTER_A_SCENE_MS = 30_000
# An intro season audio and another source have, but start or end apart (:func:`_part_both_have`).
SHARED_PART_REASON = "sources disagree on where the titles start or end, so only the part they share counts"
# Credits whose agreeing sources and chapter start apart (:func:`_part_the_sides_share`).
LATEST_START_REASON = "sources disagree on where the credits start, so the latest start counts"
# Two chapters of a type this close are one opening or roll cut in two (:func:`_from_another_chapter`).
TOUCHING_CHAPTERS_MS = 1_000
# How a decision's reason starts where agreeing sources contradict the chapter, each other or the result: what
# :func:`_settle_a_contradiction` settles.
_CHAPTERS_CONTRADICTED = "chapters contradicted by agreeing sources"
_SOURCES_CONFLICT = "agreeing sources conflict"
_RESULT_CONTRADICTED = "agreeing sources contradict the result"
# An intro decided by an online listing moved to where the season's files play it
# (``DecisionContext.listing_shifts_ms``). Read back by ``audio.season`` too.
LISTING_MOVED_REASON = "the times listed online are off by the same amount here and in two other episodes of the season"
# An opening left out because no other episode of the season has its sound (``DecisionContext.copied_opening_unheard``);
# read back by ``audio.season.copied_opening_unheard``.
COPIED_OPENING_REASON = (
    "SkipDB has exactly the same intro times as IntroDB or TheIntroDB, so one copied the other,"
    " and no other episode of the season has that sound"
)
# A later stage can add its own note after it (:func:`_server_sections_after`).
_SHORTENED_RE = re.compile(r"; start shortened to the server's own marker(?: \(([^)]*)\))?(?=; |$)")
# :func:`chapter_hint`'s label, read back.
_CHAPTER_HINT_RE = re.compile(r"^the frames (move|keep) the credits chapter at (\d+) ms(?: to (\d+) ms)?$")
_ENUM_ORDER = {source: i for i, source in enumerate(Source)}


class DecisionStatus(str, Enum):
    """Outcome of deciding one marker type for one file."""

    DECIDED = "decided"
    NO_EVIDENCE = "no_evidence"
    DISABLED = "disabled"


@dataclass(frozen=True)
class DecisionContext:
    """Per-file inputs to the rules.

    Attributes:
        intro_chapter_limit_ms: The season's limit on an intro chapter deciding alone (:func:`intro_chapter_limit_ms`
            of the other episodes); None when the season can't tell.
        movie_credits_max_from_end_ms: How far before the end a movie's credits may start. It follows a credits
            window the user set beyond the default, or a longer window would decode more and then discard what it found.
        credits_window_ms: The credits window the user chose for this file's kind, 0 for Automatic. Credits starting
            within it are sane even where the last-25% rule would refuse them, for the same reason: a window the user
            widened must not decode more only for the answer to be discarded.
        frame_rate: The file's video frame rate, None when unknown. On a 25 fps or film-rate file an IntroDB or
            TheIntroDB answer timed on a release at the other speed is read on this file's clock
            (:func:`_on_file_clock`).
        credits_scan_window_ms: An episode's credit text tail (0 for anything else). A credit text start inside it
            that an online start agrees with is kept even before the last 25 % (:func:`_confirmed_early_credits`).
        episode_parts: How many episodes the file holds (:func:`episode_parts`); credits at the end of each but the
            last are placed like credits at the file's end (:func:`part_edges_ms`).
        season_opening_ends_ms: Where the opening of each other episode of the season ends, for the episodes something
            says it is the titles of (:func:`vouched_opening_ends_ms`).
        confirmed_opening_ends_ms: Where season audio's openings of this file end that those episodes confirmed
            before; they stay confirmed.
        copied_opening_unheard: Whether no other episode of the season has the sound of the file's
            :func:`copied_opening`.
        opening_plays_later: Whether at least two other episodes of the show play season audio's short opening of
            this file well into theirs. Titles can follow an opening scene; a logo or rating card opens the file.
        heard_opening: The part of an opening IntroDB or TheIntroDB lists here that at least two other episodes of the
            season play, as season audio's answer; None when season audio has an answer of its own or they don't.
        listing_shifts_ms: How much later than IntroDB or TheIntroDB lists them this file plays its titles, where at
            least two other episodes of the season do by the same (``audio.season.listing_shifts``).
        answered_sources: Sources that have read the file though no answer of theirs is weighed here, so no rule waits
            for them. They keep their place in ``source_order``.
        intro_anywhere: An intro may start anywhere in the file: only :func:`late_intro` asks that, with two proofs.
    """

    duration_ms: int
    is_movie: bool
    enabled_types: frozenset[MarkerType]
    source_order: tuple[str, ...]
    intro_chapter_limit_ms: int | None = None
    movie_credits_max_from_end_ms: int = MOVIE_CREDITS_MAX_FROM_END_MS
    credits_window_ms: int = 0
    frame_rate: float | None = None
    credits_scan_window_ms: int = 0
    episode_parts: int = 1
    season_opening_ends_ms: tuple[tuple[int, ...], ...] = ()
    confirmed_opening_ends_ms: tuple[int, ...] = ()
    copied_opening_unheard: bool = False
    opening_plays_later: bool = False
    heard_opening: Candidate | None = None
    listing_shifts_ms: Mapping[Source, int] = field(default_factory=dict)
    intro_anywhere: bool = False
    answered_sources: frozenset[Source] = frozenset()


MAX_EPISODE_PARTS = 6
# Each episode in such a file ends with credits of its own, and the next may open on its staff card: a credits start
# within this share of an episode's length either side of where it ends is placed like one at the file's end (the
# second story's staff cards follow the first story's end by a few seconds).
PART_EDGE_FRACTION = 0.05


def episode_parts(path: str) -> int:
    """How many episodes a file holds by its name (``external_ids.episode_numbers``): 2 for "S01E04-E05" or
    "S01E04E05", 3 for "S01E04-E06"; 1 for one episode, a name that says nothing, numbers that leave a gap, or more
    than ``MAX_EPISODE_PARTS``."""
    numbers = episode_numbers(os.path.basename(path))
    listed = all(b == a + 1 for a, b in zip(numbers, numbers[1:], strict=False))
    # More episodes than one file plausibly holds is a name that says nothing reliable.
    return len(numbers) if listed and 2 <= len(numbers) <= MAX_EPISODE_PARTS else 1


def part_edges_ms(duration_ms: int, parts: int) -> list[tuple[int, int]]:
    """Where each episode but the last of a file holding ``parts`` of them ends, as a window ``PART_EDGE_FRACTION`` of
    an episode's share of the file either side of it; empty for one episode."""
    if parts < 2 or duration_ms <= 0:
        return []
    part_ms = duration_ms / parts
    edge_ms = part_ms * PART_EDGE_FRACTION
    return [(round(k * part_ms - edge_ms), round(k * part_ms + edge_ms)) for k in range(1, parts)]


@dataclass(frozen=True)
class TypeDecision:
    """Decision for one marker type.

    ``markers`` is the type's answer, in start order: empty unless DECIDED. ``told_by_others`` says it is an intro taken
    from other episodes' intros, which tells no further episode (``audio.season.known_titles``). ``confirmed_by`` names
    the sources other than servers' markers that agree with an intro or credits chapter, whether or not they moved an
    edge of it (``decided_by`` names them only when they did); it isn't stored.
    """

    type: MarkerType
    status: DecisionStatus
    markers: tuple[Marker, ...]
    proposed: Marker | None
    reason: str
    told_by_others: bool = False
    confirmed_by: tuple[str, ...] = field(default=(), compare=False)

    @property
    def is_locked(self) -> bool:
        """Whether the user set or kept this answer (any of its markers is locked)."""
        return any(marker.locked for marker in self.markers)


def resolve_end_ms(candidate: Candidate, duration_ms: int) -> int:
    """Resolve a candidate's end offset against the file duration.

    Clamps to duration_ms when the candidate has no end or overshoots; the bound on how much overshoot is tolerable
    (2 s, or 5 s for online credits timed on another release) is enforced by :func:`sanity_problem`, not here.

    Args:
        candidate: The candidate whose end offset to resolve.
        duration_ms: The file's duration in milliseconds.

    Returns:
        The end offset in milliseconds, never greater than duration_ms.
    """
    if candidate.end_ms is None:
        return duration_ms
    return min(candidate.end_ms, duration_ms)


def sanity_problem(candidate: Candidate, ctx: DecisionContext) -> str | None:
    """Check whether a candidate is a plausible segment for this file.

    Args:
        candidate: The candidate to check.
        ctx: The file's duration, movie flag, and other per-file context.

    Returns:
        A short reason why the candidate is implausible, or None when it passes every check.
    """
    problem = _times_problem(candidate, ctx)
    if problem is None and timed_on_any_release(candidate) and is_short_opening(candidate, ctx.duration_ms):
        return (
            f"online intro shorter than {MIN_ONLINE_INTRO_AT_START_MS // 1000} s from the file's first"
            f" {ONLINE_LOGO_BEFORE_MS // 1000} s: a logo at the start of the file"
        )
    return problem


def starts_late(start_ms: int, duration_ms: int) -> bool:
    """Whether a time lies after 35% of the file (``LATEST_INTRO_START_PERCENT``), where an intro or recap isn't sane by
    itself (:func:`late_intro`)."""
    return start_ms * 100 > LATEST_INTRO_START_PERCENT * duration_ms


def fits_anywhere(candidate: Candidate, duration_ms: int) -> bool:
    """Whether an intro passes every sanity check but the one of where it starts."""
    anywhere = DecisionContext(duration_ms, False, frozenset(), (), intro_anywhere=True)
    return candidate.type is MarkerType.INTRO and sanity_problem(candidate, anywhere) is None


def support_of(audio: Candidate) -> int:
    """How many other episodes of the season share the sound of a season audio answer, read from its label
    (``Candidate.origin``, "support/others": "8/9"); 0 when it has no such label."""
    support, _, others = audio.origin.partition("/")
    return int(support) if support.isdecimal() and others.isdecimal() else 0


def is_short_opening(candidate: Candidate, duration_ms: int) -> bool:
    """An intro starting in the first 2 s and shorter than 20 s (``ONLINE_LOGO_BEFORE_MS``,
    ``MIN_ONLINE_INTRO_AT_START_MS``)."""
    if candidate.type is not MarkerType.INTRO:
        return False
    length = resolve_end_ms(candidate, duration_ms) - candidate.start_ms
    return candidate.start_ms < ONLINE_LOGO_BEFORE_MS and length < MIN_ONLINE_INTRO_AT_START_MS


def heard_after_a_scene(
    audio: Candidate, listed: Sequence[Candidate], duration_ms: int, *, on_a_server: bool = False
) -> bool:
    """Whether titles season audio heard outweigh the times listed online without the show's name on screen in either
    (``Candidate.shows_name``): at least ``MIN_HEARD_OVER_LISTED`` other episodes play them, after a scene, and none of
    the times listed holds a part of them (longer titles can). Their frames aren't read for the name where a server has
    the same titles (``on_a_server``), which says as much."""
    if (audio.shows_name is not False and not on_a_server) or audio.start_ms < HEARD_AFTER_A_SCENE_MS:
        return False
    end_ms = resolve_end_ms(audio, duration_ms)
    return support_of(audio) >= MIN_HEARD_OVER_LISTED and all(
        c.start_ms >= end_ms or resolve_end_ms(c, duration_ms) <= audio.start_ms for c in listed
    )


def openings(candidates: Iterable[Candidate], duration_ms: int) -> list[Candidate]:
    """The intros at the very start of a file that are long enough to be the show's titles.

    Args:
        candidates: The file's stored answers.
        duration_ms: Its length.

    Returns:
        Those starting in the first 2 s (``ONLINE_LOGO_BEFORE_MS``) and lasting at least ``MIN_SHORT_OPENING_MS``.
    """
    return [
        c
        for c in candidates
        if c.type is MarkerType.INTRO
        and 0 <= c.start_ms < ONLINE_LOGO_BEFORE_MS
        and resolve_end_ms(c, duration_ms) - c.start_ms >= MIN_SHORT_OPENING_MS
    ]


def vouched_opening_ends_ms(candidates: Iterable[Candidate], duration_ms: int) -> tuple[int, ...]:
    """Where an episode's opening ends when something says it is the show's titles, for the season's other episodes
    (``DecisionContext.season_opening_ends_ms``): IntroDB or TheIntroDB lists it (:func:`listed_opening_ends_ms`), or
    the show's name is on screen in season audio's (``Candidate.shows_name``).

    Args:
        candidates: The episode's stored answers.
        duration_ms: Its length.

    Returns:
        The ends; empty when nothing does.
    """
    found = list(candidates)
    named = tuple(resolve_end_ms(c, duration_ms) for c in openings(found, duration_ms) if c.shows_name)
    return (*listed_opening_ends_ms(found, duration_ms), *named)


def listed_opening_ends_ms(candidates: Iterable[Candidate], duration_ms: int) -> tuple[int, ...]:
    """Where an episode's opening ends, when IntroDB or TheIntroDB lists one.

    Args:
        candidates: The episode's stored answers.
        duration_ms: Its length.

    Returns:
        The ends they give and those of season audio and SkipDB that agree with them; empty when neither lists one.
    """
    found = openings(candidates, duration_ms)
    listed = [c for c in found if c.source in _TIMED_ON_ANY_RELEASE]
    return tuple(resolve_end_ms(c, duration_ms) for c in _agreeing_with_a_listed_opening(found, duration_ms) or listed)


def _copied_times(first: Candidate, second: Candidate, duration_ms: int) -> bool:
    """Whether two answers have one answer's times (``COPIED_TIMES_MS``)."""
    ends_apart = resolve_end_ms(first, duration_ms) - resolve_end_ms(second, duration_ms)
    return abs(first.start_ms - second.start_ms) <= COPIED_TIMES_MS and abs(ends_apart) <= COPIED_TIMES_MS


def copied_opening(candidates: Iterable[Candidate], duration_ms: int) -> tuple[int, int] | None:
    """The short opening SkipDB lists with the same times as IntroDB or TheIntroDB, season audio finding none.

    People who time an opening on their own differ by some tenths of a second, so one database copied the other and the
    two are one answer (:func:`_copied_times`).

    Args:
        candidates: The file's stored answers.
        duration_ms: Its length.

    Returns:
        Its start and end, or None when there is none.
    """
    found = [c for c in openings(candidates, duration_ms) if is_short_opening(c, duration_ms)]
    if any(c.source is Source.SEASON_AUDIO for c in found):
        return None
    listed = [c for c in found if c.source in _TIMED_ON_ANY_RELEASE]
    same = (
        c for c in found if c.source is Source.SKIPDB and any(_copied_times(c, other, duration_ms) for other in listed)
    )
    return next(((c.start_ms, resolve_end_ms(c, duration_ms)) for c in same), None)


def _agreeing_with_a_listed_opening(found: list[Candidate], duration_ms: int) -> list[Candidate]:
    """The IntroDB and TheIntroDB answers of ``found`` (:func:`openings`) with the season audio and SkipDB ones that
    agree with them; empty when none does.

    The two can lie on either side of 20 s: people time a title sequence to the second (20.0 s), season audio to where
    its sound stops (18.9 s)."""
    listed = [c for c in found if c.source in _TIMED_ON_ANY_RELEASE]
    checks = [c for c in found if c.source in (Source.SEASON_AUDIO, Source.SKIPDB)]
    agreeing = [c for c in checks if any(_agree(c, o, duration_ms) for o in listed)]
    return [*listed, *agreeing] if agreeing else []


def _decide_short_opening(of_type: list[Candidate], ctx: DecisionContext) -> TypeDecision | None:
    """The intro of a file the usual rules leave without one, when its short opening is confirmed.

    Its sound alone doesn't tell a 10-20 s title sequence from the logos and rating cards that open most files, so it
    takes people who timed it: IntroDB or TheIntroDB agreeing with season audio or SkipDB on this episode, listing an
    opening here that runs on a little past season audio's (``LISTED_PAST_OPENING_MS``), or listing ones that end where
    season audio's does for at least two other episodes of the season (the show's name on screen in theirs counts as
    well). Or it takes two other episodes of the show that
    play it after their opening scene (``DecisionContext.opening_plays_later``), or the show's name on screen during it
    (``Candidate.shows_name``). Every other answer of at least 10 s still counts,
    so one that disagrees leaves the type undecided as it would anywhere else. The exception is an opening they list
    here that holds the whole of it and a little more (:func:`_holds_the_opening`, A Real Bug's Life). A copy
    (:func:`copied_opening`) that sounds like no other episode of the season confirms nothing.

    Args:
        of_type: Every intro candidate of the file.
        ctx: The file's context.

    Returns:
        The decision, or None when the opening isn't confirmed or the answers don't decide it.
    """
    if ctx.copied_opening_unheard:
        return None
    found = [c for c in openings(of_type, ctx.duration_ms) if _times_problem(c, ctx) is None]
    confirmed = _agreeing_with_a_listed_opening(found, ctx.duration_ms)
    why = ""
    if not confirmed:
        audio = [c for c in found if c.source is Source.SEASON_AUDIO]
        why = SEASON_CONFIRMED_REASON
        confirmed = [c for c in audio if _season_confirms(c, ctx)]
        if not confirmed:
            why = LISTED_PAST_REASON
            confirmed = [c for c in audio if _listed_past(c, found, ctx.duration_ms)]
        if not confirmed and ctx.opening_plays_later:
            why = PLAYS_LATER_REASON
            confirmed = audio
        if not confirmed:
            why = NAME_SHOWN_REASON
            confirmed = [c for c in audio if c.shows_name]
    if not confirmed:
        return None
    logos = [c for c in of_type if c.source in SEASON_AUDIO_SOURCES and is_short_opening(c, ctx.duration_ms)]
    sane = _on_file_clock([c for c in of_type if c in found or c not in logos], ctx)
    pool = _without_another_releases_intro([*sane, *(c for c in found if all(c is not s for s in sane))], ctx)
    if why and all(is_short_opening(c, ctx.duration_ms) for c in confirmed):
        ends_ms = max(resolve_end_ms(c, ctx.duration_ms) for c in confirmed)
        holding = [c for c in pool if _holds_the_opening(c, ends_ms, ctx.duration_ms)]
        pool = [c for c in pool if all(c is not o for o in holding)]
    decision = _decide_type(MarkerType.INTRO, of_type, pool, ctx)
    if decision.status is not DecisionStatus.DECIDED:
        return None
    marker = _ending_where_it_is_heard(_decided_marker(decision), of_type, ctx.duration_ms)
    if not any(abs(resolve_end_ms(c, ctx.duration_ms) - marker.end_ms) <= INTRO_END_TOLERANCE_MS for c in confirmed):
        return None
    return replace(decision, markers=(marker,), reason=f"{why}; {decision.reason}" if why else decision.reason)


def _holds_the_opening(listing: Candidate, ends_ms: int, duration_ms: int) -> bool:
    """Whether an IntroDB or TheIntroDB answer is the short opening ending at ``ends_ms`` with a little more: it starts
    before that end and runs on no more than ``HOLDS_OPENING_MS`` past it. From the file's first seconds it has to run
    on past the end tolerance (one that agrees counts as it is); from later on, at the title card after a channel's
    logo, it may also end that much sooner."""
    past_ms = resolve_end_ms(listing, duration_ms) - ends_ms
    least_ms = INTRO_END_TOLERANCE_MS + 1 if listing.start_ms < ONLINE_LOGO_BEFORE_MS else -INTRO_END_TOLERANCE_MS
    return timed_on_any_release(listing) and listing.start_ms < ends_ms and least_ms <= past_ms <= HOLDS_OPENING_MS


def _listed_past(audio: Candidate, found: list[Candidate], duration_ms: int) -> bool:
    end = resolve_end_ms(audio, duration_ms)
    return is_short_opening(audio, duration_ms) and any(
        0 <= resolve_end_ms(c, duration_ms) - end <= LISTED_PAST_OPENING_MS
        for c in found
        if c.source in _TIMED_ON_ANY_RELEASE
    )


def _ending_where_it_is_heard(marker: Marker, of_type: list[Candidate], duration_ms: int) -> Marker:
    """A short opening's marker, with season audio's end where SkipDB's agrees with it but comes sooner: the titles are
    still heard in this file (SkipDB ended one at 14 s of 18, another at 8 s of 11)."""
    ends = {source: [resolve_end_ms(c, duration_ms) for c in of_type if c.source is source] for source in Source}
    if marker.end_ms not in ends[Source.SKIPDB]:
        return marker
    heard = [e for e in ends[Source.SEASON_AUDIO] if 0 < e - marker.end_ms <= INTRO_END_TOLERANCE_MS]
    return replace(marker, end_ms=max(heard)) if heard else marker


def without_audio_openings(candidates: Iterable[Candidate], duration_ms: int) -> list[Candidate]:
    """The answers without season audio's (or its previous-season hint's) short opening: a repeated logo as often as a
    title sequence, so until something confirms it (:func:`_decide_short_opening`) season audio found nothing.

    Args:
        candidates: The file's stored answers.
        duration_ms: Its length.

    Returns:
        The others, in the order given.
    """
    return [c for c in candidates if not (c.source in SEASON_AUDIO_SOURCES and is_short_opening(c, duration_ms))]


def _season_confirms(candidate: Candidate, ctx: DecisionContext) -> bool:
    end = resolve_end_ms(candidate, ctx.duration_ms)

    def ends_alike(ends: tuple[int, ...]) -> bool:
        return any(abs(end - e) <= SEASON_OPENING_TOLERANCE_MS for e in ends)

    if ends_alike(ctx.confirmed_opening_ends_ms):
        return True
    return sum(ends_alike(ends) for ends in ctx.season_opening_ends_ms) >= MIN_SEASON_OPENINGS


def _times_problem(candidate: Candidate, ctx: DecisionContext) -> str | None:
    """:func:`sanity_problem`'s checks of the times alone, whichever source gave them."""
    d = ctx.duration_ms
    start = candidate.start_ms
    if d <= 0:
        return "duration unknown"
    if start < 0:
        return "negative start"
    if start >= d:
        return "starts past the end of the file"
    if candidate.end_ms is not None and candidate.end_ms < start:
        return "ends before it starts"
    if candidate.end_ms is not None and candidate.end_ms > d + _end_allowance_ms(candidate):
        return "ends past the end of the file"
    end = resolve_end_ms(candidate, d)
    length = end - start
    if length < MIN_SEGMENT_MS:
        return "segment too short"
    if candidate.type in _START_SEGMENTS:
        # An intro/recap that reaches the file end is a mis-detected chapter/scene, not a skip
        # segment -- reuse the same 2 s-from-end bound as the overshoot clamp above.
        if end >= d - EOF_CLAMP_MS:
            return f"{candidate.type.value} runs to end of file"
        anywhere = ctx.intro_anywhere and candidate.type is MarkerType.INTRO
        if not anywhere and starts_late(start, d):
            return f"{candidate.type.value} starts after {LATEST_INTRO_START_PERCENT}% of the file"
        if length > MAX_INTRO_MS:
            return f"{candidate.type.value} too long"
    else:
        window_ms = ctx.credits_window_ms if candidate.type is MarkerType.CREDITS else 0
        # Only credit text read there proves an edge's staff cards: a server or online start there may be story.
        at_part_edge = candidate.source is Source.CREDITS_TEXT and any(
            lo <= start <= hi for lo, hi in part_edges_ms(d, ctx.episode_parts)
        )
        if at_part_edge:
            return None
        if start < _earliest_placed_ms(d, window_ms):
            return f"{candidate.type.value} starts before the last {100 - EARLIEST_CREDITS_PERCENT}% of the file"
        if candidate.type is MarkerType.CREDITS and start < earliest_credits_start_ms(
            d,
            is_movie=ctx.is_movie,
            credits_window_ms=ctx.credits_window_ms,
            movie_credits_max_from_end_ms=ctx.movie_credits_max_from_end_ms,
        ):
            return f"movie credits start more than {ctx.movie_credits_max_from_end_ms // 1000} s before the end"
    return None


def _end_allowance_ms(candidate: Candidate) -> int:
    """How far past the file's end a candidate may end and still be clamped to it: ``ONLINE_END_PAST_FILE_MS`` for
    credits or a preview :func:`timed_on_any_release` (their end is another release's), ``EOF_CLAMP_MS`` otherwise."""
    if candidate.type not in _START_SEGMENTS and timed_on_any_release(candidate):
        return ONLINE_END_PAST_FILE_MS
    return EOF_CLAMP_MS


@dataclass(frozen=True)
class FileLimits:
    """The facts about one file that a server's own marker is checked against (:func:`unusable_server_marker`).

    Plain values so they travel to the Plex database node with a write; a new reason's facts are added here.

    Attributes:
        duration_ms: The file's duration; 0 or less when unknown.
        size: The file's size in bytes now; None when unknown (an app older than this field), or 0.
    """

    duration_ms: int
    size: int | None = None


def unusable_server_marker(candidate: Candidate, limits: FileLimits) -> str | None:
    """Why a server's own marker can't be right for this file at all, or None when it may be.

    "Keep Plex's" means using Plex's marker when Plex has already processed the file, and a server's marker stops our
    detection of its type for the same reason. Only an impossible marker is refused: one that starts before 0 or past
    the end of the file, ends past it (beyond the same 2 s clamp our answers get), ends before it starts, or is
    shorter than any real segment. That came from another cut of the file or a bad analysis, so the server counts as
    not having processed it. The placement rules our own answers must also pass (where an intro or credits may sit)
    are left out: the server may know its file better. Each new reason is added here, which the pipeline and Plex's
    publisher both call.

    Args:
        candidate: The server's marker, in the times the server serves.
        limits: This file's limits.

    Returns:
        The reason, or None when the marker may be kept (always, for a file of unknown length).
    """
    d = limits.duration_ms
    if d <= 0:
        return None
    start, end = candidate.start_ms, candidate.end_ms
    if start < 0:
        return "negative start"
    if start >= d:
        return "starts past the end of the file"
    if end is not None and end < start:
        return "ends before it starts"
    if end is not None and end > d + EOF_CLAMP_MS:
        return "ends past the end of the file"
    if resolve_end_ms(candidate, d) - start < MIN_SEGMENT_MS:
        return "segment too short"
    return None


def _fit_span(start_ms: int, end_ms: int | None, limit_ms: int) -> tuple[bool, int | None]:
    """The one rule for a span against where its file ends: one starting at or past ``limit_ms`` is dropped, and one
    ending past it, or running to the file's end, ends there.

    Returns:
        Whether the span stays, and the end it has then.
    """
    if start_ms >= limit_ms:
        return False, end_ms
    if end_ms is None or end_ms > limit_ms:
        return True, limit_ms
    return True, end_ms


class FittedCandidates(NamedTuple):
    """What :func:`fit_to_readable_end` made of the candidates: those that remain, those dropped, and the originals of
    those that remain with an earlier end."""

    candidates: list[Candidate]
    dropped: list[Candidate]
    trimmed: list[Candidate]


def fit_to_readable_end(candidates: Sequence[Candidate], end_ms: int | None) -> FittedCandidates:
    """The candidates that fit a file whose video can only be read to ``end_ms`` (it was cut short). Nothing changes
    when ``end_ms`` is None (the file is read to its stated length, or can't be told).

    Args:
        candidates: Every candidate for the file.
        end_ms: Where the file's video ends, or None.

    Returns:
        The candidates that remain in their order, those dropped and the originals of those trimmed.
    """
    if end_ms is None:
        return FittedCandidates(list(candidates), [], [])
    fitted = FittedCandidates([], [], [])
    for candidate in candidates:
        kept, end = _fit_span(candidate.start_ms, candidate.end_ms, end_ms)
        if not kept:
            logger.debug(
                "{} candidate of {} dropped: starts past the end of the file (it can be read to {} ms)",
                candidate.type.value,
                candidate.source.value,
                end_ms,
            )
            fitted.dropped.append(candidate)
            continue
        if end != candidate.end_ms:
            fitted.trimmed.append(candidate)
            candidate = replace(candidate, end_ms=end)
        fitted.candidates.append(candidate)
    return fitted


def fit_markers_to_end(markers: Sequence[Marker], end_ms: int | None) -> list[Marker]:
    """The decided markers a server can show for a file it can only play to ``end_ms``, by the rule of
    :func:`fit_to_readable_end`; all of them when ``end_ms`` is None."""
    if end_ms is None:
        return list(markers)
    fitted = []
    for marker in markers:
        kept, end = _fit_span(marker.start_ms, marker.end_ms, end_ms)
        if kept:
            fitted.append(replace(marker, end_ms=cast(int, end)))
    return fitted


def _earliest_placed_ms(duration_ms: int, window_ms: int) -> int:
    """The earliest credits or preview start the position rule keeps: the last 25 % of the file
    (``EARLIEST_CREDITS_PERCENT``), or anywhere inside a window the user chose (0 for none) that doesn't reach before
    the middle of the file (``EARLIEST_CHOSEN_CREDITS_PERCENT``).
    """

    def percent_of_file(percent: int) -> int:
        """Rounded up, so ``start >= this`` is exactly ``start * 100 >= percent * duration_ms``."""
        return -(-percent * duration_ms // 100)

    inside_window = max(duration_ms - window_ms, percent_of_file(EARLIEST_CHOSEN_CREDITS_PERCENT))
    return min(percent_of_file(EARLIEST_CREDITS_PERCENT), inside_window)


def earliest_credits_start_ms(
    duration_ms: int, *, is_movie: bool, credits_window_ms: int, movie_credits_max_from_end_ms: int
) -> int:
    """The earliest credits start rule 2 keeps for a file; :func:`sanity_problem` refuses every earlier one.

    The credit text detector reads before its tail no further than this allows (``detector.find_credits``), so the
    two read the same numbers: a start it could find earlier would only be refused here.

    Args:
        duration_ms: The file's duration.
        is_movie: The file is a movie (the movie cap applies).
        credits_window_ms: The credits window the user chose for the file's kind, 0 for Automatic.
        movie_credits_max_from_end_ms: How far before the end a movie's credits may start.

    Returns:
        Milliseconds from the start of the file: the last 25 % (or a chosen window, never before the middle), and for
        a movie no more than ``movie_credits_max_from_end_ms`` before the end.
    """
    earliest = _earliest_placed_ms(duration_ms, credits_window_ms)
    if is_movie:
        earliest = max(earliest, duration_ms - movie_credits_max_from_end_ms)
    return earliest


def credits_limits_ms(*, is_episode: bool, tv_window_s: int | None, movie_window_s: int | None) -> tuple[int, int]:
    """A file's credits window and movie cap, from the windows the user chose (``markers.credits_window``).

    Args:
        is_episode: The file is a TV episode (it has a season); anything else follows the movie window.
        tv_window_s: The window for TV episodes, None for Automatic.
        movie_window_s: The window for movies and files of unknown kind, None for Automatic.

    Returns:
        ``(credits_window_ms, movie_credits_max_from_end_ms)`` as :class:`DecisionContext` takes them: the window of
        the file's kind (0 for Automatic), and the movie cap, which follows a movie window above
        ``MOVIE_CREDITS_MAX_FROM_END_MS`` but never drops below it.
    """
    chosen = tv_window_s if is_episode else movie_window_s
    return (chosen or 0) * 1000, max(MOVIE_CREDITS_MAX_FROM_END_MS, (movie_window_s or 0) * 1000)


def _group(candidate: Candidate) -> str:
    if candidate.source is Source.SERVER_MARKERS_IMPORTED and candidate.copied_from in _IMPORTED_GROUP:
        return _IMPORTED_GROUP[candidate.copied_from]
    return _INDEPENDENCE_GROUP.get(candidate.source, candidate.source.value)


def _group_label(group: str) -> str:
    """How a reason names an independence group (:func:`_group`)."""
    return "IntroDB/TheIntroDB" if group == _INTRODB_GROUP else _SOURCE_LABELS[Source(group)]


def _tolerance_ms(mtype: MarkerType) -> int:
    return INTRO_END_TOLERANCE_MS if mtype in _START_SEGMENTS else CREDITS_START_TOLERANCE_MS


def _agree_value(c: Candidate, duration_ms: int) -> int:
    """The single number agreement is judged on: resolved end for intro/recap, start for credits/preview."""
    return resolve_end_ms(c, duration_ms) if c.type in _START_SEGMENTS else c.start_ms


def _checked_value(mtype: MarkerType, marker: Marker) -> int:
    """The same edge as :func:`_agree_value`, read from a decided or proposed marker."""
    return marker.end_ms if mtype in _START_SEGMENTS else marker.start_ms


def _agree(a: Candidate, b: Candidate, duration_ms: int) -> bool:
    return abs(_agree_value(a, duration_ms) - _agree_value(b, duration_ms)) <= _tolerance_ms(a.type)


def marker_agreement(candidate: Candidate, marker: Marker, duration_ms: int) -> tuple[bool, int]:
    """How one source's answer compares with a decided span, on the edge the decision judges its type on: the end of
    an intro or recap, the start of credits or a preview.

    Args:
        candidate: The source's answer.
        marker: A decided span of the same type.
        duration_ms: The file's length.

    Returns:
        Whether they agree, and how far apart that edge is in milliseconds.
    """
    gap = abs(_agree_value(candidate, duration_ms) - _checked_value(candidate.type, marker))
    return gap <= _tolerance_ms(candidate.type), gap


def _precedence(source: Source, order: tuple[str, ...]) -> int:
    try:
        return order.index(source.value)
    except ValueError:
        return len(order)


def _sort_key(ctx: DecisionContext) -> Callable[[Candidate], tuple]:
    """Key ranking candidates best-first.

    Order: the user's source order (sources missing from it rank after every listed one), then
    Source enum declaration order, then higher confidence (a NaN or infinite confidence counts as
    0.0, since NaN compares false both ways and would make the order depend on input order), then
    the shorter skip -- the safer checked edge (earlier intro/recap end, later credits/preview
    start), then the safer other edge (later intro/recap start, earlier resolved credits/preview
    end) -- then the raw end (no end first). The shorter-skip levels are a deliberate choice: when
    nothing else separates two candidates, a skip that is too short only shows the viewer more.
    Two candidates only tie when they differ in nothing but `origin` or `copied_from`, or in confidences that
    all rank as 0.0 (NaN/inf); either way they publish identical markers (an importer copy, the only candidate
    `copied_from` sets, never supplies an edge alone) -- so no result can depend on input order.
    """

    def key(c: Candidate) -> tuple:
        end = resolve_end_ms(c, ctx.duration_ms)
        shorter_skip = (end, -c.start_ms) if c.type in _START_SEGMENTS else (-c.start_ms, end)
        return (
            _precedence(c.source, ctx.source_order),
            _ENUM_ORDER[c.source],
            -(c.confidence if math.isfinite(c.confidence) else 0.0),
            *shorter_skip,
            -1 if c.end_ms is None else c.end_ms,
        )

    return key


def _source_sort_key(ctx: DecisionContext) -> Callable[[Source], tuple[int, int]]:
    """Key for ranking bare Source values (e.g. a decided_by list): user's order, then enum order."""
    return lambda s: (_precedence(s, ctx.source_order), _ENUM_ORDER[s])


def _own_marker(candidate: Candidate, ctx: DecisionContext) -> Marker:
    """A marker made of one candidate's own edges, credited to its source alone."""
    return Marker(
        type=candidate.type,
        start_ms=candidate.start_ms,
        end_ms=resolve_end_ms(candidate, ctx.duration_ms),
        decided_by=(candidate.source.value,),
    )


def _no_evidence(mtype: MarkerType, proposed: Marker | None, reason: str) -> TypeDecision:
    """Nothing is published for the type; ``proposed`` is the closest answer there was, kept for the Inspector."""
    return TypeDecision(mtype, DecisionStatus.NO_EVIDENCE, (), proposed, reason)


def _reads_that_agree(marker: Marker, candidates: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """The file reads that settle a disagreement about a marker's checked edge (an intro's or recap's end, credits' or a
    preview's start) and agree with it: credit text (``_WINS_A_DISAGREEMENT``), and for an intro a chapter gave, season
    audio, which hears where the titles the season shares stop."""
    settles = _WINS_A_DISAGREEMENT
    if marker.type is MarkerType.INTRO and Source.CHAPTERS.value in marker.decided_by:
        settles = settles | {Source.SEASON_AUDIO}
    checked = _checked_value(marker.type, marker)
    tol = _tolerance_ms(marker.type)
    return [c for c in candidates if c.source in settles and abs(_agree_value(c, ctx.duration_ms) - checked) <= tol]


def _rests_on_a_file_read(marker: Marker, candidates: list[Candidate], ctx: DecisionContext) -> bool:
    """Whether a read of this file backs a decided marker (:func:`_reads_that_agree`). Credit text must be credited with
    it; season audio agreeing with an intro chapter backs it even where the chapter decided alone."""
    return any(
        c.source is Source.SEASON_AUDIO or c.source.value in marker.decided_by
        for c in _reads_that_agree(marker, candidates, ctx)
    )


def _credit_text_with_own_marker(candidates: list[Candidate], ctx: DecisionContext) -> Candidate | None:
    """The best-ranked candidate that wins a disagreement (``_WINS_A_DISAGREEMENT``, credit text) whose own edges are
    sane; None otherwise."""
    reads = [c for c in candidates if c.source in _WINS_A_DISAGREEMENT and _marker_is_sane(_own_marker(c, ctx), ctx)]
    return min(reads, key=_sort_key(ctx), default=None)


def _agreeing_cliques(candidates: list[Candidate], mtype: MarkerType, ctx: DecisionContext) -> list[list[Candidate]]:
    """Every maximal set of mutually agreeing candidates that spans >= 2 independent groups and holds a candidate
    that is neither a server marker nor season audio (so it may supply times, and season audio and a server's own
    detection never decide together).

    Agreement compares exactly one number per candidate (end for intro/recap, start for
    credits/preview) against a fixed tolerance, so every maximal agreeing set is a contiguous
    window over candidates sorted by that number: sort, then for each left edge slide the right
    edge out as far as the tolerance allows. A window that doesn't reach further right than the
    last one is a subset of it and is skipped. The windows come back in ascending order of their
    smallest compared value, each sorted best-first. A window of server markers alone (a server's
    own and an importer plugin's copy) publishes nothing; the contradiction guard still counts it.
    """
    tol = _tolerance_ms(mtype)
    rank = _sort_key(ctx)
    by_value = sorted(candidates, key=lambda c: (_agree_value(c, ctx.duration_ms), rank(c)))
    values = [_agree_value(c, ctx.duration_ms) for c in by_value]
    cliques: list[list[Candidate]] = []
    last_hi, hi = -1, 0
    for lo in range(len(by_value)):
        hi = max(hi, lo)
        while hi + 1 < len(by_value) and values[hi + 1] - values[lo] <= tol:
            hi += 1
        if hi <= last_hi:
            continue
        last_hi = hi
        window = by_value[lo : hi + 1]
        if len({_group(c) for c in window}) >= 2 and any(c.source not in AUDIO_OR_SERVER for c in window):
            cliques.append(sorted(window, key=rank))
    return cliques


def _safer_other_edge(
    mtype: MarkerType, suppliers: list[Candidate], ctx: DecisionContext
) -> tuple[int, list[Candidate]]:
    """The safer unchecked edge across `suppliers` and the candidates that have it.

    Intro/recap: the latest start. Credits/preview: the earliest end (a missing/EOF end resolves to
    duration first). Both shorten the skip rather than grow it.
    """
    if mtype in _START_SEGMENTS:
        value = max(c.start_ms for c in suppliers)
        return value, [c for c in suppliers if c.start_ms == value]
    value = min(resolve_end_ms(c, ctx.duration_ms) for c in suppliers)
    return value, [c for c in suppliers if resolve_end_ms(c, ctx.duration_ms) == value]


def _backed_starts(suppliers: list[Candidate]) -> list[Candidate]:
    """The candidates whose start another source has too, within ``INTRO_START_BACKED_MS``; all of them when none is.

    One source alone can list the titles from partway in (Cosmos S01E08: 93 s, where two others have 60 and 64 s). A
    server's own marker backs a start as any other does: it can take the skip back to where another source has it, never
    before that. IntroDB and TheIntroDB back each other here, though they count as one source for whether there is an
    intro. An importer plugin's copy says nothing its database doesn't.
    """

    def backs(o: Candidate, c: Candidate) -> bool:
        copied = Source.SERVER_MARKERS_IMPORTED in (o.source, c.source) and _group(o) == _group(c)
        return o.source is not c.source and not copied and abs(o.start_ms - c.start_ms) <= INTRO_START_BACKED_MS

    return [c for c in suppliers if any(backs(o, c) for o in suppliers)] or suppliers


def _edge_pool(mtype: MarkerType, confirmed: list[Candidate]) -> list[Candidate]:
    """The candidates of ``confirmed`` whose unchecked edge may be taken. An intro's or recap's start comes from none
    that may be only part of the opening (:func:`_partial_season_match`) and, where one is, from one another source
    backs (:func:`_backed_starts`); credits and previews take any."""
    if mtype not in _START_SEGMENTS:
        return confirmed
    return _backed_starts([c for c in confirmed if not _partial_season_match(c, confirmed)] or confirmed)


def _edges(mtype: MarkerType, checked: int, other: int) -> tuple[int, int]:
    """(start_ms, end_ms) from the checked edge and the unchecked edge."""
    return (other, checked) if mtype in _START_SEGMENTS else (checked, other)


def _composed_marker(mtype: MarkerType, checked: int, other: int, sources: set[Source], ctx: DecisionContext) -> Marker:
    """A marker from its checked and unchecked edges, credited to `sources` in source order."""
    start_ms, end_ms = _edges(mtype, checked, other)
    decided_by = tuple(s.value for s in sorted(sources, key=_source_sort_key(ctx)))
    return Marker(type=mtype, start_ms=start_ms, end_ms=end_ms, decided_by=decided_by)


def _marker_is_sane(marker: Marker, ctx: DecisionContext) -> bool:
    """Whether a composed marker's times pass :func:`sanity_problem`. The online-logo check judges an online answer as
    it came, not a marker composed from one it kept and another source's edge, so it isn't asked here."""
    probe = Candidate(marker.type, marker.start_ms, marker.end_ms, Source(marker.decided_by[0]))
    return _times_problem(probe, ctx) is None


def _compose_cluster(
    cluster: list[Candidate], mtype: MarkerType, ctx: DecisionContext, *, text_start: bool = False
) -> tuple[Marker, Candidate]:
    """Build the marker a cluster of >= 2 independent groups would publish, and its time winner.

    Only confirming candidates (those agreeing with a member of a different independent group)
    may supply times. The checked edge comes from the best-ranked confirming non-server candidate
    (source order first, see :func:`_sort_key`). The unchecked edge is the safer value across every confirming
    candidate, server markers included -- intro/recap start = the latest start another source backs
    (:func:`_backed_starts`), credits/preview end = the earliest end (a missing/EOF end resolves to duration first) --
    so a server marker can shorten the skip, or take its start back to where another source has it, but never sets
    the checked edge. :func:`_agreeing_cliques` only
    returns clusters holding a non-server candidate, and every member of one confirms.

    decided_by names the winner, whichever candidate(s) supplied the unchecked edge, and every
    other confirming candidate that directly agrees with the winner, in source order.

    An intro's or recap's end: with a confirming source that reads this file (``_READS_THE_FILE``), an answer
    :func:`timed_on_any_release` doesn't supply it, whatever the order -- its times come from another release (South
    Park S01: IntroDB's 30.0 s and season audio's 33.6 s agree, the theme ends at 35.5 s). Credits keep the order,
    except with ``text_start`` (a cluster weighed against a credits chapter, rule 3): a confirming credit text answer
    then supplies the start, which it reads from this file's frames. A confirming credit text answer also supplies the
    start when the source-order winner's is too far from it (:func:`_text_starts_over`).

    An intro left under ``MIN_SHARED_INTRO_MS`` by another answer's late start, where season audio heard titles at
    least that long from more than ``INTRO_END_TOLERANCE_MS`` earlier, takes season audio's start: the few seconds
    left aren't the titles.
    """
    confirmed = [c for c in cluster if any(_group(o) != _group(c) and _agree(c, o, ctx.duration_ms) for o in cluster)]
    confirmed_non_server = [c for c in confirmed if c.source not in SERVER_SOURCES]
    rank = _sort_key(ctx)
    file_edge = mtype in _START_SEGMENTS and any(c.source in _READS_THE_FILE for c in confirmed_non_server)

    def winner_key(c: Candidate) -> tuple:
        return file_edge and timed_on_any_release(c), text_start and c.source is not Source.CREDITS_TEXT, rank(c)

    winner = min(confirmed_non_server, key=winner_key)
    if mtype is MarkerType.CREDITS:
        text = min((c for c in confirmed_non_server if c.source is Source.CREDITS_TEXT), key=rank, default=None)
        if text is not None and _text_starts_over(text, winner, ctx):
            winner = text
    other_edge, edge_suppliers = _safer_other_edge(mtype, _edge_pool(mtype, confirmed), ctx)
    agreeing_with_winner = [c for c in confirmed if _agree(winner, c, ctx.duration_ms)]
    sources = {c.source for c in [winner, *edge_suppliers, *agreeing_with_winner]}
    marker = _composed_marker(mtype, _agree_value(winner, ctx.duration_ms), other_edge, sources, ctx)
    short = marker.end_ms - marker.start_ms < MIN_SHARED_INTRO_MS
    if mtype is MarkerType.INTRO and short and _marker_is_sane(marker, ctx):
        earlier = [
            c
            for c in _edge_pool(mtype, confirmed)
            if c.source is Source.SEASON_AUDIO
            and resolve_end_ms(c, ctx.duration_ms) - c.start_ms >= MIN_SHARED_INTRO_MS
            and c.start_ms < marker.start_ms - INTRO_END_TOLERANCE_MS
        ]
        if earlier:
            start_ms = min(c.start_ms for c in earlier)
            marker = _composed_marker(mtype, marker.end_ms, start_ms, sources | {Source.SEASON_AUDIO}, ctx)
    return marker, winner


def _text_starts_over(text: Candidate, winner: Candidate, ctx: DecisionContext) -> bool:
    """Whether credit text supplies the start of agreeing credits answers over the source-order winner (rule 4).

    The online answers were timed on whichever release their users had. More than ``TEXT_OVER_ONLINE_MS`` from credit
    text's, a start gives way (one show's episodes: IntroDB, read on this file's clock, 6-7 s into the roll where credit
    text had its first card). On an episode, an online database's start does from ``EPISODE_TEXT_AFTER_ONLINE_MS``
    before it: skipping there cuts the end of the last scene.
    """
    later_ms = text.start_ms - winner.start_ms
    if abs(later_ms) > TEXT_OVER_ONLINE_MS:
        return True
    return not ctx.is_movie and winner.source in ONLINE_SOURCES and later_ms > EPISODE_TEXT_AFTER_ONLINE_MS


def _partial_season_match(candidate: Candidate, confirmed: list[Candidate]) -> bool:
    """Whether a season audio intro may be only part of the opening, so it doesn't set an agreed intro's start (rule 4):
    one other episode supports it (:func:`support_of`), and an agreeing answer of another source that isn't a
    server's marker starts more than ``PARTIAL_MATCH_EARLIER_START_MS`` (15 s) before it. Two files can share only part
    of their opening (a season split over three disks left two episodes matched with each other alone, at 63-112 s of a
    5-112 s title sequence IntroDB had right), where a stretch more episodes share is the opening itself.
    """
    if candidate.source is not Source.SEASON_AUDIO or support_of(candidate) != 1:
        return False
    return any(
        c.source not in SERVER_SOURCES
        and _group(c) != _group(candidate)
        and candidate.start_ms - c.start_ms > PARTIAL_MATCH_EARLIER_START_MS
        for c in confirmed
    )


def _contradicting_groups(marker: Marker, pool: list[Candidate], ctx: DecisionContext) -> list[str]:
    """Groups of every agreeing cross-group pair in `pool` whose members are both beyond tolerance of marker.

    Such a pair is two independent sources saying the published checked edge is wrong. Agreement
    isn't transitive, so a third candidate agreeing with both the result and the pair (a bridge)
    can merge everything into one cluster without the pair ever agreeing with the result itself.
    """
    d = ctx.duration_ms
    value = _checked_value(marker.type, marker)
    far = [c for c in pool if abs(_agree_value(c, d) - value) > _tolerance_ms(marker.type)]
    pairs = [(a, b) for a, b in combinations(far, 2) if _group(a) != _group(b) and _agree(a, b, d)]
    return sorted({_group(c) for pair in pairs for c in pair})


def _chosen_chapter(chapters: Iterable[Candidate], duration_ms: int) -> Candidate:
    """The chapter of a type the rules decide from (rule 3), of at least one: the first intro or recap chapter, or the
    last credits or preview one; on a tied start, the one with the earlier end (shorter skip)."""

    def key(c: Candidate) -> tuple[int, int]:
        return c.start_ms if c.type in _START_SEGMENTS else -c.start_ms, resolve_end_ms(c, duration_ms)

    return min(chapters, key=key)


def intro_chapter_length_ms(candidates: Iterable[Candidate], duration_ms: int) -> int | None:
    """How long the intro chapter the rules would decide from lasts (one episode's input to the season check).

    Args:
        candidates: The episode's evidence (only its sane intro chapters count).
        duration_ms: The episode's duration.

    Returns:
        The chosen intro chapter's length, or None when the episode has no sane intro chapter.
    """
    sanity = DecisionContext(duration_ms, False, frozenset({MarkerType.INTRO}), ())
    chapters = [
        c
        for c in candidates
        if c.source is Source.CHAPTERS and c.type is MarkerType.INTRO and sanity_problem(c, sanity) is None
    ]
    if not chapters:
        return None
    chosen = _chosen_chapter(chapters, duration_ms)
    return resolve_end_ms(chosen, duration_ms) - chosen.start_ms


def intro_chapter_limit_ms(other_lengths_ms: Sequence[int]) -> int | None:
    """The longest intro chapter that may still decide alone, from the season's other intro chapters.

    Args:
        other_lengths_ms: :func:`intro_chapter_length_ms` of every other episode of the season that has one.

    Returns:
        ``max(2 x median, median + 30 s)`` rounded down (lengths are whole ms, so "longer than" is unchanged), or None
        with fewer than two other episodes.
    """
    if len(other_lengths_ms) < SEASON_INTRO_CHAPTERS_MIN_OTHERS:
        return None
    median = statistics.median(other_lengths_ms)
    return math.floor(max(2 * median, median + SEASON_INTRO_CHAPTER_MIN_MARGIN_MS))


def _decide_from_chapters(
    mtype: MarkerType, chapters: list[Candidate], others: list[Candidate], ctx: DecisionContext
) -> TypeDecision:
    """Accept the first intro/recap or last credits/preview chapter unless agreeing sources contradict it.

    When >= 2 independent non-chapter groups agree with the chapter's checked edge, and the safer
    unchecked edge across the chapter and those agreeing candidates (:func:`_edge_pool`; server markers included: they
    may shorten the skip) is safer than the chapter's own, it replaces the chapter's; decided_by then adds every
    agreeing source. A replacement that fails sanity leaves the chapter's own edges.

    An intro chapter longer than the season's limit (``ctx.intro_chapter_limit_ms``) needs one agreeing group instead
    of none, and not markers already on a server (a chapter they alone confirm still counts as chapters alone, rule
    7); the agreeing candidates then shorten the skip the same way and are always credited. Without one, the other
    answers decide on their own where they can (:func:`_decide_type`).

    Agreeing clusters that contradict the chapter leave the type undecided, unless the detector that reads this file
    settles it (:func:`_reads_that_agree`: credit text, season audio for an intro). Agreeing with the chapter, it keeps
    the chapter, credited with it. An intro's agreeing clusters decide when season audio is in each
    (:func:`_audio_over_chapter`). Credits (rule 3):
    a cluster holding credit text is weighed at credit text's start. When every cluster that contradicts the chapter
    holds credit text and a source of another group, a server's own marker included, they decide instead
    (:func:`_text_over_chapter`). A SkipDB answer contradicting a chapter nothing else agrees with leaves it undecided
    while credit text is among the sources and hasn't answered, so the file's frames are read
    (``TEXT_CHECKS_CHAPTER_REASON``).
    """
    chosen = _chosen_chapter(chapters, ctx.duration_ms)
    chapter_marker = _own_marker(chosen, ctx)
    chapter_value = _checked_value(mtype, chapter_marker)
    tol = _tolerance_ms(mtype)
    text_start = mtype is MarkerType.CREDITS
    contradicting: list[tuple[list[Candidate], Marker]] = []
    for cluster in _agreeing_cliques(others, mtype, ctx):
        other_marker, _ = _compose_cluster(cluster, mtype, ctx, text_start=text_start)
        if abs(_checked_value(mtype, other_marker) - chapter_value) > tol:
            contradicting.append((cluster, other_marker))
    if contradicting:
        clusters = [cluster for cluster, _ in contradicting]
        overruled = None
        if text_start:
            overruled = _text_over_chapter(clusters, mtype, ctx)
        elif mtype is MarkerType.INTRO:
            overruled = _audio_over_chapter(clusters, chapter_marker, others, ctx)
        if overruled is not None:
            return overruled
        names = ", ".join(_source_names(contradicting[0][1].decided_by))
        reason = f"{_CHAPTERS_CONTRADICTED}: {names}"
        if reads := _reads_that_agree(chapter_marker, others, ctx):
            confirmed = _chapter_a_read_confirms(chosen, reads, ctx)
            return replace(confirmed, reason=f"{confirmed.reason}; {reason}")
        return _no_evidence(mtype, chapter_marker, reason)
    if text_start and _text_should_check_chapter(chapter_value, others, ctx):
        return _no_evidence(mtype, chapter_marker, TEXT_CHECKS_CHAPTER_REASON)
    if mtype is MarkerType.INTRO and _audio_should_check_chapter(chapter_marker, others, ctx):
        return _no_evidence(mtype, chapter_marker, AUDIO_CHECKS_CHAPTER_REASON)
    if text_start and (moved := _text_moves_chapter(chosen, chapter_marker, others, ctx)) is not None:
        return moved

    marker = chapter_marker
    agreeing = [c for c in others if abs(_agree_value(c, ctx.duration_ms) - chapter_value) <= tol]
    limit = ctx.intro_chapter_limit_ms
    suspect = (
        mtype is MarkerType.INTRO and limit is not None and chapter_marker.end_ms - chapter_marker.start_ms > limit
    )
    if suspect and all(c.source in SERVER_SOURCES for c in agreeing):
        return _no_evidence(mtype, chapter_marker, LONG_INTRO_CHAPTER_REASON)
    if len({_group(c) for c in agreeing}) >= (1 if suspect else 2):
        other_edge, _ = _safer_other_edge(mtype, _edge_pool(mtype, [chosen, *agreeing]), ctx)
        if mtype in _START_SEGMENTS:
            safer = other_edge > chapter_marker.start_ms
        else:
            safer = other_edge < chapter_marker.end_ms
        sources = {Source.CHAPTERS, *(c.source for c in agreeing)}
        if safer:
            marker = _composed_marker(mtype, chapter_value, other_edge, sources, ctx)
            if not _marker_is_sane(marker, ctx):
                marker = chapter_marker  # the chapter stands as it is; the agreeing sources' edge isn't taken
        elif suspect:  # an intro: the chapter keeps its own start
            marker = _composed_marker(mtype, chapter_value, chapter_marker.start_ms, sources, ctx)
    confirming = {c.source for c in agreeing} - SERVER_SOURCES
    confirmed_by = tuple(s.value for s in sorted(confirming, key=_source_sort_key(ctx)))
    return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, "chapters", confirmed_by=confirmed_by)


def _chapter_a_read_confirms(chapter: Candidate, reads: Sequence[Candidate], ctx: DecisionContext) -> TypeDecision:
    """The chapter as it is, credited with the reads of this file that agree with it."""
    sources = {chapter.source, *(c.source for c in reads)}
    decided_by = tuple(s.value for s in sorted(sources, key=_source_sort_key(ctx)))
    marker = replace(_own_marker(chapter, ctx), decided_by=decided_by)
    labels = " and ".join(dict.fromkeys(_SOURCE_LABELS[c.source] for c in reads))
    reason = f"chapters, {labels} agrees"
    confirmed_by = tuple(source for source in decided_by if source != chapter.source.value)
    return TypeDecision(chapter.type, DecisionStatus.DECIDED, (marker,), None, reason, confirmed_by=confirmed_by)


def _text_over_chapter(clusters: list[list[Candidate]], mtype: MarkerType, ctx: DecisionContext) -> TypeDecision | None:
    """Credits decided by the agreeing clusters that contradict a credits chapter, when each holds credit text and a
    source of another group (rule 3): the file's own frames and an independent answer outvote the chapter (one season's
    run of episodes: a streaming release's "Credits" chapters 40-70 s late, credit text and SkipDB within 2 s of the
    frame-checked start). Every cluster spans two groups (:func:`_agreeing_cliques`), so one with credit text holds
    another group's answer too. A server's own marker counts: Plex and Emby markers are never read back from an item
    this app published to, so it is the server's own reading of the frames (production server, 2026-12-06: 195 files
    left without credits, the chapter starting on the closing scene in 4 of 5 frame-checked). The start is credit
    text's; the rest is composed as rule 4 composes.

    Returns:
        The decision, or None when a cluster lacks credit text or the clusters disagree with each other: the chapter
        is then judged as before (``_decide_from_chapters``).
    """
    if not all(any(c.source is Source.CREDITS_TEXT for c in cluster) for cluster in clusters):
        return None
    decision = _decide_from_cliques(mtype, clusters, ctx, text_start=True)
    if not _agreed(decision):
        return None
    return replace(decision, reason=TEXT_OVER_CHAPTER_REASON + ", ".join(_decided_marker(decision).decided_by))


def _decided_marker(decision: TypeDecision) -> Marker:
    """The one span of a DECIDED decision still on the start rules, before a stage may add sections."""
    assert len(decision.markers) == 1, decision
    return decision.markers[0]


def _agreed(decision: TypeDecision) -> bool:
    """Whether :func:`_decide_from_cliques` decided from the agreement itself, not from one file read's own edges
    (its fallback when the composed marker fails sanity): one source never overrules a chapter (rule 3)."""
    return decision.status is DecisionStatus.DECIDED and len(_decided_marker(decision).decided_by) > 1


def chapter_hint(chapter_start_ms: int, *, moves: bool, to_ms: int | None = None) -> str:
    """The label a credit text answer read against a credits chapter carries (``Candidate.origin``): which chapter it
    read the frames against, and whether they show that chapter off the roll the answer starts
    (``credits.rule_j.chapter_moves_to``), so the rules move only the chapter it was read for
    (:func:`_text_moves_chapter`).

    Args:
        chapter_start_ms: The chapter's start.
        moves: The frames show the chapter off the roll.
        to_ms: Where the frames put the moved chapter's start when that isn't the answer's own start (a chapter on the
            story before the first text of a roll rule J reads later, version 7); None for the answer's start.

    Returns:
        The label.
    """
    verdict = "the frames move" if moves else "the frames keep"
    target = f" to {to_ms} ms" if moves and to_ms is not None else ""
    return f"{verdict} the credits chapter at {chapter_start_ms} ms{target}"


def read_chapter_hint(label: str) -> tuple[int, bool, int | None] | None:
    """:func:`chapter_hint`'s label read back.

    Args:
        label: A credit text answer's label (``Candidate.origin``, stored as the evidence row's ``label``).

    Returns:
        ``(chapter_start_ms, moves, to_ms)`` (``to_ms`` None: the answer's own start), or None when the label isn't
        such a hint.
    """
    match = _CHAPTER_HINT_RE.match(label or "")
    if match is None:
        return None
    return int(match.group(2)), match.group(1) == "move", None if match.group(3) is None else int(match.group(3))


def chapter_over_story(chapter_start_ms: int, duration_ms: int) -> Candidate:
    """Credit text's answer that a credits chapter sits on story, with no credits to skip after it: the frames move it
    to the file's end. It starts there too, so no rule reads it as credits; :func:`story_chapter_ms` reads it back.

    Args:
        chapter_start_ms: The chapter's start.
        duration_ms: The file's duration.

    Returns:
        The answer.
    """
    label = chapter_hint(chapter_start_ms, moves=True, to_ms=duration_ms)
    return Candidate(MarkerType.CREDITS, duration_ms, duration_ms, Source.CREDITS_TEXT, origin=label)


def story_chapter_ms(start_ms: int | None, label: str) -> int | None:
    """The chapter a :func:`chapter_over_story` answer is about.

    Args:
        start_ms: The credit text answer's start.
        label: Its label (``Candidate.origin``, stored as the evidence row's ``label``).

    Returns:
        The chapter's start, or None for any other answer: only this one names its own start as where the chapter goes
        (:func:`chapter_hint` leaves that out for a found start).
    """
    hint = read_chapter_hint(label)
    return hint[0] if hint is not None and hint[2] is not None and hint[2] == start_ms else None


def credits_chapter_start_ms(
    candidates: Iterable[Candidate],
    *,
    duration_ms: int,
    is_movie: bool,
    credits_window_ms: int = 0,
    movie_credits_max_from_end_ms: int = MOVIE_CREDITS_MAX_FROM_END_MS,
) -> int | None:
    """The start of the credits chapter the rules decide from (rule 3: the last sane credits chapter, on a tied start
    the one with the earlier end), which the credit text detector reads the file against.

    Args:
        candidates: The file's evidence.
        duration_ms: The file's duration.
        is_movie: The file is a movie.
        credits_window_ms: The credits window the user chose for the file's kind, 0 for Automatic.
        movie_credits_max_from_end_ms: How far before the end a movie's credits may start.

    Returns:
        The chapter's start, or None when the file has no sane credits chapter.
    """
    ctx = DecisionContext(
        duration_ms,
        is_movie,
        frozenset({MarkerType.CREDITS}),
        (),
        movie_credits_max_from_end_ms=movie_credits_max_from_end_ms,
        credits_window_ms=credits_window_ms,
    )
    chapters = [
        c
        for c in candidates
        if c.source is Source.CHAPTERS and c.type is MarkerType.CREDITS and sanity_problem(c, ctx) is None
    ]
    if not chapters:
        return None
    return _chosen_chapter(chapters, duration_ms).start_ms


def _text_moves_chapter(
    chosen: Candidate, chapter: Marker, others: list[Candidate], ctx: DecisionContext
) -> TypeDecision | None:
    """Credits whose start credit text moved off the chapter (rule 3): the detector read the frames against
    this chapter and found it off the roll its answer starts (:func:`chapter_hint` with ``moves``,
    ``credits.rule_j.chapter_moves_to``: inside the roll, or on the last shot before it). The chapter gives the window
    and its end; credit text the start -- the hint's own start when it names one (the first text after a chapter on the
    story, version 7), else the answer's (a release's "Credits" chapter was more than 5 s off the first card on 10 of 41
    frame-checked files, 3 of them on the story). Nothing else may agree with the chapter's start: a source that does
    keeps it, as one source never overrides a chapter another confirms.

    Returns:
        The decision, or None when there is no such answer, another source agrees with the chapter, or the moved marker
        fails sanity.
    """
    tol = _tolerance_ms(MarkerType.CREDITS)
    text = [
        (c, hint)
        for c in others
        if c.source is Source.CREDITS_TEXT
        and (hint := read_chapter_hint(c.origin)) is not None
        and hint[:2] == (chosen.start_ms, True)
    ]
    if len(text) != 1:
        return None
    answer, (_, _, to_ms) = text[0]
    start_ms = answer.start_ms if to_ms is None else to_ms
    if abs(start_ms - chapter.start_ms) <= tol:
        return None
    if any(c.source is not Source.CREDITS_TEXT and abs(c.start_ms - chapter.start_ms) <= tol for c in others):
        return None
    end = min(chapter.end_ms, resolve_end_ms(answer, ctx.duration_ms))
    marker = _composed_marker(MarkerType.CREDITS, start_ms, end, {Source.CHAPTERS, Source.CREDITS_TEXT}, ctx)
    if not _marker_is_sane(marker, ctx):
        return None
    return TypeDecision(MarkerType.CREDITS, DecisionStatus.DECIDED, (marker,), None, TEXT_MOVES_CHAPTER_REASON)


def _audio_over_chapter(
    clusters: list[list[Candidate]], chapter: Marker, others: list[Candidate], ctx: DecisionContext
) -> TypeDecision | None:
    """An intro decided by the agreeing clusters that contradict an intro chapter, when each holds this season's audio
    answer and a source of another group that isn't a server's marker (rule 3). Season audio is the sound this file
    shares with the season's other episodes, so with an independent answer it outvotes a release's label: the chapter
    may run on into the episode, stop partway through the titles (before the title card, or at a chorus) or lie off them
    altogether (a release's chapters 60-100 s late, over the story). Composed as rule 4 composes. Without season audio
    the online answers don't decide: they can agree on an end that runs into the episode. Every cluster holds a source
    that is neither a server's marker nor season audio (:func:`_agreeing_cliques`), so one with season audio has the
    independent answer too.

    Returns:
        The decision, or None when a cluster lacks season audio, the clusters disagree with each other, or season audio
        agrees with the chapter too and the chapter ends first: the chapter is then judged as before
        (``_decide_from_chapters``).
    """
    if not all(any(c.source is Source.SEASON_AUDIO for c in cluster) for cluster in clusters):
        return None
    decision = _decide_from_cliques(MarkerType.INTRO, clusters, ctx)
    if not _agreed(decision):
        return None
    if _decided_marker(decision).end_ms > chapter.end_ms and _reads_that_agree(chapter, others, ctx):
        return None
    return replace(decision, reason=AUDIO_OVER_CHAPTER_REASON + ", ".join(_decided_marker(decision).decided_by))


def _may_still_answer(source: Source, ctx: DecisionContext) -> bool:
    """Whether a rule can wait for this source's answer: it is turned on and hasn't read the file yet."""
    return source.value in ctx.source_order and source not in ctx.answered_sources


def _audio_should_check_chapter(chapter: Marker, others: list[Candidate], ctx: DecisionContext) -> bool:
    """Whether an intro chapter waits for season audio (rule 3): an online answer (IntroDB, TheIntroDB, SkipDB or an
    importer plugin's copy of one) ends inside the chapter, more than the tolerance before its end, nothing else agrees
    with the chapter's end, and season audio is among the sources and hasn't answered. Only an end inside the chapter
    asks: the chapter may then skip into the episode. Any other lone answer leaves the chapter deciding without the
    season being read for it: one source still never overrides a chapter. Season audio agreeing with the online answer
    does, wherever they end (:func:`_audio_over_chapter`)."""
    if not _may_still_answer(Source.SEASON_AUDIO, ctx):
        return False
    if any(c.source in SEASON_AUDIO_SOURCES for c in others):
        return False
    tol = _tolerance_ms(MarkerType.INTRO)
    ends = [(c, resolve_end_ms(c, ctx.duration_ms)) for c in others]
    if any(abs(end - chapter.end_ms) <= tol for _c, end in ends):
        return False
    return any(is_online(c) and chapter.start_ms < end < chapter.end_ms - tol for c, end in ends)


def is_online(candidate: Candidate) -> bool:
    """An answer of IntroDB, TheIntroDB or SkipDB, or an importer plugin's copy of one."""
    return candidate.source in ONLINE_SOURCES or candidate.source is Source.SERVER_MARKERS_IMPORTED


def _text_should_check_chapter(chapter_value: int, others: list[Candidate], ctx: DecisionContext) -> bool:
    """Whether a credits chapter waits for credit text (rule 3): a SkipDB answer (or an importer plugin's copy of one)
    starts more than the tolerance from it, nothing else agrees with it, credit text is among the sources and hasn't
    answered. SkipDB matches this file's duration, so its disagreement is worth reading the frames for; one source
    still never overrides a chapter. A server's marker made for an earlier file never reaches here (it confirms
    nothing, :func:`decide`)."""
    if not _may_still_answer(Source.CREDITS_TEXT, ctx) or any(c.source is Source.CREDITS_TEXT for c in others):
        return False
    tol = _tolerance_ms(MarkerType.CREDITS)
    if any(abs(c.start_ms - chapter_value) <= tol for c in others):
        return False
    return any(_group(c) == Source.SKIPDB.value for c in others)


def _decide_from_cliques(
    mtype: MarkerType, cliques: list[list[Candidate]], ctx: DecisionContext, *, text_start: bool = False
) -> TypeDecision:
    """The decision of agreeing clusters. Clusters that conflict with each other leave the type undecided, unless
    exactly one of them holds credit text (``_WINS_A_DISAGREEMENT``): that cluster decides. A composed marker that
    fails sanity gives way to credit text's own edges, or leaves the type undecided; an intro's never has any."""
    composed = [_compose_cluster(cl, mtype, ctx, text_start=text_start) for cl in cliques]
    values = [_checked_value(mtype, m) for m, _ in composed]
    outvoted = ""
    if max(values) - min(values) > _tolerance_ms(mtype):
        rank = _sort_key(ctx)
        # Stable sort: clusters sharing a winner keep ascending compared-value order.
        ranked = sorted(composed, key=lambda mw: rank(mw[1]))
        names = " vs ".join(dict.fromkeys(_group_label(_group(winner)) for _, winner in ranked))
        read = [cl for cl in cliques if any(c.source in _WINS_A_DISAGREEMENT for c in cl)]
        if len(read) != 1:
            return _no_evidence(mtype, ranked[0][0], f"{_SOURCES_CONFLICT}: {names}")
        cliques = read
        outvoted = f"; agreeing sources conflict ({names}), the side credit text agrees with is used"

    merged = list({id(c): c for cl in cliques for c in cl}.values())
    marker, winner = _compose_cluster(merged, mtype, ctx, text_start=text_start)
    if not _marker_is_sane(marker, ctx):
        text_read = _credit_text_with_own_marker(merged, ctx)
        if text_read is None:
            return _no_evidence(mtype, _own_marker(winner, ctx), "agreeing sources disagree on the other edge")
        reason = f"single source ({text_read.source.value}); agreeing sources disagree on the other edge"
        return TypeDecision(mtype, DecisionStatus.DECIDED, (_own_marker(text_read, ctx),), None, reason)
    reason = "sources agree: " + ", ".join(marker.decided_by) + outvoted
    if mtype is MarkerType.CREDITS and not text_start and winner.source is Source.CREDITS_TEXT:
        others = {c.source for c in merged if c.source.value in marker.decided_by} - SERVER_SOURCES - {winner.source}
        if others:
            reason += f"; {TEXT_START_NOTE}"
    return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, reason)


def season_audio_overruled_chapter(reason: str) -> bool:
    """Whether an intro decision's reason says season audio and an independent source decided it over the file's own
    chapter (:func:`_audio_over_chapter`). A kept marker's reason only quotes what today's rules would do."""
    return AUDIO_OVER_CHAPTER_REASON in (reason or "") and not kept_before_rule_change(reason)


def took_start_from_text(reason: str) -> bool:
    """Whether a credits decision's reason says credit text supplied the start of the agreeing answers (rule 4).

    Args:
        reason: The decision's reason.

    Returns:
        True when it carries :data:`TEXT_START_NOTE`.
    """
    return f"; {TEXT_START_NOTE}" in (reason or "")


def _may_decide_alone(candidate: Candidate) -> bool:
    """Whether a candidate's source reads this file well enough to publish alone at "Medium" (rule 6): chapters, credits
    text, and season audio for intros.

    Season audio was only ever measured on intros (its credits were rejected at 54 % precision), so only an intro of it
    decides. SkipDB never does (``_AGREEMENT_ONLY``): its lone credits started early on a scale run, some by
    minutes (one episode: 6.7 min of story), and its lone intros missed their edges.
    """
    if candidate.source in _AGREEMENT_ONLY:
        return False
    if candidate.source is Source.SEASON_AUDIO:
        return candidate.type is MarkerType.INTRO
    return True


def _decide_from_single_source(mtype: MarkerType, sane: list[Candidate], ctx: DecisionContext) -> TypeDecision:
    """No two independent sources agree. Only a lone, self-consistent group may be published, one that
    checks this file's cut itself (not IntroDB/TheIntroDB, not SkipDB, not the previous season's audio, not markers
    already on servers; season audio only for an intro).

    Any second independent group here stops that when it disagrees, or when it agrees without being able to
    form a cluster (a server's own markers and an importer plugin's copy). The one exception: markers already
    on a server that agree with season audio are no second source (a server's intro detection matches audio too), but
    they don't hold it back either (the file check is used if nothing else is), so season audio
    decides exactly as it would alone and decided_by doesn't name them. Only season audio gets here that way: any
    other source that may decide alone forms a cluster with an agreeing server marker. A group whose own candidates
    don't all agree pairwise contradicts itself. The checked edge comes from the best-ranked candidate, the unchecked
    edge is the safer value across the group's candidates, and decided_by names the sources that supplied either edge.

    Where a second group disagrees, or the group's own candidates give an insane other edge, credit text
    (``_WINS_A_DISAGREEMENT``) still decides with its own edges: the file's own frames outrank an online
    answer timed on whichever release. Season audio doesn't: an intro disagreement stays undecided (measured: both sides
    wrong 6/10). A group that contradicts itself, or sources none of which may decide alone, decide nothing.
    """
    ranked = sorted(sane, key=_sort_key(ctx))
    groups = sorted({_group(c) for c in sane})
    proposal = next((c for c in ranked if _may_decide_alone(c)), None)
    own = [c for c in sane if proposal is not None and _group(c) == _group(proposal)]
    others = [c for c in sane if proposal is None or _group(c) != _group(proposal)]
    servers_only_agree = all(c.source in SERVER_SOURCES for c in others) and all(
        _agree(o, c, ctx.duration_ms) for o in others for c in own
    )
    if proposal is not None and servers_only_agree:
        if not all(_agree(a, b, ctx.duration_ms) for a, b in combinations(own, 2)):
            return _no_evidence(mtype, _own_marker(proposal, ctx), "source disagrees with itself")
        other_edge, edge_suppliers = _safer_other_edge(mtype, own, ctx)
        sources = {proposal.source, *(c.source for c in edge_suppliers)}
        marker = _composed_marker(mtype, _agree_value(proposal, ctx.duration_ms), other_edge, sources, ctx)
        reason = f"single source ({proposal.source.value})"
        if not _marker_is_sane(marker, ctx):
            if proposal.source not in _WINS_A_DISAGREEMENT:
                return _no_evidence(mtype, _own_marker(proposal, ctx), "sources disagree on the other edge")
            marker, reason = _own_marker(proposal, ctx), f"{reason}; sources disagree on the other edge"
        return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, reason)
    disagree = any(_group(a) != _group(b) and not _agree(a, b, ctx.duration_ms) for a, b in combinations(sane, 2))
    if disagree:
        reason = f"sources disagree: {', '.join(map(_group_label, groups))}"
        proposal = next((c for c in ranked if c.source in _WINS_A_DISAGREEMENT), None)
    elif _only_audio_and_server_markers({c.source for c in sane}):
        reason = SEASON_AUDIO_WITH_SERVER_REASON
    else:
        reason = _lone_answer_reason(mtype, sane, ranked[0])
    if proposal is not None:
        reason = f"single source ({proposal.source.value}); {reason}"
        return TypeDecision(mtype, DecisionStatus.DECIDED, (_own_marker(proposal, ctx),), None, reason)
    return _no_evidence(mtype, _own_marker(ranked[0], ctx), reason)


def _part_both_have(mtype: MarkerType, sane: list[Candidate], ctx: DecisionContext) -> TypeDecision | None:
    """The intro of a file where season audio and another source have the same titles, but start or end them too far
    apart to agree: the part they share, at least ``MIN_SHARED_INTRO_MS`` long, or ``MIN_SHORT_OPENING_MS`` (or
    all of season audio's) with the show's name on screen in season audio's. People leave a cast card or a fade out of
    the titles, and season audio stops where a season's episodes stop sounding alike. Whichever of the two is right,
    what they share lies inside the titles. A server's own marker isn't such a source, and nothing is decided where a
    server has one: with nothing written, that marker stays as it is.

    Args:
        mtype: The marker type (only intros are decided so).
        sane: Its candidates that passed the sanity checks, none agreeing with another independent one.
        ctx: The file's context.

    Returns:
        The decision with the longest such part, or None.
    """
    if mtype is not MarkerType.INTRO:
        return None
    if any(c.source is Source.SERVER_MARKERS for c in sane):
        return None
    shared = []
    for audio in (c for c in sane if c.source is Source.SEASON_AUDIO):
        least_ms = MIN_SHARED_INTRO_MS
        if audio.shows_name:  # a title card can be shorter: then all of it must be listed
            least_ms = min(MIN_SHORT_OPENING_MS, resolve_end_ms(audio, ctx.duration_ms) - audio.start_ms)
        for other in (c for c in sane if _group(c) != _group(audio)):
            spans = [(c.start_ms, resolve_end_ms(c, ctx.duration_ms)) for c in (audio, other)]
            start, end = max(a for a, _ in spans), min(b for _, b in spans)
            if end - start >= least_ms:
                shared.append((end - start, -_ENUM_ORDER[other.source], start, end, other.source))
    if not shared:
        return None
    _length, _order, start, end, source = max(shared)
    marker = _composed_marker(mtype, end, start, {Source.SEASON_AUDIO, source}, ctx)
    return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, f"{SHARED_PART_REASON}: {_names_of(marker)}")


def _lone_answer_reason(mtype: MarkerType, sane: list[Candidate], best: Candidate) -> str:
    """Why a type nothing disagrees about is still undecided: only one source (or only copies of one) answered.

    Args:
        mtype: The marker type.
        sane: Its candidates that passed the sanity checks.
        best: The best-ranked of them.

    Returns:
        E.g. ``only IntroDB has the intro; an online answer needs a check against the file``, or
        ``only season audio found the intro; matching audio needs another source to agree``.
    """
    sources = sorted({c.source for c in sane}, key=_ENUM_ORDER.__getitem__)
    names = " and ".join(dict.fromkeys(_SOURCE_LABELS.get(s, s.value) for s in sources))
    if set(sources) <= _READS_THE_FILE:
        found = "found"
    else:
        found = "has" if len(sources) == 1 else "have"
    return f"only {names} {found} the {mtype.value}; {_WHY_NOT_ALONE.get(best.source, _NEEDS_ANOTHER_SOURCE)}"


def _only_audio_and_server_markers(sources: set[Source]) -> bool:
    """Whether the sources are season audio plus markers already on a server and nothing else."""
    return bool(sources <= AUDIO_OR_SERVER and sources & SERVER_SOURCES and sources - SERVER_SOURCES)


def timed_on_any_release(candidate: Candidate) -> bool:
    """Whether a candidate's times may come from another release than this file: IntroDB, TheIntroDB, or an importer
    plugin's copy of them (they take no duration)."""
    if candidate.source is Source.SERVER_MARKERS_IMPORTED:
        return candidate.copied_from == _TIMED_ON_ANY_RELEASE_COPY
    return candidate.source in _TIMED_ON_ANY_RELEASE


def file_clock_may_matter(candidates: Iterable[Candidate], duration_ms: int) -> bool:
    """Whether reading online times on the file's clock (:func:`_on_file_clock`) can change a decision: an answer
    :func:`timed_on_any_release` has a candidate of its type from another independent group to agree with, and as it
    is it agrees with none of them or its times fall outside the file. A raw reading that agrees is kept unscaled, so
    the file's frame rate can't move it.

    Args:
        candidates: A file's evidence (of the sources turned on).
        duration_ms: The file's duration; 0 or less when unknown (then any disagreement may matter).

    Returns:
        True when the file's frame rate is worth reading for its decision.
    """
    found = list(candidates)
    for c in found:
        if not timed_on_any_release(c):
            continue
        others = [o for o in found if o.type is c.type and _group(o) != _group(c)]
        if not others:
            continue
        outside = duration_ms > 0 and (
            c.start_ms >= duration_ms or (c.end_ms is not None and c.end_ms > duration_ms + _end_allowance_ms(c))
        )
        if outside or not any(_agree(c, o, duration_ms) for o in others):
            return True
    return False


def _read_at_the_other_speed(
    raw: Candidate, scaled: Candidate, agreeing: list[Candidate], duration_ms: int
) -> Candidate:
    """An online answer whose end agrees with other sources' once scaled, with the edges it counts with.

    A release at another speed is off at both ends. Where scaling an intro or recap only brings the ends together, the
    listing just stops short of the titles (Hijack S02E07: 222-267 s, where Plex has 214-278 s), and its scaled start is
    in the middle of them: then it keeps the start it has and ends no later than those sources do.
    """
    if raw.type not in _START_SEGMENTS or any(
        abs(scaled.start_ms - o.start_ms) <= abs(raw.start_ms - o.start_ms) + SCALED_START_SLACK_MS for o in agreeing
    ):
        return scaled
    ends = [resolve_end_ms(c, duration_ms) for c in (scaled, *agreeing)]
    return replace(raw, end_ms=min(ends))


def _on_file_clock(of_type: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """One type's candidates that pass :func:`sanity_problem`, with online times read on the file's own clock where
    they were timed on a release at the other speed (``speed.online_time_scale``: a 25 fps file and a film-rate one).

    An answer :func:`timed_on_any_release` is read scaled only when, as it is, it agrees with no sane candidate of
    another independent group and, scaled, it is sane and agrees with one, at the edges
    :func:`_read_at_the_other_speed` gives it; that includes an answer that fails sanity as it is (credits timed on the
    longer film-rate release can start after a 25 fps file ends). A raw reading that agrees is always kept: an early
    intro can agree both ways (4.3 % of a 60 s end is 2.6 s), and scaling it then would move an edge no source reported.
    An answer that agrees neither way stays as it is, so it still disagrees (or, failing sanity, is left out). A
    server's own marker counts as on any file: one made for an earlier file of the item (``Candidate.stale``) is dropped
    as :func:`decide` starts, before this runs, and an older version's answer from a Plex server showing our markers
    isn't stored as evidence (``pipeline._drop_older_reader_answer``).

    Each answer is judged against the sane candidates as they came, so the result doesn't depend on their order.

    Args:
        of_type: One type's candidates.
        ctx: The file's context (its duration and frame rate).

    Returns:
        The sane candidates, a scaled answer in place of its raw one.
    """
    sane = [c for c in of_type if sanity_problem(c, ctx) is None]
    scale = online_time_scale(ctx.frame_rate)
    if scale is None:
        return sane
    d = ctx.duration_ms
    out = []
    for c in of_type:
        raw_sane = any(c is kept for kept in sane)
        if timed_on_any_release(c):
            others = [o for o in sane if _group(o) != _group(c)]
            end_ms = None if c.end_ms is None else round(c.end_ms * scale)
            scaled = replace(c, start_ms=round(c.start_ms * scale), end_ms=end_ms)
            agreeing = [o for o in others if _agree(scaled, o, d)]
            if (
                agreeing
                and not (raw_sane and any(_agree(c, o, d) for o in others))
                and sanity_problem(scaled, ctx) is None
            ):
                read = _read_at_the_other_speed(c, scaled, agreeing, d)
                out.append(read if sanity_problem(read, ctx) is None else scaled)
                continue
        if raw_sane:
            out.append(c)
    return out


def _without_another_releases_intro(sane: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """The candidates without an intro or recap that is season audio's on another release's clock (rule 14).

    An answer :func:`timed_on_any_release` is left out when, as it is, it agrees with no candidate of another group, and
    a season audio answer (this season's, not the previous season's hint) has its length within the 5 s end tolerance,
    a start more than ``OTHER_RELEASE_MIN_SHIFT_MS`` away, and both are at least ``OTHER_RELEASE_MIN_LENGTH_MS`` long
    or season audio's shows the show's name (``Candidate.shows_name``).
    Its times then say where the intro sits on a release with more or less before it, nothing about this file: it
    neither confirms nor contradicts, so season audio decides as it would alone. Each answer is judged against the
    candidates as they came, so the result doesn't depend on their order.

    Args:
        sane: One type's candidates as read on the file's clock (:func:`_on_file_clock`).
        ctx: The file's context.

    Returns:
        ``sane`` without such answers.
    """
    audio = [c for c in sane if c.source is Source.SEASON_AUDIO]
    if not audio:
        return sane
    d = ctx.duration_ms

    def on_another_clock(c: Candidate) -> bool:
        if c.type not in _START_SEGMENTS or not timed_on_any_release(c):
            return False
        if any(_group(o) != _group(c) and _agree(c, o, d) for o in sane):
            return False
        return any(
            (a.shows_name or min(_length_ms(c, d), _length_ms(a, d)) >= OTHER_RELEASE_MIN_LENGTH_MS)
            and _same_titles(c, a, d, within_ms=INTRO_END_TOLERANCE_MS)
            and abs(c.start_ms - a.start_ms) > OTHER_RELEASE_MIN_SHIFT_MS
            for a in audio
        )

    return [c for c in sane if not on_another_clock(c)]


def _confirmed_early_credits(of_type: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """Credit text and online starts that agree with each other inside the episode's tail but before the last 25 %.

    An episode under 30 minutes reads a tail longer than its last quarter, so a roll can start where the position rule
    refuses it: a short episode with a long roll, or a scene after the roll. Two independent readings of the same
    start, the file's own frames and an online database, are kept there; nothing else is (a chapter, a server's marker,
    an online answer alone). Each has to pass every other sanity check with only the window widened to the tail.

    Args:
        of_type: The credits candidates.
        ctx: The file's context.

    Returns:
        The agreeing candidates the usual rule refuses; empty when the tail reaches no earlier than the window the
        rules already keep.
    """
    if ctx.credits_scan_window_ms <= ctx.credits_window_ms:
        return []
    scan_ctx = replace(ctx, credits_window_ms=ctx.credits_scan_window_ms)
    in_tail = [c for c in of_type if sanity_problem(c, scan_ctx) is None]
    text = [c for c in in_tail if c.source is Source.CREDITS_TEXT]
    online = [c for c in in_tail if c.source in ONLINE_SOURCES]
    agreeing = [(t, o) for t in text for o in online if _agree(t, o, ctx.duration_ms)]
    # One of a pair may already be kept by the usual rule (an online start just inside the last quarter): only the
    # early ones are added.
    return [c for c in in_tail if sanity_problem(c, ctx) is not None and any(c is t or c is o for t, o in agreeing)]


def _story_chapters(of_type: list[Candidate]) -> set[int | None]:
    """The starts of the credits chapters credit text read as story (:func:`chapter_over_story`)."""
    return {story_chapter_ms(c.start_ms, c.origin) for c in of_type if c.source is Source.CREDITS_TEXT} - {None}


def _without_story_chapters(of_type: list[Candidate], sane: list[Candidate]) -> list[Candidate]:
    """``sane`` without the chapters of :func:`_story_chapters`."""
    on_story = _story_chapters(of_type)
    return [c for c in sane if c.source is not Source.CHAPTERS or c.start_ms not in on_story]


def _refused_only_for_starting_late(of_type: list[Candidate], ctx: DecisionContext) -> bool:
    return all(starts_late(c.start_ms, ctx.duration_ms) and fits_anywhere(c, ctx.duration_ms) for c in of_type)


def _failed_sanity_reason(count: int) -> str:
    """Why a type has nothing: each of the ``count`` answers it had failed :func:`sanity_problem`."""
    answers, their = ("answer", "its") if count == 1 else ("answers", "their")
    return f"{count} {answers} failed the sanity checks: {their} times can't be right for this file"


def _decide_type(
    mtype: MarkerType, of_type: list[Candidate], sane: list[Candidate], ctx: DecisionContext
) -> TypeDecision:
    """One type's decision from its candidates (``of_type``) and those of them read on the file's clock (``sane``,
    :func:`_on_file_clock`)."""
    if _story_chapters(of_type):
        sane = _without_story_chapters(of_type, sane)
        if not sane:
            return TypeDecision(mtype, DecisionStatus.NO_EVIDENCE, (), None, CHAPTER_OVER_STORY_REASON)
    if not sane:
        reason = NO_EVIDENCE_REASON if not of_type else _failed_sanity_reason(len(of_type))
        if mtype is MarkerType.INTRO and of_type and _refused_only_for_starting_late(of_type, ctx):
            reason = LATE_NEEDS_PROOF_REASON
        return TypeDecision(mtype, DecisionStatus.NO_EVIDENCE, (), None, reason)

    chapters = [c for c in sane if c.source is Source.CHAPTERS]
    others = [c for c in sane if c.source is not Source.CHAPTERS]
    guard_pool = others
    if chapters:
        decision = _decide_from_chapters(mtype, chapters, others, ctx)
        # Another chapter of this type can be one side of a contradicting pair (e.g. a second "Intro"
        # chapter that SkipDB agrees with); only the chosen chapter itself is left out.
        chosen = _chosen_chapter(chapters, ctx.duration_ms)
        guard_pool = [c for c in sane if c is not chosen]
        if decision.reason == LONG_INTRO_CHAPTER_REASON:
            # A chapter the season says is too long blocks nothing that decides without it, as a credits chapter over
            # story doesn't.
            without = _decide_type(mtype, of_type, guard_pool, ctx)
            if without.status is DecisionStatus.DECIDED:
                return without
    elif cliques := _agreeing_cliques(sane, mtype, ctx):
        decision = _decide_from_cliques(mtype, cliques, ctx)
    else:
        decision = _decide_from_single_source(mtype, sane, ctx)
        if decision.status is not DecisionStatus.DECIDED:
            decision = _part_both_have(mtype, sane, ctx) or decision

    return _undone_if_contradicted(decision, sane, guard_pool, ctx)


def _undone_if_contradicted(
    decision: TypeDecision, sane: list[Candidate], pool: list[Candidate], ctx: DecisionContext
) -> TypeDecision:
    """The decision, or none where an agreeing pair of ``pool`` contradicts it and no read of this file backs it."""
    if decision.status is not DecisionStatus.DECIDED or _rests_on_a_file_read(_decided_marker(decision), sane, ctx):
        return decision
    contradicting = _contradicting_groups(_decided_marker(decision), pool, ctx)
    if not contradicting:
        return decision
    reason = f"{_RESULT_CONTRADICTED}: {', '.join(_group_label(g) for g in contradicting)}"
    return _no_evidence(decision.type, _decided_marker(decision), reason)


def _settle_a_contradiction(
    decision: TypeDecision, sane: list[Candidate], sections: Sequence[Candidate], ctx: DecisionContext
) -> TypeDecision | None:
    """A decision for a type the usual rules left undecided because agreeing sources contradict its chapter or each
    other. In order: the chapter, where a read of this file agrees with it; the answers the detector that read this
    file agrees with; another chapter a second source agrees with; else what the sides have in common.

    Args:
        decision: The type's decision by the usual rules.
        sane: The candidates those rules weighed.
        sections: Every credits section credit text read (``sane`` holds one of them).
        ctx: The file's context.

    Returns:
        The decision, or None: nothing contradicted the type, or nothing settles it.
    """
    if decision.status is not DecisionStatus.NO_EVIDENCE:
        return None
    if not decision.reason.startswith((_CHAPTERS_CONTRADICTED, _SOURCES_CONFLICT, _RESULT_CONTRADICTED)):
        return None
    chapters = [c for c in sane if c.source is Source.CHAPTERS]
    chosen = _chosen_chapter(chapters, ctx.duration_ms) if chapters else None
    if chosen is not None and (reads := _reads_that_agree(_own_marker(chosen, ctx), [*sections, *sane], ctx)):
        confirmed = _chapter_a_read_confirms(chosen, reads, ctx)
        return replace(confirmed, reason=f"{confirmed.reason}; {decision.reason}")
    settled = _from_the_files_own_read(decision, sane, ctx)
    if settled is None and chosen is not None:
        settled = _from_another_chapter(chosen, chapters, sane, ctx)
    return settled or _part_the_sides_share(decision.type, sane, chosen, ctx)


def _from_the_files_own_read(
    undecided: TypeDecision, sane: list[Candidate], ctx: DecisionContext
) -> TypeDecision | None:
    """The decision of the agreeing answers that hold the detector that reads this file (season audio for an intro,
    credit text for credits). None without any.

    Online answers that agree only with each other don't outvote them: two databases can hold the same shorter cut of
    the titles (Silo S02: TheIntroDB and SkipDB 15 s before the end IntroDB and season audio have), or start on the
    scene before the roll. Several such groups hold the same reading, so credits start where credit text does.
    """
    mtype = undecided.type
    if mtype not in _DETECTOR_OF:
        return None
    detector = _DETECTOR_OF[mtype]
    others = [c for c in sane if c.source is not Source.CHAPTERS]
    read = {
        id(c): c
        for clique in _agreeing_cliques(others, mtype, ctx)
        if any(c.source is detector for c in clique)
        for c in clique
    }
    if not read:
        return None
    marker, _ = _compose_cluster(list(read.values()), mtype, ctx, text_start=mtype is MarkerType.CREDITS)
    if not _marker_is_sane(marker, ctx):
        return None
    names = ", ".join(marker.decided_by)
    if len(others) < len(sane):
        over = AUDIO_OVER_CHAPTER_REASON if mtype is MarkerType.INTRO else TEXT_OVER_CHAPTER_REASON
        reason = over + names
    else:
        reason = f"sources agree: {names}; {undecided.reason}, the side {_SOURCE_LABELS[detector]} agrees with is used"
    return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, reason)


def _from_another_chapter(
    chosen: Candidate, chapters: list[Candidate], sane: list[Candidate], ctx: DecisionContext
) -> TypeDecision | None:
    """The decision from another chapter of the type that a second source agrees with, where agreeing sources contradict
    the first intro or last credits chapter: a release can label the logo before the titles "Intro" too, or the scene
    after the roll "Credits".

    A release can also cut one opening or roll into chapters that touch. The next one (before an intro, after credits)
    is joined on when a source agreeing with the chapter runs through it too, unless agreeing sources have already
    shortened the chapter on that side.

    Args:
        chosen: The chapter the rules decided from.
        chapters: Every chapter of the type.
        sane: The type's candidates that passed the sanity checks.
        ctx: The file's context.

    Returns:
        The decision, or None when no other chapter has such a source, or agreeing sources contradict it as well.
    """
    mtype, d = chosen.type, ctx.duration_ms
    others = [c for c in sane if c.source is not Source.CHAPTERS]
    confirmed = [c for c in chapters if c is not chosen and any(_agree(c, o, d) for o in others)]
    if not confirmed:
        return None
    chapter = _chosen_chapter(confirmed, d)
    decision = _decide_from_chapters(mtype, [chapter], others, ctx)
    decision = _undone_if_contradicted(decision, sane, [c for c in sane if c is not chapter], ctx)
    if decision.status is not DecisionStatus.DECIDED:
        return None
    marker = _decided_marker(decision)
    agreeing = [o for o in others if _agree(chapter, o, d)]
    # Of several chapters that touch it, the one that adds least.
    for c in sorted(chapters, key=lambda c: -c.start_ms if mtype in _START_SEGMENTS else resolve_end_ms(c, d)):
        joined = marker
        if mtype in _START_SEGMENTS and abs(resolve_end_ms(c, d) - marker.start_ms) <= TOUCHING_CHAPTERS_MS:
            if any(o.start_ms <= c.start_ms + _tolerance_ms(mtype) for o in agreeing):
                joined = replace(marker, start_ms=c.start_ms)
        elif mtype not in _START_SEGMENTS and abs(c.start_ms - marker.end_ms) <= TOUCHING_CHAPTERS_MS:
            if any(resolve_end_ms(o, d) >= resolve_end_ms(c, d) - _tolerance_ms(mtype) for o in agreeing):
                joined = replace(marker, end_ms=resolve_end_ms(c, d))
        if joined != marker and _marker_is_sane(joined, ctx):
            return replace(decision, markers=(joined,))
    return decision


def _part_the_sides_share(
    mtype: MarkerType, sane: list[Candidate], chapter: Candidate | None, ctx: DecisionContext
) -> TypeDecision | None:
    """An intro or credits whose agreeing sources contradict the file's chapter, or each other, with no read of the file
    to settle it: what the chapter and every answer of an agreeing pair have in common.

    An intro is the part they share, at least ``MIN_SHARED_INTRO_MS`` long. Credits start at the latest start:
    an early one is on the last scene, a late one is somewhere in the roll. They end at the earliest end after it.
    A lone answer of the detector that reads this file counts too, while enough is left with it (Dark Matter S02E08: the
    chapter and the online answers run on past the titles, season audio stops with them).
    Nothing is decided where a server has its own marker: with nothing written, that marker stays as it is.

    Args:
        mtype: The marker type.
        sane: Its candidates that passed the sanity checks.
        chapter: The chapter the rules decide from, None without one.
        ctx: The file's context.

    Returns:
        The decision, or None.
    """
    if mtype not in _DETECTOR_OF:
        return None
    if any(c.source is Source.SERVER_MARKERS for c in sane):
        return None
    others = [c for c in sane if c.source is not Source.CHAPTERS]
    sides = {id(c): c for clique in _agreeing_cliques(others, mtype, ctx) for c in clique}
    if not sides:
        return None
    if chapter is not None:
        sides[id(chapter)] = chapter
    with_read = sides | {id(c): c for c in others if c.source is _DETECTOR_OF[mtype]}
    for answers in (list(with_read.values()), list(sides.values())):
        start = max(c.start_ms for c in answers)
        ends = [resolve_end_ms(c, ctx.duration_ms) for c in answers]
        if mtype is MarkerType.CREDITS:
            ends = [end for end in ends if end - start >= MIN_SEGMENT_MS]
        if not ends or (mtype is MarkerType.INTRO and min(ends) - start < MIN_SHARED_INTRO_MS):
            continue
        checked, other = (min(ends), start) if mtype is MarkerType.INTRO else (start, min(ends))
        marker = _composed_marker(mtype, checked, other, {c.source for c in answers}, ctx)
        if _marker_is_sane(marker, ctx):
            reason = SHARED_PART_REASON if mtype is MarkerType.INTRO else LATEST_START_REASON
            return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, f"{reason}: {_names_of(marker)}")
    return None


def _source_names(decided_by: Iterable[str]) -> list[str]:
    """What a reason calls a marker's sources (``Marker.decided_by``), each once."""
    return list(dict.fromkeys(_SOURCE_LABELS.get(Source(s), s) for s in decided_by))


def _names_of(marker: Marker) -> str:
    """The sources a marker was decided by, as a reason names them."""
    return " and ".join(_source_names(marker.decided_by))


def rests_on_a_disagreement(reason: str) -> bool:
    """Whether a decision's reason says its sources disagree and only what they have in common was used
    (:func:`_part_both_have`, :func:`_part_the_sides_share`): one more source can still give the whole of it."""
    return SHARED_PART_REASON in (reason or "") or LATEST_START_REASON in (reason or "")


def _shorten_to_server_markers(decision: TypeDecision, sane: list[Candidate], ctx: DecisionContext) -> TypeDecision:
    """Move a decided credits/preview start later to the servers' own detection when it gives a shorter skip (rule 7).

    Intros and recaps are never moved: on a scale run every checked intro end was already right, and Plex's own intro
    ended partway through the opening. Only ``server_markers`` count: an importer plugin's copy isn't checked against
    this file's cut. When any server's own marker covers the decided start or starts within the tolerance of it, that
    server says the credits are already running there, so nothing moves. Otherwise each server offers its first start
    more than the tolerance after the decided start and more than the tolerance before the decided end -- so a server
    that splits its credits into pieces can't pull the start to its last piece -- and the latest offer wins. An
    episode's credits only online databases timed move from ``TEXT_OVER_ONLINE_MS`` on: their users' release often runs
    a few seconds off this file, where the server read this one (of 28 shows 5 to 10 s apart, the online start cut into
    the last scene in 15 and the server's in 1; of 9 movies, in 1). Our own markers and another cut's never reach here:
    the pipeline doesn't store them as evidence. Runs after the contradiction guard and the overlap checks have
    judged the unshortened markers, so it can only shorten a decided marker and never decide an undecided type.

    Args:
        decision: A decided, unlocked type.
        sane: The type's candidates as the rules read them (:func:`_on_file_clock`).
        ctx: The file's context.

    Returns:
        The decision unchanged (also when the shortened marker would fail sanity), or the shortened marker with
        ``server_markers`` added to decided_by.
    """
    marker = _decided_marker(decision)
    mtype = decision.type
    if mtype in _START_SEGMENTS:
        return decision
    tol = _tolerance_ms(mtype)
    read_here = {source.value for source in _READS_THE_FILE}.intersection(marker.decided_by)
    if mtype is MarkerType.CREDITS and not ctx.is_movie and not read_here:
        tol = TEXT_OVER_ONLINE_MS
    own = [c for c in sane if c.source is Source.SERVER_MARKERS]
    if any(
        c.start_ms <= marker.start_ms <= resolve_end_ms(c, ctx.duration_ms) or abs(c.start_ms - marker.start_ms) <= tol
        for c in own
    ):
        return decision
    # A start never moves past one the reader proved with words: that would skip a credits section's first card.
    text_starts = [c.start_ms for c in _credit_text_sections(sane, ctx) if c.start_ms > marker.start_ms]
    # A server within the usual tolerance still says where the credits are: another one's far later start can't outrank
    # it.
    agreeing = [c for c in own if abs(c.start_ms - marker.start_ms) <= _tolerance_ms(mtype)]
    first_start: dict[str, int] = {}
    for c in agreeing or own:
        if marker.start_ms + tol < c.start_ms < marker.end_ms - tol and not any(t < c.start_ms for t in text_starts):
            first_start[c.origin] = min(c.start_ms, first_start.get(c.origin, c.start_ms))
    if not first_start:
        return decision
    start = max(first_start.values())
    sources = {Source(s) for s in marker.decided_by} | {Source.SERVER_MARKERS}
    shortened = _composed_marker(mtype, start, marker.end_ms, sources, ctx)
    servers = sorted(origin for origin, value in first_start.items() if value == start and origin)
    note = f"start {SHORTENED_NOTE}" + (f" ({', '.join(servers)})" if servers else "")
    if not _marker_is_sane(shortened, ctx):
        return decision
    return replace(decision, markers=(shortened,), reason=f"{decision.reason}; {note}")


def _words_of(candidate: Candidate) -> list[str]:
    """The credit words a reader's candidate carries as its origin; none for an answer without words (a chapter hint,
    or one that names nothing)."""
    if read_chapter_hint(candidate.origin) is not None:
        return []
    return [w for w in candidate.origin.split(", ") if w]


def _credit_text_sections(sane: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """The reader's credits sections in time order, each with a real span.

    When the reader flagged a roll among several candidates, every one is a section (a roll that names no words, or
    carries the chapter label, is still one). Without the flag (a lone candidate, or an answer stored before it) only
    candidates credit words proved are sections; the rest are starts like any other. Answers that overlap one another
    are not a reading to trust, so none is a section.
    """
    found = [c for c in sane if c.type is MarkerType.CREDITS and c.source is Source.CREDITS_TEXT]
    if not (len(found) > 1 and any(c.credit_roll for c in found)):
        found = [c for c in found if _words_of(c)]
    sections = sorted((c for c in found if resolve_end_ms(c, ctx.duration_ms) > c.start_ms), key=lambda c: c.start_ms)
    if any(nxt.start_ms < resolve_end_ms(c, ctx.duration_ms) for c, nxt in zip(sections, sections[1:], strict=False)):
        return []
    return sections


def _roll_of(sections: list[Candidate]) -> Candidate:
    """The section holding the credit roll: the flagged one, or the last when a stored answer carries no flag."""
    return next((c for c in sections if c.credit_roll), sections[-1])


def _for_the_start_rules(sane: list[Candidate], ctx: DecisionContext) -> list[Candidate]:
    """The credits candidates the start rules weigh, once the reader has read the file.

    The start rules look for one start, so each source supplies one: the reader its roll (the section it flags; the
    earlier sections only matter to :func:`_credit_sections` and :func:`_settle_a_contradiction`) and each server its
    first credits marker (a server's last section agreeing with an online start is no evidence of where the credits
    begin when the server has earlier sections). A server's later section that agrees with the reader's roll stays: the
    reader read credit words there, so the two agree on the roll. Without a reader answer nothing is dropped.
    """
    sections = _credit_text_sections(sane, ctx)
    if not sections:
        return sane
    roll = _roll_of(sections)
    section_ids = {id(c) for c in sections}
    first_of_server: dict[tuple[Source, str], int] = {}
    for c in sane:
        if c.source in SERVER_SOURCES:
            key = (c.source, c.origin)
            first_of_server[key] = min(c.start_ms, first_of_server.get(key, c.start_ms))
    return [
        c
        for c in sane
        if (id(c) not in section_ids or c is roll)
        and (
            c.source not in SERVER_SOURCES
            or c.start_ms == first_of_server[(c.source, c.origin)]
            or _agree(c, roll, ctx.duration_ms)
        )
    ]


def _section_words(sections: list[Candidate]) -> list[str]:
    """The words that proved the sections, for the reason."""
    words: list[str] = []
    for c in sections:
        words.extend(w for w in _words_of(c) if w not in words)
    return words[:SECTIONS_WORDS_SHOWN]


def _credit_sections(decision: TypeDecision, sane: list[Candidate], ctx: DecisionContext) -> TypeDecision:
    """The credits answer from the reader's sections and the start the other rules decided.

    Each section the reader found is a span. The decided span (one span from the start rules) joins the section it
    starts in, or the first section when it starts before it and runs into it:

    - it keeps its start, unless the reader's section starts more than the credits tolerance earlier: the reader is
      the only source that read this file's words, so it moves the start earlier within that one section;
    - it ends where the reader's section ends, or at its own end if that is sooner (rule 7, composed ends);
    - a decided start in the lit frames between two sections (a scene the reader saw) is dropped, the sections stand;
    - a decided span after the last section, or ending before the first, the reader can't place: it stays as its own.

    One section changes nothing: a single reader answer is a start like any other, and the rules for chapters and
    agreeing sources already weigh it (``TEXT_OVER_CHAPTER_REASON``, rule 4). So the decision is returned as it is for
    fewer than two sections, a type that isn't decided, a locked answer, an answer whose spans fail
    :func:`spans_problem`, and credits at the latest start of sources that disagree (:func:`_part_the_sides_share`):
    what lies before it may be a scene with credits over it.

    Args:
        decision: A type's decision after the start rules and rule 7.
        sane: The type's candidates as the rules read them (:func:`_on_file_clock`), the reader's sections among them.
        ctx: The file's context.

    Returns:
        The decision with every span, or the decision unchanged.
    """
    if decision.type is not MarkerType.CREDITS or decision.status is not DecisionStatus.DECIDED:
        return decision
    if decision.is_locked or decision.reason.startswith(LATEST_START_REASON):
        return decision
    sections = _credit_text_sections(sane, ctx)
    if len(sections) < 2:
        return decision
    ends = [resolve_end_ms(c, ctx.duration_ms) for c in sections]

    decided = _decided_marker(decision)
    spans = _sections_with_decided(decided, sections, ends)
    if len(spans) == 1 and (spans[0].start_ms, spans[0].end_ms) == (decided.start_ms, decided.end_ms):
        return decision
    sane_spans = tuple(m for m in spans if _marker_is_sane(m, ctx))
    if not sane_spans or spans_problem(MarkerType.CREDITS, sane_spans) is not None:
        return decision
    reason = SECTIONS_REASON.format(n=len(sections))
    if words := _section_words(sections):
        reason += f" ({', '.join(words)})"
    return replace(decision, markers=sane_spans, reason=reason)


def _server_sections_after(decision: TypeDecision, sane: list[Candidate], ctx: DecisionContext) -> TypeDecision:
    """The credits answer with the best-ranked server's credits sections that start after its last span.

    A server that splits the credits (Plex, Jellyfin) marks the credits that come back after a scene: the end cards
    after a post-credits scene, the rest of a roll a scene cut in two. An importer plugin's copy adds none, as it
    shortens none (:func:`_shorten_to_server_markers`): it is a database's row nothing checked against this file, and
    credit text reads the words inside every server section anyway. Measured on the sections truth set, 8 of 9 such
    sections after the app's last span were credits. They are added as spans, each credited to that server; any that
    would break :func:`spans_problem` (more than the type's ``max_spans``) is left out.

    Args:
        decision: A type's decision after the sections stage.
        sane: The type's candidates as the rules read them.
        ctx: The file's context.

    Returns:
        The decision with the later spans, or unchanged (not decided credits, locked, or no later section).
    """
    if decision.type is not MarkerType.CREDITS or decision.status is not DecisionStatus.DECIDED:
        return decision
    if decision.is_locked:
        return decision
    servers = [c for c in sane if c.type is MarkerType.CREDITS and c.source is Source.SERVER_MARKERS]
    if not servers:
        return decision
    best = min(servers, key=_sort_key(ctx))
    last_end = max(m.end_ms for m in decision.markers)
    later = sorted(
        (c for c in servers if (c.source, c.origin) == (best.source, best.origin)
         and c.start_ms > last_end + _tolerance_ms(MarkerType.CREDITS)),
        key=lambda c: c.start_ms,
    )  # fmt: skip
    spans = list(decision.markers)
    for c in later:
        span = Marker(MarkerType.CREDITS, c.start_ms, resolve_end_ms(c, ctx.duration_ms), decided_by=(c.source.value,))
        if _marker_is_sane(span, ctx) and spans_problem(MarkerType.CREDITS, (*spans, span)) is None:
            spans.append(span)
    added = len(spans) - len(decision.markers)
    if not added:
        return decision
    reason = LATER_SECTIONS_REASON.format(n=added, sections="section" if added == 1 else "sections")
    return replace(decision, markers=tuple(spans), reason=f"{decision.reason}; {reason}")


def _sections_with_decided(decided: Marker, sections: list[Candidate], ends: list[int]) -> list[Marker]:
    """Every section as a span, the decided span joined to the section it belongs to, in time order."""
    tol = _tolerance_ms(MarkerType.CREDITS)
    text_source = Source.CREDITS_TEXT.value
    next_section = next((i for i, end in enumerate(ends) if decided.start_ms < end), None)
    joined: int | None = None  # the section the decided span joins; None: it stays as its own span
    in_a_scene = False
    if next_section is not None:
        if decided.start_ms >= sections[next_section].start_ms:
            joined = next_section
        elif next_section > 0:
            in_a_scene = True
        elif decided.end_ms > sections[0].start_ms:
            joined = 0
    spans = []
    for i, section in enumerate(sections):
        if i != joined:
            spans.append(Marker(MarkerType.CREDITS, section.start_ms, ends[i], (text_source,)))
            continue
        earlier = section.start_ms < decided.start_ms - tol
        start = section.start_ms if earlier else decided.start_ms
        by = tuple(dict.fromkeys((*decided.decided_by, text_source))) if earlier else decided.decided_by
        spans.append(Marker(MarkerType.CREDITS, start, min(decided.end_ms, ends[i]), by))
    if joined is None and not in_a_scene:
        spans.append(decided)
    return sorted(spans, key=lambda m: m.start_ms)


def shortened_by(reason: str) -> tuple[str, ...] | None:
    """Read back which servers' own markers shortened a decided credits/preview start (rule 7).

    Args:
        reason: A decision's reason.

    Returns:
        The server ids (empty when the reason names none), or None when the marker wasn't shortened.
    """
    found = _SHORTENED_RE.search(reason or "")
    if found is None:
        return None
    return tuple(found.group(1).split(", ")) if found.group(1) else ()


def kept_before_rule_change(reason: str) -> bool:
    """Whether a decision's reason says its marker was kept through a rule change (:func:`keep_published`)."""
    return (reason or "").startswith(KEPT_BEFORE_RULE_CHANGE)


def keep_published(
    decision: TypeDecision,
    published: Marker,
    *,
    candidates: Iterable[Candidate],
    changed: Iterable[Candidate],
    duration_ms: int,
    read_by: Iterable[Source] = (),
    told_by_others: bool = False,
) -> TypeDecision:
    """Today's decision for a type, or the marker published before the rules changed, kept in its place.

    A re-decide that only a rule change causes never takes a published marker off the servers: where today's rules leave
    the type without a marker, the marker stays while a source it was decided by still gives an answer that agrees with
    it, and no new or changed answer disagrees with it. An answer that disagreed before and is only stored again (a
    forced run, a parser's new version reading the same answer) is no news. An answer agrees as two sources do (rule 4):
    its end within 5 s for an intro or recap, its start within 10 s for credits or a preview. Today's rules deciding the
    type, whatever the answer, replace it; a marker carried over from a replaced file rests on no source and isn't kept.

    A marker resting only on sources that never decide alone (an online answer, rule 6) was kept for installs with
    nothing that reads the file to check it. Where something did read the file, the check has been made: it isn't kept
    when a source that reads the file answers the type and disagrees, or when a detector that reads the file for the
    type (``read_by``) read it at its version now and gave no agreeing answer (a lone SkipDB intro that season audio
    found nothing to match, 9 s into the story).

    Args:
        decision: Today's decision for the type.
        published: The marker decided and published before.
        candidates: The type's answers now, from the sources turned on (a server's marker made for an earlier file
            left out).
        changed: Those of them that are new or changed since the file's run began.
        duration_ms: The file's length.
        read_by: The local detectors that read this file for the type at their version now, found anything or not.
        told_by_others: Whether the published marker came from other episodes (``TypeDecision.told_by_others``).

    Returns:
        ``decision``, or the kept marker decided with the reason :data:`KEPT_BEFORE_RULE_CHANGE` and today's.
    """
    if decision.status is not DecisionStatus.NO_EVIDENCE:
        return decision
    checked = _checked_value(published.type, published)
    candidates = list(candidates)

    def agrees(candidate: Candidate) -> bool:
        return abs(_agree_value(candidate, duration_ms) - checked) <= _tolerance_ms(published.type)

    supported = any(c.source.value in published.decided_by and agrees(c) for c in candidates)
    if not supported or not all(agrees(c) for c in changed):
        return decision
    if _rests_on_answers_that_never_decide_alone(published) and not _unchecked_by_the_file(candidates, read_by, agrees):
        return decision
    return TypeDecision(
        published.type,
        DecisionStatus.DECIDED,
        (published,),
        None,
        f"{KEPT_BEFORE_RULE_CHANGE}; today's rules: {decision.reason}",
        told_by_others,
    )


def _rests_on_answers_that_never_decide_alone(marker: Marker) -> bool:
    """Whether every source a marker was decided by is one that never decides alone (rule 6: online answers, a server's
    markers, the previous season's hint); a user's or a carried-over marker names no such source."""
    agreement_only = {source.value for source in _AGREEMENT_ONLY}
    return bool(marker.decided_by) and set(marker.decided_by) <= agreement_only


def _unchecked_by_the_file(
    candidates: list[Candidate], read_by: Iterable[Source], agrees: Callable[[Candidate], bool]
) -> bool:
    """Whether nothing that reads the file speaks against a kept marker: no answer of a source that reads the file
    disagrees with it, and every detector that read the file for its type (``read_by``) gave an agreeing answer (its
    own source's or, for season audio, its previous-season hint's: one group, rule 8)."""
    if any(c.source in _READS_THE_FILE and not agrees(c) for c in candidates):
        return False
    return all(
        any(_group(c) == _INDEPENDENCE_GROUP.get(source, source.value) and agrees(c) for c in candidates)
        for source in read_by
    )


def _overlap_ms(a: TypeDecision, b: TypeDecision) -> int:
    """The most any span of ``a`` overlaps any span of ``b``."""
    return max(
        (max(0, min(x.end_ms, y.end_ms) - max(x.start_ms, y.start_ms)) for x in a.markers for y in b.markers),
        default=0,
    )


def _demote(decision: TypeDecision, reason: str) -> TypeDecision:
    return _no_evidence(decision.type, decision.markers[0] if decision.markers else None, reason)


def _recap_gives_way(intro: TypeDecision, recap: TypeDecision) -> bool:
    """Whether a recap that overlaps an intro is the one to drop, not both (rule 9): the recap is labelled by a chapter,
    and the intro is one season audio heard in this file with a second independent source agreeing. A release's chapter
    labels can name the title sequence "Recap" (Smoke S01, Severance S02E10)."""
    marker = _decided_marker(recap)
    if recap.is_locked or Source.CHAPTERS.value not in marker.decided_by:
        return False
    backing = {
        Source(source) for source in (*_decided_marker(intro).decided_by, *intro.confirmed_by) if source != "user"
    }
    groups = {_INDEPENDENCE_GROUP.get(source, source.value) for source in backing - SERVER_SOURCES}
    return Source.SEASON_AUDIO in backing and len(groups) >= 2


def _demote_overlapping_intro_and_recap(out: dict[MarkerType, TypeDecision]) -> None:
    """The cross-type overlap check (rule 9), run once every per-type decision is already made.

    Both markers are read before either is possibly rewritten.
    """
    intro_d, recap_d = out[MarkerType.INTRO], out[MarkerType.RECAP]
    if (
        intro_d.status is DecisionStatus.DECIDED
        and recap_d.status is DecisionStatus.DECIDED
        and _overlap_ms(intro_d, recap_d) > INTRO_RECAP_MAX_OVERLAP_MS
    ):
        if not intro_d.is_locked and not _recap_gives_way(intro_d, recap_d):
            out[MarkerType.INTRO] = _demote(intro_d, INTRO_RECAP_OVERLAP_REASON)
        if not recap_d.is_locked:
            out[MarkerType.RECAP] = _demote(recap_d, INTRO_RECAP_OVERLAP_REASON)


def _usable_lock(mtype: MarkerType, lock: object) -> bool:
    """Whether a lock is a non-empty tuple of markers that passes :func:`spans_problem` for ``mtype``."""
    return (
        isinstance(lock, tuple)
        and bool(lock)
        and all(isinstance(span, Marker) for span in lock)
        and spans_problem(mtype, lock) is None
    )


def _length_ms(candidate: Candidate, duration_ms: int) -> int:
    return resolve_end_ms(candidate, duration_ms) - candidate.start_ms


def _same_titles(a: Candidate, b: Candidate, duration_ms: int, *, within_ms: int) -> bool:
    """Whether two answers, wherever they lie, can be the same titles: their lengths are within ``within_ms``."""
    return abs(_length_ms(a, duration_ms) - _length_ms(b, duration_ms)) <= within_ms


def listing_shift_ms(listed: Candidate, audio: Candidate, duration_ms: int) -> int | None:
    """How much later season audio hears the titles than an online listing of the same length has them (negative:
    earlier). None when the two aren't the same length: then they don't have the same titles."""
    start = audio.start_ms - listed.start_ms
    end = resolve_end_ms(audio, duration_ms) - resolve_end_ms(listed, duration_ms)
    same = _same_titles(listed, audio, duration_ms, within_ms=SAME_TITLES_LENGTH_MS)
    return round((start + end) / 2) if same else None


def _decided_unlocked(decision: TypeDecision) -> bool:
    """Whether the rules, not the user's lock, decided the type."""
    return decision.status is DecisionStatus.DECIDED and not decision.is_locked


def _moved_listings(candidates: list[Candidate], ctx: DecisionContext) -> list[Candidate] | None:
    """The candidates with IntroDB's and TheIntroDB's intro moved to where this file plays it, or None when neither is.

    People time them on their own copy, and another release can open with a channel's logo or leave the recap out: Below
    Deck's titles play 10 s after where TheIntroDB lists them all season. One is moved only by what other episodes of
    the season are off by (``DecisionContext.listing_shifts_ms``), only onto what season audio hears here, and only when
    no other source has the listed time. With an intro chapter none is: moved, it only repeats season audio, which
    mustn't outvote the file's own chapters by itself."""
    d = ctx.duration_ms
    intros = [c for c in candidates if c.type is MarkerType.INTRO and sanity_problem(c, ctx) is None]
    if any(c.source is Source.CHAPTERS for c in intros):
        return None
    audio = [c for c in intros if c.source is Source.SEASON_AUDIO]
    others = [c for c in intros if c.source not in SEASON_AUDIO_SOURCES]

    def moved(c: Candidate) -> Candidate:
        if c.type is not MarkerType.INTRO or any(_agree(c, o, d) for o in others if _group(o) != _group(c)):
            return c
        shift = ctx.listing_shifts_ms.get(c.source, 0)
        shifted = replace(c, start_ms=c.start_ms + shift, end_ms=resolve_end_ms(c, d) + shift)
        heard = any(
            abs(a.start_ms - shifted.start_ms) <= MOVED_LISTING_HEARD_WITHIN_MS
            and abs(resolve_end_ms(a, d) - resolve_end_ms(shifted, d)) <= MOVED_LISTING_HEARD_WITHIN_MS
            for a in audio
        )
        return shifted if shift and heard else c

    out = [moved(c) for c in candidates]
    return None if out == candidates else out


def decide(
    candidates: list[Candidate],
    ctx: DecisionContext,
    locked: Mapping[MarkerType, tuple[Marker, ...]],
    *,
    settle_intro: bool = True,
) -> dict[MarkerType, TypeDecision]:
    """Decide every marker type for one file.

    Args:
        candidates: All evidence gathered so far (any types, any sources, any order).
        ctx: File duration, movie flag, enabled types and the user's source order.
        locked: User-locked spans by type. A lock is the user's whole answer for the type: it always wins,
            including over a disabled type, and every span is returned with `locked=True` so the cross-type
            overlap checks never demote it, whatever the passed flags say. A value that isn't a tuple of
            :class:`Marker`, or fails :func:`spans_problem` for its key, is ignored. The flag carries on to the
            publishers, which read it to override "Keep Plex's" / "Keep Emby's" for that type — so nothing here may drop
            it from a decided marker.
        settle_intro: Whether an intro agreeing sources leave contradicted is settled (:func:`_settle_a_contradiction`).

    Returns:
        A decision for every :class:`MarkerType`.
    """
    # A server's own marker made for an earlier file at this path (``Candidate.stale``: Plex keeps an item's markers
    # when its file is replaced) counts for nothing, as an unusable server answer: it confirms, decides and shortens
    # nothing. Every rule below reads ``candidates``, so dropping it here covers them all; :func:`late_intro` takes its
    # own list from the caller and drops them there.
    candidates = [c for c in candidates if not c.stale]
    if ctx.listing_shifts_ms:
        as_listed = replace(ctx, listing_shifts_ms={})
        moved = _moved_listings(candidates, ctx)
        if moved is None:
            return decide(candidates, as_listed, locked, settle_intro=settle_intro)
        # An intro the usual rules decide from the times as listed comes before a contradiction settled from the moved
        # ones.
        out = decide(moved, as_listed, locked, settle_intro=False)
        if not _decided_unlocked(out[MarkerType.INTRO]):
            listed = decide(candidates, as_listed, locked, settle_intro=False)
            if listed[MarkerType.INTRO].status is not DecisionStatus.NO_EVIDENCE or not settle_intro:
                return listed
            out = decide(moved, as_listed, locked)
        intro = out[MarkerType.INTRO]
        if not _decided_unlocked(intro):
            return decide(candidates, as_listed, locked)
        out[MarkerType.INTRO] = replace(intro, reason=f"{LISTING_MOVED_REASON}; {intro.reason}")
        return out
    if ctx.heard_opening is not None:
        with_heard = [*candidates, ctx.heard_opening]
        out = decide(with_heard, replace(ctx, heard_opening=None), locked, settle_intro=settle_intro)
        intro = out[MarkerType.INTRO]
        if intro.status is DecisionStatus.DECIDED:
            out[MarkerType.INTRO] = replace(intro, reason=f"{HEARD_OPENING_REASON}; {intro.reason}")
        return out
    usual = without_audio_openings(candidates, ctx.duration_ms)
    usual_ctx = _with_audio_answered(ctx) if len(usual) < len(candidates) else ctx
    out = _decide_types(usual, usual_ctx, locked)
    if out[MarkerType.INTRO].status is not DecisionStatus.NO_EVIDENCE:
        return out
    opening = _decide_short_opening([c for c in candidates if c.type is MarkerType.INTRO], ctx)
    if opening is not None:
        with_opening = _decide_types(candidates, ctx, locked, opening)
        # A short opening takes no recap's place: the logos it can be lie in front of a recap.
        takes_none = with_opening[MarkerType.RECAP].status is out[MarkerType.RECAP].status
        if with_opening[MarkerType.INTRO].status is DecisionStatus.DECIDED and takes_none:
            return with_opening
    if ctx.copied_opening_unheard:
        out[MarkerType.INTRO] = replace(out[MarkerType.INTRO], reason=COPIED_OPENING_REASON)
        return out
    if settle_intro:
        out = _decide_types(usual, usual_ctx, locked, settle_intro=True)
    heard = any(c.source in SEASON_AUDIO_SOURCES for c in openings(candidates, ctx.duration_ms))
    if heard and out[MarkerType.INTRO].reason == NO_EVIDENCE_REASON:
        out[MarkerType.INTRO] = replace(out[MarkerType.INTRO], reason=UNCONFIRMED_OPENING_REASON)
    return out


def _with_audio_answered(ctx: DecisionContext) -> DecisionContext:
    """The context once season audio read the file and found nothing: no rule waits for its answer."""
    return replace(ctx, answered_sources=ctx.answered_sources | {Source.SEASON_AUDIO})


def _decide_types(
    candidates: list[Candidate],
    ctx: DecisionContext,
    locked: Mapping[MarkerType, tuple[Marker, ...]],
    intro: TypeDecision | None = None,
    *,
    settle_intro: bool = False,
) -> dict[MarkerType, TypeDecision]:
    """Every type's decision (:func:`decide`), with the intro's when it is already made (``intro``).

    Contradictions are settled (:func:`_settle_a_contradiction`) once every type has its usual decision, an intro's only
    with ``settle_intro``, and only where the answer takes no other type's marker away
    (:func:`_demote_overlapping_intro_and_recap`).
    """
    out: dict[MarkerType, TypeDecision] = {}
    settled: dict[MarkerType, TypeDecision] = {}
    on_clock: dict[MarkerType, list[Candidate]] = {}
    type_contexts: dict[MarkerType, DecisionContext] = {}
    for mtype in MarkerType:
        lock = locked.get(mtype)
        if _usable_lock(mtype, lock):
            held = tuple(replace(span, locked=True) for span in ordered_spans(cast(tuple[Marker, ...], lock)))
            out[mtype] = TypeDecision(mtype, DecisionStatus.DECIDED, held, None, "locked by user")
        elif mtype not in ctx.enabled_types:
            out[mtype] = TypeDecision(mtype, DecisionStatus.DISABLED, (), None, "detection off")
        else:
            of_type = [c for c in candidates if c.type is mtype]
            type_ctx = ctx
            on_clock[mtype] = _without_another_releases_intro(_on_file_clock(of_type, ctx), ctx)
            if mtype is MarkerType.CREDITS and (early := _confirmed_early_credits(of_type, ctx)):
                # Everything else was read on the file's clock under the usual position rule above.
                type_ctx = replace(ctx, credits_window_ms=ctx.credits_scan_window_ms)
                on_clock[mtype] = [*on_clock[mtype], *early]
            type_contexts[mtype] = type_ctx
            for_start_rules = on_clock[mtype]
            sections: list[Candidate] = []
            if mtype is MarkerType.CREDITS:
                sections = _credit_text_sections(for_start_rules, type_ctx)
                for_start_rules = _for_the_start_rules(for_start_rules, type_ctx)
            made = intro if mtype is MarkerType.INTRO else None
            out[mtype] = made or _decide_type(mtype, of_type, for_start_rules, type_ctx)
            if settle_intro or mtype is not MarkerType.INTRO:
                weighed = _without_story_chapters(of_type, for_start_rules)
                if answer := _settle_a_contradiction(out[mtype], weighed, sections, type_ctx):
                    settled[mtype] = answer

    _demote_overlapping_intro_and_recap(out)
    for mtype, decision in settled.items():
        with_answer = {**out, mtype: decision}
        _demote_overlapping_intro_and_recap(with_answer)
        if with_answer == {**out, mtype: decision}:
            out = with_answer
    for mtype, decision in out.items():
        if decision.status is DecisionStatus.DECIDED and not decision.is_locked:
            shortened = _shorten_to_server_markers(decision, on_clock[mtype], type_contexts[mtype])
            with_sections = _credit_sections(shortened, on_clock[mtype], type_contexts[mtype])
            out[mtype] = _server_sections_after(with_sections, on_clock[mtype], type_contexts[mtype])
    return out


def late_intro(
    candidates: list[Candidate],
    ctx: DecisionContext,
    decisions: Mapping[MarkerType, TypeDecision],
    heard: Candidate | None,
    named: Candidate | None = None,
) -> TypeDecision | None:
    """The intro that starts after 35% of the file, on two separate proofs, for a file whose usual decision it may
    replace (:func:`_gives_way_to_a_late_intro`).

    A proof is an independence group's answer, the sound: other episodes of the show play what is listed there
    (``heard``), or the picture: a card with the show's name (``named``). One listing alone, and databases that copied
    each other, are one proof. It is refused when it runs into the credits or overlaps the recap, each by more than 5 s.
    Credits nobody could decide don't refuse the sound: a series can play its opening song over the end of an episode
    (Demon Slayer S05E01), where the names on screen look like credits.
    A card told by its name alone must also end ``END_TITLE_BEFORE_CREDITS_MS`` before the credits.

    Args:
        candidates: The file's stored answers of the enabled sources.
        ctx: The file's context.
        decisions: The decisions the usual rules made.
        heard: Season audio's answer for a listing after 35% of the file (``audio.season.listed_titles``); None when
            the other episodes don't play it.
        named: Season audio's stored answer when the show's name is on screen at such a listing
            (``audio.season.late_titles_named``).

    Returns:
        The intro's decision, or None to keep the usual one.
    """
    if not _gives_way_to_a_late_intro(decisions[MarkerType.INTRO], ctx):
        return None
    anywhere = replace(ctx, intro_anywhere=True)
    candidates = [c for c in candidates if not c.stale]
    credits_answers = [c for c in candidates if c.type is MarkerType.CREDITS]
    credits_answers = _without_story_chapters(credits_answers, credits_answers)
    of_type = [c for c in candidates if c.type is MarkerType.INTRO and c.source not in SEASON_AUDIO_SOURCES]
    pool = _on_file_clock(of_type, anywhere)
    late = [c for c in pool if starts_late(c.start_ms, ctx.duration_ms)]
    by_sound = _heard_late_intro(late, heard, ctx)
    found = by_sound or _paired_late_intro(pool, late, anywhere)
    past_credits_ms = LATE_INTRO_PAST_CREDITS_MS
    if found is None:
        found, past_credits_ms = _heard_late_intro(late, named, ctx, LATE_NAME_REASON), -END_TITLE_BEFORE_CREDITS_MS
    if found is None:
        return None
    marker = _decided_marker(found)
    credits_at = _credits_start_ms(credits_answers if by_sound is None else [], ctx, decisions, marker.start_ms)
    if credits_at is not None and marker.end_ms - credits_at > past_credits_ms:
        return None
    recap = decisions[MarkerType.RECAP]
    if (
        recap.status is DecisionStatus.DECIDED
        and _overlap_ms(found, recap) > INTRO_RECAP_MAX_OVERLAP_MS
        and not _recap_gives_way(found, recap)
    ):
        return None
    return found


def with_late_intro(decisions: Mapping[MarkerType, TypeDecision], late: TypeDecision) -> dict[MarkerType, TypeDecision]:
    """``decisions`` with the intro replaced by ``late`` (:func:`late_intro`). A recap dropped for overlapping the intro
    that gave way comes back where it lies clear of the late one; a decided one the late intro outweighs
    (:func:`_recap_gives_way`) is dropped."""
    out = {**decisions, MarkerType.INTRO: late}
    recap = decisions[MarkerType.RECAP]
    if recap.status is DecisionStatus.DECIDED and _overlap_ms(late, recap) > INTRO_RECAP_MAX_OVERLAP_MS:
        out[MarkerType.RECAP] = _demote(recap, INTRO_RECAP_OVERLAP_REASON)
    if recap.reason != INTRO_RECAP_OVERLAP_REASON or recap.proposed is None:
        return out
    back = TypeDecision(MarkerType.RECAP, DecisionStatus.DECIDED, (recap.proposed,), None, RECAP_BACK_REASON)
    if _overlap_ms(late, back) <= INTRO_RECAP_MAX_OVERLAP_MS:
        out[MarkerType.RECAP] = back
    return out


def rests_on_an_intro_chapter(decision: TypeDecision) -> bool:
    """Whether an intro was decided by the file's intro chapter alone: it can be the opening scene, so it gives way to a
    late intro (:func:`late_intro`). Not the user's lock, nor one another source agrees with (``confirmed_by``; a
    server's marker confirms nothing here)."""
    return (
        decision.type is MarkerType.INTRO
        and decision.status is DecisionStatus.DECIDED
        and not decision.is_locked
        and set(_decided_marker(decision).decided_by) == {Source.CHAPTERS.value}
        and not decision.confirmed_by
    )


def _gives_way_to_a_late_intro(decision: TypeDecision, ctx: DecisionContext) -> bool:
    """Whether an intro decision may be replaced by one later in the file: none was made, or it rests on an intro
    chapter alone (it can be the opening scene: Alice in Borderland S03E01) or on a short opening season audio alone
    found (a logo: American Horror Story S13E01). A lock and a disabled type stay."""
    if decision.status is DecisionStatus.NO_EVIDENCE:
        return True
    if decision.status is not DecisionStatus.DECIDED or decision.is_locked:
        return False
    marker = _decided_marker(decision)
    as_answer = Candidate(MarkerType.INTRO, marker.start_ms, marker.end_ms, Source.SEASON_AUDIO)
    return rests_on_an_intro_chapter(decision) or (
        set(marker.decided_by) == {Source.SEASON_AUDIO.value} and is_short_opening(as_answer, ctx.duration_ms)
    )


def _heard_late_intro(
    late: list[Candidate], heard: Candidate | None, ctx: DecisionContext, told_by: str | None = None
) -> TypeDecision | None:
    """The intro where the other episodes' sound has it (or the show's name on screen, with ``told_by`` as the reason):
    that and the listing it overlaps are two proofs. It starts no earlier than a listing that ends where the sound does:
    the music can start under the scene before the titles."""
    if heard is None or not fits_anywhere(heard, ctx.duration_ms):
        return None
    end_ms = resolve_end_ms(heard, ctx.duration_ms)
    listed = [c for c in late if c.start_ms < end_ms and resolve_end_ms(c, ctx.duration_ms) > heard.start_ms]
    if not listed:
        return None
    sources = {Source.SEASON_AUDIO, *(c.source for c in listed)}
    # It can start before 35% of the file, when the listing starts after it (The Good Fight S04E02).
    start_ms = max([heard.start_ms, *(c.start_ms for c in listed if _agree(c, heard, ctx.duration_ms))])
    marker = _composed_marker(MarkerType.INTRO, end_ms, start_ms, sources, ctx)
    only_the_chapter = all(c.source is Source.CHAPTERS for c in listed)
    reason = told_by or (LISTED_CHAPTER_REASON if only_the_chapter else LISTED_TITLES_REASON)
    reason += f"; {LATE_INTRO_NOTE}: {', '.join(marker.decided_by)}"
    return TypeDecision(MarkerType.INTRO, DecisionStatus.DECIDED, (marker,), None, reason)


def _paired_late_intro(pool: list[Candidate], late: list[Candidate], ctx: DecisionContext) -> TypeDecision | None:
    """The intro two separate sources agree on, one of them after 35% of the file. Nothing when two such groups of
    agreeing answers conflict."""
    cliques = [
        clique
        for clique in _agreeing_cliques(pool, MarkerType.INTRO, ctx)
        if any(any(c is other for other in late) for c in clique)
        and any(_group(a) != _group(b) and not _copied_times(a, b, ctx.duration_ms) for a, b in combinations(clique, 2))
    ]
    if not cliques:
        return None
    decision = _decide_from_cliques(MarkerType.INTRO, cliques, ctx)
    if decision.status is not DecisionStatus.DECIDED:
        return None
    return replace(decision, reason=LATE_SOURCES_REASON + ", ".join(_decided_marker(decision).decided_by))


def _credits_start_ms(
    candidates: list[Candidate],
    ctx: DecisionContext,
    decisions: Mapping[MarkerType, TypeDecision],
    intro_start_ms: int,
) -> int | None:
    """Where the credits start: the decided ones', or, undecided, the earliest sane credits answer after the intro
    starts. None when nothing says."""
    decided = decisions[MarkerType.CREDITS]
    if decided.status is DecisionStatus.DECIDED:
        return decided.markers[0].start_ms
    return min(
        (
            c.start_ms
            for c in candidates
            if c.type is MarkerType.CREDITS and c.start_ms > intro_start_ms and sanity_problem(c, ctx) is None
        ),
        default=None,
    )


def answer_key(candidate: Candidate) -> tuple[str, str, str, int, int | None]:
    """What tells one stored answer from another, for :func:`answer_outcomes`."""
    return (candidate.source.value, candidate.origin, candidate.type.value, candidate.start_ms, candidate.end_ms)


def answer_outcomes(
    candidates: Sequence[Candidate],
    ctx: DecisionContext,
    decisions: Mapping[MarkerType, TypeDecision],
    *,
    unavailable: frozenset[str] = frozenset(),
    readable_end_ms: int | None = None,
) -> dict[MarkerType, list[dict]]:
    """What the decisions made of every stored answer, for the file page to show. It decides nothing: an answer is left
    out here by the same functions that leave it out of :func:`decide`.

    Args:
        candidates: Every stored answer of the file, those of sources turned off included.
        ctx: The file's context (``source_order`` names the sources turned on).
        decisions: The decisions as they are stored.
        unavailable: Sources whose stored answers this job couldn't produce again.
        readable_end_ms: Where a cut-short file can be read to.

    Returns:
        Per type, one record per answer: its identity (``source``, ``origin``, ``start_ms``, ``end_ms``) and ``kind``:
        ``used`` (behind a decided section; ``edges`` names the ones it shares), ``agrees`` or ``differs`` (``gap_ms``
        between the checked edges; ``section`` is the decided section compared with) or ``set_aside`` (``why``).
    """
    fitted = {answer_key(c): fit_to_readable_end([c], readable_end_ms).candidates for c in candidates}
    out: dict[MarkerType, list[dict]] = {}
    for mtype, decision in decisions.items():
        of_type = [c for c in candidates if c.type is mtype]
        markers = decision.markers if decision.status is DecisionStatus.DECIDED else ()
        type_ctx = replace(ctx, intro_anywhere=any(starts_late(m.start_ms, ctx.duration_ms) for m in markers))
        weighed = [
            fit for c in of_type if not c.stale and c.source.value in ctx.source_order for fit in fitted[answer_key(c)]
        ]
        read = _without_another_releases_intro(_on_file_clock(weighed, type_ctx), type_ctx)
        if mtype is MarkerType.CREDITS:
            read += _confirmed_early_credits(weighed, type_ctx)
        out[mtype] = [
            {
                "source": c.source.value,
                "origin": c.origin,
                "start_ms": c.start_ms,
                "end_ms": c.end_ms,
                **_outcome(c, of_type, fitted[answer_key(c)], read, decision, markers, type_ctx, unavailable),
            }
            for c in of_type
        ]
    return out


def _outcome(
    candidate: Candidate,
    of_type: list[Candidate],
    fitted: list[Candidate],
    read: list[Candidate],
    decision: TypeDecision,
    markers: tuple[Marker, ...],
    ctx: DecisionContext,
    unavailable: frozenset[str],
) -> dict:
    """One answer's ``kind`` and what goes with it (:func:`answer_outcomes`)."""

    def set_aside(why: str) -> dict:
        return {"kind": "set_aside", "why": why}

    kind, source = candidate.type.value, candidate.source
    if candidate.stale:
        return set_aside(STALE_SERVER_MARKERS_DETAIL)
    if source.value not in ctx.source_order:
        return set_aside("this source is turned off")
    if decision.status is DecisionStatus.DISABLED:
        return set_aside(decision.reason)
    if decision.is_locked:
        return set_aside(f"you set the {kind} yourself")
    if not fitted:
        return set_aside("it starts past where the file can be read")
    # As the rules read it: the answer itself, or its times moved to this file's speed.
    as_read = next(
        (r for r in read if r == fitted[0]),
        next((r for r in read if (r.source, r.origin) == (source, candidate.origin) and r not in of_type), None),
    )
    # A decision never rests on them; an undecided type did weigh them.
    if markers and source.value in unavailable:
        return set_aside("this job couldn't run this check again, so its stored answer doesn't count")
    servers = shortened_by(decision.reason) or ()
    if markers and source is Source.SERVER_MARKERS and candidate.origin in servers:
        return {"kind": "used", "gap_ms": 0, "section": 0, "edges": ["start"]}
    compared = [marker_agreement(as_read or fitted[0], m, ctx.duration_ms) for m in markers]
    section = min(range(len(markers)), key=lambda i: compared[i][1]) if markers else 0
    if markers:
        marker, (agrees, gap) = markers[section], compared[section]
        alone = sum(c.source is source for c in of_type) == 1
        if source.value in marker.decided_by and (alone or agrees):
            used = as_read or fitted[0]
            edges = [
                edge
                for edge, mine, theirs in (
                    ("start", used.start_ms, marker.start_ms),
                    ("end", resolve_end_ms(used, ctx.duration_ms), marker.end_ms),
                )
                if abs(mine - theirs) <= SAME_EDGE_MS
            ]
            return {"kind": "used", "gap_ms": gap, "section": section, "edges": edges}
    if source is Source.CHAPTERS and candidate.start_ms in _story_chapters(of_type):
        return set_aside(CHAPTER_OVER_STORY_REASON)
    if as_read is None:
        problem = sanity_problem(fitted[0], ctx)
        return set_aside(problem or "it times the intro on a release with more or less before it")
    if not markers:
        return set_aside(decision.reason)
    agrees, gap = compared[section]
    if agrees:
        return {"kind": "agrees", "gap_ms": gap, "section": section}
    if decision.reason.startswith(HEARD_OVER_LISTED_REASON) and source in ONLINE_SOURCES:
        return set_aside(HEARD_OVER_LISTED_REASON)
    return {"kind": "differs", "gap_ms": gap, "section": section}
