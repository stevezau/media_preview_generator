"""scripts/ai_review.py: reviewer selection, prompt building and the fail-closed aggregate."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ai_review.py"
SPEC = importlib.util.spec_from_file_location("ai_review", SCRIPT)
ai_review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ai_review)

PKG = "media_preview_generator"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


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

        assert result["reviewers"] == ["architecture-review"]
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

        assert result["reviewers"] == ["code-review"]
        assert result["gate_files"] == [".claude/settings.json"]

    def test_a_normal_pull_request_uses_the_review_paths_rules(self, repo, tmp_path, capsys):
        base, head = commit_files(
            repo, **{f"{PKG}__output__x.py": "X = 1\n", f"{PKG}__config__y.py": "Y = 1\n", "docs__a.md": "words\n"}
        )

        result = select(capsys, base, head, event_file(tmp_path))

        assert result["reviewers"] == ["code-review", "safety-review", "docs-review", "architecture-review"]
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
        base, head = commit_files(repo, **{"nodes__README.md": "words\n"})

        result = select(capsys, base, head, event_file(tmp_path, head_repo="fork/r"))

        assert result["reviewers"] == []
        assert result["mode"] == "review"

    def test_changes_to_the_gate_are_listed(self, repo, tmp_path, capsys):
        base, head = commit_files(
            repo,
            **{
                ".github__workflows__ai-review.yml": "on: x\n",
                ".github__workflows__second.yml": "on: x\n",
                ".github__issue-bot__package-lock.json": "{}\n",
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
            ".github/issue-bot/package-lock.json",
            ".github/workflows/ai-review.yml",
            ".github/workflows/second.yml",
            "scripts/ai_review.py",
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
        assert picked["reviewers"] == ["code-review", "architecture-review"]

    def test_the_patch_the_reviewers_read_has_the_lines(self, repo, tmp_path):
        base, head = self.hiding_change(repo)
        out = tmp_path / "out"
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "code-review", "--base", base, "--head", head, "--pr", "1", "--out", str(out)]
        )

        assert ai_review.prompt(args) == 0

        patch = (out / "diff.patch").read_text()
        assert "Binary files" not in patch
        assert patch.count("+X = 1") == 500

    def test_an_attribute_already_on_the_base_still_applies(self, repo):
        (repo / ".gitattributes").write_text("*.py -diff\n")
        git(repo, "add", ".gitattributes")
        git(repo, "commit", "-qm", "base attributes")
        base, head = commit_files(repo, **{f"{PKG}__config__big.py": "X = 1\n" * 500})

        # Git still reports "binary" for it; the new version's lines are counted anyway.
        assert (f"{PKG}/config/big.py", 500, 0) in ai_review.changed_files(base, head)


class TestFilesGitCallsBinaryByContent:
    """A NUL byte or a UTF-16 BOM hides a file from numstat and the patch; the gate counts and shows it anyway."""

    def commit_binary(self, repo: Path, names: dict[str, bytes]) -> tuple[str, str]:
        base = git(repo, "rev-parse", "HEAD")
        for name, data in names.items():
            path = repo / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            git(repo, "add", str(path))
        git(repo, "commit", "-qm", "change")
        return base, git(repo, "rev-parse", "HEAD")

    def pair(self) -> dict[str, bytes]:
        nul = ("// a\0b\n" + "X = 1;\n" * 299).encode()
        wide = ("x = 1;\n" * 300).encode("utf-16")
        return {f"{PKG}__web__nul.js": nul, f"{PKG}__web__wide.js": wide}

    def test_each_file_counts_its_newlines(self, repo):
        base, head = self.commit_binary(repo, self.pair())

        counts = {path: added for path, added, _ in ai_review.changed_files(base, head)}

        assert counts[f"{PKG}/web/nul.js"] == 300
        assert counts[f"{PKG}/web/wide.js"] == 300

    def test_two_of_them_over_the_threshold_pick_the_architecture_review(self, repo, tmp_path, capsys):
        base, head = self.commit_binary(repo, self.pair())

        picked = select(capsys, base, head, event_file(tmp_path))

        assert "architecture-review" in picked["reviewers"]

    def test_the_patch_has_the_lines_of_the_nul_file(self, repo, tmp_path):
        base, head = self.commit_binary(repo, self.pair())
        out = tmp_path / "out"
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "code-review", "--base", base, "--head", head, "--pr", "1", "--out", str(out)]
        )

        assert ai_review.prompt(args) == 0

        patch = (out / "diff.patch").read_text(errors="replace")
        assert "Binary files" not in patch
        assert patch.count("+X = 1;") == 299

    def test_a_deleted_file_counts_none_added(self, repo):
        self.commit_binary(repo, {f"{PKG}__web__gone.js": b"a\0\n" * 5})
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
        assert "code-review" in result["reviewers"]


class TestPrompt:
    def test_it_writes_the_files_and_strips_the_frontmatter(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        out = tmp_path / "out"
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "architecture-review", "--base", base, "--head", head, "--pr", "7"]
            + ["--base-ref", "dev", "--out", str(out)]
        )

        assert ai_review.prompt(args) == 0

        assert capsys.readouterr().out.strip() == "model=sonnet"
        text = (out / "prompt.txt").read_text()
        assert f"pull request #7, base dev@{base}, head {head}" in text
        assert "only Read, Grep and Glob" in text
        assert "# Architecture review" in text
        assert "tools:" not in text
        assert f"{PKG}/config/x.py" in (out / "diff.patch").read_text()
        assert (out / "files.txt").read_text().split() == [f"{PKG}/config/x.py"]
        assert json.loads((out / "schema.json").read_text()) == ai_review.SCHEMA

    def test_a_binary_file_is_left_out_of_the_patch_but_a_nul_byte_in_code_is_shown(self, repo, tmp_path):
        png = b"\x89PNG\r\n\x1a\n\x00\x00RAWPNGBYTES"
        (repo / "pic.png").write_bytes(png)
        (repo / "sub").mkdir()
        (repo / "sub" / "font.WOFF2").write_bytes(b"wOF2\x00RAWFONTBYTES")
        (repo / "code.js").write_bytes(b"var a = 1;\x00\n")
        git(repo, "add", ".")
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "commit", "-qm", "change")
        head = git(repo, "rev-parse", "HEAD")
        out = tmp_path / "out"
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "architecture-review", "--base", base, "--head", head, "--pr", "7"]
            + ["--base-ref", "dev", "--out", str(out)]
        )

        ai_review.prompt(args)

        patch = (out / "diff.patch").read_text(errors="replace")
        assert "RAWPNGBYTES" not in patch
        assert "RAWFONTBYTES" not in patch
        assert "code.js" in patch
        assert "var a = 1;" in patch
        assert sorted((out / "files.txt").read_text().split()) == ["code.js", "pic.png", "sub/font.WOFF2"]

    def patch_of(self, repo, tmp_path, files):
        for name, content in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_bytes(content)
        git(repo, "add", ".")
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "commit", "-qm", "change")
        head = git(repo, "rev-parse", "HEAD")
        out = tmp_path / "out"
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "code-review", "--base", base, "--head", head, "--pr", "7"]
            + ["--base-ref", "dev", "--out", str(out)]
        )
        ai_review.prompt(args)
        return (out / "diff.patch").read_text(errors="replace")

    @pytest.mark.parametrize("suffix", ai_review.BINARY_SUFFIXES)
    def test_real_binary_content_is_excluded_for_every_listed_suffix(self, repo, tmp_path, suffix):
        patch = self.patch_of(repo, tmp_path, {f"blob.{suffix}": b"\x00\x01RAWBYTES\x00"})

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
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "code-review", "--base", base, "--head", head, "--pr", "7", "--out", str(out)]
        )

        with pytest.raises(FileExistsError):
            ai_review.prompt(args)

    def prompt_args(self, repo, out):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        return ai_review.parser().parse_args(
            ["prompt", "--agent", "code-review", "--base", base, "--head", head, "--pr", "7", "--out", str(out)]
        )

    def test_a_private_directory_holding_only_the_placeholder_is_accepted(self, repo, tmp_path):
        out = tmp_path / "out"
        out.mkdir(mode=0o700)
        (out / "code-review.2.json").write_text("{}")

        assert ai_review.prompt(self.prompt_args(repo, out)) == 0

        assert (out / "prompt.txt").is_file()
        assert (out / "code-review.2.json").read_text() == "{}"

    @pytest.mark.parametrize("extra", ["prompt.txt", "notes.txt", "code-review.x.json"])
    def test_a_private_directory_holding_anything_else_is_refused(self, repo, tmp_path, extra):
        out = tmp_path / "out"
        out.mkdir(mode=0o700)
        (out / extra).write_text("x")

        with pytest.raises(FileExistsError):
            ai_review.prompt(self.prompt_args(repo, out))

    def test_a_placeholder_that_is_a_symlink_is_refused(self, repo, tmp_path):
        out = tmp_path / "out"
        out.mkdir(mode=0o700)
        (out / "code-review.2.json").symlink_to(tmp_path)

        with pytest.raises(FileExistsError):
            ai_review.prompt(self.prompt_args(repo, out))

    def test_a_symlink_in_place_of_the_directory_is_refused(self, repo, tmp_path):
        real = tmp_path / "real"
        real.mkdir(mode=0o700)
        out = tmp_path / "out"
        out.symlink_to(real)

        with pytest.raises(FileExistsError):
            ai_review.prompt(self.prompt_args(repo, out))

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
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "code-review", "--base", base, "--head", head, "--pr", "7", "--out", str(out)]
        )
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
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "no-model", "--base", "a", "--head", "b", "--pr", "1", "--out", str(tmp_path / "o")]
        )

        with pytest.raises(SystemExit):
            ai_review.prompt(args)

    def test_an_agent_name_with_a_path_is_refused(self, repo, tmp_path):
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "../x", "--base", "a", "--head", "b", "--pr", "1", "--out", str(tmp_path)]
        )

        with pytest.raises(SystemExit):
            ai_review.prompt(args)


GOOD = {"severity": "med", "file": "a.py", "line": 3, "summary": "twice"}


DEFAULT_HEAD = "0123456789abcdef0123456789abcdef01234567"


def result_json(**overrides) -> dict:
    result = {
        "is_error": False,
        "num_turns": 7,
        "total_cost_usd": 0.1234,
        "usage": {"input_tokens": 11, "output_tokens": 22, "cache_read_input_tokens": 33},
        "structured_output": {"findings": []},
    }
    result.update(overrides)
    return result


def write_result(directory: Path, reviewer: str, attempt: int = 1, **overrides) -> None:
    """The CLI's raw result in the reviewer job's private folder: `<reviewer>.<attempt>.json`."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{reviewer}.{attempt}.json").write_text(json.dumps(result_json(**overrides)))


def write_exported(directory: Path, reviewer: str, attempt: int = 1, head: str = DEFAULT_HEAD, **overrides) -> None:
    """What the aggregate reads: the uploaded `<reviewer>.<commit>.<attempt>.json`."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{reviewer}.{head}.{attempt}.json").write_text(json.dumps(result_json(**overrides)))


class TestAggregate:
    def run(
        self,
        tmp_path,
        capsys,
        reviewers=("code-review",),
        mode="review",
        gate=(),
        select_result="success",
        head=DEFAULT_HEAD,
        review_result="success",
    ):
        argv = [
            "aggregate",
            *("--dir", str(tmp_path / "results")),
            *("--reviewers", json.dumps(list(reviewers))),
            *("--mode", mode),
            *("--gate-files", json.dumps(list(gate))),
            *("--select-result", select_result),
            *("--review-result", review_result),
            *("--head", head),
            *("--summary", str(tmp_path / "summary.md")),
            *("--comment", str(tmp_path / "comment.md")),
        ]
        code = ai_review.aggregate(ai_review.parser().parse_args(argv))
        return code, capsys.readouterr().out

    def test_no_reviewers_passes(self, tmp_path, capsys):
        code, _ = self.run(tmp_path, capsys, reviewers=())

        assert code == 0
        assert (tmp_path / "comment.md").read_text().startswith("<!-- ai-review -->\n")

    def test_one_reviewer_with_its_file_passes(self, tmp_path, capsys):
        write_exported(tmp_path / "results", "code-review")

        code, _ = self.run(tmp_path, capsys)

        assert code == 0
        assert "no valid result" not in (tmp_path / "comment.md").read_text()

    def test_a_newer_attempt_replaces_the_older_one_for_the_same_reviewer(self, tmp_path, capsys):
        write_exported(
            tmp_path / "results", "docs-review", 1, structured_output={"findings": [{**GOOD, "severity": "high"}]}
        )
        write_exported(tmp_path / "results", "docs-review", 2)

        code, _ = self.run(tmp_path, capsys, reviewers=("docs-review",))

        assert code == 0
        assert "high-severity" not in (tmp_path / "summary.md").read_text()

    def test_a_rerun_that_left_only_the_placeholder_does_not_inherit_the_older_pass(self, tmp_path, capsys):
        write_exported(tmp_path / "results", "code-review", 1)
        (tmp_path / "results" / f"code-review.{DEFAULT_HEAD}.2.json").write_text("{}")

        code, _ = self.run(tmp_path, capsys)

        assert code == 1
        assert "code-review: no valid result" in (tmp_path / "summary.md").read_text()

    def test_the_newest_attempt_counts_even_when_it_is_the_worse_one(self, tmp_path, capsys):
        write_exported(tmp_path / "results", "docs-review", 9)
        write_exported(
            tmp_path / "results", "docs-review", 10, structured_output={"findings": [{**GOOD, "severity": "high"}]}
        )

        code, _ = self.run(tmp_path, capsys, reviewers=("docs-review",))

        assert code == 1

    def test_each_reviewer_uses_its_own_newest_file(self, tmp_path, capsys):
        write_exported(tmp_path / "results", "code-review", 1)
        write_exported(tmp_path / "results", "docs-review", 2)

        code, _ = self.run(tmp_path, capsys, reviewers=("code-review", "docs-review"))

        assert code == 0
        summary = (tmp_path / "summary.md").read_text()
        assert "| code-review |" in summary and "| docs-review |" in summary

    @pytest.mark.parametrize(
        "name", ["code-review.json", "code-review.x.json", "code-review.-1.json", "code-review.1.2.json"]
    )
    def test_a_file_name_without_a_numeric_attempt_is_ignored(self, tmp_path, capsys, name):
        write_exported(tmp_path / "results", "code-review", 1)
        (tmp_path / "results" / f"code-review.{DEFAULT_HEAD}.1.json").rename(tmp_path / "results" / name)

        code, _ = self.run(tmp_path, capsys)

        assert code == 1
        assert "no valid result" in (tmp_path / "summary.md").read_text()

    def test_only_med_and_low_findings_pass_and_are_listed(self, tmp_path, capsys):
        findings = [GOOD, {**GOOD, "severity": "low", "line": None, "summary": "note <b>@owner [x](u) & `c`\nnext"}]
        write_exported(tmp_path / "results", "code-review", structured_output={"findings": findings})

        code, _ = self.run(tmp_path, capsys)

        assert code == 0
        summary = (tmp_path / "summary.md").read_text()
        assert "| code-review | 0 | 1 | 1 | 7 | 11 | 22 | 33 | $0.12 |" in summary
        assert "twice" in summary
        assert "`note <b>@owner [x](u) & 'c' next`" in summary
        assert "Cost is the CLI's estimate." in summary

    def test_a_high_finding_fails(self, tmp_path, capsys):
        write_exported(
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
        argv = [
            "aggregate",
            *("--dir", str(tmp_path)),
            *("--reviewers", bad if field == "reviewers" else "[]"),
            *("--mode", "review"),
            *("--gate-files", bad if field == "gate" else "[]"),
            *("--select-result", "success"),
            *("--head", "0123456"),
            *("--summary", str(tmp_path / "summary.md")),
            *("--comment", str(tmp_path / "comment.md")),
        ]

        assert ai_review.aggregate(ai_review.parser().parse_args(argv)) == 1
        assert "not valid JSON" in (tmp_path / "comment.md").read_text()

    def test_a_reviewer_name_that_is_a_path_fails(self, tmp_path, capsys):
        code, _ = self.run(tmp_path, capsys, reviewers=("../x",))

        assert code == 1
        assert "not valid JSON" in (tmp_path / "comment.md").read_text()

    def test_values_from_a_result_file_are_validated_and_escaped(self, tmp_path, capsys):
        write_exported(
            tmp_path / "results",
            "code-review",
            num_turns="<b>x",
            total_cost_usd="free",
            usage={"input_tokens": "@a", "output_tokens": True, "cache_read_input_tokens": None},
            structured_output={"findings": [{**GOOD, "file": "a|b#c.py", "summary": "x"}]},
        )

        self.run(tmp_path, capsys)

        summary = (tmp_path / "summary.md").read_text()
        assert "| code-review | 0 | 1 | 0 | ? | ? | ? | ? | ? |" in summary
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
        write_exported(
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
        write_exported(tmp_path / "results", "code-review", **bad)

        assert self.run(tmp_path, capsys)[0] == 1

    def test_an_unreadable_result_fails(self, tmp_path, capsys):
        folder = tmp_path / "results"
        folder.mkdir(parents=True)
        (folder / f"code-review.{DEFAULT_HEAD}.1.json").write_text("{not json")

        assert self.run(tmp_path, capsys)[0] == 1

    def test_a_failed_select_job_fails_even_with_nothing_to_review(self, tmp_path, capsys):
        assert self.run(tmp_path, capsys, reviewers=(), select_result="failure")[0] == 1

    def test_a_blocked_fork_fails(self, tmp_path, capsys):
        code, _ = self.run(tmp_path, capsys, mode="blocked-fork")

        assert code == 1
        comment = (tmp_path / "comment.md").read_text()
        assert "Waiting for the owner." in comment

    def test_an_override_passes_with_a_notice(self, tmp_path, capsys):
        code, out = self.run(tmp_path, capsys, mode="override", gate=[".claude/settings.json"])

        assert code == 0
        assert "::notice::ai-review overridden by the owner at commit 0123456" in out
        for name in ("summary.md", "comment.md"):
            text = (tmp_path / name).read_text()
            assert "overridden by the owner at commit 0123456" in text
            assert "Check this is the commit you read." in text

    def test_a_change_to_the_gate_fails_even_when_every_reviewer_is_clean(self, tmp_path, capsys):
        write_exported(tmp_path / "results", "code-review")

        code, _ = self.run(tmp_path, capsys, gate=[".claude/settings.json"])

        assert code == 1
        assert "changes the review gate itself" in (tmp_path / "comment.md").read_text()

    def test_an_unknown_mode_fails(self, tmp_path, capsys):
        assert self.run(tmp_path, capsys, mode="")[0] == 1

    def test_the_comment_stays_under_the_limit(self, tmp_path, capsys):
        findings = [{**GOOD, "summary": "x" * 500} for _ in range(300)]
        write_exported(tmp_path / "results", "code-review", structured_output={"findings": findings})

        self.run(tmp_path, capsys)

        assert len((tmp_path / "comment.md").read_text()) <= 60_000


WORKFLOW_PATH = SCRIPT.parents[1] / ".github" / "workflows" / "ai-review.yml"
RUN_PATH = SCRIPT.parents[1] / ".github" / "workflows" / "ai-review-run.yml"
GATE_SCRIPT = 'python3 -I "$GITHUB_WORKSPACE/gate/scripts/ai_review.py"'


def workflow() -> dict:
    """ai-review.yml: the select job, the required check and the comment."""
    return yaml.safe_load(WORKFLOW_PATH.read_text())


def run_workflow() -> dict:
    """ai-review-run.yml: the reviewer jobs and the aggregate both review workflows call."""
    data = yaml.safe_load(RUN_PATH.read_text())
    data["on"] = data.pop(True)  # YAML 1.1 reads the bare key `on` as True
    return data


def steps_of(job: str) -> list[dict]:
    """Steps of a job: `review` and `aggregate` are the shared workflow's, the rest ai-review.yml's."""
    source = run_workflow() if job in ("review", "aggregate") else workflow()
    return source["jobs"][job]["steps"]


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
        argv = ["verify", "--reviewer", reviewer, "--attempt", "1", "--model", model]
        argv += ["--out", str(tmp_path / "results"), "--cli", "/gate/claude"]
        return ai_review.verify(ai_review.parser().parse_args(argv))

    def aggregate(self, tmp_path, capsys, reviewers=("code-review",)):
        # The real order: the reviewer job exports its raw result, and the aggregate reads the export.
        for reviewer in reviewers:
            exporting = ["export", "--reviewer", reviewer, "--attempt", "1", "--head", DEFAULT_HEAD]
            exporting += ["--out", str(tmp_path / "results"), "--dest", str(tmp_path / "exported")]
            ai_review.export(ai_review.parser().parse_args(exporting))
        argv = [
            "aggregate",
            *("--dir", str(tmp_path / "exported")),
            *("--reviewers", json.dumps(list(reviewers))),
            *("--mode", "review"),
            *("--gate-files", "[]"),
            *("--select-result", "success"),
            *("--review-result", "success"),
            *("--head", DEFAULT_HEAD),
            *("--summary", str(tmp_path / "summary.md")),
            *("--comment", str(tmp_path / "comment.md")),
        ]
        code = ai_review.aggregate(ai_review.parser().parse_args(argv))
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

        loaded = ai_review.load_result(tmp_path / "results" / "code-review.1.json")
        text = (tmp_path / "results" / "code-review.1.json").read_text()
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
        assert "verification" not in json.loads((tmp_path / "results" / "code-review.1.json").read_text())

    def test_only_ten_highs_per_job_are_verified_and_the_rest_stand(self, tmp_path, monkeypatch, capsys):
        findings = [{**HIGH, "summary": f"h{i}"} for i in range(12)]
        cli = FakeCli()

        self.verify(tmp_path, monkeypatch, findings, cli)

        assert len(cli.calls) == 10
        assert sorted(json.loads((tmp_path / "results" / "code-review.1.json").read_text())["verification"]) == sorted(
            str(i) for i in range(10)
        )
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

    @pytest.mark.parametrize(
        ("reviewer", "model"), [("code-review", "sonnet"), ("safety-review", "opus"), ("docs-review", "haiku")]
    )
    def test_the_call_uses_the_reviewers_model_and_the_review_steps_limits(
        self, tmp_path, monkeypatch, reviewer, model
    ):
        cli = FakeCli()

        self.verify(tmp_path, monkeypatch, [HIGH], cli, reviewer=reviewer, model=model)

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

        assert ai_review.load_result(tmp_path / "results" / "code-review.1.json") is None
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

    def test_a_reviewer_cannot_mark_its_own_high_as_verified(self, tmp_path, capsys):
        write_result(
            tmp_path / "results",
            "code-review",
            structured_output={"findings": [{**HIGH, "verified": False, "reason": "not a problem"}]},
        )

        assert self.aggregate(tmp_path, capsys) == 1

    def test_only_the_rejected_high_is_dropped_among_a_med_and_two_highs(self, tmp_path, monkeypatch, capsys):
        findings = [{**HIGH, "severity": "med", "summary": "m"}, {**HIGH, "summary": "a"}, {**HIGH, "summary": "b"}]
        cli = FakeCli(
            default=done(verdict_stdout(confirmed=True, reason="holds")), answers={"a": done(verdict_stdout())}
        )

        self.verify(tmp_path, monkeypatch, findings, cli)

        verification = json.loads((tmp_path / "results" / "code-review.1.json").read_text())["verification"]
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

        verification = json.loads((tmp_path / "results" / "code-review.1.json").read_text())["verification"]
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

        loaded = ai_review.load_result(tmp_path / "results" / "code-review.1.json")

        assert loaded["findings"] == [med]

    def test_an_invalid_result_is_left_alone(self, tmp_path, monkeypatch):
        (tmp_path / "results").mkdir()
        (tmp_path / "results" / "code-review.1.json").write_text("{}")
        cli = FakeCli()
        monkeypatch.setattr(ai_review.subprocess, "run", cli)
        argv = ["verify", "--reviewer", "code-review", "--attempt", "1", "--model", "sonnet"]
        argv += ["--out", str(tmp_path / "results"), "--cli", "c"]

        assert ai_review.verify(ai_review.parser().parse_args(argv)) == 0
        assert cli.calls == []
        assert (tmp_path / "results" / "code-review.1.json").read_text() == "{}"

    def test_the_deny_rules_cover_the_system_folders_and_the_git_config_for_every_tool(self):
        rules = ai_review.DENY_RULES.split(",")

        for folder in ("proc", "sys", "dev", "etc", "root", "run", "var"):
            for tool in ("Read", "Grep", "Glob"):
                assert f"{tool}(//{folder}/**)" in rules
        for tool in ("Read", "Grep", "Glob"):
            assert f"{tool}(./.git/config)" in rules
        assert len(rules) == len(set(rules))

    def test_the_review_step_takes_its_deny_rules_from_the_script_and_loads_no_settings(self):
        step = next(s for s in steps_of("review") if s.get("name", "").startswith("Review"))

        assert f"rules=$({GATE_SCRIPT} deny-rules)" in step["run"]
        assert '--disallowedTools "$rules"' in step["run"]
        assert '--setting-sources ""' in step["run"]
        assert '--tools "Read,Grep,Glob"' in step["run"]
        assert "Read(//" not in RUN_PATH.read_text(), "one copy of the rules, in the script"

    def test_the_deny_rules_step_prints_the_rules(self, capsys):
        assert ai_review.deny_rules(ai_review.parser().parse_args(["deny-rules"])) == 0
        assert capsys.readouterr().out.strip() == ai_review.DENY_RULES


def all_steps() -> list[tuple[str, str, dict]]:
    """(file, job, step) for every step of both workflows; a job that calls a workflow has no steps."""
    return [
        (path, name, step)
        for path, data in (("ai-review.yml", workflow()), ("ai-review-run.yml", run_workflow()))
        for name, job in data["jobs"].items()
        for step in job.get("steps", [])
    ]


def step_named(job: str, prefix: str) -> dict:
    return next(s for s in steps_of(job) if s.get("name", "").startswith(prefix))


class TestVerifyStep:
    def test_the_verify_step_runs_after_review_and_before_the_export_and_upload_with_the_base_copy(self):
        steps = steps_of("review")
        review = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("Review"))
        verify = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("Verify"))
        export = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("Export"))
        step = steps[verify]

        assert review < verify < export < len(steps) - 1
        assert "upload-artifact" in steps[-1]["uses"]
        assert step["working-directory"] == "pr"
        assert f"{GATE_SCRIPT} verify" in step["run"]
        assert "[0-9]" in step["run"]
        assert step["if"] == "steps.secret.outputs.present == 'true'"
        assert step["env"]["ATTEMPT"] == "${{ github.run_attempt }}"
        assert '--cli "$GITHUB_WORKSPACE/gate/.github/issue-bot/node_modules/.bin/claude"' in step["run"]
        assert "Bash" not in step["run"]

    def test_the_review_step_is_capped_so_verify_always_has_time(self):
        review = step_named("review", "Review")

        assert review["timeout-minutes"] == 30
        assert review["timeout-minutes"] + 10 < run_workflow()["jobs"]["review"]["timeout-minutes"]

    def test_the_review_job_has_time_for_the_verify_calls(self):
        assert run_workflow()["jobs"]["review"]["timeout-minutes"] == 45


class TestWorkflow:
    def test_the_workflow_finds_its_comment_by_the_marker_the_script_writes(self):
        assert ai_review.COMMENT_MARKER in WORKFLOW_PATH.read_text()

    def test_every_step_that_calls_the_script_runs_the_base_copy_in_isolated_mode(self):
        calls = [step["run"] for _, _, step in all_steps() if "ai_review.py" in step.get("run", "")]
        commands = {m for call in calls for m in re.findall(r'ai_review\.py" ([a-z-]+)', call)}

        assert all(call.count("ai_review.py") == call.count(GATE_SCRIPT) for call in calls)
        assert commands == {
            "select",
            "unlink-symlinks",
            "prompt",
            "deny-rules",
            "verify",
            "export",
            "aggregate",
            "newest-comment",
        }

    @pytest.mark.parametrize(("job", "step_id"), [("select", "select"), ("review", "prompt")])
    def test_select_and_prompt_run_in_the_head_checkout(self, job, step_id):
        step = next(step for step in steps_of(job) if step.get("id") == step_id)

        assert step["working-directory"] == "pr"

    def test_the_head_goes_in_pr_and_the_base_in_gate(self):
        for job in ("select", "review"):
            paths = [s["with"]["path"] for s in steps_of(job) if str(s.get("uses", "")).startswith("actions/checkout")]
            # The gate is checked out twice: from the default branch when gate_ref is empty, else from gate_ref.
            assert paths == (["pr", "gate", "gate"] if job == "review" else ["pr", "gate"])

    def test_the_head_checkout_is_the_pull_ref_for_a_fork_and_the_pinned_commit_otherwise_and_is_verified(self):
        steps = steps_of("review")
        head = next(s for s in steps if checks_out_head(s))
        check = next(s for s in steps if s.get("name") == "The head checkout is the pinned commit")

        assert (
            head["with"]["ref"]
            == "${{ inputs.fork && format('refs/pull/{0}/head', inputs.number) || inputs.head_sha }}"
        )
        assert steps.index(head) < steps.index(check) < steps.index(step_named("review", "Remove symlinks"))
        assert 'git -C pr rev-parse HEAD)" = "$HEAD"' in check["run"]
        assert check["env"] == {"HEAD": "${{ inputs.head_sha }}"}

    def test_the_cli_is_installed_and_run_from_the_base_copy(self):
        runs = " ".join(step.get("run", "") for step in steps_of("review"))

        assert "npm ci --prefix gate/" in runs
        assert '"$GITHUB_WORKSPACE/gate/.github/issue-bot/node_modules/.bin/claude" -p' in runs
        assert 'chmod -R a-w "$GITHUB_WORKSPACE/gate"' in runs
        assert "pr/.github/issue-bot" not in runs

    def test_the_check_name_includes_the_base_branch_so_a_retarget_needs_a_new_review(self):
        assert workflow()["jobs"]["ai-review"]["name"] == "ai-review (${{ github.event.pull_request.base.ref }})"

    @pytest.mark.parametrize("job", ["review", "ai-review", "comment"])
    def test_a_cancelled_run_is_not_a_pass_and_drafts_are_skipped(self, job):
        condition = workflow()["jobs"][job]["if"]

        assert "!cancelled()" in condition
        assert "github.event.pull_request.draft == false" in condition
        assert "always()" not in condition

    def test_the_required_check_is_the_job_that_fails_unless_the_aggregate_returned_zero(self, tmp_path):
        job = workflow()["jobs"]["ai-review"]
        step = next(s for s in job["steps"] if "CODE" in s.get("env", {}))

        assert job["needs"] == ["select", "review"]
        assert step["env"]["CODE"] == "${{ needs.review.outputs.code }}"
        for code, expected in (("0", 0), ("1", 1), ("", 1), ("00", 1), ("0; true", 1)):
            done = subprocess.run(["bash", "-c", step["run"]], env={**os.environ, "CODE": code}, capture_output=True)
            assert done.returncode == expected, code

    def test_the_caller_passes_the_pull_requests_own_values_and_one_named_secret(self):
        call = workflow()["jobs"]["review"]

        assert call["uses"] == "./.github/workflows/ai-review-run.yml"
        assert call["permissions"] == {"contents": "read"}
        assert call["with"]["head_sha"] == "${{ github.event.pull_request.head.sha }}"
        assert call["with"]["base_sha"] == "${{ github.event.pull_request.base.sha }}"
        assert call["with"]["base_ref"] == "${{ github.event.pull_request.base.ref }}"
        assert call["with"]["fork"] is False
        assert call["secrets"] == {"CLAUDE_CODE_OAUTH_TOKEN": "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}"}
        for key in ("reviewers", "mode", "gate_files", "select_result"):
            assert call["with"][key].startswith("${{ needs.select.")

    def test_the_shared_workflow_takes_what_it_needs_as_inputs_and_one_optional_secret(self):
        call = run_workflow()["on"]

        assert set(call) == {"workflow_call"}
        spec = call["workflow_call"]
        assert set(spec["inputs"]) == {
            "head_sha", "base_sha", "base_ref", "gate_ref", "number", "reviewers", "mode", "gate_files",
            "select_result", "fork",
        }  # fmt: skip
        assert spec["inputs"]["gate_ref"]["default"] == ""
        assert spec["inputs"]["fork"]["type"] == "boolean"
        assert spec["secrets"] == {"CLAUDE_CODE_OAUTH_TOKEN": {"required": False}}
        assert run_workflow()["permissions"] == {}

    def test_the_model_never_runs_without_a_review_mode_and_a_reviewer(self):
        condition = " ".join(run_workflow()["jobs"]["review"]["if"].split())

        assert "inputs.mode == 'review'" in condition
        assert "inputs.reviewers != '[]'" in condition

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
        # Between the head checkout and the removal, only the commit check runs, and it only reads git.
        between = [steps[i].get("run", "") for i in range(head + 1, removal)]
        assert all(run == "" or run.startswith('[ "$(git -C pr rev-parse HEAD)"') for run in between)

    def test_no_step_writes_inside_the_head_checkout(self):
        for _, _, step in all_steps():
            run = step.get("run", "")
            assert not re.search(r">\s*\"?(\./)?pr/", run)
            assert "--out pr" not in run
            assert ".ai-review" not in run
        runs = " ".join(step.get("run", "") for step in steps_of("review"))
        assert '--out "$RUNNER_TEMP/ai-review"' in runs
        assert '< "$RUNNER_TEMP/ai-review/prompt.txt" > "$RUNNER_TEMP/ai-review/$REVIEWER.$ATTEMPT.json"' in runs

    def test_the_model_runs_in_the_head_checkout_with_the_working_files_outside_it(self):
        step = next(step for step in steps_of("review") if "CLAUDE_CODE_OAUTH_TOKEN" in step.get("env", {}))

        assert step["working-directory"] == "pr"
        assert '--add-dir "$RUNNER_TEMP/ai-review"' in step["run"]
        assert step["env"]["ATTEMPT"] == "${{ github.run_attempt }}"
        assert "[0-9]" in step["run"]

    def test_only_the_checked_export_is_uploaded_never_the_cli_json(self):
        upload = steps_of("review")[-1]["with"]
        export = step_named("review", "Export")

        assert upload["path"].startswith("${{ runner.temp }}/ai-review-export/")
        assert upload["path"].endswith("${{ inputs.head_sha }}.${{ github.run_attempt }}.json")
        assert "/ai-review/" not in upload["path"]
        assert f"{GATE_SCRIPT} export" in export["run"]
        assert export["if"] == "steps.secret.outputs.present == 'true'"
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in export.get("env", {})
        assert '--out "$RUNNER_TEMP/ai-review" --dest "$RUNNER_TEMP/ai-review-export"' in export["run"]

    def test_artifact_names_carry_the_commit_and_the_attempt(self):
        upload = steps_of("review")[-1]["with"]
        assert (
            upload["name"] == "ai-review-result-${{ inputs.head_sha }}-${{ matrix.reviewer }}-${{ github.run_attempt }}"
        )
        report = next(s for s in steps_of("aggregate") if "upload-artifact" in s.get("uses", ""))
        assert report["with"]["name"] == "ai-review-report-${{ inputs.head_sha }}-${{ github.run_attempt }}"
        assert "comment.${{ github.run_attempt }}.md" in report["with"]["path"]
        fetch = next(s for s in steps_of("comment") if "download-artifact" in s.get("uses", ""))
        # A re-run of the comment job alone has no artifact of its own attempt, so it takes every attempt's, for
        # this commit only.
        assert fetch["with"]["pattern"] == "ai-review-report-${{ github.event.pull_request.head.sha }}-*"
        assert fetch["with"]["merge-multiple"] is True
        assert "name" not in fetch["with"]
        post = next(s for s in steps_of("comment") if "newest-comment" in s.get("run", ""))
        assert GATE_SCRIPT in post["run"]

    def test_the_aggregate_downloads_only_this_commits_results_into_one_folder(self):
        download = next(s for s in steps_of("aggregate") if "download-artifact" in s.get("uses", ""))

        assert download["with"]["pattern"] == "ai-review-result-${{ inputs.head_sha }}-*"
        # Without merge-multiple the layout depends on the artifact count: one artifact is not put in a subfolder.
        assert download["with"]["merge-multiple"] is True
        assert download["with"]["path"] == "ai-review-results"

    def test_the_aggregate_gets_the_commit_the_review_job_result_and_the_fork_flag(self):
        step = next(s for s in steps_of("aggregate") if s.get("id") == "aggregate")

        assert step["env"]["HEAD"] == "${{ inputs.head_sha }}"
        assert step["env"]["REVIEW_RESULT"] == "${{ needs.review.result }}"
        assert step["env"]["FORK"] == "${{ inputs.fork }}"
        assert step["env"]["ATTEMPT"] == "${{ github.run_attempt }}"
        assert '--review-result "$REVIEW_RESULT"' in step["run"]
        assert '--comment "$RUNNER_TEMP/ai-review-report/comment.$ATTEMPT.md"' in step["run"]
        assert "[0-9]" in step["run"]
        assert run_workflow()["jobs"]["aggregate"]["outputs"] == {"code": "${{ steps.aggregate.outputs.code }}"}
        assert run_workflow()["on"]["workflow_call"]["outputs"]["code"]["value"] == "${{ jobs.aggregate.outputs.code }}"

    def test_the_placeholder_is_written_before_the_checkout_and_the_upload_always_runs(self):
        steps = steps_of("review")
        placeholder = next(i for i, s in enumerate(steps) if "{}" in s.get("run", ""))
        first_checkout = next(i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("actions/checkout@"))
        run = steps[placeholder]["run"]

        assert placeholder < first_checkout
        assert "mkdir -m 700" in run
        assert '"$RUNNER_TEMP/ai-review-export/$REVIEWER.$HEAD.$ATTEMPT.json"' in run
        assert steps[placeholder]["env"]["ATTEMPT"] == "${{ github.run_attempt }}"
        assert steps[placeholder]["env"]["HEAD"] == "${{ inputs.head_sha }}"
        assert steps[placeholder].get("if") is None
        assert steps[-1]["if"] == "always()"
        assert "upload-artifact" in steps[-1]["uses"]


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
        shutil.copytree(SCRIPT.parents[1] / ".claude", gate / ".claude")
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
            + ["--pr", "1", "--out", str(out)],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )

        assert 'reviewers=["code-review", "safety-review"]' in picked  # only the gate copy's rules know only_in_gate/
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
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "safety-review", "--base", base, "--head", head, "--pr", "1", "--out", str(out)]
        )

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
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "safety-review", "--base", base, "--head", head, "--pr", "1", "--out", str(out)]
        )

        assert ai_review.prompt(args) == 0

        assert "model=sonnet" in capsys.readouterr().out.splitlines()

    def test_other_reviewers_never_switch_to_opus(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__output__x.py": "X = 1\n"})
        out = tmp_path / "out"
        args = ai_review.parser().parse_args(
            ["prompt", "--agent", "code-review", "--base", base, "--head", head, "--pr", "1", "--out", str(out)]
        )

        assert ai_review.prompt(args) == 0

        assert "model=sonnet" in capsys.readouterr().out.splitlines()


class TestDependabot:
    """Dependabot pull requests are reviewed like any same-repo pull request; its gate-file bumps need the override."""

    def test_dependabot_bump_of_dependency_files_selects_review_not_blocked(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{"pyproject.toml": "a = 1\n", "requirements.txt": "x==2\n"})

        result = select(capsys, base, head, event_file(tmp_path, sender="dependabot[bot]"))

        assert result["mode"] == "review"
        assert result["reviewers"] == ["code-review"]
        assert result["gate_files"] == []

    def test_dependabot_bump_of_a_workflow_or_issue_bot_lockfile_is_a_gate_file(self, repo, tmp_path, capsys):
        base, head = commit_files(
            repo, **{".github__workflows__ci.yml": "a: 1\n", ".github__issue-bot__package-lock.json": "{}\n"}
        )

        result = select(capsys, base, head, event_file(tmp_path, sender="dependabot[bot]"))

        assert result["gate_files"] == [".github/issue-bot/package-lock.json", ".github/workflows/ci.yml"]


SHA_A = "a" * 40
SHA_B = "b" * 40
LABEL = ai_review.OVERRIDE_LABEL


def pr_json(tmp_path: Path, **overrides) -> Path:
    """A `gh api repos/R/pulls/N` answer for an open, ready fork pull request into dev."""
    data = {
        "number": 7,
        "state": "open",
        "draft": False,
        "head": {"sha": SHA_A, "ref": "feature", "repo": {"full_name": "stranger/r"}},
        "base": {"sha": SHA_B, "ref": "dev", "repo": {"full_name": "o/r"}},
    }
    data.update(overrides)
    path = tmp_path / "pr.json"
    path.write_text(json.dumps(data))
    return path


ARRIVED = "2026-12-10T08:00:00Z"
COMMENTED = "2026-12-10T08:30:00Z"


def runs_json(tmp_path: Path, *created: str, head: str = SHA_A, event: str = "pull_request") -> Path:
    """`gh api .../workflows/ai-review.yml/runs` for the head commit: one run per created_at."""
    path = tmp_path / "runs.json"
    path.write_text(
        json.dumps({"workflow_runs": [{"head_sha": head, "event": event, "created_at": c} for c in created]})
    )
    return path


def run_pin(
    capsys, path: Path, body="@claude review", repo="o/r", commented=COMMENTED, runs: Path | None | bool = True
) -> dict[str, str]:
    """Run `pin`; by default the head arrived at ARRIVED, before the comment."""
    argv = ["pin", "--pr-json", str(path), "--repo", repo, "--body", body, "--comment-created-at", commented]
    if runs is True:
        runs = runs_json(path.parent, ARRIVED)
    if runs:
        argv += ["--runs-json", str(runs)]
    args = ai_review.parser().parse_args(argv)
    assert ai_review.pin(args) == 0
    pairs = (line.partition("=") for line in capsys.readouterr().out.splitlines())
    return {key: value for key, _, value in pairs}


class TestPin:
    def test_an_open_ready_fork_pull_request_with_a_review_comment_proceeds_on_the_pinned_commits(
        self, tmp_path, capsys
    ):
        out = run_pin(capsys, pr_json(tmp_path))

        assert out == {
            "proceed": "true",
            "reason": "ok",
            "requested": "true",
            "message": "",
            "head_sha": SHA_A,
            "base_sha": SHA_B,
            "base_ref": "dev",
            "number": "7",
        }

    @pytest.mark.parametrize(
        ("overrides", "reason", "message"),
        [
            (
                {"head": {"sha": SHA_A, "ref": "f", "repo": {"full_name": "o/r"}}},
                "not a fork",
                "It is not from a fork.",
            ),
            (
                {"head": {"sha": SHA_A, "ref": "f", "repo": {"full_name": "O/R"}}},
                "not a fork",
                "It is not from a fork.",
            ),
            (
                {"head": {"sha": SHA_A, "ref": "f", "repo": None}},
                "the fork repository is gone",
                "The fork repository is gone",
            ),
            ({"draft": True}, "draft", "It is a draft: mark it ready for review, then comment `@claude review` again."),
            ({"state": "closed"}, "not open", "It is closed."),
            ({"head": {"sha": "abc123", "ref": "f", "repo": {"full_name": "s/r"}}}, "bad head commit", ""),
            ({"head": {"sha": SHA_A.upper(), "ref": "f", "repo": {"full_name": "s/r"}}}, "bad head commit", ""),
            ({"base": {"sha": "zz", "ref": "dev", "repo": {"full_name": "o/r"}}}, "bad base commit", ""),
            ({"base": {"sha": SHA_B, "ref": "a b;c", "repo": {"full_name": "o/r"}}}, "bad base branch", ""),
            ({"base": {"sha": SHA_B, "ref": "dev\nx", "repo": {"full_name": "o/r"}}}, "bad base branch", ""),
            ({"number": "7; rm"}, "bad pull request number", ""),
            (
                {"base": {"sha": SHA_B, "ref": "feature", "repo": {"full_name": "o/r"}}},
                "the base branch is not reviewed for forks",
                "A fork's pull request is reviewed here only when it targets `dev` or `main`.",
            ),
        ],
        ids=[
            "same-repo",
            "same-repo-other-case",
            "deleted-fork",
            "draft",
            "closed",
            "short-sha",
            "upper-sha",
            "bad-base-sha",
            "bad-base-ref",
            "newline-base-ref",
            "bad-number",
            "other-base-branch",
        ],
    )
    def test_anything_else_is_not_reviewed(self, tmp_path, capsys, overrides, reason, message):
        out = run_pin(capsys, pr_json(tmp_path, **overrides))

        assert out["proceed"] == "false"
        assert out["reason"] == reason
        assert out["requested"] == "true"
        assert out["message"].startswith(message)
        assert "head_sha" not in out

    @pytest.mark.parametrize("text", ["{not json", "[]", '"x"', ""])
    def test_unreadable_pull_request_data_is_not_reviewed_and_says_what_to_do(self, tmp_path, capsys, text):
        path = tmp_path / "pr.json"
        path.write_text(text)

        out = run_pin(capsys, path)

        assert out["proceed"] == "false"
        assert out["message"] == "Couldn't read the pull request. Comment `@claude review` again."

    def test_a_missing_file_is_not_reviewed(self, tmp_path, capsys):
        assert run_pin(capsys, tmp_path / "nope.json")["proceed"] == "false"

    @pytest.mark.parametrize(
        ("body", "proceed"),
        [
            ("@claude review", "true"),
            ("@Claude, review", "true"),
            ("@claude: please review", "true"),
            ("@claude, please review", "true"),
            ("thanks\n@claude review\nmore", "true"),
            ("@claude go", "false"),
            ("@claude reviewer", "false"),
            ("@claude deliver", "false"),
            ("review", "false"),
            ("", "false"),
        ],
    )
    def test_only_a_review_comment_proceeds(self, tmp_path, capsys, body, proceed):
        out = run_pin(capsys, pr_json(tmp_path), body=body)

        assert out["proceed"] == proceed
        if proceed == "false":
            assert out["reason"] == "the comment is not a review request"
            assert out["requested"] == "false"
            assert out["message"] == ""

    @pytest.mark.parametrize("sha", [SHA_A, SHA_A.upper(), f"`{SHA_A}`"])
    def test_the_full_commit_after_the_request_must_be_the_head(self, tmp_path, capsys, sha):
        out = run_pin(capsys, pr_json(tmp_path), body=f"@claude review {sha}")

        assert out["proceed"] == "true"
        assert out["head_sha"] == SHA_A

    def test_a_named_commit_that_is_not_the_head_is_refused_with_a_comment(self, tmp_path, capsys):
        out = run_pin(capsys, pr_json(tmp_path), body=f"@claude review {SHA_B}")

        assert out["proceed"] == "false"
        assert out["reason"] == "the named commit is not the head"
        assert out["message"].startswith("The head is not the commit you named.")

    def test_a_named_commit_needs_no_arrival_time_because_it_pins_what_was_read(self, tmp_path, capsys):
        # Pushed after the comment, but the owner named exactly this commit, so it is the one they read.
        later = runs_json(tmp_path, "2026-12-10T09:00:00Z")

        out = run_pin(capsys, pr_json(tmp_path), body=f"@claude review {SHA_A}", runs=later)

        assert out["proceed"] == "true"

    @pytest.mark.parametrize(
        "body",
        [
            f"@claude review {SHA_A[:7]}",
            f"@claude review {SHA_A[:12]}",
            f"@claude review {SHA_A[:39]}",
            f"@claude review {SHA_A}0",
            f"@claude review {SHA_A} please",
            f"@claude review the {SHA_A}",
            "@claude review this",
            "@claude: please review this",
            f"@claude review\n{SHA_A}",
            f"@claude review\n`{SHA_A[:7]}`",
            f"@claude review\n\n{SHA_A[:12]}\nthanks",
            f"please @claude review {SHA_A[:7]}",
        ],
        ids=[
            "7-prefix",
            "12-prefix",
            "39-chars",
            "41-chars",
            "trailing-words",
            "leading-word",
            "extra-word",
            "please-extra-word",
            "lone-sha-on-line-2",
            "lone-prefix-on-line-2",
            "lone-prefix-later",
            "prefix-after-text",
        ],
    )
    def test_anything_but_a_full_commit_on_the_request_line_is_refused_never_dropped(self, tmp_path, capsys, body):
        out = run_pin(capsys, pr_json(tmp_path), body=body)

        assert out["proceed"] == "false"
        assert out["reason"] == "the commit is not written as asked"
        assert out["requested"] == "true"
        assert "40-character commit" in out["message"]
        assert "head_sha" not in out

    def test_a_head_that_arrived_after_the_comment_is_refused_with_a_comment_again(self, tmp_path, capsys):
        out = run_pin(capsys, pr_json(tmp_path), runs=runs_json(tmp_path, "2026-12-10T08:45:00Z"))

        assert out["proceed"] == "false"
        assert out["reason"] == "the branch moved after the comment"
        assert out["message"].startswith("The branch moved after your comment; comment again.")
        assert "head_sha" not in out

    def test_the_newest_run_is_when_the_head_arrived_so_a_repush_after_the_comment_is_refused(self, tmp_path, capsys):
        # Pushed early, reverted, pushed again after the owner's comment: the early run must not count.
        runs = runs_json(tmp_path, ARRIVED, "2026-12-10T08:45:00Z")

        out = run_pin(capsys, pr_json(tmp_path), runs=runs)

        assert out["proceed"] == "false"
        assert out["reason"] == "the branch moved after the comment"

    def test_an_earlier_throwaway_pull_request_run_does_not_hide_a_push_after_the_comment(self, tmp_path, capsys):
        runs = runs_json(tmp_path, "2026-12-10T07:00:00Z", "2026-12-10T09:30:00Z")

        assert run_pin(capsys, pr_json(tmp_path), runs=runs)["proceed"] == "false"

    def test_the_comment_and_the_head_in_the_same_second_is_refused(self, tmp_path, capsys):
        out = run_pin(capsys, pr_json(tmp_path), commented=ARRIVED)

        assert out["proceed"] == "false"
        assert out["reason"] == "the branch moved after the comment"

    @pytest.mark.parametrize(
        "case",
        ["no-runs", "other-commit", "other-event", "no-file", "bad-time", "no-comment-time", "naive-time"],
    )
    def test_when_the_arrival_cannot_be_told_the_run_is_refused_and_says_to_name_the_commit(
        self, tmp_path, capsys, case
    ):
        runs, commented = runs_json(tmp_path), COMMENTED
        if case == "other-commit":
            runs = runs_json(tmp_path, ARRIVED, head=SHA_B)
        elif case == "other-event":
            runs = runs_json(tmp_path, ARRIVED, event="push")
        elif case == "no-file":
            runs = False
        elif case == "bad-time":
            runs = runs_json(tmp_path, "yesterday")
        elif case == "no-comment-time":
            commented = ""
        elif case == "naive-time":
            runs = runs_json(tmp_path, "2026-12-10T08:00:00")

        out = run_pin(capsys, pr_json(tmp_path), runs=runs, commented=commented)

        assert out["proceed"] == "false"
        assert out["reason"] == "the head's arrival is unknown"
        assert "`@claude review <commit>`" in out["message"]

    def test_the_refusal_message_is_fixed_text_even_when_the_comment_carries_something_else(self, tmp_path, capsys):
        out = run_pin(capsys, pr_json(tmp_path, draft=True), body="@claude review ${{ secrets.X }}\n$(id)")

        assert out["message"] == ai_review.REFUSALS["draft"]


def run_fork_select(capsys, base, head) -> dict[str, object]:
    args = ai_review.parser().parse_args(["fork-select", "--base", base, "--head", head])
    assert ai_review.fork_select(args) == 0
    pairs = (line.partition("=") for line in capsys.readouterr().out.splitlines())
    return {key: json.loads(value) if key != "mode" else value for key, _, value in pairs}


class TestForkSelect:
    def test_a_code_change_gets_the_reviewers_a_same_repo_pull_request_gets(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__output__x.py": "X = 1\n", "docs__a.md": "words\n"})
        same_repo = select(capsys, base, head, event_file(tmp_path))

        result = run_fork_select(capsys, base, head)

        assert result["reviewers"] == same_repo["reviewers"] != []
        assert result["mode"] == "review"
        assert result["gate_files"] == []

    def test_a_gate_file_means_no_reviewer_runs_at_all(self, repo, capsys):
        base, head = commit_files(
            repo, **{".github__workflows__x.yml": "on: push\n", f"{PKG}__config__x.py": "X = 1\n"}
        )

        result = run_fork_select(capsys, base, head)

        assert result["mode"] == "fork-gate"
        assert result["gate_files"] == [".github/workflows/x.yml"]

    def test_a_docs_only_change_needs_no_reviewer_and_still_reviews(self, repo, capsys):
        base, head = commit_files(repo, **{"README.md": "other\n"})

        result = run_fork_select(capsys, base, head)

        assert result["mode"] == "review"
        assert "code-review" not in result["reviewers"]

    def test_a_fork_branch_called_dev_gets_no_release_shortcut(self, repo, capsys):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})

        assert run_fork_select(capsys, base, head)["reviewers"] == ["code-review"]

    def test_the_step_takes_no_event_and_an_override_label_event_changes_nothing(self, repo, tmp_path, capsys):
        base, head = commit_files(repo, **{f"{PKG}__config__x.py": "X = 1\n"})
        with pytest.raises(SystemExit):
            ai_review.parser().parse_args(["fork-select", "--base", base, "--head", head, "--event", "x.json"])
        # The same-repo step turns the owner's label into an override; the fork step has no such input to read.
        overridden = select(capsys, base, head, event_file(tmp_path, action="labeled", label=LABEL))
        assert overridden["mode"] == "override"

        result = run_fork_select(capsys, base, head)

        assert result["mode"] == "review"
        assert result["reviewers"] == ["code-review"]


def aggregate_fork(tmp_path, reviewers=("code-review",), mode="review", gate=(), head=SHA_A, review_result="success"):
    argv = [
        "aggregate",
        "--fork",
        *("--dir", str(tmp_path / "results")),
        *("--reviewers", json.dumps(list(reviewers))),
        *("--mode", mode),
        *("--gate-files", json.dumps(list(gate))),
        *("--select-result", "success"),
        *("--review-result", review_result),
        *("--head", head),
        *("--summary", str(tmp_path / "summary.md")),
        *("--comment", str(tmp_path / "comment.md")),
    ]
    code = ai_review.aggregate(ai_review.parser().parse_args(argv))
    return code, (tmp_path / "summary.md").read_text()


class TestAggregateFork:
    def test_a_clean_review_passes_and_names_the_commit_first(self, tmp_path):
        write_exported(tmp_path / "results", "code-review", head=SHA_A)

        code, summary = aggregate_fork(tmp_path)

        assert code == 0
        assert summary.splitlines()[:3] == ["## ai-review passed", "", f"Reviewed commit `{SHA_A}`."]
        assert f"Reviewed commit `{SHA_A}`." in (tmp_path / "comment.md").read_text()

    def test_a_high_finding_fails(self, tmp_path):
        write_exported(
            tmp_path / "results",
            "code-review",
            head=SHA_A,
            structured_output={"findings": [{**GOOD, "severity": "high"}]},
        )

        assert aggregate_fork(tmp_path)[0] == 1

    def test_a_missing_result_fails_closed(self, tmp_path):
        assert aggregate_fork(tmp_path)[0] == 1

    def test_a_fork_with_gate_files_fails_naming_them_and_saying_no_reviewer_ran(self, tmp_path):
        code, summary = aggregate_fork(tmp_path, mode="fork-gate", gate=[".claude/settings.json"])

        assert code == 1
        assert "`.claude/settings.json`" in summary
        assert (
            "No reviewer ran: `@claude review` doesn't review a fork that changes gate files "
            f"(`.claude/settings.json`). Review it locally, then add `{LABEL}`."
        ) in summary

    def test_a_gate_fork_with_a_result_file_on_disk_still_fails(self, tmp_path):
        write_exported(tmp_path / "results", "code-review", head=SHA_A)

        assert aggregate_fork(tmp_path, mode="fork-gate", gate=["AGENTS.md"])[0] == 1

    def test_the_override_mode_fails_closed_for_a_fork_run(self, tmp_path):
        write_exported(tmp_path / "results", "code-review", head=SHA_A)

        code, summary = aggregate_fork(tmp_path, mode="override")

        assert code == 1
        assert summary.startswith("## ai-review failed")

    def test_every_selected_reviewer_must_have_a_result(self, tmp_path):
        write_exported(tmp_path / "results", "code-review", head=SHA_A)

        assert aggregate_fork(tmp_path, reviewers=("code-review", "safety-review"))[0] == 1

    def test_a_head_that_is_not_a_commit_is_shown_as_unknown(self, tmp_path):
        code, summary = aggregate_fork(tmp_path, reviewers=(), head="x`y")

        assert code == 0
        assert "Reviewed commit `?`." in summary

    def test_without_the_flag_the_summary_is_unchanged(self, tmp_path, capsys):
        write_exported(tmp_path / "results", "code-review", head=SHA_A)
        TestAggregate().run(tmp_path, capsys, head=SHA_A)

        assert "Reviewed commit" not in (tmp_path / "summary.md").read_text()


class TestBlockedForkText:
    def run(self, tmp_path, capsys, gate=()):
        return TestAggregate().run(tmp_path, capsys, mode="blocked-fork", gate=gate)

    def test_a_fork_pull_request_is_told_to_wait_for_the_owners_review_comment(self, tmp_path, capsys):
        code, _ = self.run(tmp_path, capsys)

        comment = (tmp_path / "comment.md").read_text()
        assert code == 1
        assert "Waiting for the owner." in comment
        assert "comments `@claude review` on the Conversation tab" in comment
        assert "no reviewer ran" in comment

    def test_a_fork_that_changes_the_gate_gets_the_local_review_wording_instead(self, tmp_path, capsys):
        code, _ = self.run(tmp_path, capsys, gate=[".github/workflows/x.yml"])

        comment = (tmp_path / "comment.md").read_text()
        assert code == 1
        assert "`.github/workflows/x.yml`" in comment
        assert f"`{LABEL}`" in comment
        assert "@claude review" not in comment


class TestCheckHead:
    def run(self, tmp_path, capsys, head=SHA_A, base_ref="dev", **overrides):
        path = pr_json(tmp_path, **overrides)
        args = ["check-head", "--pr-json", str(path), "--head", head, "--base-ref", base_ref]
        code = ai_review.check_head(ai_review.parser().parse_args(args))
        return code, capsys.readouterr()

    def test_an_unchanged_pull_request_passes(self, tmp_path, capsys):
        assert self.run(tmp_path, capsys)[0] == 0

    def test_a_moved_head_fails_and_says_to_comment_again(self, tmp_path, capsys):
        code, seen = self.run(tmp_path, capsys, head=SHA_B)

        assert code == 1
        assert f"pushed {SHA_A} after {SHA_B}: comment again" in seen.out

    def test_a_moved_base_branch_fails(self, tmp_path, capsys):
        assert self.run(tmp_path, capsys, base_ref="main")[0] == 1

    def test_a_closed_pull_request_fails(self, tmp_path, capsys):
        assert self.run(tmp_path, capsys, state="closed")[0] == 1

    def test_a_pull_request_that_became_a_draft_fails_and_says_to_mark_it_ready(self, tmp_path, capsys):
        code, seen = self.run(tmp_path, capsys, draft=True)

        assert code == 1
        assert "draft" in seen.out and "mark it ready for review" in seen.out

    def test_a_base_branch_that_only_advanced_still_passes(self, tmp_path, capsys):
        # dev moves with every merge; the review diffed against the base commit pinned at the start.
        base = {"sha": "c" * 40, "ref": "dev", "repo": {"full_name": "o/r"}}

        assert self.run(tmp_path, capsys, base=base)[0] == 0

    def test_unreadable_data_fails(self, tmp_path, capsys):
        path = tmp_path / "pr.json"
        path.write_text("{")
        args = ["check-head", "--pr-json", str(path), "--head", SHA_A, "--base-ref", "dev"]

        assert ai_review.check_head(ai_review.parser().parse_args(args)) == 1


class TestReviewResultAndFiles:
    """The aggregate never passes on a reviewer that did not finish, and never reads another commit's file."""

    def test_valid_files_do_not_pass_when_the_review_job_was_skipped_cancelled_or_failed(self, tmp_path, capsys):
        write_exported(tmp_path / "results", "code-review")

        for result in ("skipped", "cancelled", "failure", ""):
            code, _ = TestAggregate().run(tmp_path, capsys, review_result=result)

            assert code == 1, result
            assert "did not all succeed" in (tmp_path / "summary.md").read_text()

    def test_only_a_run_with_no_reviewer_to_run_passes_with_the_review_job_skipped(self, tmp_path, capsys):
        code, _ = TestAggregate().run(tmp_path, capsys, reviewers=(), review_result="skipped")

        assert code == 0

    def test_a_reviewer_with_no_file_fails_even_when_the_review_job_succeeded(self, tmp_path, capsys):
        assert TestAggregate().run(tmp_path, capsys, review_result="success")[0] == 1

    def test_a_reviewer_whose_install_failed_leaves_only_the_placeholder_and_fails(self, tmp_path, capsys):
        folder = tmp_path / "results"
        folder.mkdir()
        (folder / f"code-review.{DEFAULT_HEAD}.1.json").write_text("{}")

        assert TestAggregate().run(tmp_path, capsys, review_result="success")[0] == 1

    def test_another_commits_result_is_never_read(self, tmp_path, capsys):
        write_exported(tmp_path / "results", "code-review", head="f" * 40)

        code, _ = TestAggregate().run(tmp_path, capsys)

        assert code == 1
        assert "code-review: no valid result" in (tmp_path / "summary.md").read_text()

    def test_a_head_that_is_not_a_commit_finds_no_file_even_if_the_name_matches(self, tmp_path, capsys):
        write_exported(tmp_path / "results", "code-review", head="*")

        assert TestAggregate().run(tmp_path, capsys, head="*")[0] == 1

    def test_a_pass_for_one_commit_does_not_cover_a_rerun_on_another(self, tmp_path, capsys):
        write_exported(tmp_path / "results", "code-review", attempt=1, head=SHA_A)

        assert TestAggregate().run(tmp_path, capsys, head=SHA_A)[0] == 0
        assert TestAggregate().run(tmp_path, capsys, head=SHA_B)[0] == 1


class TestExport:
    def run(self, tmp_path, head=SHA_A, reviewer="code-review", attempt="1") -> Path:
        argv = ["export", "--reviewer", reviewer, "--attempt", attempt, "--head", head]
        argv += ["--out", str(tmp_path / "raw"), "--dest", str(tmp_path / "export")]
        assert ai_review.export(ai_review.parser().parse_args(argv)) == 0
        return tmp_path / "export" / f"{reviewer}.{head}.{attempt}.json"

    def test_the_file_has_only_the_checked_findings_and_numbers(self, tmp_path):
        findings = [{**GOOD, "summary": "line one\nline two"}]
        write_result(
            tmp_path / "raw",
            "code-review",
            structured_output={"findings": findings},
            result="a long model answer",
            session_id="abc",
            permission_denials=[{"tool_input": {"secret": "x"}}],
        )

        exported = json.loads(self.run(tmp_path).read_text())

        assert set(exported) == {
            "is_error",
            "num_turns",
            "total_cost_usd",
            "usage",
            "structured_output",
            "verification",
        }
        assert exported["structured_output"] == {"findings": [{**GOOD, "summary": "line one line two"}]}
        assert exported["usage"] == {"input_tokens": 11, "output_tokens": 22, "cache_read_input_tokens": 33}

    def test_a_token_in_a_finding_is_redacted_before_the_upload(self, tmp_path):
        token = "sk-ant-oat01-" + "A" * 30
        write_result(
            tmp_path / "raw",
            "code-review",
            structured_output={"findings": [{**GOOD, "summary": f"leaks {token}", "file": f"{token}.py"}]},
        )

        text = self.run(tmp_path).read_text()

        assert token not in text
        assert "[redacted]" in text

    def test_the_aggregate_reads_the_export_as_if_it_were_the_result(self, tmp_path, capsys):
        write_result(tmp_path / "raw", "code-review", structured_output={"findings": [{**GOOD, "severity": "high"}]})
        self.run(tmp_path, head=DEFAULT_HEAD)
        (tmp_path / "results").mkdir()
        (tmp_path / "export" / f"code-review.{DEFAULT_HEAD}.1.json").rename(
            tmp_path / "results" / f"code-review.{DEFAULT_HEAD}.1.json"
        )

        code, _ = TestAggregate().run(tmp_path, capsys)

        assert code == 1
        assert "high-severity problem" in (tmp_path / "summary.md").read_text()

    def test_a_dropped_high_keeps_its_verdict_through_the_export(self, tmp_path):
        write_result(
            tmp_path / "raw",
            "code-review",
            structured_output={"findings": [HIGH]},
            verification={"0": {"confirmed": False, "reason": "the code handles it"}},
        )

        exported = json.loads(self.run(tmp_path).read_text())

        assert exported["verification"] == {"0": {"confirmed": False, "reason": "the code handles it"}}
        assert (
            ai_review.load_result(Path(tmp_path / "export" / f"code-review.{SHA_A}.1.json"))["findings"][0]["verified"]
            is False
        )

    @pytest.mark.parametrize("bad", [{"is_error": True}, {"structured_output": {"findings": "x"}}, "{not json"])
    def test_an_invalid_result_is_exported_as_an_empty_object_which_fails_the_check(self, tmp_path, bad):
        raw = tmp_path / "raw"
        raw.mkdir()
        (raw / "code-review.1.json").write_text(bad if isinstance(bad, str) else json.dumps(bad))

        assert json.loads(self.run(tmp_path).read_text()) == {}

    def test_a_short_commit_writes_nothing(self, tmp_path):
        write_result(tmp_path / "raw", "code-review")
        argv = ["export", "--reviewer", "code-review", "--attempt", "1", "--head", SHA_A[:7]]
        argv += ["--out", str(tmp_path / "raw"), "--dest", str(tmp_path / "export")]

        assert ai_review.export(ai_review.parser().parse_args(argv)) == 0
        assert not (tmp_path / "export").exists()

    def test_a_missing_raw_file_exports_an_empty_object(self, tmp_path):
        (tmp_path / "raw").mkdir()

        assert json.loads(self.run(tmp_path).read_text()) == {}

    def test_the_placeholder_is_replaced_and_a_link_in_its_place_is_refused(self, tmp_path):
        write_result(tmp_path / "raw", "code-review")
        dest = tmp_path / "export"
        dest.mkdir()
        (dest / f"code-review.{SHA_A}.1.json").write_text("{}")

        assert json.loads(self.run(tmp_path).read_text())["is_error"] is False
        (dest / f"code-review.{SHA_A}.1.json").unlink()
        (dest / f"code-review.{SHA_A}.1.json").symlink_to(tmp_path / "elsewhere")
        with pytest.raises(OSError):
            self.run(tmp_path)

    @pytest.mark.parametrize(
        ("reviewer", "attempt", "head"),
        [
            ("../x", "1", SHA_A),
            ("code-review", "1/../2", SHA_A),
            ("code-review", "1", "../etc"),
            ("code-review", "1", ""),
        ],
    )
    def test_a_bad_name_writes_nothing(self, tmp_path, reviewer, attempt, head):
        argv = ["export", "--reviewer", reviewer, "--attempt", attempt, "--head", head]
        argv += ["--out", str(tmp_path / "raw"), "--dest", str(tmp_path / "export")]

        assert ai_review.export(ai_review.parser().parse_args(argv)) == 0
        assert not (tmp_path / "export").exists()


class TestNewestSummary:
    def test_the_stem_picks_the_summary_files_and_the_default_the_comment_files(self, tmp_path, capsys):
        for name in ("comment.1.md", "comment.2.md", "summary.1.md", "summary.3.md"):
            (tmp_path / name).write_text("x")

        for stem, expected in (("summary", "summary.3.md"), ("comment", "comment.2.md")):
            args = ai_review.parser().parse_args(["newest-comment", "--dir", str(tmp_path), "--stem", stem])
            assert ai_review.newest_comment_step(args) == 0
            assert capsys.readouterr().out.strip() == str(tmp_path / expected)


def gate_script_copy(tmp_path: Path, source: str | None) -> None:
    """tmp_path/gate/scripts/ai_review.py: dev's real script when `source` is None, else the working copy."""
    if source is None:
        shown = subprocess.run(
            ["git", "show", "origin/dev:scripts/ai_review.py"], capture_output=True, text=True, cwd=SCRIPT.parent
        )
        if shown.returncode != 0:
            pytest.skip("origin/dev is not available")
        source = shown.stdout
    target = tmp_path / "gate" / "scripts" / "ai_review.py"
    target.parent.mkdir(parents=True)
    target.write_text(source, encoding="utf-8")
    # The working copy imports its sibling modules.
    for sibling in SCRIPT.parent.glob("*.py"):
        if sibling.name != SCRIPT.name:
            (target.parent / sibling.name).write_text(sibling.read_text(encoding="utf-8"), encoding="utf-8")


def run_aggregate_step(tmp_path: Path, env: dict[str, str]) -> tuple[str, str]:
    """Run the aggregate step's bash for real; returns (the `code=` it wrote, its stdout)."""
    step = next(s for s in steps_of("aggregate") if s.get("id") == "aggregate")
    (tmp_path / "tmp").mkdir()
    full = {
        **os.environ,
        "GITHUB_WORKSPACE": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "out.txt"),
        "RUNNER_TEMP": str(tmp_path / "tmp"),
        **env,
    }
    done = subprocess.run(["bash", "-c", step["run"]], cwd=tmp_path, env=full, capture_output=True, text=True)
    written = (tmp_path / "out.txt").read_text().strip() if (tmp_path / "out.txt").exists() else ""
    return written, done.stdout


def aggregate_env(**overrides: str) -> dict[str, str]:
    return {
        "SELECT_RESULT": "success", "REVIEW_RESULT": "skipped", "REVIEWERS": "[]", "MODE": "override",
        "GATE_FILES": "[]", "HEAD": DEFAULT_HEAD, "FORK": "false", "ATTEMPT": "1", **overrides,
    }  # fmt: skip


def run_step_with_fake_python(step: dict, tmp_path: Path, env: dict[str, str]) -> list[str]:
    """Run a workflow step's bash with a `python3` that only records its arguments; returns them."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    record = tmp_path / "args.txt"
    fake = fake_bin / "python3"
    fake.write_text('#!/bin/sh\nif [ "$3" = deny-rules ]; then exit 3; fi\nprintf "%s\\n" "$@" >> "$RECORD"\n')
    fake.chmod(0o755)
    full = {
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "RECORD": str(record),
        "GITHUB_WORKSPACE": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "out.txt"),
        "RUNNER_TEMP": str(tmp_path / "tmp"),
        **env,
    }
    subprocess.run(["bash", "-c", step["run"]], cwd=tmp_path, env=full, check=False, capture_output=True)
    return record.read_text().splitlines() if record.exists() else []


class TestOlderBaseScript:
    """The base commit's script may be dev's older copy: the aggregate step probes what it accepts."""

    def test_a_same_repo_override_runs_against_the_real_dev_script(self, tmp_path):
        gate_script_copy(tmp_path, None)

        written, _ = run_aggregate_step(tmp_path, aggregate_env())

        assert written == "code=0"
        assert (tmp_path / "tmp" / "ai-review-report" / "summary.1.md").exists()

    @pytest.mark.parametrize("fork", ["false", "true"])
    def test_review_mode_against_the_real_dev_script_fails_closed_with_an_error(self, tmp_path, fork):
        gate_script_copy(tmp_path, None)

        written, out = run_aggregate_step(tmp_path, aggregate_env(MODE="review", REVIEW_RESULT="success", FORK=fork))

        assert written == "code=1"
        assert "::error::" in out
        assert "--review-result" in out or "--fork" in out

    def test_a_fork_override_against_the_real_dev_script_fails_closed_on_the_missing_fork_flag(self, tmp_path):
        gate_script_copy(tmp_path, None)

        written, out = run_aggregate_step(tmp_path, aggregate_env(FORK="true"))

        assert written == "code=1"
        assert "::error::" in out and "--fork" in out

    def test_the_working_script_is_given_the_new_flags_without_a_complaint(self, tmp_path):
        gate_script_copy(tmp_path, SCRIPT.read_text(encoding="utf-8"))

        _, out = run_aggregate_step(tmp_path, aggregate_env(MODE="review", REVIEW_RESULT="success", FORK="true"))

        assert "does not know" not in out
        assert "unrecognized arguments" not in out

    def test_the_gate_checkout_has_no_ref_unless_gate_ref_is_given(self):
        for job in ("review", "aggregate"):
            gates = [s for s in steps_of(job) if str(s.get("uses", "")).startswith("actions/checkout")]
            gates = [s for s in gates if s["with"]["path"] == "gate"]
            by_condition = {s["if"].split("&&")[-1].strip(): s["with"] for s in gates}
            assert "ref" not in by_condition["inputs.gate_ref == ''"]
            assert by_condition["inputs.gate_ref != ''"]["ref"] == "${{ inputs.gate_ref }}"

    def test_the_export_step_says_so_when_the_base_script_has_no_export(self, tmp_path):
        gate_script_copy(tmp_path, None)
        step = next(s for s in steps_of("review") if s.get("name", "").startswith("Export"))
        env = {**os.environ, "GITHUB_WORKSPACE": str(tmp_path), "RUNNER_TEMP": str(tmp_path / "tmp"),
               "REVIEWER": "code-review", "ATTEMPT": "1", "HEAD": DEFAULT_HEAD}  # fmt: skip

        done = subprocess.run(["bash", "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True, text=True)

        assert done.returncode == 0
        assert "::error::the gate script has no export step" in done.stdout

    def test_the_model_does_not_start_when_the_base_script_gives_no_deny_rules(self, tmp_path):
        step = next(s for s in steps_of("review") if s.get("name", "").startswith("Review"))
        gate = tmp_path / "gate"
        (gate / ".github" / "issue-bot" / "node_modules" / ".bin").mkdir(parents=True)
        started = tmp_path / "started"
        cli = gate / ".github" / "issue-bot" / "node_modules" / ".bin" / "claude"
        cli.write_text(f"#!/bin/sh\ntouch {started}\n")
        cli.chmod(0o755)
        (tmp_path / "tmp" / "ai-review").mkdir(parents=True)
        env = {"MODEL": "m", "REVIEWER": "code-review", "ATTEMPT": "1", "CLAUDE_CODE_OAUTH_TOKEN": "x"}

        run_step_with_fake_python(step, tmp_path, env)

        assert not started.exists()
