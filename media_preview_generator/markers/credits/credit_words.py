"""Credit words: whether the text on a card is a credit (a role such as "Directed by", or a person's name).

Rule J reads boxes, not words, so a lower third, a scoreboard or a sign looks the same as a credit card to it. The
words tell them apart: a role ("Producer", "Dirigido por") on the card, or two or more lines that read as names.
Pure: the detector reads the card (``textrec``) and asks here.

The vocabulary started as the one the #449 experiment scored 29 hand-labelled windows with, and is widened on the
truth set's development half only.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

# Credit roles and phrases in several languages, lower case, accents optional (OCR drops them). A phrase matches as
# consecutive words. "presents" is left out on purpose: one edit makes it "present", the word of a time card
# ("PRESENT DAY") on story.
ROLE_WORDS: tuple[str, ...] = (
    "directed by", "director", "written by", "screenplay", "teleplay", "story by", "created by", "developed by",
    "based on", "produced by", "producer", "producers", "executive producer", "executive producers",
    "co-producer", "co-producers", "line producer", "associate producer", "associate producers",
    "music by", "music", "composer", "original score", "songs", "performed by", "courtesy of", "casting", "cast",
    "starring", "edited by", "editor", "editors", "film editor", "cinematography", "director of photography",
    "photography", "production designer", "production design", "art director", "set decorator",
    "costume designer", "costume", "costumes", "makeup", "make-up", "hair", "stunts", "stunt coordinator",
    "visual effects", "special effects", "vfx", "animation", "animators", "supervisor", "supervisors",
    "coordinator", "coordinators", "assistant", "assistants", "grip", "gaffer", "electrician", "sound", "mixer",
    "re-recording", "foley", "camera operator", "location manager", "accountant", "catering", "transportation",
    "special thanks", "thanks", "in association with", "a film by", "copyright", "all rights reserved", "dolby",
    "filmed in",
    "dirigido", "direccion", "produccion", "guion", "montaje", "musica", "reparto", "elenco",
    "realisation", "scenario", "musique", "montage", "produit par",
    "regie", "drehbuch", "kamera", "schnitt", "musik", "produzent", "darsteller",
    "regia", "sceneggiatura", "fotografia", "prodotto", "realizacao", "argumento", "producao", "com as vozes",
)  # fmt: skip
# A word at least this long also matches with one letter misread (the detector reads "DIRECCIÓN" as "DIREGCIÓN" and
# "ESPECIAL" as "ESPEGIAL"); shorter words match exactly, or "cast" would match "cost" and "hair" "hail".
FUZZY_MIN_LETTERS = 6
# Roles matched exactly even when long: one edit turns "Camera 2" (a live shot's label) into "kamera".
EXACT_ONLY: frozenset[str] = frozenset({"kamera"})
# A line of more than this many words is a sentence or a merged row, not a role line: its words match exactly only (a
# Spanish epilogue's "REPORTÓ" is one letter from "reparto").
FUZZY_LINE_MAX_WORDS = 5
# Everyday English words one letter from a role word: read on a sign or a caption they are what they say, never a
# misread role ("STARTING WEIGHT" on a weigh-in board is not "starring"). From a dictionary pass over ROLE_WORDS; forms
# of a role itself ("composed", "designed", "producer") are left out and still match.
NOT_MISREADS: frozenset[str] = frozenset({
    "starting", "starving", "stirring", "scarring", "sparring", "starling", "basting", "canting", "carting", "cashing",
    "catting", "costing", "fasting", "hasting", "lasting", "pasting", "tasting", "wasting", "capering", "watering",
    "cheated", "creaked", "creamed", "creased", "creates", "crested", "treated", "resign", "exited", "affects", "filled",
    "firmed", "locution", "vocation", "tanager", "spacial", "deserved", "reserves", "bights", "eights", "fights",
    "lights", "nights", "sights", "tights", "wights", "shunts", "stents", "stints", "shanks", "thinks", "thunks",
    "britten", "tamera", "gaffed", "gaffes", "managed", "manages", "musics", "product",
})  # fmt: skip
# A name line: this many capitalised words, in at most this many characters, with letters, spaces, apostrophes, full
# stops and hyphens only: a digit, a bracket, a comma or a bar is a caption's ("DAVID GRUSCH" is a name, "JUNIOR |
# QUARTERBACK" and "National Reconnaissance Office, 2019-21" are lower thirds).
NAME_WORDS = (2, 4)
_NAME_CHARS = re.compile(r"(?:[^\W\d_]|[ '.-])+")
NAME_MAX_CHARS = 40
_WORD = re.compile(r"[^\W\d_][\w'.-]*")


def _plain(text: str) -> str:
    """Lower case without accents."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _same_word(read: str, role: str, *, fuzzy: bool = True) -> bool:
    """Whether a word read off a card is a role's word: equal, or for a long word one letter misread (``fuzzy``)."""
    if read == role:
        return True
    if (
        not fuzzy
        or len(role) < FUZZY_MIN_LETTERS
        or role in EXACT_ONLY
        or read in NOT_MISREADS
        or len(read) != len(role)
    ):
        return False
    return sum(a != b for a, b in zip(read, role, strict=True)) == 1


_ROLE_TOKENS: tuple[tuple[str, tuple[str, ...]], ...] = tuple((role, tuple(role.split())) for role in ROLE_WORDS)


def roles_in(lines: Sequence[str]) -> tuple[str, ...]:
    """The roles a card's lines hold, in the order they are found, each once.

    Args:
        lines: The card's lines as read.

    Returns:
        The vocabulary entries matched (``ROLE_WORDS``), whole words only.
    """
    found: list[str] = []
    for line in lines:
        words = [_plain(word).strip("'.-") for word in _WORD.findall(line)]
        fuzzy = len(words) <= FUZZY_LINE_MAX_WORDS
        for role, tokens in _ROLE_TOKENS:
            if role in found:
                continue
            width = len(tokens)
            if any(
                all(_same_word(words[i + k], tokens[k], fuzzy=fuzzy) for k in range(width))
                for i in range(len(words) - width + 1)
            ):
                found.append(role)
    return tuple(found)


def has_role(lines: Sequence[str]) -> bool:
    """Whether a card's lines hold a credit role (a word of 6 or more letters may have one letter misread)."""
    return bool(roles_in(lines))


def role_then_name(lines: Sequence[str]) -> bool:
    """Whether a role line has a name line below it: how a credit card reads ("Directed by" over "Jane Doe"). A lower
    third has them the other way round (the name over "Former CIA Director"), which is no credit.

    Args:
        lines: The card's lines as read, top to bottom.

    Returns:
        True when the first line holding a role has a name line after it.
    """
    for i, line in enumerate(lines):
        if roles_in([line]):
            return bool(names_in(lines[i + 1 :]))
    return False


def names_in(lines: Sequence[str]) -> list[str]:
    """The lines that read like a person's name: 2 to 4 capitalised words, at most 40 characters."""
    names = []
    for line in lines:
        words = _WORD.findall(line)
        if NAME_WORDS[0] <= len(words) <= NAME_WORDS[1] and all(word[0].isupper() for word in words):
            if len(line) <= NAME_MAX_CHARS and _NAME_CHARS.fullmatch(line):
                names.append(line)
    return names


def name_lines(lines: Sequence[str]) -> int:
    """How many of a card's lines read like a person's name."""
    return len(names_in(lines))
