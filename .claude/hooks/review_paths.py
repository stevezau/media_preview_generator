#!/usr/bin/env python3
"""Which reviewers a change needs: the only place that says which reviewer a path needs.

scripts/ai_review.py reads it from the base checkout, so a pull request can't change its own routing. Run
`python .claude/hooks/review_paths.py [BASE]` to print the reviewers the current branch needs, one per line
(BASE defaults to origin/dev; "(opus)" follows safety-review when CI runs it on opus). The diff is the branch's
commits since the merge base plus uncommitted and untracked changes. Stdlib only.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

# Agent instruction files in any folder, matched on the lowercase basename.
AGENT_INSTRUCTION_NAMES = {"agents.md", "agents.override.md", "claude.md", "claude.local.md", "gemini.md"}
PACKAGE = "media_preview_generator"
# Paths that write previews, route files to servers, take untrusted input, migrate settings, handle auth, run
# concurrent workers or build the image: safety-review reviews them.
SAFETY_PATHS = (
    f"{PACKAGE}/output/",
    f"{PACKAGE}/processing/",
    f"{PACKAGE}/servers/",
    f"{PACKAGE}/markers/publishers/",
    f"{PACKAGE}/web/webhooks.py",
    f"{PACKAGE}/utils.py",
    f"{PACKAGE}/upgrade.py",
    f"{PACKAGE}/web/settings_manager.py",
    f"{PACKAGE}/web/auth.py",
    f"{PACKAGE}/web/webhook_router.py",
    f"{PACKAGE}/web/routes/",
    f"{PACKAGE}/gpu/",
    f"{PACKAGE}/jobs/",
    "Dockerfile",
)
# The subset of SAFETY_PATHS where a mistake corrupts a library or opens a hole, so CI runs safety-review on opus.
# servers/, markers/publishers/ and web/routes/ stay on the model in the agent file.
OPUS_SAFETY_PATHS = (
    f"{PACKAGE}/output/",
    f"{PACKAGE}/processing/",
    f"{PACKAGE}/gpu/",
    f"{PACKAGE}/jobs/",
    f"{PACKAGE}/upgrade.py",
    f"{PACKAGE}/web/settings_manager.py",
    f"{PACKAGE}/web/auth.py",
    f"{PACKAGE}/web/webhooks.py",
    f"{PACKAGE}/web/webhook_router.py",
    f"{PACKAGE}/utils.py",
    "Dockerfile",
)
DOCS_PATHS = ("docs/", f"{PACKAGE}/web/templates/", f"{PACKAGE}/web/static/")
# Cross-module duplication and key mismatches are what per-file reviewers miss; about 400 lines is where one
# reviewer reading file by file stops seeing the whole change.
ARCH_MAX_LINES = 400
UNTRACKED_CHUNK = 1 << 16


def area_of(path: str) -> str | None:
    """The package area of a path (`<pkg>/jobs/x.py` -> `jobs`, `<pkg>/utils.py` -> `utils`), else None.

    A package's `__init__` and `__main__` are glue, not an area.
    """
    parts = Path(path).parts
    if len(parts) < 2 or parts[0] != PACKAGE:
        return None
    area = Path(parts[1]).stem if len(parts) == 2 else parts[1]
    return None if area in {"__init__", "__main__"} else area


def needs_code_review(path: str) -> bool:
    """True for every file except prose: `.md` under docs/ and README.md files.

    Agent instruction files (AGENTS.md, CLAUDE.md, GEMINI.md and the like, in any folder) and everything under
    `.claude/` and `.agents/` are behaviour, not prose, so they get one even when they end in `.md`.
    """
    lower = path.lower()
    name = lower.rsplit("/", 1)[-1]
    if lower.startswith((".claude/", ".agents/")) or name in AGENT_INSTRUCTION_NAMES:
        return True
    is_prose = (lower.startswith("docs/") and lower.endswith(".md")) or name == "readme.md"
    return not is_prose


def safety_review_needs_opus(paths: list[str]) -> bool:
    """True when any changed path is one where safety-review runs on opus."""
    return any(path.startswith(OPUS_SAFETY_PATHS) for path in paths)


def reviewers_for(changes: list[tuple[str, int, int]]) -> list[str]:
    """The reviewers deliver-issue requires for a change.

    changes = (repo-relative path, lines added, lines deleted). code-review covers every changed file except
    `.md` under docs/ and README files.
    """
    paths = [path for path, _, _ in changes]
    needed = []
    if any(needs_code_review(path) for path in paths):
        needed.append("code-review")
    if any(path.startswith(SAFETY_PATHS) for path in paths):
        needed.append("safety-review")
    if any(path.startswith(DOCS_PATHS) or path == "README.md" for path in paths):
        needed.append("docs-review")
    areas = {area for path in paths if (area := area_of(path))}
    lines = sum(added + deleted for path, added, deleted in changes if path.startswith(f"{PACKAGE}/"))
    if len(areas) > 1 or lines > ARCH_MAX_LINES:
        needed.append("architecture-review")
    return needed


def parse_numstat(listing: str, count_binary: Callable[[str], int] | None = None) -> list[tuple[str, int, int]]:
    """`git diff --numstat -z --no-renames` records as (path, added, deleted).

    Records end in NUL, so a name git would quote (`ü.py`) arrives as it is. A binary file shows `-`: it counts as
    `count_binary(path)` added lines when given (git also calls a file with a NUL byte or a UTF-16 BOM binary), else 0.
    """
    changes = []
    for record in listing.split("\0"):
        added, _, rest = record.partition("\t")
        deleted, _, path = rest.partition("\t")
        if path:
            if added == "-" and count_binary is not None:
                lines = count_binary(path)
            else:
                lines = int(added) if added.isdigit() else 0
            changes.append((path, lines, int(deleted) if deleted.isdigit() else 0))
    return changes


def count_lines(path: Path, binary_ok: bool = False) -> int:
    """Lines in a regular file, read in chunks; 0 for a link, a device or anything unreadable.

    A file with a NUL byte counts 0 unless `binary_ok`, which counts its newline bytes anyway.
    """
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return 0
        # O_NOFOLLOW and O_NONBLOCK: a link swapped in after the lstat can't be followed, and a FIFO can't block.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return 0
    lines = 0
    last = b"\n"
    try:
        with os.fdopen(fd, "rb") as handle:
            while chunk := handle.read(UNTRACKED_CHUNK):
                if b"\0" in chunk and not binary_ok:
                    return 0
                lines += chunk.count(b"\n")
                last = chunk[-1:]
    except OSError:
        return 0
    return lines + (last != b"\n")


def git(repo: Path, *args: str) -> str | None:
    """Stdout of a git command, or None when it fails."""
    try:
        done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def untracked_changes(repo: Path) -> list[tuple[str, int, int]]:
    """New files git doesn't track yet, as (path, line count, 0).

    Only a regular file under the package is read: line counts matter for the architecture threshold, which counts
    package lines alone. Everything else counts 0, so a link to /dev/zero or a huge file elsewhere costs nothing.
    """
    listing = git(repo, "ls-files", "--others", "--exclude-standard", "-z")
    if listing is None:
        return []
    return [
        (name, count_lines(repo / name) if name.startswith(f"{PACKAGE}/") else 0, 0)
        for name in filter(None, listing.split("\0"))
    ]


def branch_changes(repo: Path, base: str) -> list[tuple[str, int, int]] | None:
    """The branch's diff from `base` (committed and uncommitted) plus new files; None when git can't diff.

    An empty list means no change. None must not read as that: a missing or stale base would let any change
    finish unreviewed.
    """
    merge_base = git(repo, "merge-base", "HEAD", base)
    if merge_base is None:
        return None
    merge_base = merge_base.strip()
    # Attributes come from the merge base: a branch that adds `*.py -diff` must not hide its own code (git 2.40+).
    diff = ["diff", "--numstat", "-z", "--no-renames", merge_base]
    listing = git(repo, f"--attr-source={merge_base}", *diff)
    if listing is None:
        # Older git has no --attr-source: still diff, just without the attribute protection.
        listing = git(repo, *diff)
    if listing is None:
        return None
    changes = parse_numstat(listing, lambda name: count_lines(repo / name, binary_ok=True))
    return [*changes, *untracked_changes(repo)]


def main(argv: list[str]) -> int:
    base = argv[0] if argv else "origin/dev"
    repo = Path((git(Path.cwd(), "rev-parse", "--show-toplevel") or ".").strip()).resolve()
    changes = branch_changes(repo, base)
    if changes is None:
        print(f"Can't diff against {base}: run git fetch first.", file=sys.stderr)
        return 1
    for reviewer in reviewers_for(changes):
        opus = reviewer == "safety-review" and safety_review_needs_opus([path for path, _, _ in changes])
        print(f"{reviewer} (opus)" if opus else reviewer)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
