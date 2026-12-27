"""scripts/ai_review.py: reviewer selection, prompt building and the fail-closed aggregate."""

from __future__ import annotations

import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.tooling

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ai_review.py"
SPEC = importlib.util.spec_from_file_location("ai_review", SCRIPT)
ai_review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ai_review)

PKG = "media_preview_generator"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(autouse=True)
def review_jobs_succeeded(monkeypatch):
    """What the workflow hands `aggregate` in an ordinary run."""
    monkeypatch.setenv("REVIEW_RESULT", "success")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "dev")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    (root / "README.md").write_text("base\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base")
    monkeypatch.chdir(root)
    return root


def commit_files(repo: Path, **files: str) -> tuple[str, str]:
    """Commit files (path with / written as __) on top of the base; the (base, head) shas."""
    base = git(repo, "rev-parse", "HEAD")
    for name, text in files.items():
        path = repo / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(repo, "add", str(path))
    git(repo, "commit", "-qm", "change")
    return base, git(repo, "rev-parse", "HEAD")


def commit_bytes(repo: Path, files: dict[str, bytes]) -> tuple[str, str]:
    """Like commit_files, for paths given as they are and any bytes."""
    for name, data in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    git(repo, "add", ".")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-qm", "change")
    return base, git(repo, "rev-parse", "HEAD")


def prompt_args(out: Path, base: str, head: str, agent: str = "code-review", pr: str = "7", *extra: str):
    argv = [
        "prompt",
        "--agent",
        agent,
        "--base",
        base,
        "--head",
        head,
        "--pr",
        pr,
        "--out",
        str(out),
        "--slices",
        "1",
        *extra,
    ]
    return ai_review.parser().parse_args(argv)


def run_aggregate(tmp_path: Path, reviewers: str, gate: str, mode: str, select_result: str, head: str) -> int:
    """Run aggregate on tmp_path/results; the two lists are the raw text the workflow would pass."""
    argv = [
        "aggregate",
        *("--dir", str(tmp_path / "results")),
        *("--reviewers", reviewers),
        *("--mode", mode),
        *("--gate-files", gate),
        *("--select-result", select_result),
        *("--head", head),
        *("--summary", str(tmp_path / "summary.md")),
        *("--comment", str(tmp_path / "comment.md")),
    ]
    return ai_review.aggregate(ai_review.parser().parse_args(argv))


def event_file(
    tmp_path: Path, action="opened", label=None, sender="owner", head_repo="o/r", head_ref="feature"
) -> Path:
    event = {
        "action": action,
        "sender": {"login": sender},
        "pull_request": {"head": {"ref": head_ref, "repo": {"full_name": head_repo}}},
    }
    if label:
        event["label"] = {"name": label}
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event))
    return path


def jobs(*reviewers: str) -> list[dict[str, object]]:
    """select's review jobs for a diff that fits in one slice."""
    return [{"reviewer": name, "slice": 1, "slices": 1} for name in reviewers]


def select(capsys, base, head, event, base_ref="dev", owner="owner", repo="o/r") -> dict[str, object]:
    args = ai_review.parser().parse_args(
        ["select", "--base", base, "--head", head, "--base-ref", base_ref, "--event", str(event)]
        + ["--owner", owner, "--repo", repo]
    )
    assert ai_review.select(args) == 0
    pairs = (line.partition("=") for line in capsys.readouterr().out.splitlines())
    return {key: json.loads(value) if key != "mode" else value for key, _, value in pairs}


class TestSelect:
    def test_a_release_pull_request_gets_only_the_architecture_review(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})

        result = select(capsys, base, head, event_file(tmp_path, head_ref="dev"), base_ref="main")

        assert result["reviewers"] == jobs("architecture-review")
        assert result["mode"] == "review"

    def test_a_release_pull_request_is_exempt_from_the_gate_files_rule(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{".claude__settings.json": "{}\n"})

        result = select(capsys, base, head, event_file(tmp_path, head_ref="dev"), base_ref="main")

        assert result["gate_files"] == []

    @pytest.mark.parametrize(("head_ref", "head_repo"), [("feature", "o/r"), ("dev", "fork/r")])
    def test_any_other_pull_request_into_main_is_a_normal_review(self, repo, tmp_path, capsys, head_ref, head_repo):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n", ".claude__settings.json": "{}\n"})

        result = select(
            capsys, base, head, event_file(tmp_path, head_ref=head_ref, head_repo=head_repo), base_ref="main"
        )

        assert result["reviewers"] == jobs("code-review")
        assert result["gate_files"] == [".claude/settings.json"]

    def test_a_normal_pull_request_uses_the_review_paths_rules(self, repo, tmp_path, capsys):
        base, head = commit_files(
            repo, **{f"{PKG}__output__x.py": "X = 1\n", f"{PKG}__config__y.py": "Y = 1\n", "docs__a.md": "words\n"}
        )

        result = select(capsys, base, head, event_file(tmp_path))

        assert result["reviewers"] == jobs("code-review", "safety-review", "docs-review", "architecture-review")
        assert result["gate_files"] == []

    def test_the_owner_adding_the_label_overrides(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        event = event_file(tmp_path, action="labeled", label="ai-review-override", sender="Owner")

        assert select(capsys, base, head, event)["mode"] == "override"

    @pytest.mark.parametrize(
        ("action", "label", "sender"),
        [
            ("labeled", "ai-review-override", "stranger"),
            ("labeled", "bug", "owner"),
            ("synchronize", "ai-review-override", "owner"),
        ],
    )
    def test_anything_else_is_a_review(self, repo, tmp_path, capsys, action, label, sender):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})

        result = select(capsys, base, head, event_file(tmp_path, action=action, label=label, sender=sender))

        assert result["mode"] == "review"

    def test_a_fork_that_needs_reviewers_is_blocked(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})

        assert select(capsys, base, head, event_file(tmp_path, head_repo="fork/r"))["mode"] == "blocked-fork"

    def test_a_fork_that_needs_no_reviewers_is_a_review(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{"tests__README.md": "words\n"})

        result = select(capsys, base, head, event_file(tmp_path, head_repo="fork/r"))

        assert result["reviewers"] == []
        assert result["mode"] == "review"

    def test_changes_to_the_gate_are_listed(self, repo, tmp_path, capsys):
        base, head = commit_files(
            repo,
            **{
                ".github__workflows__ai-review.yml": "on: x\n",
                ".github__workflows__second.yml": "on: x\n",
                "scripts__claude-cli__package-lock.json": "{}\n",
                ".claude__agents__code-review.md": "x\n",
                ".claude__rules__library-safety.md": "x\n",
                ".claude__hooks___hooklib.py": "X = 1\n",
                ".claude__hooks__stop_gate.py": "X = 1\n",
                ".claude__settings.json": "{}\n",
                "scripts__ai_review.py": "X = 1\n",
                "scripts__other.py": "X = 1\n",
                ".github__dependabot.yml": "x\n",
            },
        )

        result = select(capsys, base, head, event_file(tmp_path))

        assert sorted(result["gate_files"]) == [
            ".claude/agents/code-review.md",
            ".claude/hooks/_hooklib.py",
            ".claude/hooks/stop_gate.py",
            ".claude/rules/library-safety.md",
            ".claude/settings.json",
            ".github/workflows/ai-review.yml",
            ".github/workflows/second.yml",
            "scripts/ai_review.py",
            "scripts/claude-cli/package-lock.json",
        ]

    @pytest.mark.parametrize(
        "path",
        [
            "AGENTS.md",
            "ARCHITECTURE.md",
            ".agents/skills/release/SKILL.md",
            ".agents/skills/x/y.md",
            "docs/CLAUDE.md",
            "docs/AGENTS.md",
            "sub/GEMINI.md",
            "sub/agents.OVERRIDE.md",
            ".claude/CLAUDE.md",
            ".claude/README.md",
            ".claude/skills",
            ".github/copilot-instructions.md",
            ".Claude/settings.json",
            ".mcp.json",
            ".pre-commit-config.yaml",
            ".github/actions/setup/action.yml",
            ".github/instructions/python.instructions.md",
            ".codex/config.toml",
            ".gemini/settings.json",
            ".cursor/rules/x.mdc",
        ],
    )
    def test_the_files_the_reviewers_follow_are_gate_files(self, path):
        assert ai_review.is_gate_file(path)

    def test_other_agents_and_docs_files_are_not_gate_files(self):
        assert not ai_review.is_gate_file("docs/guide.md")
        assert not ai_review.is_gate_file("nodes/README.md")


class TestAttributesComeFromTheBase:
    """A pull request's own .gitattributes can't hide its code from the gate or the reviewers."""

    def hiding_change(self, repo: Path) -> tuple[str, str]:
        return commit_files(repo, **{".gitattributes": "*.py -diff\n", f"{PKG}__config__big.py": "X = 1\n" * 500})

    def test_the_line_count_and_the_reviewers_ignore_a_diff_attribute_the_pull_request_adds(
        self, repo, tmp_path, capsys
    ):
        base, head = self.hiding_change(repo)

        assert (f"{PKG}/config/big.py", 500, 0) in ai_review.changed_files(base, head)
        picked = select(capsys, base, head, event_file(tmp_path))
        assert picked["reviewers"] == jobs("code-review", "architecture-review")

    def test_the_patch_the_reviewers_read_has_the_lines(self, repo, tmp_path):
        base, head = self.hiding_change(repo)
        out = tmp_path / "out"
        args = prompt_args(out, base, head, "code-review", "1")

        assert ai_review.prompt(args) == 0

        patch = (out / "diff.patch").read_text()
        assert "Binary files" not in patch
        assert patch.count("+X = 1") == 500

    def test_a_diff_rule_already_on_the_base_cannot_hide_added_lines(self, repo):
        (repo / ".gitattributes").write_text("*.py -diff\n")
        git(repo, "add", ".gitattributes")
        git(repo, "commit", "-qm", "base attributes")
        base, head = commit_files(repo, **{f"{PKG}__config__big.py": "X = 1\n" * 500})

        # Git still reports "binary" for it; the new version's lines are counted anyway.
        assert (f"{PKG}/config/big.py", 500, 0) in ai_review.changed_files(base, head)


class TestFilesGitCallsBinaryByContent:
    """A NUL byte or a UTF-16 BOM hides a file from numstat and the patch; the gate counts and shows it anyway."""

    def pair(self) -> dict[str, bytes]:
        nul = ("// a\0b\n" + "X = 1;\n" * 299).encode()
        wide = ("x = 1;\n" * 300).encode("utf-16")
        return {f"{PKG}/web/nul.js": nul, f"{PKG}/web/wide.js": wide}

    def test_each_file_counts_its_newlines(self, repo):
        base, head = commit_bytes(repo, self.pair())

        counts = {path: added for path, added, _ in ai_review.changed_files(base, head)}

        assert counts[f"{PKG}/web/nul.js"] == 300
        assert counts[f"{PKG}/web/wide.js"] == 300

    def test_two_of_them_over_the_threshold_pick_the_architecture_review(self, repo, tmp_path, capsys):
        base, head = commit_bytes(repo, self.pair())

        picked = select(capsys, base, head, event_file(tmp_path))

        assert jobs("architecture-review")[0] in picked["reviewers"]

    def test_the_patch_has_the_lines_of_the_nul_file(self, repo, tmp_path):
        base, head = commit_bytes(repo, self.pair())
        out = tmp_path / "out"
        args = prompt_args(out, base, head, "code-review", "1")

        assert ai_review.prompt(args) == 0

        patch = (out / "diff.patch").read_text(errors="replace")
        assert "Binary files" not in patch
        assert patch.count("+X = 1;") == 299

    def test_a_deleted_file_counts_none_added(self, repo):
        commit_bytes(repo, {f"{PKG}/web/gone.js": b"a\0\n" * 5})
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "rm", "-q", f"{PKG}/web/gone.js")
        git(repo, "commit", "-qm", "delete")

        changes = ai_review.changed_files(base, git(repo, "rev-parse", "HEAD"))

        assert [added for path, added, _ in changes if path == f"{PKG}/web/gone.js"] == [0]


class TestUnlinkSymlinks:
    """Every symlink in the checkout goes; only one the pull request adds or changes is a warning."""

    def run_it(self, base: str, head: str, capsys) -> str:
        args = ai_review.parser().parse_args(["unlink-symlinks", "--base", base, "--head", head])
        assert ai_review.unlink_symlinks(args) == 0
        return capsys.readouterr().out

    def test_a_link_the_pull_request_adds_is_deleted_and_warned_about(self, repo, capsys):
        base = git(repo, "rev-parse", "HEAD")
        (repo / "planted").symlink_to("/etc/passwd")
        git(repo, "add", "planted")
        git(repo, "commit", "-qm", "link")

        out = self.run_it(base, git(repo, "rev-parse", "HEAD"), capsys)

        assert not (repo / "planted").is_symlink()
        assert out.splitlines() == [
            "::warning::the pull request adds or changes a symlink; removed before review: planted"
        ]

    def test_a_link_the_base_already_has_is_deleted_without_a_warning(self, repo, capsys):
        (repo / "skills").symlink_to("elsewhere")
        git(repo, "add", "skills")
        git(repo, "commit", "-qm", "tracked link")
        base, head = commit_files(repo, other__file="x\n")

        out = self.run_it(base, head, capsys)

        assert not (repo / "skills").is_symlink()
        assert out == ""

    def test_a_link_to_a_directory_is_deleted_and_the_directory_kept(self, repo, tmp_path, capsys):
        target = tmp_path / "target"
        target.mkdir()
        (target / "keep.txt").write_text("keep\n")
        base = git(repo, "rev-parse", "HEAD")
        (repo / "dirlink").symlink_to(target)
        git(repo, "add", "dirlink")
        git(repo, "commit", "-qm", "dir link")

        self.run_it(base, git(repo, "rev-parse", "HEAD"), capsys)

        assert not (repo / "dirlink").is_symlink()
        assert (target / "keep.txt").read_text() == "keep\n"

    def test_a_link_changed_to_another_target_is_warned_about(self, repo, capsys):
        (repo / "link").symlink_to("one")
        git(repo, "add", "link")
        git(repo, "commit", "-qm", "link")
        base = git(repo, "rev-parse", "HEAD")
        (repo / "link").unlink()
        (repo / "link").symlink_to("two")
        git(repo, "add", "link")
        git(repo, "commit", "-qm", "retarget")

        out = self.run_it(base, git(repo, "rev-parse", "HEAD"), capsys)

        assert "removed before review: link" in out

    def test_a_failing_git_still_deletes_the_links_and_warns_once(self, repo, capsys):
        (repo / "planted").symlink_to("/etc/passwd")

        out = self.run_it("nosuchbase", "nosuchhead", capsys)

        assert not (repo / "planted").is_symlink()
        assert out.count("::warning::") == 1
        assert "unavailable" in out

    def test_a_link_the_pull_request_renames_is_warned_about(self, repo, capsys):
        (repo / "old").symlink_to("target")
        git(repo, "add", "old")
        git(repo, "commit", "-qm", "link")
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "mv", "old", "new")
        git(repo, "commit", "-qm", "rename")

        out = self.run_it(base, git(repo, "rev-parse", "HEAD"), capsys)

        assert not (repo / "new").is_symlink()
        assert "removed before review: new" in out

    def test_a_regular_file_the_pull_request_adds_is_kept_and_silent(self, repo, capsys):
        base, head = commit_files(repo, plain="x\n")

        out = self.run_it(base, head, capsys)

        assert (repo / "plain").read_text() == "x\n"
        assert out == ""


class TestNamesGitWouldQuote:
    def test_a_gate_file_and_code_with_non_ascii_names_are_found(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{".github__workflows__ü.yml": "on: x\n", f"{PKG}__x_ü.py": "X = 1\n"})

        result = select(capsys, base, head, event_file(tmp_path))

        assert result["gate_files"] == [".github/workflows/ü.yml"]
        assert jobs("code-review")[0] in result["reviewers"]


class TestPrompt:
    def test_it_writes_the_files_and_strips_the_frontmatter(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        out = tmp_path / "out"
        args = prompt_args(out, base, head, "architecture-review", "7", "--base-ref", "dev")

        assert ai_review.prompt(args) == 0

        assert capsys.readouterr().out.strip() == "model=sonnet"
        text = (out / "prompt.txt").read_text()
        assert f"pull request #7, base dev@{base}, head {head}" in text
        assert "only Read, Grep and Glob" in text
        assert "the change fits the design the repo has" in text
        assert "tools:" not in text
        assert f"{PKG}/config/x.py" in (out / "diff.patch").read_text()
        assert (out / "files.txt").read_text().split() == [f"{PKG}/config/x.py"]
        assert json.loads((out / "schema.json").read_text()) == ai_review.SCHEMA

    def test_a_binary_file_is_left_out_of_the_patch_but_a_nul_byte_in_code_is_shown(self, repo, tmp_path):
        png = b"\x89PNG\r\n\x1a\n\x00\x00RAWPNGBYTES"
        files = {"pic.png": png, "sub/font.WOFF2": b"wOF2\x00RAWFONTBYTES", "code.js": b"var a = 1;\x00\n"}
        base, head = commit_bytes(repo, files)
        out = tmp_path / "out"
        args = prompt_args(out, base, head, "architecture-review", "7", "--base-ref", "dev")

        ai_review.prompt(args)

        patch = (out / "diff.patch").read_text(errors="replace")
        assert "RAWPNGBYTES" not in patch
        assert "RAWFONTBYTES" not in patch
        assert "code.js" in patch
        assert "var a = 1;" in patch
        assert sorted((out / "files.txt").read_text().split()) == ["code.js", "pic.png", "sub/font.WOFF2"]

    def patch_of(self, repo, tmp_path, files):
        base, head = commit_bytes(repo, files)
        out = tmp_path / "out"
        ai_review.prompt(prompt_args(out, base, head))
        return (out / "diff.patch").read_text(errors="replace")

    def test_real_binary_content_is_excluded_for_every_listed_suffix(self, repo, tmp_path):
        # Written out, not read from the script: a suffix dropped there by mistake must fail here.
        suffixes = "bif gif gz ico jpeg jpg mkv mp4 otf pdf png tgz ttf webp woff woff2 zip".split()

        patch = self.patch_of(repo, tmp_path, {f"blob.{s}": f"\x00\x01RAWBYTES-{s}\x00".encode() for s in suffixes})

        assert "RAWBYTES" not in patch

    def test_a_text_file_with_a_binary_suffix_stays_in_the_patch(self, repo, tmp_path):
        patch = self.patch_of(repo, tmp_path, {"tests/helper.PNG": b"def helper():\n    return 1\n"})

        assert "def helper():" in patch

    def test_a_base_gitattributes_binary_rule_cannot_hide_a_text_file(self, repo, tmp_path):
        (repo / ".gitattributes").write_text("*.png binary\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "attrs")

        patch = self.patch_of(
            repo, tmp_path, {"evil.png": b"def evil():\n    return 1\n", "real.png": b"\x00\x01RAWBYTES\x00"}
        )

        assert "def evil():" in patch
        assert "RAWBYTES" not in patch

    def test_a_path_with_a_tab_is_parsed(self, repo, tmp_path):
        patch = self.patch_of(repo, tmp_path, {"a\tb.png": b"\x00\x01RAWBYTES\x00", "keep.py": b"X = 1\n"})

        assert "RAWBYTES" not in patch
        assert "X = 1" in patch

    def test_an_existing_output_directory_is_refused(self, repo, tmp_path):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        out = tmp_path / "out"
        out.mkdir()
        args = prompt_args(out, base, head)

        with pytest.raises(FileExistsError):
            ai_review.prompt(args)

    def one_change(self, repo, out):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        return prompt_args(out, base, head)

    def test_a_private_directory_holding_only_the_placeholder_is_accepted(self, repo, tmp_path):
        out = tmp_path / "out"
        out.mkdir(mode=0o700)
        (out / "code-review.1.2.json").write_text("{}")

        assert ai_review.prompt(self.one_change(repo, out)) == 0

        assert (out / "prompt.txt").is_file()
        assert (out / "code-review.1.2.json").read_text() == "{}"

    @pytest.mark.parametrize("extra", ["prompt.txt", "notes.txt", "code-review.1.x.json", "code-review.2.json"])
    def test_a_private_directory_holding_anything_else_is_refused(self, repo, tmp_path, extra):
        out = tmp_path / "out"
        out.mkdir(mode=0o700)
        (out / extra).write_text("x")

        with pytest.raises(FileExistsError):
            ai_review.prompt(self.one_change(repo, out))

    def test_a_placeholder_that_is_a_symlink_is_refused(self, repo, tmp_path):
        out = tmp_path / "out"
        out.mkdir(mode=0o700)
        (out / "code-review.1.2.json").symlink_to(tmp_path)

        with pytest.raises(FileExistsError):
            ai_review.prompt(self.one_change(repo, out))

    def test_a_symlink_in_place_of_the_directory_is_refused(self, repo, tmp_path):
        real = tmp_path / "real"
        real.mkdir(mode=0o700)
        out = tmp_path / "out"
        out.symlink_to(real)

        with pytest.raises(FileExistsError):
            ai_review.prompt(self.one_change(repo, out))

    def test_a_write_refuses_an_existing_file_and_a_symlink(self, tmp_path):
        target = tmp_path / "victim"
        target.write_text("keep\n")
        (tmp_path / "link").symlink_to(target)
        (tmp_path / "there").write_text("old\n")

        with pytest.raises(OSError):
            ai_review.write_new(tmp_path / "link", "new\n")
        with pytest.raises(FileExistsError):
            ai_review.write_new(tmp_path / "there", "new\n")
        ai_review.write_new(tmp_path / "fresh", "ok\n")

        assert target.read_text() == "keep\n"
        assert (tmp_path / "fresh").read_text() == "ok\n"

    def test_a_symlinked_working_file_is_not_followed(self, repo, tmp_path):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        out = tmp_path / "out"
        victim = tmp_path / "victim"
        victim.write_text("keep\n")
        args = prompt_args(out, base, head)
        real_mkdir = Path.mkdir

        def mkdir_with_planted_link(self, *a, **k):
            real_mkdir(self, *a, **k)
            (self / "prompt.txt").symlink_to(victim)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Path, "mkdir", mkdir_with_planted_link)
            with pytest.raises(OSError):
                ai_review.prompt(args)

        assert victim.read_text() == "keep\n"

    def test_an_agent_without_a_model_is_refused(self, repo, tmp_path, monkeypatch):
        agents = tmp_path / "root" / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "no-model.md").write_text("---\nname: no-model\n---\nbody\n")
        monkeypatch.setattr(ai_review, "ROOT", tmp_path / "root")
        args = prompt_args(tmp_path / "o", "a", "b", "no-model", "1")

        with pytest.raises(SystemExit):
            ai_review.prompt(args)

    def test_an_agent_name_with_a_path_is_refused(self, repo, tmp_path):
        args = prompt_args(tmp_path, "a", "b", "../x", "1")

        with pytest.raises(SystemExit):
            ai_review.prompt(args)


GOOD = {"severity": "med", "file": "a.py", "line": 3, "summary": "twice"}


def write_result(directory: Path, reviewer: str, attempt: int = 1, number: int = 1, **overrides) -> None:
    result = {
        "is_error": False,
        "num_turns": 7,
        "total_cost_usd": 0.1234,
        "usage": {"input_tokens": 11, "output_tokens": 22, "cache_read_input_tokens": 33},
        "structured_output": {"findings": []},
    }
    result.update(overrides)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{reviewer}.{number}.{attempt}.json").write_text(json.dumps(result))


class TestAggregate:
    def run(
        self,
        tmp_path,
        capsys,
        reviewers=("code-review",),
        mode="review",
        gate=(),
        select_result="success",
        head="0123456789abcdef",
    ):
        code = run_aggregate(tmp_path, json.dumps(jobs(*reviewers)), json.dumps(list(gate)), mode, select_result, head)
        return code, capsys.readouterr().out

    def test_no_reviewers_passes(self, tmp_path, capsys):
        code, _ = self.run(tmp_path, capsys, reviewers=())

        assert code == 0
        assert (tmp_path / "comment.md").read_text().startswith("<!-- ai-review -->\n")

    def test_one_reviewer_with_its_file_passes(self, tmp_path, capsys):
        write_result(tmp_path / "results", "code-review")

        code, _ = self.run(tmp_path, capsys)

        assert code == 0
        assert "no valid result" not in (tmp_path / "comment.md").read_text()

    def test_a_newer_attempt_replaces_the_older_one_for_the_same_reviewer(self, tmp_path, capsys):
        write_result(
            tmp_path / "results", "docs-review", 1, structured_output={"findings": [{**GOOD, "severity": "high"}]}
        )
        write_result(tmp_path / "results", "docs-review", 2)

        code, _ = self.run(tmp_path, capsys, reviewers=("docs-review",))

        assert code == 0
        assert "high-severity" not in (tmp_path / "summary.md").read_text()

    def test_a_rerun_that_left_only_the_placeholder_does_not_inherit_the_older_pass(self, tmp_path, capsys):
        write_result(tmp_path / "results", "code-review", 1)
        (tmp_path / "results" / "code-review.1.2.json").write_text("{}")

        code, _ = self.run(tmp_path, capsys)

        assert code == 1
        assert "code-review: no valid result" in (tmp_path / "summary.md").read_text()

    def test_the_newest_attempt_counts_even_when_it_is_the_worse_one(self, tmp_path, capsys):
        write_result(tmp_path / "results", "docs-review", 9)
        write_result(
            tmp_path / "results", "docs-review", 10, structured_output={"findings": [{**GOOD, "severity": "high"}]}
        )

        code, _ = self.run(tmp_path, capsys, reviewers=("docs-review",))

        assert code == 1

    def test_each_reviewer_uses_its_own_newest_file(self, tmp_path, capsys):
        write_result(tmp_path / "results", "code-review", 1)
        write_result(tmp_path / "results", "docs-review", 2)

        code, _ = self.run(tmp_path, capsys, reviewers=("code-review", "docs-review"))

        assert code == 0
        summary = (tmp_path / "summary.md").read_text()
        assert "| code-review |" in summary and "| docs-review |" in summary

    @pytest.mark.parametrize(
        "name", ["code-review.1.json", "code-review.1.x.json", "code-review.1.-1.json", "code-review.1.1.2.json"]
    )
    def test_a_file_name_without_a_numeric_attempt_is_ignored(self, tmp_path, capsys, name):
        write_result(tmp_path / "results", "code-review", 1)
        (tmp_path / "results" / "code-review.1.1.json").rename(tmp_path / "results" / name)

        code, _ = self.run(tmp_path, capsys)

        assert code == 1
        assert "no valid result" in (tmp_path / "summary.md").read_text()

    def test_only_med_and_low_findings_pass_and_are_listed(self, tmp_path, capsys):
        findings = [GOOD, {**GOOD, "severity": "low", "line": None, "summary": "note <b>@owner [x](u) & `c`\nnext"}]
        write_result(tmp_path / "results", "code-review", structured_output={"findings": findings})

        code, _ = self.run(tmp_path, capsys)

        assert code == 0
        summary = (tmp_path / "summary.md").read_text()
        assert "| code-review | 0 | 1 | 1 | 7 | 11 | 22 | ? | 33 | $0.12 |" in summary
        assert "twice" in summary
        assert "`note <b>@owner [x](u) & 'c' next`" in summary
        assert "Cost is the CLI's estimate." in summary

    def test_a_high_finding_fails(self, tmp_path, capsys):
        write_result(
            tmp_path / "results", "code-review", structured_output={"findings": [{**GOOD, "severity": "high"}]}
        )

        assert self.run(tmp_path, capsys)[0] == 1

    def test_a_missing_result_fails_naming_the_reviewer(self, tmp_path, capsys):
        (tmp_path / "results").mkdir()

        code, _ = self.run(tmp_path, capsys, reviewers=("code-review", "safety-review"))

        assert code == 1
        comment = (tmp_path / "comment.md").read_text()
        assert "code-review: no valid result, so the check fails." in comment
        assert "safety-review: no valid result, so the check fails." in comment

    def test_a_failed_select_job_says_so(self, tmp_path, capsys):
        self.run(tmp_path, capsys, select_result="failure")

        assert "The select job did not succeed (failure), so the check fails." in (tmp_path / "comment.md").read_text()

    @pytest.mark.parametrize("field", ["reviewers", "gate"])
    @pytest.mark.parametrize("bad", ["{not json", '"code-review"', "[1]"])
    def test_a_malformed_list_fails_with_a_comment(self, tmp_path, capsys, field, bad):
        reviewers, gate = (bad, "[]") if field == "reviewers" else ("[]", bad)

        assert run_aggregate(tmp_path, reviewers, gate, "review", "success", "0123456") == 1
        assert "not valid JSON" in (tmp_path / "comment.md").read_text()

    def test_a_reviewer_name_that_is_a_path_fails(self, tmp_path, capsys):
        code, _ = self.run(tmp_path, capsys, reviewers=("../x",))

        assert code == 1
        assert "not valid JSON" in (tmp_path / "comment.md").read_text()

    def test_values_from_a_result_file_are_validated_and_escaped(self, tmp_path, capsys):
        write_result(
            tmp_path / "results",
            "code-review",
            num_turns="<b>x",
            total_cost_usd="free",
            usage={"input_tokens": "@a", "output_tokens": True, "cache_read_input_tokens": None},
            structured_output={"findings": [{**GOOD, "file": "a|b#c.py", "summary": "x"}]},
        )

        self.run(tmp_path, capsys)

        summary = (tmp_path / "summary.md").read_text()
        assert "| code-review | 0 | 1 | 0 | ? | ? | ? | ? | ? | ? |" in summary
        assert "`a|b#c.py:3`" in summary

    @pytest.mark.parametrize(
        "token",
        [
            "sk-ant-oat01-abc_DEF-123",
            "ghp_" + "a" * 36,
            "gho_" + "b" * 25,
            "ghu_" + "c" * 25,
            "ghs_" + "d" * 25,
            "ghr_" + "e" * 25,
            "github_pat_" + "F1_" * 10,
        ],
    )
    def test_a_token_in_a_finding_is_redacted_from_the_comment_and_summary(self, tmp_path, capsys, token):
        write_result(
            tmp_path / "results",
            "code-review",
            structured_output={"findings": [{**GOOD, "file": f"{token}.py", "summary": f"leaks {token} here"}]},
        )

        self.run(tmp_path, capsys)

        for name in ("comment.md", "summary.md"):
            text = (tmp_path / name).read_text()
            assert token not in text
            assert token[:12] not in text
        assert "[redacted]" in (tmp_path / "comment.md").read_text()

    @pytest.mark.parametrize(
        "bad",
        [
            {"is_error": True},
            {"is_error": None},
            {"structured_output": None},
            {"structured_output": {}},
            {"structured_output": {"findings": [{**GOOD, "severity": "critical"}]}},
            {"structured_output": {"findings": [{**GOOD, "extra": 1}]}},
            {"structured_output": {"findings": [{k: v for k, v in GOOD.items() if k != "file"}]}},
            {"structured_output": {"findings": [{**GOOD, "line": "3"}]}},
            {"structured_output": {"findings": [{**GOOD, "line": True}]}},
            {"structured_output": {"findings": "none"}},
        ],
    )
    def test_an_invalid_result_fails(self, tmp_path, capsys, bad):
        write_result(tmp_path / "results", "code-review", **bad)

        assert self.run(tmp_path, capsys)[0] == 1

    def test_an_unreadable_result_fails(self, tmp_path, capsys):
        folder = tmp_path / "results"
        folder.mkdir(parents=True)
        (folder / "code-review.1.1.json").write_text("{not json")

        assert self.run(tmp_path, capsys)[0] == 1

    def test_a_failed_select_job_fails_even_with_nothing_to_review(self, tmp_path, capsys):
        assert self.run(tmp_path, capsys, reviewers=(), select_result="failure")[0] == 1

    def test_a_blocked_fork_fails(self, tmp_path, capsys):
        code, _ = self.run(tmp_path, capsys, mode="blocked-fork")

        assert code == 1
        comment = (tmp_path / "comment.md").read_text()
        assert "comment `@claude review` on the Conversation tab" in comment
        assert "then add `ai-review-override` and merge." in comment

    def test_a_diff_that_is_too_large_passes_and_says_nobody_read_it(self, tmp_path, capsys):
        code, out = self.run(tmp_path, capsys, reviewers=("code-review", "docs-review"), mode="too-large")

        assert code == 0
        message = (
            "No reviewer read this pull request: it needs 2 review jobs and the check runs at most "
            f"{ai_review.MAX_REVIEW_JOBS}."
        )
        assert f"::warning::{message}" in out
        for name in ("summary.md", "comment.md"):
            assert message in (tmp_path / name).read_text()

    def test_a_diff_that_is_too_large_still_fails_when_it_changes_the_gate(self, tmp_path, capsys):
        code, _ = self.run(
            tmp_path, capsys, reviewers=("code-review",), mode="too-large", gate=["scripts/ai_review.py"]
        )

        assert code == 1
        assert "changes the review gate itself (`scripts/ai_review.py`)" in (tmp_path / "comment.md").read_text()

    def test_an_override_passes_with_a_notice(self, tmp_path, capsys):
        code, out = self.run(tmp_path, capsys, mode="override", gate=[".claude/settings.json"])

        assert code == 0
        assert "::notice::ai-review overridden by the owner at commit 0123456" in out
        for name in ("summary.md", "comment.md"):
            text = (tmp_path / name).read_text()
            assert "overridden by the owner at commit 0123456" in text
            assert "Check this is the commit you read." in text

    def test_an_override_at_a_head_that_is_not_a_commit_prints_a_question_mark(self, tmp_path, capsys):
        code, out = self.run(tmp_path, capsys, mode="override", head="$(id)")

        assert code == 0
        assert "::notice::ai-review overridden by the owner at commit ?" in out
        assert "at commit ?" in (tmp_path / "comment.md").read_text()

    def test_a_change_to_the_gate_fails_even_when_every_reviewer_is_clean(self, tmp_path, capsys):
        write_result(tmp_path / "results", "code-review")

        code, _ = self.run(tmp_path, capsys, gate=[".claude/settings.json"])

        assert code == 1
        assert "changes the review gate itself" in (tmp_path / "comment.md").read_text()

    def test_an_unknown_mode_fails(self, tmp_path, capsys):
        write_result(tmp_path / "results", "code-review")

        assert self.run(tmp_path, capsys, mode="")[0] == 1
        assert "Unknown review mode" in (tmp_path / "comment.md").read_text()

    def test_the_comment_stays_under_the_limit(self, tmp_path, capsys):
        findings = [{**GOOD, "summary": "x" * 500} for _ in range(300)]
        write_result(tmp_path / "results", "code-review", structured_output={"findings": findings})

        self.run(tmp_path, capsys)

        assert len((tmp_path / "comment.md").read_text()) <= 60_000


WORKFLOW_PATH = SCRIPT.parents[1] / ".github" / "workflows" / "ai-review.yml"
GATE_SCRIPT = 'python3 -I "$GITHUB_WORKSPACE/gate/scripts/ai_review.py"'


def workflow() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text())


def steps_of(job: str) -> list[dict]:
    return workflow()["jobs"][job]["steps"]


def checks_out_head(step: dict) -> bool:
    return str(step.get("uses", "")).startswith("actions/checkout@") and step["with"].get("path") == "pr"


HIGH = {"severity": "high", "file": "a.py", "line": 3, "summary": "breaks"}


def verdict_stdout(confirmed=False, reason="the code handles it", **overrides) -> str:
    result = {"is_error": False, "structured_output": {"confirmed": confirmed, "reason": reason}}
    result.update(overrides)
    return json.dumps(result)


class FakeCli:
    """Stands in for subprocess.run: answers each verify call by the finding in its prompt and records the calls."""

    def __init__(self, answers: dict | None = None, default=None):
        self.calls: list[tuple[list[str], str]] = []
        self.answers = answers or {}
        self.default = default if default is not None else subprocess.CompletedProcess([], 0, verdict_stdout(), "")

    def __call__(self, command, **kwargs):
        text = kwargs["input"]
        self.calls.append((command, text))
        assert kwargs["timeout"] == ai_review.VERIFY_TIMEOUT_S
        finding = json.loads(text.split("FINDING (JSON)\n")[1].split("\nEND OF FINDING")[0])
        answer = self.answers.get(finding["summary"], self.default)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def done(stdout: str, code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, stdout, "")


class TestVerify:
    def verify(self, tmp_path, monkeypatch, findings, cli: FakeCli, reviewer="code-review", model="sonnet"):
        write_result(tmp_path / "results", reviewer, structured_output={"findings": findings})
        monkeypatch.setattr(ai_review.subprocess, "run", cli)
        argv = ["verify", "--reviewer", reviewer, "--slice", "1", "--attempt", "1", "--model", model]
        argv += ["--out", str(tmp_path / "results"), "--cli", "/gate/claude"]
        return ai_review.verify(ai_review.parser().parse_args(argv))

    def aggregate(self, tmp_path, capsys, reviewers=("code-review",)):
        code = run_aggregate(tmp_path, json.dumps(jobs(*reviewers)), "[]", "review", "success", "0123456789abcdef")
        capsys.readouterr()
        return code

    def test_a_confirmed_high_still_fails(self, tmp_path, monkeypatch, capsys):
        cli = FakeCli(default=done(verdict_stdout(confirmed=True, reason="it holds")))

        assert self.verify(tmp_path, monkeypatch, [HIGH], cli) == 0

        assert self.aggregate(tmp_path, capsys) == 1

    def test_an_unconfirmed_high_passes_and_is_listed(self, tmp_path, monkeypatch, capsys):
        cli = FakeCli()

        self.verify(tmp_path, monkeypatch, [HIGH], cli)

        assert self.aggregate(tmp_path, capsys) == 0
        for name in ("summary.md", "comment.md"):
            text = (tmp_path / name).read_text()
            assert "Dropped after verification: 1" in text
            assert "(not confirmed: the code handles it)" in text
        assert "| code-review | 1 | 0 | 0 |" in (tmp_path / "summary.md").read_text()

    def test_the_dropped_finding_keeps_its_verdict_and_the_reason_is_cut_and_escaped(
        self, tmp_path, monkeypatch, capsys
    ):
        reason = "@owner " + "x" * 400
        self.verify(tmp_path, monkeypatch, [HIGH], FakeCli(default=done(verdict_stdout(reason=reason))))

        loaded = ai_review.load_result(tmp_path / "results" / "code-review.1.1.json")
        text = (tmp_path / "results" / "code-review.1.1.json").read_text()
        self.aggregate(tmp_path, capsys)
        comment = (tmp_path / "comment.md").read_text()

        assert loaded["findings"][0]["verified"] is False
        assert loaded["findings"][0]["reason"] == reason[: ai_review.VERIFY_REASON_LIMIT]
        assert json.loads(text)["verification"] == {"0": {"confirmed": False, "reason": reason[:200]}}
        assert "\\@owner" in comment
        assert "x" * 201 not in comment

    @pytest.mark.parametrize(
        "answer",
        [
            done(verdict_stdout(), 1),
            subprocess.TimeoutExpired("claude", 300),
            done("not json"),
            done(verdict_stdout(is_error=True)),
            done(json.dumps({"is_error": False})),
            done(json.dumps({"is_error": False, "structured_output": {"confirmed": False, "reason": "r", "x": 1}})),
            done(json.dumps({"is_error": False, "structured_output": {"confirmed": "false", "reason": "r"}})),
            done(json.dumps({"is_error": False, "structured_output": {"confirmed": False, "reason": 5}})),
        ],
        ids=["exit", "timeout", "non-json", "is_error", "no-answer", "extra-key", "string-bool", "reason-type"],
    )
    def test_every_unusable_answer_fails_closed(self, tmp_path, monkeypatch, capsys, answer):
        self.verify(tmp_path, monkeypatch, [HIGH], FakeCli(default=answer))

        assert self.aggregate(tmp_path, capsys) == 1
        assert "Dropped after verification" not in (tmp_path / "summary.md").read_text()
        assert "verification" not in json.loads((tmp_path / "results" / "code-review.1.1.json").read_text())

    def test_only_ten_highs_per_job_are_verified_and_the_rest_stand(self, tmp_path, monkeypatch, capsys):
        findings = [{**HIGH, "summary": f"h{i}"} for i in range(12)]
        cli = FakeCli()

        self.verify(tmp_path, monkeypatch, findings, cli)

        assert len(cli.calls) == 10
        assert sorted(
            json.loads((tmp_path / "results" / "code-review.1.1.json").read_text())["verification"]
        ) == sorted(str(i) for i in range(10))
        assert self.aggregate(tmp_path, capsys) == 1
        assert (tmp_path / "summary.md").read_text().count("found a high-severity problem") == 2

    def test_each_reviewer_job_has_its_own_budget(self, tmp_path, monkeypatch):
        findings = [{**HIGH, "summary": f"h{i}"} for i in range(12)]
        cli = FakeCli()

        self.verify(tmp_path, monkeypatch, findings, cli, reviewer="code-review")
        self.verify(tmp_path, monkeypatch, findings, cli, reviewer="docs-review")

        assert len(cli.calls) == 20

    @pytest.mark.parametrize("severity", ["med", "low"])
    def test_med_and_low_are_never_verified(self, tmp_path, monkeypatch, severity):
        cli = FakeCli()

        self.verify(tmp_path, monkeypatch, [{**HIGH, "severity": severity}], cli)

        assert cli.calls == []

    def test_the_call_uses_the_reviewers_model_and_the_review_steps_limits(self, tmp_path, monkeypatch):
        cli = FakeCli()
        # Not the default model, so a call that ignored --model would fail here.
        model = "opus"

        self.verify(tmp_path, monkeypatch, [HIGH], cli, reviewer="safety-review", model=model)

        ((command, text),) = cli.calls
        assert command[0] == "/gate/claude"
        assert command[command.index("--model") + 1] == model
        assert command[command.index("--max-turns") + 1] == "15"
        assert command[command.index("--tools") + 1] == "Read,Grep,Glob"
        assert command[command.index("--add-dir") + 1] == str(tmp_path / "results")
        assert command[command.index("--disallowedTools") + 1] == ai_review.DENY_RULES
        assert command[command.index("--json-schema") + 1] == json.dumps(ai_review.VERIFY_SCHEMA)
        assert "--strict-mcp-config" in command and "--no-session-persistence" in command
        assert command[command.index("--setting-sources") + 1] == ""
        assert str(tmp_path / "results" / "diff.patch") in text

    def test_a_forged_verification_inside_structured_output_is_ignored(self, tmp_path, capsys):
        forged = {**HIGH, "verified": False, "reason": "fine"}
        write_result(tmp_path / "results", "code-review", structured_output={"findings": [forged]})

        assert ai_review.load_result(tmp_path / "results" / "code-review.1.1.json") is None
        assert self.aggregate(tmp_path, capsys) == 1
        write_result(
            tmp_path / "results", "code-review", structured_output={"findings": [HIGH], "verification": {"0": 1}}
        )
        assert self.aggregate(tmp_path, capsys) == 1

    @pytest.mark.parametrize(
        "verification",
        [
            {"1": {"confirmed": False, "reason": "r"}},
            {"x": {"confirmed": False, "reason": "r"}},
            {"0": {"confirmed": "no", "reason": "r"}},
            {"0": {"confirmed": False}},
            {"0": {"confirmed": False, "reason": 3}},
            {"0": {"confirmed": False, "reason": "r", "x": 1}},
            {"0": "dropped"},
            ["x"],
        ],
    )
    def test_a_verdict_for_the_wrong_index_or_in_the_wrong_shape_changes_nothing(self, tmp_path, capsys, verification):
        write_result(
            tmp_path / "results", "code-review", structured_output={"findings": [HIGH]}, verification=verification
        )

        assert self.aggregate(tmp_path, capsys) == 1

    def test_only_the_rejected_high_is_dropped_among_a_med_and_two_highs(self, tmp_path, monkeypatch, capsys):
        findings = [{**HIGH, "severity": "med", "summary": "m"}, {**HIGH, "summary": "a"}, {**HIGH, "summary": "b"}]
        cli = FakeCli(
            default=done(verdict_stdout(confirmed=True, reason="holds")), answers={"a": done(verdict_stdout())}
        )

        self.verify(tmp_path, monkeypatch, findings, cli)

        verification = json.loads((tmp_path / "results" / "code-review.1.1.json").read_text())["verification"]
        assert sorted(verification) == ["1", "2"]
        assert verification["1"]["confirmed"] is False and verification["2"]["confirmed"] is True
        assert self.aggregate(tmp_path, capsys) == 1
        summary = (tmp_path / "summary.md").read_text()
        assert summary.count("found a high-severity problem") == 1
        assert "Dropped after verification: 1" in summary

    def test_two_reviewers_are_judged_on_their_own_verdicts(self, tmp_path, monkeypatch, capsys):
        self.verify(tmp_path, monkeypatch, [HIGH], FakeCli(), reviewer="code-review")
        self.verify(
            tmp_path, monkeypatch, [HIGH], FakeCli(default=done(verdict_stdout(confirmed=True))), reviewer="docs-review"
        )

        assert self.aggregate(tmp_path, capsys, reviewers=("code-review",)) == 0
        assert self.aggregate(tmp_path, capsys, reviewers=("code-review", "docs-review")) == 1
        summary = (tmp_path / "summary.md").read_text()
        assert summary.count("found a high-severity problem") == 1
        assert "docs-review found" in summary

    def test_an_exception_in_one_call_counts_that_finding_as_confirmed(self, tmp_path, monkeypatch, capsys):
        findings = [{**HIGH, "summary": "a"}, {**HIGH, "summary": "b"}]
        cli = FakeCli(answers={"a": RuntimeError("boom")})

        self.verify(tmp_path, monkeypatch, findings, cli)

        verification = json.loads((tmp_path / "results" / "code-review.1.1.json").read_text())["verification"]
        assert list(verification) == ["1"]
        assert self.aggregate(tmp_path, capsys) == 1
        assert (tmp_path / "summary.md").read_text().count("found a high-severity problem") == 1

    def test_the_verifiers_reason_is_cut_and_redacted_when_parsed(self):
        reason = "see sk-ant-abc123 " + "y" * 500

        parsed = ai_review.parsed_verdict(verdict_stdout(reason=reason))

        assert len(parsed["reason"]) == ai_review.VERIFY_REASON_LIMIT
        assert "sk-ant" not in parsed["reason"]
        assert "[redacted]" in parsed["reason"]

    def test_a_verdict_for_a_non_high_finding_changes_nothing(self, tmp_path):
        med = {**HIGH, "severity": "med"}
        verification = {"0": {"confirmed": False, "reason": "r"}}
        write_result(
            tmp_path / "results", "code-review", structured_output={"findings": [med]}, verification=verification
        )

        loaded = ai_review.load_result(tmp_path / "results" / "code-review.1.1.json")

        assert loaded["findings"] == [med]

    def test_an_invalid_result_is_left_alone(self, tmp_path, monkeypatch):
        (tmp_path / "results").mkdir()
        (tmp_path / "results" / "code-review.1.1.json").write_text("{}")
        cli = FakeCli()
        monkeypatch.setattr(ai_review.subprocess, "run", cli)
        argv = ["verify", "--reviewer", "code-review", "--slice", "1", "--attempt", "1", "--model", "sonnet"]
        argv += ["--out", str(tmp_path / "results"), "--cli", "c"]

        assert ai_review.verify(ai_review.parser().parse_args(argv)) == 0
        assert cli.calls == []
        assert (tmp_path / "results" / "code-review.1.1.json").read_text() == "{}"

    @pytest.mark.parametrize(
        ("reviewer", "attempt", "result_path"),
        [("../x", "1", "x.1.1.json"), ("code-review", "x", "results/code-review.1.x.json")],
        ids=["reviewer", "attempt"],
    )
    def test_a_reviewer_or_attempt_that_is_not_one_is_never_read(
        self, tmp_path, monkeypatch, capsys, reviewer, attempt, result_path
    ):
        write_result(tmp_path / "results", "code-review")
        # A result that would be verified sits where the bad value points.
        planted = tmp_path / result_path
        planted.write_text(json.dumps({"is_error": False, "structured_output": {"findings": [HIGH]}}))
        before = planted.read_text()
        cli = FakeCli()
        monkeypatch.setattr(ai_review.subprocess, "run", cli)
        argv = ["verify", "--reviewer", reviewer, "--slice", "1", "--attempt", attempt, "--model", "sonnet"]
        argv += ["--out", str(tmp_path / "results"), "--cli", "c"]

        assert ai_review.verify(ai_review.parser().parse_args(argv)) == 0

        assert cli.calls == []
        assert planted.read_text() == before
        assert "bad reviewer or attempt" in capsys.readouterr().out

    def test_the_deny_rules_match_the_workflow_review_step(self):
        step = next(s for s in steps_of("review") if s.get("name", "").startswith("Review"))

        assert f'--disallowedTools "{ai_review.DENY_RULES}"' in step["run"]

    def test_the_verifier_is_told_the_diff_may_be_one_slice(self, tmp_path, monkeypatch):
        cli = FakeCli()

        self.verify(tmp_path, monkeypatch, [HIGH], cli)

        text = " ".join(cli.calls[0][1].split())
        assert "may hold one slice" in text
        assert "claim about another file, check that file in the checkout before you reject it" in text


class TestVerifyStep:
    def test_the_verify_step_runs_after_review_and_before_the_upload_with_the_base_copy(self):
        steps = steps_of("review")
        review = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("Review"))
        verify = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("Verify"))
        step = steps[verify]

        assert review < verify < len(steps) - 1
        assert "upload-artifact" in steps[-1]["uses"]
        assert step["working-directory"] == "pr"
        assert f"{GATE_SCRIPT} verify" in step["run"]
        assert "[0-9]" in step["run"]
        assert step["if"] == "steps.secret.outputs.present == 'true'"
        assert step["env"]["ATTEMPT"] == "${{ github.run_attempt }}"
        assert '--cli "$GITHUB_WORKSPACE/gate/scripts/claude-cli/node_modules/.bin/claude"' in step["run"]
        assert "Bash" not in step["run"]

    def test_the_review_job_has_time_for_the_review_and_every_verify_call(self):
        job = workflow()["jobs"]["review"]
        review = next(s for s in job["steps"] if s.get("name", "").startswith("Review"))
        verify_minutes = math.ceil(ai_review.MAX_VERIFY / ai_review.VERIFY_WORKERS) * ai_review.VERIFY_TIMEOUT_S / 60

        assert review["timeout-minutes"] + verify_minutes < job["timeout-minutes"]


BASE_SHA, HEAD_SHA = "b" * 40, "h" * 40
# (base branch, head branch, head repository, is it a release)
EVENTS = [
    ("main", "dev", "o/r", True),
    ("master", "dev", "o/r", True),
    ("main", "Dev", "o/r", False),
    ("main", "dev", "stranger/r", False),
    ("main", "dev", "O/R", False),
    ("main", "feature", "o/r", False),
    ("dev", "dev", "o/r", False),
    ("MAIN", "dev", "o/r", False),
]


def gate_step() -> dict:
    return next(step for step in steps_of("select") if step.get("id") == "gate")


class TestReleaseGate:
    @pytest.mark.parametrize(("base_ref", "head_ref", "head_repo", "release"), EVENTS)
    def test_the_workflow_and_select_agree_on_what_a_release_is(
        self, repo, tmp_path, capsys, base_ref, head_ref, head_repo, release
    ):
        output = tmp_path / "output"
        env = {
            "PATH": os.environ["PATH"],
            "GITHUB_OUTPUT": str(output),
            "BASE_REF": base_ref,
            "HEAD_REF": head_ref,
            "HEAD_REPO": head_repo,
            "REPO": "o/r",
            "BASE_SHA": BASE_SHA,
            "HEAD_SHA": HEAD_SHA,
        }
        subprocess.run(["bash", "-c", gate_step()["run"]], env=env, check=True)
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        event = event_file(tmp_path, head_ref=head_ref, head_repo=head_repo)
        picked = select(capsys, base, head, event, base_ref=base_ref)

        assert output.read_text() == f"sha={HEAD_SHA if release else BASE_SHA}\n"
        assert (picked["reviewers"] == jobs("architecture-review")) is release

    def test_the_step_takes_its_values_from_the_event_through_the_environment(self):
        step = gate_step()

        assert step["env"] == {
            "BASE_REF": "${{ github.event.pull_request.base.ref }}",
            "HEAD_REF": "${{ github.event.pull_request.head.ref }}",
            "HEAD_REPO": "${{ github.event.pull_request.head.repo.full_name }}",
            "REPO": "${{ github.repository }}",
            "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
            "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        }
        assert "${{" not in step["run"]

    def test_every_gate_checkout_uses_that_commit_and_never_an_empty_ref(self):
        refs = {
            name: step["with"]["ref"]
            for name, job in workflow()["jobs"].items()
            for step in job["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout") and step["with"].get("path") == "gate"
        }
        # An empty ref would check out the pull request's merge commit, so a failed select falls back to the base.
        passed_on = "${{ needs.select.outputs.gate_sha || github.event.pull_request.base.sha }}"

        assert refs == {
            "select": "${{ steps.gate.outputs.sha }}",
            "review": passed_on,
            "ai-review": passed_on,
            "comment": passed_on,
        }
        assert workflow()["jobs"]["select"]["outputs"]["gate_sha"] == "${{ steps.gate.outputs.sha }}"
        for name in ("review", "ai-review", "comment"):
            needs = workflow()["jobs"][name]["needs"]
            assert "select" in ([needs] if isinstance(needs, str) else needs)

    def test_the_check_names_the_step_that_stopped_the_reviewer_and_still_fails(self, tmp_path, capsys):
        (tmp_path / "results").mkdir()
        (tmp_path / "results" / "code-review.1.1.json").write_text('{"failed_step": "install-cli"}')

        code, _ = TestAggregate().run(tmp_path, capsys)

        assert code == 1
        assert "never started (the step `install-cli` failed)" in (tmp_path / "summary.md").read_text()

    def test_every_step_before_the_review_has_an_id_the_placeholder_can_name(self):
        steps = steps_of("review")
        start = next(i for i, step in enumerate(steps) if step.get("name") == "Write the placeholder result")
        end = next(i for i, step in enumerate(steps) if step.get("id") == "review")

        for step in steps[start + 1 : end + 1]:
            assert re.fullmatch(ai_review.AGENT_NAME, step["id"])


class TestWorkflow:
    def test_a_rerun_shares_no_concurrency_group_with_the_override(self):
        """In one group it would cancel the owner's override, or take its place in the queue."""
        concurrency = workflow()["concurrency"]

        assert concurrency["group"] == (
            "ai-review-${{ github.event.pull_request.number }}-"
            "${{ github.run_attempt == '1' && 'new' || github.run_id }}"
        )
        assert concurrency["cancel-in-progress"] == "${{ github.event.action != 'labeled' }}"

    def test_the_workflow_finds_its_comment_by_the_marker_the_script_writes(self):
        assert ai_review.COMMENT_MARKER in WORKFLOW_PATH.read_text()

    def test_every_step_that_calls_the_script_runs_the_base_copy_in_isolated_mode(self):
        calls = [
            step["run"]
            for job in workflow()["jobs"].values()
            for step in job["steps"]
            if "ai_review.py" in step.get("run", "")
        ]

        assert len(calls) == 7
        assert all(call.count("ai_review.py") == call.count(GATE_SCRIPT) for call in calls)

    @pytest.mark.parametrize(("job", "step_id"), [("select", "select"), ("review", "prompt")])
    def test_select_and_prompt_run_in_the_head_checkout(self, job, step_id):
        step = next(step for step in steps_of(job) if step.get("id") == step_id)

        assert step["working-directory"] == "pr"

    def test_the_head_goes_in_pr_and_the_base_in_gate(self):
        for job in ("select", "review"):
            paths = [s["with"]["path"] for s in steps_of(job) if str(s.get("uses", "")).startswith("actions/checkout")]
            assert paths == ["pr", "gate"]

    def test_the_cli_is_installed_and_run_from_the_base_copy(self):
        runs = " ".join(step.get("run", "") for step in steps_of("review"))

        assert "npm ci --prefix gate/" in runs
        assert '"$GITHUB_WORKSPACE/gate/scripts/claude-cli/node_modules/.bin/claude" -p' in runs
        assert 'chmod -R a-w "$GITHUB_WORKSPACE/gate"' in runs
        assert "pr/scripts/claude-cli" not in runs

    def test_the_check_name_includes_the_base_branch_so_a_retarget_needs_a_new_review(self):
        assert workflow()["jobs"]["ai-review"]["name"] == "ai-review (${{ github.event.pull_request.base.ref }})"

    @pytest.mark.parametrize("job", ["ai-review", "comment"])
    def test_a_cancelled_run_is_not_a_pass_and_drafts_are_skipped(self, job):
        condition = workflow()["jobs"][job]["if"]

        assert "!cancelled()" in condition
        assert "github.event.pull_request.draft == false" in condition
        assert "always()" not in condition

    @pytest.mark.parametrize("job", ["select", "review"])
    def test_symlinks_are_deleted_before_any_step_that_holds_the_token(self, job):
        steps = steps_of(job)
        head = next(i for i, step in enumerate(steps) if checks_out_head(step))
        removal = next(i for i, step in enumerate(steps) if "unlink-symlinks" in step.get("run", ""))
        token = [i for i, step in enumerate(steps) if "CLAUDE_CODE_OAUTH_TOKEN" in step.get("env", {})]

        assert steps[removal]["working-directory"] == "pr"
        assert GATE_SCRIPT in steps[removal]["run"]
        assert head < removal
        assert all(removal < i for i in token)
        # No step between the head checkout and the removal runs anything of the pull request's.
        assert all("run" not in steps[i] or i == removal for i in range(head + 1, removal + 1))

    def test_no_step_writes_inside_the_head_checkout(self):
        for job in workflow()["jobs"].values():
            for step in job["steps"]:
                run = step.get("run", "")
                assert not re.search(r">\s*\"?(\./)?pr/", run)
                assert "--out pr" not in run
                assert ".ai-review" not in run
        runs = " ".join(step.get("run", "") for step in steps_of("review"))
        assert '--out "$RUNNER_TEMP/ai-review"' in runs
        assert '< "$RUNNER_TEMP/ai-review/prompt.txt" > "$RUNNER_TEMP/ai-review/$REVIEWER.$SLICE.$ATTEMPT.json"' in runs

    def test_the_model_runs_in_the_head_checkout_with_the_working_files_outside_it(self):
        step = next(step for step in steps_of("review") if "CLAUDE_CODE_OAUTH_TOKEN" in step.get("env", {}))

        assert step["working-directory"] == "pr"
        assert '--add-dir "$RUNNER_TEMP/ai-review"' in step["run"]
        upload = steps_of("review")[-1]["with"]["path"]
        assert (
            upload
            == "${{ runner.temp }}/ai-review/${{ matrix.reviewer }}.${{ matrix.slice }}.${{ github.run_attempt }}.json"
        )
        assert step["env"]["ATTEMPT"] == "${{ github.run_attempt }}"
        assert "[0-9]" in step["run"]

    def test_artifact_names_carry_the_attempt_and_the_comment_is_fetched_by_exact_name(self):
        upload = steps_of("review")[-1]["with"]
        assert upload["name"] == "ai-review-${{ matrix.reviewer }}-${{ matrix.slice }}-${{ github.run_attempt }}"
        comment_upload = next(s for s in steps_of("ai-review") if "upload-artifact" in s.get("uses", ""))
        assert comment_upload["with"]["name"] == "comment-${{ github.run_attempt }}"
        assert comment_upload["with"]["path"] == "${{ runner.temp }}/ai-review/comment.${{ github.run_attempt }}.md"
        results = next(s for s in steps_of("ai-review") if "download-artifact" in s.get("uses", ""))
        assert results["with"]["pattern"] == "ai-review-*"
        fetch = next(s for s in steps_of("comment") if "download-artifact" in s.get("uses", ""))
        # A re-run of the comment job alone has no artifact of its own attempt, so it takes every attempt's.
        assert fetch["with"]["pattern"] == "comment-*"
        assert fetch["with"]["merge-multiple"] is True
        assert "name" not in fetch["with"]
        post = next(s for s in steps_of("comment") if "newest-comment" in s.get("run", ""))
        assert GATE_SCRIPT in post["run"]

    def test_the_aggregate_names_the_comment_file_by_attempt(self):
        step = next(s for s in steps_of("ai-review") if s.get("id") == "aggregate")

        assert step["env"]["ATTEMPT"] == "${{ github.run_attempt }}"
        assert '--comment "$RUNNER_TEMP/ai-review/comment.$ATTEMPT.md"' in step["run"]
        assert "[0-9]" in step["run"]

    def test_the_placeholder_is_written_before_the_checkout_and_the_upload_always_runs(self):
        steps = steps_of("review")
        placeholder = next(i for i, s in enumerate(steps) if "{}" in s.get("run", ""))
        first_checkout = next(i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("actions/checkout@"))
        run = steps[placeholder]["run"]

        assert placeholder < first_checkout
        assert "mkdir -m 700" in run
        assert '"$RUNNER_TEMP/ai-review/$REVIEWER.$SLICE.$ATTEMPT.json"' in run
        assert steps[placeholder]["env"]["ATTEMPT"] == "${{ github.run_attempt }}"
        assert steps[placeholder].get("if") is None
        assert steps[-1]["if"] == "always()"
        assert "upload-artifact" in steps[-1]["uses"]

    def test_the_aggregate_download_puts_every_result_in_one_folder(self):
        # Without merge-multiple the layout depends on the artifact count: one artifact is not put in a subfolder.
        download = next(s for s in steps_of("ai-review") if "download-artifact" in s.get("uses", ""))
        assert download["with"]["merge-multiple"] is True


class TestReviewJobResult:
    """A review job that died without uploading leaves the older attempt's pass as the newest file."""

    @pytest.mark.parametrize(
        ("reviewers", "result", "code"),
        [
            (("code-review",), "success", 0),
            (("code-review",), "failure", 1),
            (("code-review",), "cancelled", 1),
            (("code-review",), "skipped", 1),
            (("code-review",), "", 1),
            ((), "skipped", 0),
            ((), "failure", 1),
        ],
    )
    def test_the_check_needs_the_review_jobs_to_have_succeeded(
        self, tmp_path, capsys, monkeypatch, reviewers, result, code
    ):
        for reviewer in reviewers:
            write_result(tmp_path / "results", reviewer)
        monkeypatch.setenv("REVIEW_RESULT", result)

        assert TestAggregate().run(tmp_path, capsys, reviewers=reviewers)[0] == code
        summary = (tmp_path / "summary.md").read_text()
        assert ("review jobs did not all succeed" in summary) == bool(code)

    def test_the_override_does_not_need_review_jobs(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setenv("REVIEW_RESULT", "skipped")

        assert TestAggregate().run(tmp_path, capsys, mode="override")[0] == 0

    def test_the_workflow_hands_over_the_review_jobs_result(self):
        step = next(s for s in steps_of("ai-review") if s.get("id") == "aggregate")

        assert step["env"]["REVIEW_RESULT"] == "${{ needs.review.result }}"
        # Not a flag: a pull request into dev runs dev's older script, which would refuse it and block the override.
        assert "--review-result" not in step["run"]

    def test_findings_do_not_fail_the_review_job(self):
        for name in ("Review", "Verify"):
            step = next(s for s in steps_of("review") if s.get("name", "").startswith(name))

            assert step["run"].rstrip().endswith("exit 0")


class TestNewestComment:
    def run(self, tmp_path, capsys):
        args = ai_review.parser().parse_args(["newest-comment", "--dir", str(tmp_path)])
        code = ai_review.newest_comment_step(args)
        return code, capsys.readouterr().out.strip()

    def test_the_highest_attempt_wins_by_number_not_by_text(self, tmp_path, capsys):
        for attempt in (1, 2, 10):
            (tmp_path / f"comment.{attempt}.md").write_text("x")

        assert self.run(tmp_path, capsys) == (0, str(tmp_path / "comment.10.md"))

    @pytest.mark.parametrize("name", ["comment.md", "comment.x.md", "comment.-1.md", "comment.1.2.md", "other.9.md"])
    def test_other_names_are_ignored(self, tmp_path, capsys, name):
        (tmp_path / name).write_text("x")
        (tmp_path / "comment.3.md").write_text("x")

        assert self.run(tmp_path, capsys) == (0, str(tmp_path / "comment.3.md"))

    def test_no_comment_file_fails(self, tmp_path, capsys):
        assert self.run(tmp_path, capsys) == (1, "")

    def test_a_missing_folder_fails(self, tmp_path, capsys):
        assert self.run(tmp_path / "none", capsys) == (1, "")


class TestGateFromACopy:
    """The gate copy supplies the scripts, hooks and agents; the working directory supplies the repository."""

    def test_select_and_prompt_use_the_gate_copy_and_the_current_repository(self, repo, tmp_path):
        gate = tmp_path / "gate"
        shutil.copytree(SCRIPT.parents[1] / "scripts", gate / "scripts")
        # Only what the script reads: the rest of .claude can hold whole agent worktrees.
        for folder in ("hooks", "agents"):
            shutil.copytree(SCRIPT.parents[1] / ".claude" / folder, gate / ".claude" / folder)
        hook = gate / ".claude" / "hooks" / "review_paths.py"
        hook.write_text(hook.read_text().replace('"Dockerfile",', '"Dockerfile", "only_in_gate/",', 1))
        agent = gate / ".claude" / "agents" / "code-review.md"
        agent.write_text(agent.read_text() + "\nGATE-COPY-MARKER\n")
        base, head = commit_files(repo, only_in_gate__x="X\n", **{f"{PKG}__config__x.py": "X = 1\n"})
        event = event_file(tmp_path)
        script = str(gate / "scripts" / "ai_review.py")

        picked = subprocess.run(
            [sys.executable, "-I", script, "select", "--base", base, "--head", head, "--base-ref", "dev"]
            + ["--event", str(event), "--owner", "owner", "--repo", "o/r"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        out = tmp_path / "out"
        subprocess.run(
            [sys.executable, "-I", script, "prompt", "--agent", "code-review", "--base", base, "--head", head]
            + ["--slices", "1", "--pr", "1", "--out", str(out)],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )

        # only the gate copy's rules know only_in_gate/
        assert f"reviewers={json.dumps(jobs('code-review', 'safety-review'))}" in picked
        assert "GATE-COPY-MARKER" in (out / "prompt.txt").read_text()
        assert "only_in_gate/x" in (out / "diff.patch").read_text()
        assert os.path.isdir(out)


class TestSafetyReviewModel:
    """The safety-review model follows the paths: opus for the risky ones, its own frontmatter model otherwise."""

    @pytest.mark.parametrize(
        "path",
        [
            f"{PKG}__output__x.py",
            f"{PKG}__processing__x.py",
            f"{PKG}__gpu__x.py",
            f"{PKG}__jobs__x.py",
            f"{PKG}__upgrade.py",
            f"{PKG}__web__settings_manager.py",
            f"{PKG}__web__auth.py",
            f"{PKG}__web__webhooks.py",
            f"{PKG}__web__webhook_router.py",
            f"{PKG}__utils.py",
            "Dockerfile",
        ],
    )
    def test_safety_review_runs_on_opus_for_each_opus_path(self, repo, tmp_path, capsys, path):
        base, head = commit_files(repo, **{path: "X = 1\n"})
        out = tmp_path / "out"
        args = prompt_args(out, base, head, "safety-review", "1")

        assert ai_review.prompt(args) == 0

        assert "model=opus" in capsys.readouterr().out.splitlines()

    @pytest.mark.parametrize(
        "path", [f"{PKG}__servers__x.py", f"{PKG}__markers__publishers__x.py", f"{PKG}__web__routes__api_jobs.py"]
    )
    def test_safety_review_stays_on_its_frontmatter_model_for_servers_routes_and_publishers(
        self, repo, tmp_path, capsys, path
    ):
        base, head = commit_files(repo, **{path: "X = 1\n"})
        out = tmp_path / "out"
        args = prompt_args(out, base, head, "safety-review", "1")

        assert ai_review.prompt(args) == 0

        assert "model=sonnet" in capsys.readouterr().out.splitlines()

    def test_other_reviewers_never_switch_to_opus(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__output__x.py": "X = 1\n"})
        out = tmp_path / "out"
        args = prompt_args(out, base, head, "code-review", "1")

        assert ai_review.prompt(args) == 0

        assert "model=sonnet" in capsys.readouterr().out.splitlines()


class TestDependabot:
    """Dependabot pull requests are reviewed like any same-repo pull request; its gate-file bumps need the override."""

    def test_dependabot_bump_of_dependency_files_selects_review_not_blocked(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{"pyproject.toml": "a = 1\n", "requirements.txt": "x==2\n"})

        result = select(capsys, base, head, event_file(tmp_path, sender="dependabot[bot]"))

        assert result["mode"] == "review"
        assert result["reviewers"] == jobs("code-review")
        assert result["gate_files"] == []

    def test_dependabot_bump_of_a_workflow_or_issue_bot_lockfile_is_a_gate_file(self, repo, tmp_path, capsys):
        base, head = commit_files(
            repo, **{".github__workflows__ci.yml": "a: 1\n", "scripts__claude-cli__package-lock.json": "{}\n"}
        )

        result = select(capsys, base, head, event_file(tmp_path, sender="dependabot[bot]"))

        assert result["gate_files"] == [".github/workflows/ci.yml", "scripts/claude-cli/package-lock.json"]


def test_asking_whether_a_file_is_a_gate_file_leaves_sys_path_alone():
    before = list(sys.path)

    assert ai_review.is_gate_file("media_preview_generator/x.py") is False
    assert ai_review.is_gate_file("sub/AGENTS.md") is True
    assert sys.path == before


def file_section(path: str, lines: int) -> str:
    return f"diff --git a/{path} b/{path}\n+++ b/{path}\n" + "+x\n" * lines


class TestSlices:
    def test_a_patch_under_the_cap_is_one_unchanged_slice(self):
        patch = file_section("a.py", 2) + file_section("b.py", 2)

        assert ai_review.split_patch(patch) == [patch]
        assert ai_review.split_patch("") == [""]

    def test_a_large_patch_is_cut_between_files_and_loses_nothing(self, monkeypatch):
        sections = [file_section(f"{name}.py", 20) for name in "abcde"]
        monkeypatch.setattr(ai_review, "SLICE_BYTES", len(sections[0]) * 2)

        assert ai_review.split_patch("".join(sections)) == [
            sections[0] + sections[1],
            sections[2] + sections[3],
            sections[4],
        ]

    def test_a_file_that_changes_type_stays_in_one_slice(self, monkeypatch):
        twice = file_section("a", 30) * 2
        monkeypatch.setattr(ai_review, "SLICE_BYTES", len(twice))

        assert ai_review.split_patch(file_section("0", 30) + twice) == [file_section("0", 30), twice]

    def test_select_and_prompt_give_one_job_and_one_patch_per_slice(self, repo, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(ai_review, "SLICE_BYTES", 600)
        files = {f"{PKG}__config__{name}.py": "X = 1\n" * 40 for name in ("a", "b")}
        base, head = commit_files(repo, **files)

        picked = select(capsys, base, head, event_file(tmp_path))

        assert picked["reviewers"] == [
            {"reviewer": "code-review", "slice": 1, "slices": 2},
            {"reviewer": "code-review", "slice": 2, "slices": 2},
        ]
        for number, name, other in ((1, "a", "b"), (2, "b", "a")):
            out = tmp_path / f"out{number}"
            args = prompt_args(out, base, head, "code-review", "7", "--slice", str(number), "--slices", "2")
            assert ai_review.prompt(args) == 0
            patch = (out / "diff.patch").read_text()
            assert f"config/{name}.py" in patch and f"config/{other}.py" not in patch
            assert len((out / "files.txt").read_text().split()) == 2
            assert f"slice {number} of 2" in (out / "prompt.txt").read_text()

    @pytest.mark.parametrize(("most", "mode"), [(4, "review"), (3, "too-large")])
    def test_the_job_limit_counts_reviewers_times_slices(self, repo, tmp_path, capsys, monkeypatch, most, mode):
        monkeypatch.setattr(ai_review, "SLICE_BYTES", 700)
        monkeypatch.setattr(ai_review, "MAX_REVIEW_JOBS", most)
        base, head = commit_files(repo, **{f"{PKG}__output__{name}.py": "X = 1\n" * 60 for name in ("a", "b")})

        result = select(capsys, base, head, event_file(tmp_path))

        assert [(job["reviewer"], job["slice"]) for job in result["reviewers"]] == [
            ("code-review", 1),
            ("code-review", 2),
            ("safety-review", 1),
            ("safety-review", 2),
        ]
        assert result["mode"] == mode

    def test_the_owner_can_override_a_diff_that_is_too_large(self, repo, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(ai_review, "MAX_REVIEW_JOBS", 0)
        base, head = commit_files(repo, **{f"{PKG}__config__a.py": "X = 1\n"})
        event = event_file(tmp_path, action="labeled", label=ai_review.OVERRIDE_LABEL)

        assert select(capsys, base, head, event)["mode"] == "override"

    @pytest.mark.parametrize("number", [0, 2])
    def test_a_slice_the_diff_does_not_have_is_refused(self, repo, tmp_path, number):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        args = prompt_args(tmp_path / "out", base, head, "code-review", "7", "--slice", str(number))

        with pytest.raises(SystemExit):
            ai_review.prompt(args)

    def test_the_docs_dump_is_listed_and_named_but_left_out_of_the_patch(self, repo, tmp_path):
        base, head = commit_files(repo, **{"docs__llms-full.txt": "GENERATED\n", "README.md": "words\n"})
        out = tmp_path / "out"

        ai_review.prompt(prompt_args(out, base, head))

        assert "GENERATED" not in (out / "diff.patch").read_text()
        assert "words" in (out / "diff.patch").read_text()
        assert "docs/llms-full.txt" in (out / "files.txt").read_text().split()
        assert 'Left out of the patch: "docs/llms-full.txt"' in (out / "prompt.txt").read_text()

    def test_a_binary_left_out_of_the_patch_is_named_in_the_prompt(self, repo, tmp_path):
        base, head = commit_bytes(repo, {"docs/shot.png": b"\x89PNG\x00\x01", "a.md": b"words\n"})
        out = tmp_path / "out"

        ai_review.prompt(prompt_args(out, base, head))

        assert 'Left out of the patch: "docs/shot.png"' in (out / "prompt.txt").read_text()

    @pytest.mark.parametrize(
        "path",
        [
            "docs/Gemfile.lock",
            "scripts/claude-cli/package-lock.json",
            "plugin/packages.lock.json",
            "requirements.lock.txt",
            "node/worker-env.lock",
            "other/llms-full.txt",
        ],
    )
    def test_a_lockfile_is_in_the_patch(self, repo, tmp_path, path):
        base, head = commit_files(repo, **{path.replace("/", "__"): "swapped-package\n"})
        out = tmp_path / "out"

        ai_review.prompt(prompt_args(out, base, head))

        assert "swapped-package" in (out / "diff.patch").read_text()
        assert "Left out of the patch" not in (out / "prompt.txt").read_text()

    # item 1
    @staticmethod
    def rebuilt(pieces: list[str]) -> str:
        """The pieces of one file put back together: every later piece loses its header and the note."""
        header = pieces[0][: pieces[0].index("\n@@ ") + 1]
        text = pieces[0]
        for piece in pieces[1:]:
            assert piece.startswith(header + "ai-review: this file goes on from the previous slice, at about line ")
            text += piece[len(header) :].partition("\n")[2]
        return text

    @pytest.mark.parametrize("change", ["new file", "rewrite"])
    def test_one_file_over_the_cap_is_cut_between_lines_and_loses_nothing(self, repo, monkeypatch, change):
        old = "".join(f"old {n}\n" for n in range(300))
        if change == "rewrite":
            commit_files(repo, **{"big.py": old})
        base, head = commit_files(repo, **{"big.py": "".join(f"new {n}\n" for n in range(300))})
        whole = ai_review.diff(base, head, "--text")
        monkeypatch.setattr(ai_review, "SLICE_BYTES", 600)

        pieces = ai_review.review_slices(base, head)

        assert len(pieces) > 3
        assert all(len(piece.encode()) <= 600 and piece.endswith("\n") for piece in pieces)
        assert self.rebuilt(pieces) == whole
        # The line number in each note is the new file's line the piece starts on.
        for piece in pieces[1:]:
            number = int(re.search(r"at about line (\d+) of the new file", piece).group(1))
            added = re.search(r"(?m)^\+new (\d+)$", piece)
            if added:
                body = piece.split("of the new file.\n", 1)[1]
                before = body[: body.index(added.group(0))].splitlines()
                unnumbered = sum(line.startswith(("-", "@@")) for line in before)
                assert number + len(before) - unnumbered == int(added.group(1)) + 1

    def test_a_single_line_over_the_cap_is_kept_whole(self, monkeypatch):
        header = "diff --git a/a b/a\n--- a/a\n+++ b/a\n"
        long = "+" + "x" * 500 + "\n"
        monkeypatch.setattr(ai_review, "SLICE_BYTES", 100)

        pieces = ai_review.split_patch(header + "@@ -0,0 +1,2 @@\n" + long + long)

        assert sum(piece.count(long) for piece in pieces) == 2
        assert all(piece.startswith(header) and piece.count(long) <= 1 for piece in pieces)

    def test_a_slice_count_other_than_selects_is_refused(self, repo, tmp_path):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        args = prompt_args(tmp_path / "out", base, head, "code-review", "7", "--slice", "1", "--slices", "2")

        with pytest.raises(SystemExit, match="select counted 2 slices"):
            ai_review.prompt(args)

    @pytest.mark.parametrize(("missing", "code"), [(None, 0), (2, 1)])
    def test_every_slice_needs_its_own_valid_result(self, tmp_path, capsys, missing, code):
        for number in (1, 2):
            if number != missing:
                write_result(tmp_path / "results", "code-review", number=number)
        wanted = [{"reviewer": "code-review", "slice": n, "slices": 2} for n in (1, 2)]
        argv = [
            "aggregate",
            *("--dir", str(tmp_path / "results")),
            *("--reviewers", json.dumps(wanted)),
            *("--mode", "review"),
            *("--gate-files", "[]"),
            *("--select-result", "success"),
            *("--head", "0123456"),
            *("--summary", str(tmp_path / "summary.md")),
            *("--comment", str(tmp_path / "comment.md")),
        ]

        assert ai_review.aggregate(ai_review.parser().parse_args(argv)) == code
        summary = (tmp_path / "summary.md").read_text()
        assert "code\\-review (slice 1 of 2)" in summary or "code-review (slice 1 of 2)" in summary
        assert ("(slice 2 of 2): no valid result" in summary) == (missing == 2)

    def test_the_summary_shows_cache_write_tokens(self, tmp_path, capsys):
        usage = {"input_tokens": 1, "output_tokens": 2, "cache_creation_input_tokens": 4444}
        write_result(tmp_path / "results", "code-review", usage=usage)

        TestAggregate().run(tmp_path, capsys)

        summary = (tmp_path / "summary.md").read_text()
        assert "Cache-write tokens" in summary and "| 4444 |" in summary

    def test_the_workflow_runs_one_job_per_reviewer_and_slice(self):
        review = workflow()["jobs"]["review"]
        runs = " ".join(step.get("run", "") for step in steps_of("review"))

        assert review["strategy"]["matrix"] == {"include": "${{ fromJSON(needs.select.outputs.reviewers) }}"}
        assert review["strategy"]["max-parallel"] == 4
        assert '--slice "$SLICE" --slices "$SLICES"' in runs
        prompt_step = next(step for step in steps_of("review") if step.get("id") == "prompt")
        assert prompt_step["env"]["SLICES"] == "${{ matrix.slices }}"
        for step in steps_of("review"):
            if "$SLICE" in step.get("run", ""):
                assert step["env"]["SLICE"] == "${{ matrix.slice }}"
