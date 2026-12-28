#!/usr/bin/env python3
"""PreToolUse (Bash and GitHub MCP tools): agents merge into `dev` only, and leave what is the owner's to the owner.

This is a speed bump, not a security boundary: an alias, a script file, a shell function, curl or a variable that holds
the whole command gets past it. The boundary is server side: the repository rulesets and the required `ai-review (dev)`
and `ai-review (main)` checks. It is over-broad on strings: text in quotes or a heredoc is read as commands too (it may
be for `sh -c`), so `echo "git push origin main" > notes.txt` is denied. Write such text with the Edit or Write tool.

A command is read the way a shell reads it (`ShellText`), so quotes, `$(...)`, backticks, comments, redirects and
heredocs neither hide a call nor end it early, and each call is judged on its own.

Denied (exit 2, one line on stderr):

- `gh pr merge`, unless the whole command is `gh pr merge <number>` with only `--merge`, `--squash`, `--auto` or
  `--delete-branch`, and GitHub says the pull request goes into `dev`. Nothing may stand beside it, or it could change
  the repository or the base after the base was read.
- `gh pr review`, and the `ai-review-override` label in any letter case, anywhere in a command that also says "label".
- `gh api` writes that merge, review, change rulesets or branch protection, write files, refs or releases (a release
  makes its tag), or delete a repository; and a write whose endpoint, or whose labels, can't be seen here. Every other
  write passes, and so does every read.
- `gh api graphql`, unless its query can be seen here and holds no mutation. A query in a file, a pipe or a variable
  can't: put it in `-f query='...'` or a heredoc.
- `gh alias set` and `gh alias import`, which can hide any of these.
- `git push` that forces, mirrors, prunes, pushes all branches, uses a wildcard refspec, names a protected branch (dev,
  main, master) as the destination, or names no branch (or `HEAD`) while the current branch is protected or a `cd`
  earlier in the command hides the branch.
- An MCP tool (the settings matcher is `mcp__.*`) whose name ends in `merge_pull_request`, `pull_request_review_write`
  or `delete_repository`, on any server. On a server named for GitHub (or `gh`), also `push_files`,
  `create_or_update_file` and `delete_file`, and a label field that holds the override label. A body that only mentions
  the label passes; a label inside a JSON string under another key is a known gap.
- A command that takes longer than `DEADLINE_SECONDS` to check, because a hook that times out blocks nothing.

Everything else exits 0. A missing or odd payload fails open.
"""

from __future__ import annotations

import functools
import re
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote

from _hooklib import read_payload

OVERRIDE_LABEL = "ai-review-override"
# GitHub MCP tools the settings deny list names under `mcp__github__`; a server under another prefix is caught here.
MCP_WRITE_TOOLS = ("push_files", "create_or_update_file", "delete_file")
# Denied on any server: the same tool under another prefix (a plugin's) is the same write.
MCP_ANY_SERVER_TOOLS = ("merge_pull_request", "pull_request_review_write", "delete_repository")
PROTECTED = {"dev", "main", "master"}
# Both are shorter than the hook's own timeout in .claude/settings.json.
DEADLINE_SECONDS = 8
BASE_LOOKUP_SECONDS = 6

FORCE_FLAGS = {"-f", "--force", "--force-if-includes", "--mirror", "--all"}
VALUE_OPTIONS = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
# git global options that take their value as the next word.
GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
# `cd x && git push origin HEAD` pushes whatever branch x has, which can't be known here.
DIRECTORY_CHANGE = re.compile(r"(?<![\w./-])(?:cd|pushd)\s")
QUOTES = re.compile(r"[\"']")

MERGE_COMMAND = re.compile(r"gh[ \t]+pr[ \t]+merge[ \t]+(\d+)(?:[ \t]+--(?:merge|squash|auto|delete-branch))*")
GH_VALUE_OPTIONS = {"-R", "--repo", "--hostname"}
GH_API_SHORT_OPTIONS = {
    "X": "--method", "f": "--raw-field", "F": "--field", "H": "--header", "q": "--jq", "t": "--template",
    "p": "--preview",
}  # fmt: skip
GH_API_VALUE_OPTIONS = {*GH_API_SHORT_OPTIONS.values(), "--input", "--cache", "--hostname"}
# A write to an endpoint with one of these as a path segment is the owner's.
OWNER_ONLY_SEGMENTS = {
    "merge", "merges", "merge-upstream", "reviews", "rulesets", "branches", "protection", "contents", "git", "releases",
}  # fmt: skip
WHOLE_REPOSITORY = re.compile(r"(?:.*/)?repos/[^/]+(?:/[^/]+)?")
# How a query that only reads starts; one that starts with a variable could be anything.
GRAPHQL_READ = re.compile(r"\s*(?:query\b|fragment\b|\{\s*[\w.])")

# Stands in a word for what only the shell knows: a variable, `$(...)` or backticks.
HIDDEN = "\0"
EXPANSION = r"\$\w+ | \$\{[^}$`]*\}? | \$[@*\#?$!-]"
IN_DOUBLE_QUOTES = re.compile(
    rf"""(?P<quote>") | \\(?P<escaped>["$`\\\n]) | (?P<open>\$\(|`) | (?P<hidden>{EXPANSION})
    | (?P<text>[^"$`\\]+|.)""",
    re.S | re.X,
)
UNQUOTED = re.compile(
    rf"""\$?'(?P<single>[^']*)' | (?P<quote>\$?") | \\(?P<escaped>.) | (?P<open>\$\(|[(`]) | (?P<close>\))
    | (?P<hidden>{EXPANSION}) | (?P<redirect>&>>?|<<<|<<-?|>>|[<>]&|>\||[<>]) | (?P<end>[;&|\n])
    | (?P<space>[^\S\n]+) | (?P<comment>(?<![^\s;&|()`])\#[^\n]*) | (?P<text>[^\s\\'"$`;&|()<>\#]+|.)""",
    re.S | re.X,
)


class Frame:
    """What is being read at one level: the command itself, or a `$(...)`, `(...)` or backtick part of it."""

    def __init__(self, opener: str = "") -> None:
        self.opener = opener
        self.quoted = False
        self.words: list[str] = []
        self.word: list[str] | None = None  # the pieces of the word being read, None between words
        self.redirect = ""  # the operator whose target is the next word

    def add(self, piece: str) -> None:
        if self.word is None:
            self.word = []
        self.word.append(piece)


class ShellText:
    """Shell text split into `commands`, each a list of unquoted words; those in `$(...)` and backticks are included.

    Text that isn't valid shell never fails: a quote that is never closed counts as a plain character. A redirect's
    target and a heredoc's body are commands of one word, so that text fed to a shell is checked like `sh -c '...'`.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.position = 0
        self.commands: list[list[str]] = []
        self.heredocs: list[str] = []  # the delimiters of heredocs whose body starts on the next line
        self.frames = [Frame()]
        while self.position < len(text):
            self.read_piece()
        for frame in self.frames:
            self.end_command(frame)

    def read_piece(self) -> None:
        frame = self.frames[-1]
        # Always matches: the last alternative takes any one character.
        match = (IN_DOUBLE_QUOTES if frame.quoted else UNQUOTED).match(self.text, self.position)
        self.position = match.end()
        kind = match.lastgroup
        piece = match[kind]
        if kind in ("text", "single"):
            frame.add(piece)
        elif kind == "escaped":
            if piece != "\n":  # a backslash at the end of a line joins it to the next
                frame.add(piece)
        elif kind == "hidden":
            frame.add(HIDDEN)
        elif kind == "quote":
            frame.quoted = not frame.quoted
            frame.add("")
        elif kind == "close" or (piece == "`" and frame.opener == "`"):
            self.end_command(frame)
            if frame.opener and (piece == "`") == (frame.opener == "`"):
                self.frames.pop()
        elif kind == "open":
            if piece != "(":
                frame.add(HIDDEN)
            self.frames.append(Frame(piece))
        elif kind == "redirect":
            if frame.word and "".join(frame.word).isdigit():
                frame.word = None  # the 2 of `2>file`
            self.end_word(frame)
            frame.redirect = piece
        elif kind == "space":
            self.end_word(frame)
        elif kind == "end":
            self.end_command(frame)
            if piece == "\n":
                self.read_heredocs()

    def end_word(self, frame: Frame) -> None:
        if frame.word is None:
            return
        word = "".join(frame.word)
        frame.word = None
        if not frame.redirect:
            frame.words.append(word)
        elif frame.redirect in ("<<", "<<-"):
            self.heredocs.append(word)
        else:
            self.commands.append([word])
        frame.redirect = ""

    def end_command(self, frame: Frame) -> None:
        self.end_word(frame)
        frame.redirect = ""
        if frame.words:
            self.commands.append(frame.words)
            frame.words = []

    def read_heredocs(self) -> None:
        for delimiter in self.heredocs:
            end = re.compile(rf"^\t*{re.escape(delimiter)}$", re.M).search(self.text, self.position)
            self.commands.append([self.text[self.position : end.start() if end else None]])
            self.position = end.end() if end else len(self.text)
        self.heredocs = []


def is_command(word: str, name: str) -> bool:
    """True for `name` and `/usr/bin/name`, and for `$GH` when `name` is gh."""
    return word.rsplit("/", 1)[-1] == name or (name == "gh" and word == HIDDEN)


def calls(words: list[str], name: str) -> Iterator[list[str]]:
    """The arguments of each `name` in one command's words (`xargs git push`, `GH_PAGER= gh pr ...`).

    The first reads to the end. A later one is text far more often than a call and reads to the next `name`: if each
    read to the end, a long repetitive command would take quadratic time.
    """
    starts = [index for index, word in enumerate(words) if is_command(word, name)]
    for number, start in enumerate(starts):
        end = starts[number + 1] if 0 < number < len(starts) - 1 else len(words)
        yield words[start + 1 : end]


def destination(refspec: str) -> str:
    """The branch a refspec pushes to: the part after `:`, without `+`, `refs/` or `heads/`.

    Git reads `heads/dev` as refs/heads/dev; `refs/tags/dev` and `tags/dev` keep their `tags/` and are not a branch.
    """
    dest = refspec.rpartition(":")[2].removeprefix("+")
    return dest.removeprefix("refs/").removeprefix("heads/")


def output_of(command: list[str], cwd: str, seconds: float) -> str | None:
    """What `command` prints, or None when it fails, is missing or takes longer than `seconds`."""
    try:
        done = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=seconds)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


@functools.cache
def current_branch(directory: str) -> str | None:
    """The checked-out branch in `directory`, or None when git can't say."""
    return output_of(["git", "rev-parse", "--abbrev-ref", "HEAD"], directory, DEADLINE_SECONDS)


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


def git_problem(rest: list[str], cwd: str, moved: bool) -> str | None:
    """Why `git` with these arguments is refused, or None."""
    position = 0
    while position < len(rest) and rest[position].startswith("-"):
        position += 2 if rest[position] in GIT_VALUE_OPTIONS else 1
    if position < len(rest) and rest[position] == "push":
        return push_problem(rest[:position], rest[position + 1 :], cwd, moved)
    return None


class ApiCall:
    """One `gh api` call's words, read like gh does (pflag)."""

    def __init__(self, words: list[str]) -> None:
        self.method = ""
        self.input = ""
        self.fields: list[tuple[str, str]] = []
        self.endpoints: list[str] = []  # gh takes one; a second is checked too
        rest = iter(words)
        for word in rest:
            if word == "--":
                self.endpoints.extend(rest)
            elif word.startswith("--"):
                name, equals, value = word.partition("=")
                if name in GH_API_VALUE_OPTIONS:
                    self.option(name, value if equals else next(rest, ""))
            elif word.startswith("-"):
                self.short_options(word, rest)
            else:
                self.endpoints.append(word)

    def short_options(self, word: str, rest: Iterator[str]) -> None:
        """`-i`, `-X PUT`, `-XPUT`, `-X=PUT` or `-iXPUT`: a letter that takes a value takes the rest of the word."""
        for position, letter in enumerate(word[1:], 2):
            if letter in GH_API_SHORT_OPTIONS:
                self.option(GH_API_SHORT_OPTIONS[letter], word[position:].removeprefix("=") or next(rest, ""))
                return

    def option(self, name: str, value: str) -> None:
        if name == "--method":
            self.method = value.upper()
        elif name == "--input":
            self.input = value
        elif name in ("--field", "--raw-field"):
            key, _, text = value.partition("=")
            self.fields.append((key, text))

    @property
    def writes(self) -> bool:
        """gh sends a POST when there is a field or a body and no method."""
        return self.method not in ("GET", "HEAD") if self.method else bool(self.fields or self.input)


def graphql_problem(call: ApiCall, command: str) -> str | None:
    """Why this GraphQL call is refused, or None. `command` is the whole command, where a heredoc's text is."""
    queries = [value for key, value in call.fields if key == "query"]
    stdin = call.input == "-" or "@-" in queries
    shown = [query for query in queries if query != "@-"]
    if "mutation" in ("".join(shown) + (command if stdin else "")).casefold():
        return "a GraphQL mutation"
    if not call.fields and not call.input:
        return None
    readable = "<<" in command if stdin else bool(shown) and not call.input
    if not readable or not all(GRAPHQL_READ.match(query) for query in shown):
        return "a GraphQL query it can't read (put it in -f query='...' or a heredoc)"
    return None


def api_problem(words: list[str], command: str) -> str | None:
    """Why `gh api` with these arguments is refused, or None. `command` is the whole command."""
    call = ApiCall(words)
    paths = [unquote(re.split(r"[?#]", endpoint)[0]).strip("/").casefold() for endpoint in call.endpoints]
    if any(path.rpartition("/")[2] == "graphql" for path in paths):
        return graphql_problem(call, command)
    if not call.writes:
        return None
    if not any(re.search(r"\w", path) for path in paths):
        return "a gh api write to an endpoint it can't read"
    for path in paths:
        segments = path.split("/")
        if taken := OWNER_ONLY_SEGMENTS.intersection(segments):
            return f"a gh api write to {min(taken)}"
        if call.method == "DELETE" and WHOLE_REPOSITORY.fullmatch(path):
            return "deleting a repository"
        if segments[-1] == "labels" and call.input and not (call.input == "-" and "<<" in command):
            return "a gh api write of labels it can't read (pass them with -f or in a heredoc)"
    return None


def subcommand(rest: list[str]) -> tuple[str, list[str]]:
    """The first of gh's arguments that isn't an option, and what follows it."""
    args = iter(rest)
    for arg in args:
        if arg in GH_VALUE_OPTIONS:
            next(args, None)
        elif not arg.startswith("-"):
            return arg, list(args)
    return "", []


def gh_problem(rest: list[str], command: str) -> str | None:
    """Why `gh` with these arguments is refused, or None. `command` is the whole command."""
    name, rest = subcommand(rest)
    if name == "api":
        return api_problem(rest, command)
    action = subcommand(rest)[0]
    if name == "pr" and action == "merge":
        return "a merge that isn't `gh pr merge <number> --merge` as the whole command"
    if name == "pr" and action == "review":
        return "gh pr review"
    if name == "alias" and action in ("set", "import"):
        return "a gh alias, which can hide a merge"
    return None


def text_problem(text: str, command: str, cwd: str, depth: int = 0, moved: bool = False) -> str | None:
    """Why the shell text `text`, a part of `command`, is refused, or None."""
    moved = moved or bool(DIRECTORY_CHANGE.search(text))
    for words in ShellText(text).commands:
        for rest in calls(words, "gh"):
            if problem := gh_problem(rest, command):
                return problem
        for rest in calls(words, "git"):
            if problem := git_problem(rest, cwd, moved):
                return problem
        # A word with spaces can be a command inside a string: `sh -c 'git push origin main'`.
        for word in words:
            if depth < 3 and re.search(r"\s", word):
                if problem := text_problem(word, command, cwd, depth + 1, moved):
                    return problem
    return None


def merge_problem(number: str, cwd: str) -> str | None:
    """Why merging pull request `number` is refused, or None when it goes into dev."""
    view = ["gh", "pr", "view", number, "--json", "baseRefName", "--jq", ".baseRefName"]
    base = output_of(view, cwd, BASE_LOOKUP_SECONDS)
    return None if base == "dev" else f"a merge of #{number} into {base or 'a branch GitHub did not name'}"


def blocked(command: str, cwd: str) -> str | None:
    """What this command would do that the owner reserves, or None."""
    if merge := MERGE_COMMAND.fullmatch(command.replace("\\\n", "").strip()):
        return merge_problem(merge[1], cwd)
    folded = QUOTES.sub("", command).casefold()
    if OVERRIDE_LABEL in folded and "label" in folded:
        return f"the {OVERRIDE_LABEL} label"
    return text_problem(command, command, cwd)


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
        f"Blocked {what}. Merges into main, reviews, force pushes, pushes to dev or main, and the {OVERRIDE_LABEL} "
        "label are the owner's. Push a branch and open a PR. Once the owner asks for the merge, run "
        "`gh pr merge <number> --merge` on its own.",
        file=sys.stderr,
    )
    return 2


def out_of_time(*_: object) -> None:
    sys.exit(deny("a command that takes too long to check"))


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
    signal.signal(signal.SIGALRM, out_of_time)
    signal.alarm(DEADLINE_SECONDS)
    sys.exit(main())
