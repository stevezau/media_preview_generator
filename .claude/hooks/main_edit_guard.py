#!/usr/bin/env python3
"""PreToolUse (Edit, Write, MultiEdit, NotebookEdit): the main session doesn't write product code.

deliver-issue has the implementer write the code, so a main-session edit under `media_preview_generator/`,
`tests/`, `nodes/`, `emby-plugin/` or `jellyfin-plugin/` is denied (exit 2, one line on stderr). A call from a
subagent is allowed: Claude Code puts a non-empty `agent_id` in the hook input inside one. Docs, `.claude/`,
`.agents/`, `scripts/` and paths outside the repo are allowed.

This is a speed bump, not a boundary: a Bash `sed -i` gets past it. The stop gate and `ai-review` still require
the reviewers, whoever wrote the code.

It does nothing unless MPG_REQUIRE_IMPLEMENTER is "1" (set in .claude/settings.json). To turn it off, set
{"env": {"MPG_REQUIRE_IMPLEMENTER": "0"}} in .claude/settings.local.json (gitignored). A missing or odd payload
fails open.
"""

from __future__ import annotations

import os
import sys

from _hooklib import read_payload, relative_to_repo, repo_root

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


def main() -> int:
    if os.environ.get("MPG_REQUIRE_IMPLEMENTER") != "1":
        return 0
    payload = read_payload()
    if payload.get("agent_id"):
        return 0
    path = target_path(payload.get("tool_input"))
    if path is None:
        return 0
    relative = relative_to_repo(path, repo_root())
    if relative is None or relative.parts[:1] not in {(folder,) for folder in PRODUCT_FOLDERS}:
        return 0
    print(
        "The main session doesn't write product code: dispatch the implementer (deliver-issue, stage 4).",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
