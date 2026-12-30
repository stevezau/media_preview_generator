"""A server or a library that can't be listed must reach the job, and must not cost the libraries that can."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime
from unittest.mock import MagicMock
from xml.etree import ElementTree

import pytest
import requests

from media_preview_generator.jobs import orchestrator
from media_preview_generator.processing import get_processor_for
from media_preview_generator.processing._shared import LibrariesNotListedError
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers import EmbyServer, JellyfinServer, PlexServer
from media_preview_generator.servers.base import Library, MediaItem, ServerConfig, ServerType

_VENDORS = [ServerType.PLEX, ServerType.EMBY, ServerType.JELLYFIN]
_CLIENTS = {ServerType.PLEX: PlexServer, ServerType.EMBY: EmbyServer, ServerType.JELLYFIN: JellyfinServer}
_JUST_ADDED = "2999-01-01T00:00:00Z"


def _library(name: str, *, enabled: bool = True) -> Library:
    return Library(id=name.lower(), name=name, remote_paths=(f"/m/{name}",), enabled=enabled)


def _config(server_type: ServerType, *libraries: Library) -> ServerConfig:
    return ServerConfig(
        id="srv", type=server_type, name="Home", enabled=True, url="http://test", auth={}, libraries=list(libraries)
    )


def _item(library_id: str, name: str) -> MediaItem:
    return MediaItem(id=name, library_id=library_id, title=name, remote_path=f"/m/{name}.mkv")


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Callable[[ServerType, dict[str, list]], MagicMock]:
    """Give a vendor's processor a client whose libraries list these items; an exception in a list is raised there."""

    def install(server_type: ServerType, listings: dict[str, list]) -> MagicMock:
        def list_items(library_id: str, **_options: object) -> Iterator[MediaItem]:
            for entry in listings[library_id]:
                if isinstance(entry, Exception):
                    raise entry
                yield _item(library_id, entry)

        fake = MagicMock()
        fake.list_libraries.return_value = [_library(library_id.title()) for library_id in listings]
        fake.list_items.side_effect = list_items
        monkeypatch.setattr(get_processor_for(server_type), "_make_client", lambda _config: fake)
        return fake

    return install


def _drain(items: Iterator[ProcessableItem]) -> tuple[list[str], LibrariesNotListedError | None]:
    """The titles a listing yields, and the error it ends with."""
    titles = []
    try:
        for item in items:
            titles.append(item.title)
    except LibrariesNotListedError as exc:
        return titles, exc
    return titles, None


@pytest.mark.parametrize("server_type", _VENDORS)
class TestFullScan:
    def test_the_other_libraries_are_listed_and_the_failed_ones_are_named_at_the_end(self, server_type, client):
        client(
            server_type,
            {
                "films": ["film-1", requests.ReadTimeout("page 2 timed out")],
                "shows": ["episode-1", "episode-2"],
                "kids": [ValueError("bad answer")],
            },
        )

        titles, error = _drain(get_processor_for(server_type).list_canonical_paths(_config(server_type)))

        assert titles == ["film-1", "episode-1", "episode-2"]
        assert str(error) == "Films (ReadTimeout: page 2 timed out); Kids (ValueError: bad answer)"

    def test_an_empty_library_and_one_switched_off_are_not_failures(self, server_type, client):
        fake = client(server_type, {"films": []})
        fake.list_libraries.return_value.append(_library("Off", enabled=False))

        assert _drain(get_processor_for(server_type).list_canonical_paths(_config(server_type))) == ([], None)

    def test_listing_a_library_names_it_without_counting_libraries_as_the_jobs_files(self, server_type, client):
        """A count of 1 of 1 libraries would show a job that hasn't started a file at 100%."""
        client(server_type, {"films": ["film-1"], "shows": ["show-1"]})
        progress = MagicMock()

        _drain(get_processor_for(server_type).list_canonical_paths(_config(server_type), progress_callback=progress))

        assert [call.args for call in progress.call_args_list] == [
            (0, 0, "Querying Films (1/2)…"),
            (0, 0, "Querying Shows (2/2)…"),
        ]

    def test_a_failure_never_shows_the_servers_token(self, server_type, client):
        client(server_type, {"films": [RuntimeError("no route to http://plex/x?X-Plex-Token=s3cret")]})

        _titles, error = _drain(get_processor_for(server_type).list_canonical_paths(_config(server_type)))

        assert "no route to" in str(error)
        assert "s3cret" not in str(error)

    def test_cancelling_stops_before_the_next_library(self, server_type, client):
        fake = client(server_type, {"films": [RuntimeError("down")], "shows": ["episode-1"]})
        answers = iter([False, True])

        result = _drain(
            get_processor_for(server_type).list_canonical_paths(
                _config(server_type), cancel_check=lambda: next(answers)
            )
        )

        assert result == ([], None)
        assert [call.args[0] for call in fake.list_items.call_args_list] == ["films"]

    def test_a_cancel_that_cuts_a_retry_short_is_not_a_failed_library(self, server_type, client):
        """The client raises its last error when a cancel ends the wait for the next try."""
        fake = client(server_type, {"films": [requests.ReadTimeout("too slow")]})
        answers = iter([False, True])

        def cancelled() -> bool:
            return next(answers)

        assert _drain(
            get_processor_for(server_type).list_canonical_paths(_config(server_type), cancel_check=cancelled)
        ) == ([], None)
        assert fake.list_items.call_args.kwargs["cancel_check"] is cancelled

    @pytest.mark.parametrize(
        ("saved", "asked_for", "walked"),
        [
            (["Films"], None, ["films"]),
            (["Films"], ["films", "shows"], ["films"]),
            ([], None, ["films", "shows"]),
            ([], [], ["films", "shows"]),
            ([], ["shows"], ["shows"]),
        ],
        ids=["every", "asked-for-both", "no-saved-list", "no-saved-list-empty-ids", "no-saved-list-asked-for-one"],
    )
    def test_a_library_missing_from_the_saved_list_is_not_walked(self, server_type, client, saved, asked_for, walked):
        """No server owns its files, so each would end as a skip. With no saved list every library is walked."""
        fake = client(server_type, {"films": ["film-1"], "shows": ["episode-1"]})
        config = _config(server_type, *(_library(name) for name in saved))

        list(get_processor_for(server_type).list_canonical_paths(config, library_ids=asked_for))

        assert [call.args[0] for call in fake.list_items.call_args_list] == walked


@pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
def test_a_recently_added_scan_goes_on_after_a_library_that_cant_be_listed(server_type, monkeypatch):
    rows = {"shows": [{"Id": "e", "Name": "episode-1", "Path": "/m/e.mkv", "DateCreated": "2999-01-01T00:00:00Z"}]}

    def iter_items(params: dict) -> list[dict]:
        if params["ParentId"] == "films":
            raise requests.ReadTimeout("too slow")
        return rows[params["ParentId"]]

    fake = MagicMock()
    fake.iter_items.side_effect = iter_items
    fake.media_item_versions.side_effect = lambda raw: [(raw["Id"], raw["Path"])]
    processor = get_processor_for(server_type)
    monkeypatch.setattr(processor, "_make_client", lambda _config: fake)

    titles, error = _drain(
        processor.scan_recently_added(_config(server_type, _library("Films"), _library("Shows")), lookback_hours=24)
    )

    assert titles == ["episode-1"]
    assert str(error) == "Films (ReadTimeout: too slow)"


def _plex_section(key: str, title: str, *items: MagicMock, error: Exception | None = None) -> MagicMock:
    section = MagicMock()
    section.key = key
    section.title = title
    section.METADATA_TYPE = "movie"
    section.search.return_value = list(items)
    section.search.side_effect = error
    return section


class TestPlexRecentlyAdded:
    @staticmethod
    def _client(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
        client = MagicMock()
        monkeypatch.setattr("media_preview_generator.servers.plex.PlexServer", lambda _config: client)
        return client

    def test_goes_on_after_a_library_that_cant_be_searched(self, monkeypatch):
        clip = MagicMock(ratingKey=1, title="film-1", addedAt=None, locations=["/m/film.mkv"])
        clip.originalTitle = None
        self._client(monkeypatch).connect.return_value.library.sections.return_value = [
            _plex_section("1", "Broken", error=ValueError("bad answer")),
            _plex_section("2", "Films", clip),
        ]

        titles, error = _drain(
            get_processor_for(ServerType.PLEX).scan_recently_added(_config(ServerType.PLEX), lookback_hours=24)
        )

        assert titles == ["film-1"]
        assert str(error) == "Broken (ValueError: bad answer)"

    @pytest.mark.parametrize("failing", ["connect", "sections"])
    def test_a_plex_that_cant_be_read_is_not_an_empty_result(self, failing, monkeypatch):
        client = self._client(monkeypatch)
        if failing == "connect":
            client.connect.side_effect = ValueError("refused")
        else:
            client.connect.return_value.library.sections.side_effect = ValueError("refused")

        with pytest.raises(ValueError, match="refused"):
            list(get_processor_for(ServerType.PLEX).scan_recently_added(_config(ServerType.PLEX), lookback_hours=24))


class TestWhatTheJobHears:
    """Real processors and clients behind the job's own collector, failing at the network call."""

    @staticmethod
    def _collect(
        monkeypatch: pytest.MonkeyPatch, config: ServerConfig, client: object, scan: str = "full"
    ) -> tuple[list[str], list]:
        monkeypatch.setattr(get_processor_for(config.type), "_make_client", lambda _config: client)
        entries, errors = orchestrator.enumerate_items_for_servers(
            [config],
            enumerate_one=lambda processor, server: (
                processor.list_canonical_paths(server)
                if scan == "full"
                else processor.scan_recently_added(server, lookback_hours=24)
            ),
            label=scan,
        )
        return [item.title for _server, item in entries], errors

    @pytest.mark.parametrize("server_type", _VENDORS)
    def test_a_server_that_doesnt_answer_is_reported(self, server_type, monkeypatch):
        config = _config(server_type, _library("Films"))
        client = _CLIENTS[server_type](config)
        call = "connect" if server_type is ServerType.PLEX else "_request"
        monkeypatch.setattr(client, call, MagicMock(side_effect=requests.ConnectionError("connection refused")))

        items, errors = self._collect(monkeypatch, config, client)

        assert items == []
        assert len(errors) == 1
        assert errors[0][0] == "Home"
        assert "connection refused" in errors[0][1]

    @pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
    def test_a_first_page_that_fails_is_reported(self, server_type, monkeypatch):
        config = _config(server_type, _library("Films"))
        client = _CLIENTS[server_type](config)
        monkeypatch.setattr("media_preview_generator.servers._embyish.time.sleep", lambda _seconds: None)
        monkeypatch.setattr(client, "list_libraries", lambda: config.libraries)
        monkeypatch.setattr(client, "_request", MagicMock(side_effect=requests.ReadTimeout("too slow")))

        items, errors = self._collect(monkeypatch, config, client)

        assert items == []
        assert "Films (ReadTimeout: too slow)" in errors[0][1]

    @pytest.mark.parametrize("failing", ["sections", "page"])
    def test_a_plex_listing_that_fails_is_reported(self, failing, monkeypatch):
        config = _config(ServerType.PLEX, _library("Films"))
        client = PlexServer(config)
        plex = MagicMock()
        plex.library.sections.return_value = [_plex_section("films", "Films")]
        plex.query.side_effect = requests.ConnectionError("Plex went away")
        if failing == "sections":
            plex.library.sections.side_effect = requests.ConnectionError("Plex went away")
        monkeypatch.setattr(client, "connect", lambda: plex)
        monkeypatch.setattr(client, "list_libraries", lambda: config.libraries)
        monkeypatch.setattr("media_preview_generator.servers.plex_client.time.sleep", lambda _seconds: None)

        items, errors = self._collect(monkeypatch, config, client)

        assert items == []
        assert "Films (ConnectionError: Plex went away)" in errors[0][1]

    @pytest.mark.parametrize("server_type", [ServerType.EMBY, ServerType.JELLYFIN])
    @pytest.mark.parametrize(
        ("failing_start", "listed"),
        [(0, ["shows-1"]), (1, ["films-1", "shows-1"])],
        ids=["first-page", "later-page"],
    )
    @pytest.mark.parametrize("scan", ["full", "recently-added"])
    def test_a_page_that_fails_is_reported_and_the_next_library_is_listed(
        self, server_type, failing_start, listed, scan, monkeypatch
    ):
        config = _config(server_type, _library("Films"), _library("Shows"))
        client = _CLIENTS[server_type](config)
        monkeypatch.setattr("media_preview_generator.servers._embyish._LIST_ITEMS_PAGE_SIZE", 1)
        monkeypatch.setattr("media_preview_generator.servers._embyish.time.sleep", lambda _seconds: None)
        monkeypatch.setattr(client, "list_libraries", lambda: config.libraries)

        def request(_method: str, _path: str, *, params: dict, **_kwargs: object) -> MagicMock:
            library, start = params["ParentId"], params["StartIndex"]
            if library == "films" and start == failing_start:
                raise requests.ReadTimeout("too slow")
            row = {"Id": library, "Name": f"{library}-1", "Path": f"/m/{library}.mkv", "DateCreated": _JUST_ADDED}
            return MagicMock(json=MagicMock(return_value={"Items": [] if start else [row]}))

        monkeypatch.setattr(client, "_request", request)

        items, errors = self._collect(monkeypatch, config, client, scan)

        assert items == listed
        assert len(errors) == 1
        assert "Films (ReadTimeout: too slow)" in errors[0][1]

    # A Recently added search is one request per library, so it has no later page to fail on.
    @pytest.mark.parametrize(
        ("scan", "failing_start", "listed"),
        [("full", 0, ["shows-1"]), ("full", 1, ["films-1", "shows-1"]), ("recently-added", 0, ["shows-1"])],
        ids=["first-page", "later-page", "recently-added"],
    )
    def test_a_plex_page_that_fails_is_reported_and_the_next_library_is_listed(
        self, scan, failing_start, listed, monkeypatch
    ):
        def section(key: str) -> MagicMock:
            def search(**_kwargs: object) -> list:
                if key == "films":
                    raise ValueError("cut short")
                movie = MagicMock(ratingKey=key, title=f"{key}-1", locations=[f"/m/{key}.mkv"], media=[])
                movie.addedAt = datetime.now()
                movie.originalTitle = None
                return [movie]

            fake = MagicMock(key=key, METADATA_TYPE="movie", locations=[f"/m/{key.title()}"])
            fake.title = key.title()
            fake.search.side_effect = search
            return fake

        def query(request: str, *, headers: dict[str, str]) -> ElementTree.Element:
            key, start = request.split("/")[3], int(headers["X-Plex-Container-Start"])
            if key == "films" and start >= failing_start:
                raise ValueError("cut short")
            video = f'<Video ratingKey="{key}" title="{key}-1"><Media><Part file="/m/{key}.mkv"/></Media></Video>'
            return ElementTree.fromstring(f"<MediaContainer>{'' if start else video}</MediaContainer>")

        monkeypatch.setattr("media_preview_generator.servers.plex_library._LIST_ITEMS_PAGE_SIZE", 1)
        plex = MagicMock()
        plex.library.sections.return_value = [section("films"), section("shows")]
        plex.query.side_effect = query
        monkeypatch.setattr(PlexServer, "connect", lambda _self: plex)
        config = _config(ServerType.PLEX, _library("Films"), _library("Shows"))

        items, errors = self._collect(monkeypatch, config, PlexServer(config), scan)

        assert items == listed
        assert len(errors) == 1
        assert "Films (ValueError: cut short)" in errors[0][1]

    @pytest.mark.parametrize("server_type", _VENDORS)
    def test_a_recently_added_scan_of_a_server_that_doesnt_answer_is_reported(self, server_type, monkeypatch):
        config = _config(server_type, _library("Films"))
        client = _CLIENTS[server_type](config)
        down = MagicMock(side_effect=requests.ConnectionError("connection refused"))
        if server_type is ServerType.PLEX:
            monkeypatch.setattr(PlexServer, "connect", down)
        else:
            monkeypatch.setattr(client, "_request", down)
            monkeypatch.setattr("media_preview_generator.servers._embyish.time.sleep", lambda _seconds: None)

        items, errors = self._collect(monkeypatch, config, client, "recently-added")

        assert items == []
        assert [name for name, _error in errors] == ["Home"]
        assert "connection refused" in errors[0][1]
