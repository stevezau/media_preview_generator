#!/usr/bin/env python3
"""PreToolUse (Bash and GitHub MCP tools): refuse a command that merges a pull request or pushes to a protected branch.

This is a speed bump, not a security boundary. A determined command (an alias, a script file, a different binary)
gets past it, and it is deliberately over-broad on strings: it searches the whole command text, so
`echo "git push origin main" > notes.txt` is denied too. The boundary is server side: the repository ruleset and
the required `ai-review (dev)` and `ai-review (main)` checks.

Denied (exit 2, one line on stderr): `gh pr merge` (the words `gh`, `pr`, `merge` in order in one command, with global
flags between them; text inside a quoted argument doesn't count) and `gh pr review` (`review` is the first word after
`pr` that isn't a flag, so `gh pr list --search review` passes); `gh api` on a path
ending in /merge or /merges, a GraphQL merge mutation, or a label change through GraphQL (`addLabelsToLabelable` or
`labelIds`, since label IDs hide the label's name); a `gh api graphql` query read from a file, or `--input` on a
/labels path (the guard can't read the payload); a write (an explicit non-GET method, or `-f`, `-F`, `--field`,
`--raw-field` or `--input`) to an admin path (rulesets, rules, branch protection, Actions secrets, variables and
permissions, environments, bypass requests, collaborators, hooks, keys, transfer, a workflow rerun, `.github`,
`.claude` or `.agents` contents, or the bare repo path that holds the repo settings). Quotes are stripped before these
checks, so `mer''ge` is still a merge.

Every other `gh api` write is refused too: `gh api` is an allowlist that fails closed. A call the guard can't fully
parse is refused: an unknown flag, a short-flag cluster with an unknown letter, more than one endpoint, a path segment
that isn't `[\\w.-]+` (or `{owner}`, `{repo}`, `{branch}`), a `#`, `%`, `$` or backtick in the endpoint, or a write
with no endpoint. Reads pass: no method other than GET, no field flag without an explicit GET (gh turns fields into a
POST), no `--input`. GraphQL (`graphql`, `/graphql`, `graphql/`) passes when `mutation` appears nowhere in the
command (any case, any word order) and every field value is a plain literal (no `$`, backtick or leading `@`). The
writes that pass: POST on an issue's or a pull request's comments (and a review comment's replies); PATCH or DELETE
on an issue comment; PATCH on a pull request when every field is `title` or `body` (agents edit pull request text
this way because `gh pr edit` is broken here). Contents, refs, reviews, labels, check runs, merges and every GraphQL
mutation are refused. So are `gh alias set` and `gh alias import`, and a variable as the command word before `api`.

Out of scope, and the reason this stays a speed bump: string matching can't see shell expansion, so
`$(...)`, a script file or a different binary gets past it, and so does any other gh write command (repo delete,
secret set, workflow run, `pr close`, `pr edit --base`, release create) and curl to api.github.com. The GitHub
ruleset and the `ai-review` checks are the boundary.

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
GH_PR_MERGE = re.compile(r"\bgh\b.*?\bpr\b.*?\bmerge\b")
GH_API_MERGE = re.compile(r"\bgh\b[^\n]*?\bapi\b[^\n]*?/merges?(?:/?(?![\w/.-]))")
GH_GRAPHQL_LABEL = re.compile(r"\bgh\b.*?\bapi\b.*?(?:addLabelsToLabelable|labelIds)", re.DOTALL)
GH_API = re.compile(r"\bgh\b[^\n]*?\bapi\b")
GH_GRAPHQL = re.compile(r"\bgraphql\b", re.I)
GH_MUTATION = re.compile(r"\bmutation\b", re.I)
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
# `gh api` flags (pflag): these letters take a value, the rest of the word or the next word; `i` takes none.
GH_API_SHORT_WITH_VALUE = set("XfFHqtp")
GH_API_SHORT_FLAGS = {"i"}
GH_API_LONG_WITH_VALUE = {
    "--method", "--field", "--raw-field", "--header", "--jq", "--template", "--hostname", "--cache", "--preview",
    "--input",
}  # fmt: skip
GH_API_LONG_FLAGS = {"--paginate", "--slurp", "--include", "--silent", "--verbose"}
GH_API_FIELD_FLAGS = {"f", "F", "--field", "--raw-field"}
GH_API_SEGMENT = re.compile(r"[\w.-]+|\{owner\}|\{repo\}|\{branch\}")
REPO_PATH = r"repos/[^/]+/[^/]+/"
# The writes agents make through `gh api`, by method: comments and review-comment replies.
GH_API_ALLOWED_WRITES = {
    "POST": re.compile(REPO_PATH + r"(?:issues/\d+/comments|pulls/\d+/comments(?:/\d+/replies)?)", re.I),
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
    """`merge` when `gh`, `pr` and `merge` appear in that order; `review` when `review` is the first non-flag word
    after `pr`, so a search for the word doesn't count."""
    for index, word in enumerate(words):
        if is_command(word, "gh"):
            rest = words[index + 1 :]
            if "pr" not in rest:
                continue
            after = rest[rest.index("pr") + 1 :]
            if "merge" in after:
                return "merge"
            args = iter(after)
            for arg in args:
                if arg in ("-R", "--repo"):
                    next(args, None)
                elif not arg.startswith("-"):
                    if arg == "review":
                        return "review"
                    break
    return None


class ApiCall:
    """One `gh api` call's words, read like gh does (pflag). `unparsed` says why the guard can't read it."""

    def __init__(self, words: list[str], fragment: bool = False) -> None:
        self.method: str | None = None
        self.field_keys: list[str] = []
        self.field_values: list[str] = []
        self.has_input = False
        self.positionals: list[str] = []
        self.unparsed: str | None = None
        self.fragment = fragment
        args = iter(words)
        for word in args:
            if word == "--":
                self.positionals.extend(args)
            elif word.startswith("--"):
                self.long_option(word, args)
            elif word.startswith("-") and len(word) > 1:
                self.short_cluster(word, args)
            else:
                self.positionals.append(word)

    def option(self, name: str, value: str) -> None:
        if name in ("X", "--method"):
            self.method = value
        elif name in GH_API_FIELD_FLAGS:
            key, _, field = value.partition("=")
            self.field_keys.append(key)
            self.field_values.append(field)
        elif name == "--input":
            self.has_input = True

    def long_option(self, word: str, args) -> None:
        name, equals, value = word.partition("=")
        if name in GH_API_LONG_FLAGS:
            return
        if name not in GH_API_LONG_WITH_VALUE:
            self.unparsed = f"the flag {name}"
        else:
            self.option(name, value if equals else next(args, ""))

    def short_cluster(self, word: str, args) -> None:
        for position, letter in enumerate(word[1:], 1):
            if letter in GH_API_SHORT_WITH_VALUE:
                self.option(letter, word[position + 1 :] or next(args, ""))
                return
            if letter not in GH_API_SHORT_FLAGS:
                self.unparsed = f"the flag {word}"
                return

    @property
    def writes(self) -> bool:
        return self.verb != "GET" or self.has_input

    @property
    def verb(self) -> str:
        return (self.method or ("POST" if self.field_keys or self.has_input else "GET")).upper()

    @property
    def endpoint(self) -> str | None:
        """The endpoint, or None when there isn't exactly one. A fragment cut at a quote may carry extra words."""
        if self.fragment and self.positionals:
            return self.positionals[0]
        return self.positionals[0] if len(self.positionals) == 1 else None


def endpoint_problem(endpoint: str) -> str | None:
    """Why the guard can't trust this endpoint's path, or None. Every segment must be a plain name."""
    if re.search(r"[#$`\\]", endpoint):
        return "a character in the path it can't read"
    path = endpoint.partition("?")[0].strip("/")
    if "%" in path:
        return "a percent escape in the path"
    segments = path.split("/")
    if not all(GH_API_SEGMENT.fullmatch(segment) and segment not in (".", "..") for segment in segments):
        return "a path segment it can't read"
    return None


def gh_api_write_problem(words: list[str], fragment: bool = False) -> str | None:
    """Why this `gh api` call (the words after `api`) is refused under the allowlist, or None when it is allowed."""
    call = ApiCall(words, fragment)
    if call.unparsed:
        return f"a gh api call with {call.unparsed}, which the guard can't read"
    raw = call.endpoint
    if raw is None:
        return "a gh api write with no single endpoint" if call.writes else None
    if problem := endpoint_problem(raw):
        return f"a gh api call with {problem}"
    endpoint = raw.partition("?")[0].strip("/")
    if endpoint.casefold() == "graphql":
        if call.has_input or any(v.startswith("@") or "$" in v or "`" in v for v in call.field_values):
            return "a GraphQL query the guard can't read"
        return None  # a mutation is caught on the whole command text
    verb = call.verb
    # An explicit GET sends fields as query parameters; only a body from a file can still write.
    if not call.writes:
        return None
    allowed = GH_API_ALLOWED_WRITES.get(verb)
    if allowed and allowed.fullmatch(endpoint):
        return None
    if verb == "PATCH" and not call.has_input and GH_API_PULL_REQUEST.fullmatch(endpoint):
        if set(call.field_keys) <= GH_API_PULL_REQUEST_TEXT_FIELDS:
            return None
    return f"a gh api {verb} to {endpoint}: agents may write only comments and a pull request's title or body"


def gh_api(words: list[str], fragment: bool = False) -> str | None:
    """Check each `gh api` call, and `gh alias` edits, in one command's words."""
    for index, word in enumerate(words):
        if word.startswith("$") and words[index + 1 : index + 2] == ["api"]:
            return "a gh api call through a shell variable"
        if not is_command(word, "gh"):
            continue
        rest = iter(words[index + 1 :])
        for arg in rest:
            if arg in ("-R", "--repo", "--hostname"):
                next(rest, None)
            elif not arg.startswith("-"):
                if arg == "api":
                    return gh_api_write_problem(list(rest), fragment)
                if arg == "alias" and next(rest, "") in ("set", "import"):
                    return "a gh alias, which can hide a gh api write"
                break
    return None


def segment_problem(segment: str, cwd: str, depth: int, moved: bool) -> str | None:
    """What one command segment does that the owner reserves, or None."""
    try:
        words = shlex.split(segment)
    except ValueError:
        # A quote opened or closed in another segment (`bash -lc "cd x && git push ..."`): search the text, and drop
        # the quotes for the push check.
        if GH_PR_MERGE.search(segment):
            return "gh pr merge"
        plain = QUOTES.sub("", segment).split()
        if verb := gh_pr_merge_or_review(plain):
            return f"gh pr {verb}"
        return gh_api(plain, fragment=True) or git_push(plain, cwd, moved)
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
    if GH_GRAPHQL.search(text) and GH_MUTATION.search(text):
        return "a GraphQL mutation through gh api"
    if GH_GRAPHQL.search(text) and re.search(r"[`$]", text):
        return "a GraphQL query the guard can't read"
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
