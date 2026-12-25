"""The checks that lift a node's access pause (``quick_access_check``, ``files_visible``) when something breaks: a
stalled mount in this app, and an error that isn't the node's."""

from __future__ import annotations

import os
import threading
import time

import pytest

from media_preview_generator.nodes import mappings as nm
from media_preview_generator.nodes.client import NodeUnreachableError
from media_preview_generator.nodes.protocol import PathMapping

ROWS = [PathMapping("/", "/m")]


class _Client:
    """Answers every access check with ``error`` raised, or every file visible."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.asked: list[list[dict]] = []

    def access_check(self, mappings: list[PathMapping], files: list[dict]) -> dict:
        self.asked.append(files)
        if self.error is not None:
            raise self.error
        return {"results": [{"path": f["path"], "ok": True} for f in files]}


@pytest.fixture
def video(tmp_path):
    path = tmp_path / "media" / "Movies" / "a.mkv"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x")
    return path


@pytest.fixture
def servers(tmp_path):
    return [
        {
            "id": "p1",
            "type": "plex",
            "name": "Home",
            "enabled": True,
            "url": "http://p:32400",
            "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/plexmedia/Movies"]}],
            "path_mappings": [{"remote_prefix": "/plexmedia", "local_prefix": str(tmp_path / "media")}],
        }
    ]


class TestAFileOnAStalledMount:
    """``os.stat`` on a stalled network mount blocks in the kernel, where it held the node's health check for good."""

    def test_fails_the_check_within_the_budget_and_the_node_isnt_asked(self, video, monkeypatch):
        stalled = video.with_name("stalled.mkv")
        release = threading.Event()
        real_stat = os.stat

        def stat(path, *args, **kwargs):
            if path == str(stalled):
                release.wait(10)  # stands in for a stat stuck on a dead NFS server
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(nm.os, "stat", stat)
        monkeypatch.setattr(nm, "SAMPLE_BUDGET_S", 0.3)
        client = _Client()
        started = time.monotonic()
        try:
            visible = nm.files_visible(client, ROWS, [str(video), str(stalled)])
            took = time.monotonic() - started
        finally:
            release.set()

        assert visible is False
        assert took < 5
        assert client.asked == []


class TestWhatFailsTheQuickCheck:
    """Only a node that can't be asked reads as "still can't see the files": a bug read the same way kept the node
    paused at every re-check, with one debug line to show for it."""

    def test_a_node_that_cant_be_asked_does(self, video, servers):
        gone = _Client(NodeUnreachableError("http://n didn't answer"))

        assert nm.quick_access_check(gone, ROWS, servers) is False
        assert [[f["path"] for f in files] for files in gone.asked] == [[str(video)]]

    def test_any_other_error_reaches_the_caller(self, video, servers):
        broken = _Client(TypeError("unexpected answer"))

        with pytest.raises(TypeError, match="unexpected answer"):
            nm.quick_access_check(broken, ROWS, servers)
