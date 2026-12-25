"""Which server a job is pinned to when two servers share a library id.

Plex numbers libraries from "1" on every server, so shared ids are the normal case with more than one server.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

SHARED_FLASK_APP = "api_token"
MODULE_APP_SETTINGS = {"setup_complete": True}
MODULE_APP_AUTH_TOKEN = "test-token-12345678"


@pytest.fixture()
def app(shared_flask_app):
    return shared_flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def two_plex_servers_overlapping_ids():
    """Two enabled Plex servers, both with libraries "1" and "2"."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    entries = [
        {
            "id": "plex-kraken",
            "type": "plex",
            "name": "Plex - Kraken",
            "enabled": True,
            "url": "http://kraken:32400",
            "auth": {"token": "tok-k"},
            "libraries": [
                {"id": "1", "name": "movies", "enabled": True},
                {"id": "2", "name": "tv", "enabled": True},
            ],
        },
        {
            "id": "plex-calypso-4k",
            "type": "plex",
            "name": "Plex - Calypso - 4k",
            "enabled": True,
            "url": "http://calypso:32400",
            "auth": {"token": "tok-c"},
            "libraries": [
                {"id": "1", "name": "4k Movies", "enabled": True},
                {"id": "2", "name": "4k TV", "enabled": True},
            ],
        },
    ]
    get_settings_manager().set("media_servers", entries)
    return entries


class TestInferServerFromLibraryIdAmbiguity:
    """A library id that several enabled servers have names no server."""

    def test_ambiguous_library_id_returns_none(self, app, two_plex_servers_overlapping_ids):
        """An id on two enabled servers is ambiguous: picking either could scan the wrong one."""
        from media_preview_generator.web.job_scope import infer_server_from_library_id

        with app.app_context():
            sid, sname, stype = infer_server_from_library_id("1")

        assert sid is None, f"ambiguous id must yield None, got server_id={sid!r}"
        assert sname is None
        assert stype is None

    def test_unambiguous_library_id_still_resolves(self, app):
        """An id only one server has names that server."""
        from media_preview_generator.web.job_scope import infer_server_from_library_id
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {
                    "id": "plex-only",
                    "type": "plex",
                    "name": "Only Plex",
                    "enabled": True,
                    "libraries": [{"id": "1", "name": "Movies", "enabled": True}],
                }
            ],
        )

        with app.app_context():
            sid, _, _ = infer_server_from_library_id("1")

        assert sid == "plex-only"

    def test_cross_vendor_id_collision_also_returns_none(self, app):
        """A shared id is ambiguous across server types too."""
        from media_preview_generator.web.job_scope import infer_server_from_library_id
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "enabled": True,
                    "libraries": [{"id": "1", "name": "Movies", "enabled": True}],
                },
                {
                    "id": "jf-1",
                    "type": "jellyfin",
                    "enabled": True,
                    "libraries": [{"id": "1", "name": "Movies", "enabled": True}],
                },
            ],
        )

        with app.app_context():
            sid, _, _ = infer_server_from_library_id("1")

        assert sid is None, "cross-vendor id collision must also refuse to guess"

    def test_disabled_server_does_not_count_toward_ambiguity(self, app):
        """A disabled server doesn't make an id ambiguous."""
        from media_preview_generator.web.job_scope import infer_server_from_library_id
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "enabled": False,
                    "libraries": [{"id": "1", "name": "movies", "enabled": True}],
                },
                {
                    "id": "plex-b",
                    "type": "plex",
                    "enabled": True,
                    "libraries": [{"id": "1", "name": "4k Movies", "enabled": True}],
                },
            ],
        )

        with app.app_context():
            sid, _, _ = infer_server_from_library_id("1")

        assert sid == "plex-b", "the only enabled match must win"


class TestCreateJobExplicitServerId:
    """``POST /api/jobs`` uses the body's ``server_id``; inference is only for a body without one."""

    def _post_job(self, client, body):
        return client.post(
            "/api/jobs",
            data=json.dumps(body),
            content_type="application/json",
            headers={"X-Auth-Token": "test-token-12345678"},
        )

    def test_explicit_server_id_overrides_inference(self, client, two_plex_servers_overlapping_ids):
        """A posted ``server_id`` pins the job even when its library id is on another server too."""
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
            resp = self._post_job(
                client,
                {
                    "library_ids": ["1"],
                    "library_name": "4k Movies",
                    "server_id": "plex-calypso-4k",
                    "priority": 2,
                    "config": {},
                },
            )

        assert resp.status_code == 201, resp.get_data(as_text=True)
        mock_start.assert_called_once()
        # _start_job_async(job_id, config_overrides): ``server_id`` must survive into the job runner's overrides.
        overrides = mock_start.call_args[0][1]
        assert overrides.get("server_id") == "plex-calypso-4k", (
            f"explicit server_id MUST survive to config_overrides; got overrides={overrides!r}"
        )

    def test_no_explicit_server_id_with_ambiguous_libraries_stays_unpinned(
        self, client, two_plex_servers_overlapping_ids
    ):
        """With no ``server_id`` and an ambiguous id the job runs unpinned, for every server that owns a file."""
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
            resp = self._post_job(
                client,
                {
                    "library_ids": ["1"],
                    "library_name": "Some library",
                    "priority": 2,
                    "config": {},
                },
            )

        assert resp.status_code == 201
        mock_start.assert_called_once()
        overrides = mock_start.call_args[0][1]
        assert "server_id" not in overrides, f"ambiguous case must stay unpinned; got overrides={overrides!r}"
        assert resp.get_json()["server_id"] is None


class TestServerIdSurvivesIntoConfigServerIdFilter:
    """The ``server_id`` in the request body must reach ``Config.server_id_filter``.

    That attribute is what the multi-server dispatcher reads. These tests run
    the real job runner and capture the config handed to ``run_processing``.
    """

    @pytest.mark.parametrize(
        ("body_server_id", "expected_filter"), [("plex-calypso-4k", "plex-calypso-4k"), ("", None)]
    )
    def test_server_id_reaches_config_server_id_filter(
        self, client, tmp_path, two_plex_servers_overlapping_ids, body_server_id, expected_filter
    ):
        captured = []
        mock_config = MagicMock()
        mock_config.path_mappings = []
        mock_config.tmp_folder = str(tmp_path)
        mock_config.server_id_filter = None

        with (
            patch(
                "media_preview_generator.jobs.orchestrator.run_processing",
                side_effect=lambda config, *args, **kwargs: captured.append(config),
            ),
            patch("media_preview_generator.config.load_config", return_value=mock_config),
            patch(
                "media_preview_generator.processing.generator._verify_tmp_folder_health",
                return_value=(True, []),
            ),
            patch("media_preview_generator.utils.setup_working_directory", return_value=str(tmp_path / "work")),
            patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]),
        ):
            resp = client.post(
                "/api/jobs",
                data=json.dumps({"library_ids": ["1"], "server_id": body_server_id, "priority": 2, "config": {}}),
                content_type="application/json",
                headers={"X-Auth-Token": "test-token-12345678"},
            )

        assert resp.status_code == 201, resp.get_data(as_text=True)
        assert len(captured) == 1
        assert captured[0].server_id_filter == expected_filter
