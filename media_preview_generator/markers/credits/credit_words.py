"""Credit words: whether the text on a card is a credit (a role such as "Directed by", or a person's name).

The roll rule reads boxes, not words, so a lower third, a scoreboard or a sign looks the same as a credit card to it.
The words tell them apart: a role ("Producer", "Dirigido por") on the card, or two or more lines that read as names.
Pure: the detector reads the card (``textrec``) and asks here.

The vocabulary started as the one the #449 experiment scored 29 hand-labelled windows with, and is widened on the
truth set's development half only.
"""

from __future__ import annotations

import functools
import gzip
import re
import string
import unicodedata
from collections.abc import Sequence
from pathlib import Path, PurePath

# Credit roles and phrases in several languages, lower case, accents optional (OCR drops them). A phrase matches as
# consecutive words. "presents" is left out on purpose: it is the word of a studio's presenting card
# (``PRESENTER_WORDS``), not of a credit role.
FUZZY_ROLE_WORDS: tuple[str, ...] = (
    "directed by", "director", "written by", "screenplay", "teleplay", "story by", "created by", "developed by",
    "based on", "produced by", "producer", "producers", "executive producer", "executive producers",
    "co-producer", "co-producers", "line producer", "associate producer", "associate producers",
    "music by", "music", "composer", "original score", "songs", "performed by", "courtesy of", "casting", "cast",
    "starring", "co-starring", "introducing", "special appearance", "special appearances", "edited by", "editor",
    "editors", "film editor", "cinematography", "director of photography",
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
    "un film di", "un film de", "ein film von", "una pelicula de", "um filme de", "een film van",
)  # fmt: skip
# Credits in more languages, and dubbing and subtitle cards. Matched exactly only: one letter from them is an English
# word or place a caption holds ("Montana" is one letter from the Croatian "montaza").
EXACT_ROLE_WORDS: tuple[str, ...] = (
    "translation", "translated by", "subtitles", "subtitled by", "dubbing", "dubbing director", "voice director",
    # Polish, Czech and Slovak, Croatian and Serbian
    "rezyseria", "zdjecia", "scenariusz", "montaz", "muzyka", "obsada", "w rolach", "scenografia", "kostiumy",
    "charakteryzacja", "dzwiek", "kierownik produkcji", "operator kamery", "wersja polska", "dialogi",
    "rezie", "scenar", "strih", "hudba", "hraji", "produkce", "vyprava", "kostymy", "zvuk", "dramaturgie",
    "ceska verze", "preklad", "dialogy", "vedouci vyroby", "rezia", "slovenska verzia",
    "rezija", "scenarij", "glazba", "montaza", "uloge", "prijevod",
    # Swedish, Danish, Norwegian, Finnish, Dutch
    "regi", "manus", "klippning", "i rollerna", "scenografi", "oversattning", "regissor",
    "instruktor", "manuskript", "medvirkende", "klipper",
    "ohjaus", "kasikirjoitus", "kuvaus", "leikkaus", "musiikki", "tuottaja", "rooleissa", "lavastus", "suomennos",
    "muziek", "vertaling", "ondertiteling",
    # Turkish, Hungarian, Romanian, Indonesian
    "yonetmen", "senaryo", "goruntu yonetmeni", "kurgu", "oyuncular", "yapimci", "ceviri",
    "rendezo", "forgatokonyv", "vago", "szereplok", "forditas", "magyar szoveg",
    "scenariul", "imaginea", "montaj", "producator", "distributia",
    "sutradara", "penulis skenario", "produser", "pemeran", "penata musik",
)  # fmt: skip
ROLE_WORDS = (*FUZZY_ROLE_WORDS, *EXACT_ROLE_WORDS)
# Roles in Japanese, Chinese (simplified and traditional) and Korean. These scripts run a role into the name beside
# it with no space ("脚本金日一士"), so a role matches anywhere in a line. Two characters or more: one ("歌", "音")
# turns up in any sentence.
CJK_ROLE_WORDS: tuple[str, ...] = (
    "監督", "脚本", "腳本", "絵コンテ", "演出", "原作", "原画", "動画", "作画", "色彩設計", "色指定", "仕上", "美術", "背景",
    "撮影", "編集", "音響", "音楽", "制作", "製作", "プロデューサー", "キャラクターデザイン", "シリーズ構成",
    "主題歌", "作詞", "作曲", "編曲", "出演", "声の出演", "協力", "制作進行", "特殊効果", "録音", "効果", "デザイン",
    "导演", "導演", "编剧", "編劇", "制片", "製片", "监制", "監製", "摄影", "攝影", "剪辑", "剪輯", "美术", "主演",
    "出品", "作词", "演唱", "配音", "原著", "策划", "策劃", "统筹", "統籌", "灯光", "燈光", "录音", "后期", "後期",
    "감독", "연출", "극본", "각본", "제작", "프로듀서", "촬영", "편집", "음악", "미술", "조명", "출연", "원작", "기획",
    "キャスト", "スタッフ", "声優", "エンディングテーマ", "オープニングテーマ", "演员", "演員", "配音演员", "출연진", "스태프",
)  # fmt: skip
# Kana, Han and Hangul letters, as a regex character class's ranges.
_CJK_LETTERS = r"\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
_CJK = re.compile(f"[{_CJK_LETTERS}]")
# Small kana read as their full-size letters ("キヤスト" for "キャスト"): the reader often misses the size.
_FULL_KANA = str.maketrans("ァィゥェォャュョッヮぁぃぅぇぉゃゅょっゎ", "アイウエオヤユヨツワあいうえおやゆよつわ")
# A word at least this long also matches with one letter misread (the detector reads "DIRECCIÓN" as "DIREGCIÓN" and
# "ESPECIAL" as "ESPEGIAL"); shorter words match exactly, or "cast" would match "cost" and "hair" "hail".
FUZZY_MIN_LETTERS = 6
# Roles matched exactly even when long: one edit turns "Camera 2" (a live shot's label) into "kamera".
EXACT_ONLY: frozenset[str] = frozenset({"kamera"}) | (
    {word for role in EXACT_ROLE_WORDS for word in role.split()}
    - {word for role in FUZZY_ROLE_WORDS for word in role.split()}
)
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
# Words a sentence holds and a credit line never does, written in lower case: a role word on a line with one is a
# headline or a caption ("casting was doomed"). Capitalised, they are names ("Directed by Will Gluck").
SENTENCE_LINE_WORDS: frozenset[str] = frozenset({
    "was", "were", "is", "are", "has", "have", "had", "will", "would", "did", "does", "why", "how", "what", "who",
})  # fmt: skip


# Latin letters NFKD leaves whole, to the plain letters they are written as without accents.
_UNDECOMPOSED = str.maketrans({"ı": "i", "ø": "o", "ł": "l", "đ": "d", "æ": "ae", "œ": "oe"})


def _plain(text: str) -> str:
    """Lower case without accents."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).translate(_UNDECOMPOSED)


def _plain_words(line: str) -> list[str]:
    """A line's words, folded (:func:`_plain`) and without the punctuation at their edges ("MEMORIAM.")."""
    return [_plain(word).strip("'.-") for word in _WORD.findall(line)]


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
        The vocabulary entries matched (``ROLE_WORDS`` as whole words, ``CJK_ROLE_WORDS`` anywhere in a line); none on a
        line holding a sentence's word (``SENTENCE_LINE_WORDS``).
    """
    found: list[str] = []
    for line in lines:
        if _CJK.search(line):
            full = line.translate(_FULL_KANA)
            found.extend(role for role in CJK_ROLE_WORDS if role.translate(_FULL_KANA) in full and role not in found)
        words = _plain_words(line)
        if SENTENCE_LINE_WORDS.intersection(word for word in _WORD.findall(line) if word.islower()):
            continue
        fuzzy = len(words) <= FUZZY_LINE_MAX_WORDS
        for role, tokens in _ROLE_TOKENS:
            if role in found:
                continue
            width = len(tokens)
            # The reader drops the space in a role's words as often as in a name's ("PRODUCEDBY", "JEFFSKOLL").
            joined = width > 1 and any(_same_word(word, "".join(tokens), fuzzy=fuzzy) for word in words)
            if joined or any(
                all(_same_word(words[i + k], tokens[k], fuzzy=fuzzy) for k in range(width))
                for i in range(len(words) - width + 1)
            ):
                found.append(role)
    return tuple(found)


# Languages (ISO 639-1) written in Latin letters, whose credits the reader can read. Serbian and others written in two
# scripts are left out.
LATIN_LANGUAGES = frozenset(
    ("af ca cs cy da de en es et eu fi fil fr ga gl hr hu id is it lt lv "
     "ms mt nb nl nn no pl pt ro sk sl sq sv sw tl tr vi").split()
)  # fmt: skip


def is_cjk(text: str) -> bool:
    """Whether a text holds Japanese, Chinese or Korean characters."""
    return bool(_CJK.search(text))


def cjk_staff_card(lines: Sequence[str]) -> bool:
    """Whether a card in Japanese, Chinese or Korean is a staff or cast card: two different roles on it, or a line
    starting with a role on a card of ``CJK_CARD_LINES`` lines or more. These roles are everyday words too
    ("撮影を始めよう", "ご協力ありがとう"): a subtitle holds one on a line or two."""
    roles = [role for role in roles_in(lines) if role in CJK_ROLE_WORDS]
    if len(roles) >= 2:
        return True
    starts = (
        line.strip().translate(_FULL_KANA).startswith(role.translate(_FULL_KANA)) for line in lines for role in roles
    )
    return len(lines) >= CJK_CARD_LINES and any(starts)


CJK_CARD_LINES = 3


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


# Titles a film's characters go by in a cast list, where each sits beside the actor's name ("LT COL HANUT SINGH" beside
# "RAHUL DEV", "Detective Sarah Linden" beside "Mireille Enos"). Compared without full stops, upper case.
CHARACTER_TITLES: frozenset[str] = frozenset({
    "LT", "LIEUTENANT", "CAPT", "CAPTAIN", "COL", "COLONEL", "MAJ", "MAJOR", "GEN", "GENERAL", "BRIG", "BRIGADIER",
    "SGT", "SERGEANT", "CPL", "CORPORAL", "PVT", "PRIVATE", "ADM", "ADMIRAL", "CMDR", "COMMANDER", "DR", "DOCTOR", "MR",
    "MRS", "MS", "MISS", "OFFICER", "DETECTIVE", "DET", "AGENT", "SHERIFF", "DEPUTY", "INSPECTOR", "CONSTABLE", "JUDGE",
    "PROFESSOR", "PROF", "NURSE", "FATHER", "SISTER", "KING", "QUEEN", "PRINCE", "PRINCESS", "LORD", "LADY", "SIR",
})  # fmt: skip
_ORDINAL = re.compile(r"\d+(?:ST|ND|RD|TH)")


def is_character_line(line: str) -> bool:
    """Whether a line names a character by title: an optional ordinal ("2ND"), a title (``CHARACTER_TITLES``), then at
    least one more capitalised word, not all of them everyday words ("2ND LT ARUN KHETARPAL, PVC", "Detective Sarah
    Linden"; not "MAJOR LEAGUE BASEBALL")."""
    words = line.replace(".", " ").split()
    while words and _ORDINAL.fullmatch(words[0].upper()):
        words = words[1:]
    if len(words) < 2 or words[0].upper() not in CHARACTER_TITLES:
        return False
    rest = _WORD.findall(" ".join(words[1:]))
    return bool(rest) and rest[0][0].isupper() and not all(is_everyday(word) for word in rest)


def is_cast_list(lines: Sequence[str]) -> bool:
    """Whether a card lists characters beside their actors: at least one character line (:func:`is_character_line`) and
    about as many name lines that aren't, not all everyday words (one more or one fewer). A lower third names one
    person; an epilogue's photo caption names its people in a sentence or on one line."""
    if any(SENTENCE_LINE_WORDS.intersection(word for word in _WORD.findall(line) if word.islower()) for line in lines):
        return False
    characters = [line for line in lines if is_character_line(line)]
    actors = [
        line
        for line in names_in(lines)
        if line not in characters and not all(is_everyday(word) for word in _WORD.findall(line))
    ]
    if characters and actors and abs(len(characters) - len(actors)) <= 1:
        return True
    return _parts_beside_actors(lines)


# A cast list sets its parts in mixed case beside the actors in capitals ("Coach Tucker" over "GREG COLLINS",
# "Newscasters" over three names): two parts or PART_ACTORS actors (a caption's "Two Weeks Earlier" over "NEW YORK CITY"
# and "BROOKLYN NY" has one part and two lines in capitals), a part for every PART_MAX_ACTORS actors (a roll of names
# whose first line ran a character into its actor has one), and at most one line that is neither.
PART_ACTORS = 3
PART_MAX_ACTORS = 4
PART_MAX_WORDS = 4


def _parts_beside_actors(lines: Sequence[str]) -> bool:
    actors = [
        line
        for line in lines
        if line == line.upper() and _is_name(line) and not all(is_everyday(w) for w in _WORD.findall(line))
    ]
    parts = [
        line
        for line in lines
        if line not in actors
        and line != line.upper()
        and line != line.lower()
        and 1 <= len(words := _WORD.findall(line)) <= PART_MAX_WORDS
        and words[0][0].isupper()
    ]
    others = len(lines) - len(actors) - len(parts)
    return (
        len(actors) >= 2
        and (len(parts) >= 2 or len(actors) >= PART_ACTORS)
        and bool(parts)
        and len(parts) * PART_MAX_ACTORS >= len(actors)
        and others <= 1
        and not is_dedication(lines)
    )


# A line listing people between dots or bullets, as a crowded crew card sets them ("RAVI SHARMA · VISHRAM MONDKAR •
# ANOOP S"): its parts are names when at least LIST_NAMES of them read as names that aren't all everyday words (a news
# ticker's "BREAKING NEWS • MARKETS DOWN" is).
_LIST_SEPARATOR = re.compile(r"\s*[·•|]\s*")
LIST_NAMES = 3


def _is_name(text: str) -> bool:
    words = _WORD.findall(text)
    return (
        NAME_WORDS[0] <= len(words) <= NAME_WORDS[1]
        and all(word[0].isupper() for word in words)
        and len(text) <= NAME_MAX_CHARS
        and bool(_NAME_CHARS.fullmatch(text))
    )


def names_in(lines: Sequence[str]) -> list[str]:
    """The lines that read like a person's name (2 to 4 capitalised words, at most 40 characters), and the names a line
    lists between dots or bullets (``LIST_NAMES``)."""
    names = []
    for line in lines:
        if _is_name(line):
            names.append(line)
            continue
        parts = [part for part in _LIST_SEPARATOR.split(line) if part]
        listed = [part for part in parts if _is_name(part) and not all(is_everyday(w) for w in _WORD.findall(part))]
        if len(listed) >= LIST_NAMES:
            names.extend(listed)
            continue
        names.extend(_comma_listed(line))
    return names


def _comma_listed(line: str) -> list[str]:
    """The names a line lists between commas, as a crowd's or a thanks card sets them ("ANNA TSAOUSI, FREDERICK
    POINTON, ELENI IFANTI,"): at least ``LIST_NAMES`` names that aren't all everyday words, and every part but one a
    name (a sentence's commas part clauses, and "Paris, Texas" is two)."""
    parts = [part.strip() for part in line.split(",") if part.strip()]
    listed = [part for part in parts if _is_name(part) and not all(is_everyday(w) for w in _WORD.findall(part))]
    return listed if len(listed) >= LIST_NAMES and len(listed) >= len(parts) - 1 else []


# Everyday English words, lower case: the lower-case entries of SCOWL's american-english list (proper nouns are
# capitalised there, so "chris", "pratt" and "nintendo" are not in it). Licence: everyday_words-SCOWL-LICENSE.txt.
EVERYDAY_WORDS_PATH = Path(__file__).with_name("everyday_words.txt.gz")
# A word at least this long that is one edit from an everyday word is that word misread ("AIRPGRT", "RECORDINO").
EVERYDAY_FUZZY_MIN_LETTERS = 7


@functools.cache
def _everyday_words() -> frozenset[str]:
    with gzip.open(EVERYDAY_WORDS_PATH, "rt", encoding="utf-8") as words:
        return frozenset(words.read().split())


def _one_edit(word: str) -> set[str]:
    """Every word one deletion, substitution or insertion of a letter from ``word``."""
    splits = [(word[:i], word[i:]) for i in range(len(word) + 1)]
    letters = string.ascii_lowercase
    return (
        {head + tail[1:] for head, tail in splits if tail}
        | {head + c + tail[1:] for head, tail in splits if tail for c in letters}
        | {head + c + tail for head, tail in splits for c in letters}
    )


# Shorter everyday words turn up by chance in text the reader can't read.
EVERYDAY_LINE_MIN_LETTERS = 4


def has_everyday_word(lines: Sequence[str]) -> bool:
    """Whether any word of ``EVERYDAY_LINE_MIN_LETTERS`` or more letters on a card is an everyday English one. A card
    with Japanese, Chinese or Korean on it is no English card, whatever title or studio it names."""
    if any(is_cjk(line) for line in lines):
        return False
    words = (word for line in lines for word in _WORD.findall(line))
    return any(len(word) >= EVERYDAY_LINE_MIN_LETTERS and is_everyday(word) for word in words)


def is_everyday(word: str) -> bool:
    """Whether a word read off a card is an everyday English word, or a long one misread by a letter."""
    plain = _plain(word).strip("'.-")
    everyday = _everyday_words()
    if plain in everyday:
        return True
    return len(plain) >= EVERYDAY_FUZZY_MIN_LETTERS and not everyday.isdisjoint(_one_edit(plain))


# The words a studio's "presents" line holds ("COLUMBIA PICTURES" over "PRESENTS", "IN ASSOCIATION WITH").
PRESENTER_WORDS: frozenset[str] = frozenset({
    "presents", "presenta", "presente", "prasentiert", "in", "association", "with", "and", "a", "an", "production",
})  # fmt: skip


def is_presenter_line(line: str) -> bool:
    """Whether a line is only a studio's presenting words ("PRESENTS", "IN ASSOCIATION WITH")."""
    words = _plain_words(line)
    return bool(words) and all(word in PRESENTER_WORDS for word in words)


def billed_words(lines: Sequence[str]) -> frozenset[str]:
    """The uncommon words of a card's billed names, lower case: what tells one billing card from another ("AND PEELE"
    and "KEYAND PEELE" are one title read twice, sharing "peele")."""
    return frozenset(word for line in billed_names(lines) for word in _plain_words(line) if not is_everyday(word))


def billed_names(lines: Sequence[str]) -> list[str]:
    """The name lines in capitals with a word that isn't an everyday word: how an ending bills its cast and companies
    ("CHRIS PRATT", "COLUMBIA PICTURES"). A sign or a caption is everyday words ("POLICE PHOTO", "KEEP SILENCE")."""
    return [
        line
        for line in names_in(lines)
        if line == line.upper()
        and not all(is_everyday(word) for word in _WORD.findall(line))
        and any(len(word) >= BILLED_WORD_MIN_LETTERS for word in _WORD.findall(line))
    ]


# A billed name has a word at least this long: a fragment of a word read on its own ("ERK LEY") bills nobody.
BILLED_WORD_MIN_LETTERS = 4
# Words of a dedication ("IN MEMORY OF", "EN MEMORIA DE"): the names under one are no billing.
DEDICATION_WORDS: frozenset[str] = frozenset({
    "memory", "memoriam", "memoria", "memoire", "gedenken", "dedicated", "dedicado", "dedicada", "dedicato", "dedicata",
})  # fmt: skip


def is_dedication(lines: Sequence[str]) -> bool:
    """Whether a card holds a dedication's words (``DEDICATION_WORDS``)."""
    return any(word in DEDICATION_WORDS for line in lines for word in _plain_words(line))


def sign_lines(lines: Sequence[str]) -> int:
    """How many of a card's lines are everyday words in capitals holding no role: a sign's lines ("TO SHOPLIFT")."""
    return sum(
        bool(words) and line == line.upper() and all(is_everyday(word) for word in words) and not roles_in([line])
        for line in lines
        for words in [_WORD.findall(line)]
    )


def name_lines(lines: Sequence[str]) -> int:
    """How many names a card's lines hold, one line that lists several counting each (:func:`names_in`)."""
    return len(names_in(lines))


# A name in Japanese, Chinese or Korean: 2 to 12 of their letters, with spaces or a middle dot between, no punctuation
# a sentence holds ("坂本太郎", "島 崎 信 長", "クラウス").
_CJK_NAME = re.compile(rf"[{_CJK_LETTERS}・ ]{{2,12}}")


def cjk_name_lines(lines: Sequence[str]) -> int:
    """How many of a card's lines read like a name in Japanese, Chinese or Korean (``_CJK_NAME``). Only a roll of them
    says anything: a caption's line reads the same."""
    return sum(bool(_CJK_NAME.fullmatch(line.strip())) and len(line.strip().replace(" ", "")) >= 2 for line in lines)


def lower_name_lines(lines: Sequence[str]) -> int:
    """How many of a card's lines read like a name set all in lower case, as some films set their whole credits
    ("pete franciosa", "randa tabet"): 2 to 4 words, not all everyday words. Only a roll of them says anything: one
    such line is as often a caption's words."""
    return sum(
        line == line.lower() and _is_name(line.title()) and not all(is_everyday(word) for word in _WORD.findall(line))
        for line in lines
    )


# A file's own title, as its folder or name gives it: everything before the year, a brace, a bracket or " - "
# (Radarr's "Title (Year) {tmdb-1}", Sonarr's "Show (Year) - S01E02 - Episode").
_AND = re.compile(r"\s+(?:and|&)\s+", re.IGNORECASE)
_TITLE_END = re.compile(r"\s*(?:\((?:19|20)\d\d\)|\{|\[|\s-\s)")
_SEASON_FOLDER = re.compile(r"(?:season|series|staffel|saison|temporada)\s*\d+|specials", re.IGNORECASE)
# A title shorter than this, written as letters and digits, is too likely a word on a sign ("UP", "HER").
TITLE_MIN_CHARS = 4
# A title's first words read alone (a logo's) are its own only from this many letters on: "LOST." as a caption isn't.
TITLE_PART_MIN_CHARS = 6


def title_key(text: str) -> str:
    """Letters and digits, lower case, without accents: how a title card reads whatever its spacing ("I CANONLY")."""
    return "".join(ch for ch in _plain(text) if ch.isalnum())


def title_keys(path: str, *, either_and: bool = False) -> frozenset[str]:
    """The keys (:func:`title_key`) of a file's title as its name and its folder give it (a show's folder above its
    season folder), each at least ``TITLE_MIN_CHARS`` long. With ``either_and``, also as a card gives them with "&"
    for "and" or the other way round ("HUDSON & REX" in "Hudson and Rex")."""
    file = PurePath(path)
    folder = file.parent.parent if _SEASON_FOLDER.fullmatch(file.parent.name) else file.parent
    titles = {_TITLE_END.split(name, maxsplit=1)[0] for name in (file.stem, folder.name)}
    if either_and:
        titles |= {_AND.sub(other, title) for title in titles for other in (" and ", " & ")}
    keys = {title_key(title) for title in titles}
    return frozenset(key for key in keys if len(key) >= TITLE_MIN_CHARS)


def title_keys_of(title: str | None) -> frozenset[str]:
    """The key (:func:`title_key`) of a bare title (a film's original-language title from its server), if it is at
    least ``TITLE_MIN_CHARS`` long; empty for None."""
    key = title_key(title or "")
    return frozenset({key}) if len(key) >= TITLE_MIN_CHARS else frozenset()


def shows_title_start(lines: Sequence[str], keys: frozenset[str]) -> bool:
    """Whether a card reads the file's own title, or its first words where a logo leaves the rest unread ("SONS OF" of
    "Sons of Anarchy"): its words, read together, are one of ``keys`` (at least ``TITLE_MIN_CHARS`` letters) or begin
    one (at least ``TITLE_PART_MIN_CHARS``)."""
    key = title_key(" ".join(lines))
    if key in keys:
        return len(key) >= TITLE_MIN_CHARS
    return len(key) >= TITLE_PART_MIN_CHARS and any(title.startswith(key) for title in keys)


def shows_title(lines: Sequence[str], keys: frozenset[str]) -> bool:
    """Whether a card is the file's own title card: its words, read together, are one of ``keys`` (:func:`title_keys`,
    and :func:`title_keys_of` for its original-language title) and nothing else ("I CANONLY" over "IMAGINE 2" in "I Can
    Only Imagine 2 (2026)")."""
    return bool(lines) and title_key(" ".join(lines)) in keys
