"""The Inspector route's fixtures, for the unit and browser tests that use them.

A test module that takes ``app`` shares one Flask app across its tests (``tests/module_app.py``), so it also imports
``SHARED_FLASK_APP`` and the ``MODULE_APP_*`` settings from here. Each fixture is registered under the name its
tests take, not its function's, so importing one does not clash with the parameter of the same name.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from media_preview_generator.inspector import lookups
from media_preview_generator.servers.plex import PlexServer
from media_preview_generator.web.settings_manager import get_settings_manager

TOKEN = "test-token-12345678"
EMBY_KEY = "emby-key-SECRET-4242"

SHARED_FLASK_APP = "api_token"
MODULE_APP_SETTINGS = {"setup_complete": True}
MODULE_APP_AUTH_TOKEN = TOKEN


@pytest.fixture(autouse=True)
def _forget_known_paths():
    """The Inspector remembers which files a server listed; conftest resets the app's other state."""
    from media_preview_generator.web.routes import api_inspector

    def forget():
        with api_inspector._known_lock:
            api_inspector._known_paths.clear()

    forget()
    yield
    forget()


@pytest.fixture(name="app")
def app_fixture(shared_flask_app, tmp_path):
    get_settings_manager().set("plex_config_folder", str(tmp_path / "plex"))
    return shared_flask_app


@pytest.fixture(name="client")
def client_fixture(app):
    return app.test_client()


@pytest.fixture(name="authed_client")
def authed_client_fixture(client):
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    return client


@pytest.fixture(name="media")
def media_fixture(tmp_path, monkeypatch):
    """A media folder (the media root) with a film, a show and a folder no library holds; a file outside the root."""
    from media_preview_generator.web.routes import api_inspector, api_markers

    root = tmp_path.resolve() / "media"
    film_dir = root / "movies" / "Film (2020) {tmdb-1}"
    film_dir.mkdir(parents=True)
    (film_dir / "Film (2020) {tmdb-1} [Bluray-2160p][DV].mkv").write_bytes(b"film")
    (film_dir / "notes.txt").write_text("not a video")
    show = root / "tv" / "Show (2021)"
    for rel in ("Season 01/Show - S01E02.mkv", "Season 01/Show - S01E01.mkv", "Specials/Show - S00E01.mkv"):
        (show / rel).parent.mkdir(parents=True, exist_ok=True)
        (show / rel).write_bytes(b"ep")
    (root / "other").mkdir()
    (root / "other" / "loose.mkv").write_bytes(b"x")
    (tmp_path / "secret.mkv").write_bytes(b"x")
    monkeypatch.setattr(api_markers, "MEDIA_ROOT", str(root))
    monkeypatch.setattr(api_inspector, "MEDIA_ROOT", str(root))
    return root


@pytest.fixture(name="film")
def film_fixture(media) -> str:
    return str(media / "movies" / "Film (2020) {tmdb-1}" / "Film (2020) {tmdb-1} [Bluray-2160p][DV].mkv")


def emby_entry(media) -> dict:
    return {
        "id": "emby-1",
        "type": "emby",
        "name": "Emby",
        "enabled": True,
        "url": "http://127.0.0.1:9",
        "auth": {"method": "api_key", "api_key": EMBY_KEY},
        "libraries": [
            {"id": "m", "name": "Movies", "remote_paths": [str(media / "movies")]},
            {"id": "t", "name": "TV", "remote_paths": [str(media / "tv")]},
        ],
        "output": {"width": 320, "frame_interval": 10},
    }


@pytest.fixture(name="native")
def native_fixture(app, media, film, monkeypatch):
    from media_preview_generator.web.routes import api_inspector

    monkeypatch.setattr(api_inspector, "_get_plex_config_folder", lambda: "")
    # The voice rows make their own Plex lookups (tests/voice/test_inspector.py); these tests count loudness's.
    monkeypatch.setattr("media_preview_generator.inspector.voice.file_voice", lambda *args, **kwargs: [])
    remote = "/plex/movies/" + os.path.relpath(film, media / "movies")
    cfg = {
        "id": "plex-loudness",
        "type": "plex",
        "name": "Plex native",
        "enabled": True,
        "url": "http://127.0.0.1:9",
        "auth": {"method": "token", "token": "private-plex-token"},
        "libraries": [{"id": "7", "name": "Movies", "remote_paths": ["/plex/movies"]}],
        "path_mappings": [{"remote_prefix": "/plex/movies", "local_prefix": str(media / "movies")}],
        "loudness": {"enabled": False},
        "output": {},
    }
    get_settings_manager().set("plex_config_folder", "")
    get_settings_manager().set("media_servers", [cfg, emby_entry(media)])
    data = ET.Element("MediaContainer")
    item = ET.SubElement(data, "Video", ratingKey="42")
    media_node = ET.SubElement(item, "Media", id="55")
    part = ET.SubElement(media_node, "Part", id="66", file=remote, size=str(os.path.getsize(film)))
    audio = ET.SubElement(
        part,
        "Stream",
        {
            "id": "77",
            "index": "1",
            "streamType": "2",
            "codec": "eac3",
            "language": "English",
            "channels": "6",
            "default": "1",
            "displayTitle": "English (EAC3 5.1)",
            "loudness": "-23.1",
            "peak": "-2.5",
            "lra": "8.2",
            "threshold": "-33.6",
            "gainOffset": "0.4",
            "loudnessAnalysisVersion": "0.02",
            "canNormalizeLoudness": "1",
        },
    )
    ET.SubElement(part, "Stream", id="78", index="0", streamType="1", loudness="-99")
    resolver = Mock(return_value="/library/metadata/42")
    monkeypatch.setattr(PlexServer, "resolve_remote_path_to_item_id", resolver)
    query = Mock(return_value=data)
    monkeypatch.setattr(PlexServer, "_connect", lambda self: SimpleNamespace(query=query))
    monkeypatch.setattr(lookups, "_silent", {})
    return SimpleNamespace(cfg=cfg, data=data, item=item, part=part, audio=audio, query=query, resolver=resolver)
