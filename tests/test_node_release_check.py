"""scripts/node_release_check.py: the release skill's check for a Plex database node release."""

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("node_release_check", ROOT / "scripts" / "node_release_check.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


class TestTheNodesFootprint:
    def test_it_holds_the_modules_the_node_runs_and_not_the_web_app(self):
        files = check.node_module_files()
        assert "media_preview_generator/nodes/server/wsgi.py" in files
        assert "media_preview_generator/plex_db/database.py" in files
        assert "media_preview_generator/filesystem.py" in files
        assert not [f for f in files if f.startswith(("media_preview_generator/web/", "media_preview_generator/jobs/"))]


class TestBump:
    @pytest.fixture
    def repo(self, tmp_path, monkeypatch):
        for rel in (check.VERSION_FILE, *check.IMAGE_TAG_FILES):
            (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / rel).write_text((ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")
        monkeypatch.setattr(check, "ROOT", str(tmp_path))
        return tmp_path

    def test_the_next_patch_is_written_everywhere_the_version_lives(self, repo):
        current = check.VERSION_RE.search((repo / check.VERSION_FILE).read_text()).groups()
        major, minor, patch = (int(p) for p in current)
        new = check.bump(".".join(current))
        assert new == f"{major}.{minor}.{patch + 1}"
        assert f'AGENT_VERSION = "{new}"' in (repo / check.VERSION_FILE).read_text()
        for rel in check.IMAGE_TAG_FILES:
            tags = set(check.IMAGE_TAG_RE.findall((repo / rel).read_text()))
            assert tags == {("ghcr.io/stevezau/plex-marker-agent:", new)}


class TestTheDecision:
    TAG = "marker-agent-v1.2.3"
    CHANGED = "media_preview_generator/filesystem.py"

    @pytest.fixture
    def release(self, monkeypatch):
        """main() against a made-up repo; records the diffs it ran and the versions it bumped."""

        def _release(*, tag: str = self.TAG, version: str = "1.2.3", changed: str = ""):
            calls = {"git": [], "bumped": []}

            def git(*args: str) -> str:
                calls["git"].append(args)
                return changed and f"M\t{changed}"

            def bump(current: str) -> str:  # the real one writes the repo's version files
                calls["bumped"].append(current)
                return "1.2.4"

            monkeypatch.setattr(check, "last_node_tag", lambda: tag)
            monkeypatch.setattr(check, "agent_version", lambda ref: version)
            monkeypatch.setattr(check, "node_module_files", lambda: [self.CHANGED])
            monkeypatch.setattr(check, "_git", git)
            monkeypatch.setattr(check, "bump", bump)
            return calls

        return _release

    @pytest.mark.parametrize(
        ("state", "code"),
        [
            ({"tag": ""}, 2),
            ({"version": "1.3.0"}, 1),
            ({"changed": ""}, 0),
            ({"changed": CHANGED}, 1),
        ],
        ids=["no-node-tag", "bumped-and-not-tagged", "unchanged", "changed"],
    )
    def test_the_exit_code_says_whether_the_node_needs_a_release(self, release, state, code):
        calls = release(**state)

        assert check.main(["--ref", "dev"]) == code
        assert calls["bumped"] == []

    @pytest.mark.parametrize(("changed", "bumped"), [("", []), (CHANGED, ["1.2.3"])], ids=["unchanged", "changed"])
    def test_bump_writes_only_when_the_node_changed(self, release, changed, bumped):
        calls = release(changed=changed)

        check.main(["--bump"])

        assert calls["bumped"] == bumped

    def test_the_diff_runs_from_the_last_node_tag_over_the_nodes_code(self, release):
        calls = release()

        check.main(["--ref", "dev"])

        assert calls["git"] == [("diff", "--name-status", "-M", f"{self.TAG}..dev")]

    @pytest.mark.parametrize("other", ["media_preview_generator/web/app.py", "nodes/worker/docker-compose.yml"])
    def test_a_change_the_node_does_not_ship_needs_no_release(self, release, other):
        release(changed=other)

        assert check.main(["--ref", "dev"]) == 0


class TestThePlugins:
    """``--plugins``: the two server plugins, against a real git repository."""

    @pytest.fixture
    def repo(self, tmp_path, monkeypatch):
        monkeypatch.setattr(check, "ROOT", str(tmp_path))
        for name in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
            monkeypatch.setenv(name, "t@example.com")
        check._git("init", "--quiet")

        def commit(*paths: str) -> None:
            for rel in paths:
                path = tmp_path / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(path.read_text() + "x" if path.exists() else "x")
            check._git("add", "-A")
            check._git("commit", "--quiet", "-m", "c")

        commit("plugins/emby/Plugin.cs", "plugins/jellyfin/Plugin.cs")
        check._git("tag", "emby-plugin-v1.0.0.9")
        check._git("tag", "plugin-v10.11.0.9")
        return commit

    def test_nothing_changed_needs_no_release(self, repo):
        repo("docs/index.md")

        assert check.main(["--plugins"]) == 0

    @pytest.mark.parametrize(
        ("changed", "needed", "unchanged"),
        [("plugins/emby/Api/A.cs", "Emby", "Jellyfin"), ("plugins/jellyfin/Api/A.cs", "Jellyfin", "Emby")],
    )
    def test_a_change_in_a_plugins_folder_needs_that_plugins_release(self, repo, capsys, changed, needed, unchanged):
        repo(changed)

        assert check.main(["--plugins"]) == 1
        out = capsys.readouterr().out
        assert f"{needed} plugin changed since" in out and changed in out
        assert f"{unchanged} plugin unchanged since" in out

    def test_tests_and_readmes_are_not_in_the_dll(self, repo):
        repo("plugins/jellyfin/tests/T.cs", "plugins/jellyfin/README.md", "plugins/emby/README.md")

        assert check.main(["--plugins"]) == 0

    def test_a_file_that_only_moved_is_unchanged_and_one_edited_as_it_moved_is_not(self, repo, tmp_path, capsys):
        (tmp_path / "old").mkdir()
        (tmp_path / "old" / "Kept.cs").write_text("a line of code\n" * 20)
        (tmp_path / "old" / "Edited.cs").write_text("some other code\n" * 20)
        repo()
        check._git("tag", "emby-plugin-v1.0.1.0")
        check._git("mv", "old/Kept.cs", "plugins/emby/Kept.cs")
        repo()
        assert check.main(["--plugins"]) == 0

        check._git("mv", "old/Edited.cs", "plugins/emby/Edited.cs")
        repo("plugins/emby/Edited.cs")

        assert check.main(["--plugins"]) == 1
        out = capsys.readouterr().out
        assert "plugins/emby/Edited.cs" in out and "Kept.cs" not in out

    @pytest.mark.parametrize("target", ["plugins/emby/tests/A.cs", "elsewhere/A.cs"])
    def test_a_file_that_moved_out_of_the_dll_is_a_change(self, repo, tmp_path, capsys, target):
        (tmp_path / "plugins" / "emby").mkdir(parents=True, exist_ok=True)
        (tmp_path / "plugins" / "emby" / "A.cs").write_text("a line of code\n" * 20)
        repo()
        check._git("tag", "emby-plugin-v1.0.1.0")
        (tmp_path / target).parent.mkdir(parents=True, exist_ok=True)
        check._git("mv", "plugins/emby/A.cs", target)
        repo()

        assert check.main(["--plugins"]) == 1
        assert "plugins/emby/A.cs" in capsys.readouterr().out

    def test_the_newest_version_tag_counts_not_the_newest_by_text(self, repo):
        repo("plugins/emby/Api/A.cs")
        check._git("tag", "emby-plugin-v1.0.0.10")

        assert check.main(["--plugins"]) == 0

    def test_a_plugin_never_tagged_cannot_be_checked(self, repo):
        check._git("tag", "-d", "plugin-v10.11.0.9")

        assert check.main(["--plugins"]) == 2

    def test_bump_is_for_the_node_only(self, repo):
        with pytest.raises(SystemExit) as refused:
            check.main(["--plugins", "--bump"])

        assert refused.value.code == 2
