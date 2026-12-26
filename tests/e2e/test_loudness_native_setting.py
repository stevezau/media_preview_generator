"""Native loudness control through real Flask routes; only the remote Plex API is faked."""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree.ElementTree import Element

import pytest
from playwright.sync_api import Page, expect

from media_preview_generator.servers.plex import PlexServer
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.e2e._helpers import expect_server_dialog
from tests.helpers.plex_puts import record_pref_writes
from tests.loudness.guard_fixtures import guarded_fixture  # noqa: F401
from tests.markers.fakes import plex_server_entry

from ._helpers import expect_modal_shown, serve_flask, sign_in, watch_modal_shown

pytestmark = pytest.mark.e2e


@pytest.fixture
def native_server(served_app, signed_in_client, guarded, monkeypatch):
    """Real local WAL schema/identity gates and HTTP routes, with remote prefs kept in memory."""
    db, guarded_cfg, remote = guarded
    state = SimpleNamespace(mode="scheduled", puts=[], prefs={}, cfg=plex_server_entry(enabled=False), db=db)
    state.cfg.update(
        name="Plex loudness lab",
        output=guarded_cfg.output,
        loudness={"enabled": True, "library_ids": ["1"]},
    )
    remote.library.sections.return_value = []
    # Simulate Plex holding its own WAL database open in another process.
    holder = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-c",
            "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN'); "
            "c.execute('SELECT * FROM media_streams').fetchall(); print('ready'); sys.stdin.read()",
            db._path(),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout.readline().strip() == "ready"

    def query(path, **kwargs):
        if path in ("/identity", "/"):
            return Element("MediaContainer", machineIdentifier="plex-a", version="1.43.4.12345-abc123")
        raise AssertionError(f"unexpected Plex query {path}")

    def put(path):
        assert path == "/:/prefs?LoudnessAnalysisBehavior=never"
        state.puts.append(path)
        state.mode = "never"

    remote.query.side_effect = query
    record_pref_writes(monkeypatch).side_effect = put
    monkeypatch.setattr(PlexServer, "connect", lambda self: remote)

    def get(url, **kwargs):
        prefs = {key: value for key, _, value, _, _ in PlexServer._PLEX_RECOMMENDED_PREFS}
        prefs.update(state.prefs)
        prefs["LoudnessAnalysisBehavior"] = state.mode
        container = {
            "machineIdentifier": "plex-a",
            "friendlyName": "Plex loudness lab",
            "version": "1.43.4.12345-abc123",
            "Setting": [{"id": key, "value": value} for key, value in prefs.items()],
        }
        return Mock(raise_for_status=Mock(), json=lambda: {"MediaContainer": container})

    monkeypatch.setattr("media_preview_generator.servers.plex_connection.requests.get", get)
    get_settings_manager().set("media_servers", [state.cfg])
    try:
        with serve_flask(served_app) as url:
            state.url = url
            state.sign_in = lambda page: sign_in(page, served_app, signed_in_client, url)
            yield state
    finally:
        holder.communicate(timeout=5)


def _open(page: Page, native_server):
    native_server.sign_in(page)
    page.goto(f"{native_server.url}/servers")
    page.locator(".edit-server-btn[data-id='plex-1']").click()
    expect_server_dialog(page)
    page.locator('#editServerModal [data-bs-target="#edit-tab-health"]').click()
    expect(page.locator("#edit-tab-health")).to_have_css("opacity", "1")
    body = page.locator("#editReadinessBody")
    expect(body).to_contain_text("Plex also analyses loudness")
    body.locator("details").evaluate_all("els => els.forEach(el => { el.open = true; })")
    return body


@pytest.mark.parametrize("mode,description", [("scheduled", "As a scheduled task"), ("asap", "when media is added")])
def test_native_schedule_is_recommended_off(page: Page, native_server, mode, description):
    native_server.mode = mode
    body = _open(page, native_server)
    row = body.locator("details[data-tier='recommended'] .rd-row", has_text="Plex also analyses loudness").first
    expect(row).to_contain_text(description)
    expect(row).to_contain_text("Recommended")
    expect(row).to_contain_text("repeating this app's work")
    expect(row).not_to_contain_text("override")
    expect(row.get_by_role("button", name="Set to Never", exact=True)).to_be_visible()
    expect(page.locator("#editReadinessBadge")).to_have_text("Recommended")
    assert native_server.puts == []


def test_cancel_preserves_native_schedule_then_confirm_writes_and_refreshes(page: Page, native_server):
    body = _open(page, native_server)
    action = body.get_by_role("button", name="Set to Never", exact=True)
    watch_modal_shown(page, "readinessConfirmModal")
    action.click()
    modal = page.locator("#readinessConfirmModal")
    for text in ("music", "unselected", "Existing measurements"):
        expect(modal).to_contain_text(text)
    expect_modal_shown(page, "readinessConfirmModal")
    modal.get_by_role("button", name="Cancel", exact=True).click()
    expect(modal).to_be_hidden()
    assert native_server.puts == [] and native_server.mode == "scheduled"
    action.click()
    modal.get_by_role("button", name="Confirm", exact=True).click()
    expect(page.locator(".toast", has_text="Applied")).to_contain_text("Set to Never: done.")
    expect(body.locator(".readiness-currently", has_text="Never")).to_be_visible()
    expect(body.get_by_role("button", name="Set to Never", exact=True)).to_have_count(0)
    assert native_server.puts == ["/:/prefs?LoudnessAnalysisBehavior=never"]
    assert get_settings_manager().get("media_servers")[0]["loudness"] == {
        "enabled": True,
        "library_ids": ["1"],
    }


def test_writer_becoming_unready_after_dialog_open_reports_failure_without_put(page: Page, native_server):
    body = _open(page, native_server)
    body.get_by_role("button", name="Set to Never", exact=True).click()
    (native_server.db.folder / "Preferences.xml").unlink()
    page.locator("#readinessConfirmSubmit").click()
    error = page.locator(".toast", has_text="Couldn't apply the change")
    expect(error).to_be_visible()
    expect(error).to_contain_text("Cannot prove")
    expect(body.get_by_role("button", name="Set to Never", exact=True)).to_be_enabled()
    assert native_server.puts == [] and native_server.mode == "scheduled"


@pytest.mark.parametrize("blocked", ["empty-selection", "unready-writer"])
def test_native_setting_remains_visible_when_mutation_is_unavailable(page: Page, native_server, blocked):
    if blocked == "empty-selection":
        native_server.cfg["loudness"]["library_ids"] = []
        get_settings_manager().set("media_servers", [native_server.cfg])
    else:
        (native_server.db.folder / "Preferences.xml").unlink()
    body = _open(page, native_server)
    expect(body).to_contain_text("As a scheduled task")
    expect(body.get_by_role("button", name="Set to Never", exact=True)).to_have_count(0)
    assert native_server.puts == []


def test_bulk_fix_plan_excludes_server_wide_native_loudness_action(page: Page, native_server):
    native_server.prefs["FSEventLibraryUpdatesEnabled"] = False
    _open(page, native_server)
    page.locator("#editReadinessFixAllBtn").click()
    plan = page.locator("#readinessFixPlanList")
    expect(plan.locator("li")).not_to_have_count(0)
    expect(plan).not_to_contain_text("loudness")
    expect(plan).not_to_contain_text("Never")
    assert native_server.puts == []


@pytest.mark.parametrize("width,theme", [(1440, "dark"), (390, "light")])
def test_native_setting_and_warning_fit_desktop_and_mobile(page: Page, native_server, width, theme):
    page.set_viewport_size({"width": width, "height": 1000})
    body = _open(page, native_server)
    page.evaluate("theme => document.documentElement.dataset.bsTheme = theme", theme)
    action = body.get_by_role("button", name="Set to Never", exact=True)
    action.scroll_into_view_if_needed()
    expect(action).to_be_in_viewport()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    watch_modal_shown(page, "readinessConfirmModal")
    action.click()
    modal = page.locator("#readinessConfirmModal")
    expect_modal_shown(page, "readinessConfirmModal")
    expect(modal.get_by_role("button", name="Confirm", exact=True)).to_be_in_viewport()
    expect(modal).to_contain_text("unselected movie and TV libraries")
    assert modal.locator(".modal-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    modal.get_by_role("button", name="Cancel", exact=True).click()
    assert native_server.puts == []


def test_no_cpu_loudness_group_keeps_native_schedule_and_links_to_workers(page: Page, native_server):
    get_settings_manager().update_worker_groups([])
    body = _open(page, native_server)
    expect(body).to_contain_text("As a scheduled task")
    expect(body.get_by_role("button", name="Set to Never", exact=True)).to_have_count(0)
    # The link is on the workers row; voice activity's own workers row has one of the same name.
    row = body.locator("details[data-tier='recommended'] .rd-row", has_text="No CPU workers for loudness analysis")
    link = row.get_by_role("link", name="Configure CPU workers", exact=True)
    expect(link).to_have_attribute("href", "/settings#section-workers")
    assert native_server.puts == []


def test_cpu_capacity_removed_after_confirmation_open_is_rechecked(page: Page, native_server):
    body = _open(page, native_server)
    watch_modal_shown(page, "readinessConfirmModal")
    body.get_by_role("button", name="Set to Never", exact=True).click()
    expect_modal_shown(page, "readinessConfirmModal")
    get_settings_manager().update_worker_groups([])
    page.locator("#readinessConfirmSubmit").click()
    expect(page.locator(".toast", has_text="Couldn't apply the change")).to_contain_text("CPU")
    assert native_server.puts == [] and native_server.mode == "scheduled"
