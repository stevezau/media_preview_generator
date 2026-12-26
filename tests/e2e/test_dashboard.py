"""E2E tests for the dashboard (/) page.

Coverage:

* Empty state when no media servers configured.
* Group hardware, configured capacity, and Settings links remain visible.
* Dashboard group headers are read-only; configuration lives in Settings.
* Update-available badge appears when /api/system/version reports newer.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import Page, expect

from ._mocks import (
    _fulfill_json,
    mock_dashboard_defaults,
    mock_media_servers_status,
    mock_version_with_update,
    mock_worker_groups,
)


@pytest.fixture
def dashboard_page(authed_page: Page, app_url: str) -> Page:
    mock_dashboard_defaults(authed_page)
    mock_worker_groups(authed_page)
    authed_page.goto(f"{app_url}/")
    authed_page.wait_for_load_state("domcontentloaded")
    return authed_page


@pytest.mark.e2e
class TestDashboardEmptyState:
    def test_empty_state_banner_visible_when_no_servers(self, dashboard_page: Page) -> None:
        # The empty-state banner is gated by the dashboard JS that calls
        # /api/system/media-servers. With our mocked empty list it should
        # render.
        expect(dashboard_page.locator("text=No servers yet")).to_be_visible(timeout=3000)

    def test_empty_state_cta_links_to_servers(self, dashboard_page: Page) -> None:
        cta = dashboard_page.locator('a[href="/servers"]:has-text("Add server")')
        expect(cta).to_be_visible()


@pytest.mark.e2e
class TestDashboardWithServers:
    def test_media_servers_status_renders_per_server(self, authed_page: Page, app_url: str) -> None:
        mock_dashboard_defaults(authed_page)
        mock_media_servers_status(
            authed_page,
            servers=[
                {
                    "id": "plex-1",
                    "name": "Home Plex",
                    "type": "plex",
                    "enabled": True,
                    "status": "connected",
                    "url": "http://plex.local:32400",
                },
                {
                    "id": "emby-1",
                    "name": "My Emby",
                    "type": "emby",
                    "enabled": True,
                    "status": "connected",
                    "url": "http://emby.local:8096",
                },
            ],
        )
        authed_page.goto(f"{app_url}/")
        authed_page.wait_for_load_state("domcontentloaded")
        # Each server's name should appear in the status block.
        expect(authed_page.locator("#mediaServersStatus")).to_contain_text("Home Plex", timeout=3000)
        expect(authed_page.locator("#mediaServersStatus")).to_contain_text("My Emby")


@pytest.mark.e2e
class TestDashboardReconnect:
    def test_the_pause_button_reflects_a_pause_made_while_disconnected(self, authed_page: Page, app_url: str) -> None:
        mock_dashboard_defaults(authed_page)
        state = {"paused": False, "reasons": []}
        authed_page.route("**/api/processing/state", lambda r: _fulfill_json(r, state))
        authed_page.goto(f"{app_url}/")
        header = authed_page.locator("#globalPauseResumeQueue")
        expect(header).to_contain_text("Pause")
        authed_page.wait_for_function("() => socket && socket.connected")

        state["paused"] = True
        authed_page.evaluate("() => socket.io.engine.close()")

        expect(header).to_contain_text("Resume")


@pytest.mark.e2e
class TestDashboardWorkerGroups:
    def test_groups_show_detected_hardware(self, dashboard_page: Page) -> None:
        expect(dashboard_page.locator("#workerGroupDashboard")).to_contain_text("GPU 0")

    def test_pause_button_sits_in_workers_header_and_flips_to_resume(self, authed_page: Page, app_url: str) -> None:
        mock_dashboard_defaults(authed_page)
        mock_worker_groups(authed_page)
        authed_page.route(
            "**/api/jobs/workers",
            lambda route: _fulfill_json(
                route,
                {
                    "workers": [
                        {
                            "worker_id": 1,
                            "slot_number": 1,
                            "worker_type": "CPU",
                            "worker_name": "CPU workers 1",
                            "group_id": "cpu",
                            "group_name": "CPU workers",
                            "status": "processing",
                            "progress_percent": 10,
                            "current_title": "Movie",
                        }
                    ]
                },
            ),
        )
        authed_page.goto(app_url + "/")
        header = authed_page.locator("#dashboard-workers .card-header")
        pause = header.get_by_role("button", name="Pause all processing, including current files", exact=True)
        expect(pause).to_have_text("Pause")
        expect(header.get_by_role("link", name="Manage groups")).to_have_attribute("href", "/settings#section-workers")
        expect(authed_page.get_by_role("link", name="Manage groups")).to_have_count(1)
        authed_page.route("**/api/processing/pause", lambda route: _fulfill_json(route, {"paused": True}))
        pause.click()
        expect(header.get_by_role("button", name="Resume all processing", exact=True)).to_have_text("Resume")
        expect(header.get_by_text("Paused", exact=True)).to_be_visible()


@pytest.mark.e2e
class TestDashboardVersion:
    def test_update_available_badge_shown_when_newer(self, authed_page: Page, app_url: str) -> None:
        mock_dashboard_defaults(authed_page)
        mock_version_with_update(authed_page)
        authed_page.goto(f"{app_url}/")
        authed_page.wait_for_load_state("domcontentloaded")
        badge = authed_page.locator("#dashboardUpdateBadge")
        expect(badge).to_be_visible(timeout=3000)
        expect(badge).to_contain_text("Update 2.0.0")


@pytest.mark.e2e
class TestActiveJobWaitingToRetry:
    def test_preview_job_waiting_to_retry_shows_its_attempt_and_countdown(
        self, authed_page: Page, app_url: str
    ) -> None:
        """Regression: the retry-waiting card read undefined retryAttempt/maxRetries, so the render threw and the
        Active Jobs card never appeared."""
        mock_dashboard_defaults(authed_page)
        eta = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        job = {
            "id": "abcdef01-0000-4000-8000-000000000001",
            "status": "running",
            "created_at": "2026-09-14T01:00:00+00:00",
            "started_at": "2026-09-14T01:00:01+00:00",
            "completed_at": None,
            "library_name": "Retry: Show S01E01.mkv",
            "server_id": "jf-1",
            "server_name": "Home Jellyfin",
            "server_type": "jellyfin",
            "publishers": [],
            "progress": {
                "percent": 0.0,
                "current_item": "",
                "total_items": 1,
                "processed_items": 0,
                "workers": [],
                "outcome": None,
                "retry_eta": eta,
                "retry_wait_total": 300,
            },
            "error": None,
            "config": {"is_retry_chain": True, "retry_attempt": 2, "max_retries": 5},
            "paused": False,
            "priority": 2,
            "parent_schedule_id": "",
            "kind": "previews",
        }
        authed_page.route(
            "**/api/jobs?**", lambda r: _fulfill_json(r, {"jobs": [job], "total": 1, "page": 1, "pages": 1})
        )
        authed_page.goto(f"{app_url}/")
        authed_page.wait_for_load_state("domcontentloaded")

        row = authed_page.locator(f"#job-row-{job['id']}")
        expect(row).to_be_visible(timeout=5000)
        expect(row).to_contain_text("Retry starting in 5 min")
        expect(row.locator(".job-kind-badge")).to_have_text("Previews")
        expect(authed_page.locator(".jobs-table thead th:nth-child(3)")).to_have_text("Job")
        row.get_by_role("button", name="Job details", exact=True).click()
        detail = authed_page.locator(f"#job-detail-{job['id']}")
        expect(detail).to_be_visible()
        expect(detail).to_contain_text("Started")


@pytest.mark.e2e
class TestExpiredSession:
    def test_a_write_answered_401_goes_to_the_sign_in_page(self, dashboard_page: Page, app_url: str) -> None:
        dashboard_page.route("**/api/probe-write", lambda route: route.fulfill(status=401, json={"error": "expired"}))
        dashboard_page.goto(f"{app_url}/", wait_until="load")
        with dashboard_page.expect_request(lambda request: request.url.endswith("/login")):
            dashboard_page.evaluate("() => { apiPost('/api/probe-write').catch(() => {}); }")
