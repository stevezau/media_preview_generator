"""Which video files make up a season: its folders, the group a file is matched in, the season before it, and the
version season audio answers are stored under.
"""

from __future__ import annotations

import errno
import os
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from loguru import logger

from ...utils import VIDEO_EXTENSIONS
from ..changes import EVERYTHING, Change
from ..external_ids import FolderNames, ids_from_path, is_extra, same_show_names, season_folder_number
from ..missing import library_folders
from ..season_cache import SeasonCache
from . import end_picture

if TYPE_CHECKING:
    from ...servers.base import ServerConfig
    from ..pipeline_context import PipelineContext


# The season step's own version, stored with its answers: raise it with any change that can alter an answer (the
# matcher, the guards, how a group is picked or retimed, what is read for the show's name), so older answers can be told
# apart. A raise alone reads no file again: older answers are kept until the user redoes older results
# (``markers.versions``) or forces a run, or the season's files change.
SEASON_AUDIO_VERSION = 22
# What an answer is stored under: this version, and the end-picture check's (the guard's ``end_picture.CHECK_VERSION``)
# past its first, so a new check makes every stored answer older too, for its next run and for the re-run of answers
# from an older version (``markers.versions``): a change to the check alone needs only the check's version. The check's
# first version adds nothing: answers stored before it counted stay current.
_CHECK_VERSION_STEP = 1_000


def season_answer_version(season_version: int, check_version: int) -> int:
    """What a season audio answer made at these two versions is stored under."""
    return season_version + (check_version - 1) * _CHECK_VERSION_STEP


SEASON_AUDIO_ANSWER_VERSION = season_answer_version(SEASON_AUDIO_VERSION, end_picture.CHECK_VERSION)
# What each version above can change (``changes``): a redo reads only those files. It is all that makes an older answer
# due on a redo (``season.season_audio_due`` only holds it).
SEASON_AUDIO_CHANGES: dict[int, Change] = {4022: EVERYTHING}
# How many files of the previous season are asked for an episode alone in its season (their hint was right for 48 of 82
# such episodes, wrong for 10), and the most episodes of a season compared, the nearest by number: a cost limit, as a
# flat folder can hold hundreds.
MAX_PREVIOUS_SEASON_FILES = 4
MAX_GROUP_EPISODES = 40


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


def folder_video(path: str) -> FolderVideo:
    ids = ids_from_path(path)
    return FolderVideo(path, ids.season, ids.episode)


# Errors that say a disk is there but can't be read right now (a stale or hung network mount, a failing disk): the
# season can't be told until it reads again. Any other error (not a folder, no permission) is lasting, and the folder is
# taken as holding nothing of the season.
_PASSING_ERRNOS = frozenset({errno.ESTALE, errno.EIO, errno.ENOTCONN, errno.ETIMEDOUT, errno.EHOSTDOWN})
# How often the same folder's trouble is logged (a season on a stale disk is asked about on every episode's run).
_LOG_AGAIN_AFTER_S = 3600.0
_logged_at: dict[str, float] = {}


def log_once_in_a_while(folder: str, message: str, *args: object, warning: bool = False) -> None:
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
        log_once_in_a_while(folder, "Season audio can't list {}: {}", folder, exc, warning=True)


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
                folder_video(entry.path)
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
    folder, own = os.path.dirname(canonical_path), folder_video(canonical_path).season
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


def sample(season_files: Sequence[str]) -> list[str]:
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


def server_configs(ctx: PipelineContext) -> list[ServerConfig]:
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
    target = folder_video(canonical_path)
    members = same_season(target, listed)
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
    return len(same_season(folder_video(canonical_path), listed))


def same_season(target: FolderVideo, videos: Sequence[FolderVideo]) -> dict[str, FolderVideo]:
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
    number = folder_number if folder_number is not None else folder_video(canonical_path).season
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


def season_and_episode(path: str) -> tuple[int, int] | None:
    """The season and episode number in a file's name, or None when it names no single episode."""
    video = folder_video(path)
    return None if video.season is None or video.episode is None else (video.season, video.episode)
