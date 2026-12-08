#!/usr/bin/env python3
"""PreToolUse (Edit, Write, MultiEdit, NotebookEdit): the main session doesn't write product code.

deliver-issue has the implementer write the code, so a main-session edit under `media_preview_generator/`,
`tests/`, `nodes/`, `emby-plugin/` or `jellyfin-plugin/` (of the file's own repository, so a worktree counts) is
denied (exit 2, one line on stderr). A call from a subagent is allowed: Claude Code puts a non-empty `agent_id` in
the hook input inside one. Allowed: everything outside the product folders (docs, `.claude/`, `.agents/`,
`.github/`, `scripts/`, root files), `.md` files anywhere, and paths outside any repository.

It applies wherever settings.json loads, including the @claude workflow on GitHub. It is a speed bump, not a
boundary: a Bash `sed -i` gets past it. The stop gate and `ai-review` still require the reviewers, whoever wrote
the code.

It does nothing unless MPG_REQUIRE_IMPLEMENTER is "1" (set in .claude/settings.json). To turn it off, set
{"env": {"MPG_REQUIRE_IMPLEMENTER": "0"}} in .claude/settings.local.json (gitignored). A missing or odd payload
fails open.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from _hooklib import read_payload

PRODUCT_FOLDERS = ("media_preview_generator", "tests", "nodes", "emby-plugin", "jellyfin-plugin")


def target_path(tool_input: object) -> str | None:
    """The file an edit tool will change: `file_path`, or `notebook_path` for a notebook."""
    if not isinstance(tool_input, dict):
        return None
    for key in ("file_path", "notebook_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def repo_of(path: Path) -> Path | None:
    """The nearest folder above `path` holding a `.git` (a directory, or a file in a worktree); None if none."""
    for folder in path.parents:
        if (folder / ".git").exists():
            return folder
    return None


def main() -> int:
    if os.environ.get("MPG_REQUIRE_IMPLEMENTER") != "1":
        return 0
    payload = read_payload()
    if payload.get("agent_id"):
        return 0
    path = target_path(payload.get("tool_input"))
    if path is None:
        return 0
    try:
        resolved = Path(path).resolve()
    except OSError:
        return 0
    if resolved.suffix == ".md":
        return 0
    top = repo_of(resolved)
    if top is None:
        return 0
    relative = resolved.relative_to(top)
    if not (relative.parts and relative.parts[0] in PRODUCT_FOLDERS):
        return 0
    print(
        "The main session doesn't write product code: dispatch the implementer (deliver-issue, stage 4).",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
