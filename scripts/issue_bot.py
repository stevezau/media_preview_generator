"""Applies the triage model's choices to an issue, and keeps the reply labels current as people comment.

The model reads untrusted issue text, has no tools and never writes to GitHub, and none of its words reach GitHub
either. It returns structured choices: a kind, topics, issue numbers, file paths, docs pages and a set of missing
details. This script checks each against a known set, drops what fails, and writes the reply from the fixed
sentences below. There is no free text from the model to filter, so there is nothing a stranger can steer into a
harmful instruction, link or request.

Labels:
    needs reply       someone other than the owner is waiting on the owner. The owner's reply, or closing the
                      issue, clears it.
    waiting response  the owner replied, or the bot asked for details, and the issue's author hasn't answered since.
                      Their next comment or edit swaps it for needs reply. `.github/workflows/stale.yml` closes the
                      issue if they never answer, except a feature request.

The comment job recomputes both from the issue's comments and label history every time it runs, not from the
event that started it, so a run that GitHub cancelled cannot leave a label behind.

Usage (from .github/workflows/triage.yml):
    issue_bot.py new      env RESULT (the model's JSON), NUMBER, REPO, AUTHOR_ASSOCIATION
    issue_bot.py comment  env NUMBER, REPO, ISSUE_AUTHOR (login), AUTHOR_EDITED ("true" for an edit event)
    issue_bot.py closed   env NUMBER, REPO
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field

# What kind of issue it is, and the label each kind gets.
KIND_LABELS = {"bug": "bug", "feature": "enhancement", "question": "question", "docs": "documentation"}
# Which feature or server it concerns.
TOPICS = (
    "previews",
    "intro & credits",
    "loudness",
    "chapter thumbnails",
    "gpu",
    "remote nodes",
    "emby",
    "jellyfin",
)
NEEDS_REPLY = "needs reply"
WAITING = "waiting response"
STALE = "stale"
MAX_LABELS = 2
# The kind always takes one label.
MAX_TOPICS = MAX_LABELS - 1
MAX_DUPLICATES = 2
# Asked for and looked up: more than the reply links, because one the owner took no part in is dropped.
MAX_DUPLICATE_CANDIDATES = 3
MAX_FILES = 2
MAX_PAGES = 2

DOCS_SITE = "https://mediapreviewgenerator.dev"
# Paths of the pages on the docs site, one per file in docs/ (tests/test_issue_bot.py keeps this in step).
DOCS_PAGES = (
    "/",
    "/comparison/",
    "/emby-bif-thumbnails-gpu/",
    "/faq/",
    "/getting-started/",
    "/guides/",
    "/guides/previews-readiness/",
    "/hdr-dolby-vision-thumbnails/",
    "/how-to/",
    "/jellyfin-trickplay-gpu/",
    "/multi-server/",
    "/plex-loudness-normalization/",
    "/plex-preview-thumbnails-gpu/",
    "/plex-subtitle-auto-sync/",
    "/reference/",
    "/remote-nodes/",
    "/skip-intro-credits/",
    "/sonarr-radarr-preview-thumbnails/",
)
# Only application code is named as "most likely involved", and only a path made of these characters.
CODE_ROOT = "media_preview_generator/"
SAFE_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")

FOOTER = "\n\n<sub>Automatic first look. The maintainer reads every issue and will follow up.</sub>\n"

# Every sentence the bot can write. Values filled in are checked identifiers: a tracked path, a page from
# DOCS_PAGES, or an issue number.
THANKS = "Thanks for the report."
CODE_ONE = "The code most likely involved is `{first}`."
CODE_TWO = "The code most likely involved is `{first}` and `{second}`."
DETAILS_INTRO = "These details would help:"
RELATED_ONE = "This looks related to #{first}."
RELATED_TWO = "This looks related to #{first} and #{second}."
# Intro for one page, and for two pages (listed below it).
PAGES_INTRO = {
    "exists": ("This may already be possible: {link}", "This may already be possible. These pages may help:"),
    "question": ("This page may help: {link}", "These pages may help:"),
    "docs": ("This may be about this page: {link}", "This may be about these pages:"),
}
MISSING_ASKS = {
    "version": "The app version. It's in the top bar of the web UI (for a :dev image, the build's sha).",
    "server": "Your server type and version (Plex, Emby or Jellyfin).",
    "gpu": "Your GPU and worker setup: the GPU model and driver, and the worker groups under Settings.",
    "logs": (
        "The log lines from when it went wrong: open the job on the Dashboard or the Logs page and copy them."
        " Tokens are removed, but check before posting."
    ),
    "deployment": (
        "How you run the container: your host (Linux, Unraid, Docker Desktop and so on) and your docker run"
        " command or compose file."
    ),
    "steps": "What you did, what you expected, and what happened instead.",
}


@dataclass
class Actions:
    """What to change on one issue."""

    add_labels: list[str] = field(default_factory=list)
    remove_labels: list[str] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Comment:
    """One comment, reduced to what the label rules need."""

    login: str
    is_bot: bool
    is_owner: bool
    at: str  # ISO 8601 UTC, which sorts as text


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _unique(items: list) -> list:
    return list(dict.fromkeys(items))


def valid_files(value: object, paths: frozenset[str]) -> list[str]:
    """The model's `likely_files` that are tracked application files with a plain path, at most MAX_FILES."""
    wanted = [
        path
        for path in _unique(_strings(value))
        if path in paths and path.startswith(CODE_ROOT) and SAFE_PATH.fullmatch(path) and ".." not in path
    ]
    return wanted[:MAX_FILES]


def valid_pages(value: object) -> list[str]:
    """The model's `docs_pages` that are real pages of the docs site, at most MAX_PAGES."""
    return [page for page in _unique(_strings(value)) if page in DOCS_PAGES][:MAX_PAGES]


def valid_missing(value: object) -> list[str]:
    """The model's `missing_details` that are known keys, in MISSING_ASKS order."""
    named = set(_strings(value))
    return [key for key in MISSING_ASKS if key in named]


def valid_duplicates(value: object, *, number: int, vetted: set[int]) -> list[int]:
    """The model's `duplicates` that are in `vetted` (issues the owner took part in), at most MAX_DUPLICATES."""
    candidates = value if isinstance(value, list) else []
    # bool is an int subclass; True would otherwise read as issue #1.
    return _unique([n for n in candidates if type(n) is int and n != number and n in vetted])[:MAX_DUPLICATES]


def valid_labels(kind: object, topics: object) -> list[str]:
    """The kind's label first, then topic labels in the model's order, at most MAX_LABELS."""
    labels = [KIND_LABELS[kind]] if isinstance(kind, str) and kind in KIND_LABELS else []
    labels += [topic for topic in _unique(_strings(topics)) if topic in TOPICS]
    return labels[:MAX_LABELS]


def _pages_text(kind_key: str, pages: list[str]) -> str:
    one, many = PAGES_INTRO[kind_key]
    links = [f"{DOCS_SITE}{page}" for page in pages]
    if len(links) == 1:
        return one.format(link=links[0])
    return many + "\n\n" + "\n".join(f"- {link}" for link in links)


def compose_reply(
    kind: object,
    *,
    files: list[str],
    pages: list[str],
    missing: list[str],
    duplicates: list[int],
    feature_exists: bool,
) -> list[str]:
    """The reply's paragraphs from validated values and fixed sentences only; empty when nothing applies."""
    parts: list[str] = []
    if kind == "bug":
        body: list[str] = []
        if files:
            body.append(
                CODE_ONE.format(first=files[0]) if len(files) == 1 else CODE_TWO.format(first=files[0], second=files[1])
            )
        if missing:
            body.append(DETAILS_INTRO + "\n\n" + "\n".join(f"- {MISSING_ASKS[key]}" for key in missing))
        if body:
            parts = [THANKS, *body]
    elif kind == "feature" and feature_exists and pages:
        parts = [_pages_text("exists", pages)]
    elif kind == "question" and pages:
        parts = [_pages_text("question", pages)]
    elif kind == "docs" and pages:
        parts = [_pages_text("docs", pages)]
    if duplicates:
        related = (
            RELATED_ONE.format(first=duplicates[0])
            if len(duplicates) == 1
            else RELATED_TWO.format(first=duplicates[0], second=duplicates[1])
        )
        parts.append(related)
    return parts


def compose(parts: list[str]) -> str:
    """One comment from its parts, with the footer."""
    return "\n\n".join(parts) + FOOTER


def plan_new_issue(
    result: dict,
    *,
    number: int,
    is_owner: bool,
    paths: frozenset[str] = frozenset(),
    vetted: set[int] | frozenset[int] = frozenset(),
    author_replied: bool = False,
) -> Actions:
    """Turn the model's choices for a new issue into label changes and at most one comment.

    Args:
        result: The model's structured output: `kind`, `topics`, `duplicates`, `likely_files`, `docs_pages`,
            `missing_details` and `feature_exists`. Any may be malformed; anything invalid is dropped.
        number: This issue's number.
        is_owner: The repository owner opened it. Owner issues get labels only.
        paths: Every tracked file path.
        vetted: Issue numbers the owner wrote or commented on: the only ones a reply may link.
        author_replied: The issue's author commented while the model was running. The `comment` job has already
            run by then, so the details they gave count: ask for nothing and wait on the owner.

    Returns:
        The changes to make.
    """
    kind = result.get("kind")
    labels = valid_labels(kind, result.get("topics"))
    actions = Actions(add_labels=list(labels))
    if is_owner:
        return actions

    missing = valid_missing(result.get("missing_details")) if kind == "bug" and not author_replied else []
    actions.add_labels.append(WAITING if missing else NEEDS_REPLY)

    parts = compose_reply(
        kind,
        files=valid_files(result.get("likely_files"), paths) if kind == "bug" else [],
        pages=valid_pages(result.get("docs_pages")),
        missing=missing,
        duplicates=valid_duplicates(result.get("duplicates"), number=number, vetted=set(vetted)),
        feature_exists=result.get("feature_exists") is True,
    )
    if parts:
        actions.comments.append(compose(parts))
    return actions


def plan_reconcile(
    *,
    labels: set[str],
    comments: list[Comment],
    author: str,
    waiting_since: str | None,
    author_edited: bool,
    is_open: bool,
) -> Actions:
    """Set `needs reply` and `waiting response` from the issue's current state.

    Args:
        labels: The issue's current label names.
        comments: Every comment, oldest first.
        author: The login of the person who opened the issue.
        waiting_since: When `waiting response` was last added, or None if unknown.
        author_edited: This run was started by the author editing the issue body, which leaves no later trace.
        is_open: The issue is open now. Closing with a comment starts this run too, and a closed issue waits on nobody.

    Returns:
        The changes to make. Never a comment.
    """
    humans = [c for c in comments if not c.is_bot]
    since = waiting_since or ""
    author_active = author_edited or any(c.login == author and c.at > since for c in humans)

    actions = Actions()
    if author_edited:
        wants_reply: bool | None = True
    elif humans:
        wants_reply = not humans[-1].is_owner
    else:
        wants_reply = None
    if wants_reply is True and NEEDS_REPLY not in labels:
        actions.add_labels.append(NEEDS_REPLY)
    if wants_reply is False and NEEDS_REPLY in labels:
        actions.remove_labels.append(NEEDS_REPLY)

    owner_replied = wants_reply is False and is_open and humans[-1].login != author
    if owner_replied and WAITING not in labels:
        actions.add_labels.append(WAITING)
    if WAITING in labels and author_active and not owner_replied:
        actions.remove_labels.append(WAITING)
    if STALE in labels and (owner_replied or author_active or WAITING not in labels):
        actions.remove_labels.append(STALE)
    return actions


def plan_closed(*, labels: set[str]) -> Actions:
    """Take the reply labels off when an issue closes, so they list only open work.

    The comment job skips closed issues (except stale ones), so closing with a comment would otherwise leave them
    behind.

    Args:
        labels: The issue's current label names.

    Returns:
        The changes to make. Never a comment.
    """
    return Actions(remove_labels=[label for label in (NEEDS_REPLY, WAITING) if label in labels])


def gh_commands(actions: Actions, *, repo: str, number: int) -> list[tuple[list[str], str | None]]:
    """The gh invocations for a plan, each with the text to send on stdin, if any."""
    commands: list[tuple[list[str], str | None]] = []
    edit = ["gh", "issue", "edit", str(number), "-R", repo]
    if actions.add_labels:
        edit += ["--add-label", ",".join(actions.add_labels)]
    if actions.remove_labels:
        edit += ["--remove-label", ",".join(actions.remove_labels)]
    if actions.add_labels or actions.remove_labels:
        commands.append((edit, None))
    for body in actions.comments:
        commands.append((["gh", "issue", "comment", str(number), "-R", repo, "--body-file", "-"], body))
    return commands


def _gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def _repo_paths(repo: str) -> frozenset[str]:
    # Public data. If it can't be read, no path is named in a reply.
    try:
        return frozenset(_gh("api", f"repos/{repo}/git/trees/HEAD?recursive=1", "--jq", ".tree[].path").splitlines())
    except subprocess.CalledProcessError:
        return frozenset()


def _owner_took_part(repo: str, number: int) -> bool:
    """True for an issue (not a pull request) the owner opened or commented on. Anything unreadable is False."""
    try:
        issue = json.loads(_gh("api", f"repos/{repo}/issues/{number}"))
        if "pull_request" in issue:
            return False
        if issue.get("author_association") == "OWNER":
            return True
        associations = _gh(
            "api", f"repos/{repo}/issues/{number}/comments", "--paginate", "--jq", ".[].author_association"
        )
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        return False
    return "OWNER" in associations.split()


def _vetted_issues(repo: str, number: int, result: dict) -> set[int]:
    """The model's duplicate candidates that the owner took part in, so a stranger's issue is never linked."""
    candidates = result.get("duplicates")
    if not isinstance(candidates, list):
        return set()
    wanted = _unique([n for n in candidates if type(n) is int and n != number and n > 0])[:MAX_DUPLICATE_CANDIDATES]
    return {n for n in wanted if _owner_took_part(repo, n)}


def _comments(repo: str, number: int) -> list[Comment]:
    out = _gh(
        "api",
        f"repos/{repo}/issues/{number}/comments",
        "--paginate",
        "--jq",
        r".[] | [.user.login, .user.type, .author_association, .created_at, "
        r'((.body // "") | ascii_downcase | contains("@claude"))] | @tsv',
    )
    comments = []
    for line in out.splitlines():
        login, kind, association, at, for_the_agent = line.split("\t")
        # "@claude go" is the owner's request to the agent, not an answer to the author.
        if association == "OWNER" and for_the_agent == "true":
            continue
        comments.append(Comment(login=login, is_bot=kind == "Bot", is_owner=association == "OWNER", at=at))
    return sorted(comments, key=lambda c: c.at)


def _waiting_since(repo: str, number: int) -> str | None:
    out = _gh(
        "api",
        f"repos/{repo}/issues/{number}/events",
        "--paginate",
        "--jq",
        f'.[] | select(.event == "labeled" and .label.name == "{WAITING}") | .created_at',
    )
    stamps = out.split()
    return max(stamps) if stamps else None


def _author_commented(repo: str, number: int) -> bool:
    # Read now: the `comment` job may have run while the model did.
    author = _gh("api", f"repos/{repo}/issues/{number}", "--jq", ".user.login").strip()
    return any(c.login == author and not c.is_bot for c in _comments(repo, number))


def _is_open(repo: str, number: int) -> bool:
    # Read now: an issue closed with a comment is still open in that comment's event.
    return _gh("api", f"repos/{repo}/issues/{number}", "--jq", ".state").strip() == "open"


def _current_labels(repo: str, number: int) -> set[str]:
    # Read now, not from the event: a queued run's payload can predate the run that just moved the labels.
    out = _gh("issue", "view", str(number), "-R", repo, "--json", "labels", "--jq", "[.labels[].name]")
    return set(json.loads(out))


def main(argv: list[str]) -> int:
    """Run one subcommand against the issue named in the environment."""
    if len(argv) != 2 or argv[1] not in ("new", "comment", "closed"):
        print(__doc__, file=sys.stderr)
        return 2
    repo = os.environ["REPO"]
    number = int(os.environ["NUMBER"])
    is_owner = os.environ.get("AUTHOR_ASSOCIATION") == "OWNER"

    if argv[1] == "new":
        try:
            result = json.loads(os.environ.get("RESULT") or "{}")
        except json.JSONDecodeError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        actions = plan_new_issue(
            result,
            number=number,
            is_owner=is_owner,
            paths=_repo_paths(repo),
            vetted=_vetted_issues(repo, number, result) if not is_owner else set(),
            author_replied=not is_owner and _author_commented(repo, number),
        )
    elif argv[1] == "closed":
        actions = plan_closed(labels=_current_labels(repo, number))
    else:
        actions = plan_reconcile(
            labels=_current_labels(repo, number),
            comments=_comments(repo, number),
            author=os.environ["ISSUE_AUTHOR"],
            waiting_since=_waiting_since(repo, number),
            author_edited=os.environ.get("AUTHOR_EDITED") == "true",
            is_open=_is_open(repo, number),
        )

    print(f"#{number}: add {actions.add_labels}, remove {actions.remove_labels}, {len(actions.comments)} comment(s)")
    for command, stdin in gh_commands(actions, repo=repo, number=number):
        subprocess.run(command, input=stdin, check=True, text=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
