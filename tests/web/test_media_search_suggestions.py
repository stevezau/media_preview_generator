"""Container-level ``search_suggestions`` for the Manual Generation picker.

It keeps shows whole: a show hit carries its folder(s) so the dispatcher can
expand the folder into episodes, while movies and standalone episodes stay leaf
hits. The servers' own search matches substrings without ranking ("the boys"
also brings back "Wonder Boys"), so hits are ranked here.

Matrix coverage per .claude/rules/testing.md:
  * vendor: Plex (own hub search), Emby + Jellyfin (shared _embyish path)
  * kind: show (kept whole), movie, episode (S##E## drilled/filtered)
  * the contract that matters: a show is ONE suggestion with its folder
    paths and is NEVER expanded into per-episode rows.
"""

from __future__ import annotations

from functools import partial
from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.servers.plex import PlexServer
from tests.helpers.media_servers import emby_server, jellyfin_server, plex_server

_plex = partial(plex_server, name="Plex", token="t")
_emby = partial(emby_server, name="EmbyTest", auth={"method": "api_key", "api_key": "k", "user_id": "u"})
_jelly = partial(jellyfin_server, name="JellyTest", url="http://jelly:8096", auth={"method": "api_key", "api_key": "k"})


# ---------------------------------------------------------------------------
# Plex
# ---------------------------------------------------------------------------


class TestPlexSearchSuggestions:
    def test_show_query_keeps_show_whole_with_all_folders(self):
        """A show hit becomes ONE ``show`` suggestion carrying every disk
        folder (Plex spreads a show across mounts) — never expanded into
        episodes. This is the whole point of the picker vs. the inspector.
        """
        server = _plex()
        show = MagicMock()
        show.type = "show"
        show.title = "Ben 10 Ultimate Alien"
        show.year = 2010
        show.leafCount = 52
        show.librarySectionID = 3
        show.locations = [
            "/disk/TV Shows/Ben 10 - Ultimate Alien",
            "/disk2/TV Shows/Ben 10 - Ultimate Alien",
        ]
        fake_plex = MagicMock()
        fake_plex.search.return_value = [show]

        with patch.object(PlexServer, "connect", return_value=fake_plex):
            results = server.search_suggestions("Ben 10 Ultimate Alien", limit=10)

        assert len(results) == 1
        s = results[0]
        assert s.kind == "show"
        assert s.remote_paths == (
            "/disk/TV Shows/Ben 10 - Ultimate Alien",
            "/disk2/TV Shows/Ben 10 - Ultimate Alien",
        )
        assert s.child_count == 52
        assert s.library_id == "3"
        # The defining contract: a show is kept whole, not expanded.
        show.episodes.assert_not_called()

    def test_an_episode_query_drops_movies_that_share_a_word(self):
        movie = MagicMock()
        movie.type = "movie"
        movie.title = "Wonder Boys"
        movie.locations = ["/disk/Movies/Wonder Boys.mkv"]
        fake_plex = MagicMock()
        fake_plex.search.return_value = [movie]

        with patch.object(PlexServer, "connect", return_value=fake_plex):
            results = _plex().search_suggestions("the boys s02e03", limit=10)

        assert results == []

    def test_movie_query_returns_movie_file(self):
        server = _plex()
        movie = MagicMock()
        movie.type = "movie"
        movie.title = "Inception"
        movie.year = 2010
        movie.librarySectionID = 1
        movie.locations = ["/disk/Movies/Inception (2010)/Inception.mkv"]
        fake_plex = MagicMock()
        fake_plex.search.return_value = [movie]

        with patch.object(PlexServer, "connect", return_value=fake_plex):
            results = server.search_suggestions("Inception", limit=10)

        assert len(results) == 1
        assert results[0].kind == "movie"
        assert results[0].remote_paths == ("/disk/Movies/Inception (2010)/Inception.mkv",)

    def test_season_episode_query_drills_to_single_episode(self):
        """``S##E##`` in the query drills the matched show straight to that
        one episode file instead of returning the whole show.
        """
        server = _plex()
        show = MagicMock()
        show.type = "show"
        show.title = "The Office"
        show.year = 2005
        show.librarySectionID = 4
        show.locations = ["/data/TV/The Office"]
        episode = MagicMock()
        episode.locations = ["/data/TV/The Office/Season 02/The Office S02E01.mkv"]
        episode.grandparentTitle = "The Office"
        episode.seasonEpisode = "s02e01"
        episode.year = 2005
        show.episode.return_value = episode
        fake_plex = MagicMock()
        fake_plex.search.return_value = [show]

        with patch.object(PlexServer, "connect", return_value=fake_plex):
            results = server.search_suggestions("The Office S02E01", limit=10)

        assert len(results) == 1
        s = results[0]
        assert s.kind == "episode"
        assert s.title == "The Office S02E01"
        assert s.remote_paths == ("/data/TV/The Office/Season 02/The Office S02E01.mkv",)
        show.episode.assert_called_once_with(season=2, episode=1)

    def test_a_failed_search_raises_so_the_caller_can_say_the_server_failed(self):
        fake_plex = MagicMock()
        fake_plex.search.side_effect = RuntimeError("search failed")

        with patch.object(PlexServer, "connect", return_value=fake_plex):
            with pytest.raises(RuntimeError, match="search failed"):
                _plex().search_suggestions("The Office", limit=10)

    def test_one_show_whose_episode_cannot_be_read_does_not_lose_the_others(self):
        broken, healthy = MagicMock(), MagicMock()
        for show in (broken, healthy):
            show.type, show.title, show.year, show.librarySectionID = "show", "The Office", 2005, 4
        broken.episode.side_effect = RuntimeError("no such episode")
        healthy.episode.return_value.locations = ["/data/TV/The Office UK/S02E01.mkv"]
        healthy.episode.return_value.grandparentTitle = "The Office"
        healthy.episode.return_value.seasonEpisode = "s02e01"
        healthy.episode.return_value.year = 2001
        fake_plex = MagicMock()
        fake_plex.search.return_value = [broken, healthy]

        with patch.object(PlexServer, "connect", return_value=fake_plex):
            results = _plex().search_suggestions("The Office S02E01", limit=10)

        assert [r.remote_paths for r in results] == [("/data/TV/The Office UK/S02E01.mkv",)]

    def test_empty_query_returns_empty_without_connecting(self):
        server = _plex()
        with patch.object(PlexServer, "connect") as conn:
            results = server.search_suggestions("", limit=10)
        assert results == []
        conn.assert_not_called()


# ---------------------------------------------------------------------------
# Emby / Jellyfin (shared _embyish path)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("server_factory", [_emby, _jelly])
class TestEmbyishSearchSuggestions:
    def test_show_query_keeps_series_whole(self, server_factory):
        """A Series hit becomes ONE ``show`` suggestion with its folder Path
        and episode count — NOT drilled into /Shows/{id}/Episodes.
        """
        server = server_factory()
        series = {
            "Id": "s1",
            "Type": "Series",
            "Name": "Ben 10",
            "Path": "/data/TV/Ben 10",
            "ProductionYear": 2005,
            "RecursiveItemCount": 52,
        }

        def router(params):
            if params.get("NameStartsWith") == "ben 10":
                return [series]
            if params.get("searchTerm") == "ben 10":
                return [series]  # also surfaces in fallback; must dedup
            return []

        with (
            patch.object(type(server), "query_items", side_effect=router),
            patch.object(type(server), "_request") as req,
        ):
            results = server.search_suggestions("ben 10", limit=10)

        shows = [r for r in results if r.kind == "show"]
        assert len(shows) == 1, f"expected exactly one show row, got {results}"
        assert shows[0].remote_paths == ("/data/TV/Ben 10",)
        assert shows[0].child_count == 52
        assert shows[0].year == 2005
        # Never expand the series into episodes for the picker.
        req.assert_not_called()

    def test_movie_query_returns_movie_file(self, server_factory):
        server = server_factory()
        movie = {
            "Id": "m1",
            "Type": "Movie",
            "Name": "Inception",
            "Path": "/data/Movies/Inception/Inception.mkv",
            "ProductionYear": 2010,
        }

        def router(params):
            if params.get("searchTerm") == "inception":
                return [movie]
            return []

        with patch.object(type(server), "query_items", side_effect=router):
            results = server.search_suggestions("inception", limit=10)

        movies = [r for r in results if r.kind == "movie"]
        assert len(movies) == 1
        assert movies[0].remote_paths == ("/data/Movies/Inception/Inception.mkv",)

    def test_episode_query_returns_only_requested_episode_as_leaf(self, server_factory):
        """``S01E02`` skips the Series-first pass and returns just that
        episode file — no show row, no other episodes.
        """
        server = server_factory()
        episodes = [
            {
                "Id": "ep1",
                "Type": "Episode",
                "Name": "Ep 1",
                "SeriesName": "Ben 10",
                "ParentIndexNumber": 1,
                "IndexNumber": 1,
                "Path": "/data/TV/Ben 10/S01/E01.mkv",
            },
            {
                "Id": "ep2",
                "Type": "Episode",
                "Name": "Ep 2",
                "SeriesName": "Ben 10",
                "ParentIndexNumber": 1,
                "IndexNumber": 2,
                "Path": "/data/TV/Ben 10/S01/E02.mkv",
            },
        ]

        calls = {"namestartswith": 0}

        def router(params):
            if "NameStartsWith" in params:
                calls["namestartswith"] += 1
                return []
            if params.get("searchTerm") == "ben 10":
                return episodes
            return []

        with patch.object(type(server), "query_items", side_effect=router):
            results = server.search_suggestions("ben 10 s01e02", limit=10)

        assert calls["namestartswith"] == 0, "S##E## query must skip the Series-first pass"
        assert len(results) == 1
        assert results[0].kind == "episode"
        assert results[0].remote_paths == ("/data/TV/Ben 10/S01/E02.mkv",)

    @pytest.mark.parametrize(
        ("failing", "expected"),
        [("NameStartsWith", "/data/Movies/Ben 10.mkv"), ("searchTerm", "/data/TV/Ben 10")],
        ids=["series-pass-fails", "term-pass-fails"],
    )
    def test_one_failed_request_keeps_what_the_other_found(self, server_factory, failing, expected):
        rows = {
            "NameStartsWith": {"Id": "s1", "Type": "Series", "Name": "Ben 10", "Path": "/data/TV/Ben 10"},
            "searchTerm": {"Id": "m1", "Type": "Movie", "Name": "Ben 10", "Path": "/data/Movies/Ben 10.mkv"},
        }

        def request(_method, _path, params, **_kwargs):
            asked = "NameStartsWith" if "NameStartsWith" in params else "searchTerm"
            if asked == failing:
                raise RuntimeError("request failed")
            response = MagicMock()
            response.json.return_value = {"Items": [rows[asked]]}
            return response

        server = server_factory()
        with patch.object(type(server), "_request", side_effect=request):
            results = server.search_suggestions("ben 10", limit=10)

        assert [r.remote_paths for r in results] == [(expected,)]

    @pytest.mark.parametrize("failing", [("NameStartsWith", "searchTerm"), ("NameStartsWith",), ("searchTerm",)])
    def test_a_failed_request_with_nothing_found_raises(self, server_factory, failing):
        """ "No matches" would be a guess: the request that failed may have held them."""

        def request(_method, _path, params, **_kwargs):
            if any(key in params for key in failing):
                raise requests.ConnectionError("refused")
            response = MagicMock()
            response.json.return_value = {"Items": []}
            return response

        server = server_factory()
        with patch.object(type(server), "_request", side_effect=request), pytest.raises(requests.ConnectionError):
            server.search_suggestions("ben 10", limit=10)

    def test_the_exact_title_comes_first_and_titles_sharing_one_word_are_dropped(self, server_factory):
        rows = [
            {"Id": "reunion", "Type": "Movie", "Name": "Wonder Boys Reunion", "Path": "/m/Wonder Boys Reunion.mkv"},
            {"Id": "wonder-boys", "Type": "Movie", "Name": "Wonder Boys", "Path": "/m/Wonder Boys.mkv"},
            {"Id": "boys-state", "Type": "Movie", "Name": "Boys State", "Path": "/m/Boys State.mkv"},
        ]
        server = server_factory()
        with patch.object(type(server), "query_items", return_value=rows):
            results = server.search_suggestions("wonder boys", limit=10)

        assert [r.title for r in results] == ["Wonder Boys", "Wonder Boys Reunion"]

    def test_an_episode_query_drops_the_same_episode_number_of_another_season(self, server_factory):
        episode = {"Type": "Episode", "Name": "Ep", "SeriesName": "Ben 10", "IndexNumber": 2}
        rows = [
            {**episode, "Id": "s1", "ParentIndexNumber": 1, "Path": "/tv/Ben 10/S01E02.mkv"},
            {**episode, "Id": "s3", "ParentIndexNumber": 3, "Path": "/tv/Ben 10/S03E02.mkv"},
        ]
        server = server_factory()
        with patch.object(type(server), "query_items", return_value=rows):
            results = server.search_suggestions("ben 10 s03e02", limit=10)

        assert [r.remote_paths for r in results] == [("/tv/Ben 10/S03E02.mkv",)]

    def test_a_show_only_the_term_search_finds_is_listed(self, server_factory):
        """Jellyfin's ``NameStartsWith`` misses titles that start with "The"."""
        show = {"Id": "s1", "Type": "Series", "Name": "The Boys", "Path": "/data/TV/The Boys"}

        def router(params):
            return [show] if params.get("searchTerm") == "the boys" else []

        server = server_factory()
        with patch.object(type(server), "query_items", side_effect=router):
            results = server.search_suggestions("the boys", limit=10)

        assert [(r.kind, r.remote_paths) for r in results] == [("show", ("/data/TV/The Boys",))]

    def test_empty_query_returns_empty(self, server_factory):
        server = server_factory()
        with patch.object(type(server), "query_items") as qi:
            results = server.search_suggestions("", limit=10)
        assert results == []
        qi.assert_not_called()


@pytest.mark.parametrize(
    ("server_factory", "auth", "expected_user_id"),
    [
        pytest.param(_jelly, {"method": "password", "access_token": "tok", "user_id": "u1"}, "u1", id="jellyfin-user"),
        pytest.param(_jelly, {"method": "api_key", "api_key": "k"}, None, id="jellyfin-api-key"),
        pytest.param(_emby, {"method": "api_key", "api_key": "k", "user_id": "u2"}, "u2", id="emby-user"),
        pytest.param(_emby, {"method": "api_key", "api_key": "k"}, None, id="emby-api-key"),
    ],
)
def test_the_search_is_scoped_to_the_signed_in_user_when_there_is_one(server_factory, auth, expected_user_id):
    """Jellyfin lists nothing outside the public catalogue without ``UserId``, and reads an empty one as present."""
    server = server_factory(auth=auth)
    with patch.object(type(server), "query_items", return_value=[]) as query_items:
        server.search_suggestions("show", limit=10)

    sent = [c.args[0] for c in query_items.call_args_list]
    assert sent
    for params in sent:
        assert params.get("UserId") == expected_user_id
        assert ("UserId" in params) is (expected_user_id is not None)
