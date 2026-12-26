"""Settings managers, GPUs and schedules shared by the upgrade tests."""

import pytest


@pytest.fixture
def settings_manager(tmp_path, monkeypatch):
    """Create a SettingsManager with clean environment."""
    from media_preview_generator.web.settings_manager import SettingsManager

    monkeypatch.delenv("GPU_THREADS", raising=False)
    monkeypatch.delenv("GPU_SELECTION", raising=False)
    monkeypatch.delenv("FFMPEG_THREADS", raising=False)
    monkeypatch.delenv("PLEX_URL", raising=False)
    monkeypatch.delenv("PLEX_TOKEN", raising=False)
    monkeypatch.delenv("PLEX_LIBRARIES", raising=False)
    monkeypatch.delenv("PLEX_VIDEOS_PATH_MAPPING", raising=False)
    monkeypatch.delenv("PLEX_LOCAL_VIDEOS_PATH_MAPPING", raising=False)
    return SettingsManager(config_dir=str(tmp_path))


@pytest.fixture
def warnings_logged():
    """Messages logged at WARNING or above while the test runs."""
    from loguru import logger

    messages: list[str] = []
    handler_id = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    yield messages
    logger.remove(handler_id)


def _plex_entry(server_id: str, name: str, agent: dict | None, server_type: str = "plex") -> dict:
    entry: dict = {"id": server_id, "type": server_type, "name": name, "enabled": True, "url": "http://p:32400"}
    if agent is not None:
        entry["markers"] = {
            "enabled": True,
            "library_ids": None,
            "plex": {"db_write_confirmed_at": "2026-01-01", "on_plex_redetect": "restore", "agent": agent},
        }
    return entry
