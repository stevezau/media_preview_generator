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


def trim(text: str, limit: int = MAX_OUTPUT_LINES, keep_end: bool = False) -> str:
    """The first `limit` lines of `text`, or the last ones with `keep_end`, with a note when lines were cut."""
    lines = text.strip().splitlines()
    cut = len(lines) - limit
    if cut <= 0:
        return "\n".join(lines)
    if keep_end:
        return "\n".join([f"... ({cut} earlier lines)", *lines[cut:]])
    return "\n".join([*lines[:limit], f"... ({cut} more lines)"])


def ancestors(pid: int) -> set[int]:
    chain = set()
    while pid > 1:
        chain.add(pid)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            pid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return chain


def other_pytest_running(repo: Path) -> int | None:
    """The pid of a pytest controller running inside the repo and not above this process, else None."""
    try:
        listing = subprocess.run(["pgrep", "-af", "[p]ytest"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    mine = ancestors(os.getpid())
    for row in listing.splitlines():
        pid_text, _, args = row.partition(" ")
        if not pid_text.isdigit() or int(pid_text) in mine or "execnet" in args:
            continue
        # Only a Python process is a test run; a CLI or shell loop can name pytest in its argv without running it.
        try:
            if not Path(f"/proc/{pid_text}/comm").read_text().startswith(("python", "pytest")):
                continue
        except OSError:
            continue
        try:
            cwd = Path(f"/proc/{pid_text}/cwd").resolve()
        except OSError:
            continue
        if cwd == repo or repo in cwd.parents:
            return int(pid_text)
    return None
