"""Search behaviour on all three server types.

Each vendor parses the query with :class:`SearchQuery` and filters rows with :func:`rank_score`, because the servers'
own search matches substrings without ranking: "the boys s01e01" also brings back "Wonder Boys" and "Bad Boys".

Matrix (.claude/rules/testing.md): vendor (Plex, Emby, Jellyfin) by query shape (S##E##, movie only, no match).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.servers.base import ServerConfig, ServerType
from media_preview_generator.servers.emby import EmbyServer
from media_preview_generator.servers.jellyfin import JellyfinServer


def _emby() -> EmbyServer:
    return EmbyServer(
        ServerConfig(
            id="emby-1",
            type=ServerType.EMBY,
            name="EmbyTest",
            enabled=True,
            url="http://emby:8096",
            auth={"method": "api_key", "api_key": "k", "user_id": "u"},
        )
    )


def _jelly() -> JellyfinServer:
    return JellyfinServer(
        ServerConfig(
            id="jelly-1",
            type=ServerType.JELLYFIN,
            name="JellyTest",
            enabled=True,
            url="http://jelly:8096",
            auth={"method": "api_key", "api_key": "k"},
        )
    )


# ---------------------------------------------------------------------------
# Emby / Jellyfin shared search behaviour (both go through _embyish.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("server_factory", [_emby, _jelly])
class TestEmbyishSearchBoyRegressionMatrix:
    """A search for one episode returns that episode, not every title sharing a word, on both vendors."""

    def test_the_boys_s01e01_returns_only_the_boys_episode(self, server_factory):
        server = server_factory()
        # Pass 1 (Series-first NameStartsWith=The Boys) returns the
        # series; the episode lookup returns S01E01.
        # Pass 2 (searchTerm fallback) returns the noise — but ranking
        # drops everything below the 0.3 floor.
        series_response = [
            {"Id": "series-the-boys", "Type": "Series", "Name": "The Boys"},
        ]
        episodes_response = {
            "Items": [
                {
                    "Id": "ep-s01e01",
                    "Type": "Episode",
                    "Name": "The Name of the Game",
                    "SeriesName": "The Boys",
                    "ParentIndexNumber": 1,
                    "IndexNumber": 1,
                    "Path": "/data/TV/The Boys/Season 01/The Boys S01E01.mkv",
                },
                {
                    "Id": "ep-s01e02",
                    "Type": "Episode",
                    "IndexNumber": 2,
                    "ParentIndexNumber": 1,
                    "Name": "Cherry",
                    "SeriesName": "The Boys",
                    "Path": "/data/TV/The Boys/Season 01/The Boys S01E02.mkv",
                },
            ]
        }
        # The noise the bare searchTerm fallback returns: every "Boys" movie. The ranker drops them all below
        # its 0.3 floor.
        noise_response = [
            {
                "Id": "wonder-boys",
                "Type": "Movie",
                "Name": "Wonder Boys",
                "Path": "/data/Movies/Wonder Boys/Wonder Boys.mkv",
            },
            {
                "Id": "nickel-boys",
                "Type": "Movie",
                "Name": "Nickel Boys",
                "Path": "/data/Movies/Nickel Boys/Nickel Boys.mkv",
            },
            {
                "Id": "jersey-boys",
                "Type": "Movie",
                "Name": "Jersey Boys",
                "Path": "/data/Movies/Jersey Boys/Jersey Boys.mkv",
            },
            {"Id": "bad-boys", "Type": "Movie", "Name": "Bad Boys", "Path": "/data/Movies/Bad Boys/Bad Boys.mkv"},
            {
                "Id": "boys-state",
                "Type": "Movie",
                "Name": "Boys State",
                "Path": "/data/Movies/Boys State/Boys State.mkv",
            },
            {"Id": "good-boys", "Type": "Movie", "Name": "Good Boys", "Path": "/data/Movies/Good Boys/Good Boys.mkv"},
        ]

        with patch.object(type(server), "query_items") as qi, patch.object(type(server), "_request") as req:
            # qi handles both the Series-first NameStartsWith pass and
            # the searchTerm fallback. _request handles the per-series
            # /Shows/<id>/Episodes follow-up.
            def query_items_router(params):
                if params.get("NameStartsWith") == "the boys":
                    return series_response
                if params.get("searchTerm") == "the boys":
                    return noise_response
                return []

            qi.side_effect = query_items_router

            ep_resp_obj = MagicMock()
            ep_resp_obj.json.return_value = episodes_response
            req.return_value = ep_resp_obj

            results = server.search_items("the boys s01e01", limit=20)

        req.assert_called_once()
        assert req.call_args.args == ("GET", "/Shows/series-the-boys/Episodes")
        assert req.call_args.kwargs["params"]["Season"] == "1"

        ids = [r.id for r in results]
        # The ONLY result must be S01E01 — the noise is filtered out and
        # S01E02 didn't match the episode index.
        assert "ep-s01e01" in ids, f"Expected the S01E01 episode to be returned, got ids={ids}"
        assert "ep-s01e02" not in ids, "S01E02 must not appear when S01E01 was requested"
        for noise_id in (
            "wonder-boys",
            "nickel-boys",
            "jersey-boys",
            "bad-boys",
            "boys-state",
            "good-boys",
        ):
            assert noise_id not in ids, (
                f"Movie '{noise_id}' should be ranked below the 0.3 floor for query 'the boys s01e01'"
            )

    def test_movie_query_returns_movies_through_fallback(self, server_factory):
        """No S##E## hint → skip Series-first; fallback ranks Movies
        and the exact-title-match floats to the top.
        """
        server = server_factory()
        candidates = [
            {"Id": "reunion", "Type": "Movie", "Name": "Wonder Boys Reunion", "Path": "/m/Wonder Boys Reunion.mkv"},
            {"Id": "wonder-boys", "Type": "Movie", "Name": "Wonder Boys", "Path": "/m/Wonder Boys.mkv"},
            {"Id": "boys-state", "Type": "Movie", "Name": "Boys State", "Path": "/m/Boys State.mkv"},
        ]
        with patch.object(type(server), "query_items", return_value=candidates):
            results = server.search_items("wonder boys", limit=10)
        # The exact title comes first although the server listed it second, the longer one still passes, and
        # Boys State only shares the "boys" token, below the 0.3 floor.
        assert [r.id for r in results] == ["wonder-boys", "reunion"]

    def test_empty_query_returns_empty_without_calling_server(self, server_factory):
        server = server_factory()
        with patch.object(type(server), "query_items") as qi, patch.object(type(server), "_request") as req:
            results = server.search_items("", limit=20)
        assert results == []
        qi.assert_not_called()
        req.assert_not_called()

    def test_no_results_logs_at_info(self, server_factory, loguru_caplog):
        """A search with no results logs at INFO, so an empty list can be found in the log without debug."""
        server = server_factory()
        with patch.object(type(server), "query_items", return_value=[]):
            results = server.search_items("totally unknown title", limit=10)
        assert results == []
        messages = [r.getMessage() for r in loguru_caplog.records if r.levelname == "INFO"]
        assert any("no results" in m.lower() for m in messages), (
            f"Zero-result searches MUST log INFO so users can grep for them. Got records: {messages}"
        )


@pytest.mark.parametrize("server_factory", [_emby, _jelly])
class TestEmbyishSearchPreviewInspectorBugFix:
    """The Preview Inspector's search returns episodes it can load: never show folders, never unrequested episodes.

    The title and episode filter is shared, so it must hold for both clients.
    """

    def _series_response(self):
        return [{"Id": "series-neighbourhood", "Type": "Series", "Name": "The Neighbourhood"}]

    def _episodes_response_s01e01_to_e08(self):
        return {
            "Items": [
                {
                    "Id": f"ep-s01e{ep:02d}",
                    "Type": "Episode",
                    "Name": f"Episode {ep}",
                    "SeriesName": "The Neighbourhood",
                    "ParentIndexNumber": 1,
                    "IndexNumber": ep,
                    "Path": f"/data/TV/Neighbourhood/S01/E{ep:02d}.mkv",
                }
                for ep in range(1, 9)
            ]
        }

    def test_episode_query_returns_only_the_requested_episode(self, server_factory):
        """An S01E08 query lists only S01E08, though the searchTerm pass also returns the other episodes and the show."""
        server = server_factory()

        # Pass 2's noise — a Series row WITH a Path (the show folder)
        # plus every episode (mimics what searchTerm returns when
        # IncludeItemTypes=Series,Movie,Episode).
        pass2_payload = [
            {
                "Id": "series-neighbourhood",
                "Type": "Series",
                "Name": "The Neighbourhood",
                "Path": "/data/TV/Neighbourhood",
            }
        ] + self._episodes_response_s01e01_to_e08()["Items"]

        with (
            patch.object(type(server), "query_items") as qi,
            patch.object(type(server), "_request") as req,
        ):

            def router(params):
                if params.get("NameStartsWith") == "the neighbourhood":
                    return self._series_response()
                if params.get("searchTerm") == "the neighbourhood":
                    return pass2_payload
                return []

            qi.side_effect = router

            ep_resp = MagicMock()
            ep_resp.json.return_value = self._episodes_response_s01e01_to_e08()
            req.return_value = ep_resp

            results = server.search_items("The Neighbourhood S01E08", limit=20)

        # The app filters rows by episode only, so the season has to be asked for.
        assert req.call_args.kwargs["params"]["Season"] == "1"

        ids = [r.id for r in results]
        assert "ep-s01e08" in ids, f"S01E08 must be returned, got {ids}"
        for unwanted in [f"ep-s01e{n:02d}" for n in range(1, 8)]:
            assert unwanted not in ids, f"Unwanted episode {unwanted} leaked through Pass 2 (got {ids})"
        assert "series-neighbourhood" not in ids, (
            f"Series row must be dropped — show folders aren't loadable as previews (got {ids})"
        )

    def test_show_name_query_expands_into_all_episodes(self, server_factory):
        """Plain 'The Neighbourhood' (no S##E##) returns every episode.

        User explicitly chose this behaviour over 'show row + hint'
        when shaping the plan: 'when I search for a movie or show it
        will search the server, return all entries, check if each entry
        has a bif'.
        """
        server = server_factory()

        with (
            patch.object(type(server), "query_items") as qi,
            patch.object(type(server), "_request") as req,
        ):

            def router(params):
                if params.get("NameStartsWith") == "the neighbourhood":
                    return self._series_response()
                # Pass 2 isn't strictly needed when Pass 1 already
                # returned episodes, but the mock has to handle it.
                return []

            qi.side_effect = router

            ep_resp = MagicMock()
            ep_resp.json.return_value = self._episodes_response_s01e01_to_e08()
            req.return_value = ep_resp

            results = server.search_items("The Neighbourhood", limit=20)

        ids = [r.id for r in results]
        assert ids == [f"ep-s01e{n:02d}" for n in range(1, 9)], (
            f"Show-name expansion must return every episode, got {ids}"
        )
        # The /Shows/{id}/Episodes call must NOT have included Season —
        # Pass 1 only adds the Season filter when has_episode is True.
        call = req.call_args
        params = call.kwargs.get("params") or (call.args[2] if len(call.args) > 2 else {})
        assert "Season" not in params, f"Show-name query must not filter by Season, got params={params}"

    def test_pass2_series_row_expands_into_episodes(self, server_factory):
        """When Pass 1's NameStartsWith misses (e.g. Jellyfin's quirk on
        'The'-prefixed titles) but Pass 2's searchTerm finds the Series,
        Pass 2 must EXPAND the Series row into its episodes via
        /Shows/{id}/Episodes — not drop it as a non-loadable folder.

        Dropping it would leave Jellyfin with no results for titles that start with a stop word, which its
        NameStartsWith doesn't match.
        """
        server = server_factory()
        # Pass 1 misses (Jellyfin NameStartsWith quirk).
        # Pass 2's searchTerm returns the Series.
        # /Shows/{id}/Episodes returns the actual episodes.
        pass2_payload = [
            {
                "Id": "series-the-boys",
                "Type": "Series",
                "Name": "The Boys",
                "Path": "/data/TV/The Boys",
            },
        ]
        episodes_response = {
            "Items": [
                {
                    "Id": f"ep-s01e{n:02d}",
                    "Type": "Episode",
                    "Name": f"Episode {n}",
                    "SeriesName": "The Boys",
                    "ParentIndexNumber": 1,
                    "IndexNumber": n,
                    "Path": f"/data/TV/The Boys/S01/E{n:02d}.mkv",
                }
                for n in range(1, 4)
            ]
        }
        with (
            patch.object(type(server), "query_items") as qi,
            patch.object(type(server), "_request") as req,
        ):

            def router(params):
                if params.get("NameStartsWith") == "the boys":
                    return []
                if params.get("searchTerm") == "the boys":
                    return pass2_payload
                return []

            qi.side_effect = router
            ep_resp = MagicMock()
            ep_resp.json.return_value = episodes_response
            req.return_value = ep_resp

            results = server.search_items("the boys", limit=10)

        ids = [r.id for r in results]
        assert "series-the-boys" not in ids, (
            f"Series row must NOT appear directly — only its expanded episodes (got {ids})"
        )
        assert ids == ["ep-s01e01", "ep-s01e02", "ep-s01e03"], (
            f"Pass 2 must expand the Series via /Shows/{{id}}/Episodes when Pass 1 missed (got {ids})"
        )


class TestEmbyishShowsEpisodesUserIdMatrix:
    """``/Shows/{id}/Episodes`` carries ``UserId`` when the auth holds one and omits it otherwise.

    Jellyfin answers 400 (or an empty list) without it on a non-public catalogue, and treats an empty string as
    a present but unusable value. Emby accepts either, but shares the code, so both vendors are covered.
    """

    @pytest.mark.parametrize(
        ("server_class", "server_type", "auth", "expected_user_id"),
        [
            pytest.param(
                JellyfinServer,
                ServerType.JELLYFIN,
                {"method": "password", "access_token": "tok", "user_id": "user-abc"},
                "user-abc",
                id="jellyfin-with-user",
            ),
            pytest.param(
                JellyfinServer,
                ServerType.JELLYFIN,
                {"method": "api_key", "api_key": "k"},
                None,
                id="jellyfin-api-key-only",
            ),
            pytest.param(
                EmbyServer,
                ServerType.EMBY,
                {"method": "api_key", "api_key": "k", "user_id": "emby-user"},
                "emby-user",
                id="emby-with-user",
            ),
            pytest.param(
                EmbyServer, ServerType.EMBY, {"method": "api_key", "api_key": "k"}, None, id="emby-api-key-only"
            ),
        ],
    )
    def test_user_id_follows_the_auth(self, server_class, server_type, auth, expected_user_id):
        server = server_class(
            ServerConfig(id="s", type=server_type, name="Test", enabled=True, url="http://server:8096", auth=auth)
        )
        with patch.object(server_class, "query_items") as qi, patch.object(server_class, "_request") as req:
            qi.return_value = [{"Id": "series-x", "Type": "Series", "Name": "Show"}]
            req.return_value.json.return_value = {"Items": []}

            server.search_items("Show S01E01", limit=10)

        episode_params = [c.kwargs["params"] for c in req.call_args_list if c.args[1] == "/Shows/series-x/Episodes"]
        assert episode_params, "the series' episodes must be listed"
        for params in episode_params:
            assert params.get("UserId") == expected_user_id
            assert ("UserId" in params) is (expected_user_id is not None)


class TestEmbyishSearchSeriesPassMissesGracefully:
    def test_series_first_miss_falls_through_to_searchterm(self):
        """Series-first NameStartsWith might miss (the user typed a
        partial title) — fallback searchTerm pass picks it up.

        For an S##E## query, Pass 2 still matches the requested season and episode.
        """
        server = _emby()
        # Pass 1 finds nothing (NameStartsWith is strict).
        # Pass 2 finds the series via fuzzy searchTerm.
        with patch.object(EmbyServer, "query_items") as qi:

            def router(params):
                if params.get("NameStartsWith") == "boys":
                    return []
                if params.get("searchTerm") == "boys":
                    return [
                        {
                            "Id": "ep-1",
                            "Type": "Episode",
                            "Name": "The Boys",
                            "ParentIndexNumber": 1,
                            "IndexNumber": 1,
                            "Path": "/m/The Boys/The Boys.mkv",
                        }
                    ]
                return []

            qi.side_effect = router
            results = server.search_items("boys s01e01", limit=10)
        # The ranker handles the result — exact-name "The Boys" beats
        # the partial query token "boys".
        assert any(r.id == "ep-1" for r in results)


# ---------------------------------------------------------------------------
# Plex search behaviour
# ---------------------------------------------------------------------------


class TestPlexSearchBoyRegression:
    """Plex searches every library through ``plex.search`` (the hub search) and runs the same shared ranker.

    ``library.search`` would be limited to the enabled libraries and miss files the Inspector must still find.
    """

    def _plex_server(self):
        from media_preview_generator.servers.plex import PlexServer

        srv = PlexServer(
            ServerConfig(
                id="plex-1",
                type=ServerType.PLEX,
                name="PlexTest",
                enabled=True,
                url="http://plex:32400",
                auth={"token": "t"},
                libraries=[],
            )
        )
        return srv

    def test_episode_query_on_a_show_hit_asks_that_show_for_the_episode(self):
        server = self._plex_server()

        # plexapi stubs: plex.search returns mixed Show/Movie items.
        the_boys_show = MagicMock()
        the_boys_show.title = "The Boys"
        the_boys_show.METADATA_TYPE = "show"
        the_boys_show.type = "show"
        # The episode the show.episode() lookup returns.
        s02e03 = MagicMock()
        s02e03.METADATA_TYPE = "episode"
        s02e03.type = "episode"
        s02e03.title = "The Name of the Game"
        s02e03.parentIndex = 2
        s02e03.index = 3
        s02e03.seasonEpisode = "s02e03"
        s02e03.grandparentTitle = "The Boys"
        s02e03.ratingKey = 999
        the_boys_show.episode = MagicMock(return_value=s02e03)

        wonder_boys = MagicMock()
        wonder_boys.title = "Wonder Boys"
        wonder_boys.METADATA_TYPE = "movie"
        wonder_boys.type = "movie"
        wonder_boys.ratingKey = 100

        plex_mock = MagicMock()
        plex_mock.search.return_value = [the_boys_show, wonder_boys]

        with (
            patch.object(type(server), "_connect", return_value=plex_mock),
            patch(
                "media_preview_generator.plex_client._extract_item_locations",
                return_value=["/data/TV/The Boys/Season 02/The Boys S02E03.mkv"],
            ),
        ):
            results = server.search_items("the boys s02e03", limit=20)

        # Two different numbers, so swapping season and episode shows.
        the_boys_show.episode.assert_called_once_with(season=2, episode=3)
        # Wonder Boys is a movie, so the ranker drops it for an S##E## query.
        assert [(r.id, r.title) for r in results] == [("999", "The Boys S02E03")]
        assert results[0].remote_path == "/data/TV/The Boys/Season 02/The Boys S02E03.mkv"

    def test_empty_query_returns_empty_without_connecting(self):
        server = self._plex_server()
        with patch.object(type(server), "_connect") as conn:
            results = server.search_items("", limit=10)
        assert results == []
        conn.assert_not_called()

    def test_show_name_query_expands_into_all_episodes(self):
        """Plain show-name search (no S##E##) drills into every episode.

        A show row has no MediaPart, so it has no location of its own: dropping it would return nothing for
        ``"the boys"``.
        """
        server = self._plex_server()

        the_boys_show = MagicMock()
        the_boys_show.title = "The Boys"
        the_boys_show.METADATA_TYPE = "show"
        the_boys_show.type = "show"

        episodes_stub: list[MagicMock] = []
        for season, ep in [(1, 1), (1, 2), (2, 1)]:
            ep_mock = MagicMock()
            ep_mock.METADATA_TYPE = "episode"
            ep_mock.type = "episode"
            ep_mock.title = f"Episode S{season:02d}E{ep:02d}"
            ep_mock.parentIndex = season
            ep_mock.index = ep
            ep_mock.grandparentTitle = "The Boys"
            ep_mock.ratingKey = season * 100 + ep
            episodes_stub.append(ep_mock)
        the_boys_show.episodes = MagicMock(return_value=episodes_stub)

        plex_mock = MagicMock()
        plex_mock.search.return_value = [the_boys_show]

        with (
            patch.object(type(server), "_connect", return_value=plex_mock),
            patch(
                "media_preview_generator.plex_client._extract_item_locations",
                side_effect=lambda obj: (
                    [f"/data/TV/The Boys/S{obj.parentIndex:02d}/ep{obj.index}.mkv"]
                    if getattr(obj, "METADATA_TYPE", "") == "episode"
                    else []
                ),
            ),
        ):
            results = server.search_items("the boys", limit=20)

        assert len(results) == 3, f"Expected 3 episodes from show expansion, got {len(results)}"
        # m.episode (the single-episode drill) MUST NOT have been called
        # — show-name queries use m.episodes (plural).
        the_boys_show.episode.assert_not_called()
        the_boys_show.episodes.assert_called_once()
        ratingkeys = {r.id for r in results}
        assert ratingkeys == {"101", "102", "201"}

    def test_show_expansion_respects_limit(self):
        """Show with 50 episodes capped at limit=10."""
        server = self._plex_server()

        show = MagicMock()
        show.title = "Long Running Show"
        show.METADATA_TYPE = "show"
        show.type = "show"

        episodes_stub = []
        for ep in range(50):
            ep_mock = MagicMock()
            ep_mock.METADATA_TYPE = "episode"
            ep_mock.type = "episode"
            ep_mock.title = f"Episode {ep}"
            ep_mock.parentIndex = 1
            ep_mock.index = ep + 1
            ep_mock.grandparentTitle = "Long Running Show"
            ep_mock.ratingKey = ep + 1
            episodes_stub.append(ep_mock)
        show.episodes = MagicMock(return_value=episodes_stub)

        plex_mock = MagicMock()
        plex_mock.search.return_value = [show]

        with (
            patch.object(type(server), "_connect", return_value=plex_mock),
            patch(
                "media_preview_generator.plex_client._extract_item_locations",
                return_value=["/data/TV/x.mkv"],
            ),
        ):
            results = server.search_items("long running show", limit=10)

        assert len(results) == 10, f"Show expansion must respect limit=10, got {len(results)}"
