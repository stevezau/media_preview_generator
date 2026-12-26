"""Public Plex chapter gateway; the agent imports the lightweight shared backend directly."""

from ..markers.publishers.plex_chapters import (
    Chapter,
    ChapterTarget,
    chapter_capability,
    chapter_image_path,
    chapter_images_folder,
    chapter_manifest_path,
    chapter_url,
    is_our_chapter_url,
    register_chapters,
    resolve_chapter_target,
    verify_chapters,
)
from ..plex_db.errors import ChapterCode, ChapterError

__all__ = [
    "Chapter",
    "ChapterCode",
    "ChapterError",
    "ChapterTarget",
    "chapter_capability",
    "chapter_image_path",
    "chapter_images_folder",
    "chapter_manifest_path",
    "chapter_url",
    "is_our_chapter_url",
    "register_chapters",
    "resolve_chapter_target",
    "verify_chapters",
]
