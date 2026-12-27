"""A season's pairs of episodes matched, with each pair's runs cached, and the end-picture check on what they share."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, cast

import numpy as np

from ...marker_types import Source
from ...shutdown import is_shutting_down
from ..progress import WorkerProgress
from ..speed import playback_speed
from ..store_rows import EndPictureKey
from . import end_picture, title_pictures
from .fingerprint import cached_fingerprint, points_of
from .matcher import IntroCandidate, IntroSegment, Run
from .season_clock import RETIMED_TO, SeasonClock, clock_by_audio, heard_in, season_clock, speeds_pair_version
from .season_matching import season_pair_runs, slow_to_match
from .season_members import fingerprint_failed_lately, identity_of, previous_season_points

if TYPE_CHECKING:
    from ..pipeline_context import PipelineContext
    from ..store_rows import FileRecord

# How much of a file is decoded at once for its pictures.
_PICTURES_AT_ONCE_S = 60.0
# A file the end-picture check couldn't read (an error, a non-zero exit, a timeout) isn't read for it again for this
# long while unchanged: a bad partner would otherwise hold a worker for up to 150 s on every sibling's run.
END_PICTURE_RETRY = timedelta(days=1)


class RetimedUnmadeError(Exception):
    """A file of the group needs a retimed fingerprint that isn't made yet (``needs_worker``: ffmpeg is a worker's
    job)."""


def cached_retimed(ctx: PipelineContext, rec: FileRecord, member: FileRecord, factor: float) -> np.ndarray | None:
    """A group file's cached retimed fingerprint for ``needs_worker``: None for a sibling ffmpeg failed on lately (the
    step leaves it out).

    Raises:
        RetimedUnmadeError: It isn't made yet.
    """
    stored = cached_fingerprint(ctx.store, member, factor)
    if stored is not None:
        return points_of(stored)
    if member.id != rec.id and fingerprint_failed_lately(ctx, member):
        return None
    raise RetimedUnmadeError(os.path.basename(member.canonical_path))


@dataclass(frozen=True)
class Matching:
    """What one episode's season step matches: its files in matching order, their points at the group's speed, the
    clock, the source an answer is stored as, the previous season's files it was matched with (a lone episode), and
    the frame rate each audible file was matched at (the answer's signature names these, not rates read later)."""

    files: list[str]
    points: dict[str, np.ndarray]
    clock: SeasonClock
    source: Source
    previous: tuple[str, ...] = ()
    rates: dict[str, float | None] = field(default_factory=dict)


class SlowPairError(Exception):
    """A pair not matched yet is too slow for a checking thread (``needs_worker``: matching it is a worker's job)."""


def cached_runs(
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
        SlowPairError: ``inline`` and the pair isn't cached yet and :func:`slow_to_match`.
    """
    rec_a, rec_b = records[first], records[second]
    cached = ctx.store.get_season_pair(rec_a.id, rec_b.id, version)
    if cached is not None:
        return [Run(*run) for run in cached]
    if inline and slow_to_match(a, b):
        raise SlowPairError(f"{os.path.basename(first)} and {os.path.basename(second)}")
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


def match_season(
    ctx: PipelineContext,
    rec: FileRecord,
    records: dict[str, FileRecord],
    points: Mapping[str, np.ndarray],
    *,
    group_size: int,
    previous_files: Sequence[str] | None,
    retimed: Callable[[FileRecord, float], np.ndarray | None],
    inline: bool = False,
) -> Matching | None:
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
        previous_files: The previous season's files (:func:`files_of_the_season_before`); None for an episode with
            others of its own season.
        retimed: A file's fingerprint retimed by a factor.
        inline: On a checking thread (``needs_worker``): a pair too slow for it isn't matched.

    Returns:
        The matching, or None when there is nothing to match (this episode is silent, or has no audible partner).

    Raises:
        SlowPairError: ``inline``, and telling a file's speed needs a pair too slow for a checking thread.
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
        previous = previous_season_points(ctx, records, previous_files or ())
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
        side = RETIMED_TO[cast(float, by_rate.speed)] if retimed_side else 0
        own = stretched[path] if retimed_side else audible[path]
        first = order(path) < order(reference)
        pair = (path, reference) if first else (reference, path)
        version = speeds_pair_version(side, 0) if first else speeds_pair_version(0, side)
        a, b = (own, audible[reference]) if first else (audible[reference], own)
        return heard_in(cached_runs(ctx, records, *pair, a, b, version, inline=inline), own, first=first)

    references = [path for path in matched if playback_speed(rates[path]) == by_rate.speed]
    clock = clock_by_audio(
        SeasonClock(by_rate.speed, {path: f for path, f in by_rate.factors.items() if path in stretched}),
        references,
        heard,
    )
    matched.update({path: stretched[path] for path in clock.factors})
    files = sorted(matched, key=order)
    return Matching(files, matched, clock, source, tuple(previous), rates)


class EndPictureUncheckedError(Exception):
    """A cluster's end picture isn't checked yet and the check was asked not to decode (``needs_worker``)."""


class EndPictures:
    """The end-picture check (:mod:`end_picture`) of one episode's clusters, each partner's share cached in markers.db
    per file pair and stretch.

    With ``decode`` off (``season_audio_needs_worker``), a share not cached yet raises
    :class:`EndPictureUncheckedError` instead: decoding is a worker's job. A forced re-detect reads no cached share and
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
                        raise EndPictureUncheckedError(os.path.basename(self._target.canonical_path))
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
        failed_at = self._ctx.store.end_picture_failed_at(identity_of(rec))
        return failed_at is not None and self._ctx.now() - failed_at < END_PICTURE_RETRY

    def _record_failure(self, rec: FileRecord, failure: end_picture.ReadFailedError) -> None:
        # A GPU attempt's failure isn't the file's: remembered, it refused the worker's CPU rerun. Nor is a partner only
        # this worker's node can't see: other workers would skip it for a day. A stop kills ffmpeg with the app.
        if failure.gpu_attempt or failure.not_visible or is_shutting_down():
            return
        now = self._ctx.now()
        self._ctx.store.record_end_picture_failure(identity_of(rec), now, forget_before=now - END_PICTURE_RETRY)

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
