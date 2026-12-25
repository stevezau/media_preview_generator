"""Plex loudness Setup Health says when no library or no worker can run the job."""

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.loudness_readiness import loudness_readiness_section

_CAPABILITY = "media_preview_generator.loudness.guard.loudness_capability"
_CAPACITY = "media_preview_generator.worker_groups.future_capacity"


def _cfg(library_ids=None, **block) -> ServerConfig:
    return ServerConfig(
        id="p1",
        type=ServerType.PLEX,
        name="Plex",
        enabled=True,
        url="http://plex",
        auth={},
        libraries=[Library(id="1", name="Films", remote_paths=(), enabled=True, kind="movie")],
        loudness={"enabled": True, "library_ids": library_ids, **block},
    )


def _section(config, *, ready=True, capacity=1, mode="never"):
    with (
        patch(_CAPABILITY, return_value=MagicMock(ready=ready, message="" if ready else "Wrong server")),
        patch(_CAPACITY, return_value=capacity) as future_capacity,
    ):
        section = loudness_readiness_section(MagicMock(), config, {"LoudnessAnalysisBehavior": mode})
    assert future_capacity.call_args.args[2] == "loudness"
    return section, {check["id"]: check for check in section["checks"]}


def test_every_row_passes_with_a_library_and_a_worker():
    section, rows = _section(_cfg())

    assert section["ok"] is True
    assert rows["loudness_libraries"]["ok"] is True and rows["loudness_workers"]["ok"] is True
    assert rows["loudness_workers"]["help_url"] is None


@pytest.mark.parametrize("mode", ["never", None])
def test_no_library_fails_the_section(mode):
    section, rows = _section(_cfg(library_ids=[]), mode=mode)

    row = rows["loudness_libraries"]
    assert (section["ok"], section["severity"], row["ok"]) == (False, "recommended", False)
    assert row["label"] == "No libraries are chosen"
    assert row["fix_where"] == "app"
    assert "Loudness column" in row["explanation"]


@pytest.mark.parametrize("mode", ["never", None])
def test_no_worker_fails_the_section(mode):
    section, rows = _section(_cfg(), capacity=0, mode=mode)

    row = rows["loudness_workers"]
    assert (section["ok"], row["ok"]) == (False, False)
    assert row["label"] == "No CPU workers for loudness analysis"
    assert "Turn on Plex loudness for a CPU device" in row["reason"]
    assert (row["help_url"], row["fix_where"]) == ("/settings#section-workers", "app")
    # The link is on the workers row alone, not repeated on Plex's own job row.
    assert [check["id"] for check in section["checks"] if check.get("help_url")] == ["loudness_workers"]


def test_unready_database_does_not_blame_the_libraries():
    section, rows = _section(_cfg(), ready=False)

    assert (section["ok"], section["severity"]) == (False, "critical")
    assert rows["loudness_libraries"]["ok"] is True


def test_unreadable_settings_block_gets_no_libraries_row():
    section, rows = _section(_cfg(enabled="yes"))

    assert section["ok"] is False
    assert "loudness_libraries" not in rows
