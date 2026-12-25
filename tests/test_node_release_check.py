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
        assert "media_preview_generator/markers/publishers/plex_db.py" in files
        assert "media_preview_generator/markers/fs.py" in files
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
    CHANGED = "media_preview_generator/markers/fs.py"

    @pytest.fixture
    def release(self, monkeypatch):
        """main() against a made-up repo; records the diffs it ran and the versions it bumped."""

        def _release(*, tag: str = self.TAG, version: str = "1.2.3", changed: str = ""):
            calls = {"git": [], "bumped": []}

            def git(*args: str) -> str:
                calls["git"].append(args)
                return changed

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

        assert calls["git"] == [("diff", "--name-only", f"{self.TAG}..dev", "--", self.CHANGED, *check.NODE_FOLDERS)]
