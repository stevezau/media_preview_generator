"""Setup Health's library settings on Emby and Jellyfin when the server doesn't hand them over."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
import requests

from media_preview_generator.servers import EmbyServer, JellyfinServer, Library, ServerConfig, ServerType
from media_preview_generator.servers._embyish_health import LibrarySettingsError

GOOD_OPTIONS = {
    ServerType.EMBY: {
        "ExtractChapterImagesDuringLibraryScan": False,
        "EnableRealtimeMonitor": True,
    },
    ServerType.JELLYFIN: {
        "EnableTrickplayImageExtraction": True,
        "SaveTrickplayWithMedia": True,
        "ExtractTrickplayImagesDuringLibraryScan": False,
        "EnableRealtimeMonitor": True,
    },
}


def _response(status=200, body=None):
    response = requests.Response()
    response.status_code = status
    response.url = "http://server:8096/Library/VirtualFolders"
    response._content = json.dumps(body).encode()
    return response


class HealthyServer:
    """Answers a client's requests as a server with nothing wrong; ``folders`` is its answer to the library list."""

    def __init__(self, folders):
        self.folders = folders
        self.folder_reads = 0
        self.written = {}  # library id -> the options it was sent

    def __call__(self, _method, path, *, json_body=None, **_kwargs):
        if path == "/Library/VirtualFolders/LibraryOptions":
            self.written[json_body["Id"]] = json_body["LibraryOptions"]
            return _response(status=204)
        if path == "/Library/VirtualFolders":
            self.folder_reads += 1
            if isinstance(self.folders, Exception):
                raise self.folders
            return self.folders
        answers = {
            "/System/Info": {"Version": "10.11.8"},
            "/MediaPreviewBridge/Ping": {"ok": True, "version": "10.11.0.2", "features": []},
            "/System/Configuration": {
                "TrickplayOptions": {"TileWidth": 10, "TileHeight": 10, "Interval": 10000, "WidthResolutions": [320]}
            },
            "/ScheduledTasks": [],
        }
        return _response(body=answers[path])


@pytest.fixture(params=[ServerType.EMBY, ServerType.JELLYFIN], ids=["emby", "jellyfin"])
def vendor(request):
    return request.param


def _client(vendor, libraries=()):
    cls = EmbyServer if vendor is ServerType.EMBY else JellyfinServer
    return cls(
        ServerConfig(
            id="s1",
            type=vendor,
            name="Living room",
            enabled=True,
            url="http://server:8096",
            auth={"method": "api_key", "api_key": "k"},
            libraries=list(libraries),
        )
    )


def _readiness(vendor, folders, libraries=()):
    """``(payload, sections by id, the server)`` for a server that answers its library list with ``folders``."""
    client, server = _client(vendor, libraries), HealthyServer(folders)
    with patch.object(client, "_request", side_effect=server):
        payload = client.previews_readiness()
    return payload, {section["id"]: section for section in payload["sections"]}, server


UNREADABLE = [
    pytest.param(_response(403), "HTTP 403). The account this app connects with needs administrator rights", id="403"),
    pytest.param(_response(401), "HTTP 401). The account this app connects with needs administrator rights", id="401"),
    pytest.param(_response(500), "500 Server Error", id="500"),
    pytest.param(requests.Timeout("Read timed out"), "Read timed out", id="timeout"),
    pytest.param(_response(body={"Items": []}), "in a format this app can't read", id="not-a-list"),
]


@pytest.mark.parametrize(("answer", "why"), UNREADABLE)
def test_unread_library_settings_are_one_failing_row_that_says_why(vendor, answer, why):
    payload, sections, _server = _readiness(vendor, answer)

    section = sections["library_settings"]
    assert section["ok"] is False
    assert payload["overall_ok"] is False
    [row] = section["checks"]
    assert row["ok"] is False
    assert row["reason"].startswith("Couldn't read library settings: ")
    assert why in row["reason"]
    assert row["current"] == "unknown"
    assert row["actions"] == {}
    # The page hides "info" rows. Jellyfin has options that stop previews from showing, Emby has none.
    expected = "critical" if vendor is ServerType.JELLYFIN else "recommended"
    assert row["severity"] == section["severity"] == expected


@pytest.mark.parametrize(("answer", "why"), UNREADABLE)
def test_the_servers_own_previews_are_unknown_when_its_libraries_cant_be_read(vendor, answer, why):
    _payload, sections, _server = _readiness(vendor, answer)

    section = sections["vendor_extraction"]
    assert section["ok"] is False
    [row] = section["checks"]
    assert row["ok"] is False
    assert row["current"] == "unknown (probe failed)"
    assert why in row["reason"]
    assert row["actions"] == {}


def test_a_server_without_libraries_is_fine(vendor):
    payload, sections, _server = _readiness(vendor, _response(body=[]))

    assert payload["overall_ok"] is True
    assert sections["library_settings"]["ok"] is True
    assert sections["library_settings"]["checks"] == []
    assert sections["vendor_extraction"]["ok"] is True


def test_the_library_list_is_read_once_for_the_whole_card(vendor):
    folders = _response(body=[{"Name": "Movies", "ItemId": "m", "LibraryOptions": GOOD_OPTIONS[vendor]}])

    payload, sections, server = _readiness(vendor, folders)

    assert payload["overall_ok"] is True
    assert sections["vendor_extraction"]["checks"][0]["current"] == "stopped on 1/1"
    assert len(sections["library_settings"]["checks"]) == len(GOOD_OPTIONS[vendor])
    assert server.folder_reads == 1


@pytest.mark.parametrize(("answer", "why"), UNREADABLE)
def test_the_status_of_the_servers_own_previews_is_an_error_not_zero_libraries(vendor, answer, why):
    client = _client(vendor)

    with (
        patch.object(client, "_request", side_effect=HealthyServer(answer)),
        pytest.raises(LibrarySettingsError) as raised,
    ):
        client.get_vendor_extraction_status()

    assert why in str(raised.value)


@pytest.mark.parametrize(
    ("plugin_installed", "expected"),
    [(True, "the plugin still registers previews right away"), (False, "only picks up this app's previews at 3 AM")],
)
def test_jellyfins_scan_extraction_confirm_says_what_the_plugin_state_means(plugin_installed, expected):
    client = _client(ServerType.JELLYFIN)
    client._media_preview_bridge_installed = plugin_installed

    actions = client._flag_actions("ExtractTrickplayImagesDuringLibraryScan", True, "m")

    assert expected in actions["disable"]["confirm"]["body"]
    assert actions["disable"]["args"] == {
        "flag": "ExtractTrickplayImagesDuringLibraryScan",
        "value": False,
        "library_ids": ["m"],
    }


@pytest.mark.parametrize(("answer", "why"), UNREADABLE)
def test_the_settings_check_is_an_error_not_a_clean_bill(vendor, answer, why):
    client = _client(vendor)
    with (
        patch.object(client, "_request", side_effect=HealthyServer(answer)),
        pytest.raises(LibrarySettingsError) as raised,
    ):
        client.check_settings_health()
    assert why in str(raised.value)


def _jellyfin_readiness(folders, ping=None):
    client = _client(ServerType.JELLYFIN)
    server = HealthyServer(folders)

    def request(method, path, **kwargs):
        if path == "/MediaPreviewBridge/Ping" and ping is not None:
            if isinstance(ping, Exception):
                raise ping
            return ping
        return server(method, path, **kwargs)

    with patch.object(client, "_request", side_effect=request):
        return client.previews_readiness()


def _checks(payload, section_id):
    return next(s for s in payload["sections"] if s["id"] == section_id)["checks"]


def test_a_missing_plugin_is_not_called_optional_while_the_libraries_are_unknown():
    row = _checks(_jellyfin_readiness(requests.ConnectionError("refused"), ping=_response(404)), "plugin")[0]
    assert (row["label"], row["recommended"], row["current"]) == ("Plugin not installed", "installed", "not installed")
    assert "Optional" not in row["tooltip"]
    assert row["reason"].startswith("Couldn't read the libraries")


def test_a_missing_plugin_is_optional_when_no_library_needs_it():
    folder = {"Name": "M", "ItemId": "1", "CollectionType": "movies", "LibraryOptions": {}}
    row = _checks(_jellyfin_readiness(_response(body=[folder]), ping=_response(404)), "plugin")[0]
    assert row["recommended"] == "installed (optional)"


def test_no_scan_extraction_advice_on_the_card_while_the_plugin_is_unknown():
    folder = {"Name": "M", "ItemId": "1", "CollectionType": "movies", "LibraryOptions": {}}
    payload = _jellyfin_readiness(_response(body=[folder]), ping=requests.Timeout("t"))
    row = _checks(payload, "vendor_extraction")[0]
    assert (row["recommended"], row["actions"]) == (None, {})
    assert not any(c["id"].startswith("scan_extraction") for c in _checks(payload, "library_settings"))


# Every option the wrong way round, so a library that is checked has a failing row per option.
BAD_OPTIONS = {vendor: {flag: not value for flag, value in options.items()} for vendor, options in GOOD_OPTIONS.items()}


def _folder(vendor, lib_id, *locations):
    return {"Name": lib_id, "ItemId": lib_id, "Locations": list(locations), "LibraryOptions": BAD_OPTIONS[vendor]}


def _saved(lib_id, *, enabled):
    return Library(id=lib_id, name=lib_id, remote_paths=(), enabled=enabled)


def _rows_by_library(section):
    return {row["meta"]["library_id"] for row in section["checks"]}


def test_a_library_turned_off_here_is_not_checked(vendor):
    """#739: the owner of a "Youtube" library kept off here was told to turn trickplay on for it."""
    folders = [_folder(vendor, "tv", "/tv"), _folder(vendor, "youtube", "/youtube"), _folder(vendor, "new", "/new")]
    saved = [_saved("tv", enabled=True), _saved("youtube", enabled=False)]

    _payload, sections, _server = _readiness(vendor, _response(body=folders), saved)

    # "new" isn't saved yet: this app takes a library it hasn't seen as on.
    assert _rows_by_library(sections["library_settings"]) == {"tv", "new"}
    assert sections["vendor_extraction"]["checks"][0]["meta"]["total"] == 2


def test_two_server_paths_to_one_disk_are_a_shared_folder(vendor):
    folders = _response(body=[_folder(vendor, "on", "/media/tv"), _folder(vendor, "off", "/mnt/b/tv")])
    client = _client(vendor, [_saved("off", enabled=False)])
    client._config.path_mappings = [
        {"remote_prefix": "/media/tv", "local_prefix": "/data/tv"},
        {"remote_prefix": "/mnt/b/tv", "local_prefix": "/data/tv"},
    ]

    with patch.object(client, "_request", side_effect=HealthyServer(folders)):
        issues = client.check_settings_health()

    assert {issue.library_id for issue in issues} == {"on", "off"}


def test_the_card_is_green_when_only_a_library_turned_off_here_differs(vendor):
    folders = _response(body=[_folder(vendor, "youtube", "/youtube")])

    payload, sections, _server = _readiness(vendor, folders, [_saved("youtube", enabled=False)])

    assert payload["overall_ok"] is True
    assert sections["library_settings"]["checks"] == []


@pytest.mark.parametrize(
    ("off", "on", "checked"),
    [
        pytest.param("/media/tv", "/media/tv/", True, id="same"),
        pytest.param("/media/tv/kids", "/media/tv", True, id="inside"),
        pytest.param("/media", "/media/tv", True, id="around"),
        pytest.param("D:\\Media\\TV\\Kids", "D:\\Media\\TV", True, id="windows"),
        pytest.param("/media/se\u0301ries", "/media/s\u00e9ries", True, id="accents"),
        pytest.param("/media/tv-kids", "/media/tv", False, id="same-start"),
        pytest.param("", "/media/tv", False, id="no-folder"),
    ],
)
def test_a_library_turned_off_here_is_still_checked_when_it_shares_a_folder_with_one_that_is_on(
    vendor, off, on, checked
):
    folders = _response(body=[_folder(vendor, "on", on), _folder(vendor, "off", off)])

    _payload, sections, _server = _readiness(vendor, folders, [_saved("off", enabled=False)])

    assert ("off" in _rows_by_library(sections["library_settings"])) is checked


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda client, flag: client.apply_recommended_settings(), id="apply-recommended"),
        pytest.param(lambda client, flag: client.apply_flag_values([{"flag": flag, "value": True}]), id="apply-flag"),
        pytest.param(lambda client, flag: client.set_vendor_extraction(scan_extraction=False), id="own-previews"),
    ],
)
def test_a_change_for_every_library_leaves_one_turned_off_here_alone(vendor, change):
    """Turning trickplay on in a library its owner keeps off makes Jellyfin work through all of it."""
    folders = _response(body=[_folder(vendor, "tv", "/tv"), _folder(vendor, "youtube", "/youtube")])
    client, server = _client(vendor, [_saved("youtube", enabled=False)]), HealthyServer(folders)
    client._media_preview_bridge_installed = True

    with patch.object(client, "_request", side_effect=server):
        results = change(client, "EnableRealtimeMonitor")

    assert set(results.values()) == {"ok"}
    assert set(server.written) == {"tv"}


def test_a_library_turned_off_here_is_changed_when_the_request_names_it(vendor):
    folders = _response(body=[_folder(vendor, "tv", "/tv"), _folder(vendor, "youtube", "/youtube")])
    client, server = _client(vendor, [_saved("youtube", enabled=False)]), HealthyServer(folders)

    with patch.object(client, "_request", side_effect=server):
        flags = client.apply_flag_values([{"flag": "EnableRealtimeMonitor", "value": True, "library_ids": ["youtube"]}])
        assert set(server.written) == {"youtube"}
        server.written.clear()
        own = client.set_vendor_extraction(scan_extraction=False, library_ids=["youtube"])

    assert flags == {"youtube:EnableRealtimeMonitor": "ok"}
    assert own == {"youtube": "ok"}
    assert set(server.written) == {"youtube"}
