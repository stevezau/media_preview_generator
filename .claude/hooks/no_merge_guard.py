#!/usr/bin/env python3
"""PreToolUse (Bash): refuse a command that merges a pull request or pushes to a protected branch.

This is a speed bump, not a security boundary. A determined command (an alias, a script file, a different binary)
gets past it, and it is deliberately over-broad on strings: it searches the whole command text, so
`echo "git push origin main" > notes.txt` is denied too. The boundary is server side: the repository ruleset and
the required `ai-review` check.

Denied (exit 2, one line on stderr): `gh pr merge`; `gh api` on a path ending in /merge or /merges; the text
`ai-review-override` (applying that label is the owner's call); `git push` that forces, mirrors, pushes all
branches, names a protected branch (dev, main, master) as the destination, or names no branch while the current
branch is protected. Everything else exits 0. A missing or odd payload fails open.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from _hooklib import read_payload

PROTECTED = {"dev", "main", "master"}
FORCE_FLAGS = {"-f", "--force", "--force-if-includes", "--mirror", "--all"}
VALUE_OPTIONS = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
GH_PR_MERGE = re.compile(r"\bgh\s+pr\s+merge\b")
GH_API_MERGE = re.compile(r"\bgh\s+api\b[^\n]*?/merges?(?![\w/.-])")
# `git`, `/usr/bin/git` or `\git`, then global options (`-C dir`, `-c k=v`, `--no-pager`, `-P`, `--git-dir=x`), then
# `push` and its arguments up to a command separator, closing parenthesis, backtick or quote.
GIT_PUSH = re.compile(r"(?<![\w.-])(?:[\w./-]*/)?git((?:\s+(?:-C\s+\S+|-c\s+\S+|-\S+))*)\s+push\b([^;&|\n)`\"']*)")
GIT_DIR_OPTION = re.compile(r"-C\s+(\S+)")


def destination(refspec: str) -> str:
    """The branch a refspec pushes to: the part after `:`, without `+` or `refs/heads/`."""
    dest = refspec.rpartition(":")[2].removeprefix("+")
    return dest.removeprefix("refs/heads/")


def current_branch(directory: str) -> str | None:
    """The checked-out branch in `directory`, or None when git can't say."""
    try:
        done = subprocess.run(
            ["git", "-C", directory, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def push_problem(global_options: str, arguments: str, cwd: str) -> str | None:
    """Why this `git push` is refused, or None when it is allowed."""
    positionals: list[str] = []
    tags_only = False
    args = iter(arguments.split())
    for arg in args:
        if arg in FORCE_FLAGS or arg.startswith("--force-with-lease"):
            return "a force push"
        if re.fullmatch(r"-[A-Za-z]+", arg) and "f" in arg:
            return "a force push"
        if arg == "--tags":
            tags_only = True
        elif arg in VALUE_OPTIONS:
            next(args, None)
        elif arg.startswith("-"):
            continue
        else:
            positionals.append(arg)
    refspecs = positionals[1:]
    directory = cwd
    if given := GIT_DIR_OPTION.findall(global_options):
        directory = given[-1]
    for refspec in refspecs:
        if refspec.startswith("+"):
            return "a force push"
        dest = destination(refspec)
        if dest == "HEAD":
            dest = current_branch(directory) or ""
        if dest in PROTECTED:
            return f"a push to {dest}"
    if not refspecs and not tags_only:
        branch = current_branch(directory)
        if branch in PROTECTED:
            return f"a push of {branch}"
    return None


def blocked(command: str, cwd: str) -> str | None:
    """What this command would do that the owner reserves, or None."""
    if GH_PR_MERGE.search(command):
        return "gh pr merge"
    if GH_API_MERGE.search(command):
        return "a merge through gh api"
    if "ai-review-override" in command:
        return "the ai-review-override label"
    for match in GIT_PUSH.finditer(command):
        if problem := push_problem(match.group(1), match.group(2), cwd):
            return problem
    return None


def main() -> int:
    payload = read_payload()
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return 0
    cwd = payload.get("cwd")
    what = blocked(command, cwd if isinstance(cwd, str) and cwd else str(Path.cwd()))
    if what is None:
        return 0
    print(
        f"Blocked {what}: the owner merges in the GitHub UI; push a branch and open a PR instead.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
