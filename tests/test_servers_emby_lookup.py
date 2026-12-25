"""Finding an Emby or Jellyfin item from a file path, and reading ``/Items`` listings (the code both clients share)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.servers import EmbyServer, JellyfinServer, Library, ServerConfig, ServerType

_CLIENTS = {"emby": (EmbyServer, ServerType.EMBY), "jellyfin": (JellyfinServer, ServerType.JELLYFIN)}


@pytest.fixture(params=list(_CLIENTS))
def build(request):
    """Build an Emby or a Jellyfin server whose libraries sit at ``locations``; ``build.cls`` is the server class."""
    server_cls, server_type = _CLIENTS[request.param]

    def make(*locations, **config):
        libraries = [Library(id=f"lib-{n}", name=f"L{n}", remote_paths=(loc,)) for n, loc in enumerate(locations)]
        return server_cls(
            ServerConfig(
                id="s",
                type=server_type,
                name="s",
                enabled=True,
                url="http://media:8096",
                auth={"api_key": "k"},
                libraries=libraries,
                **config,
            )
        )

    make.cls = server_cls
    return make


@pytest.fixture
def warnings_logged():
    from loguru import logger

    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(message.record["message"]), level="WARNING")
    yield lines
    logger.remove(sink)


def _answer(payload, status: int = 200) -> MagicMock:
    response = MagicMock(status_code=status)
    response.json.return_value = payload
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(f"{status}", response=response)
    return response


class _Api:
    """A fake server: answers each request by the kind of query it is, and remembers what was asked."""

    def __init__(self, **items: list[dict]) -> None:
        self.items = items
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, method, path, *, params=None, **kwargs):
        params = dict(params or {})
        self.calls.append((path, params))
        if path == "/MediaPreviewBridge/ResolvePath":
            return _answer({}, 404)
        if "Path" in params:
            return _answer({"Items": []})
        if "NameStartsWith" in params:
            kind = "prefix"
        elif "searchTerm" in params:
            kind = "search"
        else:
            kind = "episodes" if params.get("IncludeItemTypes") == "Episode" else "listing"
        rows = self.items.get(kind, [])
        return _answer({"Items": rows, "TotalRecordCount": len(rows)})

    def prefixes(self) -> list[str]:
        return [params["NameStartsWith"] for _, params in self.calls if "NameStartsWith" in params]


def _lookup(server, build, api, path: str) -> str | None:
    with patch.object(build.cls, "_request", side_effect=api):
        return server.resolve_remote_path_to_item_id(path)


class TestWholePathMatch:
    """A lookup names the one file asked for, never another file whose last two path parts are the same."""

    WANTED = "/tv/Star Trek Discovery/Season 01/S01E01.mkv"
    OTHER = "/tv/Star Trek Picard/Season 01/S01E01.mkv"

    def test_another_shows_file_of_the_same_name_is_not_it(self, build):
        api = _Api(prefix=[{"Id": "series"}], episodes=[{"Id": "picard", "Path": self.OTHER}])
        assert _lookup(build("/tv"), build, api, self.WANTED) is None

    def test_the_right_show_wins_when_both_are_listed(self, build):
        rows = [{"Id": "picard", "Path": self.OTHER}, {"Id": "discovery", "Path": self.WANTED}]
        api = _Api(prefix=[{"Id": "series"}], episodes=rows)
        assert _lookup(build("/tv"), build, api, self.WANTED) == "discovery"

    @pytest.mark.parametrize(
        ("location", "stored", "asked"),
        [
            pytest.param(
                "D:\\Movies",
                "D:\\Movies\\Inception (2010)\\Inception (2010).mkv",
                "D:\\Movies\\Inception (2010)\\Inception (2010).mkv",
                id="windows-asked-with-backslashes",
            ),
            pytest.param(
                "D:\\Movies",
                "D:\\Movies\\Inception (2010)\\Inception (2010).mkv",
                "D:/Movies/Inception (2010)/Inception (2010).mkv",
                id="windows-asked-with-slashes",
            ),
            pytest.param(
                "/media/Cafe\u0301",
                "/media/Cafe\u0301/Inception (2010)/Inception (2010).mkv",
                "/media/Caf\u00e9/Inception (2010)/Inception (2010).mkv",
                id="server-stores-decomposed-accents",
            ),
        ],
    )
    @pytest.mark.parametrize("found_by", ["prefix", "search", "listing"])
    def test_a_path_spelled_another_way_is_the_same_file(self, build, location, stored, asked, found_by):
        server = build(location)
        if found_by != "prefix":
            server._extract_title_prefix = lambda remote_path: None
        api = _Api(**{found_by: [{"Id": "42", "Path": stored}]})
        assert _lookup(server, build, api, asked) == "42"


class TestUnscopedLookup:
    """With no library known to hold the path, a title prefix that matches nothing proves nothing."""

    def test_it_searches_every_library_instead_of_asking_by_prefix(self, build):
        path = "/media/Movies/Inception (2010)/Inception.mkv"
        api = _Api(listing=[{"Id": "9", "Path": path}])

        assert _lookup(build(), build, api, path) == "9"

        items = [params for url, params in api.calls if url == "/Items" and "Path" not in params]
        assert api.prefixes() == []
        assert ["searchTerm" in params for params in items] == [True, False]
        assert all("ParentId" not in params for params in items)


class TestNamePrefix:
    """The first lookup asks for titles that start with a word of the file's path, so the word must be one the
    title really starts with; otherwise "no such title" wrongly means "no such file"."""

    @pytest.mark.parametrize(
        ("path", "prefix"),
        [
            pytest.param("/media/Movies/Inception (2010).mkv", "Inception", id="file-directly-in-the-library"),
            pytest.param("/media/Movies/Inception.2010.1080p.mkv", "Inception", id="release-name"),
            pytest.param("/media/Movies/Spider-Man (2002)/Spider-Man.mkv", "Spider", id="hyphen"),
            pytest.param("/media/Movies/Ocean's Eleven (2001)/a.mkv", "Ocean", id="apostrophe"),
        ],
    )
    def test_the_prefix_is_the_titles_leading_letters(self, build, path, prefix):
        api = _Api()
        _lookup(build("/media/Movies"), build, api, path)
        assert api.prefixes() == [prefix]

    @pytest.mark.parametrize("folder", ["1917 (2019)", "9-1-1", "X-Men (2000)", "M*A*S*H"])
    def test_a_title_with_no_leading_word_is_searched_for_instead(self, build, folder):
        path = f"/media/Movies/{folder}/film.mkv"
        api = _Api(search=[{"Id": "7", "Path": path}])
        assert _lookup(build("/media/Movies"), build, api, path) == "7"
        assert api.prefixes() == []

    def test_a_show_with_more_episodes_than_were_listed_is_searched_for(self, build):
        path = "/tv/Long Show/Season 30/Long Show - S30E01.mkv"
        first = [{"Id": f"e{n}", "Path": f"/tv/Long Show/x/{n}.mkv"} for n in range(build.cls._EPISODE_LIMIT)]
        api = _Api(prefix=[{"Id": "series"}], episodes=first, search=[{"Id": "late", "Path": path}])
        assert _lookup(build("/tv"), build, api, path) == "late"


class TestServerThatDoesNotAnswer:
    """Each further request to a server that gave no answer would wait out another full timeout."""

    PATH = "/tv/Show/Season 01/Show - S01E01.mkv"

    @pytest.mark.parametrize(
        "fails_on",
        [
            pytest.param(lambda params: "NameStartsWith" in params, id="name-prefix"),
            pytest.param(lambda params: params.get("ParentId") == "a", id="one-shows-episodes"),
        ],
    )
    def test_the_lookup_ends_at_the_first_request_with_no_answer(self, build, fails_on):
        answers = _Api(prefix=[{"Id": "a"}, {"Id": "b"}])

        def respond(method, path, *, params=None, **kwargs):
            if fails_on(dict(params or {})):
                raise requests.ConnectionError("refused")
            return answers(method, path, params=params)

        server = build("/tv", path_mappings=[{"remote_prefix": "/tv", "local_prefix": "/local/tv"}])
        with patch.object(build.cls, "_request", side_effect=respond) as sent:
            assert server.resolve_remote_path_to_item_id(self.PATH) is None
        assert fails_on(sent.call_args.kwargs["params"]), "a request was sent after the one that got no answer"

    def test_a_slow_full_text_search_still_goes_on_to_the_listing(self, build):
        """The search can outlast the timeout on a large library while the server is fine."""
        answers = _Api(listing=[{"Id": "9", "Path": self.PATH}])

        def respond(method, path, *, params=None, **kwargs):
            if "searchTerm" in (params or {}):
                raise requests.ReadTimeout("slow")
            return answers(method, path, params=params)

        server = build("/tv")
        server._extract_title_prefix = lambda remote_path: None
        with patch.object(build.cls, "_request", side_effect=respond):
            assert server.resolve_remote_path_to_item_id(self.PATH) == "9"


class TestIterItems:
    """The one place ``/Items`` is paged and retried."""

    def _items(self, server, build, answers, **kwargs):
        with (
            patch.object(build.cls, "_request", side_effect=answers) as sent,
            patch("media_preview_generator.servers._embyish.time.sleep"),
        ):
            return list(server.iter_items({"ParentId": "1"}, **kwargs)), sent

    @pytest.mark.parametrize("status", [400, 401, 403, 404])
    def test_an_error_that_cannot_pass_is_not_retried(self, build, status):
        with (
            patch.object(build.cls, "_request", side_effect=[_answer({}, status)]) as sent,
            pytest.raises(requests.HTTPError),
        ):
            list(build().iter_items({"ParentId": "1"}))
        assert sent.call_count == 1

    @pytest.mark.parametrize("status", [408, 429, 500, 503])
    def test_a_passing_error_is_retried(self, build, status):
        rows, sent = self._items(build(), build, [_answer({}, status), _answer({"Items": [{"Id": "1"}]})])
        assert rows == [{"Id": "1"}]
        assert sent.call_count == 2

    def test_a_cancel_during_the_wait_stops_without_another_request(self, build):
        answered = iter([False])
        rows, sent = self._items(
            build(), build, [requests.ConnectionError("down")], cancel_check=lambda: next(answered, True)
        )
        assert rows == []
        assert sent.call_count == 1


class TestVersions:
    """Emby names a version ``mediasource_<n>`` and gives the item it belongs to as ``ItemId``; Jellyfin's ``Id`` is
    the item itself."""

    @pytest.mark.parametrize(
        ("source", "item_id"),
        [
            pytest.param({"Id": "mediasource_53", "ItemId": "53"}, "53", id="emby"),
            pytest.param({"Id": "f3a9"}, "f3a9", id="jellyfin"),
        ],
    )
    def test_a_version_is_known_by_its_item_id(self, build, source, item_id):
        item = {"MediaSources": [{**source, "Path": "/m/a.mkv"}]}
        with patch.object(build.cls, "_request", return_value=_answer({"Items": [item]})):
            assert build().resolve_item_to_remote_paths("1") == [(item_id, "/m/a.mkv")]

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(_answer({"Items": []}, 500), id="http-error"),
            pytest.param(_answer(["not", "an", "object"]), id="not-an-object"),
        ],
    )
    def test_an_unreadable_version_list_keeps_the_main_version_and_warns(self, build, answer, warnings_logged):
        row = {"Id": "1", "Path": "/m/a.mkv", "MediaSourceCount": 2}
        with patch.object(build.cls, "_request", return_value=answer):
            assert build().media_item_versions(row) == [("1", "/m/a.mkv")]
        assert any("versions" in line for line in warnings_logged)
