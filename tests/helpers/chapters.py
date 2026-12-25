"""Setup shared by the chapter-thumbnail tests."""

import functools
import io
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from PIL import Image
from pymediainfo import MediaInfo

from media_preview_generator.output.plex_bundle import PlexBundleAdapter
from media_preview_generator.output.plex_hash import calculate_plex_hash, get_source_fingerprint
from media_preview_generator.processing import chapters
from media_preview_generator.servers import ServerRegistry
from media_preview_generator.servers.plex_chapters import Chapter, ChapterTarget

# A chapter thumbnail Plex made itself, by chapter number.
PLEX_THUMB = "media://8/abc.bundle/Contents/Chapters/chapter{}.jpg"


def chapter_config() -> SimpleNamespace:
    """The settings chapter extraction reads."""
    return SimpleNamespace(
        tonemap_algorithm="hable", ffmpeg_threads=2, thumbnail_quality=2, ffmpeg_path="ffmpeg", log_level="INFO"
    )


def chapter_plan(tmp_path: Path) -> chapters.ChapterPlan:
    """A queued plan of two chapters for a small file under ``tmp_path``."""
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"stable video bytes")
    target = ChapterTarget(
        1,
        2,
        3,
        calculate_plex_hash(source),
        str(source),
        source.stat().st_size,
        100,
        (Chapter(1, 0, 1000, "", 10, 20), Chapter(2, 1000, 2000, "", 11, 21)),
        "machine",
    )
    return chapters.ChapterPlan(
        MagicMock(),
        str(source),
        get_source_fingerprint(source),
        tmp_path / "Chapters",
        {"version": 1, "width": 1280, "quality": 4, "tonemap": "hable"},
        target,
        chapters.ChapterOutcome("queued", total=2),
    )


@functools.cache
def _jpeg_bytes(color: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (1280, 720), color).save(buffer, "JPEG")
    return buffer.getvalue()


def write_chapter_image(path, color: str = "red") -> None:
    """Write a full-size JPEG of one colour, as an extracted chapter frame is."""
    Path(path).write_bytes(_jpeg_bytes(color))


def fake_extraction(monkeypatch) -> tuple[MagicMock, MagicMock]:
    """Stand in for MediaInfo, the frame extraction and Plex's registration; returns ``(run, register)``."""
    monkeypatch.setattr(MediaInfo, "parse", lambda _path: object())
    run = MagicMock(side_effect=lambda _source, _start, path, *_args, **_kw: write_chapter_image(path))
    monkeypatch.setattr(chapters, "extract_chapter_frame", run)
    register = MagicMock()
    monkeypatch.setattr("media_preview_generator.servers.plex_chapters.register_chapters", register)
    return run, register


def with_thumbs(plan, *thumbs) -> None:
    """Give the plan's chapters the thumbnail addresses ``thumbs``, one each."""
    plan.target = replace(
        plan.target, chapters=tuple(replace(c, thumb_url=t) for c, t in zip(plan.target.chapters, thumbs, strict=True))
    )


def prepare_for(plan, config, monkeypatch, **kwargs) -> chapters.ChapterPlan:
    """Run ``prepare_chapters`` with Plex answering ``plan.target``."""
    plan.server.path_mappings = []
    monkeypatch.setattr(
        "media_preview_generator.servers.plex_chapters.resolve_chapter_target", lambda *_a, **_k: plan.target
    )
    plex_config = Path(plan.canonical_path).parent / "plex"
    return chapters.prepare_chapters(
        plan.server,
        SimpleNamespace(output={"plex_config_folder": str(plex_config)}),
        plan.canonical_path,
        config,
        **kwargs,
    )


def chapter_registry(plan, enabled: bool = True) -> ServerRegistry:
    """A registry with one Plex server, id ``plex``, that holds the plan's file."""
    return ServerRegistry.from_settings(
        [
            {
                "id": "plex",
                "type": "plex",
                "name": "Plex",
                "enabled": True,
                "url": "http://plex.invalid",
                "auth": {"token": "test"},
                "libraries": [
                    {
                        "id": "1",
                        "name": "Movies",
                        "remote_paths": [str(Path(plan.canonical_path).parent)],
                        "enabled": True,
                    }
                ],
                "output": {
                    "adapter": "plex_bundle",
                    "plex_config_folder": str(plan.folder.parent / "plex"),
                    "chapter_thumbnails": enabled,
                },
            }
        ]
    )


def existing_bif(plan, registry) -> Path:
    """Put a preview file where the ``plex`` server of ``registry`` keeps it, so only chapter work is left."""
    bif = PlexBundleAdapter.bundle_bif_path(
        registry.get_config("plex").output["plex_config_folder"], plan.target.bundle_hash
    )
    bif.parent.mkdir(parents=True)
    bif.write_bytes(b"existing BIF")
    return bif
