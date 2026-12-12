"""The macOS workflows fire on the right files, and the worker workflow proves the rollback."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
WORKER = WORKFLOWS / "macos-worker-node.yml"
PLEX_NODE = WORKFLOWS / "macos-node.yml"


def _on(path: Path) -> dict:
    # PyYAML reads the bare key `on` as the boolean True.
    return yaml.safe_load(path.read_text(encoding="utf-8"))[True]


def test_worker_workflow_has_a_weekly_schedule():
    schedule = _on(WORKER)["schedule"]
    assert len(schedule) == 1
    assert len(schedule[0]["cron"].split()) == 5


def test_worker_workflow_paths():
    paths = _on(WORKER)["pull_request"]["paths"]
    assert "nodes/macos/worker-env.lock" in paths
    assert "nodes/macos/micromamba.pins" in paths
    assert "nodes/macos/lock-worker-env.sh" in paths
    assert not [path for path in paths if path.startswith("scripts/fetch_")]


def test_plex_node_workflow_ignores_worker_only_files():
    paths = _on(PLEX_NODE)["pull_request"]["paths"]
    start = paths.index("nodes/**")
    for name in (
        "install-worker.sh",
        "uninstall-worker.sh",
        "README-worker.md",
        "worker-env.lock",
        "micromamba.pins",
        "lock-worker-env.sh",
    ):
        assert paths.index(f"!nodes/macos/{name}") > start
    assert "nodes/macos/_common.sh" not in [path.removeprefix("!") for path in paths if path.startswith("!")]


def test_worker_workflow_checks_jellyfin_ffmpeg_not_libplacebo():
    text = WORKER.read_text(encoding="utf-8")
    assert 'plutil -extract EnvironmentVariables.PATH raw "$agent" | cut -d: -f1' in text
    assert "for filter in zscale tonemap_videotoolbox scale_vt; do" in text
    assert '[[ ! -e "$env_dir/bin/ffmpeg" ]]' in text
    assert "libplacebo" not in text
    assert 'grep -F "Keeping FFmpeg" reinstall.out' in text


def test_worker_workflow_runs_the_rollback_check():
    text = WORKER.read_text(encoding="utf-8")
    assert "MPG_WORKER_TEST_FAIL_AFTER_STOP=1 nodes/macos/install-worker.sh" in text
    assert "update-in-progress" in text
    assert "site-packages.previous" in text
    assert "Test failure requested" in text


def test_worker_workflow_skips_while_no_release_meets_the_installers_floor():
    floor = re.search(r'readonly min_version="([\d.]+)"', (ROOT / "nodes/macos/install-worker.sh").read_text())
    text = WORKER.read_text(encoding="utf-8")
    assert floor
    assert "(" + ", ".join(floor.group(1).split(".")) + ")" in text
    assert "SKIP_INSTALL" in text
