"""Setup Health's library settings on Emby and Jellyfin when the server doesn't hand them over."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
import requests

from media_preview_generator.servers import EmbyServer, JellyfinServer, ServerConfig, ServerType
from media_preview_generator.servers._embyish_health import LibrarySettingsError

GOOD_OPTIONS = {
    ServerType.EMBY: {
        "ExtractTrickplayImagesDuringLibraryScan": False,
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

    def __call__(self, _method, path, **_kwargs):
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


def _client(vendor):
    cls = EmbyServer if vendor is ServerType.EMBY else JellyfinServer
    return cls(
        ServerConfig(
            id="s1",
            type=vendor,
            name="Living room",
            enabled=True,
            url="http://server:8096",
            auth={"method": "api_key", "api_key": "k"},
        )
    )


def _readiness(vendor, folders):
    """``(payload, sections by id, the server)`` for a server that answers its library list with ``folders``."""
    client, server = _client(vendor), HealthyServer(folders)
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


def test_an_emby_without_the_trickplay_option_is_not_called_out_of_date():
    """Emby 4.9 libraries have no such option, so the card must not tell their owner to update Emby."""
    options = {k: v for k, v in GOOD_OPTIONS[ServerType.EMBY].items() if not k.startswith("ExtractTrickplay")}
    folders = _response(body=[{"Name": "Movies", "ItemId": "m", "LibraryOptions": options}])

    _payload, sections, _server = _readiness(ServerType.EMBY, folders)

    assert [row["meta"]["flag"] for row in sections["library_settings"]["checks"]] == list(options)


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
