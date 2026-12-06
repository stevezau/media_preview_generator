"""Shared helpers for the Python Claude Code hooks in this directory (stdlib only, Python 3.9+)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

MAX_OUTPUT_LINES = 40


def read_payload() -> dict:
    """The hook JSON from stdin; an empty dict when it is missing or malformed (hooks fail open)."""
    try:
        payload = json.load(sys.stdin)
    except (ValueError, OSError):
        return {}
    return payload if isinstance(payload, dict) else {}


def repo_root() -> Path:
    """`$CLAUDE_PROJECT_DIR`, else the git toplevel, else the current directory."""
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return Path(env).resolve()
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return Path.cwd().resolve()
    return Path(top).resolve()


def relative_to_repo(path: str, repo: Path) -> Path | None:
    """`path` relative to the repo, or None when it lies outside it."""
    try:
        return Path(path).resolve().relative_to(repo)
    except (ValueError, OSError):
        return None


def find_ruff(repo: Path) -> str | None:
    """ruff on PATH, else the repo's virtualenv; None when neither exists."""
    found = shutil.which("ruff")
    if found:
        return found
    venv_ruff = repo / ".venv" / "bin" / "ruff"
    return str(venv_ruff) if venv_ruff.exists() else None


def trim(text: str, limit: int = MAX_OUTPUT_LINES) -> str:
    """The first `limit` lines of `text`, with a note when lines were cut."""
    lines = text.strip().splitlines()
    if len(lines) <= limit:
        return "\n".join(lines)
    return "\n".join([*lines[:limit], f"... ({len(lines) - limit} more lines)"])
