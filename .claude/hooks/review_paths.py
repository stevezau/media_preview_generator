#!/usr/bin/env python3
"""Which reviewers a change needs: the only place that says which reviewer a path needs.

scripts/ai_review.py reads it from the gate checkout, so a pull request can't change its own routing. Run
`python .claude/hooks/review_paths.py [BASE]` to print the reviewers the current branch needs, one per line
(BASE defaults to origin/dev; "(opus)" follows safety-review when CI runs it on opus). The diff is the branch's
commits since the merge base plus uncommitted and untracked changes. `--pr N` prints the same for a pull request
from the file list GitHub holds, so nothing of it is checked out. Stdlib only (`--pr` also needs `gh`).
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

# Agent instruction files in any folder, matched on the lowercase basename.
AGENT_INSTRUCTION_NAMES = {"agents.md", "agents.override.md", "claude.md", "claude.local.md", "gemini.md"}
PACKAGE = "media_preview_generator"
# Paths that write previews or Plex's database, route files to servers, take untrusted input, migrate settings, handle
# auth, run concurrent workers, install a node, or build or start an image: safety-review reviews them.
SAFETY_PATHS = (
    f"{PACKAGE}/output/",
    f"{PACKAGE}/processing/",
    f"{PACKAGE}/servers/",
    f"{PACKAGE}/markers/publishers/",
    f"{PACKAGE}/loudness/",
    f"{PACKAGE}/voice/",
    f"{PACKAGE}/audio_jobs/",
    f"{PACKAGE}/plex_db/",
    f"{PACKAGE}/nodes/",
    f"{PACKAGE}/web/webhooks.py",
    f"{PACKAGE}/utils.py",
    f"{PACKAGE}/upgrade.py",
    f"{PACKAGE}/web/settings_manager.py",
    f"{PACKAGE}/web/auth.py",
    f"{PACKAGE}/web/webhook_",
    f"{PACKAGE}/web/plex_webhook_registration.py",
    f"{PACKAGE}/web/plex_libraries.py",
    f"{PACKAGE}/web/server_entry.py",
    f"{PACKAGE}/web/settings_backups.py",
    f"{PACKAGE}/web/system_info.py",
    f"{PACKAGE}/web/routes/",
    f"{PACKAGE}/allowed_paths.py",
    f"{PACKAGE}/path_mapping.py",
    f"{PACKAGE}/gpu/",
    f"{PACKAGE}/jobs/",
    "Dockerfile",
    "docker/",
    "docker-init-",
    "nodes/",
    "wrapper.sh",
)
# The subset of SAFETY_PATHS where a mistake corrupts a library or opens a hole, so CI runs safety-review on opus.
# servers/, markers/publishers/ and web/routes/ stay on the model in the agent file.
OPUS_SAFETY_PATHS = (
    f"{PACKAGE}/output/",
    f"{PACKAGE}/processing/",
    f"{PACKAGE}/gpu/",
    f"{PACKAGE}/jobs/",
    f"{PACKAGE}/loudness/plex_db.py",
    f"{PACKAGE}/loudness/undo.py",
    f"{PACKAGE}/voice/plex_db.py",
    f"{PACKAGE}/audio_jobs/fingerprint.py",
    f"{PACKAGE}/plex_db/",
    f"{PACKAGE}/nodes/server/",
    f"{PACKAGE}/upgrade.py",
    f"{PACKAGE}/web/settings_manager.py",
    f"{PACKAGE}/web/auth.py",
    f"{PACKAGE}/web/webhooks.py",
    f"{PACKAGE}/web/webhook_",
    f"{PACKAGE}/allowed_paths.py",
    f"{PACKAGE}/utils.py",
    "Dockerfile",
)
# User text, as .claude/rules/writing.md lists it; needs_docs_review adds the README files.
DOCS_PATHS = (
    "docs/",
    "unraid-templates/",
    "CONTRIBUTING.md",
    "DOCKERHUB_README.md",
    "SECURITY.md",
    "AI_POLICY.md",
    "ca_profile.xml",
    "docker-compose.example.yml",
    f"{PACKAGE}/web/templates/",
    f"{PACKAGE}/web/static/",
)
# Folders whose README files users read. The other READMEs (tests, .claude, docker) are for developers.
USER_README_FOLDERS = ("emby-plugin/", "jellyfin-plugin/", "nodes/")
# Cross-module duplication and key mismatches are what per-file reviewers miss; about 400 lines is where one
# reviewer reading file by file stops seeing the whole change.
ARCH_MAX_LINES = 400
UNTRACKED_CHUNK = 1 << 16
# GitHub lists at most this many files of a pull request, so a list this long may be cut.
PULL_REQUEST_FILES_LIMIT = 3000


def area_of(path: str) -> str | None:
    """The package area of a path (`<pkg>/jobs/x.py` -> `jobs`, `<pkg>/utils.py` -> `utils`), else None.

    A package's `__init__` and `__main__` are glue, not an area.
    """
    parts = Path(path).parts
    if len(parts) < 2 or parts[0] != PACKAGE:
        return None
    area = Path(parts[1]).stem if len(parts) == 2 else parts[1]
    return None if area in {"__init__", "__main__"} else area


def is_readme(path: str) -> bool:
    """True for README.md and its variants (README-worker.md), in any letter case."""
    name = path.lower().rsplit("/", 1)[-1]
    return name.startswith("readme") and name.endswith(".md")


def needs_code_review(path: str) -> bool:
    """True for every file except prose: `.md` under docs/ and README files.

    Agent instruction files (AGENTS.md, CLAUDE.md, GEMINI.md and the like, in any folder) and everything under
    `.claude/` and `.agents/` are behaviour, not prose, so they get one even when they end in `.md`.
    """
    lower = path.lower()
    name = lower.rsplit("/", 1)[-1]
    if lower.startswith((".claude/", ".agents/")) or name in AGENT_INSTRUCTION_NAMES:
        return True
    is_prose = (lower.startswith("docs/") and lower.endswith(".md")) or is_readme(path)
    return not is_prose


def needs_docs_review(path: str) -> bool:
    """True for text a user reads: DOCS_PATHS, the root README, the READMEs in USER_README_FOLDERS and the nodes'
    compose files."""
    is_user_readme = is_readme(path) and path.startswith(USER_README_FOLDERS)
    is_node_compose = path.startswith("nodes/") and path.endswith("/docker-compose.yml")
    return path.startswith(DOCS_PATHS) or path == "README.md" or is_user_readme or is_node_compose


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
    if any(path.startswith(SAFETY_PATHS) and needs_code_review(path) for path in paths):
        needed.append("safety-review")
    if any(needs_docs_review(path) for path in paths):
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


def pull_request_changes(number: int) -> list[tuple[str, int, int]] | None:
    """The files of a pull request as (path, added, deleted); None when GitHub's list can't be read in full.

    A renamed file counts under its old path too, as `--no-renames` does for a branch, so moving a file out of a
    safety path still gets its reviewer. GitHub counts no lines for a binary file.
    """
    command = [
        *("gh", "api", "--paginate", f"repos/{{owner}}/{{repo}}/pulls/{number}/files?per_page=100"),
        *("--jq", ".[] | [.filename, .previous_filename, .additions, .deletions] | @json"),
    ]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    rows = [json.loads(line) for line in done.stdout.splitlines()] if done.returncode == 0 else []
    if not 0 < len(rows) < PULL_REQUEST_FILES_LIMIT:
        return None
    moved_from = [(previous, 0, 0) for _, previous, _, _ in rows if previous]
    return [(path, added, deleted) for path, _, added, deleted in rows] + moved_from


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Print the reviewers a change needs, one per line.")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("base", nargs="?", default="origin/dev", help="the branch to diff against (origin/dev)")
    source.add_argument("--pr", type=int, metavar="N", help="a pull request number, read through gh")
    args = parser.parse_args(argv)
    if args.pr is not None:
        changes = pull_request_changes(args.pr)
        problem = f"Can't read every file of pull request {args.pr} through gh: pick the reviewers by hand."
    else:
        repo = Path((git(Path.cwd(), "rev-parse", "--show-toplevel") or ".").strip()).resolve()
        changes = branch_changes(repo, args.base)
        problem = f"Can't diff against {args.base}: run git fetch first."
    if changes is None:
        print(problem, file=sys.stderr)
        return 1
    for reviewer in reviewers_for(changes):
        opus = reviewer == "safety-review" and safety_review_needs_opus([path for path, _, _ in changes])
        print(f"{reviewer} (opus)" if opus else reviewer)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
