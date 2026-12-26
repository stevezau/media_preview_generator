"""Prose cards at the credits start: an epilogue's sentences on black glued onto the roll.

The roll rule reads boxes, not words, so an epilogue card on black ("Robert Hanssen is now serving a life sentence...")
that touches the roll is its first card, and the start lands on it (A Beautiful Imperfection, Accused, Breach: 11-71 s
early). The detector reads the card the start lands on: 1 fps frames after the start split into cards
(:func:`cards`), each card read once at full size (``textrec``), and while a card reads as prose (:func:`is_prose`) the
start moves on to the next card (:func:`past_prose`). Pure: the detector decodes and reads.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum

from . import credit_words, roll_rule
from .roll_rule import Row, boxes_of, inside

# The card the start lands on is found in this much of the file from the start (1 fps): the longest card measured stays
# 20 s (A Beautiful Imperfection's epilogue, its sentences appearing one by one).
FIRST_CARD_WINDOW_S = 30.0
# How far after the start the cards are read: twice the longest epilogue measured (Gandhari's cards run 46 s from the
# start to the first credit card). A start whose cards are still prose there stays where it was.
CARD_WINDOW_S = 90.0
# A tail whose 320x180 frames give no answer is read once more at this many times the size, 640x360
# (``detector.find_credits``). Small credit cards can box nothing at 320x180 ("PRODUCER / DIRECTOR", "COLORIST" read as
# 4-11 boxes a frame at 640x360, none at 320x180), and the roll is then no run at all, or story captions become the last
# run and are refused. So is the rest of the file after a 320x180 answer that ends in a scene (a roll invisible at
# 320x180 may follow it); an answer that runs to the end of the file is never read again and stays exactly as it was,
# unless it came from a short run at the end (``roll_rule.short_end_run_only``).
RETRY_SCALE = 2
# A card is read at this many times 320x180 (1280x720): through the app's own decode it calls every one of 84 measured
# cards as 1920x1080 does (10 of 11 epilogue cards prose, 1 of 41 first credit cards), at under half the CPU time.
READ_SCALE = 4
# Prose: a sentence (ending in a full stop at the end of a line), or a line of this many words or more, most of
# them starting lower-case.
PROSE_WORDS = 7
# ... where a sentence runs from the last line-end full stop and holds at least this many words, and its full stop
# isn't an initialism's: a producer's "p.g.a." (Jay Kelly's first card), "U.S." or a lone name's "Jr." end credits too.
SENTENCE_WORDS = 4
# ... and fills its lines, this many words to a line on average: wrapped prose does, while a list of names and roles
# whose line ends in a full stop doesn't ("CHRIS EUBANK JR." after 12 names, a crawl's dot leaders "Travis....").
SENTENCE_WORDS_PER_LINE = 3
# A card with this many name lines is a credit card without any role on it (a cast list: "Chris Evans / Scarlett
# Johansson"); one name line alone is a dedication or a lower third.
SECTION_NAME_LINES = 2
_WORD = re.compile(r"[^\W\d_]+")
# A line that is only a code or a number ("H383", "9477", "2C09"): a form, a screen or a scoreboard holds several; a
# credit card none (its numbers sit beside words: "Medical Officer #2", "© 2024").
_CODE_LINE = re.compile(r"\s*[\w/.:-]*\d[\w/.:-]*\s*")
DOCUMENT_CODE_LINES = 3
# A card with this many lines of everyday words in capitals and no role is a sign or a shop window, whatever role word
# it shows ("BIG THANKS" among "IF YOU PLAN", "TO SHOPLIFT", "MEAT").
SIGN_LINES = 3
# A card with this many name lines, more than half its lines, is a roll: a credit card whatever the sign and prose
# tests say. Those are for cards of a few lines, and a roll of capitals ("TRUMPETS", "PAINT FOREPERSONS") or of names
# ending in full stops ("ROD K. NUNNALLY, SR.") trips them.
ROLL_NAME_LINES = 8
# Letters and full stops in turn, at least twice: "p.g.a.", "U.S.", "D.C." (an ellipsis, "KIDNAPPED...DAILY.", isn't).
_INITIALISM = re.compile(r"^(?:[^\W\d_]{1,2}\.){2,}$")
_CLOSERS = "\"'”’»)]"
# Words a credit line ends in with a full stop that ends no sentence: a name's suffix ("N. OWEN TAYLOR, JR.") and a
# company's ("PARADISE FX, INC.").
NAME_SUFFIXES: frozenset[str] = frozenset({"jr.", "sr.", "inc.", "ltd.", "co.", "corp.", "bros.", "llc.", "plc."})


@dataclass(frozen=True)
class Card:
    """Text that stays on screen: the 1 fps seconds from its first to its last.

    Attributes:
        first_s: Its first second.
        last_s: Its last second.
        read_s: The second it is read at: the middle one of those holding the most boxes, when the whole card is on
            screen (its lines can appear one after another, and fade).
        dark: Its read second is dark (the roll rule's dark frame): a card on black.
    """

    first_s: float
    last_s: float
    read_s: float
    dark: bool


def _within(boxes: Sequence, holders: Sequence) -> bool:
    return all(any(inside(box, holder) >= roll_rule.OVERLAY_CONTAINMENT for holder in holders) for box in boxes)


def _continues(before: Sequence, after: Sequence) -> bool:
    """Whether one second's text is the same card as the second before: one second's boxes all lie mostly inside the
    other's. Lines appear one after another (A Beautiful Imperfection's epilogue) or fade out on the same card; text
    that moved, or other text elsewhere on screen, starts another card (a crawl moves every second)."""
    return _within(before, after) or _within(after, before)


def cards(rows: Sequence[Row], start_s: float) -> list[Card]:
    """The cards from ``start_s``: consecutive 1 fps seconds with text, split where a second's text is gone or moved.

    Args:
        rows: 1 fps rows (overlays left out), any order.
        start_s: The credits start.

    Returns:
        The cards, in time order.
    """
    found: list[Card] = []
    current: list[Row] = []

    def close() -> None:
        if current:
            most = max(len(boxes_of(row)) for row in current)
            fullest = [row for row in current if len(boxes_of(row)) == most]
            read = fullest[len(fullest) // 2]
            found.append(Card(current[0][0], current[-1][0], read[0], read[2] < roll_rule.ROLL_RULE.dark))
            current.clear()

    for row in sorted((row for row in rows if row[0] >= start_s), key=lambda row: row[0]):
        if not boxes_of(row):
            close()
            continue
        if current and not _continues(boxes_of(current[-1]), boxes_of(row)):
            close()
        current.append(row)
    close()
    return found


def _ends_a_sentence(token: str) -> bool:
    """A word ending in a full stop (a closing quote or bracket after it aside) that isn't an initialism."""
    token = token.rstrip(_CLOSERS)
    return token.endswith(".") and not _INITIALISM.match(token)


def is_prose(lines: Sequence[str]) -> bool:
    """Whether a card's text reads as prose (measured: 10 of 11 epilogue cards, 1 of 41 first credit cards, itself an
    epilogue's sentence): a sentence of at least ``SENTENCE_WORDS`` words and ``SENTENCE_WORDS_PER_LINE`` to a line, or
    a line of at least ``PROSE_WORDS`` words, more than half of them starting lower-case.

    Args:
        lines: The card's lines as read, top to bottom.

    Returns:
        True for prose.
    """
    sentence = sentence_lines = 0
    for line in lines:
        tokens = line.split()
        sentence += len(tokens)
        sentence_lines += 1
        if tokens and _ends_a_sentence(tokens[-1]):
            # A list line ending in a name's suffix ends the lines counted so far, and no sentence.
            suffix = tokens[-1].rstrip(_CLOSERS).lower() in NAME_SUFFIXES
            if not suffix and sentence >= SENTENCE_WORDS and sentence >= SENTENCE_WORDS_PER_LINE * sentence_lines:
                return True
            sentence = sentence_lines = 0
        words = _WORD.findall(line)
        if len(words) >= PROSE_WORDS and 2 * sum(word[0].islower() for word in words) > len(words):
            return True
    return False


class CardKind(Enum):
    """What a card's words say it is."""

    CREDIT = "credit"
    PROSE = "prose"
    OTHER = "other"


def is_sentence(lines: Sequence[str]) -> bool:
    """Whether a card is a sentence, not a credit: prose (:func:`is_prose`), or a card with a line of at least
    ``PROSE_WORDS`` words and no role or name line ("Among the 50 are Jimmy Burke and Paul Vario"). A title, a logo
    and a long credit over a name ("Photos and Home Movies of the Watermelon Woman by", "Zoe Leonard") are not.

    Args:
        lines: The card's lines as read, top to bottom.

    Returns:
        True for a sentence; never for a roll of names (:func:`is_roll`), whose full stops trip the prose test.
    """
    if is_roll(lines):
        return False
    if is_prose(lines):
        return True
    if credit_words.has_role(lines) or credit_words.names_in(lines):
        return False
    return any(len(_WORD.findall(line)) >= PROSE_WORDS for line in lines)


def is_billing(lines: Sequence[str]) -> bool:
    """Whether a card bills names: names in capitals (``credit_words.billed_names``) and nothing else but a studio's
    presenting words or a code ("CHRIS PRATT"; "NINTENDO TEAM" over five names; "COLUMBIA PICTURES" over "PRESENTS").
    A lower third's caption ("U.S. RYDER CUP RANK #10"), a dedication ("EN MEMORIA DE") or a sentence makes it no
    billing card.

    Args:
        lines: The card's lines as read, top to bottom.

    Returns:
        True for a billing card.
    """
    if credit_words.is_dedication(lines):
        return False
    billed = set(credit_words.billed_names(lines))
    rest = [line for line in lines if line not in billed]
    return (
        bool(billed)
        and all(credit_words.is_presenter_line(line) or _CODE_LINE.fullmatch(line) for line in rest)
        and not is_sentence(lines)
    )


def is_roll(lines: Sequence[str]) -> bool:
    """Whether a card is a roll of names: ``ROLL_NAME_LINES`` or more name lines, and most of its lines. Names set in
    lower case (:func:`credit_words.lower_name_lines`) count on a card set in lower case, and names in Japanese, Chinese
    or Korean (:func:`credit_words.cjk_name_lines`) too."""
    names = credit_words.name_lines(lines)
    if sum(line == line.lower() for line in lines) * 2 > len(lines):
        names += credit_words.lower_name_lines(lines)
    names += credit_words.cjk_name_lines(lines)
    # Names, not lines holding one: a crew card whose bullets are read as spaces keeps few name lines among many it
    # lists several on. Counting lines lost such a card and kept out nothing on 394 measured cards.
    return names >= ROLL_NAME_LINES and 2 * names > len(lines)


def card_kind(lines: Sequence[str]) -> CardKind:
    """What a card is by its words: a roll (``ROLL_NAME_LINES``) first, then prose (an epilogue's sentences), then a
    credit (a role on it, or two or more name lines), else something else (a title, a logo, a document:
    ``DOCUMENT_CODE_LINES`` lines of bare codes; a sign: ``SIGN_LINES`` lines of everyday words in capitals, "IF YOU
    PLAN" / "TO SHOPLIFT" / "BIG THANKS").

    Args:
        lines: The card's lines as read, top to bottom.

    Returns:
        The card's kind.
    """
    names = credit_words.name_lines(lines)
    if is_roll(lines):
        return CardKind.CREDIT
    if is_prose(lines):
        return CardKind.PROSE
    if sum(bool(_CODE_LINE.fullmatch(line)) for line in lines) >= DOCUMENT_CODE_LINES:
        return CardKind.OTHER
    if credit_words.sign_lines(lines) >= SIGN_LINES:
        return CardKind.OTHER
    if credit_words.has_role(lines) or names >= SECTION_NAME_LINES:
        return CardKind.CREDIT
    return CardKind.OTHER


def past_prose(
    first: Card | None, rest: Callable[[], Sequence[Card]], read: Callable[[Card], Sequence[str]]
) -> float | None:
    """Where the credits start once the prose cards at the start are passed over.

    Only a start on a card on black is read: epilogue text sits on black. When that card reads as prose, the cards
    after it are read in turn while they do, and the start moves to the first card that doesn't. A start whose card
    isn't prose stays, and so does one whose cards are all prose up to the end of the window: the roll isn't in sight.
    After the first card, a card on screen for a single second is text on the move, a crawl: the roll itself, never
    read, so the start never moves past the point where the roll clearly continues (Paris, Texas: the cast crawl after
    the dedication). The first card is read however long it stays: the second the start lands on can be its fade-in
    alone (#SKYKING's disclaimer fades in over one second, then stays for 17).

    Args:
        first: The card at the start, or None when there is none.
        rest: The cards after it, asked for only when it reads as prose (the caller decodes them then).
        read: A card's lines, read at full size.

    Returns:
        The first second of the first card after the prose ones, or None to keep the start.
    """

    def prose(card: Card) -> bool:
        return card_kind(read(card)) is CardKind.PROSE

    if first is None or not first.dark or not prose(first):
        return None
    for card in rest():
        if _moving(card) or not prose(card):
            return card.first_s
    return None


def _moving(card: Card) -> bool:
    return card.last_s == card.first_s
