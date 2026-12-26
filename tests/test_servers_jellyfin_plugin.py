"""Installing and removing the Media Preview Bridge plugin, and the markers readiness card."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.servers import (
    JellyfinServer,
)
from tests.helpers.jellyfin_server import (  # noqa: F401 - fixtures
    _SCAN_ON,
    _bridge_resp,
    _folder,
    _jelly_config,
    fake_jellyfin,
    jelly,
    make_server,
)


class TestInstallPluginRepositoryUrl:
    """install_plugin registers the manifest URL once, whichever address the user already has.

    The docs site moved from stevezau.github.io to mediapreviewgenerator.dev; the old URL
    301s to the new one. Users who registered the old address must not get a second
    repository entry, and the install must come from the repository that's registered.
    """

    OLD_URL = "https://stevezau.github.io/media_preview_generator/jellyfin-plugin/manifest.json"
    NEW_URL = "https://mediapreviewgenerator.dev/jellyfin-plugin/manifest.json"

    def _run_install(self, jelly, existing_repos):
        posted = {}

        def fake_request(method, url, **kwargs):
            if (method, url) == ("GET", "/Repositories"):
                return MagicMock(status_code=200, raise_for_status=MagicMock(), json=lambda: existing_repos)
            if (method, url) == ("POST", "/Repositories"):
                posted["repositories"] = kwargs["json_body"]
            if method == "POST" and url.startswith("/Packages/Installed/"):
                posted["install_params"] = kwargs["params"]
            return MagicMock(status_code=204, raise_for_status=MagicMock())

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            result = jelly.install_plugin()
        return result, posted

    def test_registers_new_url_when_no_repository_is_present(self, jelly):
        result, posted = self._run_install(jelly, [{"Name": "Jellyfin Stable", "Url": "https://repo.jellyfin.org/x"}])

        assert result["ok"] is True
        assert [r["Url"] for r in posted["repositories"]] == ["https://repo.jellyfin.org/x", self.NEW_URL]
        assert posted["install_params"]["repositoryUrl"] == self.NEW_URL

    def test_reuses_old_url_when_user_registered_it_before_the_move(self, jelly):
        result, posted = self._run_install(jelly, [{"Name": "Media Preview Bridge", "Url": self.OLD_URL}])

        assert result["ok"] is True
        assert "repositories" not in posted
        assert posted["install_params"]["repositoryUrl"] == self.OLD_URL
        add_step = next(s for s in result["steps"] if s["step"] == "add_repository")
        assert add_step["detail"] == f"already present ({self.OLD_URL})"

    def test_reuses_new_url_when_already_registered(self, jelly):
        result, posted = self._run_install(jelly, [{"Name": "Media Preview Bridge", "Url": self.NEW_URL}])

        assert result["ok"] is True
        assert "repositories" not in posted
        assert posted["install_params"]["repositoryUrl"] == self.NEW_URL

    def test_prefers_the_new_url_when_both_are_registered_in_any_order(self, jelly):
        """A server that somehow has both addresses registered must install from the
        new one regardless of which order Jellyfin returns them in — the fix picks
        by preference order, not by scanning the server's repository list."""
        for order in ([self.OLD_URL, self.NEW_URL], [self.NEW_URL, self.OLD_URL]):
            repos = [{"Name": "Media Preview Bridge", "Url": url} for url in order]
            result, posted = self._run_install(jelly, repos)

            assert "repositories" not in posted, order
            assert posted["install_params"]["repositoryUrl"] == self.NEW_URL, order
            assert result["ok"] is True
            add_step = next(s for s in result["steps"] if s["step"] == "add_repository")
            assert self.NEW_URL in add_step["detail"], order


class TestUninstallPlugin:
    """uninstall_plugin: DELETE /Plugins/{guid} + restart Jellyfin.

    404 on the DELETE is treated as success (already gone is the desired end state). A restart failure leaves
    ``ok=True`` because the plugin was removed; it unloads at the next restart.
    """

    def test_happy_path_deletes_then_restarts(self, jelly):
        responses: dict[tuple[str, str], MagicMock] = {
            ("DELETE", f"/Plugins/{JellyfinServer.PLUGIN_GUID}"): MagicMock(
                status_code=204, raise_for_status=MagicMock()
            ),
            ("POST", "/System/Restart"): MagicMock(status_code=204, raise_for_status=MagicMock()),
        }

        def fake_request(method, url, **kwargs):
            return responses[(method, url)]

        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            result = jelly.uninstall_plugin()

        assert result["ok"] is True
        steps = {s["step"] for s in result["steps"]}
        assert steps == {"uninstall_package", "restart"}
        # /Plugins/{guid}, never /Packages/{guid}: Jellyfin answers 405 to a DELETE on /Packages.
        assert [c.args for c in req.call_args_list] == [
            ("DELETE", f"/Plugins/{JellyfinServer.PLUGIN_GUID}"),
            ("POST", "/System/Restart"),
        ]

    def test_treats_404_as_success(self, jelly):
        """Uninstalling a plugin that's already gone is the desired end state —
        no error, restart still fires, ok=True. If this regresses, users
        will see "uninstall failed" on a redundant click."""
        responses: dict[tuple[str, str], MagicMock] = {
            ("DELETE", f"/Plugins/{JellyfinServer.PLUGIN_GUID}"): MagicMock(
                status_code=404, raise_for_status=MagicMock()
            ),
            ("POST", "/System/Restart"): MagicMock(status_code=204, raise_for_status=MagicMock()),
        }

        def fake_request(method, url, **kwargs):
            return responses[(method, url)]

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            result = jelly.uninstall_plugin()

        assert result["ok"] is True
        uninstall_step = next(s for s in result["steps"] if s["step"] == "uninstall_package")
        assert uninstall_step["ok"] is True
        assert "already" in uninstall_step["detail"].lower()

    def test_restart_failure_still_reports_package_removed(self, jelly):
        """Plugin removed but the restart call errored — treat as success
        (ok=True) because the package IS gone, it just won't unload
        visibly until the user restarts Jellyfin themselves. This matches
        install_plugin's symmetrical behaviour."""

        def fake_request(method, url, **kwargs):
            if method == "DELETE":
                return MagicMock(status_code=204, raise_for_status=MagicMock())
            if method == "POST":
                raise RuntimeError("restart endpoint unavailable")
            raise AssertionError(f"unexpected {method} {url}")

        with patch.object(JellyfinServer, "_request", side_effect=fake_request):
            result = jelly.uninstall_plugin()

        assert result["ok"] is True
        assert "restart failed" in result["error"]

    @pytest.mark.parametrize("status", [401, 403, 500])
    def test_a_refused_uninstall_is_reported_and_jellyfin_is_not_restarted(self, jelly, status):
        refused = MagicMock(status_code=status, text="no")
        with patch.object(JellyfinServer, "_request", return_value=refused) as req:
            result = jelly.uninstall_plugin()

        assert result["ok"] is False
        assert result["error"] == f"uninstall failed: HTTP {status}: no"
        assert result["steps"] == [{"step": "uninstall_package", "ok": False, "detail": f"HTTP {status}: no"}]
        assert [c.args for c in req.call_args_list] == [("DELETE", f"/Plugins/{JellyfinServer.PLUGIN_GUID}")]

    def test_an_unanswered_uninstall_is_reported_and_jellyfin_is_not_restarted(self, jelly):
        with patch.object(JellyfinServer, "_request", side_effect=requests.ConnectionError("down")) as req:
            result = jelly.uninstall_plugin()

        assert result["ok"] is False
        assert result["error"] == "could not send uninstall request: down"
        assert [s["ok"] for s in result["steps"]] == [False]
        req.assert_called_once()


class TestInstallPluginFailures:
    """A step that fails ends the install: nothing later is sent, above all not the restart."""

    REQUESTS = [
        ("GET", "/Repositories"),
        ("POST", "/Repositories"),
        ("POST", "/Packages/Installed/Media%20Preview%20Bridge"),
        ("POST", "/System/Restart"),
    ]

    def _install(self, jelly, *, failing: int | None = None, repositories: object = None):
        def fake_request(method, url, **kwargs):
            if failing is not None and (method, url) == self.REQUESTS[failing]:
                return MagicMock(raise_for_status=MagicMock(side_effect=requests.HTTPError("500 boom")))
            return MagicMock(status_code=200, json=MagicMock(return_value=repositories or []))

        with patch.object(JellyfinServer, "_request", side_effect=fake_request) as req:
            result = jelly.install_plugin()
        return result, [c.args for c in req.call_args_list]

    @pytest.mark.parametrize(
        ("failing", "step", "error"),
        [
            (0, "read_repositories", "could not read repositories: 500 boom"),
            (1, "add_repository", "could not add repository: 500 boom"),
            (2, "queue_install", "could not queue install: 500 boom"),
        ],
    )
    def test_a_failed_step_stops_the_install(self, jelly, failing, step, error):
        result, sent = self._install(jelly, failing=failing)

        assert (result["ok"], result["error"]) == (False, error)
        assert [(s["step"], s["ok"]) for s in result["steps"]][-1] == (step, False)
        assert [s["ok"] for s in result["steps"]] == [True] * failing + [False]
        assert sent == self.REQUESTS[: failing + 1]

    def test_a_repository_answer_that_is_not_a_list_stops_the_install(self, jelly):
        result, sent = self._install(jelly, repositories={"error": "x"})

        assert (result["ok"], result["error"]) == (False, "unexpected /Repositories shape: dict")
        assert [(s["step"], s["ok"]) for s in result["steps"]] == [("read_repositories", False)]
        assert sent == self.REQUESTS[:1]

    def test_a_failed_restart_still_reports_the_plugin_as_installed(self, jelly):
        result, sent = self._install(jelly, failing=3)

        assert result["ok"] is True
        assert result["error"] == "plugin queued but restart failed: 500 boom"
        assert [(s["step"], s["ok"]) for s in result["steps"]] == [
            ("read_repositories", True),
            ("add_repository", True),
            ("queue_install", True),
            ("restart", False),
        ]
        assert sent == self.REQUESTS


class TestPluginNames:
    """``get_plugin_names`` on Jellyfin (``GET /Plugins`` needs an administrator there)."""

    def test_lists_the_installed_plugin_names(self, make_server):
        server = make_server()
        body = [{"Name": "Intro Skipper", "Version": "1.10.11.4"}, {"Name": "TheIntroDB", "Version": "1.1.0.1"}]
        server._request = MagicMock(return_value=_bridge_resp(200, body))
        assert server.get_plugin_names() == ["Intro Skipper", "TheIntroDB"]
        server._request.assert_called_once_with("GET", "/Plugins", timeout=10)

    @pytest.mark.parametrize(
        ("side_effect", "resp"),
        [
            pytest.param(None, _bridge_resp(403, None, json_error=True), id="403-not-admin"),
            pytest.param(None, _bridge_resp(503, None, json_error=True), id="503-starting"),
            pytest.param(requests.ConnectionError("x"), None, id="unreachable"),
        ],
    )
    def test_unknown_is_none(self, make_server, side_effect, resp):
        server = make_server()
        server._request = MagicMock(side_effect=side_effect, return_value=resp)
        assert server.get_plugin_names() is None


class TestJellyfinMarkersReadiness:
    """Intro & Credits on Jellyfin's Setup Health card.

    Jellyfin already has a plugin row and the install controls key on ``section.id === 'plugin'`` reading its
    FIRST check's ``current``. So the feature escalates that row rather than adding a second one, and only
    "the plugin is too old" is a new row.
    """

    MARKERS_ON = {"enabled": True, "library_ids": None}
    MARKERS_OFF = {"enabled": False, "library_ids": None}

    @pytest.fixture(autouse=True)
    def _use_fake_jellyfin(self, fake_jellyfin):
        self._fake_jellyfin = fake_jellyfin

    def _wire(self, *, plugin_installed: bool, mode_a: bool | None = None):
        """Every probe previews_readiness makes, with the plugin and the library mode as asked.

        ``mode_a`` defaults to the mode this app recommends for the plugin state, so a test that says
        nothing about libraries gets healthy library rows and an ``overall_ok`` that means the markers rows.
        """
        if mode_a is None:
            mode_a = plugin_installed
        return self._fake_jellyfin(
            plugin_version="10.11.0.3" if plugin_installed else None,
            folders=[_folder(None if mode_a else _SCAN_ON)],
        )

    def _readiness(
        self,
        markers: dict,
        capability: dict,
        *,
        plugin_installed: bool,
        mode_a: bool | None = None,
        calls: list | None = None,
        server=None,
    ):
        def status_payload(live, config):
            if calls is not None:
                calls.append((live, config.id))
            return {
                "server_id": config.id,
                "server_type": "jellyfin",
                "enabled": True,
                "settings": {},
                "capability": capability,
                "can_show": ["intro", "credits", "recap", "preview"],
                "libraries": [],
            }

        jelly = server if server is not None else JellyfinServer(_jelly_config(markers=markers))
        with (
            patch.object(
                JellyfinServer, "_request", side_effect=self._wire(plugin_installed=plugin_installed, mode_a=mode_a)
            ),
            patch("media_preview_generator.markers.inspect.server_status_payload", status_payload),
        ):
            return jelly.previews_readiness()

    @staticmethod
    def _capability(state: str, **details) -> dict:
        return {"state": state, "message": "", "details": details, "warning": ""}

    @staticmethod
    def _plugin_section(payload: dict) -> dict:
        sections = [s for s in payload["sections"] if s["id"] == "plugin"]
        assert len(sections) == 1, f"expected exactly one plugin section, got {len(sections)}"
        return sections[0]

    def test_feature_off_leaves_the_plugin_row_alone_and_adds_the_one_row(self):
        """ "No second plugin row": the off state changes nothing about the previews plugin row."""
        payload = self._readiness(self.MARKERS_OFF, self._capability("ready"), plugin_installed=True)

        section = self._plugin_section(payload)
        assert [c["id"] for c in section["checks"]] == ["plugin_installed"]
        # Untouched: previews-only severity, and the previews wording.
        assert section["checks"][0]["severity"] == "info"
        assert section["checks"][0]["tooltip"] == "Optional plugin for instant preview activation"
        markers = next(s for s in payload["sections"] if s["id"] == "markers")
        assert [c["id"] for c in markers["checks"]] == ["markers_off"]
        assert markers["checks"][0]["severity"] == "recommended"
        assert markers["checks"][0]["ok"] is True

    def test_feature_on_escalates_the_existing_row_instead_of_adding_one(self):
        """Plugin missing on a Mode B server: advisory for previews, a blocker once markers are on."""
        calls: list = []
        jelly = JellyfinServer(_jelly_config(markers=self.MARKERS_ON))

        payload = self._readiness(
            self.MARKERS_ON, self._capability("needs_plugin"), plugin_installed=False, calls=calls, server=jelly
        )

        # The status is asked for THIS live client and THIS server's config — passing None would take
        # ``_preview_capability``'s "couldn't set up a connection" branch and mis-word the row below.
        assert calls == [(jelly, "jelly-1")]
        section = self._plugin_section(payload)
        assert [c["id"] for c in section["checks"]] == ["plugin_installed"]
        row = section["checks"][0]
        assert row["severity"] == "critical"
        assert row["ok"] is False
        # The install controls read this exact value off the section's FIRST check.
        assert row["current"] == "not installed"
        assert row["recommended"] == "installed"
        assert row["label"] == "Plugin required: not installed"
        assert row["reason"].startswith("Without it, nothing can send markers to this server.")
        assert row["tooltip"] == (
            "Jellyfin takes intro and credits markers only through this plugin. Installing it restarts Jellyfin."
        )
        assert row["actions"]["enable"]["action"] == "install_plugin"
        # ...and it is this row that fails the card, not some other probe in the wiring.
        failing = [
            c["id"]
            for s in payload["sections"]
            for c in s["checks"]
            if c["ok"] is False and c["severity"] == "critical"
        ]
        assert failing == ["plugin_installed"]
        assert payload["overall_ok"] is False
        # No second plugin row, and no "off" row on a server that has the feature on.
        assert [s["id"] for s in payload["sections"] if s["id"] == "markers"] == []

    def test_feature_off_with_plugin_missing_stays_advisory(self):
        """The same Mode B server without markers keeps today's behaviour exactly."""
        payload = self._readiness(self.MARKERS_OFF, self._capability("ready"), plugin_installed=False)

        row = self._plugin_section(payload)["checks"][0]
        assert row["severity"] == "info"
        assert row["ok"] is True
        assert row["label"] == "Activates at the next scan or daily task"
        assert row["recommended"] == "installed (optional)"
        assert payload["overall_ok"] is True

    def test_markers_reason_is_added_to_the_previews_reason_not_instead_of_it(self):
        """A Mode A server with markers on has two reasons to install the plugin; it must read both."""
        payload = self._readiness(
            self.MARKERS_ON, self._capability("needs_plugin"), plugin_installed=False, mode_a=True
        )

        reason = self._plugin_section(payload)["checks"][0]["reason"]
        assert reason.startswith("Without it, nothing can send markers to this server.")
        assert "scan-time extraction is off on: Movies" in reason

    def test_installed_plugin_with_markers_support_passes_as_a_required_row(self):
        payload = self._readiness(
            self.MARKERS_ON, self._capability("ready", plugin_version="10.11.0.3"), plugin_installed=True
        )

        section = self._plugin_section(payload)
        assert [c["id"] for c in section["checks"]] == ["plugin_installed"]
        row = section["checks"][0]
        assert row["ok"] is True
        # Critical + ok renders as a passing "Required" row; info would be dropped by splitChecks (shared_ui.js).
        assert row["severity"] == "critical"
        assert row["current"] == "10.11.0.3"
        assert payload["overall_ok"] is True

    def test_outdated_plugin_adds_a_recommended_row_and_leaves_the_first_check_intact(self):
        payload = self._readiness(
            self.MARKERS_ON,
            self._capability("plugin_outdated", plugin_version="1.2.0"),
            plugin_installed=True,
        )

        checks = self._plugin_section(payload)["checks"]
        assert [c["id"] for c in checks] == ["plugin_installed", "markers_plugin_outdated"]
        # The install controls' convention: first check, ``current`` is a version (not "not installed").
        assert checks[0]["current"] == "10.11.0.3"
        assert checks[0]["ok"] is True
        outdated = checks[1]
        assert outdated["label"] == "The plugin is too old for intro and credits markers"
        assert outdated["severity"] == "recommended"
        assert outdated["ok"] is False
        assert (outdated["current"], outdated["recommended"]) == ("1.2.0", "newest")
        assert outdated["reason"] == "Previews still work. Markers wait until it's updated."
        assert outdated["tooltip"] == (
            "This version of the plugin can't take intro and credits markers. Updating installs the newest version."
        )
        # Not "install_plugin": the plugin IS installed, so the card's install-convergence poll would report
        # success on its first read, while Jellyfin is still restarting.
        assert outdated["actions"]["enable"]["action"] == "update_plugin"
        # Pinned, not inferred: the recommended value is a word, and servers.js would guess from truthiness.
        assert outdated["fix_action"] == "enable"
        # A recommendation never turns the card's header red.
        assert payload["overall_ok"] is True

    def test_outdated_plugin_without_a_version_says_so(self):
        payload = self._readiness(self.MARKERS_ON, self._capability("plugin_outdated"), plugin_installed=True)

        outdated = self._plugin_section(payload)["checks"][1]
        assert outdated["current"] == "unknown"

    @pytest.mark.parametrize("state", ["unreachable", "misconfigured", "unknown"])
    def test_an_unreadable_capability_adds_no_markers_row(self, state):
        """The plugin row still escalates (the feature is on), but nothing is claimed about the build."""
        payload = self._readiness(self.MARKERS_ON, self._capability(state), plugin_installed=True)

        checks = self._plugin_section(payload)["checks"]
        assert [c["id"] for c in checks] == ["plugin_installed"]
        assert checks[0]["severity"] == "critical"

    @pytest.mark.parametrize(
        ("state", "installed", "marker_rows"),
        [
            ("needs_plugin", False, []),
            ("ready", True, []),
            ("plugin_outdated", True, ["markers_plugin_outdated"]),
            ("unknown", True, []),
        ],
    )
    def test_no_marker_row_is_ever_severity_info(self, state, installed, marker_rows):
        payload = self._readiness(
            self.MARKERS_ON, self._capability(state, plugin_version="1.2.0"), plugin_installed=installed
        )

        rows = [c for s in payload["sections"] for c in s["checks"] if c["id"].startswith("markers_")]
        assert [row["id"] for row in rows] == marker_rows
        assert [row["severity"] for row in rows] == ["recommended"] * len(marker_rows)
        # With the feature on, the plugin row is required — never an info row the card would drop.
        assert self._plugin_section(payload)["checks"][0]["severity"] == "critical"
