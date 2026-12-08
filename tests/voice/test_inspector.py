"""The Inspector's voice activity rows: Plex's API facts and, where readable, the database facts."""

from dataclasses import replace
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree as ET

import pytest

from media_preview_generator.inspector import voice as inspector_voice
from media_preview_generator.markers.publishers.base import PublishError
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.ownership import OwnershipMatch
from media_preview_generator.voice.guard import RemoteVoiceDb
from media_preview_generator.voice.plex_db import VoicePart
from media_preview_generator.voice.tracks import AudioTrack

PATH = "/media/movies/Film (2020)/Film (2020).mkv"
PLEX_FILE = "/plex/movies/Film (2020)/Film (2020).mkv"


def _cfg(server_type=ServerType.PLEX, voice=None) -> ServerConfig:
    return ServerConfig(
        id="s1",
        type=server_type,
        name="Server",
        enabled=True,
        url="http://x",
        auth={},
        libraries=[Library(id="7", name="Movies", remote_paths=("/plex/movies",), enabled=True, kind="movie")],
        path_mappings=[{"remote_prefix": "/plex/movies", "local_prefix": "/media/movies"}],
        voice=voice if voice is not None else {"enabled": True, "library_ids": None},
    )


def _owner(cfg, server):
    return cfg, server, [OwnershipMatch(cfg.id, "7", "Movies", "/media/movies")]


def _server(has_voice="1", can_auto_sync="1"):
    root = ET.Element("MediaContainer")
    video = ET.SubElement(root, "Video", ratingKey="42")
    media = ET.SubElement(video, "Media", id="55", hasVoiceActivity=has_voice)
    part = ET.SubElement(media, "Part", id="66", file=PLEX_FILE)
    ET.SubElement(part, "Stream", id="1", index="1", streamType="2", language="English")
    ET.SubElement(
        part, "Stream", id="2", streamType="3", key="/library/streams/2", language="English", canAutoSync=can_auto_sync
    )
    ET.SubElement(part, "Stream", id="3", index="2", streamType="3", language="English")  # embedded: not listed
    server = MagicMock()
    server.resolve_remote_path_to_item_id.return_value = "/library/metadata/42"
    server._connect.return_value.query.return_value = root
    return server


def _voice_part(mark="2") -> VoicePart:
    return VoicePart(
        66, 55, 42, 1, PLEX_FILE, "hash66", 1000, 5, 60_000, mark, (AudioTrack(1, 1, "eac3", "eng"),), None, None
    )


def _db(parts, blobs=frozenset({66})):
    db = MagicMock(spec=RemoteVoiceDb)
    db.read_parts.return_value = (parts, bool(parts))
    db.blob_part_ids.return_value = frozenset(blobs)
    return db


def _read(owners):
    return inspector_voice.file_voice(PATH, owners, [])


def test_has_voice_and_autosync():
    cfg = _cfg()
    db = _db([_voice_part()])
    with (
        patch.object(inspector_voice, "create_voice_db", return_value=db),
        patch.object(inspector_voice.written, "read_records", return_value={("s1", "hash66"): (1, "x")}),
    ):
        rows = _read([_owner(cfg, _server())])

    (row,) = rows
    assert (row["server_id"], row["state"], row["enabled"]) == ("s1", "ok", True)
    (part,) = row["parts"]
    assert (part["part_id"], part["has_voice_activity"]) == ("66", True)
    assert part["subtitles"] == [{"stream_id": "2", "language": "English", "can_auto_sync": True}]
    assert part["database"] == {
        "mark": "2",
        "mark_done": True,
        "blob_present": True,
        "track": {"index": 1, "language": "eng", "why": "first"},
        "written_by_app": {"version": 1},
    }
    db.blob_part_ids.assert_called_once()


def test_mark_without_blob_reads_as_not_done_in_api_and_database():
    cfg = _cfg()
    with (
        patch.object(inspector_voice, "create_voice_db", return_value=_db([_voice_part()], blobs=())),
        patch.object(inspector_voice.written, "read_records", return_value={}),
    ):
        (row,) = _read([_owner(cfg, _server(has_voice="0", can_auto_sync="0"))])

    part = row["parts"][0]
    assert part["has_voice_activity"] is False
    assert part["subtitles"][0]["can_auto_sync"] is False
    assert (part["database"]["mark_done"], part["database"]["blob_present"]) == (True, False)
    assert part["database"]["written_by_app"] is None


def test_database_unreadable_keeps_the_api_facts():
    cfg = _cfg()
    with patch.object(inspector_voice, "create_voice_db", side_effect=PublishError("Update the node to 1.3.0")):
        (row,) = _read([_owner(cfg, _server())])

    part = row["parts"][0]
    assert part["has_voice_activity"] is True
    assert part["database"] is None
    assert row["database_note"] == "Update the node to 1.3.0"


def test_emby_server_absent():
    emby = replace(_cfg(ServerType.EMBY, voice={}), id="e1")
    plex = _cfg()
    with patch.object(inspector_voice, "create_voice_db", return_value=_db([])):
        rows = _read([_owner(emby, MagicMock()), _owner(plex, _server())])

    assert [row["server_id"] for row in rows] == ["s1"]
    assert rows[0]["server_name"] == plex.name


def test_not_listed_by_plex():
    cfg = _cfg()
    server = _server()
    server.resolve_remote_path_to_item_id.return_value = None

    (row,) = _read([_owner(cfg, server)])

    assert (row["state"], row["parts"]) == ("unavailable", [])
    assert "doesn't list" in row["note"]


@pytest.mark.parametrize(
    ("records", "shown"),
    [
        ({("s1", "hash66"): (2, "x"), ("", "hash66"): (1, "y")}, 2),
        ({("", "hash66"): (1, "y")}, 1),
        ({("other", "hash66"): (3, "z")}, None),
        ({("s1", "hash66"): (2, "")}, None),  # a refusal's sentinel: not a blob the app wrote
    ],
)
def test_written_by_app_reads_this_servers_record_then_the_legacy_one(records, shown):
    cfg = _cfg()
    with (
        patch.object(inspector_voice, "create_voice_db", return_value=_db([_voice_part()])),
        patch.object(inspector_voice.written, "read_records", return_value=records),
    ):
        (row,) = _read([_owner(cfg, _server())])

    written_by_app = row["parts"][0]["database"]["written_by_app"]
    assert (written_by_app or {}).get("version") == shown
    if shown is None:
        assert written_by_app is None
