"""Proactive detection of unusable media mounts.

The reactive logging (orchestrator + multi_server) tells you a job failed.
This catches the cause *before* any job runs: a configured ``local_prefix``
that's missing or — the stale-bind-mount signature — exists but is empty
(the container captured the empty local underlay before the network share
was mounted).
"""

from __future__ import annotations

import os
import threading
import time

import pytest
from loguru import logger

from media_preview_generator.config import paths
from media_preview_generator.config.paths import detect_unhealthy_media_mounts, media_mount_issues


def _mapping(local: str) -> dict:
    return {"plex_prefix": local, "local_prefix": local, "webhook_prefixes": ["/data"]}


class TestDetectUnhealthyMediaMounts:
    def test_flags_empty_mount_as_likely_unmounted(self, tmp_path):
        """A configured prefix that exists but is empty is the stale-bind-mount
        symptom."""
        empty = tmp_path / "disk3"
        empty.mkdir()
        issues = detect_unhealthy_media_mounts([_mapping(str(empty))])
        assert len(issues) == 1
        assert issues[0]["path"] == str(empty)
        assert issues[0]["issue"] == "empty"

    def test_flags_missing_directory(self, tmp_path):
        missing = tmp_path / "not_mounted"
        issues = detect_unhealthy_media_mounts([_mapping(str(missing))])
        assert [i["issue"] for i in issues] == ["missing"]

    def test_healthy_mount_with_content_is_not_flagged(self, tmp_path):
        good = tmp_path / "disk"
        good.mkdir()
        (good / "TV Shows").mkdir()
        issues = detect_unhealthy_media_mounts([_mapping(str(good))])
        assert issues == []

    def test_dedupes_repeated_local_prefix(self, tmp_path):
        empty = tmp_path / "shared"
        empty.mkdir()
        # Same local_prefix appears in two mapping rows — report once.
        issues = detect_unhealthy_media_mounts([_mapping(str(empty)), _mapping(str(empty))])
        assert len(issues) == 1

    def test_mixed_health_reports_only_the_bad_ones(self, tmp_path):
        good = tmp_path / "good"
        good.mkdir()
        (good / "x").write_text("hi")
        empty = tmp_path / "empty"
        empty.mkdir()
        missing = tmp_path / "gone"
        issues = detect_unhealthy_media_mounts([_mapping(str(good)), _mapping(str(empty)), _mapping(str(missing))])
        by_path = {i["path"]: i["issue"] for i in issues}
        assert by_path == {str(empty): "empty", str(missing): "missing"}

    def test_blank_local_prefix_is_ignored(self):
        issues = detect_unhealthy_media_mounts([{"plex_prefix": "/x", "local_prefix": ""}])
        assert issues == []


@pytest.fixture
def warnings():
    """The messages logged at WARNING or above while the test runs."""
    captured: list[str] = []
    sink = logger.add(lambda m: captured.append(m.record["message"]), level="WARNING")
    yield captured
    logger.remove(sink)


class TestEveryServersMappings:
    def test_collects_each_servers_folders_and_skips_entries_of_the_wrong_type(self, tmp_path):
        first, second = tmp_path / "disk1", tmp_path / "disk2"
        servers = [
            {"path_mappings": [_mapping(str(first))]},
            None,
            "not a server",
            {"path_mappings": "not a list"},
            {"path_mappings": ["not a row", _mapping(str(second))]},
        ]

        issues = media_mount_issues(servers)

        assert [issue["path"] for issue in issues] == [str(first), str(second)]
        assert media_mount_issues("not a list") == []


class TestStalledShare:
    """Listing a folder on a hard-mounted share whose server is down never returns."""

    @pytest.fixture
    def stalled(self, tmp_path, monkeypatch):
        """A folder with a file in it whose listing doesn't return until ``release`` is set."""
        folder = tmp_path / "nfs"
        folder.mkdir()
        (folder / "x").write_text("hi")
        release = threading.Event()
        real_isdir = os.path.isdir

        def isdir(path):
            if path == str(folder):
                release.wait(10)
            return real_isdir(path)

        monkeypatch.setattr(os.path, "isdir", isdir)
        monkeypatch.setattr(paths, "_FOLDER_ANSWER_WAIT_S", 0.05)
        yield str(folder), release
        release.set()
        for thread in self._checks():
            thread.join(5)

    @staticmethod
    def _checks():
        return [t for t in threading.enumerate() if t.name == "media-folder-check" and t.is_alive()]

    def test_a_folder_stuck_for_long_is_reported_without_holding_up_the_caller(self, tmp_path, monkeypatch, stalled):
        folder, release = stalled
        missing = {"path": str(tmp_path / "gone"), "issue": "missing"}
        servers = [{"path_mappings": [_mapping(folder), _mapping(missing["path"])]}]

        started = time.monotonic()
        assert media_mount_issues(servers) == [missing]
        monkeypatch.setattr(paths, "FOLDER_STALLED_AFTER_S", 0)  # as if the check had run for that long
        assert media_mount_issues(servers) == [{"path": folder, "issue": "not_answering"}, missing]
        assert time.monotonic() - started < 5
        assert len(self._checks()) == 1  # the second call asks the first one's check, it starts no other

        release.set()
        for thread in self._checks():
            thread.join(5)
        assert media_mount_issues(servers) == [missing]

    def test_a_folder_that_is_only_slow_is_not_reported(self, stalled):
        folder, _release = stalled

        assert media_mount_issues([{"path_mappings": [_mapping(folder)]}]) == []

    def test_a_slow_answer_counts_from_the_next_call_on(self, tmp_path, monkeypatch):
        """A share whose server is down can fail after 10 to 25 s: after the caller gave up, before the stall limit."""
        monkeypatch.setattr(paths, "_FOLDER_ANSWER_WAIT_S", 0.02)
        answers = iter(["missing", "missing", "", ""])
        gave_up = threading.Event()

        def slowly(_folder):
            gave_up.wait(10)
            return next(answers)

        monkeypatch.setattr(paths, "_folder_issue", slowly)
        folder = str(tmp_path / "share")

        seen = []
        for _ in range(4):
            gave_up.clear()
            seen.append([issue["issue"] for issue in media_mount_issues([{"path_mappings": [_mapping(folder)]}])])
            gave_up.set()
            for thread in self._checks():
                thread.join(5)

        assert seen == [[], ["missing"], ["missing"], []]

    def test_a_folder_that_does_not_answer_at_startup_is_logged_at_once(self, stalled, warnings):
        """Nothing asks again until a page is open, so the log can't wait for the longer limit."""
        from media_preview_generator.web.app import _warn_unhealthy_media_mounts

        folder, _release = stalled

        assert _warn_unhealthy_media_mounts([{"path_mappings": [_mapping(folder)]}]) == [
            {"path": folder, "issue": "not_answering"}
        ]
        (message,) = warnings
        assert folder in message
        assert "isn't answering" in message


class TestStartupMediaMountWarning:
    """The startup glue: aggregate across every server's path_mappings and
    log a WARNING per issue so a stale mount is screaming in the log the
    moment the container boots — not discovered job-by-job hours later."""

    @pytest.mark.parametrize(
        ("exists", "wording"),
        [(True, "exists but is EMPTY"), (False, "does not exist inside this container")],
        ids=["empty", "missing"],
    )
    def test_logs_one_warning_per_unhealthy_mount_across_servers(self, tmp_path, warnings, exists, wording):
        from media_preview_generator.web.app import _warn_unhealthy_media_mounts

        bad = tmp_path / "disk3"
        if exists:
            bad.mkdir()
        good = tmp_path / "disk"
        good.mkdir()
        (good / "x").write_text("hi")

        media_servers = [
            {"name": "Plex", "path_mappings": [_mapping(str(good)), _mapping(str(bad))]},
            {"name": "Emby", "path_mappings": [_mapping(str(bad))]},  # same disk
        ]

        issues = _warn_unhealthy_media_mounts(media_servers)

        assert [i["path"] for i in issues] == [str(bad)]
        (message,) = warnings
        assert str(bad) in message
        assert wording in message

    def test_no_warning_when_all_mounts_healthy(self, tmp_path, warnings):
        from media_preview_generator.web.app import _warn_unhealthy_media_mounts

        good = tmp_path / "disk"
        good.mkdir()
        (good / "TV Shows").mkdir()
        assert _warn_unhealthy_media_mounts([{"path_mappings": [_mapping(str(good))]}]) == []
        assert warnings == []
