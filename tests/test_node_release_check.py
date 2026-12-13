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
