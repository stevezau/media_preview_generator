"""The Flask app, client, jobs and Plex folders shared by the route tests."""

import pytest


@pytest.fixture()
def app(shared_flask_app):
    """The module's Flask app with a known access token and setup complete."""
    return shared_flask_app


@pytest.fixture()
def client(app):
    """Flask test client."""
    return app.test_client()


def _api_headers(token: str = "test-token-12345678") -> dict:
    """Return headers for Bearer-token-authenticated API calls."""
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


@pytest.fixture()
def make_job(app):
    """A job that exists without going through ``POST /api/jobs``, optionally already running."""

    def make(*, started=False, **kwargs):
        from media_preview_generator.web.jobs import get_job_manager

        job = get_job_manager().create_job(**kwargs)
        if started:
            get_job_manager().start_job(job.id)
        return job

    return make
