"""When this machine can't start what a fingerprint needs: ffmpeg, its progress pipe, the muxer check, the sweep's
thread. None of it is the file's fault, and none of it may be recorded against the file."""

from __future__ import annotations

import errno
import os
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.markers import pipeline_context
from media_preview_generator.markers.audio import fingerprint, season
from media_preview_generator.markers.models import FileIdentity, Source
from media_preview_generator.markers.progress import StepProgress
from media_preview_generator.servers.base import ServerType
from tests.markers.audio.helpers import DUR, SEASON_RAW, Audio, fake_points, season_spec
from tests.markers.pipeline_helpers import _ctx, _registry

NO_MEMORY = OSError(errno.ENOMEM, "Cannot allocate memory")
NO_DESCRIPTORS = OSError(errno.EMFILE, "Too many open files")


@pytest.fixture
def episodes(tmp_path):
    folder = tmp_path / "media" / "tv" / "Show (2020) {tvdb-1}" / "Season 01"
    folder.mkdir(parents=True)
    paths = []
    for e in (1, 2, 3):
        path = folder / f"Show (2020) - S01E{e:02d}.mkv"
        path.write_bytes(b"x" * (100 + e))
        paths.append(str(path))
    return paths


@pytest.fixture
def pipe_ends(monkeypatch):
    """Both ends of every pipe opened during the test."""
    opened: list[int] = []
    real_pipe = os.pipe

    def pipe():
        ends = real_pipe()
        opened.extend(ends)
        return ends

    monkeypatch.setattr(fingerprint.os, "pipe", pipe)
    return opened


def _identity(path: str) -> FileIdentity:
    st = os.stat(path)
    return FileIdentity(path, st.st_size, st.st_mtime_ns)


def _progress(total_s, clock):
    return StepProgress(MagicMock(), total_s=total_s, clock=clock)


class TestComputeFingerprint:
    @pytest.mark.parametrize("progress", [None, _progress], ids=["no-progress", "progress"])
    def test_an_ffmpeg_that_cant_start_is_a_start_error_naming_the_file_and_the_reason(self, pipe_ends, progress):
        with (
            patch.object(fingerprint.subprocess, "Popen", side_effect=NO_MEMORY),
            pytest.raises(fingerprint.FingerprintStartError, match=r"a\.mkv.*Cannot allocate memory") as raised,
        ):
            fingerprint.compute_fingerprint("/m/a.mkv", DUR, ffmpeg="ffmpeg", progress=progress)
        assert raised.value.__cause__ is NO_MEMORY
        assert len(pipe_ends) == (0 if progress is None else 2)
        for fd in pipe_ends:
            with pytest.raises(OSError, match="Bad file descriptor"):
                os.fstat(fd)

    def test_a_progress_pipe_that_cant_open_is_a_start_error_and_starts_no_ffmpeg(self):
        with (
            patch.object(fingerprint.os, "pipe", side_effect=NO_DESCRIPTORS),
            patch.object(fingerprint.subprocess, "Popen") as popen,
            pytest.raises(fingerprint.FingerprintStartError, match=r"a\.mkv.*Too many open files"),
        ):
            fingerprint.compute_fingerprint("/m/a.mkv", DUR, ffmpeg="ffmpeg", progress=_progress)
        popen.assert_not_called()


class TestNothingIsRecordedAgainstTheFile:
    def test_ensure_fingerprint_doesnt_report_a_failure_of_the_file(self, store, episodes):
        rec = store.upsert_file(_identity(episodes[0]), duration_ms=DUR, season_key=None, is_movie=False)
        on_failure = MagicMock()
        with (
            patch.object(fingerprint.subprocess, "Popen", side_effect=NO_MEMORY),
            pytest.raises(fingerprint.FingerprintStartError),
        ):
            fingerprint.ensure_fingerprint(store, rec, ffmpeg="ffmpeg", on_failure=on_failure)
        on_failure.assert_not_called()

    @pytest.mark.parametrize("failing", [0, 1], ids=["own-file", "sibling"])
    def test_the_season_step_gives_no_answer_this_time_and_blames_no_file(self, store, episodes, failing):
        rec = store.upsert_file(_identity(episodes[0]), duration_ms=DUR, season_key=None, is_movie=False)
        ctx = _ctx(store, _registry(episodes[0], ServerType.PLEX), detectors=(season_spec(),), settings_raw=SEASON_RAW)
        computed: list[str] = []
        real_compute = fingerprint.compute_fingerprint

        def compute(path, duration_ms, **kwargs):
            computed.append(path)
            if path != episodes[failing]:
                return fake_points(path)
            with patch.object(fingerprint.subprocess, "Popen", side_effect=NO_MEMORY):
                return real_compute(path, duration_ms, **kwargs)

        with (
            Audio(),
            patch.object(fingerprint, "compute_fingerprint", side_effect=compute),
            pytest.raises(pipeline_context.DetectorUnavailableError, match="Cannot allocate memory") as raised,
        ):
            season.detect_season_audio(rec, ctx=ctx)
        assert raised.value.this_file is False
        assert computed == episodes[: failing + 1]  # the next sibling would meet the same machine: not tried
        assert store.get_detector_failure(rec.id, Source.SEASON_AUDIO) is None
        assert store.member_fingerprint_failed_at(_identity(episodes[failing])) is None


def test_the_status_names_the_wait_the_muxer_check_uses(monkeypatch):
    monkeypatch.setattr(fingerprint, "CHROMAPRINT_RETRY_S", 1_800.0)
    monkeypatch.setattr(fingerprint, "_ffmpeg_candidates", lambda _configured: ["ffmpeg"])
    monkeypatch.setattr(fingerprint, "muxer_state", lambda _ffmpeg: fingerprint.ChromaprintState.UNKNOWN)
    found, reason = fingerprint.chromaprint_status(None)
    assert found is None
    assert reason == "ffmpeg didn't answer the check for the chromaprint muxer; it is checked again in 30 minutes"


def test_a_sweep_thread_that_cant_start_is_logged_and_frees_the_next_sweep(monkeypatch, loguru_caplog):
    monkeypatch.setattr(fingerprint, "_sweep_started_at", None)
    with patch.object(fingerprint.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
        assert fingerprint.start_fingerprint_sweep(MagicMock()) is False
    assert "Couldn't start clearing old audio fingerprints: can't start new thread" in loguru_caplog.text
    assert fingerprint._SWEEP_LOCK.locked() is False
