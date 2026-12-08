"""Voice activity builds on the shared audio-job module and loudness's public names only."""

import ast
from pathlib import Path

VOICE = Path(__file__).resolve().parents[2] / "media_preview_generator" / "voice"


def test_voice_imports_no_private_names_from_loudness():
    private = []
    for path in sorted(VOICE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and "loudness" in (node.module or "").split("."):
                private += [f"{path.name}: {alias.name}" for alias in node.names if alias.name.startswith("_")]
    assert private == []
