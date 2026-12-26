#!/usr/bin/env python3
"""PreToolUse (Bash): refuse a pytest run while another one is already in flight in this repo.

Several agent sessions share this host. Each `pytest` fans out to PYTEST_XDIST_AUTO_NUM_WORKERS processes (and the
suite's e2e tests start Chromium per worker), so concurrent sessions multiply that and can run the machine out of
memory. Scoped runs stay cheap and are still encouraged; what is not safe is two of them overlapping.

Denies rather than waits: a hook that blocks holds the whole session, and the agent retrying a moment later is the
cheaper failure mode.

A command counts as a run by what it starts, so `grep pytest` and a commit message about pytest pass. Where the words
can't settle it (behind a wrapper such as `timeout` or `uv`, or with unbalanced quotes) the word alone counts: a refused
grep costs one retry, a missed run can take the host down.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys

from _hooklib import other_pytest_running, read_payload, repo_root

PUNCTUATION = ";&|()<>`\n"
# Of the punctuation, what ends a command. `&` ends one only on its own: `2>&1` and `&>` are redirections.
COMMAND_ENDS = set(";|()`\n")
KEYWORDS = {"if", "elif", "then", "else", "while", "until", "do", "!", "{"}
ASSIGNMENT = re.compile(r"\w+=")
PYTHON = re.compile(r"python[\d.]*")
SHELLS = {"bash", "sh", "dash", "zsh"}
SHELL_COMMAND_FLAG = re.compile(r"-\w*c")
# Commands that start the command in their arguments. Their own options differ too much to parse one by one.
WRAPPERS = {
    "coverage", "env", "exec", "ionice", "nice", "nohup", "poetry", "setsid", "stdbuf", "sudo", "time", "timeout",
    "uv", "xargs",
}  # fmt: skip
# A command inside a quoted string: `echo "$(pytest -q)"`.
SUBSTITUTION = re.compile(r"(?:\$\(|`)([^)`]*)")
PYTEST_WORD = re.compile(r"(?:^|[\s;&|(/`\"'])pytest(?=$|[\s;&|)<>`\"'])")


def simple_commands(command: str) -> list[list[str]]:
    """The words of each command in a shell line, with quotes resolved. ValueError when the quotes don't balance."""
    lexer = shlex.shlex(command.replace("\\\n", " "), posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"  # a newline ends a command, so it is punctuation here
    lexer.commenters = ""  # shlex would also cut `a#b`
    commands: list[list[str]] = [[]]
    for token in lexer:
        characters = set(token)
        if token and characters <= set(PUNCTUATION) and (characters & COMMAND_ENDS or characters == {"&"}):
            commands.append([])
        else:
            commands[-1].append(token)
    return commands


def starts_pytest(words: list[str]) -> bool:
    """True when this one command is a pytest run: directly, through a shell's `-c` or behind a wrapper."""
    if any(runs_pytest(inner) for word in words for inner in SUBSTITUTION.findall(word)):
        return True
    while words and (words[0] in KEYWORDS or ASSIGNMENT.match(words[0])):
        words = words[1:]
    if not words:
        return False
    name = words[0].rsplit("/", 1)[-1]
    pairs = [(words[index], words[index + 1]) for index in range(len(words) - 1)]
    if PYTHON.fullmatch(name):
        return ("-m", "pytest") in pairs
    if name in SHELLS:
        return any(SHELL_COMMAND_FLAG.fullmatch(flag) and runs_pytest(script) for flag, script in pairs)
    if name in WRAPPERS:
        return any(starts_pytest(words[start:]) for start in range(1, len(words)))
    return name == "pytest"


def runs_pytest(command: str) -> bool:
    """True when a shell command starts pytest somewhere in it."""
    try:
        return any(starts_pytest(words) for words in simple_commands(command))
    except ValueError:
        return bool(PYTEST_WORD.search(command))


def main() -> int:
    command = (read_payload().get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not runs_pytest(command):
        return 0
    pid = other_pytest_running(repo_root())
    if pid is None:
        return 0
    started = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    reason = (
        f"Another pytest in this repo is already running (pid {pid}, started {started}). Concurrent runs on this host "
        "oversubscribe the box. That has taken a shared host down. Wait for it to finish and retry, or narrow your run "
        "and retry once it clears."
    )
    answer = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
    print(json.dumps({"hookSpecificOutput": answer}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
