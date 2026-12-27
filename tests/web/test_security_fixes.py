"""
Tests for CodeQL security fixes.

Validates path sanitization and information exposure prevention.
"""

from unittest.mock import patch

import pytest


class TestPathTraversalPrevention:
    """Tests for path traversal prevention in the Plex config folder check."""

    URL = "/api/settings/validate-plex-config-folder"

    def test_unauthenticated_rejects_null_byte(self, flask_app, client):
        """``setup_complete`` is unset, so the request needs no sign-in; the null byte is still refused."""
        flask_app.config["WTF_CSRF_ENABLED"] = False  # no token here; CSRF has its own tests: tests/web/test_csrf.py
        response = client.post(self.URL, json={"path": "/plex\x00evil"})

        assert response.status_code == 200
        data = response.get_json()
        assert data["exists"] is False
        assert data["error"].startswith("Invalid path")

    def test_traversal_resolved(self, client, auth_headers, tmp_path, monkeypatch):
        """Paths with .. components are resolved via realpath."""
        plex_dir = tmp_path / "plex"
        (plex_dir / "Media" / "localhost").mkdir(parents=True)
        monkeypatch.setattr("media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT", str(tmp_path))

        response = client.post(self.URL, headers=auth_headers, json={"path": str(plex_dir) + "/../plex"})

        data = response.get_json()
        assert data["valid_plex_structure"] is True
        assert data["error"] is None

    def test_outside_root_rejected(self, client, auth_headers, tmp_path, monkeypatch):
        """Paths outside the configured PLEX_DATA_ROOT are rejected."""
        allowed_root = tmp_path / "allowed"
        allowed_root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        monkeypatch.setattr("media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT", str(allowed_root))

        response = client.post(self.URL, headers=auth_headers, json={"path": str(outside)})

        data = response.get_json()
        assert data["valid_plex_structure"] is False
        assert str(allowed_root) in data["error"]


class TestInformationExposurePrevention:
    """Tests ensuring exception details are not leaked in API responses."""

    @pytest.mark.parametrize(
        ("url", "target", "exception_text", "secret", "expected"),
        [
            (
                "/api/jobs",
                "api_jobs.get_job_manager",
                "Database connection refused on port 5432",
                "5432",
                "Couldn't load jobs",
            ),
            (
                "/api/jobs/workers",
                "api_workers.current_worker_rows",
                "Internal memory error at 0xdeadbeef",
                "0xdeadbeef",
                "Couldn't load worker statuses",
            ),
            (
                "/api/jobs/stats",
                "api_jobs.get_job_manager",
                "SQLAlchemy pool overflow",
                "SQLAlchemy",
                "Couldn't load job statistics",
            ),
            (
                "/api/system/status",
                "api_system.get_job_manager",
                "nvidia-smi binary not found at /usr/bin/nvidia-smi",
                "nvidia-smi",
                "Couldn't load system status",
            ),
        ],
    )
    def test_error_answer_does_not_leak(self, client, auth_headers, url, target, exception_text, secret, expected):
        with patch(f"media_preview_generator.web.routes.{target}", side_effect=RuntimeError(exception_text)):
            response = client.get(url, headers=auth_headers)

        assert response.status_code == 500
        assert response.get_json()["error"] == expected
        assert secret not in response.get_data(as_text=True)
