"""What is stored about each episode of a season, and the job's view of the season's files built from it."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from datetime import timedelta
from typing import TYPE_CHECKING, NamedTuple, cast

import numpy as np
from loguru import logger

from ...filesystem import disk_identity
from ...marker_types import Candidate, FileIdentity, Marker, MarkerType, Source
from ...media.ffprobe import ProbeError, ProbeStalledError, probe_media
from ...shutdown import is_shutting_down
from ..carry_over import is_carried_over
from ..decide_agreement import AUDIO_OR_SERVER
from ..decide_model import (
    AFTER_A_SCENE_MS,
    MAX_INTRO_MS,
    DecisionStatus,
    intro_chapter_length_ms,
    intro_chapter_limit_ms,
)
from ..decide_sources import MIN_SEASON_OPENINGS
from ..decision_rules import Rule
from ..external_ids import ids_from_path
from ..missing import adopt_moved
from ..season_cache import SeasonCache, SeasonResults
from ..sources.chapters import CHAPTER_RULES_VERSION, chapter_candidates
from ..speed import FILM_FPS, PAL_FPS, playback_speed, retime_factor
from . import season_files, title_pictures
from .fingerprint import cached_fingerprint, fingerprint_window, has_cached_fingerprint, points_of
from .matcher import IntroSegment, Run
from .season_files import (
    FolderVideo,
    SeasonGroup,
    folder_video,
    other_season_files,
    previous_season_files,
    same_season,
    season_and_episode,
    season_group,
    server_configs,
)
from .season_matching import MIN_FILE_START_LENGTH_S
from .season_titles import MAX_COMPLETED_START_S

if TYPE_CHECKING:
    from ...servers.base import ServerConfig
    from ..pipeline_context import PipelineContext
    from ..store_rows import FileRecord

# A season member ffprobe couldn't read, or ffmpeg couldn't fingerprint, is left out of other episodes' season steps for
# this long (while unchanged).
UNREADABLE_MEMBER_RETRY = timedelta(days=1)
# Titles nothing in an episode settles, told by other episodes whose intro plays in it too
# (:func:`season_known.known_titles`): the shortest intro that counts.
MIN_KNOWN_TITLES_S = 6.0
# How far the stretches two files share may move against each other and still be one title sequence talked over in
# between (:func:`longest_in_step`). Looser than ``PIECE_MAX_SHIFT_CHANGE_S``: that finds titles nothing else tells,
# while here the other file's part is an intro already, or people listed this file's.
IN_STEP_MAX_SHIFT_CHANGE_S = 1.0
# Where not even that finds an intro, the season's other intros are looked for by their pictures
# (:func:`season_known.pictured_titles`): the nearest this many. Of 83 episodes without an intro in seasons that have
# some, 46 got one by its sound and 5 more by its pictures.
MAX_PICTURED_EPISODES = 12
# The ``fingerprints`` window of the pictures of the intro an episode has.
INTRO_PICTURES = "pictures of the intro"
# An intro only these decided rests on its sound alone.
_HEARD_ONLY = frozenset(s.value for s in AUDIO_OR_SERVER)
# Between the season's signature and what an answer made with the show's other seasons says of them
# (:func:`with_other_seasons`): their signature while it waits for them, or that they completed it.
OTHER_SEASONS = "+"
# Ends the signature of an answer whose short opening couldn't be read for the show's name, with when that was: the
# answer is due again a day later (:func:`season_audio_due`), as with a file whose end picture couldn't be read.
_OPENING_UNREAD = "?"
# Between the signature and the frames read: what was listened to where intros are listed (:func:`listened_mark`),
# empty when nothing is. An answer without it was made before anything was.
_LISTENED = "~"
# Before it, what the frames read for the show's name showed (:class:`_NameRead`), so that an episode due again with its
# show's next episodes isn't read again.
_NAME_READ = "|"


def current_record(ctx: PipelineContext, path: str) -> FileRecord | None:
    rec = ctx.store.get_file(path)
    return rec if rec is not None and disk_identity(path) == (rec.size, rec.mtime_ns) else None


def cached_points(ctx: PipelineContext, rec: FileRecord | None) -> np.ndarray | None:
    stored = cached_fingerprint(ctx.store, rec) if rec is not None else None
    return points_of(stored) if stored is not None else None


def identity_of(rec: FileRecord, span_s: tuple[float, float] | None = None) -> FileIdentity:
    """What a fingerprint failure is remembered under: the file, or one stretch of it, whose failure says nothing about
    the rest of the file. A stretch's entry can outlive a moved or forgotten file: it is only read with the same
    identity, and is dropped a day later."""
    path = rec.canonical_path if span_s is None else f"{rec.canonical_path} {fingerprint_window(None, span_s)}"
    return FileIdentity(path, rec.size, rec.mtime_ns)


def fingerprint_failed_lately(
    ctx: PipelineContext, member: FileRecord, span_s: tuple[float, float] | None = None
) -> bool:
    """Whether another episode's season step skips fingerprinting this member (or a stretch of it): ffmpeg failed on it
    as it is now less than a day ago (a forced re-detect tries anyway)."""
    if ctx.force:
        return False
    failed_at = ctx.store.member_fingerprint_failed_at(identity_of(member, span_s))
    return failed_at is not None and ctx.now() - failed_at < UNREADABLE_MEMBER_RETRY


def remember_failure(
    ctx: PipelineContext, record: Callable[..., None], identity: FileIdentity, retry_after: timedelta
) -> None:
    """Have the store remember that a file couldn't be read, for ``retry_after``. Not once the app is stopping: that
    kills ffmpeg and ffprobe with it, which says nothing about the file.

    Args:
        ctx: The pipeline's context.
        record: The store's method for this kind of failure.
        identity: The file as it is now.
        retry_after: How long until it is read again.
    """
    if is_shutting_down():
        return
    now = ctx.now()
    record(identity, now, forget_before=now - retry_after)


def record_fingerprint_failure(
    ctx: PipelineContext, rec: FileRecord, span_s: tuple[float, float] | None = None
) -> None:
    identity = identity_of(rec, span_s)
    remember_failure(ctx, ctx.store.record_member_fingerprint_failure, identity, UNREADABLE_MEMBER_RETRY)


def _record_probe_failure(ctx: PipelineContext, identity: FileIdentity) -> None:
    remember_failure(ctx, ctx.store.record_member_probe_failure, identity, UNREADABLE_MEMBER_RETRY)


def member_record(ctx: PipelineContext, path: str, *, with_frame_rate: bool = True) -> FileRecord | None:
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
        _record_probe_failure(ctx, probed_as)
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


def _member_intro_chapter_ms(ctx: PipelineContext, view: SeasonView, path: str) -> int | None:
    """:func:`_intro_chapter_ms` of a season member's record as :func:`member_record` reads it for the chapter step (no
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
            rec = member_record(ctx, path, with_frame_rate=False)
        except ProbeStalledError as exc:
            logger.debug("The season step leaves out {} for now: {}", os.path.basename(path), exc)
            return None
        length = _intro_chapter_ms(ctx, rec)
        if ctx.store.season_generation == generation:
            results.intro_chapter_ms[path] = length
        return length


def season_cant_say(ctx: PipelineContext, rec: FileRecord, compared: int, needed: int = MIN_SEASON_OPENINGS) -> bool:
    """Whether an earlier answer that leans on other episodes stays without their word: the one rule for every such
    answer. Fewer than ``needed`` of them can be compared now (their files or stored answers are gone), or a folder of
    the season can't be read. With that many to ask, they are asked again. A forced run keeps none
    (:func:`intro_decided_for`).
    """
    return compared < needed or bool(season_view(ctx, rec.canonical_path).unreadable)


def season_intro_chapter_limit(ctx: PipelineContext, canonical_path: str) -> int | None:
    """The season step for chapters: the intro-chapter limit for this episode.

    For an episode with an intro chapter, members of its group the store never saw, or saw with older chapter rules,
    are probed and stored, so the first one checked sees its whole group whichever it is. A member changed on disk
    since its record counts as having no intro chapter until its own run reads it again.

    Args:
        ctx: The job's context.
        canonical_path: Local path of one episode.

    Returns:
        This episode's limit (None: none applies, because the episode has no intro chapter or fewer than two others
        have one). While a folder of the season can't be read, the limit this episode's last decisions used.
    """
    view = season_view(ctx, canonical_path)
    if view.unreadable:
        rec = current_record(ctx, canonical_path)
        return ctx.store.get_intro_chapter_limit(rec.id)[1] if rec is not None else None
    if _member_intro_chapter_ms(ctx, view, canonical_path) is None:
        return None  # whatever the others have, so they aren't read
    lengths = [_member_intro_chapter_ms(ctx, view, path) for path in view.group().episodes if path != canonical_path]
    return intro_chapter_limit_ms([ms for ms in lengths if ms is not None])


def enabled_evidence(ctx: PipelineContext, rec: FileRecord) -> list[Candidate]:
    """A file's stored answers that count, as ``decide`` takes them: the enabled sources', without a server's markers
    made for an earlier file at its path (``Candidate.stale``)."""
    enabled = ctx.settings.ordered_enabled_sources()
    return [c for c in ctx.store.get_evidence(rec.id) if c.source.value in enabled and not c.stale]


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
    if marker.start_ms >= AFTER_A_SCENE_MS or marker.end_ms - marker.start_ms >= MIN_FILE_START_LENGTH_S * 1000:
        return True
    return not _HEARD_ONLY.issuperset(marker.decided_by)


def intros_known(ctx: PipelineContext, rec: FileRecord) -> Iterator[tuple[tuple[int, int], str, Marker]]:
    """The files of the show's other episodes whose intro can tell this one's, with their episode: the season's, the
    nearest first, then the other seasons'. All of the season, and not the group its sound is compared in: the titles
    can change partway through a long one (Pokémon)."""
    own = cast(tuple[int, int], season_and_episode(rec.canonical_path))
    view = season_view(ctx, rec.canonical_path)
    season = tuple(same_season(folder_video(rec.canonical_path), view.videos))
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


def season_intros(ctx: PipelineContext, rec: FileRecord) -> list[tuple[str, Marker]]:
    """The intros of the season's other episodes nearest to this one, one file for each, that can tell its titles by
    their pictures. None when fewer than ``MIN_SEASON_OPENINGS`` have one."""
    own = season_and_episode(rec.canonical_path)
    if rec.season_key is None or own is None:
        return []
    found: dict[tuple[int, int], tuple[str, Marker]] = {}
    for episode, path, intro in intros_known(ctx, rec):
        if episode[0] != own[0] or len(found) == MAX_PICTURED_EPISODES:
            break
        if MIN_KNOWN_TITLES_S * 1000 <= intro.end_ms - intro.start_ms <= MAX_INTRO_MS:
            found.setdefault(episode, (path, intro))
    return list(found.values()) if len(found) >= MIN_SEASON_OPENINGS else []


def stored_pictures(ctx: PipelineContext, rec: FileRecord, window: str) -> tuple[float, float, np.ndarray] | None:
    """A file's stored pictures: where they start, how long they last, and the pictures (``title_pictures.hashes``)."""
    stored = ctx.store.get_fingerprint(rec.id, window, algorithm=title_pictures.VERSION)
    return None if stored is None else (stored.start_s, stored.length_s, np.frombuffer(stored.points, dtype="<u8"))


def intro_pictures(ctx: PipelineContext, rec: FileRecord, intro: Marker) -> np.ndarray | None:
    """The stored pictures of a file's intro, None when they are of other times or weren't read."""
    stored = stored_pictures(ctx, rec, INTRO_PICTURES)
    if stored is None or (round(stored[0] * 1000), round((stored[0] + stored[1]) * 1000)) != (
        intro.start_ms,
        intro.end_ms,
    ):
        return None
    return stored[2]


def longest_in_step(runs: Sequence[Run]) -> list[Run]:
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


def intro_decided_for(ctx: PipelineContext, rec: FileRecord, *rules: Rule) -> Marker | None:
    """The file's stored intro (these rules decide one) when one of these rules decided it. A forced run checks the
    other episodes again instead."""
    if ctx.force:
        return None
    before = ctx.store.get_decisions(rec.id).get(MarkerType.INTRO)
    if before is None or before.status is not DecisionStatus.DECIDED or before.rule not in rules:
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


def season_signature(
    ctx: PipelineContext,
    paths: tuple[str, ...],
    matched: Mapping[str, FileRecord] | None = None,
    on_disk: dict[str, list] | None = None,
    rates: Mapping[str, float | None] | None = None,
    version: int = season_files.SEASON_AUDIO_VERSION,
) -> str:
    """What an answer is based on (``version``: the detector's, the current one unless a held answer's is asked): each
    file's identity, whether it has its fingerprint, its frame rate (a rate read later can make the file one to retime)
    and whether it has its retimed fingerprint (:func:`_fingerprints_item`).

    ``matched`` files (a detector run's) enter with the identity they were matched with, and with the frame rate they
    were matched at (``rates``, :class:`Matching`), so a sibling replaced, or whose rate was read, while the season was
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


class SeasonView:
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
        self.configs = server_configs(ctx)
        videos, unreadable = self._entry.once("videos", self._read_videos)
        self.videos: tuple[FolderVideo, ...] = videos
        self.unreadable: set[str] = set(unreadable)
        self._groups: dict[str, SeasonGroup] = {}
        self._previous: tuple[str, ...] | None = None

    def _read_videos(self) -> tuple[tuple[FolderVideo, ...], frozenset[str]]:
        unreadable: set[str] = set()
        folders = season_files.season_folders(self.canonical_path, self.configs, unreadable, self._ctx.seasons)
        self._entry.watch(folders)
        videos = tuple(video for folder in folders for video in season_files.folder_videos(folder, unreadable))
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

        return self._entry.once(f"other seasons than {folder_video(self.canonical_path).season}", read)

    def other_seasons_signature(self) -> str:
        """:func:`season_signature` of the show's other seasons."""
        results, key = self.results(), f"other seasons than {folder_video(self.canonical_path).season}"
        if key not in results.signatures:
            paths = tuple(path for files in self.other_seasons() for path in files)
            results.signatures[key] = season_signature(self._ctx, paths, on_disk=results.items)
        return results.signatures[key]

    def guard(self, key: str) -> threading.RLock:
        """The season's lock for one kind of :meth:`results` (``SeasonEntry.guard``)."""
        return self._entry.guard(key)

    def signature(self, path: str, version: int = season_files.SEASON_AUDIO_VERSION) -> str:
        """What an answer for ``path`` made from the files on disk now would be based on, by the detector's
        ``version`` (the current one unless a held answer's is asked; only the current one is cached)."""
        results = self.results()
        if version == season_files.SEASON_AUDIO_VERSION and path in results.signatures:
            return results.signatures[path]
        group = self.group(path)
        with self.guard("signatures:" + "\0".join(group.episodes)):
            results = self.results()
            if version != season_files.SEASON_AUDIO_VERSION:
                return season_signature(
                    self._ctx, self.signature_paths(path, group), on_disk=results.items, version=version
                )
            if path not in results.signatures:
                results.signatures[path] = season_signature(
                    self._ctx, self.signature_paths(path, group), on_disk=results.items
                )
            return results.signatures[path]

    def signature_paths(self, path: str, group: SeasonGroup) -> tuple[str, ...]:
        """The files an answer for ``path`` is made from: its group, and the previous season's when it is alone."""
        if path == self.canonical_path and len(group.episodes) == 1:
            return group.episodes + self.previous_season()
        return _signature_paths(path, group, self.configs, self.unreadable, self._ctx.seasons)


def files_of_the_season_before(view: SeasonView) -> tuple[str, ...] | None:
    """The previous season's files for an episode alone in its season, the one case matched with them; None for one with
    others of its own. Asking can add to ``view.unreadable``."""
    return view.previous_season() if len(view.group().episodes) == 1 else None


def season_view(ctx: PipelineContext, canonical_path: str) -> SeasonView:
    memo = ctx.run_memo(canonical_path)
    if "season" not in memo:
        if ctx.season_read_ahead is not None:
            ctx.season_read_ahead.reached(canonical_path)
        memo["season"] = SeasonView(ctx, canonical_path)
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

    Every episode of a season waits for the season's folders to be listed (``SeasonView``), which on a network disk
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
                    SeasonView(self._ctx, path)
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


def with_other_seasons(of_the_season: str, of_the_others: str) -> str:
    """The signature of an answer that depends on the show's other seasons (:func:`_whole_opening`): one that waits for
    them is due again when one of their files is fingerprinted or the times listed online change
    (:func:`looked_for_with`), one they completed isn't. :func:`season_audio_due` splits it."""
    return of_the_season + OTHER_SEASONS + of_the_others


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
    identity = identity_of(rec)
    if _probe_failed_lately(ctx, identity):
        return None
    try:
        probed = probe_media(rec.canonical_path, ffprobe=ctx.ffprobe)
    except ProbeStalledError as exc:
        logger.debug("Frame rate of {} unread for now: {}", os.path.basename(rec.canonical_path), exc)
        return None
    except ProbeError as exc:
        logger.debug("Frame rate of {} unknown: {}", os.path.basename(rec.canonical_path), exc)
        _record_probe_failure(ctx, identity)
        return None
    ctx.store.set_frame_rate(rec.id, probed.frame_rate, identity=(rec.size, rec.mtime_ns))
    return probed.frame_rate


def frame_rate_unread(ctx: PipelineContext, member: FileRecord) -> bool:
    """Whether a sibling's frame rate still has to be read (``member_record`` probes it), unless ffprobe failed on it
    lately."""
    return not ctx.store.get_frame_rate(member.id)[0] and not _probe_failed_lately(ctx, identity_of(member))


def may_be_a_first_part(opening: IntroSegment) -> bool:
    """Whether an opening can be the first part of titles the show's other seasons end (:func:`_whole_opening`)."""
    return opening.start_s < MAX_COMPLETED_START_S and opening.end_s - opening.start_s < MIN_FILE_START_LENGTH_S


def other_episodes(
    ctx: PipelineContext, view: SeasonView, target: str, points: Mapping[str, np.ndarray]
) -> list[np.ndarray]:
    """The fingerprints of a show's other episodes: the season's as they are given, then those of its other seasons, the
    nearest first."""
    others = {path: cached_points(ctx, current_record(ctx, path)) for files in view.other_seasons() for path in files}
    return of_one_file_each(target, {**points, **{path: p for path, p in others.items() if p is not None}})


def of_one_file_each(target: str, points: Mapping[str, np.ndarray]) -> list[np.ndarray]:
    """The fingerprints of every episode but this one, one file for each."""
    episodes = {season_and_episode(path) or path: found for path, found in points.items()}
    episodes.pop(season_and_episode(target) or target, None)
    return list(episodes.values())


class StoredRun(NamedTuple):
    """The detector run stored beside a file's answer, as one string (:meth:`to_text`).

    Attributes:
        signature: What it was matched with: the season's signature, and what it says of the show's other seasons
            (:func:`with_other_seasons`).
        listened: What was listened to where intros are listed (:func:`listened_mark`, "" when nothing is); None for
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
    def from_text(cls, text: str) -> StoredRun:
        """The parts of :meth:`to_text`."""
        stored, _sep, failed_at = text.partition(_OPENING_UNREAD)
        matched, _sep, reads = stored.partition(_NAME_READ)
        signature, marked, listened = matched.partition(_LISTENED)
        return cls(signature, listened if marked else None, reads, failed_at)


def stored_run(ctx: PipelineContext, rec: FileRecord) -> StoredRun:
    return StoredRun.from_text(ctx.store.get_detector_run(rec.id, Source.SEASON_AUDIO) or "")


def previous_season_points(
    ctx: PipelineContext, records: dict[str, FileRecord], previous_files: Sequence[str]
) -> dict[str, np.ndarray]:
    """The previous season's files a lone episode is matched with: current records with a cached fingerprint that
    isn't empty (each record is added to ``records``)."""
    previous: dict[str, np.ndarray] = {}
    for path in previous_files:
        member = current_record(ctx, path)
        cached = cached_points(ctx, member)
        if member is not None and cached is not None and len(cached):
            records[path], previous[path] = member, cached
    return previous
