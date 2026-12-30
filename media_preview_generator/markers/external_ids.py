"""External ids for online lookups: parsed from the path, completed from server metadata."""

from __future__ import annotations

import functools
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ..marker_types import MediaIds

# tmdb/tvdb are bare digits; imdb requires the "tt" prefix. The optional "(?:tt)?" on the
# shared value group lets `_ids_in` detect and reject a scheme/value mismatch (e.g. a stray
# "{tmdb-tt0114709}") instead of silently accepting a malformed id.
# "[-=]" also accepts Emby-style "[tmdbid=862]".
_ID_RE = re.compile(r"[\{\[](tmdb|tvdb|imdb)(?:id)?[-=]((?:tt)?\d+)[\}\]]", re.IGNORECASE)
# The SxxEyy of a file name, title or search: the season is group 1, the episode group 2. Both take up to 4 digits for
# year seasons and long-running shows ("S2024E13"); anchored so a bare digit run never spills over.
EPISODE_CODE_RE = re.compile(r"(?<![a-z0-9])s(\d{1,4})e(\d{1,4})(?![0-9])", re.IGNORECASE)
# Non-English season-folder words: Spanish/Portuguese "Temporada", Italian "Stagione", Dutch "Seizoen",
# Polish "Sezon", Swedish "Säsong", Danish "Sæson" (accent optional -- some filesystems/muxers drop it),
# Finnish "Kausi". A bare "S01"-style folder (no word at all) is also a season folder.
_SEASON_DIR_RE = re.compile(
    r"^(?:season|series|staffel|saison|temporada|stagione|seizoen|sezon|s[äa]song|s(?:æ|ae)son|kausi)\s*\d{1,4}$"
    r"|^s\d{1,4}$"
    r"|^specials$",
    re.IGNORECASE,
)
_TRAILING_NUMBER_RE = re.compile(r"(\d{1,4})$")
# Which id names a show folder's show when its name carries several (``show_key``).
_SHOW_ID_ORDER = ("tvdb", "tmdb", "imdb")
# The full air date of a daily or talk show's episode ("Show - 2024-01-15.mkv", "Show.2024.01.15.mkv"): year, month and
# day are groups 1 to 3. Only a real month and day, so a version or build number isn't one; a bare year never matches.
AIR_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-._](0[1-9]|1[0-2])[-._](0[1-9]|[12]\d|3[01])(?!\d)")
# Plex "extra" suffixes (immediately before the extension) and an extras-folder name as the
# immediate PARENT folder never get ids — they're not the primary feature file the online
# sources describe, and Sonarr/Radarr never carry markers for them either. Only the parent is
# checked (not every ancestor): ids themselves only ever come from the parent or the grandparent
# above a season folder, so a same-named ancestor further up (e.g. a library category folder
# literally called "Other" or "Shorts") can never contribute an id anyway — checking it for
# "is this an extras folder" would only produce false positives, never real protection.
_EXTRA_SUFFIX_RE = re.compile(
    r"-(trailer|featurette|behindthescenes|deleted|interview|scene|short|other|sample)$", re.IGNORECASE
)
_EXTRAS_FOLDER_NAMES = frozenset(
    {
        "trailers",
        "featurettes",
        "extras",
        "behind the scenes",
        "deleted scenes",
        "interviews",
        "scenes",
        "shorts",
        "other",
        "samples",
    }
)


def _ids_in(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for scheme, value in _ID_RE.findall(text):
        scheme = scheme.lower()
        is_tt = value.lower().startswith("tt")
        if (scheme == "imdb") != is_tt:
            continue  # scheme/value shape mismatch (e.g. "{tmdb-tt...}", "{imdb-123}") -> ignore
        digits = value[2:] if is_tt else value
        if int(digits) == 0:
            continue  # "0" is not a real id (matches ids_from_server_dict's rejection of "0")
        found.setdefault(scheme, value.lower() if scheme == "imdb" else value)
    return found


def _path_parts(canonical_path: str) -> list[str]:
    return [p for p in canonical_path.replace("\\", "/").split("/") if p]


def _is_extra(stem: str, folders: list[str]) -> bool:
    if _EXTRA_SUFFIX_RE.search(stem):
        return True
    return any(folder.strip().lower() in _EXTRAS_FOLDER_NAMES for folder in folders[-1:])


def is_season_folder(name: str) -> bool:
    """Whether a folder name is a season folder.

    Matches ``Season 01``, ``Series 2``, ``Staffel 3``, ``Saison 4``, ``Temporada 5``, ``Stagione 6``,
    ``Seizoen 7``, ``Sezon 8``, ``Säsong 9``, ``Sæson 10``, ``Kausi 11``, a bare ``S01``, or ``Specials``.

    Args:
        name: One folder name.

    Returns:
        True for a season folder.
    """
    return bool(_SEASON_DIR_RE.match(name))


def season_folder_number(name: str) -> int | None:
    """The season a season folder is named for (:func:`is_season_folder`).

    Args:
        name: One folder name.

    Returns:
        Its number (``Season 02`` and ``S2`` are 2), 0 for ``Specials``, None for a name that isn't a season folder.
    """
    if not is_season_folder(name):
        return None
    digits = _TRAILING_NUMBER_RE.search(name)
    return int(digits.group(1)) if digits else 0


def season_label(season: int) -> str:
    """What a season is called on a page and in a job's name.

    Args:
        season: The season number.

    Returns:
        ``Season 2``, or ``Specials`` for season 0.
    """
    return "Specials" if season == 0 else f"Season {season}"


def show_folder(canonical_path: str) -> str:
    """The folder of an episode's show.

    Args:
        canonical_path: The episode's path (``/`` separators).

    Returns:
        Its season folder's parent, or its own folder when episodes sit straight in the show folder.
    """
    folder = os.path.dirname(canonical_path)
    return os.path.dirname(folder) if is_season_folder(os.path.basename(folder)) else folder


def show_key(name: str) -> tuple[str, str]:
    """What names a show folder's show: the first id its name carries of tvdb, tmdb and imdb (``{tvdb-…}``,
    ``[tmdbid=…]``, ...), else its name without id tags, ignoring case and spacing. One key per folder, so "the same
    show" is an equivalence: two folders are it or aren't, whichever of them is asked from.

    Args:
        name: A show folder's name.

    Returns:
        ``(scheme, value)``, or ``("name", bare name)``.
    """
    ids = _ids_in(name)
    for scheme in _SHOW_ID_ORDER:
        if scheme in ids:
            return scheme, ids[scheme]
    return "name", _bare_name(name)


class FolderNames:
    """A folder's entry names, joined once for :func:`same_show_names`' scan (a TV library's folder, listed for every
    season of a job, can hold thousands of shows)."""

    def __init__(self, entries: Iterable[str]) -> None:
        listed = list(entries)
        self.text = "\n".join(entry for entry in listed if "\n" not in entry)
        self.with_newline = [entry for entry in listed if "\n" in entry]

    def names(self) -> list[str]:
        """Every entry name."""
        return (self.text.split("\n") if self.text else []) + self.with_newline


def same_show_names(name: str, entries: Iterable[str] | FolderNames) -> list[str]:
    """The entries of a folder that are the same show as ``name`` (the same :func:`show_key`).

    Only an entry holding the key's id, or the longest word of the name (one with a letter, so not the year), can be:
    the rest aren't parsed (a TV library's folder can hold thousands of shows).

    Args:
        name: A show folder's name.
        entries: Names in another folder, or its :class:`FolderNames`.

    Returns:
        The matching entries.
    """
    key = show_key(name)
    if key[0] == "name":
        words = _ID_RE.sub(" ", name).split()  # as spelled: a casefolded "ß" is "ss", which "ß" doesn't match
        lettered = [word for word in words if any(ch.isalpha() for ch in word)] or words
        hint = max(lettered, key=len) if lettered else ""
    else:
        hint = key[1]
    folder = entries if isinstance(entries, FolderNames) else FolderNames(entries)
    if not hint:
        return [entry for entry in folder.names() if show_key(entry) == key]
    could_be = re.compile(re.escape(hint), re.IGNORECASE)
    # One scan of the listing joined by newlines, then each hit's line (a name holding a newline is checked alone).
    text = folder.text
    line_starts = sorted({text.rfind("\n", 0, hit.start()) + 1 for hit in could_be.finditer(text)})
    found = [_line_at(text, at) for at in line_starts]
    found += folder.with_newline
    return [entry for entry in found if show_key(entry) == key]


def _line_at(text: str, start: int) -> str:
    end = text.find("\n", start)
    return text[start:] if end < 0 else text[start:end]


def _bare_name(name: str) -> str:
    return " ".join(_ID_RE.sub(" ", name).split()).casefold()


def is_extra(canonical_path: str) -> bool:
    """Whether a file is Plex-style extra content rather than an episode or a feature.

    Extras are recognised by a filename suffix (``-trailer``, ``-featurette``, ``-behindthescenes``, ``-deleted``,
    ``-interview``, ``-scene``, ``-short``, ``-other``, ``-sample``) or by an extras folder name (``Trailers``,
    ``Extras``, ``Deleted Scenes``, ...) as the file's immediate parent.

    Args:
        canonical_path: The file's path (``/`` or ``\\`` separators).

    Returns:
        True for an extra.
    """
    parts = _path_parts(canonical_path)
    return bool(parts) and _is_extra(os.path.splitext(parts[-1])[0], parts[:-1])


@functools.lru_cache(maxsize=8192)  # a season's checks ask for the same names about a hundred times a file
def ids_from_path(canonical_path: str) -> MediaIds:
    """Parse ids, season and episode from a TRaSH/Jellyfin-style path.

    Episodes read ids ONLY from the immediate show folder — the parent, or the grandparent when
    the parent is a season-like folder (``Season NN``, ``Series NN``, ``Specials``). An id further
    up the tree (e.g. a franchise-level folder above a spin-off's own show folder) is never used:
    every online source wants THIS show's id, not an ancestor's. Ids in the episode's own filename
    belong to the episode, not the series, and are never used either.

    Movies read the filename and its immediate parent folder only, and only become "movie" when a
    tmdb or imdb token is present AND no tvdb token was seen in either place — a tvdb token usually
    means this is actually a TV file whose SxxEyy just didn't parse (absolute/anime numbering, a
    daily dated episode, ...), and guessing "movie" there would route the wrong online source.

    Files recognised as Plex "extra" content (trailers, featurettes, behind-the-scenes, ... by
    filename suffix, or an extras name as the immediate parent folder) never get ids — they
    aren't the primary feature/episode file the online sources describe.
    """
    parts = _path_parts(canonical_path)
    if not parts:
        return MediaIds()
    filename = parts[-1]
    folders = parts[:-1]
    stem = os.path.splitext(filename)[0]
    if _is_extra(stem, folders):
        return MediaIds()

    m = EPISODE_CODE_RE.search(stem)
    if m:
        season, episode = int(m.group(1)), int(m.group(2))
        found = _ids_in(os.path.basename(show_folder("/".join(parts))))
        return MediaIds("episode", found.get("tmdb"), found.get("imdb"), found.get("tvdb"), season, episode)

    if AIR_DATE_RE.search(stem):
        return MediaIds()  # a film isn't named by a full date: never guess "movie" from a nearby id

    found = _ids_in(filename)
    if folders:
        for k, v in _ids_in(folders[-1]).items():
            found.setdefault(k, v)
    if (found.get("tmdb") or found.get("imdb")) and not found.get("tvdb"):
        return MediaIds("movie", found.get("tmdb"), found.get("imdb"))  # movies: tvdb is a different id space
    return MediaIds()


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def ids_from_server_dict(raw: dict | None) -> MediaIds:
    """Normalise a ``MediaServer.get_external_ids`` result.

    Only ``movie``/``episode`` kinds carry ids through — an unrecognised kind (a show/series item
    itself, a trailer, ...) returns a fully empty :class:`MediaIds` rather than a partial one, so a
    caller can never accidentally publish ids for the wrong kind of item.
    """
    if not isinstance(raw, dict):
        return MediaIds()
    if raw.get("kind") not in ("movie", "episode"):
        return MediaIds()

    def _s(key: str) -> str | None:
        value = raw.get(key)
        if value is None:
            return None
        text = str(value).strip()
        return text if text and text != "0" else None

    return MediaIds(raw["kind"], _s("tmdb"), _s("imdb"), _s("tvdb"), _int(raw.get("season")), _int(raw.get("episode")))


# ``ServerIdentity.episode_order`` when the server has an order but this app couldn't read it (not "the default").
ORDER_UNKNOWN = "?"


@dataclass(frozen=True)
class ServerIdentity:
    """What a server says about an episode beyond its ids: TheTVDB's id for it, the order its numbers follow, and
    whether the file holds more than one episode."""

    ids: MediaIds
    episode_tvdb: str | None = None
    episode_order: str | None = None
    multi_episode: bool = False

    def usable_episode_tvdb(self) -> str | None:
        """TheTVDB's id for the episode, when TheIntroDB can be asked by it: the server gave one, and it isn't the
        series' own id (a server that fills the episode slot with the show's id)."""
        return self.episode_tvdb if self.episode_tvdb and self.episode_tvdb != self.ids.tvdb else None


def server_identity(raw: dict | None) -> ServerIdentity:
    """Normalise a ``MediaServer.get_external_ids`` result with the episode identity fields.

    Any field the server didn't give is None (or False), which callers read as "can't tell".
    """
    ids = ids_from_server_dict(raw)
    if not isinstance(raw, dict):
        return ServerIdentity(ids)
    tvdb = str(raw.get("episode_tvdb") or "").strip()
    order = str(raw.get("episode_order") or "").strip()
    return ServerIdentity(
        ids,
        tvdb if tvdb.isascii() and tvdb.isdigit() and int(tvdb) > 0 else None,
        order or None,
        raw.get("multi_episode") is True,
    )


# The episode code that starts a name's run of episode numbers, and each further one in the run: "S01E01-E02",
# "S01E01E02", "S01E01 E02", "S01E01+E02", "S01E01xE02", "S01E01 & E02", "S01E01-S01E02", or a bare "S01E01-02" /
# "S01E01+02" (up to 3 digits, not followed by a letter, a digit or ".digit" as in "-5.1", and above the episode
# before). "-720p", "-4K", "-10bit" and "-2024" are not episodes.
_FIRST_EPISODE_RE = re.compile(r"s(\d{1,4})e(\d{1,4})", re.IGNORECASE)
_NEXT_EPISODE_RE = re.compile(
    r"(?:([-_ .&+x]*)(?:s\d{1,4})?e(\d{1,4})|([-+])(\d{1,3})(?![0-9a-z]|\.\d))", re.IGNORECASE
)


def _episode_run(name: str, code: re.Match[str]) -> tuple[list[int], int]:
    """The episode numbers of the run that ``code`` starts in a file name, and where the run ends."""
    numbers, dashed, at = [int(code[2])], False, code.end()
    while found := _NEXT_EPISODE_RE.match(name, at):
        if found[2] is None and int(found[4]) <= numbers[-1]:
            break
        number = int(found[2] or found[4])
        if number != numbers[-1]:
            numbers.append(number)
            dashed = "-" in (found[1] or found[3] or "")
        at = found.end()
    if len(numbers) == 2 and dashed and numbers[1] > numbers[0]:
        numbers = list(range(numbers[0], numbers[1] + 1))
    return numbers, at


def episode_numbers(name: str) -> tuple[int, ...]:
    """The episodes a file name says it holds: its first run of episode codes, then any later run of the same season
    ("S01E01 - Title - S01E02-E03 - Title").

    Two numbers joined by a dash are a range ("E04-E06" is 4, 5 and 6); otherwise each one is listed ("E04E05"). A
    number repeated ("S09E14 - S09E14") counts once.

    Args:
        name: The file's name, with or without its extension.

    Returns:
        The numbers in the order named; empty when the name holds no episode code.
    """
    first = _FIRST_EPISODE_RE.search(name)
    if first is None:
        return ()
    numbers, at = _episode_run(name, first)
    while code := EPISODE_CODE_RE.search(name, at):
        run, at = _episode_run(name, code)
        if int(code[1]) == int(first[1]):
            numbers += [number for number in run if number not in numbers]
    return tuple(numbers)


def is_multi_episode_file(canonical_path: str) -> bool:
    """Whether the file name holds more than one episode."""
    stem = os.path.splitext(os.path.basename(canonical_path))[0]
    return len(set(episode_numbers(stem))) > 1 or len(set(EPISODE_CODE_RE.findall(stem))) > 1


def merge_ids(primary: MediaIds, fallback: MediaIds) -> MediaIds:
    """Field-wise merge: primary wins; kind comes from whichever side knows it (primary first)."""
    kind = primary.kind if primary.kind != "unknown" else fallback.kind
    return MediaIds(
        kind,
        primary.tmdb or fallback.tmdb,
        primary.imdb or fallback.imdb,
        primary.tvdb or fallback.tvdb,
        primary.season if primary.season is not None else fallback.season,
        primary.episode if primary.episode is not None else fallback.episode,
    )
