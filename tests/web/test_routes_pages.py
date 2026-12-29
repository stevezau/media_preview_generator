"""The web pages: what each renders and who may open it."""

# ruff: noqa: F811 - imported fixtures

import json
import os
from unittest.mock import patch

import pytest

from media_preview_generator.web.app import create_app
from tests.helpers.routes_app import (
    _api_headers,
    app,  # noqa: F401 - fixtures
    client,  # noqa: F401 - fixtures
)
from tests.helpers.sign_in import sign_in

SHARED_FLASK_APP = True


MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}


MODULE_APP_SETTINGS = {"setup_complete": True}


MODULE_APP_AUTH_TOKEN = "test-token-12345678"


# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


class TestPageRoutes:
    """Test HTML page routes."""

    def test_index_redirects_to_login_when_unauthenticated(self, client):
        resp = client.get("/", follow_redirects=False)
        # @login_required uses Flask's default redirect (302). A 308 here would
        # mean the route became a permanent redirect, which is a UX regression.
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_login_page_renders(self, client):
        resp = client.get("/login")
        assert resp.status_code == 200
        # Check the form itself: an error page also says "login" and "token".
        body = resp.data
        assert b'name="token"' in body, "login form must include the token input"
        assert b'type="password"' in body, "token input must be type=password"
        assert b'method="POST"' in body, "login form must POST"

    def test_settings_requires_auth(self, client):
        resp = client.get("/settings", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_settings_uses_group_editor_and_api_capacity_limits(self, authed_client):
        resp = authed_client.get("/settings")
        assert resp.status_code == 200
        assert b'id="workerGroupSettings"' in resp.data
        assert b"worker_groups.js" in resp.data
        assert b'id="cpuThreads"' not in resp.data
        # The shared editor consumes API limits; it has no independent legacy count input.
        with patch("media_preview_generator.web.routes.api_worker_groups.MAX_CPU_WORKERS", 7):
            snapshot = authed_client.get("/api/worker-groups")
        assert snapshot.status_code == 200
        assert snapshot.get_json()["limits"]["cpu"] == 7

    def test_settings_lists_each_routing_rule_with_its_own_switch(self, authed_client, monkeypatch):
        """A rule added to the registry shows on the page with no edit to the template."""
        from media_preview_generator.jobs import routing

        extra = routing.Rule(
            "av1", "AV1 files on GPUs", "Labels AV1 files as needing a GPU.", routing.NEEDS, False, None
        )
        monkeypatch.setattr(routing, "RULES", (*routing.RULES, extra))

        body = authed_client.get("/settings").data.decode()

        assert 'id="routing-rules"' in body
        for rule in routing.RULES:
            assert f'data-routing-rule="{rule.id}"' in body
            assert rule.title in body and rule.description in body

    def test_settings_accessible_when_authenticated(self, authed_client):
        resp = authed_client.get("/settings")
        assert resp.status_code == 200
        # Pin stable settings-page markers — substring "setting" is too
        # permissive (any error page mentioning the word "setting"
        # passes). The sidebar nav anchors are the load-bearing structure
        # the page is built around.
        body = resp.data
        assert b'id="settings-sidebar"' in body, "settings page must include the sidebar nav"
        assert b'id="section-processing"' in body, "settings page must include the Processing section"

    def test_library_health_requires_auth(self, client):
        resp = client.get("/library-health", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_library_health_page_renders(self, authed_client):
        resp = authed_client.get("/library-health")
        assert resp.status_code == 200
        body = resp.data
        assert b"Library Health" in body
        assert b'id="lhApp"' in body, "page missing the container the JS renders into"
        assert b"js/library_health.js" in body

    def test_webhook_activity_requires_auth(self, client):
        resp = client.get("/webhook-activity", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_webhook_activity_page_renders(self, authed_client):
        """The relocated Tools page must carry the history table + pagination
        markup the JS binds to; a 200 with the wrong template would strand
        loadHistory() against missing elements."""
        resp = authed_client.get("/webhook-activity")
        assert resp.status_code == 200
        body = resp.data
        assert b'id="section-webhooks-activity"' in body, "page missing the activity card"
        assert b'id="historyTable"' in body, "page missing the history table the JS renders into"
        assert b'id="historyPaginationControls"' in body, "page missing pagination controls"
        # The markup does nothing without its script, so the script's functions must have shipped too.
        assert b"js/webhook_activity_page.js" in body, "page missing its script"
        script = authed_client.get("/static/js/webhook_activity_page.js").data
        assert b"function loadHistory" in script, "page missing loadHistory() — table would never populate"
        assert b"function clearHistory" in script, "page missing clearHistory() — Clear button would throw"

    def test_automation_links_out_to_webhook_activity_not_inline_table(self, authed_client):
        """After the move, the Automation page must NOT embed the history
        table (that lives under Tools now) but MUST link to it — otherwise
        the configure→verify path is broken."""
        resp = authed_client.get("/automation")
        assert resp.status_code == 200
        body = resp.data
        assert b'id="historyTable"' not in body, "history table must no longer be inline on Automation"
        assert b"/webhook-activity" in body, "Automation must link to the Webhook activity page"

    def test_gpu_config_panel_js_served(self, client):
        """The shared per-GPU panel JS is loaded by both /setup and /settings.
        If the file is missing or renamed, the wizard's step 4 silently
        breaks (renderGpuConfigPanel undefined). Catch that with a
        smoke check that the static asset is reachable."""
        resp = client.get("/static/js/gpu_config_panel.js")
        assert resp.status_code == 200
        assert b"renderGpuConfigPanel" in resp.data
        assert b"collectGpuConfig" in resp.data

    def test_stepper_js_served(self, client):
        """The shared stepper widget is loaded by base.html for every page.
        If renamed/removed, every numeric input loses its −/+ buttons."""
        resp = client.get("/static/js/stepper.js")
        assert resp.status_code == 200
        assert b"attachStepper" in resp.data
        assert b"attachSteppersTo" in resp.data

    def test_setup_page_loads_shared_panel_scripts(self, client):
        """The wizard relies on three external JS modules (folder picker,
        gpu config panel, servers helpers). A missing <script> tag is a
        silent regression — verify all three are referenced from /setup.
        Uses `client` and signs in: authed_client marks setup_complete and
        /setup then redirects."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update({"setup_complete": False})
        sign_in(client)
        resp = client.get("/setup")
        assert resp.status_code == 200
        body = resp.data
        assert b"folder_picker.js" in body
        assert b"gpu_config_panel.js" in body
        assert b"servers.js" in body

    def test_setup_uses_group_editor_and_api_capacity_limits(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update({"setup_complete": False})
        sign_in(client)
        resp = client.get("/setup")
        assert resp.status_code == 200
        assert b'id="workerGroupSettings"' in resp.data
        assert b"worker_groups.js" in resp.data
        assert b'id="cpuThreads"' not in resp.data
        # The shared editor consumes API limits; it has no independent legacy count input.
        with patch("media_preview_generator.web.routes.api_worker_groups.MAX_CPU_WORKERS", 7):
            snapshot = client.get("/api/worker-groups")
        assert snapshot.status_code == 200
        assert snapshot.get_json()["limits"]["cpu"] == 7

    def test_setup_page_inlines_connection_form_partial(self, client):
        """The Emby/Jellyfin connection form is rendered inline inside the
        wizard card (not in a modal popup). Assert the expected markers
        are present and the modal partial is *not* — that combination is
        what makes the wizard feel like one continuous flow."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update({"setup_complete": False})
        sign_in(client)
        resp = client.get("/setup")
        assert resp.status_code == 200
        body = resp.data
        # Inline panel + connection-form fields from the shared partial
        assert b"ejConnectPanel" in body
        assert b'id="serverUrl"' in body
        assert b'id="auth-method-section"' in body
        # The Add Server modal must NOT be on /setup anymore — it was
        # the popup the user disliked. /servers still has it.
        assert b'id="addServerModal"' not in body

    def test_servers_page_still_has_modal(self, authed_client):
        """Sanity: the modal popup stays on /servers (it's the surface
        for adding servers post-setup). Catches an over-zealous removal."""
        resp = authed_client.get("/servers")
        assert resp.status_code == 200
        assert b'id="addServerModal"' in resp.data
        assert b'id="serverList"' in resp.data
        # The connection-form partial is shared with /setup.
        assert b'id="serverUrl"' in resp.data


class TestPageRoutesAdditional:
    """Test additional page routes."""

    def test_automation_page_requires_auth(self, client):
        resp = client.get("/automation", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_automation_page_renders_with_both_panes(self, authed_client):
        resp = authed_client.get("/automation")
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert 'id="pane-triggers"' in body
        assert 'id="pane-schedules"' in body
        assert 'id="sidebar-group-triggers"' in body
        assert 'id="sidebar-group-schedules"' in body

    def test_webhooks_route_redirects_to_automation(self, authed_client):
        resp = authed_client.get("/webhooks", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/automation#webhooks")

    def test_schedules_route_redirects_to_automation(self, authed_client):
        resp = authed_client.get("/schedules", follow_redirects=False)
        assert resp.status_code == 302
        location = resp.headers["Location"]
        assert location.startswith("/automation?")
        assert "tab=schedules" in location
        assert location.endswith("#schedules")

    def test_schedules_route_redirect_preserves_edit_query(self, authed_client):
        resp = authed_client.get("/schedules?editSchedule=abc123", follow_redirects=False)
        assert resp.status_code == 302
        location = resp.headers["Location"]
        assert "editSchedule=abc123" in location
        assert "tab=schedules" in location
        assert location.endswith("#schedules")

    def test_webhooks_route_redirect_preserves_query(self, authed_client):
        resp = authed_client.get("/webhooks?foo=bar", follow_redirects=False)
        assert resp.status_code == 302
        location = resp.headers["Location"]
        assert "foo=bar" in location
        assert location.endswith("#webhooks")

    def test_logs_page_requires_auth(self, client):
        resp = client.get("/logs", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_logs_page_accessible_when_authenticated(self, authed_client):
        resp = authed_client.get("/logs")
        assert resp.status_code == 200
        # A marker of this template: the wrong one would also answer 200.
        body = resp.data
        assert b'id="logSearch"' in body, "logs page must include the live filter input"
        assert b"log-level-btn" in body, "logs page must include the level toggle row"

    @pytest.mark.parametrize("url", ["/setup", "/setup?rerun=1"])
    def test_setup_wizard_page_redirects_when_configured(self, authed_client, url):
        # Signed in with setup complete (the `app` fixture): /setup redirects to / (302), it isn't served again.
        resp = authed_client.get(url, follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers.get("Location", "").endswith("/")

    def test_index_redirects_to_setup_when_not_configured(self, client, tmp_path):
        """When setup is incomplete, authenticated user is redirected to setup."""
        config_dir = str(tmp_path / "setup_test_config")
        os.makedirs(config_dir, exist_ok=True)
        auth_file = os.path.join(config_dir, "auth.json")
        with open(auth_file, "w") as f:
            json.dump({"token": "test-token-12345678"}, f)

        with patch.dict(
            os.environ,
            {"CONFIG_DIR": config_dir, "WEB_AUTH_TOKEN": "test-token-12345678"},
        ):
            from media_preview_generator.web.settings_manager import (
                reset_settings_manager,
            )

            reset_settings_manager()
            flask_app = create_app(config_dir=config_dir)
            flask_app.config["TESTING"] = True
            test_client = flask_app.test_client()
            sign_in(test_client)

            resp = test_client.get("/", follow_redirects=False)
            # Setup not complete + authed -> index should 302 to /setup. A
            # 200 here would mean the dashboard rendered without setup, which
            # is the regression we're guarding against.
            assert resp.status_code == 302
            assert "/setup" in resp.headers.get("Location", "")
            reset_settings_manager()


def test_the_settings_page_shows_the_hand_edited_number_the_app_runs_with(authed_client):
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().set("job_history_days", 2.5)

    days = authed_client.get("/api/settings", headers=_api_headers()).get_json()["job_history_days"]

    assert days == 2


class TestStarCard:
    """The Dashboard asks for a GitHub star once it has made 1,000 new previews."""

    @staticmethod
    def _finished_job(generated: int, **job_args) -> None:
        from media_preview_generator.web.jobs import get_job_manager

        manager = get_job_manager()
        job = manager.create_job(**job_args)
        manager.set_job_outcome(job.id, {"generated": generated, "skipped_bif_exists": 5000, "failed": 40})
        manager.complete_job(job.id)

    @staticmethod
    def _dashboard(client) -> str:
        response = client.get("/")
        assert response.status_code == 200
        return response.data.decode()

    def test_no_card_below_1000_files(self, authed_client):
        self._finished_job(999)

        assert 'id="starCard"' not in self._dashboard(authed_client)

    @pytest.mark.parametrize(
        ("generated", "title"),
        [(1000, "1,000+ new previews made"), (12345, "12,000+ new previews made")],
    )
    def test_card_shows_the_total_rounded_down_to_a_thousand(self, authed_client, generated, title):
        self._finished_job(generated)

        body = self._dashboard(authed_client)

        assert title in body
        assert (
            "If this app saves you time, a star on GitHub helps other Plex, Emby and Jellyfin owners find it." in body
        )
        card = body[body.index('id="starCard"') : body.index('class="dashboard-summary-row"')]
        assert body.index('id="noServersEmptyState"') < body.index('id="starCard"')
        assert 'href="https://github.com/stevezau/media_preview_generator"' in card
        assert 'target="_blank"' in card and 'rel="noopener noreferrer"' in card
        assert "Star on GitHub" in card and "Dismiss" in card

    def test_no_card_once_answered(self, authed_client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._finished_job(1000)
        get_settings_manager().set("star_card_answered", True)

        assert 'id="starCard"' not in self._dashboard(authed_client)

    def test_resetting_dismissed_notifications_does_not_bring_it_back(self, authed_client):
        self._finished_job(1000)
        assert authed_client.post("/api/system/star-card/answered").status_code == 200

        assert authed_client.post("/api/system/notifications/reset-dismissed").status_code == 200

        assert 'id="starCard"' not in self._dashboard(authed_client)

    def test_other_job_kinds_do_not_count(self, authed_client):
        self._finished_job(600)
        self._finished_job(600, kind="intro_credits")

        assert 'id="starCard"' not in self._dashboard(authed_client)

    def test_dashboard_still_renders_when_counting_fails(self, authed_client, loguru_caplog):
        from media_preview_generator.web.jobs import get_job_manager

        with patch.object(get_job_manager(), "generated_preview_count", side_effect=RuntimeError("boom")):
            body = self._dashboard(authed_client)

        assert 'id="starCard"' not in body
        assert 'class="dashboard-summary-row"' in body
        assert "Couldn't count the files with new previews" in loguru_caplog.text
