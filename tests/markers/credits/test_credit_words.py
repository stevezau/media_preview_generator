"""Credit words: the OCR lines of the #449 experiment's 29 hand-labelled windows (15 credits the app missed, 14 story
text Plex marked), text only, tell credits from story."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from media_preview_generator.markers.credits import cards, credit_words
from media_preview_generator.markers.credits.cards import CardKind, card_kind

WINDOWS = json.loads((Path(__file__).parent / "fixtures" / "credit_cards.json").read_text())


def _kinds(window: list[list[str]]) -> list[CardKind]:
    return [card_kind(lines) for lines in window]


class TestWindows:
    def test_every_credit_window_has_a_credit_card(self) -> None:
        missed = [wid for wid, window in WINDOWS["credits"].items() if CardKind.CREDIT not in _kinds(window)]

        assert missed == []

    def test_no_story_window_has_a_credit_card(self) -> None:
        wrong = [wid for wid, window in WINDOWS["story"].items() if CardKind.CREDIT in _kinds(window)]

        assert wrong == []

    def test_the_misread_spanish_card_needs_the_fuzzy_match(self) -> None:
        card_lines = [lines for lines in sum(WINDOWS["credits"].values(), []) if "DIREGCIÓN" in lines]
        assert card_lines

        assert credit_words.has_role(card_lines[0])


class TestRoles:
    def test_one_edit_only_for_long_words(self) -> None:
        assert not credit_words.has_role(["cost"])
        assert credit_words.has_role(["cast"])
        assert credit_words.has_role(["Cinematograpby"])
        assert not credit_words.has_role(["Cinemategrephy"])
        assert not credit_words.has_role(["Prodacor"])

    def test_phrases_match_as_consecutive_words(self) -> None:
        assert credit_words.roles_in(["DIRECTED BY", "Jane Doe"]) == ("directed by",)
        assert credit_words.roles_in(["by", "Directed"]) == ()

    def test_accents_are_optional(self) -> None:
        assert credit_words.has_role(["DIRECCION"])
        assert credit_words.has_role(["Dirección"])

    def test_presents_alone_is_not_a_role(self) -> None:
        # A studio's presenting card, not a credit.
        assert not credit_words.has_role(["PRESENTS"])

    def test_kamera_matches_exactly_only(self) -> None:
        # One edit would make "Camera 2" (a live shot's label) a German credit.
        assert credit_words.has_role(["Kamera"])
        assert not credit_words.has_role(["Camera 2"])
        assert not credit_words.has_role(["LIVE", "Camera 2"])

    def test_everyday_words_one_letter_from_a_role_are_not_misreads(self) -> None:
        # A weigh-in board ("STARTING WEIGHT") and a menu ("TASTING NOTES") say what they say.
        assert not credit_words.has_role(["STARTING WEIGHT", "CURRENT WEIGHT"])
        assert not credit_words.has_role(["TASTING NOTES"])
        # Misreads seen on real credits still match, and so do a role's own forms.
        assert credit_words.has_role(["PRADUCER"])
        assert credit_words.has_role(["Superuisor"])
        assert credit_words.has_role(["Composed by"])

    def test_a_long_line_matches_roles_exactly_only(self) -> None:
        assert not credit_words.has_role(["EN EL 2022, LAS NACIONES UNIDAS REPORTÓ"])
        assert credit_words.has_role(["Reportó"])  # a role line read with one letter wrong
        assert credit_words.has_role(["Directed by JOHN FRANCIS DALEY and JONATHAN GOLDSTEIN"])

    def test_only_whole_words_count(self) -> None:
        assert not credit_words.has_role(["Forecast"])
        assert not credit_words.has_role(["Castle Black"])


class TestRoleThenName:
    @pytest.mark.parametrize(
        ("lines", "expected"),
        [
            (["Directed by", "Jane Doe"], True),
            (["Cast", "Chris Evans", "Scarlett Johansson"], True),
            (["Executive Producer", "JANE DOE"], True),
            (["JOHN BRENNAN", "Former CIA Director"], False),  # a lower third: the name comes first
            (["Directed by"], False),
            (["LIVE", "Camera 2"], False),
            (["Chris Evans", "Scarlett Johansson"], False),
        ],
    )
    def test_a_role_line_with_a_name_line_below_it(self, lines: list[str], expected: bool) -> None:
        assert credit_words.role_then_name(lines) is expected


class TestNames:
    @pytest.mark.parametrize(
        ("lines", "count"),
        [
            (["Chris Evans", "Scarlett Johansson"], 2),
            (["CHRIS EVANS", "SCARLETT JOHANSSON", "Anthony Mackie"], 3),
            (["for Glenn McQueen", "1960 - 2002"], 0),
            (["Chief Of Police"], 1),
            (["JUNIOR | QUARTERBACK", "National Reconnaissance Office, 2019-21"], 0),
            (["Madonna"], 0),
            (["A Very Long Name With Five Words"], 0),
            (["Aaaaaaaaaaaaaaaaaa Bbbbbbbbbbbbbbbbbbb Ccccccccccc"], 0),
        ],
    )
    def test_name_lines_are_two_to_four_capitalised_words(self, lines: list[str], count: int) -> None:
        assert credit_words.name_lines(lines) == count


class TestCardKind:
    def test_epilogue_sentence_is_prose(self) -> None:
        lines = ["Robert Hanssen is now serving a life sentence", "in a federal prison."]

        assert card_kind(lines) is CardKind.PROSE

    def test_a_role_makes_a_credit_card(self) -> None:
        assert card_kind(["Directed by", "Jane Doe"]) is CardKind.CREDIT

    def test_two_names_make_a_credit_card(self) -> None:
        assert card_kind(["Chris Evans", "Scarlett Johansson"]) is CardKind.CREDIT

    def test_one_name_is_something_else(self) -> None:
        assert card_kind(["Glenn McQueen"]) is CardKind.OTHER

    def test_prose_wins_over_a_role(self) -> None:
        lines = ["The producer of the show was arrested in 1994 and", "Executive Producer", "died in prison."]

        assert credit_words.has_role(lines)
        assert card_kind(lines) is CardKind.PROSE


class TestIsSentence:
    def test_an_epilogue_line_is_a_sentence(self) -> None:
        assert cards.is_sentence(["Among the 50 are Jimmy Burke and Paul Vario", "Both die in prison"])

    def test_titles_logos_and_credits_are_not(self) -> None:
        assert not cards.is_sentence(["KING OTTO"])
        assert not cards.is_sentence([])
        assert not cards.is_sentence(["Photos and Home Movies of the Watermelon Woman by", "Zoe Leonard"])


class TestDocuments:
    def test_a_form_on_screen_is_no_credit(self) -> None:
        form = ["STATE OF MARYLAND", "BALTIMORE POLICE DEPARTMENT", "FORM 204/3 rev. 4", "Name", "JENKINS", "H383",
                "9477", "CHARLIE", "Supervisor", "SOUTHEASTERN DISTRICT", "2C09", "RUN SHEET", "1500"]  # fmt: skip
        assert card_kind(form) is CardKind.OTHER

    @pytest.mark.parametrize(
        ("codes", "kind"),
        [(["H383", "9477", "2C09"], CardKind.OTHER), (["H383", "9477"], CardKind.CREDIT)],
        ids=["three-code-lines-make-a-document", "two-do-not"],
    )
    def test_lines_of_bare_codes_make_a_card_a_document(self, codes: list[str], kind: CardKind) -> None:
        assert card_kind([*codes, "Supervisor"]) is kind

    def test_a_cast_list_with_numbered_parts_is_a_credit(self) -> None:
        cast = ["CAST", "Medical Officer #1", "JOHN DOE", "Medical Officer #2", "JANE ROE", "© 2024"]
        assert card_kind(cast) is CardKind.CREDIT


class TestBilling:
    @pytest.mark.parametrize("word", ["police", "FOOTAGE", "AIRPGRT", "RECORDINO"])
    def test_everyday_words_and_their_misreads_are_everyday(self, word: str) -> None:
        assert credit_words.is_everyday(word)

    @pytest.mark.parametrize("word", ["PRATT", "KOIZUMI", "NINTENDO", "SMOOVE"])
    def test_names_are_not_everyday(self, word: str) -> None:
        assert not credit_words.is_everyday(word)

    def test_billed_names_are_capitals_with_an_uncommon_word(self) -> None:
        assert credit_words.billed_names(["CHRIS PRATT", "Chris Pratt", "KEEP SILENCE", "NINTENDO TEAM"]) == [
            "CHRIS PRATT",
            "NINTENDO TEAM",
        ]

    @pytest.mark.parametrize(
        ("lines", "billing"),
        [
            (["CHRIS PRATT"], True),
            (["COLUMBIA PICTURES", "PRESENTS", "0771T6"], True),
            (["MAVERICK MCNEALY", "U.S. RYDER CUP RANK #10"], False),
            (["HELP DESK"], False),
            (["ADAC"], False),
        ],
    )
    def test_a_billing_card_holds_names_and_a_studios_words_only(self, lines: list[str], billing: bool) -> None:
        assert cards.is_billing(lines) is billing

    def test_cards_are_told_apart_by_their_uncommon_words(self) -> None:
        assert credit_words.billed_words(["AND PEELE"]) & credit_words.billed_words(["KEYAND PEELE"]) == {"peele"}


@pytest.mark.parametrize("line", ["casting was doomed", "Why the director is leaving", "Who has the music"])
def test_a_role_word_in_a_sentence_is_no_role(line: str) -> None:
    assert credit_words.roles_in([line]) == ()


@pytest.mark.parametrize("line", ["Casting by", "Director of Photography", "Original music by"])
def test_a_role_line_still_reads_its_role(line: str) -> None:
    assert credit_words.roles_in([line])


@pytest.mark.parametrize("name", ["JOHN CARPENTER", "TOM HANKS", "JACK BLACK", "Will Smith", "JORDAN JENSEN"])
def test_names_of_everyday_words_still_read_as_names(name: str) -> None:
    assert credit_words.names_in([name]) == [name]
    assert credit_words.role_then_name(["DIRECTED BY", name])


@pytest.mark.parametrize("line", ["Directed by Will Gluck", "Music by Will Bates"])
def test_a_capitalised_sentence_word_is_a_name(line: str) -> None:
    assert credit_words.roles_in([line])


def test_a_fragment_of_a_word_bills_nobody() -> None:
    assert credit_words.billed_names(["ERK LEY"]) == []
    assert credit_words.billed_names(["HAL FINNEY"]) == ["HAL FINNEY"]


@pytest.mark.parametrize("line", ["CO-STARRING", "INTRODUCING", "VERY SPECIAL APPEARANCES"])
def test_billing_headings_are_roles(line: str) -> None:
    assert credit_words.roles_in([line, "SUHASIN MULAY"])


@pytest.mark.parametrize(
    "lines",
    [
        ["2ND LT ARUN KHETARPAL, PVC", "AGASTYA NANDA"],
        ["CAPT VIJENDRA MALHOTRA (MALLU)", "LT COL HANUT SINGH", "RAHUL DEV", "VIVAAN SHAH"],
        ["Detective Sarah Linden", "Mireille Enos"],
    ],
)
def test_characters_beside_their_actors_are_a_cast_list(lines: list[str]) -> None:
    assert credit_words.is_cast_list(lines)


@pytest.mark.parametrize(
    "lines",
    [
        ["MAJOR LEAGUE BASEBALL", "OPENING DAY"],
        ["Dr. Anthony Fauci", "Director, NIAID"],
        ["BRIG MADAN LAL KHETARPAL (RETD) WITH BRIG KM NISAR (RETD)"],
        ["Detective Sarah Linden", "who was never found"],
        ["LT COL HANUT SINGH", "CAPT VIJENDRA MALHOTRA", "2ND LT BRIJENDRA SINGH", "RAHUL DEV"],
    ],
)
def test_a_lower_third_a_caption_or_a_sign_is_no_cast_list(lines: list[str]) -> None:
    assert not credit_words.is_cast_list(lines)


@pytest.mark.parametrize(
    ("path", "keys"),
    [
        ("/m/I Can Only Imagine 2 (2026) {tmdb-1}/I Can Only Imagine 2 (2026) {imdb-tt1} - [WEBDL-1080p]-X.mkv",
         {"icanonlyimagine2"}),
        ("/tv/Wild Cards (2024) {tvdb-1}/Season 03/Wild Cards (2024) - S03E05 - The Heist [WEBDL-1080p].mkv",
         {"wildcards"}),
        ("/m/Up (2009)/Up (2009).mkv", set()),
    ],
)  # fmt: skip
def test_a_files_title_comes_from_its_name_and_folder(path: str, keys: set[str]) -> None:
    assert credit_words.title_keys(path) == keys


def test_a_title_card_reads_as_the_title_whatever_its_spacing() -> None:
    keys = credit_words.title_keys("/m/I Can Only Imagine 2 (2026)/I Can Only Imagine 2 (2026).mkv")

    assert credit_words.shows_title(["I CANONLY", "IMAGINE 2"], keys)
    assert not credit_words.shows_title(["I CAN ONLY IMAGINE 2", "Directed by Andrew Erwin"], keys)


@pytest.mark.parametrize(
    ("title", "keys"),
    [
        ("PREZIDENTKA", {"prezidentka"}),
        ("Amélie Poulain", {"ameliepoulain"}),
        ("UP", set()),
        ("", set()),
        (None, set()),
    ],
)
def test_an_original_title_reads_as_one_key(title: str | None, keys: set[str]) -> None:
    assert credit_words.title_keys_of(title) == keys


class TestCjkRoles:
    @pytest.mark.parametrize(
        ("lines", "roles"),
        [
            (["脚本金田一士", "絵コンテ"], ("脚本", "絵コンテ")),  # a role runs into the name beside it
            (["腳本昇金田一士"], ("腳本",)),  # the traditional form
            (["色指定·仕上検查", "湯尾あゆみ"], ("色指定", "仕上")),
            (["导演 张艺谋"], ("导演",)),
            (["극본 박혜련", "연출 박신우"], ("극본", "연출")),
        ],
    )
    def test_a_role_in_japanese_chinese_or_korean_is_found_inside_a_line(self, lines, roles):
        assert credit_words.roles_in(lines) == roles
        assert cards.card_kind(lines) == cards.CardKind.CREDIT

    @pytest.mark.parametrize("lines", [["今日は天気がいい"], ["歌"], ["안녕하세요"]])
    def test_a_sentence_or_a_single_character_is_no_role(self, lines):
        assert credit_words.roles_in(lines) == ()


@pytest.mark.parametrize(
    "lines",
    [
        ["Rezyseria", "Kordian Kadziela"],  # Polish, read off 1670's roll without its accents
        ["Zdjęcia", "Pawel Flis"],
        ["Režie", "Hana Krtičková"],  # Czech
        ["Scénář", "Jan Novák"],
        ["Regi", "Lasse Hallström"],  # Swedish
        ["Instruktør", "Thomas Vinterberg"],  # Danish and Norwegian
        ["Ohjaus", "Aki Kaurismäki"],  # Finnish
        ["Yönetmen", "Nuri Bilge Ceylan"],  # Turkish
        ["Rendező", "Ildikó Enyedi"],  # Hungarian
        ["Režija", "Dalibor Matanić"],  # Croatian
        ["Sutradara", "Joko Anwar"],  # Indonesian
        ["Muziek", "Jan Smit"],  # Dutch
        ["Translation", "Jane Doe"],  # a dubbing or subtitle card
        ["Dubbing Director", "Jane Doe"],
    ],
)
def test_credit_roles_read_in_other_languages(lines: list[str]) -> None:
    assert credit_words.role_then_name(lines)


@pytest.mark.parametrize("line", ["Regina", "Foto Booth", "Ohio Muziekschool", "Bozeman, Montana", "MONTANA"])
def test_a_word_near_a_new_role_is_no_role(line: str) -> None:
    assert not credit_words.has_role([line])


@pytest.mark.parametrize("line", ["キャスト", "スタッフ", "エンディングテーマ「春」", "演员表", "출연진"])
def test_cast_and_staff_headings_in_cjk_are_roles(line: str) -> None:
    # The Ramparts of Ice: its ending's cast card reads "キャスト" over the voice cast.
    assert credit_words.has_role([line])


def test_a_crew_card_in_lower_case_with_a_jr_is_a_credit() -> None:
    # Jackass 3.5's crew cards are set in lower case; "jr." ends a name, not a sentence.
    lines = ['"b" first assistant camera', "john ellingwood", "additional first assistant camera", "michael endler",
             '"c" first assistant camera', "maryan zurek", "3d video engineers", "bryce shields", "n. owen taylor, jr.",
             "second assistant camera", "brandon mckenzie", "camera production assistant", "ryan earl"]  # fmt: skip
    assert card_kind(lines) is CardKind.CREDIT


def test_a_sentence_still_ends_in_a_full_stop() -> None:
    assert cards.is_prose(["He was released in 1994 and", "returned to his family in Ohio."])


@pytest.mark.parametrize(("lines", "shown"), [(["SONS OF"], True), (["SONS OF ANARCHY"], True), (["SON"], False),
                                              (["ANARCHY"], False), (["SONS OF ANARCHY 2"], False)])  # fmt: skip
def test_a_card_shows_the_titles_start(lines: list[str], shown: bool) -> None:
    assert credit_words.shows_title_start(lines, frozenset({"sonsofanarchy"})) is shown


def test_a_misread_english_director_is_still_a_role() -> None:
    # "dubbing director" is matched exactly; the English "director" keeps its one-letter tolerance.
    assert credit_words.roles_in(["DIRECTCR", "Jane Doe"])


def test_a_short_caption_is_no_part_of_a_longer_title() -> None:
    assert not credit_words.shows_title_start(["LOST."], frozenset({"lostcity"}))
    assert credit_words.shows_title_start(["LOST"], frozenset({"lost"}))


def test_names_listed_between_commas_are_names() -> None:
    line = "QALANDRI MURTAZA, ANNA TSAOUSI, FREDERICK POINTON, GABRIELA OBIALA, ELENI IFANTI,"
    assert credit_words.names_in([line]) == [
        "QALANDRI MURTAZA", "ANNA TSAOUSI", "FREDERICK POINTON", "GABRIELA OBIALA", "ELENI IFANTI",
    ]  # fmt: skip


def test_a_sentence_with_commas_lists_no_names() -> None:
    assert credit_words.names_in(["When we got to Paris, Texas, the rain had stopped, and we went home."]) == []


def test_two_places_between_commas_list_no_names() -> None:
    assert credit_words.names_in(["Paris, Texas"]) == []


def test_names_in_lower_case_count_on_a_card_set_in_lower_case() -> None:
    lines = ["pete franciosa", "randa tabet", "roan england", "rob roskopp", "rocko clapp", "roger alan wade",
             "lily nicholson", "linda mcghehey", "pharmacists everywhere"]  # fmt: skip
    assert credit_words.lower_name_lines(lines) == 8
    assert cards.is_roll(lines)


def test_everyday_words_in_lower_case_are_no_roll() -> None:
    lines = ["see you soon", "back in a minute", "open late", "free parking", "no entry", "fresh bread",
             "hot coffee", "good food", "come in"]  # fmt: skip
    assert not cards.is_roll(lines)


def test_parts_beside_actors_in_capitals_are_a_cast_list() -> None:
    assert credit_words.is_cast_list(["Coach Tucker", "GREG COLLINS", "Stalled Car Guy", "DOUGALD PARK"])
    assert credit_words.is_cast_list(["Newscasters", "MICHAEL BROWNLEE", "TED GARCIA", "MARIA QUIBAN"])


def test_a_lower_third_is_no_cast_list() -> None:
    assert not credit_words.is_cast_list(["Jane Doe", "FORMER CIA DIRECTOR"])


def test_a_role_read_without_its_space_is_that_role() -> None:
    assert "produced by" in credit_words.roles_in(["PRODUCEDBY", "DAVID BYRNE"])


def test_a_small_kana_read_full_size_is_that_heading() -> None:
    assert "キャスト" in credit_words.roles_in(["キヤスト", "坂本太郎"])


def test_a_roll_of_names_in_japanese_is_a_roll() -> None:
    lines = ["ディアス", "松田健一郎", "アルナー", "若山詩音", "クラウス", "坂泰斗", "セナイ", "伊藤美来", "アイハン"]
    assert cards.is_roll(lines)


@pytest.mark.parametrize("letter", ["か", "カ", "\u3400", "漢", "한", "\uf900"])
def test_every_script_told_from_latin_letters_can_also_spell_a_name(letter: str) -> None:
    # Hiragana, katakana, rare and common Han, Hangul, and the Han letters kept for old encodings.
    assert credit_words.is_cjk(f"Mr {letter}")
    assert credit_words.cjk_name_lines([f"{letter}・{letter}"]) == 1


def test_a_sentence_in_japanese_is_no_name() -> None:
    assert credit_words.cjk_name_lines(["夕焼けの街で君を待っていたんだよ。", "そうだね、行こう"]) == 0


@pytest.mark.parametrize("line", ["撮影を始めよう", "ご協力ありがとう", "背景を見て", "导演来了"])
def test_a_subtitle_holding_a_role_word_is_no_staff_card(line: str) -> None:
    assert not credit_words.cjk_staff_card([line])
    assert not credit_words.cjk_staff_card([line, "そうだね"])


def test_a_staff_card_in_japanese_is_one() -> None:
    assert credit_words.cjk_staff_card(["脚本岡田邦彦", "コンテ今泉賢一", "演出貝谷言成"])
    assert credit_words.cjk_staff_card(["キヤスト", "坂本太郎", "杉田智和"])


@pytest.mark.parametrize(
    "lines",
    [["Two Weeks Earlier", "NEW YORK CITY", "BROOKLYN NY"], ["Three Years Later", "LONDON ENGLAND", "LOS ANGELES"]],
)
def test_a_time_caption_over_places_is_no_cast_list(lines: list[str]) -> None:
    assert not credit_words.is_cast_list(lines)


@pytest.mark.parametrize(
    ("line", "role"),
    [("Yap\u0131mc\u0131", "yapimci"), ("regiss\u00f8r", "regissor"), ("Instrukt\u00f8r", "instruktor")],
)
def test_letters_nfkd_leaves_whole_fold_to_their_plain_letter(line: str, role: str) -> None:
    assert credit_words.roles_in([line]) == (role,)


def test_a_title_card_folds_the_same_letters() -> None:
    assert credit_words.title_key("\u0141\u00f3d\u017a \u0110\u00f8\u0131") == "lodzdoi"


@pytest.mark.parametrize("line", ["In Memoriam.", "In loving memory.", "EN MEMORIA."])
def test_a_full_stop_does_not_hide_a_dedication(line: str) -> None:
    lines = [line, "CARLOS PAEZ", "ROBERTO CANESSA", "ALFREDO DELGADO"]
    assert credit_words.is_dedication(lines)
    assert not credit_words.is_cast_list(lines)
    assert not cards.is_billing(lines)


def test_a_trailing_full_stop_bills_the_same_person() -> None:
    assert credit_words.billed_words(["CHRIS PRATT."]) == credit_words.billed_words(["CHRIS PRATT"])
