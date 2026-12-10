#!/usr/bin/env python3
"""Stop and SubagentStop: Claude, or a subagent, may not finish while the Python it edited fails ruff or its tests.

Checks only files the transcript shows Claude editing, so a chat-only session costs nothing. A failing
stop is blocked (exit 2, output on stderr) at most MAX_BLOCKS times in a row, then the gate gives up for that turn
so a check Claude cannot fix never traps it. Only one pytest may run on the host at a time, so while another
run is in flight the gate waits for it (up to BUSY_WAIT_S); if it is still running, the stop is blocked and
counts toward the same limit, so a run that never ends can't trap the session either.

.claude/settings.json (and the @claude workflow) sets MPG_REQUIRE_REVIEWERS=1: a session that edited a file,
ran `git commit` or dispatched the implementer may not finish while the branch's diff from
MPG_STOP_GATE_BASE needs a reviewer the transcript never dispatched, or while that diff can't be read
(a missing or stale base: fetch). A chat-only or review-only session is not gated. The base is origin/dev, so a stale fork origin/dev widens the diff; fetch first.
The skill asks for the reviewers; this makes it a check. To turn it off, set
{"env": {"MPG_REQUIRE_REVIEWERS": "0"}} in .claude/settings.local.json (gitignored).

Opt out with MPG_STOP_GATE=0. MPG_STOP_GATE_PYTEST_ARGS adds pytest arguments and
MPG_STOP_GATE_BUSY_WAIT_S overrides the wait (tests use both). Without MPG_STOP_GATE_PYTEST_ARGS the run uses
`-n 0`: a handful of scoped test files doesn't need xdist workers.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from _hooklib import find_ruff, read_payload, relative_to_repo, repo_root, trim

MAX_BLOCKS = 3
# Agent instruction files in any folder, matched on the lowercase basename.
AGENT_INSTRUCTION_NAMES = {"agents.md", "agents.override.md", "claude.md", "claude.local.md", "gemini.md"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit"}
CHANGE_TOOLS = EDIT_TOOLS | {"NotebookEdit"}
GIT_COMMIT = re.compile(r"\bgit\b[^;&|\n]*\scommit\b")
AGENT_TOOLS = {"Agent", "Task"}
PYTEST_TIMEOUT_S = 540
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
BUSY_WAIT_S = 240  # the test run gets what is left of PYTEST_TIMEOUT_S, so both fit the 600s hook timeout


def edited_python_files(transcript_path: str, repo: Path) -> list[Path]:
    """Existing .py files inside the repo that the session's Edit/Write/MultiEdit calls touched."""
    found: dict[Path, None] = {}
    try:
        lines = Path(transcript_path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = entry.get("message") if isinstance(entry, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use" or block.get("name") not in EDIT_TOOLS:
                continue
            file_path = (block.get("input") or {}).get("file_path")
            if not isinstance(file_path, str) or not file_path.endswith(".py"):
                continue
            if relative_to_repo(file_path, repo) is not None and Path(file_path).is_file():
                found[Path(file_path).resolve()] = None
    return list(found)


def other_worktrees(repo: Path) -> list[Path]:
    """The repo's other git worktrees, resolved; empty when git can't list them."""
    code, listing = run(["git", "-C", str(repo), "worktree", "list", "--porcelain"], repo, 5)
    if code != 0:
        return []  # no list means every edit and commit counts, the safe side
    paths = (
        Path(line.removeprefix("worktree ")).resolve() for line in listing.splitlines() if line.startswith("worktree ")
    )
    # A worktree that contains the repo (the main one, when the repo is nested in it) is never 'other'.
    return [path for path in paths if not repo.is_relative_to(path)]


def session_changed_branch(transcript_path: str, repo: Path) -> bool:
    """True when the session edited a file, ran `git commit` or dispatched the implementer in this checkout.

    Work in another worktree of the repo doesn't count: an edit inside one, a `git commit` whose command names
    one, or an implementer dispatch whose prompt names one belongs to that worktree's branch. A chat-only or
    review-only session isn't gated.
    """
    try:
        lines = Path(transcript_path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    others = other_worktrees(repo)
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = entry.get("message") if isinstance(entry, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            tool_input = block.get("input") or {}
            if block.get("name") in CHANGE_TOOLS:
                file_path = tool_input.get("file_path") or tool_input.get("notebook_path")
                if isinstance(file_path, str) and edits_this_checkout(file_path, repo, others):
                    return True
                continue
            command = tool_input.get("command")
            if block.get("name") == "Bash" and isinstance(command, str) and GIT_COMMIT.search(command):
                if not names_a_path(command, others):
                    return True
            if block.get("name") in AGENT_TOOLS and tool_input.get("subagent_type") == "implementer":
                if not names_a_path(str(tool_input.get("prompt") or ""), others):
                    return True
    return False


def edits_this_checkout(file_path: str, repo: Path, others: list[Path]) -> bool:
    """True when the file is inside the repo and not inside one of its other worktrees (which may be nested in it)."""
    if relative_to_repo(file_path, repo) is None:
        return False
    return not any(relative_to_repo(file_path, other) is not None for other in others)


def names_a_path(text: str, paths: list[Path]) -> bool:
    return any(re.search(re.escape(str(path)) + r"(?![\w-]|\.\w)", text) for path in paths)


def dispatched_agents(transcript_path: str) -> set[str]:
    """The subagent types the session's Agent (formerly Task) calls dispatched."""
    found: set[str] = set()
    try:
        lines = Path(transcript_path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return found
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = entry.get("message") if isinstance(entry, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in AGENT_TOOLS:
                agent = (block.get("input") or {}).get("subagent_type")
                if isinstance(agent, str):
                    found.add(agent)
    return found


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


def untracked_changes(repo: Path) -> list[tuple[str, int, int]]:
    """New files git doesn't track yet, as (path, line count, 0).

    Only a regular file under the package is read: line counts matter for the architecture threshold, which counts
    package lines alone. Everything else counts 0, so a link to /dev/zero or a huge file elsewhere costs nothing.
    """
    code, listing = run(["git", "ls-files", "--others", "--exclude-standard", "-z"], repo)
    if code != 0:
        return []
    return [
        (name, count_lines(repo / name) if name.startswith(f"{PACKAGE}/") else 0, 0)
        for name in filter(None, listing.split("\0"))
    ]


def required_reviewers(repo: Path, base: str) -> list[str] | None:
    """The reviewers deliver-issue requires for the branch's diff from `base` plus new files; None when git can't diff.

    An empty list means the diff needs none. None must not read as that: a missing or stale `origin/dev` would let
    any change finish unreviewed.
    """
    code, merge_base = run(["git", "merge-base", "HEAD", base], repo)
    if code != 0:
        return None
    # Attributes come from the merge base: a branch that adds `*.py -diff` must not hide its own code (git 2.40+).
    diff = ["diff", "--numstat", "-z", "--no-renames", merge_base.strip()]
    code, listing = run(["git", f"--attr-source={merge_base.strip()}", *diff], repo)
    if code != 0:
        # Older git has no --attr-source: still gate, just without the attribute protection.
        code, listing = run(["git", *diff], repo)
    if code != 0:
        return None
    changes = parse_numstat(listing, lambda name: count_lines(repo / name, binary_ok=True))
    return reviewers_for([*changes, *untracked_changes(repo)])


def missing_reviewers(transcript_path: str, repo: Path) -> list[str] | None:
    """The required reviewers the transcript never dispatched; None when the diff can't be read."""
    base = os.environ.get("MPG_STOP_GATE_BASE", "origin/dev")
    required = required_reviewers(repo, base)
    if required is None:
        return None
    dispatched = dispatched_agents(transcript_path)
    return [agent for agent in required if agent not in dispatched]


def is_test_file(relative: Path) -> bool:
    return relative.parts[:1] == ("tests",) and (
        relative.name.startswith("test_") or relative.name.endswith("_test.py")
    )


def tests_for(files: list[Path], repo: Path) -> list[Path]:
    """Edited test files, plus the tests named after each edited module of the package.

    For `media_preview_generator/<area>/<name>.py` (or `<name>.py` at the top) these exist-checked files are run:
    `tests/test_<name>.py`, `tests/test_<name>_*.py`, `tests/<area>/test_<name>.py`, `tests/<area>/test_<name>_*.py`.
    Nothing found means no scoped tests, and the gate checks ruff only.
    """
    tests: dict[Path, None] = {}
    for file in files:
        relative = file.relative_to(repo)
        if is_test_file(relative):
            tests[file] = None
        elif relative.parts[:1] == (PACKAGE,) and file.stem != "__init__":
            folders = [repo / "tests"]
            if len(relative.parts) > 2:
                folders.append(repo / "tests" / relative.parts[1])
            for folder in folders:
                for candidate in [folder / f"test_{file.stem}.py", *sorted(folder.glob(f"test_{file.stem}_*.py"))]:
                    if candidate.is_file():
                        tests[candidate.resolve()] = None
    return list(tests)


def ancestors(pid: int) -> set[int]:
    chain = set()
    while pid > 1:
        chain.add(pid)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            pid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return chain


def other_pytest_running(repo: Path) -> int | None:
    """The pid of a pytest controller running inside the repo, else None (same idea as pytest-serialize.sh)."""
    try:
        listing = subprocess.run(["pgrep", "-af", "[p]ytest"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    mine = ancestors(os.getpid())
    for row in listing.splitlines():
        pid_text, _, args = row.partition(" ")
        if not pid_text.isdigit() or int(pid_text) in mine or "execnet" in args:
            continue
        # Only a Python process is a test run; a CLI or shell loop can name pytest in its argv without running it.
        try:
            if not Path(f"/proc/{pid_text}/comm").read_text().startswith(("python", "pytest")):
                continue
        except OSError:
            continue
        try:
            cwd = Path(f"/proc/{pid_text}/cwd").resolve()
        except OSError:
            continue
        if cwd == repo or repo in cwd.parents:
            return int(pid_text)
    return None


def wait_for_other_pytest(repo: Path, seconds: float) -> int | None:
    """Wait up to `seconds` for another pytest in the repo to finish; the pid still running, else None."""
    deadline = time.monotonic() + seconds
    while (busy := other_pytest_running(repo)) is not None and time.monotonic() < deadline:
        time.sleep(2)
    return busy


def run(command: list[str], repo: Path, timeout: int = 120) -> tuple[int, str]:
    try:
        done = subprocess.run(command, cwd=repo, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, f"timed out after {timeout}s"
    except OSError as error:
        return 1, str(error)
    return done.returncode, done.stdout + done.stderr


def ruff_failures(files: list[Path], repo: Path) -> list[str]:
    ruff = find_ruff(repo)
    # With no paths ruff checks the whole repo (and the code samples in .md files), not what the session edited.
    if ruff is None or not files:
        return []
    names = [str(f) for f in files]
    failures = []
    for label, command in (
        ("ruff check", [ruff, "check", *names]),
        ("ruff format --check", [ruff, "format", "--check", *names]),
    ):
        code, output = run(command, repo)
        if code != 0:
            failures.append(f"{label} failed:\n{trim(output)}")
    return failures


def pytest_command(repo: Path, tests: list[Path]) -> list[str]:
    venv_python = repo / ".venv" / "bin" / "python"
    python = str(venv_python) if venv_python.exists() else sys.executable
    extra = shlex.split(os.environ.get("MPG_STOP_GATE_PYTEST_ARGS", "-n 0"))
    # --no-cov: pyproject measures coverage on every run and fails one under 70%, which a scoped run never
    # reaches, so every stop would be blocked with all of its tests passing. -m repeats pyproject's default
    # selection so an edited e2e, gpu or integration test is skipped, as in a normal run.
    command = [
        python,
        "-m",
        "pytest",
        "-q",
        "-x",
        "-p",
        "no:cacheprovider",
        "--no-cov",
        "-m",
        "not gpu and not e2e and not integration",
    ]
    return [*command, *extra, *map(str, tests)]


def counter_path(session_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")
    return Path(tempfile.gettempdir()) / f"mpg-stop-gate-{safe}.count"


def read_count(path: Path) -> int:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return 0


def main() -> int:
    if os.environ.get("MPG_STOP_GATE") == "0":
        return 0
    payload = read_payload()
    repo = repo_root()
    # A subagent (the implementer, say) keeps its own transcript; its stop is gated on its own edits.
    is_subagent = payload.get("hook_event_name") == "SubagentStop"
    transcript = payload.get("agent_transcript_path" if is_subagent else "transcript_path") or ""
    files = edited_python_files(transcript, repo)
    failures = []
    reviewers_required = (
        os.environ.get("MPG_REQUIRE_REVIEWERS") == "1" and not is_subagent and session_changed_branch(transcript, repo)
    )
    base = os.environ.get("MPG_STOP_GATE_BASE", "origin/dev")
    missing = missing_reviewers(transcript, repo) if reviewers_required else []
    if missing is None:
        failures.append(f"Can't diff against {base}: run git fetch, then stop again so the reviewers can be checked.")
    elif missing:
        failures.append(
            f"Reviewers not run: {', '.join(missing)}. This branch's changes need them (deliver-issue, stage 6): "
            f"dispatch them in parallel on this branch's diff from {base}, act on their findings, then stop."
        )
    if not files and not failures:
        return 0

    key = str(payload.get("session_id") or "")
    if is_subagent:
        key += "-" + str(payload.get("agent_id") or "agent")
    counter = counter_path(key)
    failures += ruff_failures(files, repo)
    tests = tests_for(files, repo)
    if tests:
        wait_s = float(os.environ.get("MPG_STOP_GATE_BUSY_WAIT_S", BUSY_WAIT_S))
        started = time.monotonic()
        busy = wait_for_other_pytest(repo, wait_s)
        if busy is not None:
            failures.append(
                f"Another pytest is running in this repo (pid {busy}); only one may run at a time, so the "
                "edited files' tests did not run. Stop again once it has finished."
            )
        else:
            # The hook has 600s in all; whatever the wait used comes off the test run.
            budget = max(60, int(PYTEST_TIMEOUT_S - (time.monotonic() - started)))
            code, output = run(pytest_command(repo, tests), repo, budget)
            if code not in (0, 5):  # 5: every test deselected, nothing failed
                failures.append(f"pytest failed:\n{trim(output)}")

    if not failures:
        counter.unlink(missing_ok=True)
        return 0

    blocks = read_count(counter) + 1
    counter.write_text(str(blocks))
    if blocks > MAX_BLOCKS:
        counter.unlink(missing_ok=True)  # the next turn starts with a fresh allowance
        print(
            f"Stop gate gave up after {MAX_BLOCKS} blocks; checks still failing:\n" + "\n\n".join(failures),
            file=sys.stderr,
        )
        return 0
    print("\n\n".join(failures), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
