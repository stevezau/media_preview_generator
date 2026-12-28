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
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ai_review  # noqa: E402

REPO = "stevezau/media_preview_generator"
OWNER = REPO.split("/")[0]
# Who a commit may credit: the owner, and the agent in its co-author line.
AUTHORS = {OWNER, "claude"}
BASE = "origin/dev"
MAX_LINES = 800
FIELDS = "state,isDraft,isCrossRepository,baseRefName,headRefOid,author,mergeStateStatus,labels,commits"
# A pull request must not be judged by its own copy of the rules.
RULE_FILES = ("scripts/merge_low_risk.py", "scripts/ai_review.py", ".claude/hooks/review_paths.py")

# Pages only. Reviewers get no pictures, so one that shows a private name would go live unseen.
DOCS = re.compile(r"docs/(?:[\w-]+/)*[\w.-]+\.md|docs/llms-full\.txt|README\.md")
# What a page can do beyond text: run a script in the reader's browser, or take over an address.
NOT_TEXT = re.compile(
    r"<\s*(?:script|iframe|object|embed|style|link|meta)\b|\bon\w+\s*=|javascript:|(?:permalink|redirect_(?:from|to))\s*:",
    re.I,
)
# These only work out where an intro or the credits are, from values they are handed, so a mistake is a wrong skip
# button. tests/test_merge_low_risk.py holds them to that: none may reach a file, a server or a program.
DETECTION = re.compile(
    r"media_preview_generator/markers/(?:decide(?:_agreement|_chapters|_model|_refine|_sources)?|decision_rules"
    r"|audio/(?:matcher|title_pictures)|credits/(?:cards|credit_words|final_scene|roll_rule))\.py"
)
DETECTION_TESTS = re.compile(
    r"tests/markers/(?:test_(?:decide\w*|decision_rules)|audio/test_(?:matcher|title_pictures)"
    r"|credits/test_(?:cards|credit_words|final_scene|roll_rule))\.py"
)
NEW_TEST = re.compile(r"tests/(?:\w+/)*test_\w+\.py")
NO_FILE, PLAIN_FILE = "000000", "100644"
OPEN_FINDING = ("- **HIGH** ", "- **MED** ")


@dataclass(frozen=True)
class Change:
    """One changed file: git's mode on each side, and what the change adds and takes out."""

    path: str
    before: str
    after: str
    lines: int
    added: str = ""

    def is_low_risk(self) -> bool:
        """True when this change may go in without the owner."""
        # A link, a program or a submodule is no plain file, and a deletion leaves none.
        if ai_review.is_gate_file(self.path) or self.before not in {NO_FILE, PLAIN_FILE} or self.after != PLAIN_FILE:
            return False
        if DOCS.fullmatch(self.path):
            return not NOT_TEXT.search(self.added)
        if DETECTION.fullmatch(self.path) or DETECTION_TESTS.fullmatch(self.path):
            return True
        # A test that is already there protects something: one added skip mark would silence it.
        return bool(NEW_TEST.fullmatch(self.path)) and self.before == NO_FILE


def diff_problems(changes: list[Change]) -> list[str]:
    """Why this diff waits for the owner; empty when it is low risk."""
    if not changes:
        return ["the diff is empty"]
    waiting = [change.path for change in changes if not change.is_low_risk()]
    problems = []
    if waiting:
        more = f" and {len(waiting) - 3} more" if len(waiting) > 3 else ""
        problems.append(f"it changes {', '.join(waiting[:3])}{more}")
    lines = sum(change.lines for change in changes if change.path not in ai_review.GENERATED_FILES)
    if lines > MAX_LINES:
        problems.append(f"it changes {lines} lines, over {MAX_LINES}")
    return problems


def review_problems(comments: list[dict], commit: str) -> list[str]:
    """What stops a merge in the AI review of `commit`; empty when it passed with nothing above LOW.

    Args:
        comments: The pull request's comments as {"login", "body"}, oldest first.
        commit: The commit that would be merged.
    """
    bodies = [
        comment["body"]
        for comment in comments
        if comment["login"] == "github-actions[bot]" and comment["body"].startswith(ai_review.COMMENT_MARKER)
    ]
    lines = bodies[-1].splitlines() if bodies else []
    # Written only when reviewers ran, so a pass by label or by size has none.
    if ai_review.REVIEWED.format(commit=commit) not in lines:
        return ["ai-review has no review of the latest push"]
    if "## ai-review passed" not in lines:
        return ["ai-review did not pass"]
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
        # Someone else's work can be pushed again from the owner's account.
        "it holds someone else's commit": not {
            author["login"] for commit in pull["commits"] for author in commit["authors"]
        }
        <= AUTHORS,
        f"it carries {ai_review.OVERRIDE_LABEL}": ai_review.OVERRIDE_LABEL in labels,
        # GitHub's word for up to date with dev, no conflict and every check green, the ones it doesn't require too.
        f"GitHub says {pull['mergeStateStatus']}, not CLEAN": pull["mergeStateStatus"] != "CLEAN",
    }
    return [problem for problem, stops in problems.items() if stops]


def run(*command: str) -> str:
    """The command's output. Raises when it fails or hangs, which `main` turns into "waits for the owner"."""
    return subprocess.run(command, check=True, capture_output=True, text=True, timeout=120).stdout


def read_changes(commit: str) -> list[Change]:
    """Every file the pull request changes, from git."""
    raw = ai_review.diff(BASE, commit, "--raw", "-z", "--no-renames").split("\0")
    modes = {path: info.removeprefix(":").split()[:2] for info, path in zip(raw[::2], raw[1::2], strict=False)}
    changes = []
    for path, added, deleted in ai_review.changed_files(BASE, commit):
        before, after = modes[path]
        text = ""
        if DOCS.fullmatch(path):
            # The options undo what a git setting or a NUL byte in the page would hide.
            options = ("--unified=0", "--no-renames", "--text", "--no-color", "--no-ext-diff")
            patch = ai_review.diff(BASE, commit, *options, paths=(path,))
            text = "\n".join(line[1:] for line in patch.split("\n") if line.startswith("+"))
        changes.append(Change(path, before, after, added + deleted, text))
    return changes


def problems_of(number: str) -> tuple[list[str], str]:
    """Why this pull request waits for the owner, and the commit that was checked."""
    pull = json.loads(run("gh", "pr", "view", number, "-R", REPO, "--json", FIELDS))
    commit = pull["headRefOid"]
    run("git", "fetch", "-q", "origin", "+refs/heads/dev:refs/remotes/origin/dev", commit)
    if run("git", "diff", "--name-only", BASE, "--", *RULE_FILES):
        return [f"this checkout's merge rules differ from {BASE}: run it from an up-to-date one"], commit
    problems = pull_problems(pull)
    if json.loads(run("gh", "pr", "list", "-R", REPO, "--base", "main", "--head", "dev", "--json", "number")):
        problems.append("a release pull request is open, and this would join the release")
    # A second review of the same commit may still be running while the first one's comment is up.
    runs = json.loads(run("gh", "run", "list", "-R", REPO, "--commit", commit, "--limit", "100", "--json", "status"))
    if any(each["status"] != "completed" for each in runs):
        problems.append("checks are still running")
    listing = run(
        *("gh", "api", "--paginate", f"repos/{REPO}/issues/{number}/comments?per_page=100"),
        *("--jq", ".[] | {login: .user.login, body}"),
    )
    comments = [json.loads(line) for line in listing.splitlines()]
    return problems + review_problems(comments, commit) + diff_problems(read_changes(commit)), commit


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
    except (subprocess.SubprocessError, OSError, LookupError, ValueError) as error:
        detail = (getattr(error, "stderr", None) or str(error)).strip()[:300]
        print(f"#{number} waits for the owner: it could not be checked: {detail}")
        return 1
    print(f"#{number} merged into dev at {commit[:8]}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
