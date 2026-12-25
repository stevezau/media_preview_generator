"""Emby's exact-path lookup takes the item it was answered only when that item is at the path it asked for."""

from __future__ import annotations

import unicodedata
from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.servers import EmbyServer, ServerConfig, ServerType
from media_preview_generator.servers.base import ItemLookupError, ServerNoAnswerError

PATH = "/media/Movies/Café (2019)/Café (2019).mkv"


@pytest.fixture
def emby():
    return EmbyServer(
        ServerConfig(
            id="emby-1",
            type=ServerType.EMBY,
            name="Test Emby",
            enabled=True,
            url="http://emby:8096",
            auth={"method": "api_key", "api_key": "k"},
        )
    )


def _items(*items):
    return MagicMock(status_code=200, **{"json.return_value": {"Items": list(items)}})


def test_an_item_at_another_path_is_not_taken(emby):
    """An Emby too old for the ``Path`` filter ignores it and answers with the library's first movie."""
    first_movie = {"Id": "1", "Path": "/media/Movies/Alien (1979)/Alien (1979).mkv"}
    wanted = {"Id": "77", "Path": PATH}

    def request(_method, _path, *, params, **_kwargs):
        # The shared lookup that follows asks by title, and gets the right movie.
        return _items(first_movie) if "Path" in params else _items(first_movie, wanted)

    with patch.object(emby, "_request", side_effect=request) as sent:
        assert emby._uncached_resolve_remote_path_to_item_id(PATH) == "77"
    assert sent.call_args_list[0].kwargs["params"]["Path"] == PATH


def test_no_item_is_better_than_another_movie(emby):
    first_movie = {"Id": "1", "Path": "/media/Movies/Alien (1979)/Alien (1979).mkv"}

    with patch.object(emby, "_request", return_value=_items(first_movie)):
        assert emby._uncached_resolve_remote_path_to_item_id(PATH) is None


@pytest.mark.parametrize(
    ("asked", "stored"),
    [
        (PATH, PATH),
        (unicodedata.normalize("NFC", PATH), unicodedata.normalize("NFD", PATH)),
        ("D:/Media/Movies/Alien.mkv", "D:\\Media\\Movies\\Alien.mkv"),
    ],
    ids=["same-spelling", "accents-composed-differently", "windows-separators"],
)
def test_the_same_path_spelled_another_way_is_taken(emby, asked, stored):
    with patch.object(emby, "_request", return_value=_items({"Id": "77", "Path": stored})) as sent:
        assert emby._uncached_resolve_remote_path_to_item_id(asked) == "77"
    assert sent.call_count == 1


@pytest.mark.parametrize("failure", [requests.Timeout("t"), requests.ConnectionError("refused")])
def test_a_server_that_gives_no_answer_is_not_searched(emby, failure):
    with patch.object(emby, "_request", side_effect=failure) as sent:
        with pytest.raises(ServerNoAnswerError):
            emby._uncached_resolve_remote_path_to_item_id(PATH)
    assert sent.call_count == 1


def test_an_exhaustive_search_that_fails_is_not_a_missing_file(emby):
    response = requests.Response()
    response.status_code = 401
    with patch.object(emby, "_request", return_value=response):
        with pytest.raises(ItemLookupError, match="401"):
            emby.find_item_id(PATH)
        assert emby.resolve_remote_path_to_item_id(PATH) is None


@pytest.mark.parametrize(
    "share",
    ["\\\\nas\\media\\Movies", "smb://nas/media/Movies"],
    ids=["windows-share", "smb-url"],
)
def test_the_item_is_taken_when_emby_answers_with_the_librarys_shared_network_folder(emby, share):
    """Emby 4.10 answers with the share's path once a library folder has one (seen on the test stack)."""
    separator = "\\" if "\\" in share else "/"
    stored = separator.join([share, "Café (2019)", "Café (2019).mkv"])
    folders = [{"LibraryOptions": {"PathInfos": [{"Path": "/media/Movies", "NetworkPath": share}]}}]

    def request(_method, path, **_kwargs):
        if path == "/Library/VirtualFolders":
            return MagicMock(status_code=200, **{"json.return_value": folders})
        return _items({"Id": "77", "Path": stored})

    with patch.object(emby, "_request", side_effect=request) as sent:
        assert emby._uncached_resolve_remote_path_to_item_id(PATH) == "77"
    assert [c.args[1] for c in sent.call_args_list] == ["/Items", "/Library/VirtualFolders"]


def test_another_movie_in_a_shared_network_folder_is_not_taken(emby):
    folders = [{"LibraryOptions": {"PathInfos": [{"Path": "/media/Movies", "NetworkPath": "//nas/Movies"}]}}]
    other = {"Id": "1", "Path": "//nas/Movies/Alien (1979)/Alien (1979).mkv"}

    def request(_method, path, **_kwargs):
        if path == "/Library/VirtualFolders":
            return MagicMock(status_code=200, **{"json.return_value": folders})
        return _items(other)

    with patch.object(emby, "_request", side_effect=request):
        assert emby._uncached_resolve_remote_path_to_item_id(PATH) is None
