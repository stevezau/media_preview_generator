"""Deleting a file's previews: only what this app made, only at the exact output path."""

from __future__ import annotations

import errno
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from media_preview_generator.inspector.previews import NO_JELLYFIN_FOLDER_NOTE, NOT_LISTED_NOTE
from media_preview_generator.output import delete_preview as dp
from media_preview_generator.output.emby_sidecar import EmbyBifAdapter
from media_preview_generator.output.jellyfin_trickplay import JellyfinTrickplayAdapter
from media_preview_generator.output.plex_bundle import PlexBundleAdapter
from media_preview_generator.servers.base import ServerConfig, ServerType
from tests.conftest import write_bif

HASH = "ab" + "c" * 38
GUID = "11111111-2222-3333-4444-555555555555"


def _cfg(kind: ServerType, sid: str, **output) -> ServerConfig:
    return ServerConfig(id=sid, type=kind, name=sid.title(), enabled=True, url="http://x", auth={}, output=output)


@pytest.fixture
def video(tmp_path) -> str:
    folder = tmp_path / "media" / "Film"
    folder.mkdir(parents=True)
    path = folder / "Film.mkv"
    path.write_bytes(b"film")
    return str(path)


@pytest.fixture
def plex_folder(tmp_path) -> str:
    folder = tmp_path / "plex"
    folder.mkdir()
    return str(folder)


@pytest.fixture(autouse=True)
def frame_cache(monkeypatch):
    cache = MagicMock()
    monkeypatch.setattr("media_preview_generator.processing.frame_cache.get_frame_cache", lambda *a, **k: cache)
    return cache


def _plex_owner(folder: str, bundle_hash: str = HASH, video_path: str = "/v/Film.mkv"):
    cfg = _cfg(ServerType.PLEX, "plex", plex_config_folder=folder)
    server = MagicMock()
    server.resolve_remote_path_to_item_id.return_value = "7"
    server.get_bundle_metadata.return_value = [(bundle_hash, video_path)]
    return cfg, server, []


def _plex_bif(folder: str, *, multiplier_ms: int = 10_000, bundle_hash: str = HASH) -> Path:
    path = PlexBundleAdapter.bundle_bif_path(folder, bundle_hash)
    write_bif(path, frames=3, multiplier_ms=multiplier_ms)
    return path


def _run(video, owners, folder="") -> list[dict]:
    return dp.delete_file_previews(video, owners, plex_config_folder=folder)


def test_plex_preview_this_app_made_is_deleted_with_its_meta_and_bundle_stays(video, plex_folder, frame_cache):
    path = _plex_bif(plex_folder)
    meta = Path(str(path) + ".meta")
    meta.write_text("{}")
    sibling = path.parent / "other.bif"
    sibling.write_bytes(b"keep")

    rows = _run(video, [_plex_owner(plex_folder, video_path=video)])

    assert [r["status"] for r in rows] == ["deleted"]
    assert not path.exists() and not meta.exists()
    assert sibling.read_bytes() == b"keep"
    assert path.parent.is_dir()
    frame_cache.invalidate.assert_called_once_with(video)


def test_plex_preview_with_no_header_interval_is_left(video, plex_folder):
    path = _plex_bif(plex_folder, multiplier_ms=0)
    before = path.read_bytes()

    rows = _run(video, [_plex_owner(plex_folder, video_path=video)])

    assert [r["status"] for r in rows] == ["left"]
    assert rows[0]["message"] == "Plex made this preview itself, so it was left in place."
    assert path.read_bytes() == before


def test_plex_file_that_is_not_a_bif_is_left(video, plex_folder):
    path = PlexBundleAdapter.bundle_bif_path(plex_folder, HASH)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a bif")

    rows = _run(video, [_plex_owner(plex_folder, video_path=video)])

    assert [r["status"] for r in rows] == ["left"]
    assert path.exists()


@pytest.mark.parametrize("bad_hash", ["ab", "ab" + "c" * 10, "AB" + "C" * 38, "ab" + "g" * 38])
def test_plex_hash_that_is_not_40_hex_digits_is_left(video, plex_folder, bad_hash):
    path = _plex_bif(plex_folder, bundle_hash=bad_hash)

    rows = _run(video, [_plex_owner(plex_folder, bad_hash, video_path=video)])

    assert [r["status"] for r in rows] == ["left"]
    assert path.exists()


def test_plex_path_outside_the_config_folder_is_left(video, plex_folder, tmp_path):
    # The folder is reached through a link that leads elsewhere: the BIF is outside the folder once resolved.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    bif = _plex_bif(str(elsewhere))
    link_root = tmp_path / "linked"
    (link_root / "Media").mkdir(parents=True)
    os.symlink(elsewhere / "Media" / "localhost", link_root / "Media" / "localhost")

    rows = _run(video, [_plex_owner(str(link_root), video_path=video)])

    assert [r["status"] for r in rows] == ["left"]
    assert bif.exists()


def test_plex_symlinked_bif_is_left_and_its_target_stays(video, plex_folder, tmp_path):
    target = write_bif(tmp_path / "real.bif", frames=3, multiplier_ms=10_000)
    path = PlexBundleAdapter.bundle_bif_path(plex_folder, HASH)
    path.parent.mkdir(parents=True)
    os.symlink(target, path)

    rows = _run(video, [_plex_owner(plex_folder, video_path=video)])

    assert [r["status"] for r in rows] == ["left"]
    assert os.path.exists(target) and path.is_symlink()


def test_plex_without_a_preview_says_none(video, plex_folder):
    rows = _run(video, [_plex_owner(plex_folder, video_path=video)])

    assert [r["status"] for r in rows] == ["none"]


def test_plex_never_asks_the_server_to_analyse(video, plex_folder):
    _plex_bif(plex_folder)
    owner = _plex_owner(plex_folder, video_path=video)

    _run(video, [owner])

    called = {c[0] for c in owner[1].method_calls}
    assert called <= {"resolve_remote_path_to_item_id", "get_bundle_metadata"}


def _emby_owner(**output):
    return _cfg(ServerType.EMBY, "emby", **{"width": 320, "frame_interval": 10, **output}), MagicMock(), []


def test_emby_sidecar_with_meta_is_deleted_with_the_meta(video):
    sidecar = EmbyBifAdapter.sidecar_path(video, width=320, frame_interval=10)
    write_bif(sidecar, frames=2)
    meta = Path(str(sidecar) + ".meta")
    meta.write_text("{}")
    other_width = EmbyBifAdapter.sidecar_path(video, width=640, frame_interval=10)
    write_bif(other_width, frames=2)
    Path(str(other_width) + ".meta").write_text("{}")
    other_bytes = other_width.read_bytes()

    rows = _run(video, [_emby_owner()])

    assert [r["status"] for r in rows] == ["deleted"]
    assert not sidecar.exists() and not meta.exists()
    assert other_width.read_bytes() == other_bytes
    assert os.path.exists(video)


def test_emby_sidecar_without_meta_is_left(video):
    sidecar = EmbyBifAdapter.sidecar_path(video, width=320, frame_interval=10)
    write_bif(sidecar, frames=2)

    rows = _run(video, [_emby_owner()])

    assert [r["status"] for r in rows] == ["left"]
    assert rows[0]["message"] == "Emby's own preview was left in place."
    assert sidecar.exists()


def test_emby_other_width_only_says_none(video):
    other = EmbyBifAdapter.sidecar_path(video, width=640, frame_interval=10)
    write_bif(other, frames=2)
    Path(str(other) + ".meta").write_text("{}")

    rows = _run(video, [_emby_owner()])

    assert [r["status"] for r in rows] == ["none"]
    assert other.exists()


def test_emby_symlinked_sidecar_is_left(video, tmp_path):
    target = write_bif(tmp_path / "real.bif", frames=2)
    sidecar = EmbyBifAdapter.sidecar_path(video, width=320, frame_interval=10)
    os.symlink(target, sidecar)
    Path(str(sidecar) + ".meta").write_text("{}")

    rows = _run(video, [_emby_owner()])

    assert [r["status"] for r in rows] == ["left"]
    assert os.path.exists(target)


def _sheet(sheet: Path, *, meta: bool = True) -> None:
    sheet.mkdir(parents=True)
    (sheet / "0.jpg").write_bytes(b"jpg")
    if meta:
        (sheet / "0.jpg.meta").write_text("{}")


def _jf_owner(**output):
    return _cfg(ServerType.JELLYFIN, "jf", **{"width": 320, **output}), MagicMock(), []


def test_jellyfin_default_sheet_folder_with_meta_is_deleted_and_empty_trickplay_folder_goes(video):
    sheet = JellyfinTrickplayAdapter.sheet_dir(video, width=320)
    _sheet(sheet)

    rows = _run(video, [_jf_owner()])

    assert [r["status"] for r in rows] == ["deleted"]
    assert not sheet.parent.exists()
    assert os.path.exists(video)


def test_jellyfin_trickplay_folder_stays_when_another_width_is_in_it(video):
    sheet = JellyfinTrickplayAdapter.sheet_dir(video, width=320)
    other = JellyfinTrickplayAdapter.sheet_dir(video, width=640)
    _sheet(sheet)
    _sheet(other)

    rows = _run(video, [_jf_owner()])

    assert [r["status"] for r in rows] == ["deleted"]
    assert not sheet.exists()
    assert (other / "0.jpg").read_bytes() == b"jpg"


def test_jellyfin_sheet_folder_without_meta_is_left(video):
    sheet = JellyfinTrickplayAdapter.sheet_dir(video, width=320)
    _sheet(sheet, meta=False)

    rows = _run(video, [_jf_owner()])

    assert [r["status"] for r in rows] == ["left"]
    assert rows[0]["message"] == "Jellyfin's own preview was left in place."
    assert (sheet / "0.jpg").exists()


def test_jellyfin_symlinked_trickplay_folder_is_left(video, tmp_path):
    real = tmp_path / "real.trickplay"
    _sheet(real / "320 - 10x10")
    os.symlink(real, JellyfinTrickplayAdapter.trickplay_dir(video))

    rows = _run(video, [_jf_owner()])

    assert [r["status"] for r in rows] == ["left"]
    assert (real / "320 - 10x10" / "0.jpg").exists()


def test_jellyfin_trickplay_folder_linked_to_another_video_in_the_same_folder_is_left(video):
    other = JellyfinTrickplayAdapter.sheet_dir(str(Path(video).with_name("Other.mkv")), width=320)
    _sheet(other)
    os.symlink(other.parent, JellyfinTrickplayAdapter.trickplay_dir(video))

    rows = _run(video, [_jf_owner()])

    assert [r["status"] for r in rows] == ["left"]
    assert (other / "0.jpg").read_bytes() == b"jpg"
    assert (other / "0.jpg.meta").exists()


def test_plex_bundle_linked_to_another_bundle_in_the_config_folder_is_left(video, plex_folder):
    other = _plex_bif(plex_folder, bundle_hash="d4" + "4" * 38)
    bundle = PlexBundleAdapter.bundle_bif_path(plex_folder, HASH).parents[2]
    bundle.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(other.parents[2], bundle)

    rows = _run(video, [_plex_owner(plex_folder, video_path=video)])

    assert [r["status"] for r in rows] == ["left"]
    assert other.exists()


def test_a_linked_media_folder_still_deletes(video, tmp_path):
    linked = tmp_path / "linked-media"
    os.symlink(Path(video).parent, linked)
    through_link = str(linked / "Film.mkv")
    sheet = JellyfinTrickplayAdapter.sheet_dir(through_link, width=320)
    _sheet(sheet)

    rows = _run(through_link, [_jf_owner()])

    assert [r["status"] for r in rows] == ["deleted"]
    assert not sheet.exists()


def test_a_linked_plex_config_folder_still_deletes(video, plex_folder, tmp_path):
    linked = tmp_path / "linked-plex"
    os.symlink(plex_folder, linked)
    path = _plex_bif(str(linked))

    rows = _run(video, [_plex_owner(str(linked), video_path=video)])

    assert [r["status"] for r in rows] == ["deleted"]
    assert not path.exists()


def test_jellyfin_without_a_preview_says_none(video):
    rows = _run(video, [_jf_owner()])

    assert [r["status"] for r in rows] == ["none"]


def _offmedia(tmp_path, video, *, with_guid: bool = True):
    config = tmp_path / "jf-config"
    config.mkdir()
    cfg = _cfg(ServerType.JELLYFIN, "jf", width=320, save_with_media=False, jellyfin_config_folder=str(config))
    server = MagicMock()
    server.resolve_remote_path_to_item_id.return_value = GUID if with_guid else None
    return config, (cfg, server, [])


def test_jellyfin_off_media_sheet_folder_with_meta_is_deleted_and_guid_folder_goes(tmp_path, video):
    config, owner = _offmedia(tmp_path, video)
    sheet = JellyfinTrickplayAdapter(
        width=320, save_with_media=False, jellyfin_config_folder=str(config)
    ).offmedia_sheet_dir(GUID, width=320)
    _sheet(sheet)

    rows = _run(video, [owner])

    assert [r["status"] for r in rows] == ["deleted"]
    assert not sheet.parent.exists()
    assert sheet.parent.parent.is_dir()


def test_jellyfin_off_media_delete_uses_the_trickplay_folder_the_server_reports(tmp_path, video):
    config, owner = _offmedia(tmp_path, video)
    owner[1].offmedia_trickplay_root = "moved/trickplay"
    sheet = JellyfinTrickplayAdapter(
        width=320, save_with_media=False, jellyfin_config_folder=str(config)
    ).offmedia_sheet_dir(GUID, trickplay_root="moved/trickplay", width=320)
    _sheet(sheet)

    rows = _run(video, [owner])

    assert [r["status"] for r in rows] == ["deleted"]
    assert not sheet.exists()


def test_jellyfin_off_media_without_a_guid_says_none(tmp_path, video):
    _config, owner = _offmedia(tmp_path, video, with_guid=False)

    rows = _run(video, [owner])

    assert [r["status"] for r in rows] == ["none"]
    assert rows[0]["message"] == NOT_LISTED_NOTE.format(name="Jf")


def test_jellyfin_off_media_without_a_config_folder_says_how_to_set_it(video):
    rows = _run(video, [_jf_owner(save_with_media=False)])

    assert [r["status"] for r in rows] == ["none"]
    assert rows[0]["message"] == NO_JELLYFIN_FOLDER_NOTE


def test_jellyfin_off_media_without_meta_is_left(tmp_path, video):
    config, owner = _offmedia(tmp_path, video)
    sheet = JellyfinTrickplayAdapter(
        width=320, save_with_media=False, jellyfin_config_folder=str(config)
    ).offmedia_sheet_dir(GUID, width=320)
    _sheet(sheet, meta=False)

    rows = _run(video, [owner])

    assert [r["status"] for r in rows] == ["left"]
    assert sheet.exists()


@pytest.mark.parametrize(
    ("code", "text"),
    [
        (errno.EROFS, "the media folder is mounted read-only. Mount it read-write and try again."),
        (errno.EACCES, "this app isn't allowed to change the media folder."),
        (errno.EPERM, "this app isn't allowed to change the media folder."),
    ],
)
def test_a_failed_server_is_reported_and_the_others_still_run(video, plex_folder, monkeypatch, code, text):
    plex_path = _plex_bif(plex_folder)
    sidecar = EmbyBifAdapter.sidecar_path(video, width=320, frame_interval=10)
    write_bif(sidecar, frames=2)
    Path(str(sidecar) + ".meta").write_text("{}")
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self == sidecar:
            raise OSError(code, "nope", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    rows = _run(video, [_emby_owner(), _plex_owner(plex_folder, video_path=video)])

    assert [r["status"] for r in rows] == ["failed", "deleted"]
    assert rows[0]["message"] == f"Couldn't delete the preview on Emby: {text}"
    assert not plex_path.exists()
    assert sidecar.exists()


def test_a_read_only_plex_config_folder_names_it(video, plex_folder, monkeypatch):
    path = _plex_bif(plex_folder)
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self == path:
            raise OSError(errno.EROFS, "ro", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    rows = _run(video, [_plex_owner(plex_folder, video_path=video)])

    assert rows[0]["status"] == "failed"
    assert "the Plex config folder is mounted read-only" in rows[0]["message"]


def test_a_server_that_could_not_be_asked_is_failed_and_nothing_is_touched(video, monkeypatch):
    sidecar = EmbyBifAdapter.sidecar_path(video, width=320, frame_interval=10)
    write_bif(sidecar, frames=2)
    Path(str(sidecar) + ".meta").write_text("{}")
    owner = _emby_owner()
    monkeypatch.setattr(
        "media_preview_generator.inspector.previews.file_previews",
        lambda *a, **k: [{"error": "Couldn't reach Emby"}],
    )

    rows = _run(video, [owner])

    assert rows[0]["status"] == "failed"
    assert sidecar.exists()


def test_a_truncated_plex_bif_is_left_and_the_other_servers_still_run(video, plex_folder, frame_cache):
    path = PlexBundleAdapter.bundle_bif_path(plex_folder, HASH)
    path.parent.mkdir(parents=True)
    path.write_bytes(_plex_bif_bytes()[:14])
    sidecar = EmbyBifAdapter.sidecar_path(video, width=320, frame_interval=10)
    write_bif(sidecar, frames=2)
    Path(str(sidecar) + ".meta").write_text("{}")

    rows = _run(video, [_plex_owner(plex_folder, video_path=video), _emby_owner()])

    assert [r["status"] for r in rows] == ["left", "deleted"]
    assert path.exists() and not sidecar.exists()
    frame_cache.invalidate.assert_called_once_with(video)


def _plex_bif_bytes() -> bytes:
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        return _plex_bif(folder).read_bytes()


def test_a_plex_item_with_no_part_at_this_exact_path_deletes_nothing(video, plex_folder):
    first = "a1" + "1" * 38
    second = "b2" + "2" * 38
    paths = [_plex_bif(plex_folder, bundle_hash=first), _plex_bif(plex_folder, bundle_hash=second)]
    cfg, server, matches = _plex_owner(plex_folder)
    # The longest-suffix match (same file name) must not be taken for this file.
    server.get_bundle_metadata.return_value = [(first, "/other/one/Film.mkv"), (second, "/other/two/Film.mkv")]

    rows = _run(video, [(cfg, server, matches)])

    assert [r["status"] for r in rows] == ["none"]
    assert all(p.exists() for p in paths)
