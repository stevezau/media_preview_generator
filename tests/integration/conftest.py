"""Pytest fixtures for the multi-server integration suite.

Loads ``servers.env`` (written by :mod:`setup_servers`) into module-level
fixtures so each test gets the live container's URL, server-id, and
admin token without re-parsing the file.

Why a separate ``tests/integration/`` directory
-----------------------------------------------

Files in this directory drive **live** Emby / Jellyfin / Plex containers
brought up by ``docker-compose.test.yml``. They are NOT mocked. They:

* Require ``./generate_test_media.sh`` to have produced ``./media/``.
* Require ``setup_servers.py`` to have written ``./servers.env`` with
  per-vendor admin tokens captured from a live boot.
* Take 5–60s each (real FFmpeg on real video, real HTTP to containers).

To keep the default ``pytest`` run fast with no Docker dependency, every
test file here is decorated with
``@pytest.mark.integration`` (file-level ``pytestmark`` or per-class).
The default ``pyproject.toml`` ``addopts`` includes
``-m "not gpu and not e2e and not integration"`` which deselects the
whole directory when nothing was asked for.

Explicit invocations:

* ``pytest -m integration --no-cov tests/integration/`` — full suite
  against the live containers (boot the stack first).
* ``pytest --no-cov tests/integration/`` — collects the whole directory but
  selects 0 (default ``-m`` filter still applies).  Confirms no ImportError.

A test skips when a server, its credentials or the media isn't there. Set
``REQUIRE_LIVE_SERVERS=1`` to make that a failure instead, so a green run
proves every server (see ``skip_or_fail``).

Note for tooling (mutmut, etc.): this directory should be excluded by
default; mutating live-container code paths is meaningless and slow.
The ``tool.pytest.ini_options.markers`` block in ``pyproject.toml``
documents the ``integration`` marker explicitly.
"""

from __future__ import annotations

import os
import shutil
import struct
from pathlib import Path
from typing import NoReturn
from unittest.mock import MagicMock

import pytest

from media_preview_generator.servers import ServerRegistry

HERE = Path(__file__).resolve().parent
SERVERS_ENV = HERE / "servers.env"

BIF_MAGIC = bytes([0x89, 0x42, 0x49, 0x46, 0x0D, 0x0A, 0x1A, 0x0A])
JPEG_SOI = bytes([0xFF, 0xD8, 0xFF])


def assert_webhook_queued(response, kind: str, canonical: str) -> None:
    """Assert a webhook was accepted, classified as ``kind`` and queued as one Job for ``canonical``.

    Webhooks only queue a Job (run later by the job runner), so the response
    cannot say anything about published output.
    """
    from media_preview_generator.web.jobs import get_job_manager

    assert response.status_code == 202, response.get_data(as_text=True)
    body = response.get_json()
    assert body["status"] == "queued", body
    assert body["kind"] == kind, body
    assert body["canonical_path"] == canonical, body
    job = get_job_manager().get_job(body["job_id"])
    assert job is not None, body
    assert job.config["webhook_paths"] == [canonical], job.config


def decode_bif_count(path: Path) -> int:
    """Return the image count from a BIF header after checking its magic."""
    raw = path.read_bytes()
    assert raw[:8] == BIF_MAGIC
    return struct.unpack("<I", raw[12:16])[0]


def decode_bif(path: Path) -> dict:
    """Validate a BIF's magic and first-frame JPEG marker; return basic metadata."""
    raw = path.read_bytes()
    assert len(raw) >= 64
    assert raw[:8] == BIF_MAGIC
    image_count = struct.unpack("<I", raw[12:16])[0]
    interval_ms = struct.unpack("<I", raw[16:20])[0]
    assert image_count > 0
    first_offset = struct.unpack("<I", raw[64 + 4 : 64 + 8])[0]
    assert raw[first_offset : first_offset + 3] == JPEG_SOI
    return {"image_count": image_count, "interval_ms": interval_ms, "size_bytes": len(raw)}


# Real FFmpeg and live servers need longer than the repo's 30 s, and reaching that limit ends the whole run
# (timeout_method = thread).
LIVE_TEST_TIMEOUT = 300


def pytest_collection_modifyitems(items) -> None:
    """Give every test in this folder ``LIVE_TEST_TIMEOUT``, unless it sets a limit of its own.

    pytest passes every collected test to this hook, so it filters by path.
    """
    for item in items:
        if item.path.is_relative_to(HERE) and item.get_closest_marker("timeout") is None:
            item.add_marker(pytest.mark.timeout(LIVE_TEST_TIMEOUT))


def _parse_env(path: Path) -> dict[str, str]:
    """Read a tiny KEY=VALUE file (no quoting) into a dict."""
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip()
    return out


def skip_or_fail(reason: str) -> NoReturn:
    """Skip the test because the live stack lacks something, or fail it when ``REQUIRE_LIVE_SERVERS=1``."""
    if os.environ.get("REQUIRE_LIVE_SERVERS") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


def server_credentials(servers_env: dict[str, str], server: str, *names: str) -> dict[str, str]:
    """The ``<server>_<name>`` keys of ``servers.env``; without any of them the server wasn't set up."""
    keys = [f"{server}_{name}" for name in names]
    missing = [key for key in keys if not servers_env.get(key)]
    if missing:
        skip_or_fail(f"{server} was not set up: {', '.join(missing)} missing from {SERVERS_ENV.name}")
    return {key: servers_env[key] for key in keys}


@pytest.fixture(scope="session")
def servers_env() -> dict[str, str]:
    """All keys from ``tests/integration/servers.env``."""
    if not SERVERS_ENV.exists():
        skip_or_fail(f"{SERVERS_ENV} not found — run ./tests/integration/up.sh first")
    return _parse_env(SERVERS_ENV)


@pytest.fixture(scope="session")
def emby_credentials(servers_env: dict[str, str]) -> dict[str, str]:
    return server_credentials(servers_env, "EMBY", "URL", "SERVER_ID", "ACCESS_TOKEN", "USER_ID")


@pytest.fixture(scope="session")
def plex_credentials(servers_env: dict[str, str]) -> dict[str, str]:
    return server_credentials(servers_env, "PLEX", "URL", "SERVER_ID", "ACCESS_TOKEN")


@pytest.fixture(scope="session")
def jellyfin_credentials(servers_env: dict[str, str]) -> dict[str, str]:
    return server_credentials(servers_env, "JELLYFIN", "URL", "SERVER_ID", "ACCESS_TOKEN")


@pytest.fixture(scope="session")
def jellyfin_config_dir(servers_env: dict[str, str]) -> str:
    """Host path of Jellyfin's ProgramDataPath (off-media jellyfin_config_folder).

    Written by setup_servers.py as ``JELLYFIN_CONFIG_DIR`` (the bind-mount's
    ``data/`` subdir). The off-media test writes trickplay into its
    ``data/trickplay/`` and reads the plugin-installed Jellyfin from it, so the
    dir must exist and be writable by this process."""
    path = server_credentials(servers_env, "JELLYFIN", "CONFIG_DIR")["JELLYFIN_CONFIG_DIR"]
    if not (os.path.isdir(path) and os.access(path, os.W_OK)):
        skip_or_fail(f"Jellyfin config dir not writable by this process: {path}")
    return path


@pytest.fixture
def media_root() -> Path:
    """Local path to the synthetic test fixtures (mounted into containers)."""
    media_dir = HERE / "media"
    if not media_dir.exists():
        skip_or_fail(f"{media_dir} missing — run ./tests/integration/generate_test_media.sh")
    return media_dir


def cleanup_outputs(media_root: Path, plex_config_folder: str | None = None) -> None:
    """Remove every preview output the app writes, so one test never sees another's files.

    Emby sidecars (``<name>-320-5.bif`` and its ``.bif.meta``), Jellyfin ``<name>.trickplay`` folders and,
    when given, Plex's ``Media/localhost`` bundle tree under the Plex config folder.
    """
    for path in media_root.rglob("*-320-5.bif*"):
        path.unlink(missing_ok=True)
    for path in media_root.rglob("*.trickplay"):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
    if plex_config_folder:
        shutil.rmtree(Path(plex_config_folder) / "Media", ignore_errors=True)


@pytest.fixture(autouse=True)
def _clean_outputs():
    """Clean the fixture media's outputs before and after every test in this directory."""
    media_dir = HERE / "media"
    if media_dir.exists():
        cleanup_outputs(media_dir)
    yield
    if media_dir.exists():
        cleanup_outputs(media_dir)


@pytest.fixture(autouse=True)
def _reset_singletons():
    """Reset the frame-cache and webhook de-duplication state between tests in this directory.

    Without the webhook reset, a second test posting the same file within the
    dedup window is silently dropped as a duplicate of the first.
    """
    from media_preview_generator.processing.frame_cache import reset_frame_cache
    from media_preview_generator.web.webhooks import reset_webhook_debounce

    reset_frame_cache()
    reset_webhook_debounce()
    yield
    reset_frame_cache()
    reset_webhook_debounce()


@pytest.fixture
def live_config(tmp_path: Path) -> MagicMock:
    """Config-shaped MagicMock for the live-stack tests: no Plex, CPU-only FFmpeg.

    Config is a frozen dataclass at runtime and the pipeline reads only a few
    attributes, so a MagicMock with explicit values avoids building the full
    schema while still hitting real FFmpeg. Tests that need Plex or a plex
    config folder override the relevant attributes in their own fixture.
    """
    config = MagicMock()
    config.plex_url = ""
    config.plex_token = ""
    config.plex_timeout = 60
    config.plex_libraries = []
    config.plex_config_folder = ""
    config.plex_local_videos_path_mapping = ""
    config.plex_videos_path_mapping = ""
    config.path_mappings = []
    config.plex_bif_frame_interval = 5
    config.thumbnail_quality = 4
    config.regenerate_thumbnails = False
    config.gpu_threads = 0
    config.cpu_threads = 2
    config.gpu_config = []
    config.tmp_folder = str(tmp_path / "tmp")
    config.working_tmp_folder = str(tmp_path / "tmp")
    Path(config.working_tmp_folder).mkdir(parents=True, exist_ok=True)
    config.tmp_folder_created_by_us = False
    config.ffmpeg_path = "/usr/bin/ffmpeg"
    config.ffmpeg_threads = 2
    config.tonemap_algorithm = "hable"
    config.log_level = "INFO"
    config.worker_pool_timeout = 60
    config.plex_library_ids = None
    config.plex_verify_ssl = True
    return config


def _media_servers_payload(emby_credentials: dict[str, str], canonical_root: str) -> list[dict]:
    """Build a media_servers settings entry for the live Emby container."""
    return [
        {
            "id": "emby-int-1",
            "type": "emby",
            "name": "Test Emby",
            "enabled": True,
            "url": emby_credentials["EMBY_URL"],
            "auth": {
                "method": "password",
                "access_token": emby_credentials["EMBY_ACCESS_TOKEN"],
                "user_id": emby_credentials["EMBY_USER_ID"],
            },
            "server_identity": emby_credentials["EMBY_SERVER_ID"],
            "libraries": [
                {
                    "id": "movies",
                    "name": "Movies",
                    "remote_paths": ["/em-media/Movies"],
                    "enabled": True,
                }
            ],
            "path_mappings": [
                {"remote_prefix": "/em-media", "local_prefix": canonical_root},
            ],
            "output": {"adapter": "emby_sidecar", "width": 320, "frame_interval": 10},
        }
    ]


@pytest.fixture
def live_registry(emby_credentials, media_root):
    """A :class:`ServerRegistry` wired up to the live Emby container.

    The local mount point matches the docker-compose volume mount
    (``./media`` on the host → ``/em-media`` in the Emby container).
    The path mapping translates them into the same canonical path.
    """
    raw_servers = _media_servers_payload(emby_credentials, str(media_root))
    return ServerRegistry.from_settings(raw_servers)


@pytest.fixture
def jf_registry(jellyfin_credentials, media_root):
    raw_servers = [
        {
            "id": "jf-int-1",
            "type": "jellyfin",
            "name": "Test Jellyfin",
            "enabled": True,
            "url": jellyfin_credentials["JELLYFIN_URL"],
            "auth": {
                "method": "api_key",
                "api_key": jellyfin_credentials["JELLYFIN_ACCESS_TOKEN"],
            },
            "server_identity": jellyfin_credentials["JELLYFIN_SERVER_ID"],
            "libraries": [
                {
                    "id": "movies",
                    "name": "Movies",
                    "remote_paths": ["/jf-media/Movies"],
                    "enabled": True,
                }
            ],
            "path_mappings": [{"remote_prefix": "/jf-media", "local_prefix": str(media_root)}],
            "output": {"adapter": "jellyfin_trickplay", "width": 320, "frame_interval": 5},
        }
    ]
    return ServerRegistry.from_settings(raw_servers)


@pytest.fixture
def plex_legacy_config(live_config, plex_credentials, tmp_path):
    live_config.plex_url = plex_credentials["PLEX_URL"]
    live_config.plex_token = plex_credentials["PLEX_ACCESS_TOKEN"]
    live_config.plex_libraries = ["Movies"]
    live_config.plex_config_folder = str(tmp_path / "plex_config")
    Path(live_config.plex_config_folder).mkdir(parents=True, exist_ok=True)
    return live_config


@pytest.fixture
def plex_registry(plex_credentials, plex_legacy_config, media_root):
    """Registry with the live Plex container as the only entry."""
    raw_servers = [
        {
            "id": "plex-int-1",
            "type": "plex",
            "name": "Test Plex",
            "enabled": True,
            "url": plex_credentials["PLEX_URL"],
            "auth": {"method": "token", "token": plex_credentials["PLEX_ACCESS_TOKEN"]},
            "server_identity": plex_credentials["PLEX_SERVER_ID"],
            "libraries": [
                {
                    "id": "1",
                    "name": "Movies",
                    "remote_paths": ["/media/Movies"],
                    "enabled": True,
                }
            ],
            "path_mappings": [{"remote_prefix": "/media", "local_prefix": str(media_root)}],
            "output": {
                "adapter": "plex_bundle",
                "plex_config_folder": str(plex_legacy_config.plex_config_folder),
                "frame_interval": 5,
            },
        }
    ]
    return ServerRegistry.from_settings(raw_servers)
