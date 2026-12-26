"""Jellyfin server configs and fixtures shared by the Jellyfin server tests."""

from __future__ import annotations

import copy
from unittest.mock import MagicMock

import pytest

from media_preview_generator.servers import (
    JellyfinServer,
    Library,
    ServerConfig,
    ServerType,
)

_DEFAULT_AUTH = {"method": "quick_connect", "access_token": "tok", "user_id": "u"}


_SENTINEL = object()


def _jelly_config(
    *,
    server_id: str = "jelly-1",
    name: str = "Test Jellyfin",
    auth=_SENTINEL,
    libraries: list[Library] | None = None,
    url: str = "http://jellyfin:8096",
    output: dict | None = None,
    markers: dict | None = None,
) -> ServerConfig:
    if auth is _SENTINEL:
        auth = dict(_DEFAULT_AUTH)
    return ServerConfig(
        id=server_id,
        type=ServerType.JELLYFIN,
        name=name,
        enabled=True,
        url=url,
        auth=auth,
        libraries=libraries or [],
        output=output or {},
        markers=markers or {},
    )


@pytest.fixture
def jelly():
    return JellyfinServer(_jelly_config())


@pytest.fixture
def make_server():
    """Build a :class:`JellyfinServer` with an explicit ``token``/``user_id`` auth shape.

    ``user_id=None`` exercises the ``/Items?Ids=`` fallback path; a truthy
    ``user_id`` exercises the per-user ``/Users/{id}/Items/{id}`` endpoint.
    """

    def _make(*, user_id=None):
        return JellyfinServer(_jelly_config(auth={"token": "t", "user_id": user_id}))

    return _make


_GOOD_OPTIONS = {
    "EnableTrickplayImageExtraction": True,
    "SaveTrickplayWithMedia": True,
    "ExtractTrickplayImagesDuringLibraryScan": False,
    "EnableRealtimeMonitor": True,
}


# Extraction during the library scan: the mode that needs no plugin ("Mode B"); the default above is "Mode A".
_SCAN_ON = {"ExtractTrickplayImagesDuringLibraryScan": True}


_GOOD_TRICKPLAY = {"TileWidth": 10, "TileHeight": 10, "Interval": 10000, "WidthResolutions": [320]}


def _folder(options: dict | None = None, *, name: str = "Movies", item_id: str = "m", kind: str | None = None) -> dict:
    """A ``/Library/VirtualFolders`` row with healthy options, ``options`` laid over them."""
    folder = {"Name": name, "ItemId": item_id, "LibraryOptions": {**_GOOD_OPTIONS, **(options or {})}}
    if kind:
        folder["CollectionType"] = kind
    return folder


@pytest.fixture
def fake_jellyfin():
    """Build a ``_request`` stand-in that answers every probe the readiness card makes.

    A request it has no answer for fails the test afterwards: the readiness code swallows the error at the time.
    """
    unexpected: list[str] = []

    def build(
        *,
        plugin_version: str | None = "10.11.0.2",
        trickplay_root: str | None = None,
        folders: list[dict] | None = None,
        tasks: tuple[dict, ...] | list[dict] = (),
        posts: list[dict] | None = None,
    ):
        answers = {
            "/System/Info": {"Version": "10.11.8"},
            "/System/Configuration": {"TrickplayOptions": _GOOD_TRICKPLAY},
            "/Library/VirtualFolders": [_folder()] if folders is None else folders,
            "/ScheduledTasks": list(tasks),
        }
        ping = {"ok": True, "version": plugin_version}
        if trickplay_root:
            ping["trickplayRoot"] = trickplay_root

        def fake_request(method, url, **kwargs):
            if url == "/MediaPreviewBridge/Ping":
                if plugin_version is None:
                    return MagicMock(status_code=404, json=MagicMock(return_value={}))
                return MagicMock(status_code=200, json=MagicMock(return_value=ping))
            if method == "GET" and url in answers:
                return MagicMock(status_code=200, json=MagicMock(return_value=copy.deepcopy(answers[url])))
            if method == "POST" and url == "/Library/VirtualFolders/LibraryOptions" and posts is not None:
                posts.append(kwargs["json_body"])
                return MagicMock(status_code=204)
            unexpected.append(f"{method} {url}")
            raise AssertionError(f"unexpected {method} {url}")

        return fake_request

    yield build
    assert unexpected == []


def _bridge_resp(status, body=None, *, json_error=False):
    resp = MagicMock(status_code=status)
    if json_error:
        resp.json.side_effect = ValueError("no JSON")
    else:
        resp.json.return_value = body
    return resp
