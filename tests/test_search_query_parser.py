"""Tests for SearchQuery parser + rank scoring.

Pre-fix the Preview Inspector handed each vendor the raw query string
and let it figure out what to do. Three concrete failure modes:

* Plex's ``library.search(title="the.boys.s01e01.1080p.web.h264-rarbg")``
  scored zero hits — no Plex item has that literal title.
* Emby's ``searchTerm`` substring-matched ANY token, returning Wonder
  Boys / Nickel Boys / Jersey Boys when the user typed "the boys".
* Jellyfin returned nothing because ``searchTerm`` permission/scope
  issues weren't surfaced.

The new parser + rank helper sits between the user input and the
vendor-specific search call so every vendor sees a normalised
``(title, season, episode, tokens)`` block AND benefits from the same
relevance ranking pass.

Matrix coverage per .claude/rules/testing.md — every distinct input
shape gets a row:
  * canonical S##E## ("the boys s01e01")
  * release-style filename paste ("the.boys.s01e01.1080p.web.h264-rarbg")
  * alternate NxN notation ("the boys 1x01")
  * movie-only ("wonder boys", "boys state")
  * mixed case + Unicode + edge whitespace
  * empty / whitespace-only input
"""

from __future__ import annotations

import pytest

from media_preview_generator.search import SearchQuery, rank_score
from media_preview_generator.search.rank import filter_and_rank


class TestSearchQueryParse:
    @pytest.mark.parametrize(
        "raw,expected_title,expected_season,expected_episode",
        [
            ("the boys s01e01", "the boys", 1, 1),
            ("The Boys S01E01", "the boys", 1, 1),
            ("the.boys.s01e01.1080p.web.h264-rarbg", "the boys", 1, 1),
            # PROPER is release metadata — gets stripped from the right edge.
            ("The.Boys.S02E08.PROPER.1080p.WEB.H264-CAKES", "the boys", 2, 8),
            ("the boys 1x01", "the boys", 1, 1),
            ("the boys 12x345", "the boys", 12, 345),
            ("Show S2024E13", "show", 2024, 13),
            ("S01E01E02 Pilot", "pilot", 1, 1),
            ("Deadliest Catch s22e01 Kings of the Frozen North", "deadliest catch", 22, 1),
            # Movie-only — no S##E## present.
            ("wonder boys", "wonder boys", None, None),
            ("Wonder Boys (2000)", "wonder boys", None, None),
            ("The Boys - S01E01 - The Name of the Game WEBDL-1080p.mkv", "the boys", 1, 1),
            ("The.Boys.S01E01.1080p.mkv", "the boys", 1, 1),
            ("The Boys S01E01E02", "the boys", 1, 1),
            ("The.Boys.S01E01-E02.720p.HDTV.mkv", "the boys", 1, 1),
            ("The Boys S01E01 WEB", "the boys", 1, 1),
            ("The.Flash.2014.S01E01", "the flash", 1, 1),
            ("S01E01 Pilot 1080p", "pilot", 1, 1),
            ("Boys State", "boys state", None, None),
        ],
    )
    def test_parse_extracts_title_season_episode(self, raw, expected_title, expected_season, expected_episode):
        q = SearchQuery.parse(raw)
        assert q.title == expected_title, f"input={raw!r}"
        assert q.season == expected_season, f"input={raw!r}"
        assert q.episode == expected_episode, f"input={raw!r}"
        assert q.raw == raw

    @pytest.mark.parametrize(
        "raw,expected_title",
        [
            ("THE BOYS", "the boys"),
            ("LOST", "lost"),
            ("BREAKING BAD", "breaking bad"),
            ("The BOYS s01e01", "the boys"),
            ("The.Boys.S01E01.1080p.WEB-DL.H.264-RARBG", "the boys"),
            ("The.Boys.S01E01.1080p.WEB-DL.DDP5.1.H.264-RARBG", "the boys"),
            ("Show.2160p.x265-NTb", "show"),
        ],
    )
    def test_all_caps_titles_survive_and_release_tails_strip(self, raw, expected_title):
        assert SearchQuery.parse(raw).title == expected_title

    @pytest.mark.parametrize(
        "raw,expected_title",
        [
            # Words that are also release tags stay when nothing certain is beside them.
            ("Madame Web", "madame web"),
            ("Charlotte's Web", "charlotte's web"),
            ("The Web", "the web"),
            ("Dark Web IMAX", "dark web imax"),
            ("Indecent Proper", "indecent proper"),
            ("Extended", "extended"),
            ("Snowden Uncut", "snowden uncut"),
            ("2.0", "2 0"),
            ("Area 5.1", "area 5 1"),
            # Beside a certain tag they are release tags.
            ("the boys 1080p web", "the boys"),
            ("Movie 2160p REMUX", "movie"),
            ("Show 1080p WEB-CAKES", "show"),
            # A year goes only in brackets or where the release tags start, and only if a word is left.
            ("Madame.Web.2024.1080p", "madame web"),
            ("The.Matrix.1999.1080p.BluRay.x264-GROUP", "the matrix"),
            ("1917", "1917"),
            ("1917.1080p", "1917"),
            ("1917.2019.1080p", "1917"),
            ("Space 1999", "space 1999"),
            ("Blade Runner 2049", "blade runner 2049"),
            ("(2000)", "2000"),
        ],
    )
    def test_title_words_and_years_that_look_like_release_tags(self, raw, expected_title):
        assert SearchQuery.parse(raw).title == expected_title

    def test_empty_input_is_empty_query(self):
        q = SearchQuery.parse("")
        assert q.is_empty
        assert q.tokens == ()
        assert q.season is None and q.episode is None

    def test_whitespace_only_is_empty_query(self):
        q = SearchQuery.parse("   \t\n  ")
        assert q.is_empty

    def test_none_is_empty_query(self):
        q = SearchQuery.parse(None)
        assert q.is_empty

    def test_tokens_lowercased(self):
        q = SearchQuery.parse("The Boys")
        assert q.tokens == ("the", "boys")

    def test_release_junk_only_stripped_from_right_edge(self):
        # "1080p" at the end gets stripped; "boys" never does even
        # though it's a common word.
        q = SearchQuery.parse("Boys State 1080p")
        assert q.title == "boys state"
        assert q.tokens == ("boys", "state")

    @pytest.mark.parametrize(
        ("raw", "expected_title"),
        [("HDR Story", "hdr story"), ("The Proper Way", "the proper way")],
        ids=["tag-at-the-start", "tag-in-the-middle"],
    )
    def test_release_tags_away_from_the_right_edge_are_kept(self, raw, expected_title):
        assert SearchQuery.parse(raw).title == expected_title

    def test_has_episode_property(self):
        assert SearchQuery.parse("the boys s01e01").has_episode is True
        assert SearchQuery.parse("the boys").has_episode is False
        assert SearchQuery.parse("").has_episode is False


class TestRankScore:
    def test_exact_title_match_scores_1(self):
        q = SearchQuery.parse("the boys")
        assert rank_score(q, "The Boys") == 1.0

    def test_prefix_match_scores_0_8(self):
        q = SearchQuery.parse("the boys")
        assert rank_score(q, "The Boys' Life") == 0.8

    def test_all_tokens_present_scores_0_5(self):
        q = SearchQuery.parse("the boys")
        assert rank_score(q, "Boys, Behold The") == 0.5

    def test_partial_token_match_scores_0_2(self):
        q = SearchQuery.parse("the boys")
        # Only "boys" matches; "the" isn't there.
        assert rank_score(q, "Wonder Boys") == 0.2

    def test_no_overlap_scores_0(self):
        q = SearchQuery.parse("the boys")
        assert rank_score(q, "Game of Thrones") == 0.0

    def test_episode_context_bonus_for_series(self):
        """When the user typed S##E##, Series candidates get a small
        bump so they beat coincidentally-named Movies."""
        q = SearchQuery.parse("the boys s01e01")
        series_score = rank_score(q, "The Boys", candidate_type="series")
        movie_score = rank_score(q, "The Boys", candidate_type="movie")
        assert series_score > movie_score

    def test_no_episode_context_bonus_for_plain_query(self):
        q = SearchQuery.parse("the boys")
        series_score = rank_score(q, "The Boys", candidate_type="series")
        movie_score = rank_score(q, "The Boys", candidate_type="movie")
        # No bonus because the query carries no S##E## hint.
        assert series_score == movie_score

    def test_empty_query_scores_0(self):
        q = SearchQuery.parse("")
        assert rank_score(q, "Anything") == 0.0


class TestFilterAndRank:
    def test_filter_floor_drops_noise(self):
        """Live regression: 'the boys' against [The Boys, Wonder Boys,
        Nickel Boys, Jersey Boys, Bad Boys, Boys State, Good Boys].
        Pre-fix all 7 came back unranked — the user got 6 wrong hits
        before the right one. With the 0.3 floor, only The Boys
        survives (1.0 score); the rest fall below the threshold.
        """
        q = SearchQuery.parse("the boys")
        candidates = [
            ("The Boys", "series", "carrier-the-boys"),
            ("Wonder Boys", "movie", "carrier-wonder"),
            ("Nickel Boys", "movie", "carrier-nickel"),
            ("Jersey Boys", "movie", "carrier-jersey"),
            ("Bad Boys", "movie", "carrier-bad"),
            ("Boys State", "movie", "carrier-state"),
            ("Good Boys", "movie", "carrier-good"),
        ]
        result = filter_and_rank(q, candidates)
        # The Boys is the only candidate that scores above the 0.3 floor.
        # Wonder/Nickel/Jersey/Bad/Good Boys score 0.2 (only "boys"
        # matches — "the" is missing). Boys State scores 0.2 as well.
        assert result == ["carrier-the-boys"], f"Expected only The Boys above floor; got {result}"

    def test_filter_keeps_all_top_tier_matches(self):
        q = SearchQuery.parse("game of")
        candidates = [
            ("Game of Thrones", "series", "got"),
            ("The Game", "series", "the-game"),  # 0.2 — only "game" matches
            ("Game of Cards", "series", "cards"),
            ("Game", "series", "game"),  # 0.2 — partial
        ]
        result = filter_and_rank(q, candidates)
        # Both "Game of Thrones" and "Game of Cards" prefix-match → 0.8.
        # "The Game" and "Game" only have one token → 0.2 → below floor.
        assert "got" in result
        assert "cards" in result
        assert "the-game" not in result
        assert "game" not in result

    def test_filter_orders_by_score_descending(self):
        q = SearchQuery.parse("the boys")
        candidates = [
            ("Boys, Behold The", "series", "tokens-only"),  # 0.5
            ("The Boys", "series", "exact"),  # 1.0
            ("The Boys' Life", "series", "prefix"),  # 0.8
        ]
        result = filter_and_rank(q, candidates)
        assert result == ["exact", "prefix", "tokens-only"]

    @pytest.mark.parametrize(
        "raw,names,expected",
        [
            ("Madame Web", ["Madame", "Madame Secretary", "Madame Web"], "Madame Web"),
            (
                "The Boys - S01E01 - The Name of the Game WEBDL-1080p.mkv",
                ["Wonder Boys", "The Boys S01E01"],
                "The Boys S01E01",
            ),
            ("The.Matrix.1999.1080p.BluRay.x264-GROUP", ["The Matrix"], "The Matrix"),
            ("Wonder Boys (2000)", ["Wonder Boys"], "Wonder Boys"),
            ("Blade.Runner.2049.1080p", ["Blade Runner", "Blade Runner 2049"], "Blade Runner 2049"),
        ],
    )
    def test_pasted_names_find_the_title_first(self, raw, names, expected):
        result = filter_and_rank(SearchQuery.parse(raw), [(name, "movie", name) for name in names])
        assert result[:1] == [expected]
