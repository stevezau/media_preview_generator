"""Fixtures shared by the loudness tests: the Flask app for the API tests and the retry-lifecycle harness."""

import io
import json
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree as ET

import pytest

from media_preview_generator.loudness import job
from media_preview_generator.loudness.plex_db import LocalPlexDb
from media_preview_generator.markers.publishers import plex_db as shared_db
from media_preview_generator.markers.publishers.plex_db import plex_db_path
from media_preview_generator.output.plex_hash import calculate_plex_hash
from media_preview_generator.web.jobs import Job
from tests.audio_jobs import lifecycle as audio_lifecycle
from tests.audio_jobs.lifecycle import AudioLifecycle, lifecycle_env, wire_audio_job
from tests.loudness.helpers import BEFORE, FIELDS, FILE, FIX, PLEX_ITEM_TRIGGERS, _cfg
from tests.markers.conftest import app, client  # noqa: F401 - fixtures


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = Path(plex_db_path(str(tmp_path / "Plex Media Server")))
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    conn.executescript("BEGIN;\n" + (FIX / "plex_schema_1_43.sql").read_text() + PLEX_ITEM_TRIGGERS + "\nCOMMIT;")
    conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (1, 4, 'Ep')")
    conn.execute("INSERT INTO media_items (id, metadata_item_id, duration) VALUES (1, 1, 424000)")
    conn.execute("INSERT INTO media_parts (id, media_item_id, file) VALUES (1, 1, ?)", (FILE,))
    streams = [(10, 1, 0, "h264", None), (11, 2, 1, "aac", BEFORE), (12, 2, 2, "aac", None)]
    conn.executemany(
        'INSERT INTO media_streams (id, stream_type_id, "index", codec, extra_data, media_part_id, media_item_id) '
        "VALUES (?, ?, ?, ?, ?, 1, 1)",
        streams,
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    return LocalPlexDb(lambda: str(path))


@pytest.fixture
def media(tmp_path, monkeypatch):
    """The fixture DB's file exists on disk (under its own path via a mapping)."""
    local = tmp_path / "media" / "Puffin Rock S01E34.mp4"
    local.parent.mkdir()
    local.write_bytes(b"x")
    return str(local)


@pytest.fixture
def ctx(db, media):
    conn = sqlite3.connect(db._path())
    conn.execute(
        "UPDATE media_parts SET hash = ?, size = ? WHERE id = 1",
        (calculate_plex_hash(media), Path(media).stat().st_size),
    )
    conn.commit()
    conn.close()
    cfg = _cfg(media)
    c = job.LoudnessContext(registry=MagicMock(), ffmpeg="ffmpeg")
    c._dbs[cfg.id], c._ready[cfg.id] = db, ("", time.monotonic())
    # No test may start FFmpeg: one that doesn't say what a measurement returns fails on either path.
    with (
        patch.object(job, "owners", return_value=[cfg]),
        patch.object(job.analyze, "run_many", side_effect=AssertionError("unexpected batch measurement")),
        patch.object(job.analyze, "run", side_effect=AssertionError("unexpected single measurement")),
    ):
        yield c


_REAL_POPEN = subprocess.Popen


@dataclass(kw_only=True)
class Lifecycle(AudioLifecycle):
    """Temporary Plex storage; only the Plex/FFmpeg external boundaries are simulated."""

    kind: ClassVar[str] = "loudness"
    library_name: ClassVar[str] = "Loudness lifecycle"

    database: Path
    identity_unavailable: bool = False
    verified_paths: set[str] = field(default_factory=set)
    corrupt: set[tuple[str, int]] = field(default_factory=set)
    interrupt_publication: set[tuple[str, int]] = field(default_factory=set)

    def run_job(self, job_id: str) -> None:
        job.run_loudness_job(job_id)

    def add_file(self, name: str, *, tracks: int = 1) -> str:
        path = self.media / name
        path.write_bytes(name.encode())
        with sqlite3.connect(self.database) as conn:
            item_id = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM metadata_items").fetchone()[0]
            conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (?, 1, ?)", (item_id, name))
            conn.execute(
                "INSERT INTO media_items (id, metadata_item_id, duration) VALUES (?, ?, 1000)", (item_id, item_id)
            )
            conn.execute(
                "INSERT INTO media_parts (id, media_item_id, file, hash, size) VALUES (?, ?, ?, ?, ?)",
                (item_id, item_id, str(path), calculate_plex_hash(path), path.stat().st_size),
            )
            for index in range(1, tracks + 1):
                conn.execute(
                    'INSERT INTO media_streams (id, media_part_id, media_item_id, stream_type_id, "index", codec) '
                    "VALUES (?, ?, ?, 2, ?, 'aac')",
                    (item_id * 10 + index, item_id, item_id, index),
                )
        return str(path)

    def query(self, path: str) -> ET.Element:
        if path == "/identity":
            if self.identity_unavailable:
                raise ConnectionError("Plex temporarily unavailable")
            return ET.Element("MediaContainer", machineIdentifier="lifecycle-plex", version="1.43.4.10903-test")
        item_id = int(path.rsplit("/", 1)[1])
        root = ET.Element("MediaContainer")
        with sqlite3.connect(self.database) as conn:
            for part_id, filename in conn.execute(
                "SELECT mp.id, mp.file FROM media_parts mp JOIN media_items mi ON mp.media_item_id=mi.id "
                "WHERE mi.metadata_item_id=?",
                (item_id,),
            ):
                part = ET.SubElement(root, "Part", id=str(part_id), file=filename)
                for stream_id, index, extra in conn.execute(
                    'SELECT id, "index", extra_data FROM media_streams WHERE media_part_id=?', (part_id,)
                ):
                    attrs = {"id": str(stream_id), "index": str(index), "streamType": "2"}
                    if self.api_ready or filename in self.verified_paths:
                        attrs.update(
                            {
                                key[3:]: value
                                for key, value in shared_db.decode_extra_data(extra)[0].items()
                                if key.startswith("ln:")
                            }
                        )
                        attrs["canNormalizeLoudness"] = "1"
                    ET.SubElement(part, "Stream", **attrs)
        return root

    def popen(self, command: list[str], **kwargs: object):
        # Patching Popen reaches the whole process: what isn't the analysis (the app in Docker asks ``setpriv``
        # whether it can be used) really runs.
        if "-i" not in command:
            return _REAL_POPEN(command, **kwargs)
        source = command[command.index("-i") + 1]
        indices = [int(command[index + 1].split(":")[1]) for index, arg in enumerate(command) if arg == "-map"]
        targets = [(source, index) for index in indices]
        self.analyses.extend(targets)
        if any(target in self.interrupt_publication for target in targets):
            self.identity_unavailable = True
        report = {
            "input_i": FIELDS["ln:loudness"],
            "input_tp": FIELDS["ln:peak"],
            "input_lra": FIELDS["ln:lra"],
            "input_thresh": FIELDS["ln:threshold"],
            "target_offset": FIELDS["ln:gainOffset"],
        }
        stderr = "\n".join(
            f"[loudnorm@track{index} @ 0x1234] {json.dumps(report)}" if len(indices) > 1 else json.dumps(report)
            for index in indices
        )
        return SimpleNamespace(
            returncode=1 if any(target in self.corrupt for target in targets) else 0,
            stdout=io.BytesIO(b""),
            stderr=io.BytesIO(stderr.encode()),
            wait=lambda **kw: 0,
        )

    def rows(self, parent: Job) -> dict[str, dict]:
        return {row["file"]: row for row in self.manager.get_file_results(parent.id, dedup_by_path=True)}


@pytest.fixture
def lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    folder = tmp_path / "Plex Media Server"
    database = Path(shared_db.plex_db_path(str(folder)))
    database.parent.mkdir(parents=True)
    (folder / "Preferences.xml").write_text('<Preferences ProcessedMachineIdentifier="lifecycle-plex"/>')
    with sqlite3.connect(database) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript((FIX / "plex_schema_1_43.sql").read_text() + PLEX_ITEM_TRIGGERS)
    with lifecycle_env(Lifecycle, tmp_path, monkeypatch, database=database) as env:
        settings = wire_audio_job(
            env,
            monkeypatch,
            job,
            SimpleNamespace(_connect=lambda: SimpleNamespace(query=env.query)),
            output={"plex_config_folder": str(folder)},
            loudness={"enabled": True, "library_ids": None},
        )
        monkeypatch.setattr(job, "get_settings_manager", lambda: settings)
        monkeypatch.setattr(shared_db, "shm_lock_held_elsewhere", lambda *args, **kwargs: True)
        monkeypatch.setattr(job.analyze.subprocess, "Popen", env.popen)
        yield env


crash_keeps_ledger = audio_lifecycle.crash_keeps_ledger
