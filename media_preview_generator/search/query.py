"""Parse Preview Inspector search strings into normalised query objects.

The user types things like:

* ``"the boys s01e01"`` — show name + season/episode hint
* ``"the.boys.s01e01.1080p.web.h264-rarbg"`` — release-style filename paste
* ``"the boys 1x01"`` — alternate season/episode notation
* ``"wonder boys"`` — movie title only

Vendors substring-match whatever they are given, so passing the raw string
returns every "Boys" item for "the boys s01e01" and nothing for a release
name with tags glued to the title.

:class:`SearchQuery` does the parsing once. Every vendor adapter sees
``query.title``, ``query.season``, ``query.episode``, and
``query.tokens`` instead of the raw mess.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from ..utils import VIDEO_EXTENSIONS

# Matches S01E01, s1e1, S01E001, S00E00, etc. Captures season + episode. A file holding several episodes
# (S01E01E02, S01E01-E02) is one marker; the first episode is the one kept.
_SEASON_EPISODE_RE = re.compile(r"\b[Ss](\d{1,3})[Ee](\d{1,4})(?:-?[Ee]\d{1,4})*\b")
# Matches 1x01, 12x345 — alternate notation common in older release names.
_ALT_SEASON_EPISODE_RE = re.compile(r"\b(\d{1,3})[xX](\d{1,4})\b")
# Release-style separators that should be treated as spaces when
# cleaning the title (so "the.boys" → "the boys").
_TITLE_SEPARATORS = re.compile(r"[._]+")
# Release tags found at the end of a pasted file name. Entries with a space are two-word tags ("web-dl", "h.264",
# "5.1") that separator normalisation has already split into two words. Most can't be part of a title; the ones that
# can are listed again in ``_TITLE_WORDS``.
_JUNK_TOKENS = frozenset(
    {
        "1080p",
        "2160p",
        "720p",
        "480p",
        "web",
        "webrip",
        "webdl",
        "web dl",
        "bluray",
        "blu ray",
        "bdrip",
        "brrip",
        "hdrip",
        "hdtv",
        "dvdrip",
        "x264",
        "x265",
        "h264",
        "h265",
        "h 264",
        "h 265",
        "hevc",
        "avc",
        "aac",
        "ac3",
        "dts",
        "eac3",
        "atmos",
        "ddp5",
        "ddp7",
        "remux",
        "proper",
        "repack",
        "extended",
        "uncut",
        "rarbg",
        "yify",
        "yts",
        "ettv",
        "eztv",
        "10bit",
        "8bit",
        "hdr",
        "hdr10",
        "dv",
        "sdr",
        "5 1",
        "7 1",
        "2 0",
        "ddp5 1",
        "ddp7 1",
        "ddp2 0",
        "dd5 1",
        "dd2 0",
        "aac2 0",
        "aac5 1",
    }
)
# Tags that are also words or numbers of real titles ("Madame Web", "2.0"). A tail made only of these (and of words
# guessed to be a release group) is kept as part of the title.
_TITLE_WORDS = frozenset({"web", "proper", "extended", "uncut", "2 0", "5 1", "7 1"})
# A release year: in brackets anywhere, or bare where the release tags of a file name start.
_BRACKETED_YEAR_RE = re.compile(r"[(\[]((?:19|20)\d\d)[)\]]")
_BARE_YEAR_RE = re.compile(r"(?:19|20)\d\d")


@dataclass(frozen=True)
class SearchQuery:
    """Normalised representation of a Preview Inspector search string.

    Attributes:
        raw: The input string verbatim (for logging/echo).
        title: Cleaned title — separators normalised to spaces; the file
            extension, release tags, release year and anything after an
            episode marker stripped; lowercased. e.g. for
            ``"the.boys.s01e01.1080p.web.h264-rarbg"`` this is
            ``"the boys"``.
        season: Season number if a S##E## or NxN pattern was present.
        episode: Episode number if a S##E## or NxN pattern was present.
        tokens: Tuple of lowercase title tokens for ranking. e.g.
            ``("the", "boys")``.
        title_with_year: ``title`` with the release year left in, for
            ranking a title that ends in a year-like number
            ("Blade Runner 2049"). None when no year was taken out.
    """

    raw: str
    title: str
    season: int | None
    episode: int | None
    tokens: tuple[str, ...]
    title_with_year: str | None = None

    @classmethod
    def parse(cls, text: str | None) -> SearchQuery:
        """Parse ``text`` into a :class:`SearchQuery`.

        Empty / whitespace-only input yields a query with empty
        ``title`` and ``tokens`` — callers should treat that as "no
        search to run" and return early.
        """
        raw = text or ""
        stem, extension = os.path.splitext(raw.strip())
        # Normalise separators FIRST so the regex picks up "S01E01"
        # whether it arrived as "the.boys.s01e01" or "the boys s01e01".
        normalised = _TITLE_SEPARATORS.sub(" ", stem if extension.lower() in VIDEO_EXTENSIONS else raw).strip()

        season: int | None = None
        episode: int | None = None
        # Try canonical S##E## notation first; fall back to NxN.
        marker = _SEASON_EPISODE_RE.search(normalised) or _ALT_SEASON_EPISODE_RE.search(normalised)
        marker_follows_title = False
        if marker:
            season, episode = int(marker.group(1)), int(marker.group(2))
            # What follows the marker is an episode title and release tags, and no server lists an episode under
            # either, so only the show name before it is searched for.
            before = _words(normalised[: marker.start()])
            marker_follows_title = bool(before)
            words = before or _words(normalised[marker.end() :])
        else:
            words = _words(normalised)

        end = _release_tail_start(words)
        tags_follow = end < len(words) or marker_follows_title
        words = words[:end]

        with_year = [_BRACKETED_YEAR_RE.sub(r"\1", word) for word in words]
        without_year = [word for word in words if not _BRACKETED_YEAR_RE.fullmatch(word)]
        if tags_follow and len(without_year) == len(words) and words and _BARE_YEAR_RE.fullmatch(words[-1]):
            without_year = words[:-1]
        if not without_year:  # the year is all there is ("1917")
            without_year = with_year

        cleaned = " ".join(without_year).lower()
        cleaned_with_year = " ".join(with_year).lower()

        return cls(
            raw=raw,
            title=cleaned,
            season=season,
            episode=episode,
            tokens=tuple(cleaned.split()),
            title_with_year=cleaned_with_year if cleaned_with_year != cleaned else None,
        )

    @property
    def has_episode(self) -> bool:
        """True when the user expressed an interest in a specific episode."""
        return self.season is not None and self.episode is not None

    @property
    def is_empty(self) -> bool:
        """True when there's nothing meaningful to search for."""
        return not self.title and not self.tokens


def _words(text: str) -> list[str]:
    """Split on spaces and hyphens: a release group arrives glued to a codec ("h264-rarbg", "x265-NTb")."""
    return [part for word in text.split() for part in word.split("-") if part]


def _release_tail_start(words: list[str]) -> int:
    """Where the release tags at the end of ``words`` start; ``len(words)`` when there are none to strip.

    Only the right edge is looked at, and the first word is never part of the tail, so "Boys State" and all-caps
    titles ("LOST") survive. The tail as a whole must hold a tag that can't be a title word, so "Madame Web" and
    "Dark Web IMAX" stay whole while "the boys 1080p web" loses both.

    Args:
        words: The query's words, in order.

    Returns:
        The index of the tail's first word.
    """
    end = len(words)
    certain = False
    while end > 1:
        if _is_junk(words[end - 1], words[end - 2]):
            tag, width = words[end - 1].lower().strip("[]()"), 1
        elif end > 2 and " ".join(words[end - 2 : end]).lower() in _JUNK_TOKENS:
            tag, width = " ".join(words[end - 2 : end]).lower(), 2
        else:
            break
        certain = certain or (tag in _JUNK_TOKENS and tag not in _TITLE_WORDS)
        end -= width
    return end if certain else len(words)


def _is_junk(token: str, previous: str) -> bool:
    """Return True if ``token`` looks like release metadata (not a real title word).

    Args:
        token: The right-most remaining word.
        previous: The word to its left.

    The caller pre-splits on hyphens so a release-group tail like
    ``h264-rarbg`` arrives as two separate tokens (``h264`` + ``rarbg``).

    Unknown tokens are treated as a release-group tag (``RARBG``, ``CAKES``,
    ``NTb``) only when the word before them is already a curated junk token.
    A bare uppercase word is indistinguishable from an all-caps title
    ("THE BOYS", "LOST"), so it is never stripped on its own.
    """
    t = token.lower().strip("[]()")
    if not t or t in _JUNK_TOKENS:
        return True
    if previous.lower().strip("[]()") not in _JUNK_TOKENS:
        return False
    raw = token.strip("[]()")
    if 3 <= len(raw) <= 12 and raw.isalpha():
        upper_ratio = sum(1 for c in raw if c.isupper()) / len(raw)
        return upper_ratio >= 0.5
    return False
