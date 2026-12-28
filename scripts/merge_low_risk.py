"""Merge your own pull request into `dev` when it is low risk, or say why the owner has to.

    python3 scripts/merge_low_risk.py NUMBER [--check]     # --check merges nothing

The one way an agent merges (AGENTS.md). The rules list what may go in, so a new folder, a dependency or any other app
code waits for the owner until someone adds it here, and so does anything this script can't confirm. It uses the owner's
`gh` login: CI publishes the `:dev` image only for the owner's own push. Stdlib only, plus `gh`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ai_review  # noqa: E402

REPO = "stevezau/media_preview_generator"
OWNER = REPO.split("/")[0]
BASE = "origin/dev"
MAX_LINES = 800
FIELDS = "state,isDraft,isCrossRepository,baseRefName,headRefOid,author,mergeStateStatus,labels,comments"
# A pull request must not be judged by its own copy of the rules.
RULE_FILES = ("scripts/merge_low_risk.py", "scripts/ai_review.py", ".claude/hooks/review_paths.py")

DOCS = re.compile(r"docs/(?:[\w-]+/)*[\w.-]+\.(?:md|png|jpe?g|webp)|docs/llms-full\.txt|(?:DOCKERHUB_)?README\.md")
# Works out where an intro or the credits are, from what other modules read. A mistake is a wrong skip button. The
# modules beside these that run FFmpeg or a GPU, store results, share them or write to a server are left out.
DETECTION = re.compile(
    r"media_preview_generator/markers/(?:"
    r"audio/(?:end_picture|matcher|season|season_(?:clock|files|known|listed|matching|openings|pairs|titles)"
    r"|title_(?:pictures|text))"
    r"|credits/(?:cards|credit_words|detector|detector_(?:due|ends|reads|rows|scene|sections|server|start)"
    r"|final_scene|roll_rule)"
    r"|decide|decide_(?:agreement|chapters|model|refine|sources)|decision_rules|intro_passes|pipeline_detectors"
    r")\.py"
)
DETECTION_TESTS = re.compile(
    r"tests/markers/(?:audio/test_(?:end_picture|matcher|season|title)\w*"
    r"|credits/test_(?:cards|credit_words|detector|final_scene|roll_rule)\w*"
    r"|test_(?:decide|decision_rules|intro_passes|late_intros|pipeline_detectors)\w*)\.py"
)
# Every other test may only grow: taking lines out of one can hide what it caught.
TESTS = re.compile(r"tests/(?:\w+/)*test_\w+\.py")
# An ordinary file, or none (added or deleted). A link or a program is neither.
PLAIN_MODES = {"100644", "000000"}
OPEN_FINDING = ("- **HIGH** ", "- **MED** ")


def may_go_in(path: str, deleted: int) -> bool:
    """True when a change to `path` that takes out `deleted` lines is low risk."""
    if ai_review.is_gate_file(path):
        return False
    if DOCS.fullmatch(path) or DETECTION.fullmatch(path) or DETECTION_TESTS.fullmatch(path):
        return True
    return bool(TESTS.fullmatch(path)) and deleted == 0


def diff_problems(changes: list[tuple[str, int, int]], odd_files: set[str]) -> list[str]:
    """Why this diff waits for the owner; empty when it is low risk.

    Args:
        changes: (path, lines added, lines deleted) for each file.
        odd_files: Changed paths that are, or were, something other than an ordinary file.
    """
    if not changes:
        return ["the diff is empty"]
    waiting = [path for path, _, deleted in changes if path in odd_files or not may_go_in(path, deleted)]
    problems = []
    if waiting:
        more = f" and {len(waiting) - 3} more" if len(waiting) > 3 else ""
        problems.append(f"it changes {', '.join(waiting[:3])}{more}")
    lines = sum(added + deleted for path, added, deleted in changes if path not in ai_review.GENERATED_FILES)
    if lines > MAX_LINES:
        problems.append(f"it changes {lines} lines, over {MAX_LINES}")
    return problems


def review_problems(comments: list[dict], commit: str) -> list[str]:
    """What stops a merge in the AI review of `commit`; empty when it passed with nothing above LOW."""
    bodies = [
        comment["body"]
        for comment in comments
        if comment["author"]["login"] == "github-actions" and comment["body"].startswith(ai_review.COMMENT_MARKER)
    ]
    lines = bodies[-1].splitlines() if bodies else []
    if ai_review.REVIEWED.format(commit=commit) not in lines:
        return ["ai-review has no result for the latest push"]
    if "## ai-review passed" not in lines or not any(line.startswith("| Reviewer |") for line in lines):
        return ["ai-review did not pass with a review"]
    if ai_review.CUT_SHORT in lines:
        return ["the ai-review comment is cut short"]
    found = sum(line.startswith(OPEN_FINDING) for line in lines)
    return [f"ai-review left {found} HIGH or MED finding(s)"] if found else []


def pull_problems(pull: dict) -> list[str]:
    """What stops a merge in the pull request itself."""
    labels = {label["name"].casefold() for label in pull["labels"]}
    problems = {
        "it is not open": pull["state"] != "OPEN",
        "it is a draft": pull["isDraft"],
        "it does not go into dev": pull["baseRefName"] != "dev",
        "it is not from the owner's account": pull["isCrossRepository"] or pull["author"]["login"] != OWNER,
        f"it carries {ai_review.OVERRIDE_LABEL}": ai_review.OVERRIDE_LABEL in labels,
        # GitHub's word for up to date with dev, no conflict and every check green, the ones it doesn't require too.
        f"GitHub says {pull['mergeStateStatus']}, not CLEAN": pull["mergeStateStatus"] != "CLEAN",
    }
    return [problem for problem, stops in problems.items() if stops]


def odd_files(listing: str) -> set[str]:
    """Paths in a `git diff --raw -z --no-renames` listing that are not an ordinary file on both sides."""
    fields = listing.split("\0")
    return {
        path
        for info, path in zip(fields[::2], fields[1::2], strict=False)
        if not set(info.removeprefix(":").split()[:2]) <= PLAIN_MODES
    }


def run(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True, timeout=120).stdout


def problems_of(number: str) -> tuple[list[str], str]:
    """Why this pull request waits for the owner, and the commit that was checked."""
    pull = json.loads(run("gh", "pr", "view", number, "-R", REPO, "--json", FIELDS))
    commit = pull["headRefOid"]
    run("git", "fetch", "-q", "origin", "+refs/heads/dev:refs/remotes/origin/dev", commit)
    if run("git", "diff", "--name-only", BASE, "--", *RULE_FILES):
        return [f"this checkout's merge rules differ from {BASE}: run it from an up-to-date one"], commit
    changes = ai_review.changed_files(BASE, commit)
    odd = odd_files(ai_review.diff(BASE, commit, "--raw", "-z", "--no-renames"))
    return pull_problems(pull) + review_problems(pull["comments"], commit) + diff_problems(changes, odd), commit


def main(argv: list[str] | None = None) -> int:
    """Merge the pull request (exit 0), or print why it waits for the owner (exit 1)."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("number", type=int)
    parser.add_argument("--check", action="store_true", help="say what would happen and merge nothing")
    args = parser.parse_args(argv)
    number = str(args.number)
    os.chdir(ROOT)
    try:
        problems, commit = problems_of(number)
        if problems:
            print(f"#{number} waits for the owner: {'; '.join(problems)}.")
            return 1
        if args.check:
            print(f"#{number} is low risk and ready to merge.")
            return 0
        # Naming the commit keeps out a push made since the checks above.
        run("gh", "pr", "merge", number, "-R", REPO, "--merge", "--match-head-commit", commit)
    except (subprocess.SubprocessError, OSError) as error:
        detail = (getattr(error, "stderr", None) or str(error)).strip()[:300]
        print(f"#{number} waits for the owner: a command failed: {detail}")
        return 1
    print(f"#{number} merged into dev at {commit[:8]}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
