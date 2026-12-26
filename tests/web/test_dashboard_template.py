"""Dashboard markup contract: where controls live after the redesign, and the IDs the scripts select."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.helpers.sign_in import sign_in

SHARED_FLASK_APP = "signed_in"


@pytest.fixture(scope="module")
def dashboard_html(module_flask_app) -> str:
    """Render the dashboard once: every test reads the same page."""
    client = module_flask_app[0].test_client()
    sign_in(client)
    response = client.get("/")
    assert response.status_code == 200
    return response.get_data(as_text=True)


def _section(html: str, start_id: str, end_id: str) -> str:
    start = html.index(f'id="{start_id}"')
    end = html.index(f'id="{end_id}"', start)
    return html[start:end]


class TestDashboardPlacement:
    def test_manage_groups_link_appears_once_inside_workers_header_when_page_renders(self, dashboard_html):
        assert dashboard_html.count(">Manage groups<") == 1
        workers = _section(dashboard_html, "dashboard-workers", "dashboard-all-jobs")
        assert 'href="/settings#section-workers"' in workers
        assert ">Manage groups<" in workers

    def test_quick_actions_has_four_tiles_and_no_libraries_tile_when_page_renders(self, dashboard_html):
        quick = _section(dashboard_html, "quickActionsTitle", "jobStatsTitle")
        assert 'id="quickRunNextSchedule"' in quick
        for href in ('href="/inspector"', 'href="/webhook-activity"', 'href="/logs"'):
            assert href in quick
        assert quick.count("dash-tile-link") == 4
        assert 'id="quickWebhookPending"' in quick
        assert "libraries on" not in quick
        assert "Counting libraries" not in dashboard_html

    def test_pause_control_mounts_in_workers_header_not_in_queue_when_page_renders(self, dashboard_html):
        assert dashboard_html.count('id="globalPauseResumeQueue"') == 1
        workers = _section(dashboard_html, "dashboard-workers", "dashboard-all-jobs")
        assert 'id="globalPauseResumeQueue"' in workers

    def test_system_card_mounts_group_steppers_and_has_no_manage_link_when_page_renders(self, dashboard_html):
        system = _section(dashboard_html, "systemCardTitle", "quickActionsTitle")
        assert 'id="systemWorkerGroups"' in system
        assert "Manage" not in system
        assert "System &amp; Workers" not in dashboard_html

    @pytest.mark.parametrize(
        "element_id",
        [
            "systemStatus",
            "mediaServersStatus",
            "dashboardVersion",
            "dashboardUpdateBadge",
            "statPending",
            "statRunning",
            "statCompleted",
            "statFailed",
            "statCancelled",
            "statTotal",
            "scheduleTeaserBody",
            "workerStatusContainer",
            "workerGroupDashboard",
            "workersHeaderCount",
            "pendingWebhooksChip",
            "jobSearch",
            "jobServerFilter",
            "jobLibraryFilter",
            "jobKindFilter",
            "jobStatusFilter",
            "jobQueue",
            "jobPerPageSelect",
            "jobPaginationInfo",
            "jobPaginationControls",
            "clearCompleted",
            "clearFailed",
            "clearCancelled",
        ],
    )
    def test_script_hook_ids_stay_present_when_page_renders(self, dashboard_html, element_id):
        assert len(re.findall(rf'id="{element_id}"', dashboard_html)) == 1

    def test_status_tabs_cover_every_status_the_clear_menu_and_stats_report_when_page_renders(self, dashboard_html):
        tabs = _section(dashboard_html, "jobStatusTabs", "jobSearch")
        statuses = re.findall(r'data-status="([a-z_]*)"', tabs)
        assert statuses == ["active", "running", "pending", "completed", "failed", "cancelled", "chapter_warnings", ""]


def test_the_files_filter_names_each_outcome_as_its_badge_does(dashboard_html):
    app_js = (Path(__file__).parents[2] / "media_preview_generator/web/static/js/app.js").read_text(encoding="utf-8")
    meta = app_js[app_js.index("const STATUS_META = {") :]
    badges = dict(re.findall(r"^ +(\w+): +\{[^\n]*?label: '((?:[^'\\]|\\.)*)'", meta[: meta.index("\n};")], re.M))
    options = dict(
        re.findall(
            r'<option value="(\w+)"[^>]*>([^<]+)</option>',
            _section(dashboard_html, "fileOutcomeFilter", "fileResultsSearch"),
        )
    )

    assert options
    assert {value: text.replace("&amp;", "&") for value, text in options.items()} == {
        value: badges[value] for value in options
    }
