"""A job's cancel must not wait out a healthy-but-slow frames download (up to ARTIFACT_DEADLINE_S = 15 minutes)."""

from __future__ import annotations

import io
import tarfile
import time
from contextlib import AbstractContextManager

import pytest

from media_preview_generator.nodes import executor, protocol
from media_preview_generator.nodes.client import DownloadCancelledError, NodeAddress, NodeClient
from media_preview_generator.nodes.executor import NodeTaskCancelledError, Placement, placed_on, run_on_node
from media_preview_generator.nodes.registry import set_registry
from tests.nodes.executor_fakes import NODE_ID, NODE_NAME, FakeRegistry, ScriptedClient, finished
from tests.nodes.slow_answers import answering_late


def _tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo("00001.jpg")
        info.size = 4
        tf.addfile(info, io.BytesIO(b"abcd"))
    return buf.getvalue()


def slow_artifact_server() -> AbstractContextManager[str]:
    """Answers a 200 whose body is the tar, then zero padding (tar's end marker) sent 512 bytes every 0.05 s for 10 s:
    bytes keep coming, so the link is never stalled."""
    return answering_late(wait_s=0.0, pieces=[_tar(), *([b"\0" * 512] * 200)], gap_s=0.05)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(executor, "POLL_INTERVAL_S", 0.0)
    yield
    set_registry(None)


def test_cancel_during_a_slow_but_healthy_frames_download_ends_the_file_promptly(tmp_path):
    media = tmp_path / "S01E01.mkv"
    media.write_bytes(b"0123456789")
    cancelled = []
    with slow_artifact_server() as url:
        real = NodeClient(NodeAddress(url, "k"))
        client = ScriptedClient([finished(protocol.STATUS_DONE, result={})])

        def fetch(task_id, cancel_check=None):
            cancelled.append(True)  # the user cancels the job while the frames are downloading
            return real.fetch_artifact(task_id, cancel_check=cancel_check)

        client.fetch_artifact = fetch
        set_registry(FakeRegistry({NODE_ID: client}))
        started = time.monotonic()
        with pytest.raises(NodeTaskCancelledError):
            with placed_on(Placement(NODE_ID, NODE_NAME)):
                run_on_node(
                    protocol.OP_INTRO_FINGERPRINT, str(media), {"duration_ms": 1000},
                    gpu=None, cancel_check=lambda: bool(cancelled), artifact_to=str(tmp_path / "out"),
                )  # fmt: skip
        assert time.monotonic() - started < 4.0


def test_client_stops_a_flowing_download_when_the_cancel_check_turns_true():
    with slow_artifact_server() as url:
        started = time.monotonic()
        with pytest.raises(DownloadCancelledError):
            NodeClient(NodeAddress(url, "k")).fetch_artifact("t1", cancel_check=lambda: True)
        assert time.monotonic() - started < 2.0
