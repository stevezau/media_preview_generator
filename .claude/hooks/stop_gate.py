#!/usr/bin/env python3
"""Stop and SubagentStop: Claude, or a subagent, may not finish while the Python it edited fails ruff or its tests.

Checks only files the transcript shows Claude editing, so a chat-only session costs nothing. A failing
stop is blocked (exit 2, output on stderr) at most MAX_BLOCKS times in a row, then the gate gives up for that turn
so a check Claude cannot fix never traps it. Only one pytest may run on the host at a time, so while another
run is in flight the gate waits for it (up to BUSY_WAIT_S); if it is still running, the stop is blocked and
counts toward the same limit, so a run that never ends can't trap the session either.

The reviewers a change needs are checked in CI by ai-review, not here.

Opt out with MPG_STOP_GATE=0. MPG_STOP_GATE_PYTEST_ARGS adds pytest arguments and
MPG_STOP_GATE_BUSY_WAIT_S overrides the wait (tests use both). Without MPG_STOP_GATE_PYTEST_ARGS the run uses
`-n 0`: a handful of scoped test files doesn't need xdist workers.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from _hooklib import find_ruff, read_payload, relative_to_repo, repo_root, trim
from review_paths import PACKAGE

MAX_BLOCKS = 3
EDIT_TOOLS = {"Edit", "Write", "MultiEdit"}
PYTEST_TIMEOUT_S = 540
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


def is_test_file(relative: Path) -> bool:
    return relative.parts[:1] == ("tests",) and (
        relative.name.startswith("test_") or relative.name.endswith("_test.py")
    )


# Tooling sources and the tests that cover them, besides `scripts/<name>.py` -> `tests/test_<name>.py`.
# The default selection leaves tooling tests out, but the `-m` in pytest_command puts them back.
TOOLING_TESTS = {
    ".claude/hooks/review_paths.py": ["tests/test_review_paths.py", "tests/test_claude_hooks.py"],
    "scripts/benchmark_previews.py": ["tests/test_benchmark_summary.py"],
    "scripts/generate_llms_full.py": ["tests/test_llms_full.py"],
    "scripts/voice_parity_audit.py": ["tests/voice/test_parity_audit.py"],
    "tests/conftest.py": ["tests/test_collection_order.py", "tests/test_suite_config_isolation.py"],
    "tests/docs_toolchain.py": ["tests/test_docs_site.py"],
    "tests/helpers/vcr_scrub.py": ["tests/test_vcr_scrub.py"],
}


def tooling_tests_for(relative: Path, repo: Path) -> list[Path]:
    """The existing tests of a tooling source: a hook, a dev script, tools/markers_eval, or the test setup."""
    names = list(TOOLING_TESTS.get(relative.as_posix(), []))
    if relative.parts[:2] == (".claude", "hooks"):
        names.append("tests/test_claude_hooks.py")
    elif relative.parts[:1] == ("scripts",):
        names.append(f"tests/test_{relative.stem}.py")
    elif relative.parts[:2] == ("tools", "markers_eval"):
        names.append("tests/markers_eval")
    return [repo / name for name in names if (repo / name).exists()]


def tests_for(files: list[Path], repo: Path) -> list[Path]:
    """Edited test files, tooling sources' tests, plus the tests named after each edited module of the package.

    For `media_preview_generator/<area>/<name>.py` (or `<name>.py` at the top) these exist-checked files are run:
    `tests/test_<name>.py`, `tests/test_<name>_*.py`, `tests/<area>/test_<name>.py`, `tests/<area>/test_<name>_*.py`.
    Nothing found means no scoped tests, and the gate checks ruff only.
    """
    tests: dict[Path, None] = {}
    for file in files:
        relative = file.relative_to(repo)
        if is_test_file(relative):
            tests[file] = None
        elif tooling := tooling_tests_for(relative, repo):
            tests.update(dict.fromkeys(path.resolve() for path in tooling))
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
    # selection so an edited e2e, gpu or integration test is skipped, as in a normal run, but without its
    # "not tooling": an edited tooling test, or the source it covers, runs.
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
    if not files:
        return 0

    key = str(payload.get("session_id") or "")
    if is_subagent:
        key += "-" + str(payload.get("agent_id") or "agent")
    counter = counter_path(key)
    failures = ruff_failures(files, repo)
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
