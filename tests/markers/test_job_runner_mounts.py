"""A webhook's Intro & Credits, loudness and voice jobs find a file on every server, under each server's own path."""

import dataclasses
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers import job_runner
from media_preview_generator.servers.base import Library, ServerType
from tests.markers.fakes import FakeRegistry, list_marker_files, server_config


@pytest.fixture
def mounts(tmp_path):
    """One movie seen by Plex under ``plex/`` and by Emby under ``emby/``; the webhook says ``/data``."""
    for name in ("plex", "emby"):
        (tmp_path / name / "Movies").mkdir(parents=True)
        (tmp_path / name / "Movies" / "X.mkv").write_bytes(b"x")

    def server(server_id, server_type, name):
        config = server_config(
            server_id,
            server_type,
            libraries=[Library("1", "Movies", (str(tmp_path / name / "Movies"),), enabled=True)],
        )
        mapping = {
            "remote_prefix": str(tmp_path / name),
            "local_prefix": str(tmp_path / name),
            "webhook_prefixes": ["/data"],
        }
        return dataclasses.replace(config, path_mappings=[mapping])

    registry = FakeRegistry(
        {"plex-1": server("plex-1", ServerType.PLEX, "plex"), "emby-1": server("emby-1", ServerType.EMBY, "emby")}
    )
    return registry, str(tmp_path / "plex" / "Movies" / "X.mkv"), str(tmp_path / "emby" / "Movies" / "X.mkv")


CONFIG = {
    "file_paths": ["/data/Movies/X.mkv"],
    "webhook_item_id_hints": {"/data/Movies/X.mkv": {"plex-1": "42", "emby-1": "e7"}},
}


def test_each_server_gets_the_file_under_its_own_path(mounts):
    registry, plex_path, emby_path = mounts

    items, _warnings, sent = list_marker_files(CONFIG, registry=registry)

    assert {i.canonical_path: i.item_id_by_server for i in items} == {
        plex_path: {"plex-1": "42", "emby-1": "e7"},
        emby_path: {"emby-1": "e7"},
    }
    assert sent == {plex_path: "/data/Movies/X.mkv"}


@pytest.mark.parametrize("pin", ["plex-1", "emby-1"])
def test_a_pinned_job_takes_the_pinned_servers_path(mounts, pin):
    registry, plex_path, emby_path = mounts

    items, _warnings, sent = list_marker_files({**CONFIG, "server_id": pin}, registry=registry)

    expected = plex_path if pin == "plex-1" else emby_path
    assert [i.canonical_path for i in items] == [expected]
    assert sent == {expected: "/data/Movies/X.mkv"}


def test_the_retry_of_the_second_path_keeps_its_item_id(mounts):
    registry, _plex_path, emby_path = mounts
    items, _warnings, sent = list_marker_files(CONFIG, registry=registry)

    cfg = job_runner._with_merged_sender_hints(CONFIG, items, sent)

    assert cfg["webhook_item_id_hints"][emby_path] == {"emby-1": "e7"}


@pytest.mark.parametrize("waiting", ["plex", "emby"])
def test_a_retry_leaves_out_the_other_path_that_already_finished(mounts, waiting):
    registry, plex_path, emby_path = mounts
    waits = plex_path if waiting == "plex" else emby_path
    sent = "/data/Movies/X.mkv" if waiting == "plex" else emby_path
    cfg = {"file_paths": [sent], "parent_job_id": "head", job_runner.RETRY_HEAD_PATHS: {sent: waits}}
    jm = MagicMock()
    jm.get_file_results.return_value = [{"file": plex_path}, {"file": emby_path}]
    state = SimpleNamespace(cfg=cfg)

    items, _warnings, _sent, _listing = job_runner._list_files(
        jm=jm,
        job_id="retry",
        state=state,
        ctx=MagicMock(),
        registry=registry,
        checkpoint=None,
        saved={},
        cancel_check=lambda: False,
        progress_callback=lambda *args: None,
    )

    assert [item.canonical_path for item in items] == [waits]
    jm.get_file_results.assert_called_once_with("head")
