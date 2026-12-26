"""The credits sections stage: the reader's sections become the credits answer (#449)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from media_preview_generator.markers.decide import decide
from media_preview_generator.markers.decide_chapters import chapter_hint
from media_preview_generator.markers.decide_model import DecisionContext, DecisionStatus
from media_preview_generator.markers.decide_refine import SECTIONS_REASON, shortened_by
from media_preview_generator.markers.decide_sources import took_start_from_text
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.markers.job_log import type_phrase
from media_preview_generator.markers.models import Candidate, Marker, MarkerType, Source
from media_preview_generator.markers.store_rows import read_sentence
from tests.markers.decision_helpers import spans
from tests.markers.pipeline_helpers import SOURCE_ORDER

T = MarkerType
S = Source
ORDER = tuple(o for o in SOURCE_ORDER if o != "season_audio_previous")
DUR = 8_154_100  # The Winter Soldier, 2:15:54


def sec(seconds: float) -> int:
    return round(seconds * 1000)


def ctx(*, duration: int = DUR) -> DecisionContext:
    return DecisionContext(duration, True, frozenset({T.CREDITS}), ORDER)


def credits(src: Source, start_s: float, end_s: float | None = None, origin: str = "") -> Candidate:
    return Candidate(T.CREDITS, sec(start_s), None if end_s is None else sec(end_s), src, origin=origin)


def text(start_s: float, end_s: float | None, words: str = "Directed by", *, roll: bool = False) -> Candidate:
    return replace(credits(S.CREDITS_TEXT, start_s, end_s, words), credit_roll=roll)


WINTER_SOLDIER_SECTIONS = [(7584.7, 7694.7), (7790.7, 8098.7), (8142.7, None)]


class TestWinterSoldier:
    def test_winter_soldier_gets_three_sections(self):
        candidates = [credits(S.SKIPDB, 8136.9)]
        candidates += [credits(S.SERVER_MARKERS, a, b, "plex-1") for a, b in WINTER_SOLDIER_SECTIONS]
        candidates += [text(a, b, "Directed by, Cast") for a, b in WINTER_SOLDIER_SECTIONS]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.status is DecisionStatus.DECIDED
        assert spans(decision) == [
            (sec(7584.7), sec(7694.7)),
            (sec(7790.7), sec(8098.7)),
            (sec(8142.7), DUR),
        ]
        assert decision.reason.startswith(SECTIONS_REASON.format(n=3))
        assert "Directed by, Cast" in decision.reason
        assert all(m.type is T.CREDITS and not m.locked for m in decision.markers)

    def test_without_a_text_read_a_servers_last_section_still_counts(self):
        candidates = [credits(S.SKIPDB, 8140.0)]
        candidates += [credits(S.SERVER_MARKERS, a, b, "plex-1") for a, b in WINTER_SOLDIER_SECTIONS]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.markers[0].decided_by == ("skipdb", "server_markers")

    def test_a_servers_later_section_agreeing_with_the_roll_is_agreement(self):
        # The reader's roll and Plex's last section agree, so the last span is credited to both.
        candidates = [credits(S.SERVER_MARKERS, a, b, "plex-1") for a, b in WINTER_SOLDIER_SECTIONS]
        candidates += [text(7600.0, 7650.0, "Directed by"), text(8143.0, None, "", roll=True)]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.status is DecisionStatus.DECIDED
        assert spans(decision)[-1] == (sec(8143.0), DUR)
        assert set(decision.markers[-1].decided_by) == {"credits_text", "server_markers"}

    def test_a_servers_later_section_away_from_the_roll_is_still_dropped(self):
        # Plex's last section and SkipDB agree on 8140 s. Plex has earlier sections, so that is no evidence of where the
        # credits start: the file's own roll at 7900 s stands.
        candidates = [credits(S.SKIPDB, 8140.0)]
        candidates += [credits(S.SERVER_MARKERS, a, b, "plex-1") for a, b in WINTER_SOLDIER_SECTIONS]
        candidates += [text(7900.0, None, roll=True)]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.markers == (Marker(T.CREDITS, sec(7900.0), DUR, ("credits_text",)),)
        assert (
            decision.reason
            == "single source (credits_text); sources disagree: credit text, a server's own marker, SkipDB"
        )


class TestReaderAndDecidedStart:
    def test_two_wordless_starts_with_no_flagged_roll_are_not_sections(self):
        cands = [credits(S.CREDITS_TEXT, 220, 225), credits(S.CREDITS_TEXT, 232.5, 237.5)]
        d = decide(cands, ctx(duration=sec(240)), {})[T.CREDITS]
        assert (d.status, d.rule) == (DecisionStatus.NO_EVIDENCE, Rule.SOURCE_DISAGREES_WITH_ITSELF)

    def test_reader_moves_chapter_start_earlier_within_a_section(self):
        candidates = [credits(S.CHAPTERS, 7700.0), text(7584.7, 7790.0, "Directed by"), text(8142.7, None, "Cast")]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.status is DecisionStatus.DECIDED
        assert spans(decision) == [(sec(7584.7), sec(7790.0)), (sec(8142.7), DUR)]
        assert decision.markers[0].decided_by == ("chapters", "credits_text")
        assert decision.reason == "credits: 2 sections from credit text (Directed by, Cast)"

    def test_one_section_leaves_the_start_rules_alone(self):
        # One reader answer is a start like today's: the rules for chapters and agreeing sources judge it.
        candidates = [credits(S.CHAPTERS, 7700.0), text(7584.7, None, "Directed by")]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert spans(decision) == [(sec(7700.0), DUR)]
        assert decision.reason == "chapters"

    def test_reader_within_tolerance_of_the_decided_start_changes_nothing(self):
        candidates = [credits(S.CHAPTERS, 7590.0), text(7584.7, None)]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert spans(decision) == [(sec(7590.0), DUR)]
        assert not decision.reason.startswith("credits:")

    def test_decided_start_inside_a_scene_is_dropped(self):
        # The chapter starts in the mid-credits scene (8098.7 to 8142.7): the reader's sections stand alone.
        candidates = [
            credits(S.CHAPTERS, 8120.0),
            text(7584.7, 7694.7),
            text(7790.7, 8098.7),
            text(8142.7, None),
        ]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert spans(decision) == [(sec(7584.7), sec(7694.7)), (sec(7790.7), sec(8098.7)), (sec(8142.7), DUR)]

    def test_decided_start_after_the_last_section_stays_as_its_own_span(self):
        candidates = [
            credits(S.CHAPTERS, 8100.0),
            text(7584.7, 7694.7),
            text(7790.7, 8098.7),
        ]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert spans(decision) == [(sec(7584.7), sec(7694.7)), (sec(7790.7), sec(8098.7)), (sec(8100.0), DUR)]
        assert decision.markers[-1].decided_by == ("chapters",)

    def test_section_holding_the_decided_start_ends_where_the_reader_says(self):
        candidates = [credits(S.CHAPTERS, 7590.0), text(7584.7, 7694.7), text(8142.7, None)]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert spans(decision) == [(sec(7590.0), sec(7694.7)), (sec(8142.7), DUR)]

    def test_no_sections_keeps_the_decided_span(self):
        candidates = [credits(S.CHAPTERS, 7700.0)]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.markers == (Marker(T.CREDITS, sec(7700.0), DUR, ("chapters",)),)
        assert decision.reason == "chapters"

    def test_locked_answer_is_untouched(self):
        locked = (Marker(T.CREDITS, sec(8000.0), sec(8100.0), ("user",), locked=True),)
        candidates = [text(7584.7, 7694.7), text(8142.7, None)]

        decision = decide(candidates, ctx(), {T.CREDITS: locked})[T.CREDITS]

        assert decision.markers == locked
        assert decision.reason == "locked by user"


class TestRuleSevenAndSections:
    def test_rule7_never_passes_a_text_section(self):
        # Plex starts 9 minutes after the chapter, past the section the reader proved with words.
        candidates = [
            credits(S.CHAPTERS, 7500.0),
            credits(S.SERVER_MARKERS, 8050.0, None, "plex-1"),
            text(7790.7, None),
        ]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert all(m.start_ms <= sec(7790.7) for m in decision.markers)
        assert shortened_by(decision) is None

    def test_rule7_still_shortens_when_no_text_section_is_passed(self):
        candidates = [credits(S.CHAPTERS, 7500.0), credits(S.SERVER_MARKERS, 7516.5, None, "plex-1")]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.markers[0].start_ms == sec(7516.5)
        assert shortened_by(decision) == ("plex-1",)

    def test_reasons_without_sections_still_parse(self):
        assert took_start_from_text(read_sentence("sources agree: skipdb, credits_text; start from credit text").notes)
        assert shortened_by(read_sentence("chapters; start shortened to the server's own marker (plex-1)")) == (
            "plex-1",
        )
        assert not took_start_from_text(read_sentence(SECTIONS_REASON.format(n=2)).notes)
        assert shortened_by(read_sentence(SECTIONS_REASON.format(n=2))) is None


class TestAnswersWithoutWords:
    def test_credit_text_without_words_is_a_start_not_a_section(self):
        # A reader answer that proved no words: its start never moves an agreed chapter, and nothing becomes a section.
        candidates = [credits(S.CHAPTERS, 7700.0), credits(S.SKIPDB, 7702.0), text(7584.7, None, "")]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.markers[0].start_ms == sec(7700.0)
        assert not decision.reason.startswith("credits:")


class TestARollWithoutWords:
    """The roll is the candidate the reader flags, whatever its origin holds (#449)."""

    def test_wordless_roll_and_one_earlier_section(self):
        candidates = [
            credits(S.SKIPDB, 8140.0),
            text(7790.7, 8098.7, "Directed by"),
            text(8142.7, None, "", roll=True),
        ]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.status is DecisionStatus.DECIDED
        assert spans(decision) == [(sec(7790.7), sec(8098.7)), (sec(8142.7), DUR)]

    def test_wordless_roll_and_two_earlier_sections(self):
        candidates = [
            credits(S.SKIPDB, 8140.0),
            text(7584.7, 7694.7, "Directed by"),
            text(7790.7, 8098.7, "Cast"),
            text(8142.7, None, "", roll=True),
        ]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.status is DecisionStatus.DECIDED
        assert spans(decision) == [
            (sec(7584.7), sec(7694.7)),
            (sec(7790.7), sec(8098.7)),
            (sec(8142.7), DUR),
        ]

    def test_chapter_labelled_roll_and_one_earlier_section(self):
        label = chapter_hint(sec(8142.7), moves=False)
        candidates = [
            credits(S.CHAPTERS, 8142.7),
            text(7790.7, 8098.7, "Cast"),
            text(8142.7, None, label, roll=True),
        ]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.status is DecisionStatus.DECIDED
        assert spans(decision) == [(sec(7790.7), sec(8098.7)), (sec(8142.7), DUR)]

    def test_roll_comes_from_the_flag_not_the_last_section(self):
        # A post-credits section after the roll: the earlier flagged one is the roll the start rules weigh.
        candidates = [
            credits(S.SKIPDB, 7792.0),
            text(7790.7, 8098.7, "Directed by", roll=True),
            text(8142.7, None, "Special thanks"),
        ]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert decision.status is DecisionStatus.DECIDED
        assert spans(decision) == [(sec(7792.0), sec(8098.7)), (sec(8142.7), DUR)]


class TestServerSectionsAfter:
    def test_a_servers_section_after_a_scene_follows_the_answer(self):
        # Elemental: the roll is read through to 6024 s; Plex splits it at a scene (5631 to 5643 s).
        candidates = [text(5508.0, 6024.0, "", roll=True)]
        candidates += [credits(S.SERVER_MARKERS, a, b, "plex-1") for a, b in [(5499.0, 5631.0), (5643.0, 6023.0)]]

        decision = decide(candidates, ctx(duration=6100_000), {})[T.CREDITS]

        assert spans(decision)[-1] == (sec(5643.0), sec(6023.0))
        assert decision.markers[-1].decided_by == ("server_markers",)
        assert decision.reason.endswith("; plus 1 later section from server markers")

    def test_end_cards_after_a_post_credits_scene_run_to_the_end(self):
        candidates = [text(7900.0, 8000.0, "Directed by", roll=True), credits(S.CHAPTERS, 7905.0)]
        candidates += [credits(S.SERVER_MARKERS, a, b, "plex-1") for a, b in [(7902.0, 8005.0), (8100.0, None)]]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert spans(decision)[-1] == (sec(8100.0), DUR)

    def test_a_start_the_same_server_shortened_is_still_told_beside_its_later_section(self):
        candidates = [credits(S.INTRODB, 5500.0, 5700.0), credits(S.SKIPDB, 5501.0, 5700.0)]
        candidates += [credits(S.SERVER_MARKERS, a, b, "plex-1") for a, b in [(5560.0, 5700.0), (5800.0, 5950.0)]]

        decision = decide(candidates, ctx(duration=6_000_000), {})[T.CREDITS]

        assert spans(decision) == [(sec(5560.0), sec(5700.0)), (sec(5800.0), sec(5950.0))]
        assert decision.reason.endswith("; plus 1 later section from server markers")
        assert shortened_by(decision) == ("plex-1",)
        assert type_phrase(decision).endswith("start moved to the server's own marker)")

    def test_an_importer_plugins_copy_adds_no_later_section(self):
        # The copy is the database it imports, which nothing checked against this file: only a server's own markers
        # say the credits come back.
        candidates = [text(5500.0, 5700.0, "Directed by", roll=True)]
        candidates += [
            Candidate(T.CREDITS, sec(a), sec(b), S.SERVER_MARKERS_IMPORTED, origin="jf-1", copied_from="introdb")
            for a, b in [(5500.0, 5700.0), (5800.0, 5950.0)]
        ]

        decision = decide(candidates, ctx(duration=6_000_000), {})[T.CREDITS]

        assert spans(decision) == [(sec(5500.0), sec(5700.0))]

    def test_without_a_later_server_section_nothing_is_added(self):
        candidates = [text(7900.0, None, "Directed by", roll=True), credits(S.SERVER_MARKERS, 7902.0, None, "plex-1")]

        decision = decide(candidates, ctx(), {})[T.CREDITS]

        assert len(decision.markers) == 1
        assert "later" not in decision.reason

    @staticmethod
    def _sections_then_two_server_ones(text_sections: int) -> list[Candidate]:
        starts = [7300.0 + 60 * i for i in range(text_sections)]
        candidates = [text(a, a + 30, roll=a == starts[0]) for a in starts]
        servers = [(starts[0] + 2, starts[0] + 32), (7900.0, 7930.0), (7960.0, 7990.0)]
        candidates += [credits(S.SERVER_MARKERS, a, b, "plex-1") for a, b in servers]
        return candidates

    @pytest.mark.parametrize(("text_sections", "added"), [(7, 1), (8, 0)], ids=["room-for-one", "full"])
    def test_later_sections_stop_at_eight_spans(self, text_sections, added):
        decision = decide(self._sections_then_two_server_ones(text_sections), ctx(), {})[T.CREDITS]

        assert len(decision.markers) == 8
        assert spans(decision)[:text_sections] == [
            (sec(7300.0 + 60 * i), sec(7330.0 + 60 * i)) for i in range(text_sections)
        ]
        assert [m for m in decision.markers if m.decided_by == ("server_markers",)] == (
            [Marker(T.CREDITS, sec(7900.0), sec(7930.0), ("server_markers",))] if added else []
        )
        assert ("plus 1 later section" in decision.reason) is bool(added)

    def test_only_the_best_ranked_servers_later_sections_are_added(self):
        candidates = [text(5508.0, 6024.0, "", roll=True)]
        candidates += [credits(S.SERVER_MARKERS, a, b, "plex-1") for a, b in [(5499.0, 5631.0), (6040.0, 6060.0)]]
        candidates += [
            credits(S.SERVER_MARKERS_IMPORTED, a, b, "jf-1") for a, b in [(5499.0, 5631.0), (6070.0, 6090.0)]
        ]

        decision = decide(candidates, ctx(duration=6100_000), {})[T.CREDITS]

        assert spans(decision)[1:] == [(sec(6040.0), sec(6060.0))]
        assert decision.reason.endswith("; plus 1 later section from server markers")
