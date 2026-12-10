#!/usr/bin/env python3
"""PreToolUse (Bash and GitHub MCP tools): refuse a command that merges a pull request or pushes to a protected branch.

This is a speed bump, not a security boundary. A determined command (an alias, a script file, a different binary)
gets past it, and it is deliberately over-broad on strings: it searches the whole command text, so
`echo "git push origin main" > notes.txt` is denied too. The boundary is server side: the repository ruleset and
the required `ai-review (dev)` and `ai-review (main)` checks.

Denied (exit 2, one line on stderr): `gh pr merge` and `gh pr review` (the words `gh`, `pr`, `merge` or `review` in
order in one command, with global flags between them; text inside a quoted argument doesn't count); `gh api` on a path
ending in /merge or /merges, a GraphQL merge mutation, or a label change through GraphQL (`addLabelsToLabelable` or
`labelIds`, since label IDs hide the label's name); a `gh api graphql` query read from a file, or `--input` on a
/labels path (the guard can't read the payload); a write (an explicit non-GET method, or `-f`, `-F`, `--field`,
`--raw-field` or `--input`) to an admin path (rulesets, rules, branch protection, Actions secrets, variables and
permissions, environments, bypass requests, collaborators, hooks, keys, transfer, a workflow rerun, `.github`,
`.claude` or `.agents` contents, or the bare repo path that holds the repo settings). Quotes are stripped before these
checks, so `mer''ge` is still a merge.

Every other `gh api` write is refused too: `gh api` is an allowlist. Reads pass: no method other than GET, no field
flag without an explicit GET (gh turns fields into a POST), no `--input`; and GraphQL with no `mutation` in the
command. The writes that pass: POST on an issue's or a pull request's comments (and a review comment's replies) and
on check-runs; PATCH or DELETE on an issue comment; PATCH on a pull request when every field is `title` or `body`
(agents edit pull request text this way because `gh pr edit` is broken here). Contents, refs, reviews, labels,
merges and every GraphQL mutation are refused.

Also denied: applying the `ai-review-override` label (any letter case); `git push` that
forces, mirrors, prunes, pushes all branches, uses a wildcard refspec, names a protected branch (dev, main, master)
as the destination, or names no branch (or `HEAD`) while the current branch is protected or a `cd` earlier in the
command hides the branch.

An MCP tool (the settings matcher is `mcp__.*`) whose name ends in `merge_pull_request`,
`pull_request_review_write` or `delete_repository` is denied under any server. Otherwise it is checked here only
when its name, casefolded, contains `github` or its server segment (between `mcp__` and the next `__`) is `gh`; any
other MCP tool exits 0 at once. Such a call is denied when the name ends in `push_files`, `create_or_update_file` or
`delete_file`, or when a label field of its input holds the override label (a body or comment that only mentions it is
allowed). The label walk is key-based, so known gaps remain: the label inside a
JSON string under another key, and GraphQL `labelIds`.

Everything else exits 0. A missing or odd payload fails open.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from pathlib import Path

from _hooklib import read_payload

OVERRIDE_LABEL = "ai-review-override"
# GitHub MCP tools the settings deny list names under `mcp__github__`; a server under another prefix is caught here.
MCP_WRITE_TOOLS = ("push_files", "create_or_update_file", "delete_file")
# Denied on any server: the same tool under another prefix (a plugin's) is the same write.
MCP_ANY_SERVER_TOOLS = ("merge_pull_request", "pull_request_review_write", "delete_repository")
PROTECTED = {"dev", "main", "master"}
FORCE_FLAGS = {"-f", "--force", "--force-if-includes", "--mirror", "--all"}
VALUE_OPTIONS = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
# git global options that take their value as the next word.
GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
# A command segment ends at one of these. Quotes are not boundaries, so `sh -c '...'` and `$(...)` are searched too.
SEPARATORS = re.compile(r"[;&|\n`()]+")
GH_PR_MERGE_OR_REVIEW = re.compile(r"\bgh\b.*?\bpr\b.*?\b(merge|review)\b")
GH_API_MERGE = re.compile(r"\bgh\b[^\n]*?\bapi\b[^\n]*?/merges?(?:/?(?![\w/.-]))")
GH_GRAPHQL_LABEL = re.compile(r"\bgh\b.*?\bapi\b.*?(?:addLabelsToLabelable|labelIds)", re.DOTALL)
GH_API = re.compile(r"\bgh\b[^\n]*?\bapi\b")
GH_GRAPHQL_MUTATION = re.compile(r"\bapi\b.*?\bgraphql\b.*?\bmutation\b", re.I | re.DOTALL)
GH_GRAPHQL_FILE = re.compile(r"\bapi\b\s+graphql\b.*?(?:=@|--input)", re.DOTALL)
GH_API_LABELS_INPUT = re.compile(r"/labels\b.*?--input|--input.*?/labels\b", re.DOTALL)
GH_API_WRITE = re.compile(r"(?:^|\s)(?:(?:-X|--method)[\s=]*(?!GET\b)[A-Za-z]|-[fF]|--field|--raw-field|--input)", re.I)
GH_API_ADMIN_PATH = re.compile(
    r"/(?:rulesets|rules/|branches/[^/\s]+/protection|actions/(?:secrets|variables|permissions)|environments"
    r"|bypass-requests|collaborators|hooks|keys|transfer|actions/runs/\d+/rerun|contents/\.(?:github|claude|agents))"
    r"(?![\w-])|\brepos/[^/\s]+/[^/\s]+(?=\s|$)",
    re.I,
)
GH_GRAPHQL_MERGE = re.compile(r"\bgh\b.*?\bapi\b.*?(?:mergePullRequest|enablePullRequestAutoMerge)", re.DOTALL)
# `gh api` options that take their value as the next word.
GH_API_VALUE_OPTIONS = {"-H", "--header", "-q", "--jq", "-t", "--template", "--hostname", "--cache", "-p", "--preview"}
GH_API_FIELD_OPTIONS = {"-f", "-F", "--field", "--raw-field"}
REPO_PATH = r"repos/[^/]+/[^/]+/"
# The writes agents make through `gh api`, by method: comments, review-comment replies, check runs.
GH_API_ALLOWED_WRITES = {
    "POST": re.compile(REPO_PATH + r"(?:issues/\d+/comments|pulls/\d+/comments(?:/\d+/replies)?|check-runs)", re.I),
    "PATCH": re.compile(REPO_PATH + r"issues/comments/\d+", re.I),
    "DELETE": re.compile(REPO_PATH + r"issues/comments/\d+", re.I),
}
GH_API_PULL_REQUEST = re.compile(REPO_PATH + r"pulls/\d+", re.I)
GH_API_PULL_REQUEST_TEXT_FIELDS = {"title", "body"}
# `cd x && git push origin HEAD` pushes whatever branch x has, which can't be known here.
DIRECTORY_CHANGE = re.compile(r"(?<![\w./-])(?:cd|pushd)\s")
QUOTES = re.compile(r"[\"']")


def destination(refspec: str) -> str:
    """The branch a refspec pushes to: the part after `:`, without `+`, `refs/` or `heads/`.

    Git reads `heads/dev` as refs/heads/dev; `refs/tags/dev` and `tags/dev` keep their `tags/` and are not a branch.
    """
    dest = refspec.rpartition(":")[2].removeprefix("+")
    return dest.removeprefix("refs/").removeprefix("heads/")


def current_branch(directory: str) -> str | None:
    """The checked-out branch in `directory`, or None when git can't say."""
    try:
        done = subprocess.run(
            ["git", "-C", directory, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def push_problem(global_options: list[str], arguments: list[str], cwd: str, moved: bool = False) -> str | None:
    """Why this `git push` is refused, or None when it is allowed."""
    positionals: list[str] = []
    tags_only = remote_given = False
    args = iter(arguments)
    for arg in args:
        if arg in FORCE_FLAGS or arg.startswith("--force-with-lease"):
            return "a force push"
        if re.fullmatch(r"-[A-Za-z]+", arg) and "f" in arg:
            return "a force push"
        if arg == "--prune":
            return "a push with --prune"
        if arg == "--tags":
            tags_only = True
        elif arg == "--repo" or arg.startswith("--repo="):
            remote_given = True  # --repo supplies the remote, so every positional is a refspec
            if arg == "--repo":
                next(args, None)
        elif arg in VALUE_OPTIONS:
            next(args, None)
        elif arg.startswith("-"):
            continue
        else:
            positionals.append(arg)
    refspecs = positionals if remote_given else positionals[1:]
    directory = cwd
    options = iter(global_options)
    for option in options:
        if option == "-C":
            directory = str(Path(cwd, next(options, "")))
        elif option in GIT_VALUE_OPTIONS:
            next(options, None)
    for refspec in refspecs:
        if refspec.startswith("+"):
            return "a force push"
        if "*" in refspec:
            return "a wildcard push"
        dest = destination(refspec)
        if dest in {"HEAD", "@"} and ":" not in refspec:
            if moved:
                return "a push of HEAD after a directory change"
            dest = current_branch(directory) or ""
        if dest in PROTECTED:
            return f"a push to {dest}"
    if not refspecs and not tags_only:
        if moved:
            return "a push with no branch after a directory change"
        branch = current_branch(directory)
        if branch in PROTECTED:
            return f"a push of {branch}"
    return None


def git_push(words: list[str], cwd: str, moved: bool) -> str | None:
    """Check each `git ... push` in one command's words."""
    for index, word in enumerate(words):
        if not is_command(word, "git"):
            continue
        rest = words[index + 1 :]
        position = 0
        while position < len(rest) and rest[position].startswith("-"):
            position += 2 if rest[position] in GIT_VALUE_OPTIONS else 1
        if position < len(rest) and rest[position] == "push":
            if problem := push_problem(rest[:position], rest[position + 1 :], cwd, moved):
                return problem
    return None


def is_command(word: str, name: str) -> bool:
    """True for `name`, `/usr/bin/name` and `\\name`."""
    return word.lstrip("\\").rsplit("/", 1)[-1] == name


def gh_pr_merge_or_review(words: list[str]) -> str | None:
    """`merge` or `review` when the words `gh`, `pr` and that word appear in that order, as whole words."""
    for index, word in enumerate(words):
        if is_command(word, "gh"):
            rest = words[index + 1 :]
            if "pr" in rest:
                after = rest[rest.index("pr") + 1 :]
                for verb in ("merge", "review"):
                    if verb in after:
                        return verb
    return None


def api_call(words: list[str]) -> tuple[str | None, list[str], bool, str | None]:
    """The method, field keys, whether `--input` is used, and the endpoint of one `gh api` call's words."""
    method: str | None = None
    keys: list[str] = []
    has_input = False
    endpoint: str | None = None
    args = iter(words)
    for word in args:
        if word in ("-X", "--method"):
            method = next(args, "")
        elif word.startswith("--method="):
            method = word.partition("=")[2]
        elif word.startswith("-X"):
            method = word[2:]
        elif word in GH_API_FIELD_OPTIONS:
            keys.append(next(args, "").partition("=")[0])
        elif word.startswith(("--field=", "--raw-field=")):
            keys.append(word.partition("=")[2].partition("=")[0])
        elif re.match(r"-[fF]", word):
            keys.append(word[2:].partition("=")[0])
        elif word == "--input" or word.startswith("--input="):
            has_input = True
        elif word in GH_API_VALUE_OPTIONS:
            next(args, None)
        elif not word.startswith("-") and endpoint is None:
            endpoint = word.partition("?")[0].strip("/")
    return method, keys, has_input, endpoint


def gh_api_write_problem(words: list[str]) -> str | None:
    """Why this `gh api` call (the words after `api`) is refused under the allowlist, or None when it is allowed."""
    method, keys, has_input, endpoint = api_call(words)
    if endpoint is None or endpoint == "graphql":
        return None  # a GraphQL mutation is caught on the whole command text
    verb = (method or ("POST" if keys or has_input else "GET")).upper()
    # An explicit GET sends fields as query parameters; only a body from a file can still write.
    if verb == "GET" and not has_input:
        return None
    allowed = GH_API_ALLOWED_WRITES.get(verb)
    if allowed and allowed.fullmatch(endpoint):
        return None
    if verb == "PATCH" and not has_input and GH_API_PULL_REQUEST.fullmatch(endpoint):
        if set(keys) <= GH_API_PULL_REQUEST_TEXT_FIELDS:
            return None
    return (
        f"a gh api {verb} to {endpoint}: agents may write only comments, check runs and a pull request's title or body"
    )


def gh_api(words: list[str]) -> str | None:
    """Check each `gh api` call in one command's words."""
    for index, word in enumerate(words):
        if not is_command(word, "gh"):
            continue
        rest = iter(words[index + 1 :])
        for arg in rest:
            if arg in ("-R", "--repo", "--hostname"):
                next(rest, None)
            elif not arg.startswith("-"):
                if arg == "api":
                    return gh_api_write_problem(list(rest))
                break
    return None


def segment_problem(segment: str, cwd: str, depth: int, moved: bool) -> str | None:
    """What one command segment does that the owner reserves, or None."""
    try:
        words = shlex.split(segment)
    except ValueError:
        # A quote opened or closed in another segment (`bash -lc "cd x && git push ..."`): search the text, and drop
        # the quotes for the push check.
        if found := GH_PR_MERGE_OR_REVIEW.search(segment):
            return f"gh pr {found.group(1)}"
        plain = QUOTES.sub("", segment).split()
        return gh_api(plain) or git_push(plain, cwd, moved)
    if verb := gh_pr_merge_or_review(words):
        return f"gh pr {verb}"
    if problem := gh_api(words) or git_push(words, cwd, moved):
        return problem
    if depth < 3:
        # A word with spaces is a command inside a string: `sh -c 'git push origin main'`.
        for word in words:
            if " " in word and (problem := command_problem(word, cwd, depth + 1, moved)):
                return problem
    return None


def command_problem(command: str, cwd: str, depth: int = 0, moved: bool = False) -> str | None:
    moved = moved or bool(DIRECTORY_CHANGE.search(command))
    for segment in SEPARATORS.split(command):
        if problem := segment_problem(segment, cwd, depth, moved):
            return problem
    return None


def gh_api_problem(text: str) -> str | None:
    """What a `gh api` call does that the owner reserves, or None. `text` has its quotes stripped."""
    if not GH_API.search(text):
        return None
    if GH_API_MERGE.search(text) or GH_GRAPHQL_MERGE.search(text) or GH_GRAPHQL_LABEL.search(text):
        return "a merge or label change through gh api"
    if GH_GRAPHQL_MUTATION.search(text):
        return "a GraphQL mutation through gh api"
    if GH_GRAPHQL_FILE.search(text) or GH_API_LABELS_INPUT.search(text):
        return "a gh api payload the guard can't read"
    if GH_API_WRITE.search(text) and GH_API_ADMIN_PATH.search(text):
        return "a ruleset, settings, secret or workflow change through gh api"
    return None


def blocked(command: str, cwd: str) -> str | None:
    """What this command would do that the owner reserves, or None."""
    command = command.replace("\\\n", " ")
    text = QUOTES.sub("", command)
    if problem := gh_api_problem(text):
        return problem
    folded = text.casefold()
    if OVERRIDE_LABEL in folded and "label" in folded:
        return "the ai-review-override label"
    return command_problem(command, cwd)


def names_override_label(value: object, in_label: bool = False) -> bool:
    """True when a value under a key with "label" in its name holds the override label; other fields may mention it."""
    if isinstance(value, str):
        return in_label and OVERRIDE_LABEL in value.casefold()
    if isinstance(value, dict):
        return any(
            names_override_label(item, in_label or "label" in str(key).casefold()) for key, item in value.items()
        )
    if isinstance(value, list):
        return any(names_override_label(item, in_label) for item in value)
    return False


def deny(what: str) -> int:
    print(
        f"Blocked {what}. Merging, reviews, force pushes, pushes to dev or main, and the {OVERRIDE_LABEL} label are "
        "the owner's. Push a branch and open a PR.",
        file=sys.stderr,
    )
    return 2


def main() -> int:
    payload = read_payload()
    tool_name = payload.get("tool_name")
    if isinstance(tool_name, str) and tool_name.startswith("mcp__"):
        server = tool_name.split("__")[1]
        if tool_name.endswith(MCP_ANY_SERVER_TOOLS):
            return deny(f"the tool {tool_name}")
        if "github" not in tool_name.casefold() and server.casefold() != "gh":
            return 0
        if tool_name.endswith(MCP_WRITE_TOOLS):
            return deny(f"the GitHub tool {tool_name}")
        if names_override_label(payload.get("tool_input")):
            return deny("applying the ai-review-override label")
        return 0
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return 0
    cwd = payload.get("cwd")
    what = blocked(command, cwd if isinstance(cwd, str) and cwd else str(Path.cwd()))
    return 0 if what is None else deny(what)


if __name__ == "__main__":
    sys.exit(main())
