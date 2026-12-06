#!/usr/bin/env python3
"""PostToolUse (Edit|Write|MultiEdit): format and lint the Python file Claude just edited.

Unused imports and variables (F401, F841) are neither removed nor reported here: an agent often adds an
import one edit before the code that uses it. The Stop gate's full ruff check catches what is still unused at
the end. RUF100 is skipped too: with F401 ignored, it would call every `# noqa: F401` unused and delete it.
Other remaining lint errors go to stderr with exit 2, which Claude sees.
Without ruff, or for anything that is not a .py file in the repo, the hook does nothing.
"""

from __future__ import annotations

import subprocess
import sys

from _hooklib import find_ruff, read_payload, relative_to_repo, repo_root, trim


def main() -> int:
    payload = read_payload()
    file_path = (payload.get("tool_input") or {}).get("file_path")
    if not isinstance(file_path, str) or not file_path.endswith(".py"):
        return 0
    repo = repo_root()
    if relative_to_repo(file_path, repo) is None:
        return 0
    ruff = find_ruff(repo)
    if ruff is None:
        return 0

    try:
        subprocess.run([ruff, "format", file_path], cwd=repo, capture_output=True, text=True, timeout=60)
        check = subprocess.run(
            [ruff, "check", "--fix", "--extend-ignore", "F401,F841,RUF100", file_path],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if check.returncode == 0:
        return 0
    print(trim(check.stdout + check.stderr), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
