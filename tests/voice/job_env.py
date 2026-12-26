"""One file in a Plex library and the voice activity job's seams around it."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from media_preview_generator.output.plex_hash import calculate_plex_hash
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.results_versions import registry
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.voice import job
from tests.voice.conftest import execute, query


def _cfg(server_id: str = "plex1") -> ServerConfig:
    return ServerConfig(
        id=server_id,
        type=ServerType.PLEX,
        name=f"Plex {server_id}",
        enabled=True,
        url="http://plex",
        auth={},
        libraries=[Library(id="1", name="Movies", remote_paths=("/data/movies",), enabled=True, kind="movie")],
        voice={"enabled": True, "library_ids": None},
    )


class Env:
    """One local file listed in a Plex library, a context with that Plex, and the analysis and bookkeeping seams."""

    def __init__(self, plex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.plex = plex
        self.path = tmp_path / "media" / "Film (2020).mkv"
        self.path.parent.mkdir()
        self.path.write_bytes(b"x" * 100)
        self.point_part_at(plex, self.path)
        self.cfgs = [_cfg()]
        plex.db.verify_parts = MagicMock()
        self.ctx = job.VoiceContext(registry=MagicMock(), ffmpeg="ffmpeg")
        self.add_server("plex1", plex.db)
        self.analysed: list[tuple[int, int]] = []
        self.lines: list[str] = []
        self.levels: dict[str, str] = {}
        self.failures: list[tuple] = []
        self.cleared: list[tuple] = []
        self.run_error: dict[int, Exception] = {}
        monkeypatch.setattr(job, "owners", lambda path, registry, server_id=None: list(self.cfgs))
        monkeypatch.setattr(job.analyze, "run", self._run)
        monkeypatch.setattr(job, "loudness_nice_level", lambda: 10)
        monkeypatch.setattr(job, "write_line", self._write_line)
        monkeypatch.setattr(job, "record_failure", lambda *args: self.failures.append(args))
        monkeypatch.setattr(job, "clear_failure", lambda *args: self.cleared.append(args))

    @staticmethod
    def point_part_at(plex, path: Path) -> None:
        execute(
            plex.lib,
            "UPDATE media_parts SET file = ?, hash = ?, size = ? WHERE id = 1",
            (str(path), calculate_plex_hash(str(path)), path.stat().st_size),
        )

    def add_server(self, server_id: str, db) -> None:
        self.ctx._dbs[server_id] = db
        self.ctx._ready[server_id] = ("", time.monotonic())

    def _write_line(self, text: str, level: str = "INFO") -> None:
        self.lines.append(text)
        self.levels[text] = level

    def _run(self, ffmpeg, path, index, n_seconds, *, on_progress=None, **kwargs):
        self.analysed.append((index, n_seconds))
        error = self.run_error.get(index)
        if error is not None:
            raise error
        if on_progress is not None:
            on_progress(n_seconds / 2)
        return [second in (2, 3, 4) for second in range(n_seconds)]

    @property
    def item(self) -> ProcessableItem:
        return ProcessableItem(canonical_path=str(self.path), server_id="", title="Film")

    def check(self):
        return job.check_item(self.item, ctx=self.ctx)

    def process(self, **kwargs):
        return job.process_item(self.item, ctx=self.ctx, **kwargs)

    def blobs(self) -> list[tuple]:
        return query(self.plex.blobs, "SELECT linked_id, blob FROM blobs")


@pytest.fixture(autouse=True)
def _own_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()


@pytest.fixture
def env(plex, tmp_path, monkeypatch) -> Env:
    # The redo tests count up from this version, whatever the app's own is by then.
    monkeypatch.setattr(registry, "VOICE_VERSION", 1)
    return Env(plex, tmp_path, monkeypatch)
