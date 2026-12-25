"""
Tests for CodeQL security fixes.

Validates path sanitization and information exposure prevention.
"""

import json
from unittest.mock import patch

import pytest


class TestIsWithinBase:
    """Tests for the _is_within_base helper function."""

    def test_exact_match(self):
        """Path equal to the base returns True."""
        from media_preview_generator.web.routes import _is_within_base

        assert _is_within_base("/plex", "/plex") is True

    def test_child_path(self, tmp_path):
        """Path inside the base returns True."""
        from media_preview_generator.web.routes import _is_within_base

        base = str(tmp_path)
        child = str(tmp_path / "subdir")
        assert _is_within_base(base, child) is True

    def test_outside_path(self, tmp_path):
        """Path outside the base returns False."""
        from media_preview_generator.web.routes import _is_within_base

        base = str(tmp_path / "allowed")
        outside = str(tmp_path / "other")
        assert _is_within_base(base, outside) is False

    def test_prefix_collision(self, tmp_path):
        """Base /plex should not match /plex2 (no trailing sep trick)."""
        from media_preview_generator.web.routes import _is_within_base

        base = str(tmp_path / "plex")
        candidate = str(tmp_path / "plex2")
        assert _is_within_base(base, candidate) is False


class TestPathTraversalPrevention:
    """Tests for path traversal prevention in validate_paths endpoint."""

    def test_validate_paths_unauthenticated_rejects_null_byte(self, flask_app, client):
        """Without auth (e.g. during setup), path with null byte is still rejected.

        The fixture leaves setup_complete unset, so @setup_or_auth_required
        lets the unauthenticated POST through. The endpoint must still
        reject null-byte paths via the validation layer (this is the
        load-bearing security check). Wrapping the assertion in
        ``if status_code == 200`` let a regression returning 401 silently
        pass — collapse to the actual expected 200.
        """
        flask_app.config["WTF_CSRF_ENABLED"] = False  # no token here; CSRF has its own tests: tests/test_csrf.py
        response = client.post(
            "/api/setup/validate-paths",
            headers={"Content-Type": "application/json"},
            data=json.dumps({"plex_config_folder": "/plex\x00evil"}),
        )
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["valid"] is False
        assert any("Invalid Plex config folder" in e for e in data["errors"]), data["errors"]

    def test_validate_paths_traversal_resolved(self, client, auth_headers, tmp_path, monkeypatch):
        """Paths with .. components are resolved via realpath."""
        plex_dir = tmp_path / "plex"
        plex_dir.mkdir()
        media_dir = plex_dir / "Media"
        media_dir.mkdir()
        localhost_dir = media_dir / "localhost"
        localhost_dir.mkdir()

        # Set PLEX_DATA_ROOT to tmp_path so the path is allowed
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )

        # Path with traversal components should be resolved
        traversal_path = str(plex_dir) + "/../plex"

        response = client.post(
            "/api/setup/validate-paths",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps({"plex_config_folder": traversal_path}),
        )
        assert response.status_code == 200
        data = json.loads(response.data)
        # Should resolve to the real path without errors about traversal
        assert data["valid"] is True, data["errors"]
        assert data["errors"] == []

    def test_validate_paths_outside_root_rejected(self, client, auth_headers, tmp_path, monkeypatch):
        """Paths outside the configured PLEX_DATA_ROOT are rejected."""
        allowed_root = tmp_path / "allowed"
        allowed_root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()

        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(allowed_root),
        )

        response = client.post(
            "/api/setup/validate-paths",
            headers={**auth_headers, "Content-Type": "application/json"},
            data=json.dumps({"plex_config_folder": str(outside)}),
        )
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["valid"] is False
        assert any("must be inside" in e for e in data["errors"])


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
                "api_jobs.get_job_manager",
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
