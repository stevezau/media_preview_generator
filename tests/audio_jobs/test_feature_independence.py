"""Loudness and voice activity share a base (``audio_jobs``, ``plex_db``) and never import each other."""

import ast
from pathlib import Path

import pytest

import media_preview_generator

PACKAGE = Path(media_preview_generator.__file__).parent


def _imported_modules(path: Path) -> set[str]:
    """Every module a file imports, at module scope or inside a function, as dotted names inside the package."""
    parts = path.relative_to(PACKAGE).with_suffix("").parts
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.level:
            base = parts[: len(parts) - node.level]
            module = ".".join([*base, *(node.module.split(".") if node.module else [])])
            found.add(module)
            found.update(f"{module}.{alias.name}".lstrip(".") for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.removeprefix("media_preview_generator."))
            found.update(f"{node.module}.{a.name}".removeprefix("media_preview_generator.") for a in node.names)
        elif isinstance(node, ast.Import):
            found.update(alias.name.removeprefix("media_preview_generator.") for alias in node.names)
    return found


@pytest.mark.parametrize(
    ("folder", "forbidden"),
    [("voice", ("loudness",)), ("loudness", ("voice",)), ("audio_jobs", ("loudness", "voice"))],
)
def test_the_folder_imports_neither_other_feature(folder, forbidden):
    offenders = sorted(
        f"{path.name}: {module}"
        for path in (PACKAGE / folder).glob("*.py")
        for module in _imported_modules(path)
        if module.split(".")[0] in forbidden
    )
    assert offenders == []
