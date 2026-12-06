"""Applies the triage model's answer to an issue, and keeps the reply labels current as people comment.

The model reads untrusted issue text, has no tools and never writes to GitHub. This script does. Labels and
duplicate numbers come from allow-lists. The model's reply is posted only if `clean_reply` accepts all of it, and
that check allows rather than blocks: plain text, bare links to the docs site or this repo's issues, and inline
code that is a single path or name. A reply that fails is dropped whole, and the fixed request for missing details
is posted instead when there is one.

Labels:
    needs reply       someone other than the owner is waiting on the owner. The owner's next comment, or closing
                      the issue, clears it.
    waiting response  the bot asked the issue's author for details. The author's next comment swaps it for
                      needs reply; `.github/workflows/stale.yml` closes the issue if they never answer.

Usage (from .github/workflows/triage.yml):
    issue_bot.py new      env RESULT (the model's JSON), NUMBER, REPO, AUTHOR_ASSOCIATION
    issue_bot.py comment  env NUMBER, REPO, AUTHOR_ASSOCIATION (the comment author's), ISSUE_AUTHOR,
                          COMMENT_AUTHOR (logins)
    issue_bot.py closed   env NUMBER, REPO
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field

# The first four say what kind of issue it is; the rest say which feature or server. Order matters: the kind
# comes first, so when the model names more than MAX_TOPIC_LABELS, `bug` is never the one dropped.
TOPIC_LABELS = (
    "bug",
    "enhancement",
    "question",
    "documentation",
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
MAX_TOPIC_LABELS = 2
MAX_DUPLICATES = 3

FOOTER = "\n\n<sub>Automatic first look. The maintainer reads every issue and will follow up.</sub>\n"
MAX_REPLY_CHARS = 800
# Whitespace-separated words that look like a link must be one of these, exactly.
ALLOWED_LINK = re.compile(
    r"https://mediapreviewgenerator\.dev(?:/[a-z0-9-]+)*/?(?:#[a-z0-9-]+)?"
    r"|https://github\.com/stevezau/media_preview_generator/issues/\d+"
)
LINK_MARKERS = ("://", "//", "www.", "\\", "%")
# Inline code may only be a bare identifier, or a repo path (optionally at a line) that exists in the repo.
CODE_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
CODE_PATH = re.compile(r"(?P<path>(?:media_preview_generator|docs)/[A-Za-z0-9_./-]+|README\.md)(?::\d+(?:-\d+)?)?")
# What may be left once allowed links and inline code are removed. Prose has no use for a slash (a path, an image
# or an owner/name), an equals sign (an assignment), a flag, a name:tag, or the word install, and those are the
# shape of every command or image to fetch, whichever tool it names.
COMMAND_SHAPE = re.compile(r"[/=]|(?:^|\s)-{1,2}[A-Za-z]|\w:\w|\binstall\b", re.IGNORECASE | re.MULTILINE)
# Outside inline code and allowed links, nothing may look like a domain or file name (a download source).
# The TLD is any letter in any script, so a Cyrillic or other lookalike name still counts as a domain.
DOMAIN_LIKE = re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.[^\W\d_]{2,}\b")
# An indented line is a code block in Markdown.
INDENTED_LINE = re.compile(r"^(?:\t| {4,})\S", re.MULTILINE)
# Anything here drops the reply. Markdown links, images and HTML need [ ] < >; mentions need @; an entity such as
# &#64; needs an & directly before its name, so a spaced "Intro & Credits" is fine.
REJECT_REPLY = re.compile(
    r"[\[\]<>@]|&(?!\s)|```|~~~"
    r"|(?<![a-z])sk-|-----BEGIN|glpat-|\bAIza|\bxox|gh[pousr]_|github_pat_|AKIA|javascript:|data:|vbscript:"
    r"|\b(?:curl|wget|sudo|bash|zsh|powershell|iex|chmod|chown|npx|pipx|uvx|podman|ghcr\.io|docker\.io)\b"
    # Tools that only ever appear in a command. Not `find`, `go` or `git`, which are also ordinary words.
    r"|\b(?:kubectl|helm|terraform|ansible|perl|ruby|php|lua|awk|sed|xargs|mkfs|killall|systemctl|crontab|ssh|scp"
    r"|rsync|ncat|telnet|cargo|winget|choco|pip3?|uv|npm|pnpm|yarn|apt|apt-get|brew|gem)\b"
    # A package or image to fetch: install/pull/clone followed by a name with - _ . or / in it.
    r"|\b(?:install|pull|clone)\s+[\w.-]*[-_./][\w./-]*|\|\s*sh\b|\bsh\s+-c\b|\brm\s+-"
    r"|\bdocker\s+(?:run|pull|exec|compose|load)\b|\bpip3?\s+install\b|\b(?:npm|pnpm|yarn)\s+(?:i|install|add|dlx)\b"
    r"|\bpython3?\s+-|\bnode\s+-e\b|\bgit\s+clone\b|\b(?:apt|apt-get|brew)\s+install\b"
    r"|[\w.-]+/[\w.-]+#\d"
    # A commit hash: GitHub links it under this repo, and a fork's commit shows there too.
    r"|\b[0-9a-f]{7,40}\b"
    # An IP address, or a non-ASCII dot lookalike that would dodge DOMAIN_LIKE.
    r"|\b\d{1,3}(?:\.\d{1,3}){3}\b|[\u00b7\u0387\u02d9\u06d4\u0701\u0702\u2024\u2027\u2e31\u30fb"
    r"\u3002\ufe52\uff0e\uff61\uff65]"
    # A heading is how a fake notice would announce itself.
    r"|^#{1,6}\s"
    # A Setext heading underline, and a table row.
    r"|^[=-]+[ \t]*$|^[ \t]*\|"
    # The model has no reason to mention a secret, so a reply that does is asking for one. Leetspeak counts.
    r"|t[o0]k[e3]n|p[a4]ss?w[o0]rd|cr[e3]d[e3]nti[a4]l|secret|api\s*key",
    re.IGNORECASE | re.MULTILINE,
)
MAX_ISSUE_REFERENCES = 2
ISSUE_REFERENCE = re.compile(
    r"#\d+|\bGH-\d+|github\.com/[\w.-]+/[\w.-]+/(?:issues|pull|discussions)/\d+", re.IGNORECASE
)
# Invisible or combining characters that can hide a word from REJECT_REPLY or make text look like something else.
BAD_CATEGORIES = frozenset({"Cf", "Cs", "Co", "Cn", "Mn", "Me"})
BAD_CHARACTERS = frozenset("\u115f\u1160\u3164\uffa0\u2800")
VARIATION_SELECTORS = (range(0xFE00, 0xFE10), range(0xE0100, 0xE01F0))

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


def missing_details_text(missing: list[str]) -> str:
    """The fixed request for details, one bullet per key in `missing` (all must be MISSING_ASKS keys)."""
    asks = "\n".join(f"- {MISSING_ASKS[key]}" for key in missing)
    return f"Thanks for reporting this. To look into it, please add:\n\n{asks}"


def duplicate_text(numbers: list[int]) -> str:
    """The fixed possible-duplicate note. GitHub shows each linked issue's title and state."""
    links = "".join(f"- #{n}\n" for n in numbers)
    return (
        f"This might be the same as:\n\n{links}\n"
        "If it is, add your details there so they're in one place. If it's different, say how."
    )


def compose(parts: list[str]) -> str:
    """One comment from its parts, with the footer."""
    return "\n\n".join(parts) + FOOTER


def _bad_character(text: str) -> bool:
    for ch in text:
        category = unicodedata.category(ch)
        if category in BAD_CATEGORIES or (category == "Cc" and ch != "\n") or ch in BAD_CHARACTERS:
            return True
        if any(ord(ch) in selectors for selectors in VARIATION_SELECTORS):
            return True
    return False


def _links_allowed(text: str) -> bool:
    for word in text.split():
        core = word.strip(".,;:!?()'\"*_`")
        if any(marker in word.lower() for marker in LINK_MARKERS) and not ALLOWED_LINK.fullmatch(core):
            return False
    return True


def _code_allowed(text: str, paths: frozenset[str]) -> bool:
    if text.count("`") % 2:
        return False
    for span in text.split("`")[1::2]:
        if ".." in span:
            return False
        path = CODE_PATH.fullmatch(span)
        if not (CODE_IDENTIFIER.fullmatch(span) or (path and path.group("path") in paths)):
            return False
    return True


def _prose_allowed(text: str) -> bool:
    prose = ALLOWED_LINK.sub(" ", "".join(text.split("`")[0::2]))
    return not (INDENTED_LINE.search(text) or DOMAIN_LIKE.search(prose) or COMMAND_SHAPE.search(prose))


def _non_latin_letter(text: str) -> bool:
    # A Cyrillic or Greek lookalike can spell a word that matches nothing in REJECT_REPLY.
    return any(
        unicodedata.category(ch).startswith("L") and not unicodedata.name(ch, "").startswith("LATIN") for ch in text
    )


def clean_reply(reply: object, paths: frozenset[str] = frozenset()) -> str | None:
    """The model's reply if it is safe to post as-is, else None. Never edits it beyond NFKC folding.

    Every check runs on the NFKC-folded text, so fullwidth, circled, mathematical and similar lookalikes are
    judged as the plain characters they imitate, and that folded text is what gets posted.

    Args:
        reply: The model's `reply` value, possibly malformed.
        paths: Every tracked file path in the repository. Inline code may name only one of these.

    Returns:
        The folded, stripped reply, or None unless it is non-empty, within MAX_REPLY_CHARS, free of invisible
        characters and of letters outside Latin script, free of everything in REJECT_REPLY, at most
        MAX_ISSUE_REFERENCES issue references, its links all match ALLOWED_LINK, its inline code is a plain
        identifier or one path in `paths`, no line is indented as code, and nothing else looks like a domain, a
        file name or a command (COMMAND_SHAPE).
    """
    if not isinstance(reply, str):
        return None
    text = unicodedata.normalize("NFKC", reply).strip()
    if not text or len(text) > MAX_REPLY_CHARS or _bad_character(text) or _non_latin_letter(text):
        return None
    if REJECT_REPLY.search(text) or len(ISSUE_REFERENCE.findall(text)) > MAX_ISSUE_REFERENCES:
        return None
    if not _links_allowed(text) or not _code_allowed(text, paths) or not _prose_allowed(text):
        return None
    return text


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _unique(items: list) -> list:
    return list(dict.fromkeys(items))


def plan_new_issue(
    result: dict,
    *,
    number: int,
    is_owner: bool,
    known_issues: set[int],
    paths: frozenset[str] = frozenset(),
    author_replied: bool = False,
) -> Actions:
    """Turn the model's answer for a new issue into label changes and at most one comment.

    Args:
        result: The model's structured output: `labels`, `missing`, `duplicates` and `reply`. Any may be malformed.
        number: This issue's number.
        is_owner: The repository owner opened it. Owner issues get topic labels only.
        known_issues: Every issue number in the repository (pull requests excluded).
        paths: Every tracked file path, for the reply's inline code.
        author_replied: The issue's author commented while the model was running. The `comment` job has already
            run by then, so the details they gave count: ask for nothing and wait on the owner.

    Returns:
        The changes to make.
    """
    named = {name for name in _strings(result.get("labels")) if name in TOPIC_LABELS}
    labels = sorted(named, key=TOPIC_LABELS.index)[:MAX_TOPIC_LABELS]
    actions = Actions(add_labels=list(labels))
    if is_owner:
        return actions

    missing = _unique([key for key in _strings(result.get("missing")) if key in MISSING_ASKS])
    asking = "bug" in labels and bool(missing) and not author_replied
    actions.add_labels.append(WAITING if asking else NEEDS_REPLY)

    parts: list[str] = []
    reply = clean_reply(result.get("reply"), paths)
    if reply:
        parts.append(reply)
    elif asking:
        parts.append(missing_details_text(missing))

    raw = result.get("duplicates")
    candidates = raw if isinstance(raw, list) else []
    # bool is an int subclass; True would otherwise read as issue #1.
    duplicates = _unique([n for n in candidates if type(n) is int and n != number and n in known_issues])
    if duplicates[:MAX_DUPLICATES]:
        parts.append(duplicate_text(duplicates[:MAX_DUPLICATES]))

    if parts:
        actions.comments.append(compose(parts))
    return actions


def plan_comment(*, is_owner: bool, is_issue_author: bool, labels: set[str]) -> Actions:
    """Move the reply labels when a person comments on an open issue.

    Args:
        is_owner: The repository owner wrote the comment.
        is_issue_author: The comment's author opened the issue.
        labels: The issue's current label names.

    Returns:
        The changes to make. Never a comment.
    """
    if is_owner:
        return Actions(remove_labels=[NEEDS_REPLY] if NEEDS_REPLY in labels else [])
    return Actions(
        add_labels=[] if NEEDS_REPLY in labels else [NEEDS_REPLY],
        remove_labels=[name for name in (WAITING, STALE) if name in labels] if is_issue_author else [],
    )


def plan_closed(*, labels: set[str]) -> Actions:
    """Clear the alert when an issue closes, so `needs reply` lists only open work.

    The comment job skips closed issues (except stale ones), so closing with a comment would otherwise leave the
    label behind.

    Args:
        labels: The issue's current label names.

    Returns:
        The changes to make. Never a comment.
    """
    return Actions(remove_labels=[NEEDS_REPLY] if NEEDS_REPLY in labels else [])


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


def _known_issues(repo: str) -> set[int]:
    out = subprocess.run(
        ["gh", "issue", "list", "-R", repo, "--state", "all", "--limit", "5000", "--json", "number"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return {item["number"] for item in json.loads(out)}


def _repo_paths(repo: str) -> frozenset[str]:
    # Public data. If it can't be read, no inline path is allowed and a reply that has one is dropped.
    try:
        out = subprocess.run(
            ["gh", "api", f"repos/{repo}/git/trees/HEAD?recursive=1", "--jq", ".tree[].path"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except subprocess.CalledProcessError:
        return frozenset()
    return frozenset(out.splitlines())


def _author_commented(repo: str, number: int) -> bool:
    # Read now: the `comment` job may have run while the model did.
    def gh(*args: str) -> str:
        return subprocess.run(["gh", "api", *args], check=True, capture_output=True, text=True).stdout

    author = gh(f"repos/{repo}/issues/{number}", "--jq", ".user.login").strip()
    commenters = gh(f"repos/{repo}/issues/{number}/comments", "--paginate", "--jq", ".[].user.login").split()
    return author in commenters


def _current_labels(repo: str, number: int) -> set[str]:
    # Read now, not from the event: a queued run's payload can predate the run that just moved the labels.
    out = subprocess.run(
        ["gh", "issue", "view", str(number), "-R", repo, "--json", "labels", "--jq", "[.labels[].name]"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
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
            known_issues=_known_issues(repo),
            paths=_repo_paths(repo),
            author_replied=not is_owner and _author_commented(repo, number),
        )
    elif argv[1] == "closed":
        actions = plan_closed(labels=_current_labels(repo, number))
    else:
        is_issue_author = os.environ.get("ISSUE_AUTHOR", "") == os.environ.get("COMMENT_AUTHOR", "-")
        actions = plan_comment(is_owner=is_owner, is_issue_author=is_issue_author, labels=_current_labels(repo, number))

    print(f"#{number}: add {actions.add_labels}, remove {actions.remove_labels}, {len(actions.comments)} comment(s)")
    for command, stdin in gh_commands(actions, repo=repo, number=number):
        subprocess.run(command, input=stdin, check=True, text=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
