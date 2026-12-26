"""Season step: the v3 matcher over a season's episodes, and the season's intro chapters.

A season group is the episodes of a file's season with the same season number in their names, at most the 40 nearest
by episode number (a flat folder can hold hundreds). The season is the file's folder and, in a library spread over
several disks, the same show's folders for that season on the others (``season_folders``). Fingerprinting needs a
worker (CPU ffmpeg): the first episode of a group to get one fingerprints every member that has
none, so the rest of the season matches from cached fingerprints on the checking threads. An episode alone in its group
(a new season's first weekly release) matches against up to four cached episodes of the previous season; that answer is
a hint (``Source.SEASON_AUDIO_PREVIOUS``). Neither decides alone.

The matcher's clusters are walked with guards against a network ident or a cold-open music bed ahead of the title card
(``FILE_START_S`` below); the end-picture check among them decodes video, on a worker, and its shares are cached.
"""

from __future__ import annotations

import errno
import functools
import hashlib
import itertools
import json
import math
import os
import queue
import threading
import time
import zlib
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import numpy as np
from loguru import logger

from ...ffprobe import ProbeError, ProbeStalledError, probe_media
from ...filesystem import disk_identity
from ...freeze import Freeze
from ...shutdown import is_shutting_down
from ...utils import VIDEO_EXTENSIONS
from ..carry_over import is_carried_over
from ..credits import frames
from ..credits.credit_words import title_keys
from ..decide import (
    AUDIO_OR_SERVER,
    COPIED_OPENING_REASON,
    HEARD_OPENING_REASON,
    INTRO_END_TOLERANCE_MS,
    KNOWN_PICTURES_REASON,
    KNOWN_TITLES_REASON,
    LATE_INTRO_NOTE,
    LATE_NAME_REASON,
    LISTED_CHAPTER_REASON,
    LISTED_PAST_OPENING_MS,
    LISTED_TITLES_REASON,
    LISTING_MOVED_REASON,
    MAX_INTRO_MS,
    MIN_ONLINE_INTRO_AT_START_MS,
    MIN_SEASON_OPENINGS,
    MIN_SHORT_OPENING_MS,
    ONLINE_LOGO_BEFORE_MS,
    PLAYS_LATER_REASON,
    SEASON_CONFIRMED_REASON,
    DecisionStatus,
    copied_opening,
    fits_anywhere,
    intro_chapter_length_ms,
    intro_chapter_limit_ms,
    is_short_opening,
    listed_opening_ends_ms,
    listing_shift_ms,
    openings,
    resolve_end_ms,
    starts_late,
    timed_on_any_release,
    vouched_opening_ends_ms,
)
from ..external_ids import FolderNames, ids_from_path, is_extra, same_show_names, season_folder_number
from ..missing import adopt_moved, library_folders
from ..models import (
    ONLINE_SOURCES,
    SEASON_AUDIO_SOURCES,
    Candidate,
    FileIdentity,
    Marker,
    MarkerType,
    Source,
)
from ..progress import StepProgress, WorkerProgress
from ..season_cache import SeasonCache, SeasonResults
from ..sources.chapters import CHAPTER_RULES_VERSION, chapter_candidates
from ..speed import FILM_FPS, PAL_FPS, match_speed, play_alike, playback_speed, retime_factor
from ..store_audio import PAIR_VERSION_STEP
from ..store_rows import EndPictureKey
from . import POINT_S, end_picture, title_pictures, title_text
from .fingerprint import (
    FingerprintBusyError,
    FingerprintError,
    FingerprintSkippedError,
    FingerprintStartError,
    cached_fingerprint,
    cached_stretches,
    chromaprint_ffmpeg,
    ensure_fingerprint,
    fingerprint_window,
    has_cached_fingerprint,
    points_of,
    window_s,
)
from .matcher import (
    GAP_PTS,
    MAX_BIT_DIFF,
    MAX_GAP_S,
    MAX_INTRO_S,
    MIN_RUN_S,
    TOP_SHIFTS,
    VALUE_SHIFTS,
    Hit,
    IntroCandidate,
    IntroSegment,
    Run,
    file_hits,
    floats,
    intro_candidates,
    meets_opening_quorum,
    meets_quorum,
    pair_runs,
    popcount32,
)

if TYPE_CHECKING:
    from ...servers.base import ServerConfig
    from ..pipeline import DetectorAnswer, LocalDetectorSpec, PipelineContext
    from ..store_rows import FileRecord, StoredFingerprint

# The season step's own version, stored with its answers: raise it with any change that can alter an answer (the
# matcher, the guards, how a group is picked or retimed, what is read for the show's name), so older answers can be told
# apart. A raise alone reads no file again: older answers are kept until the user redoes older results
# (``markers.versions``) or forces a run, or the season's files change.
SEASON_AUDIO_VERSION = 22
# What a pair's cached runs are versioned by (with the speeds, below). Apart from the season step's own version, so a
# change to how runs are picked keeps the cached pairs: raise it only with a change to what a pair's runs are
# (:func:`season_pair_runs`).
PAIR_RUNS_VERSION = 9
# What an answer is stored under: this version, and the end-picture check's (the guard's ``end_picture.CHECK_VERSION``)
# past its first, so a new check makes every stored answer older too, for its next run and for the re-run of answers
# from an older version (``markers.versions``): a change to the check alone needs only the check's version. The check's
# first version adds nothing: answers stored before it counted stay current.
_CHECK_VERSION_STEP = 1_000


def season_answer_version(season_version: int, check_version: int) -> int:
    """What a season audio answer made at these two versions is stored under."""
    return season_version + (check_version - 1) * _CHECK_VERSION_STEP


SEASON_AUDIO_ANSWER_VERSION = season_answer_version(SEASON_AUDIO_VERSION, end_picture.CHECK_VERSION)
# A pair's runs are cached under a version naming the speed each side was matched at (its own, or retimed to film or
# to 25 fps), so runs matched from one pair of fingerprints never stand in for another pair's. A file's cached pairs
# also go when its stored frame rate changes (``MarkerStore.set_frame_rate``).
_RETIMED_TO = {FILM_FPS: 1, PAL_FPS: 2}
# Guards on the repeated stretches season audio takes for the intro: a network ident at the
# very start of the file, or a music bed under the cold open, repeats in every episode as well as the theme does
# ("Accused: Guilty or Innocent": 13 of 15 intros were the A&E logo, the logo plus the cold-open music, or the music).
# A stretch starting in the first 2 s must be at least 20 s long to be taken first: studio and network idents, rating
# cards and content warnings open every episode, most under 20 s even back to back (Toei, FX's rating card and logo,
# A&E's warnings, BBC Earth), and 11 of the 12 shorter ones season audio took on the labelled intro set were one. One
# starting in the first 30 s must end on the same picture in the episodes it repeats in (end_picture); and every one
# needs a dense core: in the median partner, 8 s where the two recordings match with gaps of at most 4 points (an ident
# followed by a music bed, merged by the matcher's 3.5 s gap bridge, has none). The decision rules take an online
# listing for a logo by the same limits (``decide.is_short_opening``).
FILE_START_S = ONLINE_LOGO_BEFORE_MS / 1000
MIN_FILE_START_LENGTH_S = MIN_ONLINE_INTRO_AT_START_MS / 1000
# Some shows do open the file on a title sequence that short (Futurama 16 s, Bob's Burgers 19 s, Peppa Pig 14 s), and
# nothing in one episode's audio tells it from a logo. One of at least 10 s is answered when the walk finds nothing
# else; the decision rules never publish it on this answer alone (``decide.without_audio_openings``).
MIN_SHORT_OPENING_S = MIN_SHORT_OPENING_MS / 1000
# Some of those are only the first part of the titles: clips of the episode play over the middle, or over the end, so
# half the season doesn't share the rest (Top Gear: 0-17 s, clips, 27-32 s; four episodes play them straight through).
# The show's other seasons tell where the titles end: a season's episodes can share a presenter's introduction after a
# logo, but another season doesn't play that. Two must agree.
RETURN_MIN_RUN_S = 3.0
RETURN_MAX_GAP_S = 20.0
# How much longer than the season's episodes another season must play them where nothing interrupts them. The sound of
# logos just under 20 s often fades out a second or two later (Gangs of London, Wrong Side of the Tracks).
MIN_LONGER_S = 5.0
# An opening that starts later than the file's first 2 s counts on its own, but can be the first part of titles too (Top
# Gear S22E01, after 3.6 s of a channel's ident): the other seasons end one that starts within this, in their own files
# too. In a whole library 10 s instead of 2 s changed four files, all of that show.
MAX_COMPLETED_START_S = 10.0
# An opening the season's own checks turned down (no dense core, no quorum, another end picture) can still be the first
# part of titles, but only clips tell: with less than this before the rest, it is the next logo.
MIN_CLIPS_S = 5.0
SAME_OPENING_SHARE = 0.6
# One other season alone could share a logo or an introduction with this one. A convention.
MIN_OTHER_SEASONS = 2
# How many are asked where such titles end, the nearest first: a show can have dozens, and its titles change over the
# years. :func:`opening_pieces` compares with them all: an old episode can be a later broadcast's, with its titles (Top
# Gear S09E03).
MAX_OTHER_SEASONS = 8
OPENING_HEAD_S = 75.0
# Where all that finds no intro, the show's name on screen tells titles that sound alike only in part
# (:func:`opening_pieces`): how long such a part must be, how far its place may move against the first one's, how near
# two episodes' ends must be, and how late the first may start. These four have no measured range.
PIECE_MIN_RUN_S = 2.0
PIECE_MAX_SHIFT_CHANGE_S = 0.3
PIECE_END_TOLERANCE_S = 1.0
# How near the starts of the other episodes' first moments must be to be one place (:func:`season_titles`): as tight as
# two ends of a piece.
PIECE_START_TOLERANCE_S = 1.0
MAX_NAMED_START_S = 30.0
# How long before a piece's sound starts its title card may already be up.
PIECE_NAME_BEFORE_S = 1.0
# A presenter can leave so little of the titles' start that no episode shares both that and their end the same distance
# apart. Then some episodes tell the start, by a stretch this long, and others the end, this near the same time. Only 10
# of 3,655 episodes of a 5,789-episode corpus got pieces this way: any start length from 1.0 to 2.0 s gave the same
# ones, 2 s of end shift lost 2 of them, and 4 or 6 s found 2 or 4 more (the name on screen still has to tell).
PIECE_START_MIN_RUN_S = 1.25
PIECE_MAX_END_SHIFT_S = 3.0
# A presenter can talk over all but the first moments of them, card included. Then the card must be up this near where
# the season's other episodes end theirs (:func:`titles_ending_as_the_seasons`). Moments so short are played by chance
# too, so more episodes must open on them where a scene comes first.
SEASON_END_TOLERANCE_S = 3.0
MIN_OPENINGS_AFTER_A_SCENE = 3
# How much of the other episodes' openings is compared to find those moments, past the ``FILE_START_S`` they start
# within.
FIRST_MOMENTS_S = 10.0
# How far past an opening's end its frames are read: far enough for every rule, so that most openings are read once.
NAME_READ_FURTHER_S = SEASON_END_TOLERANCE_S - title_text.PAST_END_S
MAX_SIBLINGS_ASKED = 12
# Titles that follow a scene in this episode can be ones too few of its season play there: they open the other files, or
# only other seasons have them (Top Gear S19E07, Amphibia S03E12). The show's name tells them from a logo or a music bed
# (:func:`titles_after_a_scene`): how long such a stretch must be, how far into the file it is looked for, and how many
# are read. The last two are cost limits.
LATER_TITLES_MIN_RUN_S = 6.0
LATER_TITLES_WITHIN_S = 600.0
MAX_LATER_TITLES_READ = 2
MIN_DENSE_CORE_S = 8.0
DENSE_CORE_GAP_PTS = 4
# A theme sung or played under dialogue has no dense core either, so two kinds of stretch are let off it:
# one starting at 2-30 s that is at least 30 s long (an ident or a music bed that long wasn't seen; its end
# picture is still checked), and one starting after 30 s, past the cold open, that is at least 10 s long and found by
# at least 2 other episodes. The limits were set after seeing what they leave out: an 8.8 s music bed after 30 s
# (Accused S04E06) and a recap only one other episode shares (The Fall, season 3). On 5,789 episodes moving a limit
# trades as many wrong intros as right ones, checked against the other sources: 30 s anywhere from 20 to 40 changes at
# most one answer; 9 and 8 s in place of 10 gain 16 and 70 (of those checkable, 5 right and 6 wrong at 8 s), 12 s loses
# 26; 1 supporting episode gains 30 (2 right, 5 wrong) and 3 lose 21 (2 right).
CORE_FREE_EARLY_MIN_S = 30.0
CORE_FREE_LATER_MIN_S = 10.0
CORE_FREE_LATER_MIN_SUPPORT = 2
# An opening split by a stretch that differs between episodes (a couch gag, an edit) is two clusters the matcher's gap
# bridge can't join. Pieces that follow each other here and in the partners are judged as one block. With these limits,
# 230 episodes labelled from frames went from 65 right, 86 wrong, 79 missed to 87, 70, 73.
# The most a varying middle separates two pieces in this episode.
BLOCK_MAX_GAP_S = 8.0
# Pieces may overlap by this much at the join.
BLOCK_MAX_OVERLAP_S = 1.0
# How far a partner's alignment may move from one piece to the next: the varying middle runs longer or shorter there.
BLOCK_MAX_SHIFT_CHANGE_S = 8.0
# How many files of the previous season are asked for an episode alone in its season (their hint was right for 48 of 82
# such episodes, wrong for 10), and the most episodes of a season compared, the nearest by number: a cost limit, as a
# flat folder can hold hundreds.
MAX_PREVIOUS_SEASON_FILES = 4
MAX_GROUP_EPISODES = 40
# A season member ffprobe couldn't read, or ffmpeg couldn't fingerprint, is left out of other episodes' season steps for
# this long (while unchanged).
UNREADABLE_MEMBER_RETRY = timedelta(days=1)
# Titles nothing in an episode settles, told by other episodes whose intro plays in it too (:func:`known_titles`): the
# shortest intro that counts, and how much of it must be heard: a presenter can talk over the rest (Top Gear S13E03).
# Less is enough to within ``THEIR_END_TOLERANCE_S`` of their end where online sources list titles that end there
# (:func:`_ending_as_known_titles`), and in a file that opens inside them (:func:`_opens_inside`), when it is this share
# of what the file plays until then. Of 516 titles cut to their last 12-19 s that finds 410 with the right end, half of
# theirs alone 68; of 5,071 files without an intro it gave four one, none of them wrong. A fifth of it also took a scene
# before an anime's title card.
MIN_KNOWN_TITLES_S = 6.0
KNOWN_TITLES_SHARE = 0.5
# How far the stretches two files share may move against each other and still be one title sequence talked over in
# between (:func:`_longest_in_step`). Looser than ``PIECE_MAX_SHIFT_CHANGE_S``: that finds titles nothing else tells,
# while here the other file's part is an intro already, or people listed this file's.
IN_STEP_MAX_SHIFT_CHANGE_S = 1.0
THEIR_END_TOLERANCE_S = 2.0
OPENS_INSIDE_SHARE = 0.25
# And in a file that plays them without the clips others have in their middle (:func:`_without_their_middle`): how soon
# their end must follow what it plays of them before.
STRAIGHT_ON_S = 2.0
# Where not even that finds an intro, the season's other intros are looked for by their pictures
# (:func:`pictured_titles`): the nearest this many, from this long before the earliest of them starts to this long after
# the last ends. Of 83 episodes without an intro in seasons that have some, 46 got one by its sound and 5 more by its
# pictures.
MAX_PICTURED_EPISODES = 12
PICTURED_AROUND_S = 60.0
# A stretch of pictures only one other episode has tells the titles with the show's or the episode's name on a card
# (:func:`titles_to_their_card`): how soon after the stretch the card must come, how long it can stay up, and how long
# its name may go unread in between. Conventions, with no recorded measurement.
CARD_FOLLOWS_S = 3.0
CARD_STAYS_S = 8.0
CARD_UNREAD_S = 1.5
# The ``fingerprints`` windows of an episode's pictures where its titles can be, and of the intro it has; and how much
# is decoded at once.
_OPENING_PICTURES = "pictures"
_INTRO_PICTURES = "pictures of the intro"
_PICTURES_AT_ONCE_S = 60.0
# How far the sound around titles listed online is compared (:func:`listed_titles`): people time them by hand, and
# IntroDB's and TheIntroDB's times can come from another release.
LISTED_TITLES_SLACK_MS = 5000
# Titles listed past what the opening's fingerprint covers are fingerprinted where they are listed
# (:func:`listed_spots`): this far either side, so their real edges are heard (Silo S03E10 plays 14 s past the listed
# end, Dr. STONE S01E06 starts 23 s before the listed start), and no more stretches than this of one file.
LISTED_SPOT_SLACK_S = 30
MAX_LISTED_SPOTS = 3
# What is read around listed titles or the season's other intros starts and ends on whole multiples of this
# (:func:`_on_the_grid`), so that one which moves a little, or another found since, rarely makes it read again.
READ_GRID_S = 30.0
# How much another episode's titles may differ in length from a listing and still be those listed
# (:func:`_ending_as_known_titles`): a listed time is some seconds off at either end.
LISTED_LENGTH_TOLERANCE_MS = 5_000
# Titles heard to within this of the edge of what was compared may go on past it.
AT_THE_EDGE_MS = 2_000
# A listing that shares no more than this with the titles season audio heard is of another part of the file
# (:func:`_contradicted`): listed times are some seconds off at either end.
ELSEWHERE_MAX_OVERLAP_MS = 5_000
# How many other episodes must play titles that start there when they aren't known as those episodes' own intro
# (:func:`listed_titles`): a scene's music comes back in one or two (Tell Me Lies S01E04).
MIN_HEARD_PAST_OPENING = 3
# How much around a title card listed online is skipped with it (:func:`titles_listed`): it fades in and out, and a
# credit can follow the name.
CARD_FADES_IN_S = 2.0
CARD_FADES_OUT_S = 3.0
# An intro only these decided rests on its sound alone.
_HEARD_ONLY = frozenset(s.value for s in AUDIO_OR_SERVER)
# How much of an opening's sound another episode must share for it to be heard there, and in how many episodes it must
# be missing to count as unheard (:func:`_opening_heard`). Of 147 short openings only the online databases gave, 145
# shared 5 s or more with another episode.
MIN_HEARD_RUN_S = 3.0
MIN_UNHEARD_IN = 3
# How close two episodes' online times are off by the same: people time them to the second, by eye.
SAME_SHIFT_MS = 2_000
# An opening IntroDB or TheIntroDB lists that season audio didn't find (:func:`listed_opening_heard`). People time a
# title sequence to the second, so one just under 20 s can be listed as 20 s or a little more.
MAX_LISTED_OPENING_MS = 25_000
# How much later counts as following a scene: how much later than in this file another episode plays an opening's
# sound (:func:`opening_plays_later`), and how far into its own file an intro (:func:`_tells_others`) or a listing
# (:func:`_where_most_agree`) starts. Of season audio's stretches under 20 s, those starting at 20 to 30 s agree with
# another source's intro for 16 of 18 that have one, those at 10 to 20 s for 1 of 5.
MIN_OPENING_SCENE_S = 20.0
# Between the season's signature and what an answer made with the show's other seasons says of them
# (:func:`_with_other_seasons`): their signature while it waits for them, or that they completed it.
_OTHER_SEASONS = "+"
_COMPLETED = "completed"
# Ends the signature of an answer whose short opening couldn't be read for the show's name, with when that was: the
# answer is due again a day later (:func:`season_audio_due`), as with a file whose end picture couldn't be read.
_OPENING_UNREAD = "?"
# Between the signature and the frames read: what was listened to where intros are listed (:func:`_listened_mark`),
# empty when nothing is. An answer without it was made before anything was.
_LISTENED = "~"
# Before it, what the frames read for the show's name showed (:class:`_NameRead`), so that an episode due again with its
# show's next episodes isn't read again.
_NAME_READ = "|"
OPENING_RETRY = timedelta(days=1)
# A file the end-picture check couldn't read (an error, a non-zero exit, a timeout) isn't read for it again for this
# long while unchanged: a bad partner would otherwise hold a worker for up to 150 s on every sibling's run.
END_PICTURE_RETRY = timedelta(days=1)
# chromaprint gives silence (and noise too quiet to hear) one constant value, so a shared quiet stretch matches like an
# intro would (the v3 matcher keeps that behaviour).
SILENCE_POINT = 0x256DF977
# An intro whose points are more than half silence (points the matcher would take for the silence value) is dropped.
# The 91 useful intros of the 118-episode eval (truth: each episode's intro chapter) hold at most 17.5 %.
MAX_INTRO_SILENCE = 0.5
# A pair whose shift search expands more point pairs than this (about 60 ms) is matched on a worker rather than a
# checking thread. Two silent 900 s openings are 53 million (about 1.2 s); the most any same-season pair of the
# 118-episode eval has is 3,893.
MAX_INLINE_PAIR_MATCHES = 2_000_000
# Pairs a checking thread matches for one episode's pick: one episode's worth (its own 39 at most, and a few more). The
# quorum of a second opening asks for other episodes' pairs, up to all of the group's; more than this is a worker's job,
# and the pairs it caches serve every sibling's check after it.
MAX_INLINE_NEW_PAIRS = MAX_GROUP_EPISODES
# The matcher indexes values within ±2 of each other (matcher.VALUE_SHIFTS).
_VALUE_SPREAD = max(VALUE_SHIFTS)
# holds_no_intro's bounds: a run of ``_TOO_LONG_RUN_PTS`` points lasts longer than any intro, and a run that starts and
# ends within a gap's reach of an overlap's edges is at least the overlap minus 55 points long, so an overlap of
# ``_TOO_LONG_OVERLAP_PTS`` points only holds longer ones.
_TOO_LONG_RUN_PTS = math.floor(MAX_INTRO_S / POINT_S) + 1
_TOO_LONG_OVERLAP_PTS = _TOO_LONG_RUN_PTS + 2 * (GAP_PTS - 1) + 1
# An episode's new season audio answer that moved less than this at both ends keeps the times stored with its last
# one. Every episode that joins the season matches the others again and moves their answers by a few milliseconds;
# each move was a new decision, sent to the servers again (2026-09-26: A Different World S04E07 was sent to the same
# Plex item 8 times in 4 hours, always showing 1:09–2:12; 142 such sends across 59 files). An answer is stored and
# decided as found otherwise, so a move of this much or more is published.
KEEP_STORED_TIMES_MS = 500


@dataclass(frozen=True)
class SeasonGroup:
    """A file's season group (sorted, the asking file included)."""

    folder: str
    episodes: tuple[str, ...]


@dataclass(frozen=True)
class FolderVideo:
    """A video file of a folder with the season and episode numbers its name carries."""

    path: str
    season: int | None
    episode: int | None


def _folder_video(path: str) -> FolderVideo:
    ids = ids_from_path(path)
    return FolderVideo(path, ids.season, ids.episode)


# Errors that say a disk is there but can't be read right now (a stale or hung network mount, a failing disk): the
# season can't be told until it reads again. Any other error (not a folder, no permission) is lasting, and the folder is
# taken as holding nothing of the season.
_PASSING_ERRNOS = frozenset({errno.ESTALE, errno.EIO, errno.ENOTCONN, errno.ETIMEDOUT, errno.EHOSTDOWN})
# How often the same folder's trouble is logged (a season on a stale disk is asked about on every episode's run).
_LOG_AGAIN_AFTER_S = 3600.0
_logged_at: dict[str, float] = {}


def _log_once_in_a_while(folder: str, message: str, *args: object, warning: bool = False) -> None:
    now = time.monotonic()
    last = _logged_at.get(folder)
    if last is not None and now - last < _LOG_AGAIN_AFTER_S:
        return
    _logged_at[folder] = now
    (logger.warning if warning else logger.info)(message, *args)


def _listing_failed(folder: str, exc: OSError, unreadable: set[str] | None) -> None:
    """Note a folder whose listing failed: ``unreadable`` gains it for an error that passes; a lasting one other than
    "not found" or "not a folder" is logged (no permission)."""
    if exc.errno in _PASSING_ERRNOS:
        if unreadable is not None:
            unreadable.add(folder)
    elif not isinstance(exc, FileNotFoundError | NotADirectoryError):
        _log_once_in_a_while(folder, "Season audio can't list {}: {}", folder, exc, warning=True)


def is_utf8_name(path: str) -> bool:
    """Whether a path can be asked of markers.db: a name in another encoding (an old Latin-1 one) can't be bound to
    a query."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def folder_videos(folder: str, unreadable: set[str] | None = None) -> tuple[FolderVideo, ...]:
    """The video files of a folder that aren't extras (read once, then shared by every group of the folder).

    Args:
        folder: The folder.
        unreadable: Gains the folder when it is there but can't be read right now (``_PASSING_ERRNOS``).

    Returns:
        Its videos whose names can be stored (:func:`is_utf8_name`); none when it can't be read.
    """
    try:
        with os.scandir(folder) as entries:
            return tuple(
                _folder_video(entry.path)
                for entry in entries
                if os.path.splitext(entry.name)[1].lower() in VIDEO_EXTENSIONS
                and not is_extra(entry.path)
                and is_utf8_name(entry.path)
                and entry.is_file()
            )
    except OSError as exc:
        _listing_failed(folder, exc, unreadable)
        return ()


def _entry_names(folder: str, unreadable: set[str] | None) -> list[str]:
    try:
        return os.listdir(folder)
    except OSError as exc:
        _listing_failed(folder, exc, unreadable)  # not found: the show, or its folder, isn't on that disk
        return []


def _folder_names(folder: str, unreadable: set[str] | None, listings: SeasonCache | None) -> FolderNames:
    """A folder's names, from the job's recent listing of it when its mtime hasn't moved (``listings``)."""
    try:
        if listings is None:
            return FolderNames(os.listdir(folder))
        return listings.listing(folder, lambda: FolderNames(os.listdir(folder)))
    except OSError as exc:
        _listing_failed(folder, exc, unreadable)  # not found: the show, or its folder, isn't on that disk
        return FolderNames(())


def _show_folders(
    show: str, configs: Iterable[ServerConfig], unreadable: set[str] | None, listings: SeasonCache | None = None
) -> set[str]:
    """A show folder and the same show's folders at its place under the other folders of each library holding it, and
    of each library holding one of those (so every folder of the show finds the same set, whichever libraries hold it).
    The folders holding shows are listed through ``listings`` when given."""
    libraries = [
        {os.path.normpath(folder) for folder, _mapping_root in folders if folder} - {"/"}
        for folders in library_folders(configs)
    ]
    name = os.path.basename(show)
    found, waiting, listed = {show}, [show], set()
    while waiting:
        folder = waiting.pop()
        for roots in libraries:
            holding = [root for root in roots if folder.startswith(root + "/")]
            if not holding:
                continue
            home = max(holding, key=len)
            below = os.path.relpath(os.path.dirname(folder), home)
            for root in roots:
                if root != home and (root.startswith(home + "/") or home.startswith(root + "/")):
                    continue  # a library folder inside or around this one: the same place there is another show's
                parent = root if below == "." else os.path.join(root, below)
                if parent in listed:
                    continue
                listed.add(parent)
                for entry in same_show_names(name, _folder_names(parent, unreadable, listings)):
                    other = os.path.join(parent, entry)
                    if other not in found and os.path.isdir(other):  # not "Show {tvdb-1}.nfo" beside the folder
                        found.add(other)
                        waiting.append(other)
    return found


def _numbered_season_folders(
    shows: Iterable[str], wanted: Callable[[int], bool], unreadable: set[str] | None
) -> set[str]:
    """The season folders of a show's folders whose season number is ``wanted``."""
    return {
        os.path.join(show, entry)
        for show in shows
        for entry in _entry_names(show, unreadable)
        if (number := season_folder_number(entry)) is not None
        and wanted(number)
        and os.path.isdir(os.path.join(show, entry))
    }


def _distinct(folders: Iterable[str], first: str | None = None) -> tuple[str, ...]:
    """``first``, then the other folders sorted, leaving out one that is the same directory as one kept (a linked
    disk) and one that isn't a directory."""
    kept = [first] if first is not None else []
    seen = {os.path.realpath(first)} if first is not None else set()
    for folder in sorted(set(folders) - {first}):
        real = os.path.realpath(folder)
        if real not in seen and os.path.isdir(folder):
            seen.add(real)
            kept.append(folder)
    return tuple(kept)


def season_folders(
    canonical_path: str,
    configs: Iterable[ServerConfig],
    unreadable: set[str] | None = None,
    listings: SeasonCache | None = None,
) -> tuple[str, ...]:
    """The folders a file's season is kept in: its own, and the same show's folders for that season on the library's
    other disks.

    The file's show folder is its folder's parent when its folder is a season folder (``Season 02``, ``S2``,
    ``Specials``: :func:`external_ids.season_folder_number`), else its folder (a show kept without season folders).
    Under each folder of every enabled server's library holding the file, at the same place below it, the same show is
    a folder with the same :func:`external_ids.show_key` (its tvdb, tmdb or imdb id, else its name); the libraries
    holding one found are looked in too, so every folder of the show finds the same set. Its season is its season folder
    with the same number, or the show folder itself for a show kept without them. Library folders inside or around the
    deepest one holding a folder are left out (the same place there is another show's), and so is a folder that is the
    same directory as one already listed (a linked disk). A path not in normal form (``..``, ``.``, doubled or trailing
    slashes) keeps its own folder only.

    Args:
        canonical_path: Local path of one episode.
        configs: The servers' configs.
        unreadable: Gains each folder looked in that is there but can't be read right now (a stale network handle, an
            I/O error): the season can't be told then. A missing folder is only one the show isn't in, and one that
            can't be read for good (no permission, logged) holds nothing of it.
        listings: The job's cache the folders holding shows are listed through (:meth:`SeasonCache.listing`: a recent
            listing of an unchanged folder stands for up to its ``ttl_s``, even if the folder can't be read meanwhile);
            None lists them now.

    Returns:
        The file's own folder first, then the others sorted.
    """
    own = os.path.dirname(canonical_path)
    if not os.path.isabs(own) or os.path.normpath(own) != own:
        return (own,)
    number = season_folder_number(os.path.basename(own))
    if number is None:
        return _distinct(_show_folders(own, configs, unreadable, listings), own)
    shows = _show_folders(os.path.dirname(own), configs, unreadable, listings)
    return _distinct(_numbered_season_folders(shows, lambda n: n == number, unreadable), own)


def other_season_files(
    canonical_path: str,
    configs: Iterable[ServerConfig],
    unreadable: set[str] | None = None,
    listings: SeasonCache | None = None,
) -> tuple[tuple[str, ...], ...]:
    """The files of each other season of a file's show, the nearest to its own first.

    Args:
        canonical_path: Local path of one episode.
        configs: The servers' configs.
        unreadable: As for :func:`season_folders`.
        listings: As for :func:`season_folders`.

    Returns:
        One tuple of paths per season, in episode order; empty for specials, a file whose name carries no season number,
        or a path not in normal form. Specials are no season of their own here.
    """
    folder, own = os.path.dirname(canonical_path), _folder_video(canonical_path).season
    if not own or not os.path.isabs(folder) or os.path.normpath(folder) != folder:
        return ()
    if season_folder_number(os.path.basename(folder)) is None:
        folders = _show_folders(folder, configs, unreadable, listings)
    else:
        shows = _show_folders(os.path.dirname(folder), configs, unreadable, listings)
        folders = _numbered_season_folders(shows, lambda n: n != own, unreadable)
    seasons: dict[int, list[FolderVideo]] = {}
    for video in (v for f in _distinct(folders) for v in folder_videos(f, unreadable)):
        if video.season and video.season != own:
            seasons.setdefault(video.season, []).append(video)
    return tuple(
        tuple(video.path for video in sorted(seasons[number], key=lambda v: (v.episode or 0, v.path)))
        for number in sorted(seasons, key=lambda n: (abs(n - own), n))
    )


def _sample(season_files: Sequence[str]) -> list[str]:
    """Up to three of a season's files, spread over it: what is asked of another season first."""
    return [season_files[i] for i in sorted({len(season_files) * quarter // 4 for quarter in (1, 2, 3)})]


def season_videos(
    canonical_path: str, configs: Iterable[ServerConfig], unreadable: set[str] | None = None
) -> tuple[FolderVideo, ...]:
    """:func:`folder_videos` of each of a file's :func:`season_folders`: what :func:`season_group` picks from.

    Args:
        canonical_path: Local path of one episode.
        configs: The servers' configs.
        unreadable: As for :func:`season_folders`.

    Returns:
        The videos, folder by folder.
    """
    folders = season_folders(canonical_path, configs, unreadable)
    return tuple(video for folder in folders for video in folder_videos(folder, unreadable))


def _server_configs(ctx: PipelineContext) -> list[ServerConfig]:
    return list(ctx.registry.configs())


def season_group(canonical_path: str, videos: Sequence[FolderVideo] | None = None) -> SeasonGroup:
    """The episodes a file is matched with (the season on disk, server-agnostic).

    Files of its season (its folder, or its :func:`season_videos` on every disk) with the same season number in their
    names (files without one are a group of their own); with more than 40 of them, the 40 nearest by episode number,
    ties by path (by position in path order when a name carries no episode number).

    Args:
        canonical_path: Local path of one episode.
        videos: The files to pick from (:func:`season_videos`); None reads the file's own folder only.

    Returns:
        The file's own folder and the group's paths, sorted, the file itself included.
    """
    folder = os.path.dirname(canonical_path)
    listed = folder_videos(folder) if videos is None else videos
    target = _folder_video(canonical_path)
    members = _same_season(target, listed)
    if len(members) > MAX_GROUP_EPISODES:
        position = {path: i for i, path in enumerate(sorted(members))}

        def distance(video: FolderVideo) -> tuple[int, str]:
            if target.episode is not None and video.episode is not None:
                return abs(video.episode - target.episode), video.path
            return abs(position[video.path] - position[canonical_path]), video.path

        members = {v.path: v for v in sorted(members.values(), key=distance)[:MAX_GROUP_EPISODES]}
    return SeasonGroup(folder, tuple(sorted(members)))


def season_size(canonical_path: str, videos: Sequence[FolderVideo] | None = None) -> int:
    """How many episodes a file's season has before :func:`season_group` caps it to the 40 nearest.

    Args:
        canonical_path: Local path of one episode.
        videos: The files to count from (:func:`season_videos`); None reads the file's own folder only.

    Returns:
        The count, the file itself included.
    """
    listed = folder_videos(os.path.dirname(canonical_path)) if videos is None else videos
    return len(_same_season(_folder_video(canonical_path), listed))


def _same_season(target: FolderVideo, videos: Sequence[FolderVideo]) -> dict[str, FolderVideo]:
    members = {v.path: v for v in videos if v.season == target.season}
    members[target.path] = target
    return members


def previous_season_files(
    canonical_path: str,
    configs: Iterable[ServerConfig] = (),
    unreadable: set[str] | None = None,
    listings: SeasonCache | None = None,
) -> tuple[str, ...]:
    """The first episodes (by episode number, then path; at most 4) of the season numbered one lower than this file's,
    in the same show's folders on every disk of the library (:func:`season_folders`).

    The file's season is its folder's number, or in a show kept without season folders the one in its name. Only files
    named with the season before it count.

    Args:
        canonical_path: Local path of one episode.
        configs: The servers' configs (none: the file's own show folder only).
        unreadable: As for :func:`season_folders`.
        listings: As for :func:`season_folders`.

    Returns:
        Their paths; empty for specials, a first season, a file whose season can't be told, or a path not in normal
        form.
    """
    folder = os.path.dirname(canonical_path)
    folder_number = season_folder_number(os.path.basename(folder))
    number = folder_number if folder_number is not None else _folder_video(canonical_path).season
    if number is None or number <= 1 or not os.path.isabs(folder) or os.path.normpath(folder) != folder:
        return ()
    if folder_number is None:
        previous_folders = _show_folders(folder, configs, unreadable, listings)
    else:
        shows = _show_folders(os.path.dirname(folder), configs, unreadable, listings)
        previous_folders = _numbered_season_folders(shows, lambda n: n == number - 1, unreadable)
    videos = [
        video
        for previous in _distinct(previous_folders)
        for video in folder_videos(previous, unreadable)
        if video.season == number - 1
    ]
    videos.sort(key=lambda v: (v.episode is None, v.episode or 0, v.path))
    return tuple(v.path for v in videos[:MAX_PREVIOUS_SEASON_FILES])


def silence_share(points: np.ndarray) -> float:
    """The share of fingerprint points the matcher would take for chromaprint's silence value (1.0 for no points).

    A point counts when its value is within ±2 of the silence value or differs from it in at most 6 bits: the matcher's
    own tests for two points being alike.
    """
    if len(points) == 0:
        return 1.0
    values = np.ascontiguousarray(points, dtype="<u4")
    near = np.abs(values.astype(np.int64) - SILENCE_POINT) <= _VALUE_SPREAD
    differing_bits = popcount32(values ^ np.uint32(SILENCE_POINT))
    return float(np.count_nonzero(near | (differing_bits <= MAX_BIT_DIFF))) / len(values)


def pair_value_matches(a: np.ndarray, b: np.ndarray) -> int:
    """How many point pairs the matcher's shift search expands: values of ``a`` and ``b`` within ±2 of each other.

    Args:
        a: The first episode's points.
        b: The second episode's points.

    Returns:
        The count, from sorted searches only (cheap however large it is).
    """
    if len(a) == 0 or len(b) == 0:
        return 0
    sorted_b = np.sort(b).astype(np.int64)
    a64 = a.astype(np.int64)
    upper = np.searchsorted(sorted_b, a64 + _VALUE_SPREAD, side="right")
    lower = np.searchsorted(sorted_b, a64 - _VALUE_SPREAD, side="left")
    return int((upper - lower).sum())


def _longest_stretch(outside: np.ndarray, width: int) -> int:
    """The most ``True`` values any ``width`` consecutive entries hold."""
    if len(outside) <= width:
        return int(np.count_nonzero(outside))
    totals = np.concatenate(([0], np.cumsum(outside, dtype=np.int64)))
    return int((totals[width:] - totals[:-width]).max())


def holds_no_intro(a: np.ndarray, b: np.ndarray) -> bool:
    """Whether the v3 matcher provably finds no run of ``MAX_INTRO_S`` or less between two openings (a pair it can
    skip).

    True for two openings of one constant value with at most short interruptions (a silent or muted file): matching
    them costs up to 1.2 s and can only find runs longer than any intro, which ``file_hits`` drops.

    Proof. Let v be the most common value of ``a``, K the points of ``a`` and ``b`` that aren't v, w the most non-v
    points any 28 consecutive points of ``a`` hold plus the same for ``b``, and m the shorter length. With w <= 27,
    every 28 aligned positions hold one where both are v (an exact match), so at any shift the matches have no gap of
    28 points, where the matcher breaks a run, and form one run from within the first 28 to within the last 28 aligned
    positions: at least the overlap minus 55 points. Write T for ``_TOO_LONG_OVERLAP_PTS``. The 40 shifts closest to
    full overlap each overlap by at least m - 39 points and so count at least m - 39 - K value matches, while a shift
    overlapping by T - 1 points or fewer counts at most T - 1. With K <= m - 39 - T the matcher's 40 best shifts all
    overlap by at least T points, so every run it finds is at least ``_TOO_LONG_RUN_PTS`` points long.

    Args:
        a: The first episode's points.
        b: The second episode's points.

    Returns:
        True only when the proof's conditions hold.
    """
    shorter = min(len(a), len(b))
    if shorter == 0:
        return False
    values, counts = np.unique(a, return_counts=True)
    common = values[np.argmax(counts)]
    outside_a, outside_b = a != common, b != common
    outside = int(np.count_nonzero(outside_a)) + int(np.count_nonzero(outside_b))
    if outside > shorter - (TOP_SHIFTS - 1) - _TOO_LONG_OVERLAP_PTS:
        return False
    return _longest_stretch(outside_a, GAP_PTS) + _longest_stretch(outside_b, GAP_PTS) < GAP_PTS


def slow_to_match(a: np.ndarray, b: np.ndarray) -> bool:
    """Whether matching a pair costs too much for a checking thread (and :func:`holds_no_intro` can't skip it)."""
    return pair_value_matches(a, b) > MAX_INLINE_PAIR_MATCHES and not holds_no_intro(a, b)


def season_pair_runs(a: np.ndarray, b: np.ndarray) -> list[Run]:
    """The matcher's runs between two episodes, or none for a pair that provably holds no intro-length run."""
    return [] if holds_no_intro(a, b) else pair_runs(a, b)


def _mostly_silence(points: np.ndarray, segment: IntroSegment) -> bool:
    first = max(0, round(segment.start_s / POINT_S))
    last = min(len(points) - 1, round(segment.end_s / POINT_S))
    if last < first:
        return False
    return silence_share(points[first : last + 1]) > MAX_INTRO_SILENCE


def dense_core_s(target: str, candidate: IntroCandidate, points: Mapping[str, np.ndarray]) -> float:
    """How long a candidate's dense core is: per partner, the longest stretch of the candidate (its median start and
    end) where the two recordings, aligned as the partner's hit aligns them, differ in at most 6 bits with gaps of at
    most 4 points; the median over the partners (a partner hit more than once counts its longest).

    Args:
        target: The episode.
        candidate: One of its clusters.
        points: Fingerprint per file (``target``'s and its partners').

    Returns:
        Seconds; 0.0 when no partner overlaps the candidate.
    """
    a = np.ascontiguousarray(points[target], dtype="<u4")
    first, last = round(candidate.segment.start_s / POINT_S), round(candidate.segment.end_s / POINT_S)
    longest: dict[str, float] = {}
    for hit in candidate.members:
        b = np.ascontiguousarray(points[hit.partner], dtype="<u4")
        shift = round((hit.partner_start_s - hit.start_s) / POINT_S)
        lo, hi = max(first, -shift, 0), min(last, len(a), len(b) - shift)
        if hi <= lo:
            continue
        differing = popcount32(a[lo:hi] ^ b[lo + shift : hi + shift])
        alike = np.flatnonzero(differing <= MAX_BIT_DIFF)
        stretch = 0
        if len(alike):
            breaks = np.flatnonzero(np.diff(alike) > DENSE_CORE_GAP_PTS)
            starts = np.concatenate(([alike[0]], alike[breaks + 1]))
            ends = np.concatenate((alike[breaks], [alike[-1]]))
            stretch = int((ends - starts).max())
        longest[hit.partner] = max(longest.get(hit.partner, 0.0), stretch * POINT_S)
    return float(np.median(list(longest.values()))) if longest else 0.0


def needs_dense_core(segment: IntroSegment) -> bool:
    """Whether a stretch must have a dense core to be taken (``CORE_FREE_EARLY_MIN_S`` above).

    Args:
        segment: A cluster's segment, with its support.

    Returns:
        False for a stretch starting at 2-30 s that is at least 30 s long, and for one starting after 30 s that is at
        least 10 s long and found by at least 2 other episodes; True otherwise.
    """
    length_s = segment.end_s - segment.start_s
    if end_picture.is_early(segment.start_s):
        return segment.start_s < FILE_START_S or length_s < CORE_FREE_EARLY_MIN_S
    return length_s < CORE_FREE_LATER_MIN_S or segment.support < CORE_FREE_LATER_MIN_SUPPORT


def cut_by_window(segment: IntroSegment, points: np.ndarray) -> bool:
    """Whether a stretch reaches the end of the episode's fingerprint (within the matcher's 3.5 s gap bridge): its end
    there is the fingerprint window's, not the audio's, so the stretch may go on past it (Alias S02E09's title sequence
    runs from 881 s to 906 s, and the 900 s window ended it at 897.5 s).

    Args:
        segment: A cluster's segment, in the episode's matched seconds.
        points: The episode's fingerprint as matched.

    Returns:
        True when the stretch could go on past the window.
    """
    return segment.end_s >= (len(points) - 1) * POINT_S - MAX_GAP_S


def _chained_partners(earlier: IntroCandidate, later: IntroCandidate) -> set[str]:
    """The partners that match ``later`` right after ``earlier``, their alignment moved by at most
    ``BLOCK_MAX_SHIFT_CHANGE_S`` from one to the other."""
    return {
        h.partner
        for h in later.members
        for g in earlier.members
        if h.partner == g.partner
        and abs((h.partner_start_s - h.start_s) - (g.partner_start_s - g.start_s)) <= BLOCK_MAX_SHIFT_CHANGE_S
    }


def _assemble(
    anchor: IntroCandidate,
    candidates: Sequence[IntroCandidate],
    has_quorum: Callable[[IntroCandidate], bool],
) -> list[IntroCandidate]:
    """The pieces of the opening ``anchor`` is part of, in time order.

    The candidates are scanned in ranking order and the first that joins the block's start or end is added, then the
    scan starts again, until none joins. A candidate joins when it is a run long enough, lies within
    ``BLOCK_MAX_GAP_S`` of the block (or overlaps it by at most ``BLOCK_MAX_OVERLAP_S``), follows in at least half of
    its own partners (:func:`_chained_partners`), keeps the block within ``MAX_INTRO_S`` and has the quorum (asked
    last: it can be expensive).
    """
    pieces = [anchor]
    grew = True
    while grew:
        grew = False
        start_s, end_s = pieces[0].segment.start_s, pieces[-1].segment.end_s
        for d in candidates:
            segment = d.segment
            if d in pieces or segment.end_s - segment.start_s < MIN_RUN_S:
                continue
            if -BLOCK_MAX_OVERLAP_S <= segment.start_s - end_s <= BLOCK_MAX_GAP_S:
                chained, after = _chained_partners(pieces[-1], d), True
            elif -BLOCK_MAX_OVERLAP_S <= start_s - segment.end_s <= BLOCK_MAX_GAP_S:
                chained, after = _chained_partners(d, pieces[0]), False
            else:
                continue
            if not chained or 2 * len(chained) < len({h.partner for h in d.members}):
                continue
            if max(end_s, segment.end_s) - min(start_s, segment.start_s) > MAX_INTRO_S or not has_quorum(d):
                continue
            pieces = [*pieces, d] if after else [d, *pieces]
            grew = True
            break
    return pieces


def _block_segment(pieces: Sequence[IntroCandidate]) -> IntroSegment:
    """The block's segment: the first piece's start to the last piece's end, with the weakest piece's support."""
    return IntroSegment(pieces[0].segment.start_s, pieces[-1].segment.end_s, min(p.segment.support for p in pieces))


def _opens_like_a_logo(start_s: float, end_s: float, titles_from_s: float = MIN_FILE_START_LENGTH_S) -> bool:
    """Whether a stretch opens the file and is too short for titles there (``titles_from_s``), so that it can be a logo
    or a promo."""
    return start_s < FILE_START_S and end_s - start_s < titles_from_s


def _told_like_a_logo(told: tuple[int, int]) -> bool:
    """:func:`_opens_like_a_logo` for titles in whole ms, compared as they are: 20 s exactly can come out just under in
    seconds."""
    return told[0] < ONLINE_LOGO_BEFORE_MS and told[1] - told[0] < MIN_ONLINE_INTRO_AT_START_MS


def _passes_stretch_guards(
    target: str,
    pieces: Sequence[IntroCandidate],
    points: Mapping[str, np.ndarray],
    min_file_start_s: float,
    end_s: float | None = None,
) -> bool:
    """Whether a block of pieces passes the guards that don't decode: not shorter than ``min_file_start_s`` at the
    file's start (``FILE_START_S`` above), not cut by the fingerprint window (:func:`cut_by_window`) and with a dense
    core where one is needed, judged over every piece's partners. ``end_s`` judges the block as if it ended there."""
    segment = _block_segment(pieces)
    if end_s is not None:
        segment = segment._replace(end_s=end_s)
    if _opens_like_a_logo(segment.start_s, segment.end_s, min_file_start_s):
        return False
    if cut_by_window(segment, points[target]):
        return False
    if needs_dense_core(segment):
        whole = IntroCandidate(segment, tuple(h for p in pieces for h in p.members))
        return dense_core_s(target, whole, points) >= MIN_DENSE_CORE_S
    return True


def _passes_end_picture(pieces: Sequence[IntroCandidate], end_picture_passes: Callable[[IntroCandidate], bool]) -> bool:
    """Whether a block's end picture is the same in its partners (asked only of an early block, with the last piece's
    partners, at the block's end); it decodes, so it is asked last."""
    segment = _block_segment(pieces)
    return not end_picture.is_early(segment.start_s) or end_picture_passes(IntroCandidate(segment, pieces[-1].members))


def _cut_at_card(
    target: str,
    pieces: Sequence[IntroCandidate],
    points: Mapping[str, np.ndarray],
    min_file_start_s: float,
    end_picture_passes: Callable[[IntroCandidate], bool],
    card_end_s: Callable[[IntroCandidate], float | None],
) -> IntroSegment | None:
    """An early block whose end picture differs, up to the last card its partners share: music that runs on past the
    title card into the show ends over whatever each episode shows there. None without such a card, or when what is
    left fails the guards."""
    segment = _block_segment(pieces)
    if _passes_end_picture(pieces, end_picture_passes):
        return None
    end_s = card_end_s(IntroCandidate(segment, pieces[-1].members))
    if end_s is None or not _passes_stretch_guards(target, pieces, points, min_file_start_s, end_s):
        return None
    return segment._replace(end_s=end_s)


def guarded_pick(
    target: str,
    files: Sequence[str],
    points: Mapping[str, np.ndarray],
    runs_between: Callable[[str, str], list[Run]],
    *,
    end_picture_passes: Callable[[IntroCandidate], bool],
    card_end_s: Callable[[IntroCandidate], float | None] | None = None,
) -> IntroSegment | None:
    """The best ranked of the v3 matcher's clusters for one episode, with the pieces of its opening, that passes the
    guards (before the silence guard).

    The clusters are walked in the matcher's ranking order (:func:`matcher.intro_candidates`): the walk ends, with no
    intro, at the first cluster without the quorum, of the season or of its own opening
    (:func:`matcher.meets_opening_quorum`). Each cluster is first joined with the clusters that follow it here and in
    the partners (:func:`_assemble`: the pieces of an opening split by a stretch that differs between episodes, such as
    the couch gag of The Simpsons, or Blade Runner 2099 S01E02's), and the block is judged as one by the guards (too
    short at the file's start, no dense core where one is needed, an early one whose end picture differs, or one cut by
    the fingerprint window); one that fails is passed over. The anchor rule: a block that fails only the end picture,
    but whose anchor cluster passes every guard alone, is taken whole (Star Trek: TNG S01E01's first piece starts at
    0.7 s on a picture that differs, and the second piece passes alone).

    A pick starting in the first 2 s gives way to the best later cluster that floats (:func:`matcher.floats`), has the
    quorum and, assembled, passes the guards (with no anchor rule): a stretch at the very start of every file, found as
    widely as the title sequence that follows the cold open, is a bumper put before each episode (Star Trek: Strange
    New Worlds S04's "Star Trek 60", 0-28 s, found by 9 of 9 others against the title sequence's 7). The later block is
    assembled from the clusters after the pick only, so it never joins back into the pick.

    Where the walk finds nothing, it is done again letting through a stretch of ``MIN_SHORT_OPENING_S`` or more at the
    file's start, so a short one never hides an intro later in the episode.

    With ``card_end_s`` the blocks are cut at their last shared card instead (:func:`_cut_at_card`): for an episode
    whose blocks all fail the end picture.

    Args:
        target: The episode (one of ``files``).
        files: The group, in matching order.
        points: Fingerprint per file (``target``'s and every other file's of ``files``).
        runs_between: Runs for ``(earlier, later)`` (:func:`season_pair_runs`, cached).
        end_picture_passes: The end-picture check of a block starting in the first 30 s (:class:`_EndPictures`).
        card_end_s: Where the last card such a block shares with its partners ends (:meth:`_EndPictures.card_end_s`);
            None cuts none.

    Returns:
        The block's segment with its support, or None.
    """
    for min_file_start_s in (MIN_FILE_START_LENGTH_S, MIN_SHORT_OPENING_S):
        segment = _walk(target, files, points, runs_between, end_picture_passes, min_file_start_s, card_end_s)
        if segment is not None:
            return segment
    return None


def _walk(
    target: str,
    files: Sequence[str],
    points: Mapping[str, np.ndarray],
    runs_between: Callable[[str, str], list[Run]],
    end_picture_passes: Callable[[IntroCandidate], bool],
    min_file_start_s: float,
    card_end_s: Callable[[IntroCandidate], float | None] | None,
) -> IntroSegment | None:
    """:func:`guarded_pick`'s walk over the clusters, with one shortest length at the file's start. With
    ``card_end_s``, the first block that can be cut is taken."""
    others = len(files) - 1
    candidates = list(dict.fromkeys(intro_candidates(file_hits(target, files, runs_between))))
    memo: dict = {}

    def has_quorum(candidate: IntroCandidate) -> bool:
        return meets_quorum(candidate.segment.support, others) or meets_opening_quorum(
            target, candidate, files, runs_between, season_and_episode, memo
        )

    def passes(pieces: Sequence[IntroCandidate]) -> bool:
        return _passes_stretch_guards(target, pieces, points, min_file_start_s) and _passes_end_picture(
            pieces, end_picture_passes
        )

    for candidate in candidates:
        if not has_quorum(candidate):
            return None
        pieces = _assemble(candidate, candidates, has_quorum)
        if card_end_s is not None:
            cut = _cut_at_card(target, pieces, points, min_file_start_s, end_picture_passes, card_end_s)
            if cut is not None:
                return cut
        elif _passes_stretch_guards(target, pieces, points, min_file_start_s) and (
            _passes_end_picture(pieces, end_picture_passes) or (len(pieces) > 1 and passes([candidate]))
        ):
            break
    else:
        return None
    segment = _block_segment(pieces)
    if segment.start_s < FILE_START_S:
        after = [c for c in candidates if c.segment.start_s >= segment.end_s]
        for later in after:
            if floats(later) and has_quorum(later):
                later_pieces = _assemble(later, after, has_quorum)
                if passes(later_pieces):
                    return _block_segment(later_pieces)
    return segment


class OpeningPiece(NamedTuple):
    """A stretch of an opening's sound that other episodes share: where the opening starts, the stretch itself, how many
    of them end one there, and whether one episode shares both it and the opening's start."""

    start_s: float
    piece_start_s: float
    end_s: float
    support: int = 1
    start_shared_too: bool = True


def _head(points: np.ndarray) -> np.ndarray:
    return points[: round(OPENING_HEAD_S / POINT_S)]


def _runs_from_heads(own: np.ndarray, own_head: np.ndarray, other: np.ndarray, least_s: float) -> list[Run]:
    """The runs of ``own_head`` and another episode's head, to where their sound stops being alike when a head cuts them
    off (The Pacific's titles last 155 s). One longer than any intro is another copy of the episode, and left out."""
    runs, longest = [], round(MAX_INTRO_MS / 1000 / POINT_S)
    for run in pair_runs(own_head, _head(other), least_s):
        if max(run.a_end_s - len(own_head) * POINT_S, run.b_end_s - OPENING_HEAD_S) > -PIECE_END_TOLERANCE_S:
            a, b = (own[round(run.a_start_s / POINT_S) :], other[round(run.b_start_s / POINT_S) :])
            n = min(len(a), len(b), longest)
            alike = np.flatnonzero(popcount32(a[:n] ^ b[:n]) <= MAX_BIT_DIFF)
            breaks = np.flatnonzero(np.diff(alike) > GAP_PTS)
            last = int(alike[breaks[0]] if len(breaks) else alike[-1])
            if last >= longest - GAP_PTS:
                continue
            run = run._replace(a_end_s=run.a_start_s + last * POINT_S, b_end_s=run.b_start_s + last * POINT_S)
        runs.append(run)
    return runs


def _shares_opening(run: Run, opening: IntroSegment) -> bool:
    shared_s = min(run.a_end_s, opening.end_s) - max(run.a_start_s, opening.start_s)
    return shared_s >= SAME_OPENING_SHARE * (opening.end_s - opening.start_s)


def _parts_shared(own: np.ndarray, opening: IntroSegment, other: np.ndarray) -> tuple[Run | None, Run | None]:
    """The first part of an episode's titles and the rest of them, as another file shares them (both files' heads): the
    rest follows within ``RETURN_MAX_GAP_S`` in both. None for a part the other file doesn't have."""
    runs = pair_runs(own, other, RETURN_MIN_RUN_S)
    first = next((run for run in runs if _shares_opening(run, opening)), None)
    if first is None:
        return None, None
    rest = (
        run
        for run in runs
        if 0 <= run.a_start_s - first.a_end_s <= RETURN_MAX_GAP_S
        and 0 <= run.b_start_s - first.b_end_s <= RETURN_MAX_GAP_S
        and not _mostly_silence(own, IntroSegment(run.a_start_s, run.a_end_s, 0))
    )
    return first, next(rest, None)


def titles_end_s(
    points: np.ndarray, opening: IntroSegment, other: np.ndarray, *, after_clips: bool = False
) -> float | None:
    """Where an episode's titles end, by a file of another season that opens on them too and plays more of them than
    ``opening``: straight on, or after a gap.

    The two are compared as they play, so a season released at another speed doesn't tell.

    Args:
        points: The episode's fingerprint, as it plays.
        opening: The first part of its titles, in its own seconds.
        other: The other file's fingerprint, as it plays.
        after_clips: Whether only a rest that follows at least ``MIN_CLIPS_S`` after the first part counts.

    Returns:
        The end in the episode's own seconds; None when the other file doesn't have most of the first part near its
        start, or nothing after it.
    """
    first, rest = _parts_shared(_head(points), opening, _head(other))
    if first is None or first.b_start_s > MAX_COMPLETED_START_S:
        return None
    if after_clips:
        return rest.a_end_s if rest is not None and rest.a_start_s - opening.end_s >= MIN_CLIPS_S else None
    if rest is not None:
        return rest.a_end_s
    return first.a_end_s if first.a_end_s - opening.end_s >= MIN_LONGER_S else None


def turned_down_opening(target: str, files: Sequence[str], points: Mapping[str, np.ndarray]) -> IntroSegment | None:
    """The opening of an episode season audio found no intro in, when at least two other episodes open on it too.

    Args:
        target: The episode (one of ``files``).
        files: The group.
        points: Fingerprint per file.

    Returns:
        The stretch at the file's start of ``MIN_SHORT_OPENING_S`` to ``MIN_FILE_START_LENGTH_S`` they share, with how
        many do; None when fewer than two do, or it is mostly silence.
    """
    own = _head(points[target])
    shared: dict[tuple[int, int] | None, Run] = {}
    for path in files:
        for run in pair_runs(own, _head(points[path]), MIN_SHORT_OPENING_S) if path != target else ():
            if _opens_like_a_logo(run.a_start_s, run.a_end_s):
                shared[season_and_episode(path)] = run
    shared.pop(season_and_episode(target), None)
    if len(shared) < MIN_SEASON_OPENINGS:
        return None
    start_s, end_s = (float(np.median([run[side] for run in shared.values()])) for side in (0, 1))
    opening = IntroSegment(start_s, end_s, len(shared))
    return None if _mostly_silence(points[target], opening) else opening


def opening_pieces(own: np.ndarray, others: Iterable[np.ndarray]) -> list[OpeningPiece]:
    """The pieces of an episode's opening that end where other episodes' do, the last one first.

    Too weak an answer by themselves: the show's name must be on screen during one (:func:`titles_by_name`). A
    presenter can talk over the middle of the titles, so only their first and last seconds sound alike (Top Gear's early
    seasons), or a few episodes play another cut of the titles than the rest of the season (Futurama).

    Args:
        own: The episode's fingerprint, as it plays.
        others: Those of other episodes of the show.

    Returns:
        The pieces ending at least ``MIN_SHORT_OPENING_S`` after the opening starts, within ``PIECE_END_TOLERANCE_S`` of
        where ``MIN_SEASON_OPENINGS`` of the others end one.
    """
    others = list(others)
    return _ending_alike(own, [_pieces_shared(own, other) for other in others]) or _ending_alike(
        own, _pieces_after_a_shared_start(own, others)
    )


def _ending_alike(own: np.ndarray, shared: Sequence[Sequence[OpeningPiece]]) -> list[OpeningPiece]:
    """The pieces that ``MIN_SEASON_OPENINGS`` episodes end alike, of those each other episode shares; the last
    first."""

    def support(end_s: float) -> int:
        return sum(any(abs(end_s - p.end_s) <= PIECE_END_TOLERANCE_S for p in pieces) for pieces in shared)

    found = {
        piece._replace(support=others)
        for pieces in shared
        for piece in pieces
        if piece.end_s - piece.start_s >= MIN_SHORT_OPENING_S
        and (others := support(piece.end_s)) >= MIN_SEASON_OPENINGS
        and not _mostly_silence(own, IntroSegment(piece.start_s, piece.end_s, 0))
    }
    return sorted(found, key=lambda piece: (-piece.end_s, piece))


def _pieces_after_a_shared_start(own: np.ndarray, others: Sequence[np.ndarray]) -> list[list[OpeningPiece]]:
    """The later pieces of an opening whose first moments ``MIN_SEASON_OPENINGS`` episodes share, whichever episodes
    share the pieces: each other episode's, at about the same time in both files (from their heads)."""
    runs = [_runs_from_heads(own, _head(own), other, PIECE_START_MIN_RUN_S) for other in others]
    starts = [
        next((run for run in of_one if max(run.a_start_s, run.b_start_s) < FILE_START_S), None) for of_one in runs
    ]
    known = [run for run in starts if run is not None]
    if len(known) < MIN_SEASON_OPENINGS:
        return []
    start_s = min(run.a_start_s for run in known)
    start_ends_s = sorted((run.a_end_s for run in known), reverse=True)[MIN_SEASON_OPENINGS - 1]
    return [
        [
            OpeningPiece(start_s, run.a_start_s, run.a_end_s, start_shared_too=False)
            for run in of_one
            if 0 < run.a_start_s - start_ends_s <= RETURN_MAX_GAP_S
            and run.a_end_s - run.a_start_s >= PIECE_MIN_RUN_S
            and abs(run.a_start_s - run.b_start_s) <= PIECE_MAX_END_SHIFT_S
        ]
        for of_one in runs
    ]


def _pieces_shared(own: np.ndarray, other: np.ndarray) -> list[OpeningPiece]:
    """The stretches of one opening two episodes share (from their heads): the first, and those that follow it the same
    distance on in both, each within ``RETURN_MAX_GAP_S`` of the one before."""
    runs = sorted(_runs_from_heads(own, _head(own), other, PIECE_MIN_RUN_S), key=lambda run: run.a_start_s)
    first = next((run for run in runs if max(run.a_start_s, run.b_start_s) < MAX_NAMED_START_S), None)
    if first is None:
        return []
    pieces = [OpeningPiece(first.a_start_s, first.a_start_s, first.a_end_s)]
    for run in runs:
        moved = abs((run.a_start_s - run.b_start_s) - (first.a_start_s - first.b_start_s))
        if 0 < run.a_start_s - pieces[-1].end_s <= RETURN_MAX_GAP_S and moved <= PIECE_MAX_SHIFT_CHANGE_S:
            pieces.append(OpeningPiece(first.a_start_s, run.a_start_s, run.a_end_s))
    return pieces


class SeasonTitles(NamedTuple):
    """Where an episode plays the first moments of its season's titles, and where the others that open on them end
    theirs, on this episode's clock."""

    start_s: float
    ends_s: list[list[float]]


def season_titles(
    own: np.ndarray, siblings: Sequence[np.ndarray], others: Sequence[np.ndarray] = ()
) -> SeasonTitles | None:
    """Where the titles of an episode start and could end, by the season's other episodes that open on them.

    Args:
        own: The episode's fingerprint, as it plays.
        siblings: Those of the season's other episodes.
        others: Those of other seasons' episodes, the nearest first. They can end theirs as the siblings do too, but
            each sibling is compared with ``MAX_GROUP_EPISODES`` at most.

    Returns:
        The place most of them agree on, with the ends of each that has some (:func:`opening_pieces`); None when fewer
        than ``MIN_SEASON_OPENINGS`` do (``MIN_OPENINGS_AFTER_A_SCENE`` where it isn't the file's start) or have one.
    """
    own, heads = own[: round(LATER_TITLES_WITHIN_S / POINT_S)], [_head(sibling) for sibling in siblings]
    moments = round((FILE_START_S + FIRST_MOMENTS_S) / POINT_S)
    starts = [
        (run.a_start_s - run.b_start_s, n)
        for n, head in enumerate(heads)
        for run in pair_runs(own, head[:moments], PIECE_START_MIN_RUN_S)
        if run.b_start_s < FILE_START_S
    ]
    agree = [{n for other_s, n in starts if abs(other_s - at_s) <= PIECE_START_TOLERANCE_S} for at_s, _n in starts]
    places = [
        (len(alike), -max(0.0, at_s), alike)
        for (at_s, _n), alike in zip(starts, agree, strict=True)
        if len(alike) >= (MIN_SEASON_OPENINGS if at_s < FILE_START_S else MIN_OPENINGS_AFTER_A_SCENE)
    ]
    if not places:
        return None
    _count, minus_start_s, alike = max(places, key=lambda place: place[:2])
    pieces = [
        opening_pieces(siblings[n], [*siblings[:n], *siblings[n + 1 :], *others][:MAX_GROUP_EPISODES])
        for n in sorted(alike)[:MAX_SIBLINGS_ASKED]
    ]
    ends_s = [[piece.end_s - minus_start_s for piece in found if piece.start_s < FILE_START_S] for found in pieces]
    ends_s = [of_one for of_one in ends_s if of_one]
    return SeasonTitles(-minus_start_s, ends_s) if len(ends_s) >= MIN_SEASON_OPENINGS else None


def titles_ending_as_the_seasons(titles: SeasonTitles, shown: title_text.NameShown) -> IntroSegment | None:
    """The titles of an episode that shares little more than their first moments with its season: up to the last moment
    the show's name is on screen near where ``MIN_SEASON_OPENINGS`` of the others end theirs.

    Args:
        titles: :func:`season_titles`'.
        shown: When the name is on screen.

    Returns:
        The titles; None when the name isn't on screen there.
    """
    for at_s in sorted((*shown.alone, *shown.beside_others), reverse=True):
        support = sum(any(abs(end_s - at_s) <= SEASON_END_TOLERANCE_S for end_s in ends) for ends in titles.ends_s)
        if support >= MIN_SEASON_OPENINGS:
            return IntroSegment(titles.start_s, at_s + 1 / title_text.FPS, support)
    return None


def titles_after_a_scene(own: np.ndarray, others: Iterable[np.ndarray]) -> list[OpeningPiece]:
    """The stretches later in an episode that other episodes play near their start, those most of them play first.

    Too weak an answer by themselves, as :func:`opening_pieces`: a logo or a music bed is played like that too.

    Args:
        own: The episode's fingerprint, as it plays.
        others: Those of other episodes of the show.

    Returns:
        Up to ``MAX_LATER_TITLES_READ`` stretches that at least ``MIN_SEASON_OPENINGS`` of the others end alike, from
        where that many of them start it.
    """
    first = own[: round(LATER_TITLES_WITHIN_S / POINT_S)]
    played = [
        [r for r in _runs_from_heads(own, first, other, LATER_TITLES_MIN_RUN_S) if r.a_start_s >= FILE_START_S]
        for other in others
    ]
    found: list[OpeningPiece] = []
    for end_s in {run.a_end_s for runs in played for run in runs}:
        starts = sorted(
            min(alike)
            for runs in played
            if (alike := [run.a_start_s for run in runs if abs(run.a_end_s - end_s) <= PIECE_END_TOLERANCE_S])
        )
        if len(starts) >= MIN_SEASON_OPENINGS:
            start_s = starts[MIN_SEASON_OPENINGS - 1]
            if end_s > start_s and not _mostly_silence(own, IntroSegment(start_s, end_s, 0)):
                found.append(OpeningPiece(start_s, start_s, end_s, len(starts), start_shared_too=False))
    best: list[OpeningPiece] = []
    for piece in sorted(found, key=lambda piece: (-piece.support, piece)):
        if all(piece.start_s >= other.end_s or piece.end_s <= other.start_s for other in best):
            best.append(piece)
    return best[:MAX_LATER_TITLES_READ]


def titles_by_name(pieces: Sequence[OpeningPiece], shown: title_text.NameShown) -> IntroSegment | None:
    """The titles, by the last of an opening's pieces with the show's name on screen. Other words may stand beside it
    (a channel's logo) after a stretch the episodes don't share, which no promo or recap card has within it; but not
    where no episode shares both ends (a "previously on" card after a rating card).

    Args:
        pieces: :func:`opening_pieces`', or one of :func:`titles_after_a_scene`'s.
        shown: When the name is on screen (:func:`title_text.look_for_name`).

    Returns:
        From the opening's start to that piece's end; None when the name is on screen during none.
    """
    for piece in pieces:
        first_s, last_s = piece.piece_start_s - PIECE_NAME_BEFORE_S, piece.end_s + title_text.PAST_END_S
        after_a_gap = piece.start_shared_too and piece.piece_start_s > piece.start_s
        if any(first_s <= at_s <= last_s for at_s in (*shown.alone, *(shown.beside_others if after_a_gap else ()))):
            return IntroSegment(piece.start_s, piece.end_s, piece.support)
    return None


def season_and_episode(path: str) -> tuple[int, int] | None:
    """The season and episode number in a file's name, or None when it names no single episode."""
    video = _folder_video(path)
    return None if video.season is None or video.episode is None else (video.season, video.episode)


def season_intro(
    target: str,
    files: Sequence[str],
    points: Mapping[str, np.ndarray],
    runs_between: Callable[[str, str], list[Run]],
    *,
    end_picture_passes: Callable[[IntroCandidate], bool],
    card_end_s: Callable[[IntroCandidate], float | None] | None = None,
) -> IntroSegment | None:
    """One episode's intro from its group: :func:`guarded_pick`, unless it is mostly silence. Where that gives none, an
    early block that failed only its end picture is taken up to the last card it shares.

    Args:
        target: The episode (one of ``files``).
        files: The group, in matching order.
        points: Fingerprint per file (``target``'s and every other file's of ``files``).
        runs_between: Runs for ``(earlier, later)`` (:func:`season_pair_runs`, cached).
        end_picture_passes: The end-picture check of a cluster starting in the first 30 s (:class:`_EndPictures`).
        card_end_s: As :func:`guarded_pick`; None never cuts a block.

    Returns:
        The intro with its support, or None.
    """
    for cut_at in (None, card_end_s) if card_end_s is not None else (None,):
        segment = guarded_pick(
            target, files, points, runs_between, end_picture_passes=end_picture_passes, card_end_s=cut_at
        )
        if segment is not None and not _mostly_silence(points[target], segment):
            return segment
    return None


@dataclass(frozen=True)
class SeasonClock:
    """The speed a season group is matched at, and the retime factor of each file that plays at another speed.

    A 25 fps release of a film-rate show plays 4.3 % fast, pitch raised with it, and its opening fingerprints like
    nothing a film-rate release of the same show plays (Bones season 5: 0 of 85 such pairs matched, against 85 of 85
    with the 25 fps audio slowed to film speed). A group whose files play at two speeds is matched at the speed most of
    them play at (``speed.match_speed``); each file at the other frame rate whose audio says it plays at the other speed
    (:func:`clock_by_audio`) is matched on its audio retimed to it, and what it matches is read back at its own speed
    (``factors``: its own seconds per second of the group's).

    Attributes:
        speed: The group's speed, None when nothing is retimed.
        factors: Per retimed file, its :func:`speed.retime_factor`.
    """

    speed: float | None = None
    factors: Mapping[str, float] = field(default_factory=dict)

    def pair_version(self, first: str, second: str) -> int:
        """The version a pair's runs are cached under: :data:`PAIR_RUNS_VERSION` for two files at their own speed,
        and another for each combination of the two sides' speeds (own, retimed to film, retimed to 25 fps)."""
        return _pair_version(self.side(first), self.side(second))

    def side(self, path: str) -> int:
        """The speed a file is matched at as the pair version names it: 0 as it plays, else the speed retimed to."""
        return _RETIMED_TO[cast(float, self.speed)] if path in self.factors else 0


def _pair_version(first_side: int, second_side: int) -> int:
    return PAIR_RUNS_VERSION + PAIR_VERSION_STEP * (3 * first_side + second_side)


def season_clock(speeds: Mapping[str, float | None]) -> SeasonClock:
    """The clock a season group is matched with.

    Args:
        speeds: Each file's :func:`speed.playback_speed` (None: unknown, matched as it plays).

    Returns:
        The group's speed and the files to retime; no speed and nothing to retime for a group at one speed.
    """
    group_speed = match_speed(speeds.values())
    factors = {path: factor for path, own in speeds.items() if (factor := retime_factor(own, group_speed)) is not None}
    return SeasonClock(group_speed, factors)


def clock_by_audio(
    clock: SeasonClock, references: Sequence[str], heard: Callable[[str, bool, str], bool]
) -> SeasonClock:
    """The clock with only the files whose audio plays at the other speed retimed, told by the audio itself.

    A frame rate alone doesn't say it. A 25 fps release of a film-rate show plays its audio 4.3 % fast (Bones: slowed
    to film speed it matches the Blu-rays, as it plays nothing), but a release can change only the frame rate and keep
    the audio as it was (RuPaul's Drag Race UK S08E04: a 23.976 fps AMZN release of a 25 fps show, whose audio, sped
    up, matched nothing, and as it plays matched the 25 fps copy of the episode 897 of 900 s). So each file at the other
    frame rate is matched both ways against the files at the group's speed, and is retimed only when its retimed audio
    matches more of them than its own does; on a tie it is matched as it plays.

    Args:
        clock: :func:`season_clock`, from the files' frame rates.
        references: The files at the group's speed (as they play).
        heard: Whether a file (as it plays, or retimed: the second argument) has a run with a reference that isn't
            mostly silence (:func:`heard_in`).

    Returns:
        The clock with the files that stay as they play left out of its factors.
    """
    retimed = {}
    for path, factor in clock.factors.items():
        others = [reference for reference in references if reference != path]
        if sum(heard(path, True, r) for r in others) > sum(heard(path, False, r) for r in others):
            retimed[path] = factor
    return SeasonClock(clock.speed, retimed)


def heard_in(runs: Sequence[Run], points: np.ndarray, *, first: bool) -> bool:
    """Whether a pair's runs hold one that isn't mostly silence on one file's side: silence fingerprints to one value
    whatever the speed, so a run over it tells nothing about which speed the file plays at.

    Args:
        runs: The pair's runs.
        points: The file's points (as matched).
        first: Whether the file is the pair's first (its side of a run is ``a``).
    """
    for run in runs:
        start_s, end_s = (run.a_start_s, run.a_end_s) if first else (run.b_start_s, run.b_end_s)
        if not _mostly_silence(points, IntroSegment(start_s, end_s, 0)):
            return True
    return False


def in_own_time(segment: IntroSegment, factor: float | None) -> IntroSegment:
    """A segment matched at the group's speed in the file's own seconds (its retime factor; None: not retimed)."""
    if factor is None:
        return segment
    return IntroSegment(segment.start_s * factor, segment.end_s * factor, segment.support)


def in_own_times(candidate: IntroCandidate, target: str, factors: Mapping[str, float]) -> IntroCandidate:
    """A cluster matched at the group's speed in each file's own seconds, for the end-picture check.

    The target's stretch and hits are scaled by its factor. A partner's start is set so that its offset (its start
    minus the hit's) is exact at the stretch's end, where the pictures are compared: across the 3 s compared, a 4.3 %
    speed difference drifts 0.13 s, inside the check's half-second grid.

    Args:
        candidate: One of the target's clusters, at the group's speed.
        target: The episode.
        factors: :attr:`SeasonClock.factors`.

    Returns:
        The cluster in own seconds; the same cluster when neither the target nor a partner was retimed.
    """
    if target not in factors and not any(hit.partner in factors for hit in candidate.members):
        return candidate
    own = factors.get(target, 1.0)
    end_s = candidate.segment.end_s
    hits = []
    for hit in candidate.members:
        partner_end_s = (end_s + hit.partner_start_s - hit.start_s) * factors.get(hit.partner, 1.0)
        offset_s = partner_end_s - end_s * own
        hits.append(Hit(hit.start_s * own, hit.end_s * own, hit.partner, hit.start_s * own + offset_s))
    return IntroCandidate(in_own_time(candidate.segment, own), tuple(hits))


def _current_record(ctx: PipelineContext, path: str) -> FileRecord | None:
    rec = ctx.store.get_file(path)
    return rec if rec is not None and disk_identity(path) == (rec.size, rec.mtime_ns) else None


def _cached_points(ctx: PipelineContext, rec: FileRecord | None) -> np.ndarray | None:
    stored = cached_fingerprint(ctx.store, rec) if rec is not None else None
    return points_of(stored) if stored is not None else None


def _identity_of(rec: FileRecord, span_s: tuple[float, float] | None = None) -> FileIdentity:
    """What a fingerprint failure is remembered under: the file, or one stretch of it, whose failure says nothing about
    the rest of the file. A stretch's entry can outlive a moved or forgotten file: it is only read with the same
    identity, and is dropped a day later."""
    path = rec.canonical_path if span_s is None else f"{rec.canonical_path} {fingerprint_window(None, span_s)}"
    return FileIdentity(path, rec.size, rec.mtime_ns)


def _fingerprint_failed_lately(
    ctx: PipelineContext, member: FileRecord, span_s: tuple[float, float] | None = None
) -> bool:
    """Whether another episode's season step skips fingerprinting this member (or a stretch of it): ffmpeg failed on it
    as it is now less than a day ago (a forced re-detect tries anyway)."""
    if ctx.force:
        return False
    failed_at = ctx.store.member_fingerprint_failed_at(_identity_of(member, span_s))
    return failed_at is not None and ctx.now() - failed_at < UNREADABLE_MEMBER_RETRY


def _record_fingerprint_failure(
    ctx: PipelineContext, rec: FileRecord, span_s: tuple[float, float] | None = None
) -> None:
    if is_shutting_down():  # a stop kills ffmpeg with the app: the member isn't unreadable
        return
    now = ctx.now()
    ctx.store.record_member_fingerprint_failure(
        _identity_of(rec, span_s), now, forget_before=now - UNREADABLE_MEMBER_RETRY
    )


def _member_record(ctx: PipelineContext, path: str, *, with_frame_rate: bool = True) -> FileRecord | None:
    """A season member's record, read like its own run would read it.

    The store's record when it matches the disk and holds a duration, current chapters and (``with_frame_rate``, for
    season audio) a frame rate; otherwise the file is probed and its duration, chapters and frame rate are stored (its
    own run then reads nothing again). None for a file that changed since its record was made, or while it was probed
    (its own run reads it again), or can't be probed. A file that couldn't be probed isn't probed again for a day while
    its identity stays the same, except by a forced re-detect; one stored before frame rates were read, with current
    chapters, stays in meanwhile at an unknown speed. The season step holds only its own file's path lock, so the store
    refuses to change another file's identity (``record_member``); a sibling moved from another path gets its old row
    back first, which keeps its identity (``missing.adopt_moved``).

    Raises:
        ProbeStalledError: Earlier ffprobes are still stuck on their files, so this one wasn't read (and nothing is
            recorded against it).
    """
    identity = disk_identity(path)
    rec = ctx.store.get_file(path)
    if rec is None and identity is not None:
        rec = adopt_moved(ctx.store, path, *identity)
    if identity is None or (rec is not None and identity != (rec.size, rec.mtime_ns)):
        return None
    read = (
        rec
        if rec is not None
        and rec.duration_ms
        and ctx.store.evidence_version(rec.id, Source.CHAPTERS) == CHAPTER_RULES_VERSION
        else None
    )
    if read is not None and (not with_frame_rate or ctx.store.get_frame_rate(read.id)[0]):
        return read
    probed_as = FileIdentity(path, *identity)
    if _probe_failed_lately(ctx, probed_as):
        return read
    try:
        probe = probe_media(path, ffprobe=ctx.ffprobe)
    except ProbeStalledError:
        raise
    except ProbeError as exc:
        logger.debug("The season step skips {}: {}", os.path.basename(path), exc)
        probe = None
    if disk_identity(path) != identity:
        return None
    if probe is None or not probe.duration_ms:
        now = ctx.now()
        ctx.store.record_member_probe_failure(probed_as, now, forget_before=now - UNREADABLE_MEMBER_RETRY)
        return read
    # An unchecked length would be stored as measured, and nothing would measure it again.
    if probe.end_read_unanswered:
        return read
    return ctx.store.record_member(
        probed_as,
        duration_ms=probe.duration_ms,
        season_key=os.path.dirname(path),
        # Each member's own path decides the episode-only chapter names, exactly as its own run would:
        # a season group can hold a file whose name carries no SxxEyy, and it must not be read as one.
        chapters=chapter_candidates(probe, is_episode=ids_from_path(path).is_episode),
        chapter_version=CHAPTER_RULES_VERSION,
        frame_rate=probe.frame_rate,
    )


def _probe_failed_lately(ctx: PipelineContext, identity: FileIdentity) -> bool:
    """Whether ffprobe failed on a member with this identity less than a day ago (a forced re-detect tries anyway)."""
    failed_at = None if ctx.force else ctx.store.member_probe_failed_at(identity)
    return failed_at is not None and ctx.now() - failed_at < UNREADABLE_MEMBER_RETRY


def _intro_chapter_ms(ctx: PipelineContext, rec: FileRecord | None) -> int | None:
    return (
        intro_chapter_length_ms(ctx.store.get_evidence(rec.id), cast(int, rec.duration_ms)) if rec is not None else None
    )


def _member_intro_chapter_ms(ctx: PipelineContext, view: _SeasonView, path: str) -> int | None:
    """:func:`_intro_chapter_ms` of a season member's record as :func:`_member_record` reads it for the chapter step (no
    frame rate needed), with a member ffprobe can't be started for now counting as unread (its own run reads it).

    Read once while nothing it comes from is written: a member that needed probing is written by it, so is never
    answered from before, and a stalled probe is not remembered.
    """
    results = view.results()
    if path in results.intro_chapter_ms:
        return results.intro_chapter_ms[path]
    # Siblings checked at the same moment ask for the same members in the same order: one reads each, the others
    # wait for it and find it read.
    with view.guard(f"intro_chapter_ms:{path}"):
        results = view.results()
        if path in results.intro_chapter_ms:
            return results.intro_chapter_ms[path]
        generation = ctx.store.season_generation
        try:
            rec = _member_record(ctx, path, with_frame_rate=False)
        except ProbeStalledError as exc:
            logger.debug("The season step leaves out {} for now: {}", os.path.basename(path), exc)
            return None
        length = _intro_chapter_ms(ctx, rec)
        if ctx.store.season_generation == generation:
            results.intro_chapter_ms[path] = length
        return length


def _season_cant_say(ctx: PipelineContext, rec: FileRecord, compared: int, needed: int = MIN_SEASON_OPENINGS) -> bool:
    """Whether an earlier answer that leans on other episodes stays without their word: the one rule for every such
    answer. Fewer than ``needed`` of them can be compared now (their files or stored answers are gone), or a folder of
    the season can't be read. With that many to ask, they are asked again. A forced run keeps none
    (:func:`_intro_decided_for`).
    """
    return compared < needed or bool(_season_view(ctx, rec.canonical_path).unreadable)


def season_intro_chapter_limit(ctx: PipelineContext, canonical_path: str) -> int | None:
    """The season step for chapters: the intro-chapter limit for this episode.

    Members of this episode's group the store never saw, or saw with older chapter rules, are probed and stored, so the
    first episode checked sees its whole group whichever it is. A member changed on disk since its record counts as
    having no intro chapter until its own run reads it again.

    Args:
        ctx: The job's context.
        canonical_path: Local path of one episode.

    Returns:
        This episode's limit (None: none applies, because the episode has no intro chapter or fewer than two others
        have one). While a folder of the season can't be read, the limit this episode's last decisions used.
    """
    view = _season_view(ctx, canonical_path)
    if view.unreadable:
        rec = _current_record(ctx, canonical_path)
        return ctx.store.get_intro_chapter_limit(rec.id)[1] if rec is not None else None
    episodes = view.group().episodes
    lengths = {path: _member_intro_chapter_ms(ctx, view, path) for path in episodes}
    if lengths[canonical_path] is None:
        return None
    return intro_chapter_limit_ms([ms for path, ms in lengths.items() if path != canonical_path and ms is not None])


class SeasonOpenings(NamedTuple):
    """What the season says about a file's short opening (:func:`season_opening_ends`).

    Attributes:
        others: The ends of each other episode of the season group (:func:`season_group`) that has one, however many
            files the episode has (``DecisionContext.season_opening_ends_ms``).
        confirmed_before: This file's own, when other episodes confirmed it before and the season can't say now
            (:func:`_season_cant_say`; ``DecisionContext.confirmed_opening_ends_ms``).
    """

    others: tuple[tuple[int, ...], ...] = ()
    confirmed_before: tuple[int, ...] = ()


def season_opening_ends(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]
) -> SeasonOpenings:
    """Where the openings of the season's other episodes end that are known to be titles: IntroDB or TheIntroDB lists
    them, or they show the show's name.

    Read only for a file whose season audio found an opening, the one answer they can confirm. An episode checked
    before its season's others were counts them the next time a job checks it. An opening they confirmed before stays
    confirmed while the season can't say (:func:`_season_cant_say`).

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers.
        enabled: The sources that count.

    Returns:
        The other episodes' ends, or only this file's own when they confirmed it before and can't be asked now.
    """
    own = season_and_episode(rec.canonical_path)
    if rec.season_key is None or own is None or not rec.duration_ms:
        return SeasonOpenings()
    found = [
        resolve_end_ms(c, rec.duration_ms)
        for c in openings(evidence, rec.duration_ms)
        if c.source is Source.SEASON_AUDIO
    ]
    if not found:
        return SeasonOpenings()
    ends: dict[tuple[int, int], tuple[int, ...]] = {}
    compared: set[tuple[int, int]] = set()
    for episode, duration_ms, answers in _season_answers(ctx, rec, enabled):
        if answers:
            compared.add(episode)
        if vouched := vouched_opening_ends_ms(answers, duration_ms):
            ends[episode] = (*ends.get(episode, ()), *vouched)
    before = _intro_decided_for(ctx, rec, SEASON_CONFIRMED_REASON)
    if before is not None and _season_cant_say(ctx, rec, len(compared)):
        # The marker's end can be another agreeing source's, so season audio's own still counts within their tolerance.
        agreed = tuple(end for end in found if abs(end - before.end_ms) <= INTRO_END_TOLERANCE_MS)
        return SeasonOpenings(confirmed_before=agreed)
    return SeasonOpenings(others=tuple(ends.values()))


def _season_answers(
    ctx: PipelineContext, rec: FileRecord, enabled: Collection[str]
) -> Iterator[tuple[tuple[int, int], int, list[Candidate]]]:
    """The episode, duration and stored intro answers (of the sources that count) of each file of the season group's
    other episodes (:func:`season_group`)."""
    own, group = season_and_episode(rec.canonical_path), set(_season_view(ctx, rec.canonical_path).group().episodes)
    for folder in sorted({os.path.dirname(path) for path in group}):
        for path, duration_ms, answers in ctx.store.season_intro_answers(folder):
            episode = season_and_episode(path) if path in group else None
            if episode is not None and episode != own:
                yield episode, duration_ms, [c for c in answers if c.source.value in enabled]


def listing_shifts(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]
) -> dict[Source, int]:
    """How far off IntroDB's and TheIntroDB's times are in this season (``DecisionContext.listing_shifts_ms``).

    Read only for a file whose season audio and listing have the same titles at different times. An episode checked
    before its season's others were counts them the next time a job checks it. A listing moved before stays moved while
    season audio hears the titles at the same place and the season can't say (:func:`_season_cant_say`).

    A channel's logo or a sponsor's card that every episode plays at one place comes as far before the listed titles in
    each. So an intro under ``MIN_FILE_START_LENGTH_S`` takes episodes that play it at another time than this one.

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers.
        enabled: The sources that count.

    Returns:
        This file's own shift per source, where at least ``MIN_SEASON_OPENINGS`` other episodes have one within
        ``SAME_SHIFT_MS`` of it, or did before and can't be asked now.
    """
    if rec.season_key is None or season_and_episode(rec.canonical_path) is None or not rec.duration_ms:
        return {}
    heard, shifts = _shifts([c for c in evidence if c.source.value in enabled], rec.duration_ms)
    own = {source: shift for source, shift in shifts.items() if abs(shift) > SAME_SHIFT_MS}
    if heard is None or not own:
        return {}
    end_ms = resolve_end_ms(heard, rec.duration_ms)
    can_be_a_logo = end_ms - heard.start_ms < MIN_FILE_START_LENGTH_S * 1000
    alike: dict[Source, set[tuple[int, int]]] = {source: set() for source in own}
    compared: set[tuple[int, int]] = set()
    for episode, duration_ms, answers in _season_answers(ctx, rec, enabled):
        theirs, shifts = _shifts(answers, duration_ms)
        if theirs is None:
            continue
        compared.add(episode)
        if can_be_a_logo and abs(theirs.start_ms - heard.start_ms) <= SAME_SHIFT_MS:
            continue
        for source, shift in shifts.items():
            if source in own and abs(shift - own[source]) <= SAME_SHIFT_MS:
                alike[source].add(episode)
    moved = {source: own[source] for source, episodes in alike.items() if len(episodes) >= MIN_SEASON_OPENINGS}
    before = _intro_decided_for(ctx, rec, LISTING_MOVED_REASON)
    if (
        not moved
        and before is not None
        and max(abs(heard.start_ms - before.start_ms), abs(end_ms - before.end_ms)) <= INTRO_END_TOLERANCE_MS
        and _season_cant_say(ctx, rec, len(compared))
    ):
        return own
    return moved


def _shifts(answers: Iterable[Candidate], duration_ms: int) -> tuple[Candidate | None, dict[Source, int]]:
    """A file's intro as season audio hears it, and how much later that is than each online source timed on any release
    lists it."""
    intros = [c for c in answers if c.type is MarkerType.INTRO]
    heard = next((c for c in intros if c.source is Source.SEASON_AUDIO), None)
    if heard is None:
        return None, {}
    listed = {c.source: listing_shift_ms(c, heard, duration_ms) for c in intros if timed_on_any_release(c)}
    return heard, {source: shift for source, shift in listed.items() if shift is not None}


def copied_opening_unheard(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]
) -> bool:
    """Whether no other episode of the season has the sound of an opening only copied online times give
    (``DecisionContext.copied_opening_unheard``): the episode opens on a scene.

    While that can't be told, what the last decision found stands: the other episodes can be deleted since, or be on a
    disk that can't be read now. A forced run keeps nothing.

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers.
        enabled: The sources that count.

    Returns:
        True when the opening isn't heard in the season (:func:`_opening_heard`).
    """
    span = copied_opening([c for c in evidence if c.source.value in enabled], rec.duration_ms or 0)
    if span is None or rec.season_key is None:
        return False
    heard = _opening_heard(ctx, rec, span)
    if heard is None and not ctx.force:
        before = ctx.store.get_decisions(rec.id).get(MarkerType.INTRO)
        return before is not None and before.reason == COPIED_OPENING_REASON
    return heard is False


def _opening_heard(ctx: PipelineContext, rec: FileRecord, span: tuple[int, int]) -> bool | None:
    """Whether another episode of the season shares ``MIN_HEARD_RUN_S`` of a file's opening, wherever in its intro
    window. None when none does but fewer than ``MIN_UNHEARD_IN`` can be compared, or a disk of the season can't be
    read."""
    shared = _shared(ctx, rec, span)
    if any(runs for _, runs in shared):
        return True
    compared = {episode for episode, _ in shared}
    return None if len(compared) < MIN_UNHEARD_IN or _season_view(ctx, rec.canonical_path).unreadable else False


def _enabled_evidence(ctx: PipelineContext, rec: FileRecord) -> list[Candidate]:
    """A file's stored answers that count, as ``decide`` takes them: the enabled sources', without a server's markers
    made for an earlier file at its path (``Candidate.stale``)."""
    enabled = ctx.settings.ordered_enabled_sources()
    return [c for c in ctx.store.get_evidence(rec.id) if c.source.value in enabled and not c.stale]


def _intro_listings(rec: FileRecord, evidence: Iterable[Candidate]) -> list[Candidate]:
    """The intros online sources list for a file and its own intro chapters after 35% of it, whose times pass every
    sanity check but the one of where they start (an earlier intro chapter is in the opening's fingerprint)."""
    d = rec.duration_ms or 0
    return [
        c
        for c in evidence
        if (c.source in ONLINE_SOURCES or (c.source is Source.CHAPTERS and starts_late(c.start_ms, d)))
        and fits_anywhere(c, d)
    ]


def late_listings(rec: FileRecord, evidence: Iterable[Candidate]) -> list[Candidate]:
    """The intros online sources and a file's own chapters list after 35% of it.

    Args:
        rec: The file.
        evidence: Its stored answers of the enabled sources.

    Returns:
        Those that pass every sanity check but the one of where they start.
    """
    return [c for c in _intro_listings(rec, evidence) if starts_late(c.start_ms, rec.duration_ms or 0)]


def listed_spots(ctx: PipelineContext, rec: FileRecord) -> tuple[tuple[float, float], ...]:
    """The stretches of an episode to fingerprint on their own, where intros are listed past what its opening's
    fingerprint covers: after 35% of the file, or past its first 15 minutes.

    Args:
        ctx: The job's context.
        rec: The episode.

    Returns:
        At most ``MAX_LISTED_SPOTS``, each as its start and length in seconds; empty when nothing is listed there.
    """
    if rec.season_key is None or not rec.duration_ms or season_and_episode(rec.canonical_path) is None:
        return ()
    covered_ms = window_s(rec.duration_ms) * 1000
    spans: list[list[float]] = []
    for c in _intro_listings(rec, _enabled_evidence(ctx, rec)):
        end_ms = resolve_end_ms(c, rec.duration_ms)
        if end_ms <= covered_ms or end_ms - c.start_ms < MIN_KNOWN_TITLES_S * 1000:
            continue
        first, last = _on_the_grid(c.start_ms / 1000 - LISTED_SPOT_SLACK_S, end_ms / 1000 + LISTED_SPOT_SLACK_S)
        spans.append([max(0.0, first), min(float(rec.duration_ms // 1000), last)])
    merged: list[list[float]] = []
    for first, last in sorted(spans):
        if merged and first <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], last)
        else:
            merged.append([first, last])
    return tuple((first, last - first) for first, last in merged[:MAX_LISTED_SPOTS])


def _on_the_grid(first_s: float, last_s: float) -> tuple[float, float]:
    """A stretch to read, widened to whole multiples of ``READ_GRID_S``."""
    return READ_GRID_S * math.floor(first_s / READ_GRID_S), READ_GRID_S * math.ceil(last_s / READ_GRID_S)


def _listened_mark(ctx: PipelineContext, rec: FileRecord, view: _SeasonView) -> str:
    """What is listened to for an episode's listed intros: its own stretches and those of its season group's other
    episodes (:func:`listed_spots`); "" when it has none of its own."""
    own = listed_spots(ctx, rec)
    if not own:
        return ""
    others = [
        [path, spots]
        for path in view.group().episodes
        if path != rec.canonical_path
        and (member := _current_record(ctx, path)) is not None
        and (spots := listed_spots(ctx, member))
    ]
    return f"{zlib.crc32(json.dumps([own, others]).encode()):08x}"


def season_audio_listing_unheard(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether an intro listed after 35% of the file isn't in what season audio's stored answer listened to
    (``LocalDetectorSpec.listing_unheard``).

    Args:
        rec: The episode.
        ctx: The job's context.

    Returns:
        True when the detector's answer was made without listening there.
    """
    if not late_listings(rec, _enabled_evidence(ctx, rec)):
        return False
    view = _season_view(ctx, rec.canonical_path)
    return not view.unreadable and _stored_run(ctx, rec).listened != _listened_mark(ctx, rec, view)


def _stretch_over(ctx: PipelineContext, rec: FileRecord, span: tuple[int, int]) -> StoredFingerprint | None:
    """A stretch of the file fingerprinted on its own that covers a span (in ms), or None."""
    return next(
        (
            s
            for s in cached_stretches(ctx.store, rec)
            if s.start_s * 1000 <= span[0] and (s.start_s + s.length_s) * 1000 >= span[1]
        ),
        None,
    )


def _is_their_intro(ctx: PipelineContext, other: FileRecord, runs: Sequence[Run]) -> bool:
    """Whether another episode plays these runs where one of its stored answers, or the user, has its intro."""
    if not runs:
        return False
    alike = _longest_in_step(runs)
    start_ms, end_ms = min(r.b_start_s for r in alike) * 1000, max(r.b_end_s for r in alike) * 1000
    intros = [
        (c.start_ms, resolve_end_ms(c, other.duration_ms or 0))
        for c in _enabled_evidence(ctx, other)
        if c.type is MarkerType.INTRO
    ]
    intros += [(m.start_ms, m.end_ms) for m in ctx.store.get_locked(other.id).get(MarkerType.INTRO, ())]
    return any(min(end, end_ms) - max(start, start_ms) >= (end_ms - start_ms) / 2 for start, end in intros)


def _shared(
    ctx: PipelineContext,
    rec: FileRecord,
    span: tuple[int, int],
    paths: Sequence[str] | None = None,
    *,
    past_opening: bool = False,
    as_their_intro: bool = False,
) -> list[tuple[tuple[int, int], list[Run]]]:
    """What each of these files of other episodes (the season's when not given) shares with a stretch of this one, in
    both files' own seconds, but silence. Kept for the run in ``ctx.run_memo``: a file is decided after each source
    answers.

    Only files with a cached fingerprint that can play at this file's speed are compared; an episode with several files
    comes once for each. With ``past_opening`` the stretch lies past this file's opening fingerprint: the stretch of it
    fingerprinted there is compared, with the other files' openings and their own stretches, and each file counts with
    the one of them that shares the most. With ``as_their_intro`` a file that doesn't play it as its own intro
    (:func:`_is_their_intro`) shares nothing."""
    own, points = season_and_episode(rec.canonical_path), _cached_points(ctx, rec)
    if own is None or points is None:
        return []
    stretch = _stretch_over(ctx, rec, span) if past_opening else None
    base_s = 0.0
    if stretch is not None:
        base_s, points = stretch.start_s, points_of(stretch)
    start_s = span[0] / 1000
    sound = points[round((start_s - base_s) / POINT_S) : round((span[1] / 1000 - base_s) / POINT_S)]
    speed = playback_speed(ctx.store.get_frame_rate(rec.id)[1])

    def runs_with(path: str) -> tuple[FileRecord, list[Run]] | None:
        member = _current_record(ctx, path)
        if member is None or not play_alike(playback_speed(ctx.store.get_frame_rate(member.id)[1]), speed):
            return None
        other = _cached_points(ctx, member)
        if other is None:
            return None
        sounds = [(0.0, other)]
        if stretch is not None:
            sounds += [(s.start_s, points_of(s)) for s in cached_stretches(ctx.store, member)]
        # One per sound: the opening and a stretch can overlap, and the same sound mustn't count twice.
        return member, max(
            (runs_in(start, theirs) for start, theirs in sounds),
            key=lambda runs: sum(r.a_end_s - r.a_start_s for r in _longest_in_step(runs)),
        )

    def runs_in(their_start_s: float, theirs: np.ndarray) -> list[Run]:
        runs = [r for r in pair_runs(sound, theirs, MIN_HEARD_RUN_S) if heard_in([r], sound, first=True)]
        return [
            Run(
                r.a_start_s + start_s,
                r.a_end_s + start_s,
                r.b_start_s + their_start_s,
                r.b_end_s + their_start_s,
            )
            for r in runs
        ]

    key = f"shared {span}" if stretch is None else f"shared past the opening {span}"
    # Each file's record stays beside its runs: its row can be moved or removed while the run lasts.
    memo: dict[str, tuple[FileRecord, list[Run]] | None] = ctx.run_memo(rec.canonical_path).setdefault(key, {})
    shared = []
    for path in _season_view(ctx, rec.canonical_path).group().episodes if paths is None else paths:
        episode = season_and_episode(path)
        if episode is None or episode == own:
            continue
        if path not in memo:
            memo[path] = runs_with(path)
        if (compared := memo[path]) is not None:
            member, runs = compared
            counts = not as_their_intro or _is_their_intro(ctx, member, runs)
            shared.append((episode, runs if counts else []))
    return shared


def listed_opening_heard(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]
) -> Candidate | None:
    """The part of a file's IntroDB or TheIntroDB opening that the season's other episodes play too
    (``DecisionContext.heard_opening``), for a file season audio found no intro in.

    Season audio answers for a season on its own, so it wants half of it to share a stretch. With people listing the
    opening too, two episodes that share most of it are enough, wherever they play it: a release can open on a logo the
    others lack (Bob's Burgers S03E01: 6 s of Fox's), and titles can follow a scene. A listing copied from another
    episode over a scene shares nothing with any. An opening they confirmed before stays while the season can't say
    (:func:`_season_cant_say`).

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers.
        enabled: The sources that count.

    Returns:
        Season audio's answer for the opening, ending where the shared sound does; None when they don't play it.
    """
    answers = [c for c in evidence if c.source.value in enabled]
    ends = [end for end in listed_opening_ends_ms(answers, rec.duration_ms or 0) if end <= MAX_LISTED_OPENING_MS]
    if not ends or rec.season_key is None:
        return None
    before = _intro_decided_for(ctx, rec, HEARD_OPENING_REASON)
    if before is not None and not any(
        -INTRO_END_TOLERANCE_MS <= end - before.end_ms <= LISTED_PAST_OPENING_MS for end in ends
    ):
        before = None
    heard: dict[tuple[int, int], float] = {}
    compared: set[tuple[int, int]] = set()
    for episode, runs in _shared(ctx, rec, (0, max(ends))):
        compared.add(episode)
        if sum(r.a_end_s - r.a_start_s for r in runs) >= SAME_OPENING_SHARE * max(ends) / 1000:
            heard[episode] = max(heard.get(episode, 0.0), *(r.a_end_s for r in runs))
    if len(heard) >= MIN_SEASON_OPENINGS:
        end_ms = round(float(np.median(list(heard.values()))) * 1000)
        if before is None or abs(end_ms - before.end_ms) >= KEEP_STORED_TIMES_MS:
            return Candidate(MarkerType.INTRO, 0, end_ms, Source.SEASON_AUDIO)
    elif before is None or not _season_cant_say(ctx, rec, len(compared)):
        return None
    return Candidate(MarkerType.INTRO, before.start_ms, before.end_ms, Source.SEASON_AUDIO)


def _short_opening(rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]) -> tuple[int, int] | None:
    """Season audio's opening of a file that is too short to count on its own word."""
    duration_ms = rec.duration_ms or 0
    for c in openings(evidence, duration_ms):
        if c.source is Source.SEASON_AUDIO and c.source.value in enabled and is_short_opening(c, duration_ms):
            return c.start_ms, resolve_end_ms(c, duration_ms)
    return None


def opening_plays_later(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]
) -> bool:
    """Whether at least two other episodes of the show play season audio's short opening of this file after a scene of
    their own (``DecisionContext.opening_plays_later``). The other seasons are asked when the file's own doesn't tell:
    every episode of a season can open on the titles (Mayday's first two; most of the third play them after a scene).

    One isn't enough: a first episode can open on a promo or a recap, with the network's logo after it. An opening they
    confirmed before stays while the season can't say (:func:`_season_cant_say`).

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers.
        enabled: The sources that count.

    Returns:
        True when they do.
    """
    span = _short_opening(rec, evidence, enabled)
    if span is None or rec.season_key is None:
        return False
    least_s = SAME_OPENING_SHARE * (span[1] - span[0]) / 1000

    compared: set[tuple[int, int]] = set()

    def playing_it_later(paths: Sequence[str] | None = None) -> set[tuple[int, int]]:
        shared = _shared(ctx, rec, span, paths)
        compared.update(episode for episode, _runs in shared)
        return {
            episode
            for episode, runs in shared
            if any(
                r.b_start_s - r.a_start_s >= MIN_OPENING_SCENE_S and r.a_end_s - r.a_start_s >= least_s for r in runs
            )
        }

    later = playing_it_later()
    for files in _season_view(ctx, rec.canonical_path).other_seasons()[:MAX_OTHER_SEASONS]:
        if len(later) >= MIN_SEASON_OPENINGS:
            break
        if playing_it_later(_sample(files)):
            later |= playing_it_later(files)
    if len(later) >= MIN_SEASON_OPENINGS:
        return True
    before = _intro_decided_for(ctx, rec, PLAYS_LATER_REASON)
    return (
        before is not None
        and abs(span[1] - before.end_ms) <= INTRO_END_TOLERANCE_MS
        and _season_cant_say(ctx, rec, len(compared))
    )


def _tells_others(marker: Marker, told_by_others: bool) -> bool:
    """Whether an episode's intro can tell another's (:func:`known_titles`).

    One a user set or two sources agree on does, as does an intro chapter. Season audio's own word, a server's agreeing
    or not, does from ``MIN_FILE_START_LENGTH_S`` on, or after a scene (Mayday's third season, for its first two): a
    shorter stretch every episode opens on can be a logo. An intro told by other episodes or carried over from a
    replaced file doesn't, or one wrong answer could go through a whole show.
    """
    if marker.locked:
        return True
    if is_carried_over(marker) or told_by_others:
        return False
    if (
        marker.start_ms >= MIN_OPENING_SCENE_S * 1000
        or marker.end_ms - marker.start_ms >= MIN_FILE_START_LENGTH_S * 1000
    ):
        return True
    return not _HEARD_ONLY.issuperset(marker.decided_by)


def _intros_known(ctx: PipelineContext, rec: FileRecord) -> Iterator[tuple[tuple[int, int], str, Marker]]:
    """The files of the show's other episodes whose intro can tell this one's, with their episode: the season's, the
    nearest first, then the other seasons'. All of the season, and not the group its sound is compared in: the titles
    can change partway through a long one (Pokémon)."""
    own = cast(tuple[int, int], season_and_episode(rec.canonical_path))
    view = _season_view(ctx, rec.canonical_path)
    season = tuple(_same_season(_folder_video(rec.canonical_path), view.videos))
    for files in (season, *view.other_seasons()):
        found = {
            path: marker
            for folder in dict.fromkeys(os.path.dirname(path) for path in files)
            for path, marker, told_by_others in ctx.store.season_intros(folder)
            if _tells_others(marker, told_by_others)
        }
        numbered = [(episode, path) for path in files if path in found and (episode := season_and_episode(path))]
        for episode, path in sorted(numbered, key=lambda e: (abs(e[0][1] - own[1]), e)):
            if episode != own:
                yield episode, path, found[path]


def known_titles(ctx: PipelineContext, rec: FileRecord) -> Candidate | None:
    """The titles of an episode no other rule finds an intro in, as at least two other episodes of the show have them as
    theirs: this one plays the same sound in its first 10 minutes. Where only those episodes have their titles listed,
    in chapters, or at a place their season shares, nothing in this file tells them.

    An intro told this way before stays while they can't say (:func:`_season_cant_say`), or one of them still has it.
    It goes when theirs were corrected. A forced run only counts what they tell now.

    Args:
        ctx: The job's context.
        rec: The file.

    Returns:
        Season audio's answer: from where two of them start to share its sound, to where the most of them end alike.
        None when they don't, or the file has no fingerprint yet.
    """
    if rec.season_key is None or season_and_episode(rec.canonical_path) is None:
        return None
    compared, heard = _known_titles_heard(ctx, rec)[:2]
    return _told_by_others(ctx, rec, KNOWN_TITLES_REASON, _where_two_agree(heard), compared, heard)


def _told_by_others(
    ctx: PipelineContext,
    rec: FileRecord,
    reason: str,
    told: tuple[int, int] | None,
    compared: int,
    found: Sequence[tuple[float, float]],
) -> Candidate | None:
    """What other episodes tell of an episode's titles now, or told before (:func:`known_titles` says when that stays).

    Args:
        ctx: The job's context.
        rec: The file.
        reason: What the decision of an intro told this way starts with.
        told: The titles they tell now, in ms.
        compared: How many of them were compared.
        found: Where each of them has its titles in this file, in seconds.
    """
    before = _intro_decided_for(ctx, rec, reason)
    if told is not None:
        start_ms, end_ms = told
        moved = before is None or max(abs(start_ms - before.start_ms), abs(end_ms - before.end_ms))
        if before is None or moved >= KEEP_STORED_TIMES_MS:
            return Candidate(MarkerType.INTRO, start_ms, end_ms, Source.SEASON_AUDIO, shows_name=True)
    elif before is None or (
        not _season_cant_say(ctx, rec, compared)
        and all(abs(end_s * 1000 - before.end_ms) > INTRO_END_TOLERANCE_MS for _start_s, end_s in found)
    ):
        return None
    return Candidate(MarkerType.INTRO, before.start_ms, before.end_ms, Source.SEASON_AUDIO, shows_name=True)


def _season_intros(ctx: PipelineContext, rec: FileRecord) -> list[tuple[str, Marker]]:
    """The intros of the season's other episodes nearest to this one, one file for each, that can tell its titles by
    their pictures. None when fewer than ``MIN_SEASON_OPENINGS`` have one."""
    own = season_and_episode(rec.canonical_path)
    if rec.season_key is None or own is None:
        return []
    found: dict[tuple[int, int], tuple[str, Marker]] = {}
    for episode, path, intro in _intros_known(ctx, rec):
        if episode[0] != own[0] or len(found) == MAX_PICTURED_EPISODES:
            break
        if MIN_KNOWN_TITLES_S * 1000 <= intro.end_ms - intro.start_ms <= MAX_INTRO_MS:
            found.setdefault(episode, (path, intro))
    return list(found.values()) if len(found) >= MIN_SEASON_OPENINGS else []


def _stored_pictures(ctx: PipelineContext, rec: FileRecord, window: str) -> tuple[float, float, np.ndarray] | None:
    """A file's stored pictures: where they start, how long they last, and the pictures (``title_pictures.hashes``)."""
    stored = ctx.store.get_fingerprint(rec.id, window, algorithm=title_pictures.VERSION)
    return None if stored is None else (stored.start_s, stored.length_s, np.frombuffer(stored.points, dtype="<u8"))


def _intro_pictures(ctx: PipelineContext, rec: FileRecord, intro: Marker) -> np.ndarray | None:
    """The stored pictures of a file's intro, None when they are of other times or weren't read."""
    stored = _stored_pictures(ctx, rec, _INTRO_PICTURES)
    if stored is None or (round(stored[0] * 1000), round((stored[0] + stored[1]) * 1000)) != (
        intro.start_ms,
        intro.end_ms,
    ):
        return None
    return stored[2]


class _Pictured(NamedTuple):
    """The season's other intros compared with an episode's pictures: how many were, and where it shows each."""

    compared: int
    shown: list[title_pictures.Shown]

    def told(self) -> tuple[int, int] | None:
        """The titles, in ms: where two of them agree, or the one it shows nearly all of. None when none tells."""
        if (agreed := _where_two_agree([at[:2] for at in self.shown])) is not None:
            return agreed
        alone = [
            at
            for at in self.shown
            if at.share >= title_pictures.ALONE_SHARE and at.shown_s >= title_pictures.ALONE_SHOWN_S
        ]
        best = max(alone, key=lambda at: at.shown_s, default=None)
        return None if best is None else (round(best.start_s * 1000), round(best.end_s * 1000))


def _compared_by_pictures(
    ctx: PipelineContext, rec: FileRecord, intros: Iterable[tuple[str, Marker]] | None = None
) -> _Pictured:
    """Where an episode shows the pictures of the season's other intros, as far as both were read."""
    if (own := _stored_pictures(ctx, rec, _OPENING_PICTURES)) is None:
        return _Pictured(0, [])
    compared, shown = 0, []
    for path, intro in _season_intros(ctx, rec) if intros is None else intros:
        other = _current_record(ctx, path)
        if other is None or (pictures := _intro_pictures(ctx, other, intro)) is None:
            continue
        compared += 1
        if (at := title_pictures.titles_shown(own[2], pictures)) is not None:
            at = at._replace(start_s=at.start_s + own[0], end_s=at.end_s + own[0])
            if not _opens_like_a_logo(at.start_s, at.end_s) and at.end_s - at.start_s >= MIN_KNOWN_TITLES_S:
                shown.append(at)
    return _Pictured(compared, shown)


def pictured_titles(ctx: PipelineContext, rec: FileRecord) -> Candidate | None:
    """The titles of an episode as :func:`known_titles`, told by their pictures: a presenter talks over their sound, or
    this file has other music. They stay as those do.

    Args:
        ctx: The job's context.
        rec: The file.

    Returns:
        Season audio's answer; None when they tell none, or the pictures weren't read yet.
    """
    memo = ctx.run_memo(rec.canonical_path)
    if "pictured titles" not in memo:
        memo["pictured titles"] = _compared_by_pictures(ctx, rec)
    pictured: _Pictured = memo["pictured titles"]
    shown = [at[:2] for at in pictured.shown]
    return _told_by_others(ctx, rec, KNOWN_PICTURES_REASON, pictured.told(), pictured.compared, shown)


def _show_names(ctx: PipelineContext) -> set[str]:
    """The names of the library's shows (``credit_words.title_keys``), those of deleted ones too."""
    return {name for folder in ctx.store.season_keys() for name in title_keys(os.path.join(folder, "-"))}


def titles_to_their_card(stretch: IntroSegment, shown: title_text.NameShown) -> IntroSegment | None:
    """The titles by a stretch of pictures one other episode has too: with the show's name, or the episode's, on a card
    during it or just after, up to that card's end (Mayday: only the card differs).

    Args:
        stretch: The stretch.
        shown: When the names are on screen.

    Returns:
        The titles; None when no card follows. Where the stretch opens the file, the show's name beside other words is a
        channel's promo.
    """
    near = shown.between(stretch.start_s - PIECE_NAME_BEFORE_S, stretch.end_s + CARD_STAYS_S)
    beside = () if stretch.start_s < FILE_START_S else near.beside_others
    last_s: float | None = None
    for at_s in sorted((*near.alone, *beside, *near.episode)):
        if at_s <= stretch.end_s + CARD_FOLLOWS_S or (last_s is not None and at_s <= last_s + CARD_UNREAD_S):
            last_s = at_s
    return None if last_s is None else stretch._replace(end_s=max(stretch.end_s, last_s + 1 / title_text.FPS))


def _where_two_agree(
    heard: Sequence[tuple[float, float]], at_least: int = MIN_SEASON_OPENINGS
) -> tuple[int, int] | None:
    """Titles heard in other episodes, in ms: from where two of them start to share their sound, to where the most of
    them end alike. None when no two (``at_least``) do."""
    alike = max(
        ([span for span in heard if abs(span[1] - end_s) <= PIECE_END_TOLERANCE_S] for _start_s, end_s in heard),
        key=len,
        default=[],
    )
    if len(alike) < at_least:
        return None
    start_s, end_s = sorted(alike)[MIN_SEASON_OPENINGS - 1][0], float(np.median([end_s for _start_s, end_s in alike]))
    return round(start_s * 1000), round(end_s * 1000)


def _without_promo(heard: list[tuple[float, float]], only_part_of: int) -> list[tuple[float, float]]:
    """``heard`` without a short opening that is only the smaller part of more episodes' intros (``only_part_of``) than
    have it as theirs: a channel's promo that people took for the intro of a few episodes opens the longer ones of the
    others (The Simpsons)."""
    told = _where_two_agree(heard)
    if told is None or not _told_like_a_logo(told):
        return heard
    others = [span for span in heard if abs(span[1] - told[1] / 1000) > PIECE_END_TOLERANCE_S]
    return others if len(heard) - len(others) < only_part_of else heard


def _decided_listed(ctx: PipelineContext, rec: FileRecord, *, late: bool) -> Marker | None:
    """The file's stored intro that the other episodes' sound of a listing decided, when it is one after 35% of the file
    (``late``) or before it (otherwise)."""
    before = _intro_decided_for(ctx, rec, LISTED_TITLES_REASON, LISTED_CHAPTER_REASON)
    if before is None or (LATE_INTRO_NOTE in ctx.store.get_decisions(rec.id)[MarkerType.INTRO].reason) != late:
        return None
    return before


def late_titles_named(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], *, only_decided: bool = False
) -> Candidate | None:
    """The card with the show's name that season audio read where an intro is listed after 35% of the file: it finds
    nothing else there. With ``only_decided``, for a job without season audio, only when the stored intro is by it."""
    if only_decided and _intro_decided_for(ctx, rec, LATE_NAME_REASON) is None:
        return None
    return next(
        (
            c
            for c in evidence
            if c.source is Source.SEASON_AUDIO and c.shows_name and starts_late(c.start_ms, rec.duration_ms or 0)
        ),
        None,
    )


def late_titles_decided(ctx: PipelineContext, rec: FileRecord) -> Candidate | None:
    """Season audio's answer as the file's stored intro after 35% of it has it, for a job without season audio."""
    before = _decided_listed(ctx, rec, late=True)
    if before is None:
        return None
    return Candidate(MarkerType.INTRO, before.start_ms, before.end_ms, Source.SEASON_AUDIO, shows_name=True)


def _where_heard(
    shared: Iterable[tuple[tuple[int, int], list[Run]]], span: tuple[int, int], at_least_s: float | None = None
) -> list[tuple[float, float]]:
    """Where each other episode that shares at least half of a listing (in ms), or ``at_least_s`` of it, plays it here,
    in seconds."""
    if at_least_s is None:
        at_least_s = max(MIN_KNOWN_TITLES_S, KNOWN_TITLES_SHARE * (span[1] - span[0]) / 1000)
    heard: dict[tuple[int, int], tuple[float, float]] = {}
    for episode, runs in shared:
        alike = _longest_in_step(runs)
        inside_s = sum(max(0.0, min(r.a_end_s, span[1] / 1000) - max(r.a_start_s, span[0] / 1000)) for r in alike)
        if inside_s >= at_least_s:
            heard[episode] = min(r.a_start_s for r in alike), max(r.a_end_s for r in alike)
    return list(heard.values())


def _where_most_agree(
    shared: Iterable[tuple[tuple[int, int], list[Run]]], span: tuple[int, int], season: int
) -> tuple[int, int] | None:
    """A short title sound in a listing (in ms), as most of the season's other episodes play it, at least
    ``MIN_HEARD_PAST_OPENING`` of them: a title card of 5 s (The League S06E12), or one in a listing that holds the
    scene before it too (Scorpion S04E09). None when they don't, or for a listing at the file's start, where logos
    play."""
    if span[0] < MIN_OPENING_SCENE_S * 1000:
        return None
    of_the_season = [(episode, runs) for episode, runs in shared if episode[0] == season]
    most = len({episode for episode, _runs in of_the_season}) // 2 + 1
    heard = _where_heard(of_the_season, span, MIN_HEARD_RUN_S)
    return _where_two_agree(heard, max(MIN_HEARD_PAST_OPENING, most))


def listed_titles(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], *, late: bool = False
) -> Candidate | None:
    """The titles only online sources list in an episode no other rule finds an intro in, as at least two other episodes
    of the show play them too, wherever they do.

    Season audio names one stretch that half of a season shares, and that can be a logo at the start, with the titles
    after the first scene (The Last Dance). With people listing the titles, two episodes that share half of them are
    enough. At the start of the file they must be ``MIN_FILE_START_LENGTH_S`` long: people list logos and warnings
    there.

    Titles confirmed so before stay while the season can't say (:func:`_season_cant_say`).

    Titles listed past what the opening's fingerprint covers are compared where they are listed (:func:`listed_spots`),
    wider around the listing. Half of what is listed must still be shared; where it starts past the opening's
    fingerprint, by ``MIN_HEARD_PAST_OPENING`` other episodes or by two that play it as their own intro
    (:func:`_is_their_intro`). Less of it is enough where most of the season plays the same (:func:`_where_most_agree`).

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers of the enabled sources.
        late: Ask for the titles listed after 35% of the file, by online sources or its own intro chapter
            (``decide.late_intro``), instead of the earlier ones.

    Returns:
        Season audio's answer for the part they share; None when they share none.
    """
    own = season_and_episode(rec.canonical_path)
    if rec.season_key is None or own is None:
        return None
    d = rec.duration_ms or 0
    if late:
        online = late_listings(rec, evidence)
    else:
        online = [c for c in _listed_online(rec, evidence) if not starts_late(c.start_ms, d)]
    if not online:
        return None
    before, view = _decided_listed(ctx, rec, late=late), _season_view(ctx, rec.canonical_path)
    others = [path for files in view.other_seasons()[:MAX_OTHER_SEASONS] for path in _sample(files)]
    for listed in online:
        span = listed.start_ms, resolve_end_ms(listed, d)
        around = max(0, span[0] - LISTED_TITLES_SLACK_MS), span[1] + LISTED_TITLES_SLACK_MS
        wider = (
            max(0, span[0] - LISTED_SPOT_SLACK_S * 1000),
            min(span[1] + LISTED_SPOT_SLACK_S * 1000, d // 1000 * 1000),
        )
        past_opening = d > 0 and span[1] > window_s(d) * 1000 and _stretch_over(ctx, rec, wider) is not None
        if past_opening:
            around = wider
        paths = [*view.group().episodes, *others]
        shared = _shared(ctx, rec, around, paths, past_opening=past_opening)
        heard = _where_heard(shared, span)
        if span[0] < window_s(d) * 1000:
            told = _where_two_agree(heard)
        elif (told := _where_two_agree(heard, MIN_HEARD_PAST_OPENING)) is None and heard:
            as_intro = _shared(ctx, rec, around, paths, past_opening=past_opening, as_their_intro=True)
            told = _where_two_agree(_where_heard(as_intro, span))
        if told is None:
            told = _ending_as_known_titles(_known_titles_heard(ctx, rec).ends, span)
        if told is None and (late or known_titles(ctx, rec) is None):  # those are an intro before 35% of the file
            told = _where_most_agree(shared, span, own[0])
            # What runs to the edge of what was compared goes on: the listing is timed on another release (Pokémon).
            at_the_edge = told is not None and min(told[0] - around[0], around[1] - told[1]) < AT_THE_EDGE_MS
            if at_the_edge and around != wider:
                told = _where_most_agree(_shared(ctx, rec, wider, paths), span, own[0]) or told
        if told is None and before is not None and _season_cant_say(ctx, rec, len({episode for episode, _ in shared})):
            told = before.start_ms, before.end_ms
        if told is not None and not _told_like_a_logo(told):
            return Candidate(MarkerType.INTRO, *told, Source.SEASON_AUDIO, shows_name=True)
    return None


class _KnownTitles(NamedTuple):
    """How many other episodes' intros an episode was compared with, where it plays each it has, and for those it only
    plays the end of, where that ends here and how long the whole is."""

    compared: int
    heard: list[tuple[float, float]]
    ends: list[tuple[float, float]]


def _known_titles_heard(ctx: PipelineContext, rec: FileRecord) -> _KnownTitles:
    """:func:`_compared_with_known_titles`, once per run of the file."""
    memo = ctx.run_memo(rec.canonical_path)
    if "known titles" not in memo:
        memo["known titles"] = _compared_with_known_titles(ctx, rec)
    return memo["known titles"]


def _compared_with_known_titles(ctx: PipelineContext, rec: FileRecord) -> _KnownTitles:
    own = _cached_points(ctx, rec)
    if own is None:
        return _KnownTitles(0, [], [])
    own, speed = own[: round(LATER_TITLES_WITHIN_S / POINT_S)], playback_speed(ctx.store.get_frame_rate(rec.id)[1])

    def sound_of(other: FileRecord, intro: Marker) -> np.ndarray | None:
        points = _cached_points(ctx, other)
        if points is None:
            return None
        titles = points[round(intro.start_ms / 1000 / POINT_S) : round(intro.end_ms / 1000 / POINT_S)]
        return titles if len(titles) * POINT_S >= MIN_KNOWN_TITLES_S else None

    same_speed: list[tuple[tuple[int, int], FileRecord, Marker]] = []
    unsure: list[tuple[tuple[int, int], FileRecord, Marker]] = []
    for episode, path, intro in _intros_known(ctx, rec):
        if (other := _current_record(ctx, path)) is not None:
            theirs = playback_speed(ctx.store.get_frame_rate(other.id)[1])
            if play_alike(theirs, speed):
                (same_speed if theirs == speed else unsure).append((episode, other, intro))
    known: dict[tuple[int, int], np.ndarray] = {}
    # As many of each: a 59.94 fps file only matches others at 59.94 where the rest play at 25 (Peppa Pig), and a 29.97
    # fps one the film-rate episodes nearest it (Pokémon).
    for at_speed in (same_speed, unsure):
        enough = len(known) + MAX_GROUP_EPISODES
        for episode, other, intro in at_speed:
            if len(known) == enough:
                break
            if episode not in known and (titles := sound_of(other, intro)) is not None:
                known[episode] = titles
    if len(known) < MIN_SEASON_OPENINGS:
        return _KnownTitles(len(known), [], [])
    heard: list[tuple[float, float]] = []
    told_by_part: list[tuple[float, float]] = []
    ends: list[tuple[float, float]] = []
    only_part_of = 0
    for titles in known.values():
        shared, titles_s = pair_runs(own, titles, MIN_HEARD_RUN_S), len(titles) * POINT_S
        runs = _longest_in_step(shared)
        if not runs:
            continue
        heard_s = sum(run.a_end_s - run.a_start_s for run in runs)
        to_their_end = titles_s - max(run.b_end_s for run in runs) <= THEIR_END_TOLERANCE_S
        if to_their_end:
            ends.append((max(run.a_end_s for run in runs), titles_s))
        if heard_s < MIN_KNOWN_TITLES_S:
            continue
        start_s, end_s = min(run.a_start_s for run in runs), max(run.a_end_s for run in runs)
        if heard_s >= KNOWN_TITLES_SHARE * titles_s:
            found = heard
        elif to_their_end and _opens_inside(runs, titles_s):
            found, start_s = told_by_part, 0.0
        else:
            only_part_of += 1
            if (straight := _without_their_middle(shared, titles_s)) is None:
                continue
            found, (start_s, end_s) = told_by_part, straight
        if not _mostly_silence(own, IntroSegment(start_s, end_s, 0)):
            found.append((start_s, end_s))
    heard = _without_promo(heard, only_part_of)
    # Some episodes' intros hold a recap before the titles (Warrior): a file opens inside those too.
    return _KnownTitles(len(known), heard if _where_two_agree(heard) else [*heard, *told_by_part], ends)


def _opens_inside(runs: Sequence[Run], titles_s: float) -> bool:
    """Whether a file opens inside titles of this length: what it shares with them isn't their start, as a logo or a
    channel's promo is, and ends sooner than they are long."""
    end_s, heard_s = max(run.a_end_s for run in runs), sum(run.a_end_s - run.a_start_s for run in runs)
    return (
        min(run.b_start_s for run in runs) >= FILE_START_S
        and end_s <= titles_s + THEIR_END_TOLERANCE_S
        and heard_s >= OPENS_INSIDE_SHARE * end_s
    )


def _without_their_middle(shared: Sequence[Run], titles_s: float) -> tuple[float, float] | None:
    """Where a file plays titles of this length straight through that elsewhere have clips from the episode in their
    middle (Top Gear): a stretch of theirs, and right after it the one they end with. None when it doesn't, as with a
    logo or a promo, which is their start only."""
    for first, last in itertools.permutations(shared, 2):
        gap_s, theirs_s = last.a_start_s - first.a_end_s, last.b_start_s - first.b_end_s
        to_their_end = titles_s - last.b_end_s <= THEIR_END_TOLERANCE_S
        if to_their_end and 0 <= gap_s <= STRAIGHT_ON_S and theirs_s > gap_s + 1:
            return first.a_start_s, last.a_end_s
    return None


def _ending_as_known_titles(ends: Sequence[tuple[float, float]], listed: tuple[int, int]) -> tuple[int, int] | None:
    """Titles listed online, in ms, when at least two other episodes' are as long and end where the listing does:
    another song played over them otherwise (Pokémon S19E49). None when no two do."""
    start_ms, end_ms = listed
    near = [
        at_s
        for at_s, titles_s in ends
        if abs(at_s * 1000 - end_ms) <= INTRO_END_TOLERANCE_MS
        and abs(titles_s * 1000 - (end_ms - start_ms)) <= LISTED_LENGTH_TOLERANCE_MS
    ]
    alike = max(([at for at in near if abs(at - end) <= PIECE_END_TOLERANCE_S] for end in near), key=len, default=[])
    return (start_ms, round(float(np.median(alike)) * 1000)) if len(alike) >= MIN_SEASON_OPENINGS else None


def _longest_in_step(runs: Sequence[Run]) -> list[Run]:
    """Of the stretches two files share, those at one distance from each other that add up to the most: titles talked
    over in between."""
    return max(
        (
            [
                run
                for run in runs
                if abs((run.a_start_s - run.b_start_s) - (at.a_start_s - at.b_start_s)) <= IN_STEP_MAX_SHIFT_CHANGE_S
            ]
            for at in runs
        ),
        key=lambda alike: sum(run.a_end_s - run.a_start_s for run in alike),
        default=[],
    )


def _intro_decided_for(ctx: PipelineContext, rec: FileRecord, *reasons: str) -> Marker | None:
    """The file's stored intro (these rules decide one) when its decision's reason starts with one of these. A forced
    run checks the other episodes again instead."""
    if ctx.force:
        return None
    before = ctx.store.get_decisions(rec.id).get(MarkerType.INTRO)
    if before is None or before.status is not DecisionStatus.DECIDED or not before.reason.startswith(reasons):
        return None
    return next(iter(ctx.store.get_markers(rec.id).get(MarkerType.INTRO, ())), None)


def _signature_paths(
    canonical_path: str,
    group: SeasonGroup,
    configs: Iterable[ServerConfig],
    unreadable: set[str] | None = None,
    listings: SeasonCache | None = None,
) -> tuple[str, ...]:
    if len(group.episodes) == 1:
        return group.episodes + previous_season_files(canonical_path, configs, unreadable, listings)
    return group.episodes


def _signature_item(ctx: PipelineContext, path: str) -> list:
    identity = disk_identity(path)
    rec = ctx.store.get_file(path) if identity is not None else None
    current = rec is not None and (rec.size, rec.mtime_ns) == identity
    size, mtime_ns = identity or (None, None)
    return [
        path,
        size,
        mtime_ns,
        *(_fingerprints_item(ctx, cast("FileRecord", rec)) if current else [False, None, None]),
    ]


def _fingerprints_item(ctx: PipelineContext, rec: FileRecord, rates: Mapping[str, float | None] | None = None) -> list:
    """What a file's part of a signature says about its fingerprints: whether it has its own, its frame rate (the one
    it was matched at, given ``rates``; else the stored one), and whether it has the one retimed to its other speed
    (None at an unknown or other rate), so a retimed fingerprint made after an answer left the file out makes that
    answer due."""
    if rates is not None and rec.canonical_path in rates:
        rate = rates[rec.canonical_path]
    else:
        rate = ctx.store.get_frame_rate(rec.id)[1]
    own = playback_speed(rate)
    retimed = None
    if own is not None:
        other = FILM_FPS if own == PAL_FPS else PAL_FPS
        retimed = has_cached_fingerprint(ctx.store, rec, retime_factor(own, other))
    return [has_cached_fingerprint(ctx.store, rec), rate, retimed]


def _signature(
    ctx: PipelineContext,
    paths: tuple[str, ...],
    matched: Mapping[str, FileRecord] | None = None,
    on_disk: dict[str, list] | None = None,
    rates: Mapping[str, float | None] | None = None,
    version: int = SEASON_AUDIO_VERSION,
) -> str:
    """What an answer is based on (``version``: the detector's, the current one unless a held answer's is asked): each
    file's identity, whether it has its fingerprint, its frame rate (a rate read later can make the file one to retime)
    and whether it has its retimed fingerprint (:func:`_fingerprints_item`).

    ``matched`` files (a detector run's) enter with the identity they were matched with, and with the frame rate they
    were matched at (``rates``, :class:`_Matching`), so a sibling replaced, or whose rate was read, while the season was
    matched makes the answer due again; every other file enters as it is on disk now (read once per path into
    ``on_disk`` when a caller builds several signatures).
    """
    on_disk = {} if on_disk is None else on_disk
    items = []
    for path in paths:
        if matched and path in matched:
            rec = matched[path]
            items.append([path, rec.size, rec.mtime_ns, *_fingerprints_item(ctx, rec, rates)])
            continue
        if path not in on_disk:
            on_disk[path] = _signature_item(ctx, path)
        items.append(on_disk[path])
    payload = json.dumps([version, items])
    return hashlib.sha1(payload.encode(), usedforsecurity=False).hexdigest()


class _SeasonView:
    """What one run of an episode reads of its season: its folders' listing, groups, previous-season files, and each
    file's signature item and signature. Kept for the run in ``ctx.run_memo`` (the pipeline drops it once a detector
    ran), so the chapter step, the follow-ups hook, the early-stop and pending checks (``season_audio_due``) and
    ``needs_worker`` read the season once. ``unreadable`` holds the folders of the season's disks that are there but
    can't be read: season audio then can't tell the season, and waits (``season_audio_due``).

    The listing and previous-season files come from the job's shared entry for the season (``ctx.seasons``), as do the
    signatures and intro-chapter lengths (``results``) while nothing they were read from has been written."""

    def __init__(self, ctx: PipelineContext, canonical_path: str) -> None:
        self._ctx = ctx
        self.canonical_path = canonical_path
        self._folder = os.path.dirname(canonical_path)
        self._entry = ctx.seasons.entry(self._folder)
        self.configs = _server_configs(ctx)
        videos, unreadable = self._entry.once("videos", self._read_videos)
        self.videos: tuple[FolderVideo, ...] = videos
        self.unreadable: set[str] = set(unreadable)
        self._groups: dict[str, SeasonGroup] = {}
        self._previous: tuple[str, ...] | None = None

    def _read_videos(self) -> tuple[tuple[FolderVideo, ...], frozenset[str]]:
        unreadable: set[str] = set()
        folders = season_folders(self.canonical_path, self.configs, unreadable, self._ctx.seasons)
        self._entry.watch(folders)
        videos = tuple(video for folder in folders for video in folder_videos(folder, unreadable))
        if unreadable:
            self._ctx.seasons.forget(self._folder, self._entry)  # asked again by the next episode, as ever
        return videos, frozenset(unreadable)

    def _read_previous(self) -> tuple[tuple[str, ...], frozenset[str]]:
        unreadable: set[str] = set()
        previous = previous_season_files(self.canonical_path, self.configs, unreadable, self._ctx.seasons)
        if unreadable:
            self._ctx.seasons.forget(self._folder, self._entry)
        return previous, frozenset(unreadable)

    def results(self) -> SeasonResults:
        """What the store said about the season's files, as long as its ``season_generation`` hasn't moved (a write by
        this run, or by any other thread, to what it was read from, ends it: the next ask starts empty)."""
        return self._entry.results(self._ctx.store.season_generation)

    def group(self, path: str | None = None) -> SeasonGroup:
        """The season group of this run's episode, or of another file of its season."""
        path = path or self.canonical_path
        if path not in self._groups:
            self._groups[path] = season_group(path, self.videos)
        return self._groups[path]

    def previous_season(self) -> tuple[str, ...]:
        """This run's episode's :func:`previous_season_files`."""
        if self._previous is None:
            self._previous, unreadable = self._entry.once("previous", self._read_previous)
            self.unreadable |= unreadable
        return self._previous

    def other_seasons(self) -> tuple[tuple[str, ...], ...]:
        """This run's episode's :func:`other_season_files`. A folder that can't be read now holds nothing: an episode
        waiting for its show's other seasons goes on waiting."""

        def read() -> tuple[tuple[str, ...], ...]:
            unreadable: set[str] = set()
            files = other_season_files(self.canonical_path, self.configs, unreadable, self._ctx.seasons)
            if unreadable:
                self._ctx.seasons.forget(self._folder, self._entry)
            return files

        return self._entry.once(f"other seasons than {_folder_video(self.canonical_path).season}", read)

    def other_seasons_signature(self) -> str:
        """:func:`_signature` of the show's other seasons."""
        results, key = self.results(), f"other seasons than {_folder_video(self.canonical_path).season}"
        if key not in results.signatures:
            paths = tuple(path for files in self.other_seasons() for path in files)
            results.signatures[key] = _signature(self._ctx, paths, on_disk=results.items)
        return results.signatures[key]

    def guard(self, key: str) -> threading.RLock:
        """The season's lock for one kind of :meth:`results` (``SeasonEntry.guard``)."""
        return self._entry.guard(key)

    def signature(self, path: str, version: int = SEASON_AUDIO_VERSION) -> str:
        """What an answer for ``path`` made from the files on disk now would be based on, by the detector's
        ``version`` (the current one unless a held answer's is asked; only the current one is cached)."""
        results = self.results()
        if version == SEASON_AUDIO_VERSION and path in results.signatures:
            return results.signatures[path]
        group = self.group(path)
        with self.guard("signatures:" + "\0".join(group.episodes)):
            results = self.results()
            if version != SEASON_AUDIO_VERSION:
                return _signature(self._ctx, self.signature_paths(path, group), on_disk=results.items, version=version)
            if path not in results.signatures:
                results.signatures[path] = _signature(
                    self._ctx, self.signature_paths(path, group), on_disk=results.items
                )
            return results.signatures[path]

    def signature_paths(self, path: str, group: SeasonGroup) -> tuple[str, ...]:
        """The files an answer for ``path`` is made from: its group, and the previous season's when it is alone."""
        if path == self.canonical_path and len(group.episodes) == 1:
            return group.episodes + self.previous_season()
        return _signature_paths(path, group, self.configs, self.unreadable, self._ctx.seasons)


def _files_of_the_season_before(view: _SeasonView) -> tuple[str, ...] | None:
    """The previous season's files for an episode alone in its season, the one case matched with them; None for one with
    others of its own. Asking can add to ``view.unreadable``."""
    return view.previous_season() if len(view.group().episodes) == 1 else None


def _season_view(ctx: PipelineContext, canonical_path: str) -> _SeasonView:
    memo = ctx.run_memo(canonical_path)
    if "season" not in memo:
        if ctx.season_read_ahead is not None:
            ctx.season_read_ahead.reached(canonical_path)
        memo["season"] = _SeasonView(ctx, canonical_path)
    return memo["season"]


# How many seasons ahead of the checks a job lists their folders (``SeasonReadAhead``), on how many threads: the checks
# (32 threads by default) have several seasons in hand at once and get through ~15 a second, while a season folder can
# take half a second to list on a network disk, so 4 ahead on 4 threads kept them waiting a fifth of the time; listings
# on a network disk ran ~2x faster 16 at a time than 4 (a production server, 2026-10-15). Few enough that a slow stretch
# (seasons a detector runs for) wastes little when a listing made ahead is older than the cache keeps it by the time
# it's reached.
READ_AHEAD_SEASONS = 32
READ_AHEAD_THREADS = 16


class SeasonReadAhead:
    """Lists the next seasons' folders of a job's files while its checks are on the current one.

    Every episode of a season waits for the season's folders to be listed (``_SeasonView``), which on a network disk
    takes up to half a second, so a job's checks used to stand still at each new season. The next
    ``READ_AHEAD_SEASONS`` seasons, in the job's order, are listed into the job's season cache ahead of time. An
    episode then finds its season's listing there, kept as any listing is (``SeasonCache.entry``): listed again once a
    season folder's mtime moved (a file added, removed or renamed), else used for up to ``ttl_s``. What the season
    folders' mtimes can't show (a sibling overwritten in place, a new folder of the season on another disk) can so be
    up to ``ttl_s`` old for the season's first episode too, as it already was for the later ones: the same as if the
    check had run that much earlier, and the season's signature makes the answer due again once it is read. Only
    folders are listed; nothing is read from or written to the store.

    The threads are daemons, as the checking threads are: one stuck on a hung network disk doesn't hold up the app's
    exit. Nothing here can fail a check: a read-ahead that can't start stops, and each season is then listed by its
    first episode, as before.
    """

    def __init__(
        self,
        ctx: PipelineContext,
        paths: Iterable[str],
        *,
        scope: Callable[[], AbstractContextManager[object]] = nullcontext,
    ) -> None:
        """Create the read-ahead for a job.

        Args:
            ctx: The job's context, whose season cache the listings go to.
            paths: The job's files, in the order its checks take them.
            scope: Entered around each listing (the job runner's ties the thread to the job's log for that time).
        """
        self._ctx = ctx
        self._scope = scope
        firsts: dict[str, str] = {}
        for path in paths:
            firsts.setdefault(os.path.dirname(path), path)
        self._order = list(firsts.values())
        self._index = {os.path.dirname(path): i for i, path in enumerate(self._order)}
        self._listed_up_to = 0
        self._lock = threading.Lock()
        self._closed = False
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._threads: list[threading.Thread] = []

    def reached(self, canonical_path: str) -> None:
        """A check reached this file's season: list the seasons after it not asked for yet. Never raises.

        Args:
            canonical_path: The file being checked.
        """
        index = self._index.get(os.path.dirname(canonical_path))
        if index is None:
            return
        with self._lock:
            start = max(self._listed_up_to, index + 1)
            end = min(index + 1 + READ_AHEAD_SEASONS, len(self._order))
            if self._closed or start >= end:
                return
            self._listed_up_to = end
            try:
                for path in self._order[start:end]:
                    self._queue.put(path)
                while len(self._threads) < READ_AHEAD_THREADS:
                    thread = threading.Thread(target=self._run, name="season-read-ahead", daemon=True)
                    thread.start()
                    self._threads.append(thread)
            except Exception as exc:  # no thread to be had (the container's limit): the checks list as before
                self._closed = True
                logger.debug("Season read-ahead stopped: {}", exc)

    def _run(self) -> None:
        while True:
            path = self._queue.get()
            try:
                if path is None or self._closed or is_shutting_down():
                    return
                with self._scope():
                    _SeasonView(self._ctx, path)
            except Exception as exc:  # the season's first episode lists it itself, as before
                logger.debug("Reading ahead couldn't list the season of {}: {}", os.path.basename(str(path)), exc)
            finally:
                self._queue.task_done()

    def close(self) -> None:
        """Stop listing: what is queued is dropped, a listing under way finishes on its own."""
        with self._lock:
            self._closed = True
            for _ in self._threads:
                self._queue.put(None)


def _with_other_seasons(of_the_season: str, of_the_others: str) -> str:
    """The signature of an answer that depends on the show's other seasons (:func:`_whole_opening`): one that waits for
    them is due again when one of their files is fingerprinted or the times listed online change
    (:func:`_looked_for_with`), one they completed isn't. :func:`season_audio_due` splits it."""
    return of_the_season + _OTHER_SEASONS + of_the_others


def season_audio_due(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether the season's files or their fingerprints changed since this episode's answer, the show's other seasons or
    the times listed online did since one that found no titles, or its frames couldn't be read a day ago or more (asked
    once per run).

    Args:
        rec: The episode.
        ctx: The job's context.

    Returns:
        True when the detector should run again; False while a folder of the season's disks can't be read (the stored
        answer stands: a season read without that disk would be another one, and read again once it is back).
    """
    view = _season_view(ctx, rec.canonical_path)
    current = view.signature(rec.canonical_path)
    if view.unreadable:
        folders = ", ".join(sorted(view.unreadable))
        _log_once_in_a_while(folders, "Season audio waits for {} to be read again", folders)
        return False
    stored, listened, _reads, failed_at = _stored_run(ctx, rec)
    if failed_at and ctx.now().timestamp() - int(failed_at) >= OPENING_RETRY.total_seconds():
        return True
    of_the_season, asked, of_the_others = stored.partition(_OTHER_SEASONS)
    if asked and of_the_season == current:
        completed = of_the_others == _COMPLETED
        current = _with_other_seasons(current, _COMPLETED if completed else _looked_for_with(ctx, rec, view))
    if stored == current:
        return _listened_since(ctx, rec, view, listened) or (not failed_at and _contradicted_since(ctx, rec))
    if ctx.force or ctx.redo_older:
        return True
    # A run by an earlier version of this detector over the same season files is held like its answer: only a redo
    # (or a changed season) reads it again.
    return not any(
        view.signature(rec.canonical_path, version=v) == of_the_season for v in range(1, SEASON_AUDIO_VERSION)
    )


def _listened_since(ctx: PipelineContext, rec: FileRecord, view: _SeasonView, listened: str | None) -> bool:
    """Whether what is listed to listen to changed since the answer. One made before anything was listened to (None)
    is only due on a redo: an upgrade never redoes finished files by itself."""
    if listened is None:
        return (ctx.force or ctx.redo_older) and bool(listed_spots(ctx, rec))
    return listened != _listened_mark(ctx, rec, view)


def season_audio_needs_worker(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether this episode's season audio has to run on a worker.

    It does while an episode of the group (this one included) still needs ffmpeg or ffprobe (a sibling's frame rate
    included; this episode's own is read here, inline like its own probe, when it was stored before frame rates were
    read), while a file at another frame rate than the group has no retimed fingerprint yet (:class:`SeasonClock`),
    while a pair not matched yet is too slow for a checking thread (:func:`slow_to_match`: long constant stretches in
    both openings that don't provably rule out an intro) — one of this episode's, one that tells a file at another
    frame rate which speed its audio plays at (:func:`clock_by_audio`, pairs of other episodes included), or one of
    other episodes that the quorum of a second opening asks for (:func:`matcher.meets_opening_quorum`).

    It does while a stretch where an intro is listed isn't fingerprinted (:func:`listed_spots`).

    It does while the season step would meet a cluster starting in the first 30 s whose end picture isn't checked yet,
    or answer with a short opening whose frames weren't read for the show's name (decoding is a worker's job). That last
    question is the season step itself, run here with the end-picture check reading only markers.db: the pairs it
    matches are cached for the detector, whichever thread it then runs on. Otherwise matching is cheap enough to run
    inline. A sibling ffmpeg or ffprobe failed on lately doesn't count: the step leaves it out, or keeps it at an
    unknown speed.

    Args:
        rec: The episode.
        ctx: The job's context.

    Returns:
        True when the detector has to run on a worker.
    """
    view = _season_view(ctx, rec.canonical_path)
    if view.unreadable:
        return False  # not due (season_audio_due)
    group = view.group()
    fingerprinted: dict[str, tuple[FileRecord, np.ndarray]] = {}
    for path in group.episodes:
        stored = ctx.store.get_file(path)
        if stored is None:
            return True
        if disk_identity(path) != (stored.size, stored.mtime_ns):
            continue
        cached = _cached_points(ctx, stored)
        if cached is None:
            if path != rec.canonical_path and _fingerprint_failed_lately(ctx, stored):
                continue
            return True
        if path != rec.canonical_path and _frame_rate_unread(ctx, stored):
            return True
        fingerprinted[path] = (stored, cached)
    if rec.canonical_path not in fingerprinted:
        return False
    if own_spots := listed_spots(ctx, rec):
        stretches = [(rec, own_spots)]
        stretches += [(m, listed_spots(ctx, m)) for path, (m, _) in fingerprinted.items() if path != rec.canonical_path]
        if any(
            not has_cached_fingerprint(ctx.store, member, span_s=span)
            and not (member.id != rec.id and _fingerprint_failed_lately(ctx, member, span))
            for member, spots in stretches
            for span in spots
        ):
            return True
    # Read here, inline as the file's own probe is, so the speed matched at is the one the detector will match at. A
    # rate left unread (ffprobes stuck on earlier files) is read on a worker, not guessed at here.
    frame_rate_of(ctx, rec)
    if _frame_rate_unread(ctx, rec):
        return True
    records = {path: member for path, (member, _) in fingerprinted.items()}
    points = {path: cached for path, (_, cached) in fingerprinted.items()}
    previous_files = _files_of_the_season_before(view)
    if view.unreadable:
        return False  # not due (season_audio_due)
    try:
        matching = _matching(
            ctx,
            rec,
            records,
            points,
            group_size=len(group.episodes),
            previous_files=previous_files,
            retimed=functools.partial(_cached_retimed, ctx, rec),
            inline=True,
        )
    except (_RetimedUnmadeError, _SlowPairError):
        return True
    if matching is None:
        return False
    target = rec.canonical_path
    pairs = [(path, target) if path < target and not matching.previous else (target, path) for path in matching.files]
    if any(
        ctx.store.get_season_pair(records[first].id, records[second].id, matching.clock.pair_version(first, second))
        is None
        and slow_to_match(matching.points[first], matching.points[second])
        for first, second in pairs
        if first != second
    ):
        return True
    try:
        segment = _intro(ctx, target, matching, records, _EndPictures(ctx, rec, records, decode=False), inline=True)
    except (_EndPictureUncheckedError, _SlowPairError):
        return True
    except end_picture.CheckUnavailableError:
        return False  # this episode's own file couldn't be read lately: the detector gives up without decoding
    segment, _of_the_others = _completed_opening(ctx, rec, view, matching, points[target], segment)
    before = _names_read_before(ctx, rec)
    contradicted = None
    if segment is not None:
        found = _with_stored_times(ctx, rec, _candidate(segment, 1, matching.source))
        if (longer := _listed_longer(ctx, rec, segment, found)) is not None:
            read = _read_of(longer, before)
            if read is None or ctx.force:
                return True
            if read.shown.alone or longer.titles(read.shown) != segment:
                return False
            before.append(_unnamed(found))
        elif (contradicted := _contradicted(ctx, rec, segment, found)) is not None:
            read = _read_of(contradicted, before)
            if read is None or ctx.force:
                return True
            if contradicted.titles(read.shown) is not None:
                return False
        elif _is_unread_opening(ctx, rec, found):
            return True
        elif _shown_in_opening_before(ctx, rec, found) is not False:
            return False
        else:
            before.append(_unnamed(found))
    if matching.previous:
        return False
    to_read, _signature_of_the_others = _frames_to_read(ctx, rec, view, points, heard=contradicted is not None)
    card = False
    for wanted in to_read:
        read = _read_of(wanted, before)
        if read is None or ctx.force:
            return True
        if wanted.titles(read.shown) is not None:
            if not wanted.listed:
                return False
            card = not wanted.late
            break
    found_now = [] if segment is None else [replace(found, shows_name=False)]
    if not _pictures_can_tell(ctx, rec, found_now):
        return False
    pictures = _EndPictures(ctx, rec, records, decode=False)
    if _pictures_wanted(ctx, rec, pictures.failed_lately) is not None:
        return True
    return not card and any(_read_of(wanted, before) is None for wanted in _beside_shared_pictures(ctx, rec))


def frame_rate_of(ctx: PipelineContext, rec: FileRecord) -> float | None:
    """A file's video frame rate: the stored one, or, for a file stored before frame rates were read, one read now.

    A read that fails is remembered with the file's identity (the season members' probe failures) and not tried again
    for a day, except by a forced re-detect; ffprobes stuck on earlier files leave it unread, blaming nothing. A rate
    stored for the first time is noted as a changed answer: the season's other episodes may now match this file at
    another speed.

    Args:
        ctx: The job's context.
        rec: The file (its identity matches the disk: callers checked).

    Returns:
        The rate, or None when the file has none or it couldn't be read.
    """
    stored, rate = ctx.store.get_frame_rate(rec.id)
    if stored:
        return rate
    identity = _identity_of(rec)
    if _probe_failed_lately(ctx, identity):
        return None
    try:
        probed = probe_media(rec.canonical_path, ffprobe=ctx.ffprobe)
    except ProbeStalledError as exc:
        logger.debug("Frame rate of {} unread for now: {}", os.path.basename(rec.canonical_path), exc)
        return None
    except ProbeError as exc:
        logger.debug("Frame rate of {} unknown: {}", os.path.basename(rec.canonical_path), exc)
        now = ctx.now()
        ctx.store.record_member_probe_failure(identity, now, forget_before=now - UNREADABLE_MEMBER_RETRY)
        return None
    ctx.store.set_frame_rate(rec.id, probed.frame_rate, identity=(rec.size, rec.mtime_ns))
    return probed.frame_rate


def _frame_rate_unread(ctx: PipelineContext, member: FileRecord) -> bool:
    """Whether a sibling's frame rate still has to be read (``_member_record`` probes it), unless ffprobe failed on it
    lately."""
    return not ctx.store.get_frame_rate(member.id)[0] and not _probe_failed_lately(ctx, _identity_of(member))


class _RetimedUnmadeError(Exception):
    """A file of the group needs a retimed fingerprint that isn't made yet (``needs_worker``: ffmpeg is a worker's
    job)."""


def _cached_retimed(ctx: PipelineContext, rec: FileRecord, member: FileRecord, factor: float) -> np.ndarray | None:
    """A group file's cached retimed fingerprint for ``needs_worker``: None for a sibling ffmpeg failed on lately (the
    step leaves it out).

    Raises:
        _RetimedUnmadeError: It isn't made yet.
    """
    stored = cached_fingerprint(ctx.store, member, factor)
    if stored is not None:
        return points_of(stored)
    if member.id != rec.id and _fingerprint_failed_lately(ctx, member):
        return None
    raise _RetimedUnmadeError(os.path.basename(member.canonical_path))


@dataclass(frozen=True)
class _Matching:
    """What one episode's season step matches: its files in matching order, their points at the group's speed, the
    clock, the source an answer is stored as, the previous season's files it was matched with (a lone episode), and
    the frame rate each audible file was matched at (the answer's signature names these, not rates read later)."""

    files: list[str]
    points: dict[str, np.ndarray]
    clock: SeasonClock
    source: Source
    previous: tuple[str, ...] = ()
    rates: dict[str, float | None] = field(default_factory=dict)


class _SlowPairError(Exception):
    """A pair not matched yet is too slow for a checking thread (``needs_worker``: matching it is a worker's job)."""


def _cached_runs(
    ctx: PipelineContext,
    records: Mapping[str, FileRecord],
    first: str,
    second: str,
    a: np.ndarray,
    b: np.ndarray,
    version: int,
    *,
    inline: bool = False,
    before_match: Callable[[], None] | None = None,
) -> list[Run]:
    """:func:`season_pair_runs` of two files' points (``first``'s as the matcher's first argument), cached in
    markers.db under ``version``. ``before_match`` is called before a pair not cached yet is matched (it may raise).

    Raises:
        _SlowPairError: ``inline`` and the pair isn't cached yet and :func:`slow_to_match`.
    """
    rec_a, rec_b = records[first], records[second]
    cached = ctx.store.get_season_pair(rec_a.id, rec_b.id, version)
    if cached is not None:
        return [Run(*run) for run in cached]
    if inline and slow_to_match(a, b):
        raise _SlowPairError(f"{os.path.basename(first)} and {os.path.basename(second)}")
    if before_match is not None:
        before_match()
    runs = season_pair_runs(a, b)
    ctx.store.set_season_pair(
        rec_a.id,
        rec_b.id,
        version,
        cast(list[tuple[float, float, float, float]], [tuple(run) for run in runs]),
        identity_a=(rec_a.size, rec_a.mtime_ns),
        identity_b=(rec_b.size, rec_b.mtime_ns),
    )
    return runs


def _matching(
    ctx: PipelineContext,
    rec: FileRecord,
    records: dict[str, FileRecord],
    points: Mapping[str, np.ndarray],
    *,
    group_size: int,
    previous_files: Sequence[str] | None,
    retimed: Callable[[FileRecord, float], np.ndarray | None],
    inline: bool = False,
) -> _Matching | None:
    """The files this episode is matched with, at one speed: its group's audible files, or, alone in its folder, the
    previous season's cached ones (their records are added to ``records``).

    Every file at another frame rate than most of them (:func:`season_clock`) is fingerprinted with its audio retimed
    (``retimed``: None leaves a sibling out, which only a file other than this episode may be), and is matched on that
    fingerprint only when its audio says it plays at the other speed (:func:`clock_by_audio`: both ways against the
    files at the group's speed, each pair cached per version).

    Args:
        ctx: The job's context.
        rec: The episode.
        records: Record per path of the group's fingerprinted files.
        points: Their own-speed fingerprints.
        group_size: How many episodes the group has.
        previous_files: The previous season's files (:func:`_files_of_the_season_before`); None for an episode with
            others of its own season.
        retimed: A file's fingerprint retimed by a factor.
        inline: On a checking thread (``needs_worker``): a pair too slow for it isn't matched.

    Returns:
        The matching, or None when there is nothing to match (this episode is silent, or has no audible partner).

    Raises:
        _SlowPairError: ``inline``, and telling a file's speed needs a pair too slow for a checking thread.
    """
    target = rec.canonical_path
    if not len(points[target]):
        return None
    audible = {path: found for path, found in points.items() if len(found)}
    previous: dict[str, np.ndarray] = {}
    source = Source.SEASON_AUDIO
    if len(audible) < 2:
        if group_size != 1:
            return None
        previous = _previous_season_points(ctx, records, previous_files or ())
        if not previous:
            return None
        audible, source = {target: points[target], **previous}, Source.SEASON_AUDIO_PREVIOUS
    rates = {path: ctx.store.get_frame_rate(records[path].id)[1] for path in audible}
    by_rate = season_clock({path: playback_speed(rate) for path, rate in rates.items()})
    matched = dict(audible)
    stretched: dict[str, np.ndarray] = {}
    for path, factor in by_rate.factors.items():
        found = retimed(records[path], factor)
        if found is None or not len(found):
            del matched[path]
        else:
            stretched[path] = found
    if target not in matched or len(matched) < 2:
        return None

    def order(path: str) -> tuple[bool, str]:
        # A lone episode goes first, then the previous season's files by path: the order measured to match best.
        return (bool(previous) and path != target, path)

    def heard(path: str, retimed_side: bool, reference: str) -> bool:
        side = _RETIMED_TO[cast(float, by_rate.speed)] if retimed_side else 0
        own = stretched[path] if retimed_side else audible[path]
        first = order(path) < order(reference)
        pair = (path, reference) if first else (reference, path)
        version = _pair_version(side, 0) if first else _pair_version(0, side)
        a, b = (own, audible[reference]) if first else (audible[reference], own)
        return heard_in(_cached_runs(ctx, records, *pair, a, b, version, inline=inline), own, first=first)

    references = [path for path in matched if playback_speed(rates[path]) == by_rate.speed]
    clock = clock_by_audio(
        SeasonClock(by_rate.speed, {path: f for path, f in by_rate.factors.items() if path in stretched}),
        references,
        heard,
    )
    matched.update({path: stretched[path] for path in clock.factors})
    files = sorted(matched, key=order)
    return _Matching(files, matched, clock, source, tuple(previous), rates)


class _EndPictureUncheckedError(Exception):
    """A cluster's end picture isn't checked yet and the check was asked not to decode (``needs_worker``)."""


class _EndPictures:
    """The end-picture check (:mod:`end_picture`) of one episode's clusters, each partner's share cached in markers.db
    per file pair and stretch.

    With ``decode`` off (``season_audio_needs_worker``), a share not cached yet raises
    :class:`_EndPictureUncheckedError` instead: decoding is a worker's job. A forced re-detect reads no cached share and
    no remembered failure, so every share is measured again.

    A file ffprobe or ffmpeg couldn't read (``end_picture.ReadFailedError``) is remembered with its identity for a day
    (``END_PICTURE_RETRY``) and not read for the check meanwhile, by this episode's run or any sibling's; one only the
    worker's GPU attempt failed on (a timeout) is not remembered, since the CPU hasn't tried it, nor a partner only the
    worker's node can't see (``ReadFailedError.not_visible``). It is never a
    pass: this episode's own file makes the check unavailable (no season audio answer this time), and a partner has no
    share, so the others decide; with no share at all the check is unavailable too. Only a share, or "certainly
    no frames" (None), is cached. A cancel or stalled ffprobes raise ``end_picture.CheckUnavailableError`` with nothing
    stored.
    """

    def __init__(
        self,
        ctx: PipelineContext,
        target: FileRecord,
        records: Mapping[str, FileRecord],
        *,
        decode: bool,
        gpu: str | None = None,
        gpu_device_path: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        phase: Callable[[str], None] | None = None,
        pause_check: Callable[[], bool] | None = None,
        ffmpeg_threads: int | None = None,
        fallback_callback: Callable[[str], None] | None = None,
        progress_callback: WorkerProgress | None = None,
    ) -> None:
        self._ctx, self._target, self._records, self._decode = ctx, target, records, decode
        self._phase = phase or (lambda _text: None)
        self._reader = end_picture.Reader(
            ffmpeg=ctx.config.ffmpeg_path,
            gpu=gpu,
            gpu_device_path=gpu_device_path,
            cancel_check=cancel_check,
            pause_check=pause_check,
            ffmpeg_threads=ffmpeg_threads,
            fallback_callback=fallback_callback,
            progress_callback=progress_callback,
        )
        self._shares: dict[EndPictureKey, float | None] = {}
        self._cards: dict[EndPictureKey, tuple[int, ...]] = {}

    def __call__(self, candidate: IntroCandidate) -> bool:
        return end_picture.passes([share for _key, share in self._shares_of(candidate)])

    def card_end_s(self, candidate: IntroCandidate) -> float | None:
        """Where the last card the partners share before the candidate's end ends
        (:func:`end_picture.last_shared_card`), in the episode's own seconds; None when they share none. Looked for once
        per file pair, like the shares."""
        ends = [self._cards[key] for key, share in self._shares_of(candidate, cards=True) if share is not None]
        end_ms = end_picture.last_shared_card(ends)
        return None if end_ms is None else end_ms / 1000

    def _shares_of(self, candidate: IntroCandidate, *, cards: bool = False) -> list[tuple[EndPictureKey, float | None]]:
        """Each compared partner's share, measured where it isn't cached; with ``cards``, its shared cards too."""
        segment = candidate.segment
        shares: list[tuple[EndPictureKey, float | None]] = []
        unread = False
        for hit in end_picture.partners(candidate.members):
            partner = self._records[hit.partner]
            offset_s = hit.partner_start_s - hit.start_s
            key = EndPictureKey(
                self._target.id,
                partner.id,
                round(segment.start_s * 1000),
                round(segment.end_s * 1000),
                round(offset_s * 1000),
            )
            if key not in self._shares or (cards and key not in self._cards):
                cached = None if self._ctx.force else self._ctx.store.get_end_picture(key, end_picture.CHECK_VERSION)
                if cached is not None:
                    self._shares[key] = cached.share
                    if cached.card_ends_ms is not None:
                        self._cards[key] = cached.card_ends_ms
                if key not in self._shares or (cards and key not in self._cards):
                    if self.failed_lately(self._target):
                        raise end_picture.CheckUnavailableError(
                            f"{os.path.basename(self._target.canonical_path)} couldn't be read for its end picture "
                            "lately"
                        )
                    if self.failed_lately(partner):
                        unread = True
                        continue
                    if not self._decode:
                        raise _EndPictureUncheckedError(os.path.basename(self._target.canonical_path))
                    try:
                        self._measure(key, segment, partner, offset_s, cards=cards)
                    except end_picture.ReadFailedError as exc:
                        failed = self._target if exc.path == self._target.canonical_path else partner
                        self._record_failure(failed, exc)
                        if failed is self._target:
                            raise end_picture.CheckUnavailableError(str(exc)) from exc
                        unread = True
                        continue
            shares.append((key, self._shares[key]))
        if unread and all(share is None for _key, share in shares):
            raise end_picture.CheckUnavailableError(
                f"the end picture of {os.path.basename(self._target.canonical_path)} has no partner to compare with: "
                "its partners couldn't be read lately"
            )
        return shares

    def pictures_of(self, rec: FileRecord, start_s: float, length_s: float) -> np.ndarray:
        """The pictures of a stretch of a file (``title_pictures.hashes``), decoded now, a minute at a time.

        Args:
            rec: The file.
            start_s: Seconds from the start of the file.
            length_s: How long.

        Raises:
            end_picture.ReadFailedError: ffprobe or ffmpeg couldn't read it (remembered as for :meth:`__call__`).
            end_picture.CheckUnavailableError: Cancelled, or earlier ffprobes are still stuck on their files.
        """
        self._phase("Comparing the opening's pictures…")
        parts: list[np.ndarray] = []
        for at_s in np.arange(0.0, length_s, _PICTURES_AT_ONCE_S):
            part_s = min(_PICTURES_AT_ONCE_S, length_s - at_s)
            try:
                decoded = self._reader.stretch(
                    rec.canonical_path, start_s + at_s, part_s, partner=rec.id != self._target.id
                )
            except end_picture.ReadFailedError as exc:
                self._record_failure(rec, exc)
                raise
            parts.append(title_pictures.hashes(decoded, start_s + at_s, part_s))
        return np.concatenate(parts)

    def failed_lately(self, rec: FileRecord) -> bool:
        """Whether ffprobe or ffmpeg couldn't read the file for a picture check in the last day."""
        if self._ctx.force:
            return False
        failed_at = self._ctx.store.end_picture_failed_at(_identity_of(rec))
        return failed_at is not None and self._ctx.now() - failed_at < END_PICTURE_RETRY

    def _record_failure(self, rec: FileRecord, failure: end_picture.ReadFailedError) -> None:
        # A GPU attempt's failure isn't the file's: remembered, it refused the worker's CPU rerun. Nor is a partner only
        # this worker's node can't see: other workers would skip it for a day.
        if failure.gpu_attempt or failure.not_visible:
            return
        now = self._ctx.now()
        self._ctx.store.record_end_picture_failure(_identity_of(rec), now, forget_before=now - END_PICTURE_RETRY)

    def _measure(
        self, key: EndPictureKey, segment: IntroSegment, partner: FileRecord, offset_s: float, *, cards: bool
    ) -> None:
        self._phase("Comparing the intro's end picture…")
        stretch = (self._target.canonical_path, partner.canonical_path, segment.start_s, segment.end_s, offset_s)
        if key not in self._shares:
            self._shares[key] = self._reader.share(*stretch)
        if cards:
            self._cards[key] = tuple(round(end_s * 1000) for end_s in self._reader.card_ends(*stretch))
        self._ctx.store.set_end_picture(
            key,
            end_picture.CHECK_VERSION,
            self._shares[key],
            card_ends_ms=self._cards.get(key),
            identity_a=(self._target.size, self._target.mtime_ns),
            identity_b=(partner.size, partner.mtime_ns),
        )


def _intro(
    ctx: PipelineContext,
    target: str,
    matching: _Matching,
    records: dict[str, FileRecord],
    end_pictures: _EndPictures,
    *,
    inline: bool = False,
) -> IntroSegment | None:
    """:func:`season_intro` on the matching's points, pairs cached in markers.db; the answer, and each end picture
    checked, in the files' own seconds.

    Each pair is read from markers.db once per call.

    Raises:
        _SlowPairError: ``inline``, and a pair the walk asks for (other episodes' pairs included, for the quorum of a
            second opening) isn't cached yet and is too slow for a checking thread, or more than
            ``MAX_INLINE_NEW_PAIRS`` pairs aren't cached yet.
    """
    points, clock = matching.points, matching.clock
    read: dict[tuple[str, str], list[Run]] = {}
    matched_here = 0

    def before_match() -> None:
        nonlocal matched_here
        matched_here += 1
        if inline and matched_here > MAX_INLINE_NEW_PAIRS:
            raise _SlowPairError(f"more than {MAX_INLINE_NEW_PAIRS} pairs to match")

    def runs_between(first: str, second: str) -> list[Run]:
        if (first, second) not in read:
            read[(first, second)] = _cached_runs(
                ctx,
                records,
                first,
                second,
                points[first],
                points[second],
                clock.pair_version(first, second),
                inline=inline,
                before_match=before_match,
            )
        return read[(first, second)]

    def card_end_s(candidate: IntroCandidate) -> float | None:
        end_s = end_pictures.card_end_s(in_own_times(candidate, target, clock.factors))
        return None if end_s is None else end_s / clock.factors.get(target, 1.0)

    segment = season_intro(
        target,
        matching.files,
        points,
        runs_between,
        end_picture_passes=lambda candidate: end_pictures(in_own_times(candidate, target, clock.factors)),
        card_end_s=card_end_s,
    )
    return None if segment is None else in_own_time(segment, clock.factors.get(target))


def _may_be_a_first_part(opening: IntroSegment) -> bool:
    """Whether an opening can be the first part of titles the show's other seasons end (:func:`_whole_opening`)."""
    return opening.start_s < MAX_COMPLETED_START_S and opening.end_s - opening.start_s < MIN_FILE_START_LENGTH_S


def _is_unread_opening(ctx: PipelineContext, rec: FileRecord, found: Candidate) -> bool:
    """Whether season audio's answer is a short opening whose frames have to be read for the show's name
    (:mod:`.title_text`): never read by this version, or a re-detect is forced."""
    if found.source is not Source.SEASON_AUDIO or not is_short_opening(found, rec.duration_ms or 0):
        return False
    return ctx.force or _shown_in_opening_before(ctx, rec, found) is None


def _shown_in_opening_before(ctx: PipelineContext, rec: FileRecord, opening: Candidate) -> bool | None:
    """Whether the show's name is on screen in this short opening, from the file's stored answer; None when this version
    hasn't read its frames, or it isn't one."""
    if not is_short_opening(opening, rec.duration_ms or 0):
        return None
    if ctx.store.evidence_version(rec.id, opening.source) != SEASON_AUDIO_ANSWER_VERSION:
        return None
    same = (opening.source, opening.start_ms, opening.end_ms)
    stored = (c for c in ctx.store.get_evidence(rec.id) if (c.source, c.start_ms, c.end_ms) == same)
    return next((c.shows_name for c in stored), None)


def _whole_opening(
    ctx: PipelineContext,
    rec: FileRecord,
    view: _SeasonView,
    points: np.ndarray,
    opening: IntroSegment,
    *,
    turned_down: bool = False,
) -> tuple[IntroSegment | None, str]:
    """The answer for an opening too short to count on its own: the whole titles once two other seasons agree on where
    they end (:func:`titles_end_s`), until then the opening.

    An answer they completed before stands while the other seasons can't say (:func:`_season_cant_say`), unless a
    re-detect is forced.

    Args:
        ctx: The job's context.
        rec: The episode.
        view: Its season.
        points: Its fingerprint as it plays.
        opening: What season audio found, in the episode's own seconds.
        turned_down: Whether it is a :func:`turned_down_opening`, no answer by itself.

    Returns:
        The segment to answer with, if any, and what its signature says of the other seasons
        (:func:`_with_other_seasons`).
    """
    # Before the files are read: one fingerprinted since makes this due.
    signature = _looked_for_with(ctx, rec, view)
    ends: list[float] = []
    compared = 0
    for files in view.other_seasons()[:MAX_OTHER_SEASONS]:
        others = [
            p for p in (_cached_points(ctx, _current_record(ctx, path)) for path in _sample(files)) if p is not None
        ]
        compared += bool(others)
        found = [
            end
            for end in (titles_end_s(points, opening, other, after_clips=turned_down) for other in others)
            if end is not None
        ]
        if not found:
            continue
        ends.append(float(np.median(found)))
        agreeing = [end for end in ends if abs(end - ends[-1]) * 1000 <= INTRO_END_TOLERANCE_MS]
        end_s = float(np.median(agreeing))
        if len(agreeing) >= MIN_OTHER_SEASONS and end_s - opening.start_s >= MIN_FILE_START_LENGTH_S:
            return opening._replace(end_s=end_s), _COMPLETED
    if not ctx.force and _season_cant_say(ctx, rec, compared, MIN_OTHER_SEASONS) and _completed_before(ctx, rec):
        for row in ctx.store.evidence_rows(rec.id):
            if row.source is Source.SEASON_AUDIO and row.end_ms is not None and row.end_ms > opening.end_s * 1000:
                return opening._replace(end_s=row.end_ms / 1000), _COMPLETED
    return None if turned_down else opening, signature


class _ToRead(NamedTuple):
    """Frames that can tell an episode's titles by the show's name: from and to where in the file, and the titles by
    when they show it."""

    start_s: float
    end_s: float
    titles: Callable[[title_text.NameShown], IntroSegment | None]
    listed: bool = False  # titles only a listing gives: what the name tells is the title card
    late: bool = False  # listed after 35% of the file: a card there says nothing about the opening


def _listed_online(rec: FileRecord, evidence: Iterable[Candidate]) -> list[Candidate]:
    """The intros online sources list for a file, but ones too long to be one."""
    return [
        c
        for c in evidence
        if c.type is MarkerType.INTRO
        and c.source in ONLINE_SOURCES
        and 0 < resolve_end_ms(c, rec.duration_ms or 0) - c.start_ms <= MAX_INTRO_MS
    ]


def _listed_now(ctx: PipelineContext, rec: FileRecord) -> list[Candidate]:
    """:func:`_listed_online` of the file's stored answers, by the enabled sources."""
    return _listed_online(rec, _enabled_evidence(ctx, rec))


def _listed_to_read(ctx: PipelineContext, rec: FileRecord, *, late: bool) -> list[Candidate]:
    """The listings whose frames can show the show's name: the online ones before 35% of the file, or (``late``) the
    ones after it (:func:`late_listings`), its own chapters first and each time once."""
    if not late:
        return [c for c in _listed_now(ctx, rec) if not starts_late(c.start_ms, rec.duration_ms or 0)]
    found: dict[tuple[int, int | None], Candidate] = {}
    listings = late_listings(rec, _enabled_evidence(ctx, rec))
    for c in sorted(listings, key=lambda c: c.source is not Source.CHAPTERS):
        found.setdefault((c.start_ms, c.end_ms), c)
    return list(found.values())


def _completed_opening(
    ctx: PipelineContext,
    rec: FileRecord,
    view: _SeasonView,
    matching: _Matching | None,
    points: np.ndarray,
    segment: IntroSegment | None,
) -> tuple[IntroSegment | None, str | None]:
    """What the season's own match becomes with the show's other seasons (:func:`_whole_opening`): they complete a short
    opening, or one the season turned down (:func:`turned_down_opening`). Reads stored fingerprints only, so
    ``season_audio_needs_worker`` asks it too.

    Args:
        ctx: The job's context.
        rec: The episode.
        view: Its season.
        matching: What it was matched with.
        points: Its fingerprint as it plays.
        segment: What the season's episodes agree on, in the episode's own seconds.

    Returns:
        The segment to answer with, if any, and what its signature says of the other seasons; None when they weren't
        asked.
    """
    if matching is None or matching.source is not Source.SEASON_AUDIO:
        return segment, None
    opening = segment
    if opening is None:
        turned_down = turned_down_opening(rec.canonical_path, matching.files, matching.points)
        factor = matching.clock.factors.get(rec.canonical_path)
        opening = None if turned_down is None else in_own_time(turned_down, factor)
    if opening is None or not _may_be_a_first_part(opening):
        return segment, None
    return _whole_opening(ctx, rec, view, points, opening, turned_down=segment is None)


def _looked_for_with(ctx: PipelineContext, rec: FileRecord, view: _SeasonView) -> str:
    """What an answer that found no titles was looked for with, besides the season: the show's other seasons, the times
    listed online, and the season's other intros and openings, whose pictures are compared. It is due again when one of
    them changes (:func:`_with_other_seasons`)."""
    listed = sorted(
        (c.start_ms, resolve_end_ms(c, rec.duration_ms or 0))
        for late in (False, True)
        for c in _listed_to_read(ctx, rec, late=late)
    )
    looked_for: list[Any] = [listed] if listed else []
    if intros := _season_intros(ctx, rec):
        looked_for.append([[path, intro.start_ms, intro.end_ms] for path, intro in sorted(intros, key=lambda i: i[0])])
        looked_for.append([path for path in _pictured_openings(ctx, rec) if path != rec.canonical_path])
    signature = view.other_seasons_signature()
    return f"{signature}-{zlib.crc32(json.dumps(looked_for).encode()):08x}" if looked_for else signature


def _pictured_openings(ctx: PipelineContext, rec: FileRecord) -> list[str]:
    """The season's files whose pictures were read because nothing else gave them an intro."""
    folders = dict.fromkeys(os.path.dirname(video.path) for video in _season_view(ctx, rec.canonical_path).videos)
    return [
        path
        for folder in folders
        for path in ctx.store.fingerprinted_files(folder, _OPENING_PICTURES, title_pictures.VERSION)
    ]


def titles_listed(
    listed: IntroSegment, shown: title_text.NameShown, *, recaps: bool = True, alone: bool = False
) -> IntroSegment | None:
    """The title card in the titles an online source lists: the show's name over a scene, or with music of its own in
    each episode, which no other episode can tell. Listed times can be some seconds off, and hold the scene before the
    card or after it (Love Story, The King of Queens), so the card tells its own.

    Args:
        listed: The titles as listed.
        shown: When their frames, and the ones just after them, show the name.
        recaps: Whether what is listed may hold a recap.
        alone: Only a card without other words tells (after 35% of the file, where a sign in a scene or the credits can
            hold the name).

    Returns:
        From just before the first frame with the name to just after the last, within what is listed but for the name
        itself; None when it isn't shown.
    """
    near = shown.between(listed.start_s - PIECE_NAME_BEFORE_S, listed.end_s + SEASON_END_TOLERANCE_S)
    times = [*near.alone, *(() if alone else near.beside_others)]
    if not times or (near.recap and not recaps):
        return None
    start_s = min(max(listed.start_s, min(times) - CARD_FADES_IN_S), min(times))
    if alone:  # not before 35% of the file, by which a late card is told from an opening
        start_s = max(start_s, listed.start_s)
    return listed._replace(start_s=start_s, end_s=max(min(listed.end_s, max(times) + CARD_FADES_OUT_S), max(times)))


def _listed_longer(ctx: PipelineContext, rec: FileRecord, opening: IntroSegment, found: Candidate) -> _ToRead | None:
    """The frames that tell where season audio's short opening ends when IntroDB or TheIntroDB list it to run on: over
    the episode's own title card, which the other episodes don't share (Black Mirror). One listed from the title card on
    counts too (A Real Bug's Life, after a channel's logo). None when they don't.

    Args:
        ctx: The job's context.
        rec: The episode.
        opening: The opening.
        found: Season audio's answer for it.
    """
    if found.source is not Source.SEASON_AUDIO or not is_short_opening(found, rec.duration_ms or 0):
        return None
    listed, end_ms = _listed_now(ctx, rec), cast(int, found.end_ms)
    from_inside = [c for c in listed if timed_on_any_release(c) and c.start_ms < end_ms]
    ends = [
        *listed_opening_ends_ms(listed, rec.duration_ms or 0),
        *(resolve_end_ms(c, rec.duration_ms or 0) for c in from_inside),
    ]
    past = [end for end in ends if end_ms < end <= end_ms + LISTED_PAST_OPENING_MS]
    if not past:
        return None
    to_s = max(past) / 1000
    return _ToRead(0.0, to_s, functools.partial(_with_cards_after, opening, to_s))


def _contradicted(ctx: PipelineContext, rec: FileRecord, heard: IntroSegment, found: Candidate) -> _ToRead | None:
    """The frames of the titles season audio heard, when online sources list the intro elsewhere: the show's name in
    them tells which is right. People also list the recap before the titles, or a scene (The Cook of Castamar, Resident
    Alien). None when none is, another answer agrees with what was heard, or it is a short opening, which needs its name
    shown anyway.

    Args:
        ctx: The job's context.
        rec: The episode.
        heard: The titles, in the episode's own seconds.
        found: Season audio's answer for them.
    """
    if found.source is not Source.SEASON_AUDIO or is_short_opening(found, rec.duration_ms or 0):
        return None
    duration_ms, end_ms = rec.duration_ms or 0, cast(int, found.end_ms)
    elsewhere = any(
        min(resolve_end_ms(c, duration_ms), end_ms) - max(c.start_ms, found.start_ms) <= ELSEWHERE_MAX_OVERLAP_MS
        for c in _listed_now(ctx, rec)
    )
    agrees = any(
        abs(resolve_end_ms(c, duration_ms) - end_ms) <= INTRO_END_TOLERANCE_MS
        for c in _enabled_evidence(ctx, rec)
        if c.type is MarkerType.INTRO and c.source not in SEASON_AUDIO_SOURCES
    )
    if agrees or not elsewhere:
        return None
    first_s = max(0.0, heard.start_s - PIECE_NAME_BEFORE_S)
    return _ToRead(first_s, heard.end_s, functools.partial(_showing_the_name, heard))


def _showing_the_name(heard: IntroSegment, shown: title_text.NameShown) -> IntroSegment | None:
    """The titles, when the show's name is on screen in them or just after; names of the cast may stand beside it."""
    near = shown.between(heard.start_s - PIECE_NAME_BEFORE_S, heard.end_s + title_text.PAST_END_S)
    return heard if near.alone or near.beside_others else None


def _contradicted_since(ctx: PipelineContext, rec: FileRecord) -> bool:
    """Whether the intro was listed elsewhere online only after this version of season audio answered, so that the
    frames of the titles it heard are still to be read (:func:`_contradicted`)."""
    if ctx.store.evidence_version(rec.id, Source.SEASON_AUDIO) != SEASON_AUDIO_ANSWER_VERSION:
        return False
    return any(
        found.shows_name is None and _contradicted(ctx, rec, _segment_of(found), found) is not None
        for found in ctx.store.get_evidence(rec.id)
        if found.source is Source.SEASON_AUDIO and found.type is MarkerType.INTRO and found.end_ms is not None
    )


def _segment_of(found: Candidate) -> IntroSegment:
    return IntroSegment(found.start_ms / 1000, cast(int, found.end_ms) / 1000, 0)


def _with_cards_after(opening: IntroSegment, to_s: float, shown: title_text.NameShown) -> IntroSegment:
    """An opening to the end of the last card after it, up to ``to_s``, that shows the show's or the episode's name."""
    after = shown.between(opening.end_s, to_s)
    last_s = max((*after.alone, *after.beside_others, *after.episode), default=0.0)
    return (
        opening._replace(end_s=max(opening.end_s, last_s + 1 / title_text.FPS)) if last_s > opening.end_s else opening
    )


def _frames_to_read(
    ctx: PipelineContext, rec: FileRecord, view: _SeasonView, points: Mapping[str, np.ndarray], *, heard: bool = False
) -> tuple[Iterator[_ToRead], str]:
    """Where the show's name can tell an episode's titles, in the order to look: :func:`opening_pieces`,
    :func:`season_titles`, each of :func:`titles_after_a_scene`, and the ones online sources list that no other
    episode tells (:func:`listed_titles`, :func:`known_titles`: those need no frames). The episode is compared with
    those of its show, one file for each: its season's and every fingerprinted one of the other seasons. Few may share
    them: a presenter talks over each episode's titles anew.

    Args:
        ctx: The job's context.
        rec: The episode.
        view: Its season.
        points: The season's fingerprints as they play, the episode's included.
        heard: Whether season audio heard titles elsewhere, that don't show the name (:func:`_contradicted`): a
            listing with a "Previously on" card is of the recap then, which can end with the name (Cupertino).

    Returns:
        The frames, each found when it is asked for, and what the answer's signature says of the other seasons
        (:func:`_with_other_seasons`).
    """
    target = rec.canonical_path
    # Before the files are read: one fingerprinted since makes this due.
    signature = _looked_for_with(ctx, rec, view)
    memo, compared = ctx.run_memo(target), (signature, tuple((path, len(found)) for path, found in points.items()))
    own = points[target]

    def once(name: str, find: Callable[[], Any]) -> Any:
        if name not in memo or memo[name][0] != compared:
            memo[name] = compared, find()
        return memo[name][1]

    def first_frame_s(start_s: float) -> float:
        return 0.0 if start_s < MAX_NAMED_START_S else start_s - PIECE_NAME_BEFORE_S

    def frames() -> Iterator[_ToRead]:
        show = functools.cache(lambda: _other_episodes(ctx, view, target, points))
        if pieces := once("pieces", lambda: opening_pieces(own, show())):
            yield _ToRead(0.0, pieces[0].end_s + NAME_READ_FURTHER_S, functools.partial(titles_by_name, pieces))
        siblings = _of_one_file_each(target, points)
        if titles := once("season titles", lambda: season_titles(own, siblings, show()[len(siblings) :])):
            last_s = max(end_s for ends in titles.ends_s for end_s in ends) + NAME_READ_FURTHER_S
            yield _ToRead(
                first_frame_s(titles.start_s), last_s, functools.partial(titles_ending_as_the_seasons, titles)
            )
        for piece in once("later titles", lambda: titles_after_a_scene(own, show())):
            yield _ToRead(first_frame_s(piece.start_s), piece.end_s, functools.partial(titles_by_name, [piece]))
        for late in (False, True):
            listings = _listed_to_read(ctx, rec, late=late)
            if not listings or listed_titles(ctx, rec, listings, late=late):
                continue
            if not late and known_titles(ctx, rec):
                continue
            for listed in listings[:MAX_LISTED_SPOTS]:
                titles = IntroSegment(listed.start_ms / 1000, resolve_end_ms(listed, rec.duration_ms or 0) / 1000, 0)
                first_s = max(0.0, titles.start_s - PIECE_NAME_BEFORE_S)
                last_s = titles.end_s + NAME_READ_FURTHER_S
                told = functools.partial(titles_listed, titles, recaps=not heard, alone=late)
                yield _ToRead(first_s, last_s, told, listed=True, late=late)

    return frames(), signature


def _other_episodes(
    ctx: PipelineContext, view: _SeasonView, target: str, points: Mapping[str, np.ndarray]
) -> list[np.ndarray]:
    """The fingerprints of a show's other episodes: the season's as they are given, then those of its other seasons, the
    nearest first."""
    others = {path: _cached_points(ctx, _current_record(ctx, path)) for files in view.other_seasons() for path in files}
    return _of_one_file_each(target, {**points, **{path: p for path, p in others.items() if p is not None}})


def _of_one_file_each(target: str, points: Mapping[str, np.ndarray]) -> list[np.ndarray]:
    """The fingerprints of every episode but this one, one file for each."""
    episodes = {season_and_episode(path) or path: found for path, found in points.items()}
    episodes.pop(season_and_episode(target) or target, None)
    return list(episodes.values())


class _PicturesWanted(NamedTuple):
    """Pictures to read next: of which file, as which kind (``_OPENING_PICTURES`` or ``_INTRO_PICTURES``), and where."""

    rec: FileRecord
    window: str
    start_s: float
    length_s: float


def _pictures_wanted(
    ctx: PipelineContext, rec: FileRecord, left_out: Callable[[FileRecord], bool]
) -> _PicturesWanted | None:
    """The next pictures to read for :func:`pictured_titles`: the episode's own around where the season's other intros
    are, then those intros, the nearest first, until they tell its titles.

    Args:
        ctx: The job's context.
        rec: The episode.
        left_out: Whether a file can't be read now.

    Returns:
        What to read; None when they tell them, or everything that can be read was.
    """
    if not (intros := _season_intros(ctx, rec)):
        return None
    first_s = max(0.0, min(intro.start_ms for _path, intro in intros) / 1000 - PICTURED_AROUND_S)
    last_s = max(intro.end_ms for _path, intro in intros) / 1000 + PICTURED_AROUND_S
    last_s = min(last_s, LATER_TITLES_WITHIN_S, (rec.duration_ms or 0) / 1000)
    own = _stored_pictures(ctx, rec, _OPENING_PICTURES)
    if own is None or own[0] > first_s or own[0] + own[1] < last_s:
        if left_out(rec) or last_s <= first_s:
            return None
        if own is not None:  # all that was read before too
            first_s, last_s = min(first_s, own[0]), max(last_s, own[0] + own[1])
        first_s, last_s = _on_the_grid(first_s, last_s)
        return _PicturesWanted(rec, _OPENING_PICTURES, first_s, last_s - first_s)
    if _compared_by_pictures(ctx, rec, intros).told() is not None:
        return None
    for path, intro in intros:
        other = _current_record(ctx, path)
        if other is not None and _intro_pictures(ctx, other, intro) is None and not left_out(other):
            length_s = (intro.end_ms - intro.start_ms) / 1000
            return _PicturesWanted(other, _INTRO_PICTURES, intro.start_ms / 1000, length_s)
    return None


def _read_pictures(ctx: PipelineContext, rec: FileRecord, pictures: _EndPictures) -> bool:
    """Read and store the pictures :func:`pictured_titles` needs.

    Args:
        ctx: The job's context.
        rec: The episode.
        pictures: Reads them.

    Returns:
        False when they have to be tried again: the episode's own couldn't be read, now or in the last day, or only the
        worker's GPU failed on another's.

    Raises:
        end_picture.CheckUnavailableError: Cancelled, earlier ffprobes are still stuck on their files, or only the
            worker's GPU failed on the episode.
    """
    failed: set[int] = set()
    only_the_gpu = False
    while wanted := _pictures_wanted(ctx, rec, lambda other: other.id in failed or pictures.failed_lately(other)):
        try:
            found = pictures.pictures_of(wanted.rec, wanted.start_s, wanted.length_s)
        except end_picture.ReadFailedError as exc:
            if exc.gpu_attempt and wanted.rec.id == rec.id:  # the worker's CPU tries the file next
                raise end_picture.CheckUnavailableError(str(exc)) from exc
            only_the_gpu = only_the_gpu or exc.gpu_attempt
            failed.add(wanted.rec.id)
            continue
        size, mtime_ns = wanted.rec.size, wanted.rec.mtime_ns
        stored = ctx.store.set_fingerprint(
            wanted.rec.id, size=size, mtime_ns=mtime_ns, window=wanted.window, start_s=wanted.start_s,
            length_s=wanted.length_s, algorithm=title_pictures.VERSION, points=found.astype("<u8").tobytes(),
        )  # fmt: skip
        if not stored:  # replaced meanwhile
            failed.add(wanted.rec.id)
    return not only_the_gpu and rec.id not in failed and not pictures.failed_lately(rec)


def _pictures_can_tell(ctx: PipelineContext, rec: FileRecord, found: Sequence[Candidate]) -> bool:
    """Whether an episode's pictures are worth reading: the season's other episodes have intros, and neither their
    sound (after 35% of the file too), the other sources nor what season audio found give it one."""
    from ..pipeline import intro_settled

    by_chapters = ctx.settings.source_enabled(Source.CHAPTERS.value)
    chapter_limit = season_intro_chapter_limit(ctx, rec.canonical_path) if by_chapters else None
    return (
        bool(_season_intros(ctx, rec))
        and known_titles(ctx, rec) is None
        and listed_titles(ctx, rec, _listed_now(ctx, rec)) is None
        and listed_titles(ctx, rec, _enabled_evidence(ctx, rec), late=True) is None
        and not intro_settled(ctx, rec, found, chapter_limit)
    )


def _beside_shared_pictures(ctx: PipelineContext, rec: FileRecord) -> Iterator[_ToRead]:
    """Where a card with the show's or the episode's name can tell titles only one other episode has the pictures of:
    the intro of one, or the longest stretch another without one shares (:func:`titles_to_their_card`)."""
    own = _stored_pictures(ctx, rec, _OPENING_PICTURES)
    pictured = _compared_by_pictures(ctx, rec)
    if own is None or pictured.told() is not None:
        return
    spans = [at[:2] for at in sorted(pictured.shown, key=lambda at: -at.shown_s)]
    season = _same_season(_folder_video(rec.canonical_path), _season_view(ctx, rec.canonical_path).videos)
    episode = season_and_episode(rec.canonical_path)
    shared: list[tuple[float, float]] = []
    for path in _pictured_openings(ctx, rec):
        other = _current_record(ctx, path) if path in season and season_and_episode(path) != episode else None
        theirs = None if other is None else _stored_pictures(ctx, other, _OPENING_PICTURES)
        if theirs is not None and (stretch := title_pictures.shared_stretch(own[2], theirs[2])) is not None:
            shared.append((stretch[0] + own[0], stretch[1] + own[0]))
    spans += sorted(shared, key=lambda span: span[0] - span[1])
    for start_s, end_s in spans[:MAX_LATER_TITLES_READ]:
        first_s = max(0.0, start_s - PIECE_NAME_BEFORE_S)
        titles = functools.partial(titles_to_their_card, IntroSegment(start_s, end_s, 1))
        yield _ToRead(first_s, end_s + CARD_STAYS_S - title_text.PAST_END_S, titles)


class _NameRead(NamedTuple):
    """Frames read for the show's name: from and to where in the file, and when they showed it."""

    start_s: float
    end_s: float
    shown: title_text.NameShown


class _StoredRun(NamedTuple):
    """The detector run stored beside a file's answer, as one string (:meth:`to_text`).

    Attributes:
        signature: What it was matched with: the season's signature, and what it says of the show's other seasons
            (:func:`_with_other_seasons`).
        listened: What was listened to where intros are listed (:func:`_listened_mark`, "" when nothing is); None for
            an answer from before anything was.
        reads: What the frames read for the show's name showed (:class:`_NameRead`), as JSON; "" when none were.
        failed_at: When those frames or a listed stretch couldn't be read, in epoch seconds; "" when they could.
    """

    signature: str
    listened: str | None
    reads: str
    failed_at: str

    def to_text(self) -> str:
        """The stored form. The pipeline compares it by equality, so a change here makes every stored answer due."""
        listened = "" if self.listened is None else _LISTENED + self.listened
        reads = _NAME_READ + self.reads if self.reads else ""
        failed_at = _OPENING_UNREAD + self.failed_at if self.failed_at else ""
        return self.signature + listened + reads + failed_at

    @classmethod
    def from_text(cls, text: str) -> _StoredRun:
        """The parts of :meth:`to_text`."""
        stored, _sep, failed_at = text.partition(_OPENING_UNREAD)
        matched, _sep, reads = stored.partition(_NAME_READ)
        signature, marked, listened = matched.partition(_LISTENED)
        return cls(signature, listened if marked else None, reads, failed_at)


def _stored_run(ctx: PipelineContext, rec: FileRecord) -> _StoredRun:
    return _StoredRun.from_text(ctx.store.get_detector_run(rec.id, Source.SEASON_AUDIO) or "")


def _names_read_before(ctx: PipelineContext, rec: FileRecord) -> list[_NameRead]:
    """What this version read of the file's frames for the show's name."""
    if ctx.store.evidence_version(rec.id, Source.SEASON_AUDIO) != SEASON_AUDIO_ANSWER_VERSION:
        return []
    return [
        _NameRead(start_s, end_s, title_text.NameShown(*shown))
        for start_s, end_s, *shown in json.loads(_stored_run(ctx, rec).reads or "[]")
    ]


def _unnamed(opening: Candidate) -> _NameRead:
    """The read of a short opening that doesn't show the name: longer titles can still start with it."""
    end_s = cast(int, opening.end_ms) / 1000 + NAME_READ_FURTHER_S
    return _NameRead(0.0, end_s, title_text.NameShown([], []))


def _read_of(wanted: _ToRead, reads: Sequence[_NameRead]) -> _NameRead | None:
    """The read that has these frames, None when they weren't read."""
    return next(
        (
            read
            for read in reads
            if read.start_s <= wanted.start_s + PIECE_END_TOLERANCE_S
            and read.end_s >= wanted.end_s - PIECE_END_TOLERANCE_S
        ),
        None,
    )


def _completed_before(ctx: PipelineContext, rec: FileRecord) -> bool:
    """Whether the other seasons completed the file's stored season audio answer, and this version made it."""
    current = ctx.store.evidence_version(rec.id, Source.SEASON_AUDIO) == SEASON_AUDIO_ANSWER_VERSION
    return current and _stored_run(ctx, rec).signature.partition(_OTHER_SEASONS)[2] == _COMPLETED


def _previous_season_points(
    ctx: PipelineContext, records: dict[str, FileRecord], previous_files: Sequence[str]
) -> dict[str, np.ndarray]:
    """The previous season's files a lone episode is matched with: current records with a cached fingerprint that
    isn't empty (each record is added to ``records``)."""
    previous: dict[str, np.ndarray] = {}
    for path in previous_files:
        member = _current_record(ctx, path)
        cached = _cached_points(ctx, member)
        if member is not None and cached is not None and len(cached):
            records[path], previous[path] = member, cached
    return previous


def _candidate(segment: IntroSegment, others: int, source: Source) -> Candidate:
    return Candidate(
        MarkerType.INTRO,
        int(round(segment.start_s * 1000)),
        int(round(segment.end_s * 1000)),
        source,
        confidence=segment.support / others,
        origin=f"{segment.support}/{others}",
    )


def _with_stored_times(ctx: PipelineContext, rec: FileRecord, found: Candidate) -> Candidate:
    """``found`` with the times of the episode's stored answer from the same source, when that answer is of this
    version and neither end moved ``KEEP_STORED_TIMES_MS`` or more; ``found`` as it is otherwise. An opening and a card
    read after 35% of the file are two answers (:func:`late_titles_named`), and each keeps its own.

    Its support (``origin``, ``confidence``) is always the new match's. The stored row is this file's as it is now:
    a changed file's evidence goes with its identity (``MarkerStore.upsert_file``).
    """
    if ctx.store.evidence_version(rec.id, found.source) != SEASON_AUDIO_ANSWER_VERSION:
        return found
    for row in ctx.store.evidence_rows(rec.id):
        if row.source is not found.source or row.type is not MarkerType.INTRO:
            continue
        if row.start_ms is None or row.end_ms is None or found.end_ms is None:
            continue
        if max(abs(found.start_ms - row.start_ms), abs(found.end_ms - row.end_ms)) < KEEP_STORED_TIMES_MS:
            return replace(found, start_ms=row.start_ms, end_ms=row.end_ms)
    return found


def detect_season_audio(
    rec: FileRecord,
    *,
    ctx: PipelineContext,
    gpu: str | None = None,
    gpu_device_path: str | None = None,
    phase_callback: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    gpu_worker: bool = False,
    progress_callback: WorkerProgress | None = None,
) -> DetectorAnswer:
    """Match this episode's opening against its season (or, alone, the previous season's cached episodes).

    A sibling ffmpeg can't fingerprint is remembered, and other episodes' steps leave it out for a day while it stays
    unchanged; this episode's own fingerprint is always tried. A cluster starting in the first 30 s whose end picture
    isn't checked yet is decoded here (:class:`_EndPictures`), and a short opening's frames are read for the show's name
    (:func:`.title_text.look_for_name`).

    Args:
        rec: The episode (its identity matches the disk: the pipeline just checked).
        ctx: The job's context.
        gpu: The worker's GPU type for the end-picture decode (chromaprint is CPU only), None on the CPU.
        gpu_device_path: The worker's device.
        phase_callback: Worker row step text.
        cancel_check: True once the job is cancelled.
        pause_check: True while everything is paused (Pause all, quiet hours, the job's schedule's stop time): each
            running ffmpeg stops where it is, and the step waits before its next sibling, until the resume
            (:mod:`..freeze`). A job's own pause isn't one: the step runs on.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads``, for its end-picture decodes (its fingerprints are CPU
            work, at ffmpeg's own thread count); None on a CPU worker (ffmpeg's own thread count, as previews).
        fallback_callback: Shows on the worker's row that an end-picture decode fell back to the CPU.
        gpu_worker: Whether the worker is a GPU worker, for the text detection a short opening's frames are read with
            (``TextDetectorPool.detect_boxes``).
        progress_callback: The worker row's progress callback; each fingerprint and end-picture decode reports its own
            percent, speed and ETA through it (:class:`..progress.StepProgress`).

    Returns:
        At most one intro candidate (season audio, or the previous-season hint), with the signature of the season files
        it was matched with (the pipeline stores both together).

    Raises:
        DetectorUnavailableError: No chromaprint ffmpeg, this episode couldn't be fingerprinted, a fingerprint ffmpeg
            couldn't be started or earlier ones or ffprobes are still stuck on their files (the season stops there),
            another job frozen by its schedule's stop time holds this episode's fingerprint, an end-picture read stalled
            or timed out, or cancelled.
    """
    from ...nodes.executor import FileNotVisibleError, reading_other_file
    from ..pipeline import DetectorAnswer, DetectorUnavailableError

    phase = phase_callback or (lambda _text: None)
    ffmpeg = chromaprint_ffmpeg(getattr(ctx.config, "ffmpeg_path", None))
    if ffmpeg is None:
        raise DetectorUnavailableError("no ffmpeg with chromaprint")
    view = _season_view(ctx, rec.canonical_path)
    if view.unreadable:
        raise DetectorUnavailableError(f"{', '.join(sorted(view.unreadable))} can't be read")
    group = view.group()
    # Asked here so that a disk that can't be read stops the run, as for the season's own: the episode would otherwise
    # be stored as having nothing to be compared with.
    previous_files = _files_of_the_season_before(view)
    if view.unreadable:
        raise DetectorUnavailableError(f"{', '.join(sorted(view.unreadable))} can't be read")

    def fingerprint_of(
        member: FileRecord, retime: float | None = None, span_s: tuple[float, float] | None = None
    ) -> np.ndarray | None:
        """A group file's fingerprint (retimed by ``retime``, or of one stretch ``span_s``), computed when missing; None
        leaves it out. Only the episode's own opening is needed for an answer."""
        own_file = member.id == rec.id
        needed = own_file and span_s is None
        try:
            # A failure is recorded while the file's lock is held, so siblings' steps waiting on it skip it (for a day).
            with reading_other_file(not own_file):
                found = ensure_fingerprint(
                    ctx.store,
                    member,
                    ffmpeg=ffmpeg,
                    cancel_check=cancel_check,
                    skip=None if own_file else functools.partial(_fingerprint_failed_lately, ctx, member, span_s),
                    on_failure=functools.partial(_record_fingerprint_failure, ctx, member, span_s),
                    retime=retime,
                    pause_check=pause_check,
                    progress=lambda total_s, clock: StepProgress.maybe(progress_callback, total_s, clock=clock),
                    span_s=span_s,
                )
        except FileNotVisibleError as exc:
            if own_file:
                raise  # the worker hands the episode back for a worker that can see it
            # Only the worker's node can't see the sibling (another worker may), so nothing is recorded against it.
            logger.info("Season audio leaves out {} this time: {}", os.path.basename(member.canonical_path), exc)
            return None
        except FingerprintSkippedError:
            logger.debug(
                "Season audio leaves out {}: it couldn't be fingerprinted lately",
                os.path.basename(member.canonical_path),
            )
            return None
        except FingerprintBusyError as exc:
            # Another job frozen by its schedule's stop time holds the file: nothing about the file, nothing recorded.
            if needed:
                raise DetectorUnavailableError(str(exc)) from exc
            logger.info("Season audio leaves out {} this time: {}", os.path.basename(member.canonical_path), exc)
            return None
        except FingerprintStartError as exc:
            # The machine's or the mount's fault, not this file's: nothing recorded. Every later sibling would meet the
            # same: no answer this run rather than one matched against whichever siblings were fingerprinted already.
            raise DetectorUnavailableError(str(exc)) from exc
        except FingerprintError as exc:
            if not needed:
                logger.info("Season audio leaves out {} this time: {}", os.path.basename(member.canonical_path), exc)
                return None
            if not ((cancel_check and cancel_check()) or is_shutting_down()):
                attempted = _signature(ctx, view.signature_paths(rec.canonical_path, group))
                ctx.store.set_detector_failure(rec.id, Source.SEASON_AUDIO, attempted)
            raise DetectorUnavailableError(str(exc), this_file=True) from exc
        if found is None and own_file:
            raise DetectorUnavailableError("the file changed while it was fingerprinted")
        return found

    left_out: set[str] = set()

    def retimed(member: FileRecord, factor: float) -> np.ndarray | None:
        if cancel_check and cancel_check():
            raise DetectorUnavailableError("cancelled")
        phase("Fingerprinting audio…")  # the worker row's existing words: a retimed file is fingerprinted once more
        found = fingerprint_of(member, factor)
        if found is None:
            left_out.add(member.canonical_path)
        return found

    phase("Fingerprinting audio…")
    own = fingerprint_of(rec)
    frame_rate_of(ctx, rec)
    records: dict[str, FileRecord] = {rec.canonical_path: rec}
    points: dict[str, np.ndarray] = {rec.canonical_path: cast(np.ndarray, own)}
    others = [p for p in group.episodes if p != rec.canonical_path]
    freeze = Freeze(pause_check)
    for n, path in enumerate(others, 1):
        freeze.hold(cancel_check=cancel_check, name=os.path.basename(path))
        if cancel_check and cancel_check():
            raise DetectorUnavailableError("cancelled")
        try:
            member = _member_record(ctx, path)
        except ProbeStalledError as exc:
            raise DetectorUnavailableError(str(exc)) from exc  # every later sibling would meet the same stall
        if member is None:
            continue
        cached = _cached_points(ctx, member)
        if cached is None:
            phase(f"Fingerprinting season audio {n}/{len(others)}…")
            cached = fingerprint_of(member)
        if cached is not None:
            records[path], points[path] = member, cached

    # Where intros are listed past the opening: this episode's stretches, then, when it has any, the other episodes'.
    spot_unread = False
    own_spots = listed_spots(ctx, rec)
    stretches = [(rec, span) for span in own_spots]
    if own_spots:
        stretches += [
            (member, span) for path, member in records.items() if path in others for span in listed_spots(ctx, member)
        ]
    for member, span in stretches:
        if has_cached_fingerprint(ctx.store, member, span_s=span):
            continue
        freeze.hold(cancel_check=cancel_check, name=os.path.basename(member.canonical_path))
        if cancel_check and cancel_check():
            raise DetectorUnavailableError("cancelled")
        phase("Fingerprinting audio…")
        spot_unread |= fingerprint_of(member, span_s=span) is None

    matching = _matching(
        ctx, rec, records, points, group_size=len(group.episodes), previous_files=previous_files, retimed=retimed
    )
    if cancel_check and cancel_check():
        # A sibling's fingerprint cancelled part way is left out like a failed one: no answer without it.
        raise DetectorUnavailableError("cancelled")
    phase("Matching season audio…")
    candidates: list[Candidate] = []
    end_pictures = _EndPictures(
        ctx,
        rec,
        records,
        decode=True,
        gpu=gpu,
        gpu_device_path=gpu_device_path,
        cancel_check=cancel_check,
        phase=phase,
        pause_check=pause_check,
        ffmpeg_threads=ffmpeg_threads,
        fallback_callback=fallback_callback,
        progress_callback=progress_callback,
    )
    try:
        segment = None if matching is None else _intro(ctx, rec.canonical_path, matching, records, end_pictures)
    except end_picture.CheckUnavailableError as exc:
        raise DetectorUnavailableError(str(exc)) from exc
    segment, of_the_others = _completed_opening(ctx, rec, view, matching, points[rec.canonical_path], segment)
    opening_unread = False

    def read_for_name(end_s: float, start_s: float = 0.0) -> title_text.NameShown | None:
        phase("Reading the opening's text…")
        try:
            return title_text.look_for_name(
                rec.canonical_path, end_s, start_s=start_s, other_shows=functools.partial(_show_names, ctx),
                ffmpeg=ctx.config.ffmpeg_path, original_title=rec.original_title,
                gpu=gpu, gpu_device_path=gpu_device_path, gpu_worker=gpu_worker or gpu is not None,
                cancel_check=cancel_check, pause_check=pause_check, ffmpeg_threads=ffmpeg_threads,
                fallback_callback=fallback_callback, progress_callback=progress_callback,
            )  # fmt: skip
        except frames.DecodeCancelledError as exc:
            raise DetectorUnavailableError(str(exc)) from exc

    def candidate(found: IntroSegment) -> Candidate:
        match = cast(_Matching, matching)
        compared = max(found.support, len(match.files) - 1)  # the show's other seasons may support it too
        return _with_stored_times(ctx, rec, _candidate(found, compared, match.source))

    before = _names_read_before(ctx, rec)
    reads: list[_NameRead] = []

    def name_read(wanted: _ToRead, known: Sequence[_NameRead] = ()) -> _NameRead | None:
        """The read of these frames, made now when there is none yet. One that fails now is tried again a day later."""
        nonlocal opening_unread
        read = _read_of(wanted, [*known, *reads] if ctx.force else [*known, *reads, *before])
        if read is None:
            shown_at = read_for_name(wanted.end_s, wanted.start_s)
            if shown_at is not None:
                read = _NameRead(round(wanted.start_s, 1), round(wanted.end_s, 1), shown_at)
            else:
                opening_unread = opening_unread or _read_of(wanted, before) is None
                read = next((r for r in before if r.start_s <= wanted.start_s < r.end_s), None)
        if read is not None and read not in known and read not in reads:
            reads.append(read)
        return read

    unnamed: list[_NameRead] = []
    shown: bool | None = None
    contradicted: _ToRead | None = None
    if segment is not None:
        found = candidate(segment)
        shown = _shown_in_opening_before(ctx, rec, found)
        if (longer := _listed_longer(ctx, rec, segment, found)) is not None:
            if (read := name_read(longer)) is not None:
                whole = cast(IntroSegment, longer.titles(read.shown))
                shown = bool(read.shown.alone) or whole != segment
                segment, found = whole, candidate(whole)
        elif (contradicted := _contradicted(ctx, rec, segment, found)) is not None:
            if (read := name_read(contradicted)) is not None:
                shown = contradicted.titles(read.shown) is not None
        elif _is_unread_opening(ctx, rec, found):
            shown_at = read_for_name(cast(int, found.end_ms) / 1000)
            shown = shown if shown_at is None else bool(shown_at.alone)
            opening_unread = shown is None
        candidates.append(replace(found, shows_name=shown))
        if shown is False and is_short_opening(found, rec.duration_ms or 0):
            unnamed = [_unnamed(found)]
    look_elsewhere = segment is None or shown is False
    if matching is not None and matching.source is Source.SEASON_AUDIO and look_elsewhere:
        to_read, of_the_others = _frames_to_read(ctx, rec, view, points, heard=contradicted is not None)

        def named_titles(to_read: Iterable[_ToRead]) -> tuple[Candidate | None, _ToRead | None]:
            for wanted in to_read:
                if (read := name_read(wanted, unnamed)) is None:
                    continue
                titles = wanted.titles(read.shown)
                if titles is not None:
                    # What season audio heard can be their first part.
                    if segment is not None and not wanted.listed and titles.start_s <= segment.end_s:
                        titles = titles._replace(start_s=min(titles.start_s, segment.start_s))
                    return replace(candidate(titles), shows_name=True), wanted
            return None, None

        named, told_by = named_titles(to_read)
        late_card = None
        if told_by is not None and told_by.late:
            named, late_card = None, named
        if (named is None or cast(_ToRead, told_by).listed) and _pictures_can_tell(ctx, rec, candidates):
            try:
                opening_unread = not _read_pictures(ctx, rec, end_pictures) or opening_unread
            except end_picture.CheckUnavailableError as exc:
                raise DetectorUnavailableError(str(exc)) from exc
            # Before the cards are read: an episode whose pictures are stored meanwhile makes this due.
            of_the_others = _looked_for_with(ctx, rec, view)
            if named is None:
                named, _told_by = named_titles(_beside_shared_pictures(ctx, rec))
        if named is not None:
            candidates, of_the_others = [named], None
        if late_card is not None:
            candidates.append(late_card)

    # Every file read for the match (the previous season's included, which _matching adds to records) but one left out
    # for want of its retimed fingerprint: that one enters the signature as it is, so its fingerprint made later makes
    # this answer due.
    matched = {path: member for path, member in records.items() if path not in left_out}
    rates = matching.rates if matching is not None else None
    signature = _signature(ctx, view.signature_paths(rec.canonical_path, group), matched, rates=rates)
    if of_the_others is not None:
        signature = _with_other_seasons(signature, of_the_others)
    run = _StoredRun(
        signature,
        _listened_mark(ctx, rec, view),
        json.dumps([[r.start_s, r.end_s, *r.shown] for r in reads], separators=(",", ":")) if reads else "",
        f"{ctx.now().timestamp():.0f}" if opening_unread or spot_unread else "",
    )
    return DetectorAnswer(tuple(candidates), run.to_text())


def season_audio_spec(ffmpeg_path: str | None) -> LocalDetectorSpec | None:
    """The season audio detector, or None when no ffmpeg with chromaprint exists (source unavailable).

    Args:
        ffmpeg_path: The configured ffmpeg.

    Returns:
        The detector spec, or None.
    """
    from ..pipeline import LocalDetectorSpec

    if chromaprint_ffmpeg(ffmpeg_path) is None:
        return None
    return LocalDetectorSpec(
        source=Source.SEASON_AUDIO,
        types=frozenset({MarkerType.INTRO}),
        detect=detect_season_audio,
        stores=SEASON_AUDIO_SOURCES,
        version=SEASON_AUDIO_ANSWER_VERSION,
        due=season_audio_due,
        needs_worker=season_audio_needs_worker,
        listing_unheard=season_audio_listing_unheard,
        failed_here=season_audio_failed_here,
        compared=season_audio_compared,
    )


def season_audio_compared(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether season audio had another episode to compare this one with: one of its season group whose stored record
    has a fingerprint. Without one it finds nothing whatever the episode holds, so its "no match" checks no marker
    (``LocalDetectorSpec.compared``).

    Args:
        rec: The episode.
        ctx: The job's context.

    Returns:
        True when another episode of the season group has a stored fingerprint.
    """
    view = _season_view(ctx, rec.canonical_path)
    group = view.group()
    if view.unreadable:
        return False  # season audio waits (season_audio_due): it compared nothing this time
    for path in group.episodes:
        if path == rec.canonical_path:
            continue
        member = ctx.store.get_file(path)
        if member is not None and cached_fingerprint(ctx.store, member) is not None:
            return True
    return False


def season_audio_failed_here(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether this episode's own file couldn't be fingerprinted as it is now (``detector_failures``, dropped when the
    file's identity changes), so a rule waiting for its season audio answer (an intro chapter an online answer
    contradicts) stops waiting.

    Args:
        rec: The episode.
        ctx: The job's context.

    Returns:
        True when a fingerprint failure is recorded for this file.
    """
    return ctx.store.get_detector_failure(rec.id, Source.SEASON_AUDIO) is not None
