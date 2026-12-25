"""E2E: the Nodes page (list, Add node, node dialog) and the Plex server's "Plex database" selector.

Every /api/nodes* route is mocked with ``page.route``, so these run against the page alone. Screenshots are saved
only when ``MPG_UX_EVIDENCE_DIR`` is set.
"""

from __future__ import annotations

import json
import re
import time

import pytest
from playwright.sync_api import Locator, Page, Route, expect

from media_preview_generator.nodes.client import unreachable_advice

from ._helpers import (
    _AUDIT_JS,
    DESKTOP,
    MORE,
    PHONE,
    _mock_server_page,
    _open_tab,
    _plex_ready_details,
    _plex_server,
    _save_and_read_put,
    _status,
    expect_modal_shown,
    open_add_node,
    watch_modal_shown,
)
from ._mocks import _fulfill_json, save_evidence
from .conftest import accept_app_confirm

APP_VERSION = "5.2.0"
CHANGED_ELSEWHERE = "This node was changed in another tab. Reload the page, then make your change again."
NODE_REMOVED = "This node was removed in another tab."
KEY_REFUSED = {
    "id": "node_key",
    "label": "The node refused this app's key",
    "ok": False,
    "severity": "critical",
    "reason": "nuc refused the key.",
    "fix_tab": "settings",
    "fix_label": "Change the key",
}
KEY_ACCEPTED = {"id": "node_key", "label": "The node accepts this app's key", "ok": True, "severity": "critical"}
THIS_APP = {
    "gpus": [{"device": "cuda:0", "name": "RTX 4090", "type": "NVIDIA", "status": "ok", "error": None}],
    "cpu": {"cores": 16},
    "busy": 1,
    "used_by": {"groups": [{"id": "g-local", "name": "Local GPU"}]},
}


def _health(*checks: dict) -> dict:
    return {
        "overall_ok": all(c["ok"] for c in checks),
        "sections": [{"id": "node_connection", "title": "Connection", "checks": list(checks)}],
    }


def _focus_in_dialog(page: Page, modal_id: str) -> bool:
    """Whether focus is inside the dialog: on the page behind it, Esc no longer closes it."""
    return page.evaluate("(id) => !!(document.activeElement && document.activeElement.closest('#' + id))", modal_id)


def _node(node_id: str, name: str, state: str = "ready", **overrides) -> dict:
    node = {
        "id": node_id,
        "name": name,
        "url": f"http://{name}.lan:9494",
        "enabled": True,
        "state": state,
        "reason": "",
        "version": APP_VERSION,
        "roles": ["worker"],
        "legacy": False,
        "platform": {"os": "linux", "arch": "x86_64", "python": "3.12"},
        "gpus": [],
        "cpu": {"cores": 8, "load1": 0.4, "ram_total": 32e9, "ram_available": 20e9},
        "busy": 0,
        "last_seen": time.time() - 3,
        "path_mappings": [],
        "used_by": {"groups": [], "servers": []},
        "edit_tag": f"{node_id}-1",
    }
    node.update(overrides)
    return node


def _next_tag(tag: str) -> str:
    """The tag the app gives a node after a save changed it (``n-tower-1`` -> ``n-tower-2``)."""
    stem, _, n = tag.rpartition("-")
    return f"{stem}-{int(n) + 1}"


def _four_nodes() -> list[dict]:
    """The mockup's four: a GPU worker, a Windows Plex database node, an access problem and an offline worker."""
    return [
        _node(
            "n-tower",
            "tower",
            gpus=[{"type": "NVIDIA", "device": "cuda:0", "name": "Quadro P5000", "status": "ok"}],
            cpu={"cores": 24, "load1": 3.1, "ram_total": 64e9, "ram_available": 40e9},
            busy=2,
            path_mappings=[{"app_prefix": "/data/Movies", "node_prefix": "/mnt/nas/Movies"}],
            used_by={"groups": [{"id": "g1", "name": "GPU box"}], "servers": []},
        ),
        _node(
            "n-pc",
            "gaming-pc",
            url="http://host.docker.internal:9494",
            roles=["plex_db"],
            platform={"os": "windows", "arch": "AMD64", "python": "3.12"},
            reason="Plex has it open · local disk",
            cpu={},
            used_by={"groups": [], "servers": [{"id": "plex-1", "name": "Home"}]},
        ),
        _node("n-nuc", "nuc", "access_problem", reason="TV Shows not found at /media/tv"),
        _node(
            "n-old",
            "old-laptop",
            "offline",
            url="http://192.168.1.40:9494",
            reason="since 14:02 · next try in 4 min",
            gpus=[{"type": "NVIDIA", "device": "cuda:0", "name": "GTX 1650", "status": "ok"}],
            last_seen=time.time() - 600,
        ),
    ]


class NodesApi:
    """Routes every /api/nodes* call to canned answers and records what the page sent."""

    def __init__(self, page: Page, nodes: list[dict]) -> None:
        self.nodes = nodes
        self.this_app: dict = json.loads(json.dumps(THIS_APP))
        self.calls: list[tuple[str, str, object]] = []
        self.probe_answer: dict = {"ok": True, "info": _probe_info()}
        self.create_answer: tuple[int, dict] | None = None
        self.test_answers: list[dict] = []
        self.health_answer: dict = {"overall_ok": True, "sections": []}
        self.log_answer: dict = {"lines": [_log("14:01:02", "node started"), _log("14:01:03", "1 GPU found")]}
        self.delete_answer: tuple[int, dict] = (200, {"ok": True})
        self.rescan_answer: tuple[int, dict] | None = None
        self.suggest_answer: dict = {"path_mappings": [], "media_setup": {"servers": 1, "libraries": 1}}
        # Make "list", "probe" or "health" answer with this status and body instead.
        self.failures: dict[str, tuple[int, dict]] = {}
        # Check again: how many list reads after it still say the nodes are being checked; the next shows what changed.
        self.check_reads = 0
        self.after_check: dict[str, dict] = {}
        self._checking = 0
        page.route("**/api/nodes**", self._handle)

    def bodies(self, method: str, suffix: str) -> list:
        return [body for m, path, body in self.calls if m == method and path.endswith(suffix)]

    def _list(self, *, checking: bool) -> dict:
        return {
            "nodes": [{**node, "checking": checking} for node in self.nodes],
            "this_app": self.this_app,
            "app_version": APP_VERSION,
        }

    def _find(self, node_id: str) -> dict:
        return next(n for n in self.nodes if n["id"] == node_id)

    def _handle(self, route: Route) -> None:
        request = route.request
        path = request.url.split("/api", 1)[1].split("?", 1)[0]
        body = request.post_data_json if request.post_data else None
        # Recorded before answering: tests wait for the response, so the body is there when they look.
        self.calls.append((request.method, path, body))
        parts = path.strip("/").split("/")
        asked = "list" if parts == ["nodes"] and request.method == "GET" else parts[-1]
        if asked in self.failures:
            status, answer = self.failures[asked]
            return _fulfill_json(route, answer, status)
        if parts == ["nodes"] and request.method == "GET":
            if self._checking:
                self._checking -= 1
                if not self._checking:
                    for node in self.nodes:
                        node.update(self.after_check.get(node["id"], {}))
                return _fulfill_json(route, self._list(checking=bool(self._checking)))
            return _fulfill_json(route, self._list(checking=False))
        if parts == ["nodes", "check"]:
            self._checking = self.check_reads + 1
            return _fulfill_json(route, self._list(checking=True), 202)
        if parts == ["nodes", "probe"]:
            return _fulfill_json(route, self.probe_answer)
        if parts == ["nodes"] and request.method == "POST":
            if self.create_answer:
                status, answer = self.create_answer
                return _fulfill_json(route, answer, status)
            info = self.probe_answer.get("info") or {}
            row = _node("n-new", body["name"], roles=list((info.get("node") or {}).get("roles") or ["worker"]))
            row["url"] = body["url"]
            row["path_mappings"] = body["path_mappings"]
            self.nodes.append(row)
            return _fulfill_json(route, row)
        node = next((n for n in self.nodes if n["id"] == parts[1]), None)
        if node is None:
            return _fulfill_json(route, {"error": NODE_REMOVED}, 404)
        if len(parts) == 2 and request.method == "PUT":
            # As the app does: a save from a dialog opened before the node last changed is refused.
            if "edit_tag" in body and body["edit_tag"] != node["edit_tag"]:
                return _fulfill_json(route, {"error": CHANGED_ELSEWHERE}, 409)
            node.update({k: v for k, v in body.items() if k not in ("key", "edit_tag")})
            node["edit_tag"] = _next_tag(node["edit_tag"])
            return _fulfill_json(route, node)
        if len(parts) == 2 and request.method == "DELETE":
            status, answer = self.delete_answer
            if status == 200:
                self.nodes.remove(node)
            return _fulfill_json(route, answer, status)
        action = parts[2]
        if action == "check":
            return _fulfill_json(route, node)
        if action == "rescan-gpus":
            if self.rescan_answer:
                status, answer = self.rescan_answer
                return _fulfill_json(route, answer, status)
            node["gpus"] = [{"type": "NVIDIA", "device": "cuda:0", "name": "RTX 4070", "status": "ok"}]
            return _fulfill_json(route, node)
        if action == "test-access":
            return _fulfill_json(route, self.test_answers.pop(0) if self.test_answers else {"libraries": []})
        if action == "suggested-mappings":
            return _fulfill_json(route, self.suggest_answer)
        if action == "health":
            return _fulfill_json(route, self.health_answer)
        if action == "log":
            return _fulfill_json(route, self.log_answer)
        return _fulfill_json(route, {"error": "unexpected"}, 404)


def _log(time_of_day: str, message: str, level: str = "INFO") -> dict:
    return {"time": time_of_day, "level": level, "message": message}


def _probe_info(roles: list[str] | None = None, version: str = APP_VERSION, version_match: bool = True) -> dict:
    """The probe's ``info`` as ``POST /api/nodes/probe`` answers it for a worker node."""
    return {
        "node": {"id": "uid-1", "name": "tower", "version": version, "roles": roles or ["worker"]},
        "legacy": False,
        "version_match": version_match,
        "already_added": None,
        "suggested_path_mappings": [{"app_prefix": "/data/TV Shows", "node_prefix": "/mnt/nas/tv"}],
        "plex_db": None,
        "platform": {"os": "linux", "arch": "x86_64", "python": "3.12"},
        "worker": {
            "gpus": [{"type": "NVIDIA", "device": "GPU0", "name": "Quadro P5000", "status": "ok"}],
            "cpu": {"cores": 24, "load1": 0.5, "ram_total": 64e9, "ram_available": 50e9},
            "temp": {"path": "/tmp", "free_bytes": 41e9},
            "notes": [{"title": "Credit text", "chip": "CPU on this GPU", "message": "Vulkan reports no hardware GPU"}],
        },
    }


def _library(name: str, app_root: str, ok: bool, node_root: str, **extra) -> dict:
    files = [
        {
            "path": f"{app_root}/file{i}.mkv",
            "ok": ok,
            "kind": None if ok else "missing",
            "message": "",
            "node_path": f"{node_root}/file{i}.mkv",
        }
        for i in range(3)
    ]
    outcome = "ok" if ok else "failed"
    result = {"server": "Home", "library": name, "app_root": app_root, "checked": 3, "ok": ok, "files": files}
    return {**result, "outcome": outcome, **extra}


def _open_nodes(page: Page, app_url: str, nodes: list[dict], path: str = "/nodes") -> NodesApi:
    api = NodesApi(page, nodes)
    page.goto(f"{app_url}{path}")
    expect(page.locator("#nodeList")).not_to_contain_text("Loading nodes", timeout=10000)
    return api


def _open_node(page: Page, node_id: str) -> Locator:
    watch_modal_shown(page, "nodeModal")
    page.locator(f"#node-{node_id} .nd-open").click()
    expect_modal_shown(page, "nodeModal")
    return page.locator("#nodeModal")


def _node_tab(page: Page, tab: str) -> Locator:
    page.locator(f'#nodeModal .sm-rail [data-tab="{tab}"]').click()
    pane = page.locator(f"#node-tab-{tab}")
    expect(pane).to_be_visible()
    return pane


class Held:
    """Holds the first request matching ``method`` and ``suffix``; the rest go to the canned API."""

    def __init__(self, page: Page, method: str, suffix: str) -> None:
        self.route: Route | None = None

        def handle(route: Route) -> None:
            path = route.request.url.split("?")[0]
            if self.route is None and route.request.method == method and path.endswith(suffix):
                self.route = route
            else:
                route.fallback()

        page.route("**/api/nodes**", handle)

    def wait(self, page: Page) -> Route:
        for _ in range(100):
            if self.route:
                return self.route
            page.wait_for_timeout(50)
        raise AssertionError("request never sent")


@pytest.mark.e2e
class TestSettingsSidebar:
    """The Nodes page is listed in Settings, so it keeps Settings' sidebar (and phone picker)."""

    def test_the_settings_sidebar_shows_with_nodes_current(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        sidebar = authed_page.locator("#settings-sidebar")
        expect(sidebar).to_be_visible()
        expect(sidebar.locator("a.nav-link.active")).to_have_text("Nodes")
        expect(sidebar.locator('a[aria-current="page"]')).to_have_attribute("href", "/nodes")
        sidebar.get_by_role("link", name="Logging").click()
        expect(authed_page).to_have_url(re.compile(r"/settings#section-logging$"))

    def test_the_phone_picker_goes_back_to_a_settings_section(self, authed_page: Page, app_url: str) -> None:
        authed_page.set_viewport_size(PHONE)
        _open_nodes(authed_page, app_url, _four_nodes())
        picker = authed_page.locator("#settingsMobileSection")
        expect(picker).to_have_value("/nodes")
        expect(authed_page.locator("#settings-sidebar")).to_be_hidden()
        # Waits for the whole Settings page: until its scripts run, the picker shows its first entry.
        with authed_page.expect_navigation(url=re.compile(r"/settings#section-backups$")):
            picker.select_option(label="Backups")
        expect(authed_page.locator("#settingsMobileSection")).to_have_value("section-backups")


@pytest.mark.e2e
class TestNodeList:
    def test_each_state_gets_its_chip_colour_and_button(self, authed_page: Page, app_url: str) -> None:
        # Red is a node that gets no work (Setup Health's Must fix); every problem state's button says Fix.
        states = {
            "ready": ("✓ Ready", "ok", "Open"),
            "update_needed": ("Update needed", "bad", "Fix"),
            "access_problem": ("Access problem", "bad", "Fix"),
            "gpu_lost": ("GPU lost", "warn", "Fix"),
            "offline": ("Offline", "bad", "Fix"),
            "key_refused": ("Key refused", "bad", "Fix"),
            "no_ffmpeg": ("FFmpeg missing", "bad", "Fix"),
            "temp_problem": ("Temp folder problem", "bad", "Fix"),
            # It gets no work either, and its Fix opens Settings, where its Remove button is.
            "duplicate": ("Added twice", "bad", "Fix"),
            "connecting": ("Connecting…", "off", "Open"),
            "disabled": ("Turned off", "off", "Open"),
        }
        nodes = [_node(f"n-{i}", f"node{i}", state, reason=f"why {i}") for i, state in enumerate(states)]
        _open_nodes(authed_page, app_url, nodes)
        duplicate = list(states).index("duplicate")
        expect(authed_page.locator(f"#node-n-{duplicate} .nd-open")).to_have_attribute("data-tab", "settings")

        for i, (chip, tone, button) in enumerate(states.values()):
            row = authed_page.locator(f"#node-n-{i}")
            expect(row).to_have_attribute("data-tone", tone)
            pill = row.locator(".nd-status .pill:not(.nd-to-fix)")
            expect(pill).to_have_text(chip)
            if tone == "off":
                expect(pill).to_have_class("pill")
            else:
                expect(pill).to_have_class(f"pill {tone}")
            if chip == "Turned off":
                expect(row.locator(".nd-status")).not_to_contain_text(f"why {i}")
            else:
                expect(row.locator(".nd-status")).to_contain_text(f"why {i}")
            expect(row.locator(".nd-open")).to_have_text(button)

    def test_a_turned_off_node_says_so_once(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(
            authed_page,
            app_url,
            [_node("n-off", "spare", "disabled", enabled=False, reason="Turned off on the Nodes page")],
        )
        api.health_answer = {
            "overall_ok": True,
            "sections": [
                {
                    "id": "node_connection",
                    "title": "Connection",
                    "checks": [
                        {
                            "id": "node_disabled",
                            "label": "Turned off — no work is sent",
                            "ok": False,
                            "severity": "info",
                            "informational": True,
                        }
                    ],
                }
            ],
        }
        status = authed_page.locator("#node-n-off .nd-status")
        expect(status.locator(".pill")).to_have_text("Turned off")
        expect(status).not_to_contain_text("Turned off on the Nodes page")

        _open_node(authed_page, "n-off")
        # One plain line that says how to undo it, not the chip's words twice.
        state = authed_page.locator("#nodeOverview .markers-kv > div").nth(1)
        expect(state).to_have_text(
            'Turned offNo work goes to it and it isn\'t checked. To use it again, turn on "Send work to this node" '
            "on its Settings tab."
        )
        state.get_by_role("link", name="Settings tab").click()
        expect(authed_page.locator("#nodeSetEnabled")).to_be_focused()
        pane = _node_tab(authed_page, "health")
        expect(pane.locator(".nd-note")).to_have_text("Turned off — no work is sent.")
        expect(pane.locator(".readiness-bucket")).to_have_count(0)

    def test_an_unused_plex_database_node_says_where_to_pick_it(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, [_node("n-db", "plex-box", roles=["plex_db"])])
        _open_node(authed_page, "n-db")
        link = authed_page.locator("#nodeOverview").get_by_role(
            "link", name="Pick it on a Plex server's Connection tab"
        )
        expect(link).to_have_attribute("href", "/servers")

    def test_an_older_plex_helpers_log_tab_says_why_it_is_empty_without_an_error(
        self, authed_page: Page, app_url: str
    ) -> None:
        errors: list[str] = []
        authed_page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
        message = "This Plex database node is an older release and can't share its log. Update it to see its log here."
        api = _open_nodes(authed_page, app_url, [_node("n-old", "helper", roles=["plex_db"], legacy=True)])
        api.log_answer = {"lines": [], "message": message}
        _open_node(authed_page, "n-old")
        _node_tab(authed_page, "log")
        expect(authed_page.locator("#nodeLog")).to_have_text(message)
        assert errors == []
        expect(authed_page.locator("#nodeHealthSummary")).to_have_text("")

    def test_a_ready_card_says_how_many_setup_health_rows_to_fix(self, authed_page: Page, app_url: str) -> None:
        nodes = [
            _node("n-gpu", "gpu-box", to_fix={"must_fix": 1, "recommended": 2}),
            _node("n-new", "new-box", to_fix={"must_fix": 0, "recommended": 1}),
            _node("n-ok", "ok-box", to_fix={"must_fix": 0, "recommended": 0}),
            _node("n-off", "off-box", "offline", to_fix={"must_fix": 1, "recommended": 0}),
        ]
        _open_nodes(authed_page, app_url, nodes)

        gpu = authed_page.locator("#node-n-gpu")
        expect(gpu.locator(".nd-to-fix")).to_have_text("1 to fix")
        expect(gpu.locator(".nd-to-fix")).to_have_class("pill bad nd-to-fix")
        expect(gpu.locator(".nd-open")).to_have_text("Fix")
        expect(gpu.locator(".nd-open")).to_have_attribute("data-tab", "health")
        new = authed_page.locator("#node-n-new")
        expect(new.locator(".nd-to-fix")).to_have_text("1 to fix")
        expect(new.locator(".nd-to-fix")).to_have_class("pill warn nd-to-fix")
        expect(new.locator(".nd-open")).to_have_text("Open")
        expect(new.locator(".nd-open")).to_have_attribute("data-tab", "health")
        expect(authed_page.locator("#node-n-ok .nd-to-fix")).to_have_count(0)
        expect(authed_page.locator("#node-n-ok .nd-open")).to_have_attribute("data-tab", "overview")
        # The state chip already says what is wrong with a node that isn't ready.
        expect(authed_page.locator("#node-n-off .nd-to-fix")).to_have_count(0)

        watch_modal_shown(authed_page, "nodeModal")
        gpu.locator(".nd-open").click()
        expect_modal_shown(authed_page, "nodeModal")
        expect(authed_page.locator("#node-tab-health")).to_be_visible()

    def test_rows_show_roles_hardware_busy_and_who_uses_them(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())

        tower = authed_page.locator("#node-n-tower")
        expect(tower.locator(".nd-url")).to_have_text("http://tower.lan:9494")
        expect(tower.locator(".nd-chips")).to_contain_text("Worker")
        expect(tower.locator(".nd-chips")).to_contain_text("Quadro P5000")
        expect(tower.locator(".nd-chips")).to_contain_text("24 CPU")
        expect(tower.locator(".nd-chips")).to_contain_text("2 files running")
        expect(tower.locator(".nd-chips")).to_contain_text('used by worker group "GPU box"')
        expect(tower.locator(".nd-status")).to_contain_text(f"v{APP_VERSION} · seen")

        pc = authed_page.locator("#node-n-pc")
        expect(pc.locator(".nd-chips")).to_contain_text("Plex database")
        expect(pc.locator(".nd-chips")).to_contain_text("Windows")
        expect(pc.locator(".nd-chips")).to_contain_text('used by Plex server "Home"')
        expect(pc.locator(".nd-chips")).not_to_contain_text("Worker")
        expect(pc.locator(".nd-ico i")).to_have_class("bi bi-windows")

    def test_a_node_that_isnt_answering_shows_when_it_was_seen_not_its_old_hardware_or_idle(
        self, authed_page: Page, app_url: str
    ) -> None:
        """An offline card said "idle" beside the GPU and cores of its last answer, as if it were up and waiting."""
        _open_nodes(authed_page, app_url, _four_nodes())

        old = authed_page.locator("#node-n-old")
        expect(old.locator(".nd-status")).to_contain_text("seen 10 min ago")
        expect(old.locator(".nd-chips")).to_have_text("Worker")
        nuc = authed_page.locator("#node-n-nuc .nd-chips")
        expect(nuc).to_contain_text("8 CPU")
        expect(nuc).to_contain_text("idle")

        _open_node(authed_page, "n-old")
        overview = authed_page.locator("#nodeOverview")
        expect(overview).to_contain_text("Last answered10 min ago")
        expect(overview).not_to_contain_text("idle")
        expect(overview).not_to_contain_text("load")
        expect(overview).not_to_contain_text("free of")

    @pytest.mark.parametrize("count", [0, 4], ids=["no-nodes", "four-nodes"])
    def test_the_header_links_the_guide_whatever_the_list_holds(
        self, authed_page: Page, app_url: str, count: int
    ) -> None:
        _open_nodes(authed_page, app_url, _four_nodes()[:count])
        guide = authed_page.locator(".page-header").get_by_role("link", name="Nodes guide")
        expect(guide).to_have_attribute("href", "https://mediapreviewgenerator.dev/remote-nodes/")
        expect(guide).to_have_attribute("target", "_blank")

    def test_empty_list_explains_nodes_and_links_the_docs(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, [])
        empty = authed_page.locator(".nd-empty")
        expect(empty).to_contain_text("No nodes yet")
        expect(empty).to_contain_text("lend its GPU or CPU")
        expect(empty.locator("a")).to_have_attribute("href", "https://mediapreviewgenerator.dev/remote-nodes/")
        # Nothing to check yet: the button is hidden, not greyed out.
        expect(authed_page.locator("#nodesCheckNow")).to_be_hidden()
        watch_modal_shown(authed_page, "addNodeModal")
        empty.locator(".nd-add").click()
        expect_modal_shown(authed_page, "addNodeModal")

    def test_check_now_checks_every_node_in_one_request_and_says_checking_until_done(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.check_reads = 2
        api.after_check = {"n-old": {"state": "ready", "reason": ""}}
        button = authed_page.locator("#nodesCheckNow")

        button.click()

        expect(button).to_have_text("Checking…")
        expect(button).to_be_disabled()
        expect(authed_page.locator("#node-n-old .nd-status .pill:not(.nd-to-fix)")).not_to_have_text("✓ Ready")
        expect(button).to_have_text("Check again", timeout=10000)
        expect(button).to_be_enabled()
        expect(authed_page.locator("#node-n-old .nd-status .pill:not(.nd-to-fix)")).to_have_text("✓ Ready")
        assert [path for method, path, _ in api.calls if method == "POST"] == ["/nodes/check"]

    def test_check_now_that_fails_says_why(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        authed_page.route("**/api/nodes/check", lambda r: _fulfill_json(r, {"error": "Busy"}, 500))

        authed_page.locator("#nodesCheckNow").click()

        expect(authed_page.locator("#toastTitle")).to_have_text("Couldn't check the nodes")
        expect(authed_page.locator("#toastBody")).to_contain_text("Busy")

    def test_check_now_gives_focus_back_to_its_button_when_done(self, authed_page: Page, app_url: str) -> None:
        """Disabled while checking, the button dropped the focus to the page and never took it back."""
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.check_reads = 1
        button = authed_page.locator("#nodesCheckNow")
        button.focus()

        authed_page.keyboard.press("Enter")

        expect(button).to_have_text("Checking…")
        expect(button).to_have_text("Check again", timeout=10000)
        expect(button).to_be_focused()

    def test_check_now_says_how_often_nodes_are_checked_without_it(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        button = authed_page.locator("#nodesCheckNow")
        button.hover()
        tip = authed_page.locator(".tooltip.show")
        expect(tip).to_contain_text("checked every 30 seconds")
        expect(tip).to_contain_text("Checks every node now")

    def test_an_offline_card_says_check_again_doesnt_wait(self, authed_page: Page, app_url: str) -> None:
        nodes = [_node("n-off", "off-box", "offline", reason="Nothing answered."), _node("n-ok", "ok-box")]
        _open_nodes(authed_page, app_url, nodes)

        expect(authed_page.locator("#node-n-off .nd-status")).to_contain_text("Check again checks it at once.")
        expect(authed_page.locator("#node-n-ok .nd-status")).not_to_contain_text("Check again")

    def test_a_poll_under_way_does_not_undo_a_save(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, _four_nodes())
        _open_node(page, "n-tower")
        held = Held(page, "GET", "/api/nodes")
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        route = held.wait(page)
        old = {"nodes": [dict(n) for n in api.nodes], "app_version": APP_VERSION, "this_app": api.this_app}
        _node_tab(page, "settings")
        page.locator("#nodeSetName").fill("renamed")
        with page.expect_response(lambda r: r.request.method == "PUT"):
            page.locator("#nodeSettingsSave").click()
        expect(page.locator("#node-n-tower .nd-name")).to_have_text("renamed")

        _fulfill_json(route, old)

        page.wait_for_timeout(400)
        expect(page.locator("#node-n-tower .nd-name")).to_have_text("renamed", timeout=100)

    def test_list_is_polled(self, authed_page: Page, app_url: str) -> None:
        authed_page.clock.install()
        nodes = _four_nodes()
        _open_nodes(authed_page, app_url, nodes)
        nodes[3]["state"] = "ready"
        nodes[3]["reason"] = ""
        authed_page.clock.run_for(10_500)
        expect(authed_page.locator("#node-n-old .nd-status .pill:not(.nd-to-fix)")).to_have_text("✓ Ready")

    def test_the_url_hash_opens_that_node(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes(), path="/nodes#node-n-nuc")
        expect(authed_page.locator("#nodeModal")).to_be_visible()
        expect(authed_page.locator("#nodeModalName")).to_have_text("nuc")
        expect(authed_page.locator("#nodeModalState")).to_have_text("Access problem")

    def test_a_hash_with_a_tab_opens_that_tab(self, authed_page: Page, app_url: str) -> None:
        # The bell's "Fix key" links here.
        _open_nodes(authed_page, app_url, _four_nodes(), path="/nodes#node-n-tower/settings")
        expect(authed_page.locator("#node-tab-settings")).to_be_visible()
        expect(authed_page.locator("#nodeModalName")).to_have_text("tower")

    def test_the_bells_test_access_link_opens_media_and_runs_the_test(self, authed_page: Page, app_url: str) -> None:
        api = NodesApi(authed_page, _four_nodes())
        with authed_page.expect_response(lambda r: r.url.endswith("/test-access")):
            authed_page.goto(f"{app_url}/nodes#node-n-nuc/media/test")
        expect(authed_page.locator("#node-tab-media")).to_be_visible()
        assert [path for method, path, _ in api.calls if method == "POST"] == ["/nodes/n-nuc/test-access"]

    def test_fix_opens_the_tab_with_the_fix(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-nuc")
        expect(authed_page.locator("#node-tab-media")).to_be_visible()
        assert authed_page.evaluate("() => window.location.hash") == "#node-n-nuc"

    def test_settings_menu_opens_the_page(self, authed_page: Page, app_url: str) -> None:
        NodesApi(authed_page, [])
        authed_page.goto(f"{app_url}/")
        authed_page.locator("#navSettingsDropdown").hover()
        authed_page.locator("#navSettingsMenu .dropdown-item", has_text="Nodes").click()
        authed_page.wait_for_url(f"{app_url}/nodes")
        expect(authed_page.locator("#navSettingsDropdown")).to_have_class("nav-link dropdown-toggle active")
        expect(authed_page.locator('#navSettingsMenu .dropdown-item[href="/nodes"]')).to_have_attribute(
            "aria-current", "page"
        )

    def test_phone_width_fits(self, authed_page: Page, app_url: str) -> None:
        authed_page.set_viewport_size(PHONE)
        _open_nodes(authed_page, app_url, _four_nodes())
        assert authed_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        _open_node(authed_page, "n-tower")
        assert authed_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        _node_tab(authed_page, "media")
        expect(authed_page.locator("#nodeMediaEditor .nd-app")).to_be_visible()

    def test_on_a_phone_every_tab_shows_and_each_path_field_is_labelled(self, authed_page: Page, app_url: str) -> None:
        authed_page.set_viewport_size(PHONE)
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        width = authed_page.viewport_size["width"]
        for tab in ("overview", "media", "health", "log", "settings"):
            box = authed_page.locator(f'#nodeModal .sm-rail [data-tab="{tab}"]').bounding_box()
            assert box["x"] >= 0 and box["x"] + box["width"] <= width, tab
        _node_tab(authed_page, "media")
        row = authed_page.locator("#nodeMediaEditor .nd-map-row").first
        expect(row.locator(".nd-mini-app")).to_have_text("Path on this app")
        expect(row.locator(".nd-mini-app")).to_be_visible()
        expect(row.locator(".nd-mini-node")).to_have_text("Path on the node")
        expect(row.locator(".nd-mini-node")).to_be_visible()
        # On a wide screen the column headers say it once instead.
        authed_page.set_viewport_size(DESKTOP)
        expect(row.locator(".nd-mini-app")).to_be_hidden()

    def test_info_icons_follow_the_app_rule(self, authed_page: Page, app_url: str) -> None:
        nodes = _four_nodes()
        nodes[1]["legacy"] = True
        _open_nodes(authed_page, app_url, nodes)
        open_add_node(authed_page)
        icons = authed_page.evaluate(_AUDIT_JS)
        assert len(icons) >= 8
        for icon in icons:
            assert icon["hint"], icon
            if icon["hasDetail"]:
                assert icon["hint"].endswith(f" {MORE}") and icon["pointerClass"], icon
            else:
                assert "click for" not in icon["hint"].lower() and not icon["pointerClass"], icon


@pytest.mark.e2e
class TestThisAppRow:
    """This app's own machine is listed first, like a node, but it isn't one: nothing to open, edit or remove."""

    def test_it_comes_first_with_the_main_badge_hardware_and_who_uses_it(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        row = authed_page.locator(".nd-row").first
        expect(row).to_have_class(re.compile(r"\bnd-this-app\b"))
        expect(row.locator(".nd-name")).to_contain_text("This app")
        badge = row.locator(".nd-main")
        expect(badge).to_have_text("Main")
        assert "can't be edited or removed here" in (
            badge.get_attribute("data-bs-original-title") or badge.get_attribute("title") or ""
        )
        badge.focus()
        expect(authed_page.locator(".tooltip")).to_contain_text("keeps the queue and settings")
        chips = row.locator(".nd-chips")
        expect(chips).to_contain_text("RTX 4090")
        expect(chips).to_contain_text("16 CPU")
        expect(chips).to_contain_text("1 file running")
        expect(chips).to_contain_text('used by worker group "Local GPU"')
        expect(row.locator(".nd-status .pill")).to_have_text("✓ Running")
        expect(row.locator(".nd-status .pill")).to_have_class("pill ok")
        expect(row).to_have_attribute("data-tone", "ok")

    def test_an_lspci_gpu_name_shows_its_model_and_keeps_the_full_name_as_a_tip(
        self, authed_page: Page, app_url: str
    ) -> None:
        # Linux names Intel/AMD GPUs the lspci way; the whole name ran over the status column on a production server.
        full = "Intel Corporation Raptor Lake-S GT1 [UHD Graphics 770] (rev 04)"
        api = NodesApi(authed_page, _four_nodes())
        api.this_app["gpus"] = [{"device": "/dev/dri/renderD128", "name": full, "type": "INTEL", "status": "ok"}]
        authed_page.goto(f"{app_url}/nodes")
        chip = authed_page.locator(".nd-this-app .nd-chips .pill").first
        expect(chip).to_have_text("UHD Graphics 770")
        expect(chip).to_have_attribute("title", full)

    def test_it_has_a_workers_link_and_no_node_actions(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        row = authed_page.locator(".nd-this-app")
        expect(row.locator("button")).to_have_count(0)
        for name in ("Check again", "Edit", "Remove", "Open", "Fix", "Setup Health"):
            expect(row.get_by_text(name, exact=True)).to_have_count(0)
        assert row.get_attribute("id") is None and row.get_attribute("data-id") is None
        link = row.get_by_role("link", name="Workers settings for this app")
        expect(link).to_have_text("Workers")
        expect(link).to_have_attribute("href", "/settings#section-workers")
        # Its row isn't a node: the page asked /api/nodes for the list and nothing else.
        assert {(method, path) for method, path, _ in api.calls} == {("GET", "/nodes")}
        link.click()
        expect(authed_page).to_have_url(re.compile(r"/settings#section-workers$"))

    def test_with_no_nodes_the_explanation_still_shows_below_it(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, [])
        row = authed_page.locator(".nd-this-app")
        empty = authed_page.locator("#nodeList .nd-empty")
        expect(row).to_be_visible()
        expect(empty).to_contain_text("No nodes yet")
        assert empty.bounding_box()["y"] > row.bounding_box()["y"] + row.bounding_box()["height"]
        expect(authed_page.locator("#nodeList .nd-row")).to_have_count(0)
        expect(authed_page.locator("#nodesCheckNow")).to_be_hidden()

    def test_node_rows_below_it_still_open(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        expect(authed_page.locator("#nodeList .nd-row")).to_have_count(4)
        expect(authed_page.locator("#nodesCheckNow")).to_be_visible()
        modal = _open_node(authed_page, "n-tower")
        expect(modal.locator("#nodeModalName")).to_have_text("tower")

    def test_on_a_phone_it_fits_and_its_link_is_full_width(self, authed_page: Page, app_url: str) -> None:
        authed_page.set_viewport_size(PHONE)
        _open_nodes(authed_page, app_url, _four_nodes())
        assert authed_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        row = authed_page.locator(".nd-this-app")
        link = row.locator(".nd-workers")
        expect(link).to_be_visible()
        assert link.bounding_box()["width"] > row.bounding_box()["width"] * 0.8


@pytest.mark.e2e
class TestAddNode:
    def test_the_dialog_opens_with_the_cursor_in_the_address(self, authed_page: Page, app_url: str) -> None:
        """The name is optional (the node's own is used), so typing starts at the address."""
        _open_nodes(authed_page, app_url, _four_nodes()[:1])
        open_add_node(authed_page)
        expect(authed_page.locator("#addNodeUrl")).to_be_focused()

    def test_closing_the_dialog_gives_focus_back_to_add_node(self, authed_page: Page, app_url: str) -> None:
        """Opened from code, it gave focus back to the page itself: Tab started again from the top."""
        _open_nodes(authed_page, app_url, _four_nodes()[:1])
        open_add_node(authed_page)
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#addNodeModal")).to_be_hidden(timeout=5000)
        expect(authed_page.locator("#nodesAddBtn")).to_be_focused()

    @pytest.mark.parametrize("via", ["next_button", "enter_in_key"])
    def test_going_to_step_2_puts_the_cursor_in_its_first_field(
        self, authed_page: Page, app_url: str, via: str
    ) -> None:
        """Step 1's focused field or Next button hid under the focus, which fell to the page: Esc did nothing."""
        page = authed_page
        _open_nodes(page, app_url, [])
        modal = open_add_node(page)
        page.locator("#addNodeUrl").fill("http://nas.lan:9494")
        page.locator("#addNodeKey").fill("secret-key")
        page.locator("#addNodeConnect").click()
        expect(page.locator("#addNodeProbe")).to_contain_text("Connected")
        page.locator("#addNodeNext" if via == "next_button" else "#addNodeKey").focus()

        page.keyboard.press("Enter")

        expect(page.locator("#addNodeStep2")).to_be_visible()
        expect(page.locator("#addNodeStep2 .nd-app").first).to_be_focused()
        page.keyboard.press("Escape")
        expect(modal).to_be_hidden(timeout=5000)

    def test_connect_save_test_access_use_suggestion_and_save(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, _four_nodes()[:1])
        modal = open_add_node(page)
        expect(page.locator("#addNodeStepLabel")).to_have_text("Step 1 of 2")
        page.locator("#addNodeName").fill("nas")
        page.locator("#addNodeUrl").fill("http://nas.lan:9494")
        page.locator("#addNodeKey").fill("secret-key")
        expect(page.locator("#addNodeUrl")).to_have_attribute("placeholder", "http://host.lan:9494")
        expect(page.locator("#addNodeKey")).to_have_attribute("type", "password")

        page.locator("#addNodeConnect").click()

        probe = page.locator("#addNodeProbe")
        expect(probe).to_contain_text("Connected")
        expect(probe).to_contain_text(f"version {APP_VERSION} · same as this app")
        expect(probe).to_contain_text("GPU0 · Quadro P5000 · test decode ✓")
        expect(probe).to_contain_text("24 CPU cores")
        expect(probe).to_contain_text("41 GB free temp")
        expect(probe).to_contain_text("CPU on this GPU")
        expect(probe).to_contain_text("Vulkan reports no hardware GPU")
        assert api.bodies("POST", "/nodes/probe") == [{"url": "http://nas.lan:9494", "key": "secret-key"}]
        assert not api.bodies("POST", "/nodes"), "Connect must not save"

        next_btn = page.locator("#addNodeNext")
        expect(next_btn).to_have_text("Next: where it sees your media →")
        next_btn.click()

        expect(page.locator("#addNodeStep2")).to_be_visible()
        assert api.bodies("POST", "/nodes") == [
            {"name": "nas", "url": "http://nas.lan:9494", "key": "secret-key", "path_mappings": []}
        ]
        expect(page.locator("#addNodeStepLabel")).to_have_text("Step 2 of 2")
        expect(modal.locator(".nd-map-head h3")).to_have_text("Where nas sees your media")
        expect(page.locator("#addNodeCancel")).to_have_text("Finish later")
        # Pre-filled from the probe's suggested rows.
        editor = page.locator("#addNodeMappings")
        expect(editor.locator(".nd-app").first).to_have_value("/data/TV Shows")
        expect(editor.locator(".nd-node").first).to_have_value("/mnt/nas/tv")
        editor.locator(".nd-add-row").click()
        editor.locator(".nd-app").nth(1).fill("/data/Movies")
        editor.locator(".nd-node").nth(1).fill("/mnt/nas/Movies")

        api.test_answers = [
            {
                "libraries": [
                    _library("Movies", "/data/Movies", True, "/mnt/nas/Movies"),
                    _library(
                        "TV Shows",
                        "/data/TV Shows",
                        False,
                        "/mnt/nas/tv",
                        nearby={"/mnt/nas": ["Movies", "TV Shows", "downloads"]},
                        suggestion={"from": "/mnt/nas/tv", "to": "/mnt/nas/TV Shows"},
                    ),
                ]
            },
            {
                "libraries": [
                    _library("Movies", "/data/Movies", True, "/mnt/nas/Movies"),
                    _library("TV Shows", "/data/TV Shows", True, "/mnt/nas/TV Shows"),
                ]
            },
        ]
        editor.locator(".nd-test").click()

        rows = editor.locator(".nd-map-row")
        expect(rows.nth(0).locator(".nd-chip-slot")).to_have_text("✗ TV Shows 0/3")
        expect(rows.nth(1).locator(".nd-chip-slot")).to_have_text("✓ Movies 3/3")
        card = editor.locator('.nd-fail[data-library="TV Shows"]')
        expect(card).to_contain_text("TV Shows: not found on the node.")
        expect(card).to_contain_text("Tried /mnt/nas/tv/file0.mkv")
        expect(card).to_contain_text("Folders the node does see under /mnt/nas:")
        expect(card.locator(".pill")).to_have_text(["Movies", "TV Shows", "downloads"])
        assert api.bodies("POST", "/nodes/n-new/test-access") == [
            {
                "path_mappings": [
                    {"app_prefix": "/data/TV Shows", "node_prefix": "/mnt/nas/tv"},
                    {"app_prefix": "/data/Movies", "node_prefix": "/mnt/nas/Movies"},
                ]
            }
        ]
        save_evidence(modal.locator(".modal-content"), "nodes-add-step2-failed-library.png")

        with page.expect_response(lambda r: r.url.endswith("/test-access")):
            card.locator(".nd-use").click()

        expect(editor.locator(".nd-node").first).to_have_value("/mnt/nas/TV Shows")
        expect(rows.nth(0).locator(".nd-chip-slot")).to_have_text("✓ TV Shows 3/3")
        expect(editor.locator(".nd-map-results")).to_contain_text("The node sees every library, same files.")

        page.locator("#addNodeFinish").click()
        expect(modal).to_be_hidden(timeout=5000)
        assert api.bodies("PUT", "/nodes/n-new") == [
            {
                "path_mappings": [
                    {"app_prefix": "/data/TV Shows", "node_prefix": "/mnt/nas/TV Shows"},
                    {"app_prefix": "/data/Movies", "node_prefix": "/mnt/nas/Movies"},
                ],
                "edit_tag": "n-new-1",
            }
        ]
        expect(page.locator("#node-n-new")).to_be_visible()

    @staticmethod
    def _to_step_2(page: Page) -> None:
        page.locator("#addNodeUrl").fill("http://nas.lan:9494")
        page.locator("#addNodeKey").fill("secret-key")
        page.locator("#addNodeConnect").click()
        expect(page.locator("#addNodeProbe")).to_contain_text("Connected")
        page.locator("#addNodeNext").click()
        expect(page.locator("#addNodeStep2")).to_be_visible()

    @pytest.mark.parametrize("close", ["finish_later", "escape"])
    def test_finish_later_that_cannot_save_the_folders_says_so(
        self, authed_page: Page, app_url: str, close: str
    ) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, [])
        open_add_node(page)
        self._to_step_2(page)
        node = api.nodes[-1]
        node["edit_tag"] = "changed-elsewhere"

        if close == "escape":
            page.keyboard.press("Escape")
        else:
            page.locator("#addNodeCancel").click()

        expect(page.locator("#toastTitle")).to_contain_text(f"Couldn't save the folder mappings for {node['name']}")
        expect(page.locator("#toastBody")).to_contain_text(
            f"{CHANGED_ELSEWHERE.rstrip('.')}. The node is saved: add the folders on its Media tab."
        )

    def test_editing_the_address_drops_the_check_under_way(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        _open_nodes(page, app_url, [])
        held = Held(page, "POST", "/nodes/probe")
        open_add_node(page)
        page.locator("#addNodeUrl").fill("http://nas.lan:9494")
        page.locator("#addNodeKey").fill("k")
        page.locator("#addNodeConnect").click()
        route = held.wait(page)

        page.locator("#addNodeUrl").fill("http://other.lan:9494")

        expect(page.locator("#addNodeConnect")).to_be_enabled()
        with page.expect_response(lambda r: r.url.endswith("/api/nodes/probe")):
            _fulfill_json(route, {"ok": True, "info": _probe_info()})
        page.wait_for_timeout(400)
        expect(page.locator("#addNodeProbe")).to_be_hidden()
        expect(page.locator("#addNodeNext")).to_be_hidden()

    def test_finish_later_keeps_the_rows_shown_in_step_2(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, [])
        open_add_node(page)
        self._to_step_2(page)
        expect(page.locator("#addNodeMappings .nd-app").first).to_have_value("/data/TV Shows")

        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/api/nodes/n-new")):
            page.locator("#addNodeCancel").click()

        expect(page.locator("#addNodeModal")).to_be_hidden(timeout=5000)
        assert api.bodies("PUT", "/nodes/n-new") == [
            {"path_mappings": [{"app_prefix": "/data/TV Shows", "node_prefix": "/mnt/nas/tv"}], "edit_tag": "n-new-1"}
        ]

    @pytest.mark.parametrize("close", ["finish_later", "escape"])
    def test_finish_later_with_a_half_filled_row_says_so_instead_of_dropping_every_row(
        self, authed_page: Page, app_url: str, close: str
    ) -> None:
        """A row with one side filled in made Finish later and Esc save nothing, the suggested rows included, without a
        word; Save refuses the same row with "Fill in both paths, or remove the row."."""
        page = authed_page
        api = _open_nodes(page, app_url, [])
        open_add_node(page)
        self._to_step_2(page)
        editor = page.locator("#addNodeMappings")
        editor.locator(".nd-add-row").click()
        editor.locator(".nd-app").nth(1).fill("/data/Movies")

        if close == "escape":
            page.keyboard.press("Escape")
        else:
            page.locator("#addNodeCancel").click()

        expect(editor.locator(".nd-map-error")).to_have_text("Fill in both paths, or remove the row.")
        expect(editor.locator(".nd-node").nth(1)).to_be_focused()
        expect(page.locator("#addNodeModal")).to_be_visible()
        assert not api.bodies("PUT", "/nodes/n-new")

        editor.locator(".nd-node").nth(1).fill("/mnt/nas/Movies")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/api/nodes/n-new")):
            page.locator("#addNodeCancel").click()
        expect(page.locator("#addNodeModal")).to_be_hidden(timeout=5000)
        assert api.bodies("PUT", "/nodes/n-new") == [
            {
                "path_mappings": [
                    {"app_prefix": "/data/TV Shows", "node_prefix": "/mnt/nas/tv"},
                    {"app_prefix": "/data/Movies", "node_prefix": "/mnt/nas/Movies"},
                ],
                "edit_tag": "n-new-1",
            }
        ]

    def test_step_2_with_servers_but_no_libraries_says_to_refresh_them(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, [])
        api.probe_answer["info"]["suggested_path_mappings"] = []
        api.probe_answer["info"]["media_setup"] = {"servers": 1, "libraries": 0}
        open_add_node(page)
        self._to_step_2(page)

        note = page.locator("#addNodeMappings .nd-map-note")
        expect(note).to_contain_text("No server has libraries loaded yet. Refresh libraries on Servers first.")
        expect(note.get_by_role("link", name="Refresh libraries on Servers")).to_have_attribute("href", "/servers")
        expect(page.locator("#addNodeMappings")).not_to_contain_text("Add a media server")

    def test_plex_database_node_skips_the_media_step(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        modal = open_add_node(authed_page)
        api.probe_answer = {
            "ok": True,
            "info": {
                **_probe_info(roles=["plex_db"]),
                "worker": None,
                "version_match": None,
                "suggested_path_mappings": [],
            },
        }
        api.probe_answer["info"]["plex_db"] = {"config_dir": "C:\\Plex", "db_present": True}
        authed_page.locator("#addNodeUrl").fill("http://pc:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeProbe")).to_contain_text("✓ Database found")
        # The node's own name fills an empty Name field.
        expect(authed_page.locator("#addNodeName")).to_have_value("tower")
        expect(authed_page.locator("#addNodeStepLabel")).to_have_text("")
        expect(authed_page.locator("#addNodeNext")).to_have_text("Add node")

        authed_page.locator("#addNodeNext").click()

        expect(modal).to_be_hidden(timeout=5000)
        assert api.bodies("POST", "/nodes")[0]["name"] == "tower"
        assert not [c for c in api.calls if c[1].endswith("/test-access")]

    def test_a_container_id_for_a_name_gives_way_to_the_address(self, authed_page: Page, app_url: str) -> None:
        # A container started without NODE_NAME reports Docker's hostname: the container id.
        api = _open_nodes(authed_page, app_url, [])
        open_add_node(authed_page)
        info = _probe_info()
        info["node"]["name"] = "3f2a9c1b7d4e"
        api.probe_answer = {"ok": True, "info": info}
        authed_page.locator("#addNodeUrl").fill("http://gpu-box.lan:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeName")).to_have_value("gpu-box.lan")

    def test_version_mismatch_warns_update_needed(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node(authed_page)
        api.probe_answer = {"ok": True, "info": _probe_info(version="5.1.0", version_match=False)}
        authed_page.locator("#addNodeUrl").fill("http://nas:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        probe = authed_page.locator("#addNodeProbe")
        expect(probe.locator(".pill.warn").first).to_have_text("Update needed")
        expect(probe).to_contain_text(f"version 5.1.0; this app is {APP_VERSION}")

    @pytest.mark.parametrize(
        ("kind", "text"),
        [
            (
                "auth",
                "Key refused. Copy the key again from the node's log (Docker) or node.json (Windows and macOS, where the installer also prints it), or use the NODE_KEY (or AGENT_TOKEN) you set.",
            ),
            ("unreachable", "Nothing answered at this address. Check the address and port"),
            ("protocol", "not as a node this app can use. Update the node"),
            ("request", "didn't accept the request"),
        ],
    )
    def test_probe_errors_are_plain_words(self, authed_page: Page, app_url: str, kind: str, text: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node(authed_page)
        error = {"kind": kind, "message": "raw detail"}
        if kind == "unreachable":
            error["advice"] = unreachable_advice("", "http://nas:9494")
        api.probe_answer = {"ok": False, "error": error}
        authed_page.locator("#addNodeUrl").fill("http://nas:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text(text)
        expect(authed_page.locator("#addNodeNext")).to_be_hidden()

    @pytest.mark.parametrize(
        ("url", "kind", "reason", "text"),
        [
            ("http://nas:9494", "protocol", "this_app", "This address is this app itself, not a node."),
            ("http://nas:8080", "protocol", "other_app", "This address is another copy of this app, not a node."),
            ("http://nas:80", "protocol", "web_page", "This address answers with a web page, not a node."),
            ("http://nas:8096", "protocol", "not_a_node", "Something else answers at this address, not a node."),
            ("https://nas:9494", "unreachable", "tls", "It doesn't answer over https."),
            (
                "https://nas.lan",
                "unreachable",
                "tls_certificate",
                "It answers over https, but this app doesn't trust its certificate",
            ),
            ("https://nas:9494", "unreachable", "timeout", "No answer over https in time."),
            ("http://nass.lan:9494", "unreachable", "dns", "Can't find nass.lan."),
            ("http://nas:9495", "unreachable", "refused", "Nothing is listening on that port."),
            (
                "http://proxy.lan/node",
                "unreachable",
                "rate_limited",
                "holding back requests from this address after too many wrong keys. Wait a minute",
            ),
        ],
        ids=[
            "this-app",
            "other-app",
            "web-page",
            "not-a-node",
            "https",
            "https-certificate",
            "https-timeout",
            "dns",
            "refused",
            "rate-limited",
        ],
    )
    def test_probe_errors_say_what_to_check(
        self, authed_page: Page, app_url: str, url: str, kind: str, reason: str, text: str
    ) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node(authed_page)
        error = {"kind": kind, "message": "raw detail", "reason": reason}
        if kind == "unreachable":
            # The app sends what to check with the error; the page shows it as sent.
            error["advice"] = unreachable_advice(reason, url)
        api.probe_answer = {"ok": False, "error": error}
        authed_page.locator("#addNodeUrl").fill(url)
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text(text)
        expect(authed_page.locator("#addNodeError")).not_to_contain_text("Update the node")

    def test_a_node_on_another_protocol_names_both_versions(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node(authed_page)
        message = f"This node runs version 9.10.0 and this app runs {APP_VERSION}, and they don't speak the same node"
        api.probe_answer = {"ok": False, "error": {"kind": "protocol", "message": message, "node_version": "9.10.0"}}
        authed_page.locator("#addNodeUrl").fill("http://nas:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text(message)

    def test_missing_fields_are_flagged_inline(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node(authed_page)
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeUrl")).to_have_class("form-control font-monospace is-invalid")
        expect(authed_page.locator("#addNodeError")).to_contain_text("Enter the node's address")
        assert not api.bodies("POST", "/nodes/probe")

    def test_already_added_node_is_named(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node(authed_page)
        api.create_answer = (409, {"error": "already added", "node_id": "n-tower", "name": "tower"})
        authed_page.locator("#addNodeUrl").fill("http://nas:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        authed_page.locator("#addNodeNext").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text('This node is already added as "tower"')
        expect(authed_page.locator("#addNodeStep1")).to_be_visible()

    def test_probe_of_a_node_already_added_says_so_before_saving(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node(authed_page)
        api.probe_answer = {"ok": True, "info": {**_probe_info(), "already_added": {"id": "n-1", "name": "tower"}}}
        authed_page.locator("#addNodeUrl").fill("http://nas:9494")
        authed_page.locator("#addNodeKey").fill("k")
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text('This node is already added as "tower"')
        expect(authed_page.locator("#addNodeNext")).to_be_hidden()
        assert not api.bodies("POST", "/nodes")


@pytest.mark.e2e
class TestNodeDialog:
    def test_overview_shows_hardware_and_rescans_gpus(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        overview = authed_page.locator("#nodeOverview")
        expect(overview).to_contain_text("✓ Ready")
        expect(overview).to_contain_text("same as this app")
        expect(overview).to_contain_text("24 cores · load 3.1")
        expect(overview).to_contain_text("40 GB free of 64 GB")
        expect(overview).to_contain_text("2 files running")
        expect(authed_page.locator("#nodeGpuList")).to_contain_text("Quadro P5000")
        expect(authed_page.locator("#nodeGpuList")).to_contain_text("✓ Working")

        authed_page.locator("#nodeRescanGpus").click()

        expect(authed_page.locator("#nodeRescanResult")).to_have_text("Found 1 working GPU")
        expect(authed_page.locator("#nodeGpuList")).to_contain_text("RTX 4070")
        assert api.bodies("POST", "/nodes/n-tower/rescan-gpus") == [None]

    @pytest.mark.parametrize("state", ["offline", "duplicate"])
    def test_a_node_not_answering_as_itself_shows_its_gpus_without_saying_they_work(
        self, authed_page: Page, app_url: str, state: str
    ) -> None:
        """An offline node's Overview said its last answer's GPU was "✓ Working", with Rescan GPUs ready to press."""
        nodes = _four_nodes()
        nodes[3]["state"] = state
        _open_nodes(authed_page, app_url, nodes)
        _open_node(authed_page, "n-old")
        gpus = authed_page.locator("#nodeGpuList")
        expect(gpus).to_contain_text("GTX 1650")
        expect(gpus).not_to_contain_text("Working")
        expect(authed_page.locator("#nodeRescanGpus")).to_be_disabled()

    @pytest.mark.parametrize(
        ("vulkan_ok", "shown"), [(True, True), (False, False)], ids=["vulkan-fine", "vulkan-already-says"]
    )
    def test_a_saved_nodes_gpu_says_when_credits_text_runs_on_the_cpu(
        self, authed_page: Page, app_url: str, vulkan_ok: bool, shown: bool
    ) -> None:
        nodes = _four_nodes()
        nodes[3].update(state="ready", reason="", last_seen=time.time() - 2)
        nodes[3]["gpus"] = [
            {
                **nodes[3]["gpus"][0],
                "vulkan": {"ok": vulkan_ok, "title": "", "why": "", "fix": ""},
                "credit_text": {"on_gpu": False, "reason": "Text read on this GPU was not accurate"},
            }
        ]
        _open_nodes(authed_page, app_url, nodes)
        _open_node(authed_page, "n-old")

        gpus = authed_page.locator("#nodeGpuList")
        expect(gpus).to_contain_text("GTX 1650")
        line = gpus.get_by_text("Credits text: CPU")
        expect(line).to_have_count(1 if shown else 0)
        if shown:
            expect(gpus).to_contain_text("Text read on this GPU was not accurate")

    def test_rescan_is_ready_again_once_the_node_answers(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-old")
        expect(authed_page.locator("#nodeRescanGpus")).to_be_disabled()
        api.nodes[3] = {**api.nodes[3], "state": "ready", "reason": "", "last_seen": time.time() - 2}
        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(authed_page.locator("#nodeGpuList")).to_contain_text("✓ Working")
        expect(authed_page.locator("#nodeRescanGpus")).to_be_enabled()

    def test_a_poll_keeps_the_focus_on_the_overview_so_esc_still_closes_the_dialog(
        self, authed_page: Page, app_url: str
    ) -> None:
        """Every poll rewrote the Overview under the focused link: focus fell to the page and Esc did nothing."""
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-nuc")
        _node_tab(authed_page, "overview")
        link = authed_page.locator("#nodeOverview a", has_text="Add it to a worker group")
        link.focus()
        api.nodes[2] = {**api.nodes[2], "cpu": {**api.nodes[2]["cpu"], "load1": 2.5}}

        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

        expect(authed_page.locator("#nodeOverview")).to_contain_text("load 2.5")
        expect(link).to_be_focused()
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)

    @pytest.mark.parametrize(
        ("status", "toast"),
        [(404, "tower was removed"), (502, "tower didn't answer")],
        ids=["removed", "unreachable"],
    )
    def test_a_late_rescan_answer_stays_out_of_the_next_nodes_dialog(
        self, authed_page: Page, app_url: str, status: int, toast: str
    ) -> None:
        page = authed_page
        _open_nodes(page, app_url, _four_nodes())
        held = Held(page, "POST", "/n-tower/rescan-gpus")
        _open_node(page, "n-tower")
        page.locator("#nodeRescanGpus").click()
        route = held.wait(page)
        page.locator("#nodeModal .btn-close").first.click()
        expect(page.locator("#nodeModal")).to_be_hidden()
        _open_node(page, "n-nuc")

        _fulfill_json(route, {"error": "tower didn't answer"}, status)

        expect(page.locator("#toastBody")).to_contain_text(toast)
        expect(page.locator("#nodeModal")).to_be_visible()
        expect(page.locator("#nodeRescanResult")).to_have_text("")
        expect(page.locator("#nodeRescanGpus")).to_be_enabled()

    def test_a_shown_rescan_result_is_gone_on_the_next_node(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        _open_nodes(page, app_url, _four_nodes())
        _open_node(page, "n-tower")
        page.locator("#nodeRescanGpus").click()
        expect(page.locator("#nodeRescanResult")).to_have_text("Found 1 working GPU")
        page.locator("#nodeModal .btn-close").first.click()
        expect(page.locator("#nodeModal")).to_be_hidden()

        _open_node(page, "n-nuc")

        expect(page.locator("#nodeRescanResult")).to_have_text("")

    def test_rescan_of_a_node_that_does_not_answer_says_so_in_red(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.rescan_answer = (502, {"error": "Couldn't ask tower: http://tower.lan:9494 didn't answer"})
        _open_node(authed_page, "n-tower")
        authed_page.locator("#nodeRescanGpus").click()
        result = authed_page.locator("#nodeRescanResult")
        expect(result).to_have_text("Couldn't ask tower: http://tower.lan:9494 didn't answer")
        expect(result).to_have_class("sm-tres bad")

    def test_rescan_does_not_count_a_gpu_that_failed_its_test(self, authed_page: Page, app_url: str) -> None:
        nodes = _four_nodes()
        api = _open_nodes(authed_page, app_url, nodes)
        failed = {"type": "NVIDIA", "device": "cuda:0", "name": "Quadro P5000", "status": "failed"}
        api.rescan_answer = (200, {**nodes[0], "gpus": [failed]})
        _open_node(authed_page, "n-tower")
        authed_page.locator("#nodeRescanGpus").click()
        result = authed_page.locator("#nodeRescanResult")
        expect(result).to_have_text("No working GPU found · 1 not working")
        expect(result).to_have_class("sm-tres warn")

    def test_plex_database_node_has_no_media_tab(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-pc")
        expect(authed_page.locator('#nodeModal [data-tab="media"]')).to_be_hidden()
        expect(authed_page.locator("#nodeGpuSection")).to_be_hidden()

    def test_media_tab_saves_mappings(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        expect(pane.locator(".nd-node").first).to_have_value("/mnt/nas/Movies")
        pane.locator(".nd-node").first.fill("/mnt/media/Movies")
        expect(authed_page.locator("#nodeMediaResult")).to_have_text("Not saved yet")
        authed_page.locator("#nodeSaveMappings").click()
        expect(authed_page.locator("#nodeMediaResult")).to_have_text("Saved")
        assert api.bodies("PUT", "/nodes/n-tower") == [
            {
                "path_mappings": [{"app_prefix": "/data/Movies", "node_prefix": "/mnt/media/Movies"}],
                "edit_tag": "n-tower-1",
            }
        ]

    def test_a_node_with_no_rows_gets_the_library_folders_suggested(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [_node("n-nas", "nas")])
        api.suggest_answer = {
            "path_mappings": [{"app_prefix": "/data/Movies", "node_prefix": "/data/Movies"}],
            "media_setup": {"servers": 1, "libraries": 1},
        }
        _open_node(authed_page, "n-nas")
        pane = _node_tab(authed_page, "media")

        expect(pane.locator(".nd-app").first).to_have_value("/data/Movies")
        expect(pane.locator(".nd-node").first).to_have_value("/data/Movies")
        expect(authed_page.locator("#nodeMediaResult")).to_have_text("Suggested from your libraries. Not saved yet")
        # Nothing typed, so closing loses nothing and doesn't ask.
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        assert not api.bodies("PUT", "/nodes/n-nas")

    def test_test_access_with_servers_but_no_libraries_says_to_refresh_them(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.test_answers = [{"libraries": [], "media_setup": {"servers": 2, "libraries": 0}}]
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        pane.locator(".nd-test").click()

        note = pane.locator(".nd-map-note")
        expect(note).to_contain_text(
            "No libraries to test yet. No server has libraries loaded yet. Refresh libraries on Servers first."
        )
        expect(note.get_by_role("link", name="Refresh libraries on Servers")).to_have_attribute("href", "/servers")

    def test_closing_the_dialog_gives_focus_back_to_the_nodes_button_even_after_a_poll(
        self, authed_page: Page, app_url: str
    ) -> None:
        """Focus went to the page itself, and a poll replaced the button while the dialog was open."""
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        api.nodes[0] = {**api.nodes[0], "busy": 1}
        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(authed_page.locator("#node-n-tower .nd-chips")).to_contain_text("1 file running")

        authed_page.keyboard.press("Escape")

        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        expect(authed_page.locator("#node-n-tower .nd-open")).to_be_focused()

    def test_a_poll_keeps_rows_that_didnt_change_and_the_focus_of_one_that_did(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        authed_page.evaluate("document.querySelector('#node-n-old')._kept = true")
        authed_page.locator("#node-n-tower .nd-open").focus()
        api.nodes[0] = {**api.nodes[0], "busy": 1}
        api.nodes[2] = {**api.nodes[2], "reason": "Movies not found at /media/movies"}
        api.nodes.append(_node("n-new", "new-box"))

        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

        expect(authed_page.locator("#node-n-tower .nd-chips")).to_contain_text("1 file running")
        expect(authed_page.locator("#node-n-nuc .nd-status")).to_contain_text("Movies not found at /media/movies")
        expect(authed_page.locator("#node-n-new")).to_be_visible()
        expect(authed_page.locator("#node-n-tower .nd-open")).to_be_focused()
        # Seen 10 minutes ago both times: nothing on its row changed, so it is the same element.
        assert authed_page.evaluate("document.querySelector('#node-n-old')._kept") is True
        ids = authed_page.locator("#nodeList > .nd-row").evaluate_all("rows => rows.map((r) => r.dataset.id)")
        assert ids == ["n-tower", "n-pc", "n-nuc", "n-old", "n-new"]

    def test_closing_with_unsaved_mappings_asks_first(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        pane.locator(".nd-node").first.fill("/mnt/media/Movies")
        _node_tab(authed_page, "overview")

        authed_page.keyboard.press("Escape")
        foot = authed_page.locator("#nodeDiscardFoot")
        expect(foot).to_be_visible()
        expect(foot).to_contain_text("Discard the unsaved mappings?")
        expect(authed_page.locator("#node-tab-media")).to_be_visible()
        expect(authed_page.locator("#nodeModal")).to_be_visible()

        authed_page.locator("#nodeKeepEditing").click()
        expect(foot).to_be_hidden()
        expect(pane.locator(".nd-node").first).to_have_value("/mnt/media/Movies")

        authed_page.locator("#nodeModal .btn-close").click()
        authed_page.locator("#nodeDiscardConfirm").click()
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)

    def test_focus_stays_in_the_dialog_after_a_button_finishes(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        authed_page.locator("#nodeRescanGpus").click()
        expect(authed_page.locator("#nodeRescanResult")).to_have_text("Found 1 working GPU")
        assert authed_page.evaluate("() => !!document.activeElement.closest('#nodeModal')")
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)

    def test_saving_mappings_that_fix_access_updates_the_setup_health_badge(
        self, authed_page: Page, app_url: str
    ) -> None:
        """The header turned Ready after the save and its Test access, while the Setup Health badge kept its 1."""
        api = _open_nodes(authed_page, app_url, _four_nodes())
        problem = {"id": "node_access_problem", "label": "nuc couldn't see files it was sent", "ok": False}
        api.health_answer = {
            "overall_ok": False,
            "sections": [
                {"id": "node_media_access", "title": "Media access", "checks": [{**problem, "severity": "critical"}]}
            ],
        }
        _open_node(authed_page, "n-nuc")
        badge = authed_page.locator("#nodeHealthTabBadge")
        expect(badge).to_have_text("1")
        pane = _node_tab(authed_page, "media")
        pane.locator(".nd-add-row").click()
        pane.locator(".nd-app").last.fill("/data/TV Shows")
        pane.locator(".nd-node").last.fill("/media/tv")
        api.test_answers = [{"libraries": [_library("TV Shows", "/data/TV Shows", True, "/media/tv")]}]
        api.health_answer = {"overall_ok": True, "sections": []}

        authed_page.locator("#nodeSaveMappings").click()

        expect(pane).to_contain_text("The node sees every library, same files.")
        expect(badge).to_be_hidden()

    @pytest.mark.parametrize(
        "health",
        [_health(KEY_ACCEPTED), _health({**KEY_ACCEPTED, "id": "node_reachable", "label": "nuc answers"}, KEY_REFUSED)],
        ids=["all_good_closed_last", "must_fix_open_then_all_good"],
    )
    def test_shift_tab_on_setup_health_stays_in_the_dialog(self, authed_page: Page, app_url: str, health: dict) -> None:
        """Bootstrap's focus trap sent Shift+Tab to the last bucket's <details>, which can't take focus: the keyboard
        stayed on the page behind the dialog and Esc no longer closed it."""
        api = _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc")])
        api.health_answer = health
        _open_node(authed_page, "n-nuc")
        pane = _node_tab(authed_page, "health")
        expect(pane.locator("details.readiness-bucket[data-tier='ok']")).to_have_count(1)
        authed_page.locator("#nodeModal .btn-close").focus()

        authed_page.keyboard.press("Shift+Tab")

        assert _focus_in_dialog(authed_page, "nodeModal")
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)

    @pytest.mark.parametrize(
        ("fix_tab", "focused"),
        [
            ("settings", "#nodeSetName"),
            ("media", "#node-tab-media .nd-app >> nth=0"),
            ("overview", "#nodeModal"),
        ],
    )
    def test_a_setup_health_fix_on_another_tab_keeps_the_focus_in_the_dialog(
        self, authed_page: Page, app_url: str, fix_tab: str, focused: str
    ) -> None:
        """The clicked Fix hid with its tab and focus fell to the page, where Esc no longer closes the dialog."""
        api = _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc", "key_refused")])
        api.health_answer = _health({**KEY_REFUSED, "fix_tab": fix_tab, "fix_label": "Fix it"})
        _open_node(authed_page, "n-nuc")
        pane = _node_tab(authed_page, "health")
        pane.locator(".nd-health-fix").focus()

        authed_page.keyboard.press("Enter")

        expect(authed_page.locator(f"#node-tab-{fix_tab}")).to_be_visible()
        expect(authed_page.locator(focused)).to_be_focused()
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)

    @pytest.mark.parametrize(
        ("label", "field", "focused"),
        [
            ("Change the key", "key", "#nodeSetKey"),
            ("Type the key again", "key", "#nodeSetKey"),
            ("Check the address", "url", "#nodeSetUrl"),
            ("Open Settings", None, "#nodeSetName"),
        ],
    )
    def test_a_setup_health_fix_focuses_the_field_it_names(
        self, authed_page: Page, app_url: str, label: str, field: str | None, focused: str
    ) -> None:
        """The key and address fixes put the cursor in Name, a field nobody was asked to change."""
        api = _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc", "key_refused")])
        row = {**KEY_REFUSED, "fix_label": label}
        api.health_answer = _health({**row, "fix_field": field} if field else row)
        _open_node(authed_page, "n-nuc")
        pane = _node_tab(authed_page, "health")

        pane.locator(".nd-health-fix").click()

        expect(authed_page.locator("#node-tab-settings")).to_be_visible()
        expect(authed_page.locator(focused)).to_be_focused()

    @pytest.mark.parametrize(
        ("rows", "removed", "focused"),
        [
            (2, 0, ".nd-remove >> nth=0"),
            (2, 1, ".nd-remove >> nth=0"),
            (3, 1, ".nd-remove >> nth=1"),
            (1, 0, ".nd-add-row"),
        ],
        ids=["first_of_two", "last_of_two", "middle_of_three", "only_row"],
    )
    def test_removing_a_mapping_row_gives_the_focus_to_its_neighbour(
        self, authed_page: Page, app_url: str, rows: int, removed: int, focused: str
    ) -> None:
        """The removed row's button took the focus with it, to the page: Esc no longer reached the dialog."""
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        for _ in range(rows - 1):
            pane.locator(".nd-add-row").click()
        pane.locator(".nd-map-row").nth(removed).locator(".nd-app").fill(f"/data/removed-{removed}")
        pane.locator(".nd-remove").nth(removed).focus()

        authed_page.keyboard.press("Enter")

        expect(pane.locator(".nd-map-row")).to_have_count(max(1, rows - 1))
        expect(pane.locator(f"[value='/data/removed-{removed}']")).to_have_count(0)
        expect(pane.locator(focused)).to_be_focused()
        # Esc reaches the dialog: with an unsaved edit it asks before closing.
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeDiscardFoot")).to_be_visible()

    @pytest.mark.parametrize(
        ("tab", "field"),
        [("settings", "#nodeSetUrl"), ("media", "#node-tab-media .nd-node >> nth=0")],
    )
    def test_keep_editing_gives_the_focus_back_to_the_field_being_edited(
        self, authed_page: Page, app_url: str, tab: str, field: str
    ) -> None:
        """The discard bar hid under the focus, which fell to the page: a second Esc did nothing."""
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, tab)
        authed_page.locator(field).focus()
        authed_page.keyboard.type("x")
        # Asked from another tab, the bar opens the tab holding the edits.
        _node_tab(authed_page, "overview")
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeKeepEditing")).to_be_focused()

        authed_page.keyboard.press("Enter")

        expect(authed_page.locator("#nodeDiscardFoot")).to_be_hidden()
        expect(authed_page.locator(field)).to_be_focused()
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeDiscardFoot")).to_be_visible()

    def test_saving_the_right_key_clears_the_setup_health_badge(self, authed_page: Page, app_url: str) -> None:
        """The header turned Ready after the save, while the Setup Health badge kept its red 1 and its pane still said
        the key was refused, until the dialog was opened again."""
        api = _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc", "key_refused", reason="nuc refused the key.")])
        api.health_answer = _health(KEY_REFUSED)
        _open_node(authed_page, "n-nuc")
        badge = authed_page.locator("#nodeHealthTabBadge")
        expect(badge).to_have_text("1")
        _node_tab(authed_page, "settings")
        api.nodes[0].update(state="ready", reason="")
        api.health_answer = _health(KEY_ACCEPTED)

        authed_page.locator("#nodeSetKey").fill("the-right-key-1234567890")
        authed_page.locator("#nodeSettingsSave").click()

        expect(authed_page.locator("#nodeSettingsResult")).to_have_text("Saved")
        expect(badge).to_have_class("sm-nb d-none")
        expect(authed_page.locator("#nodeHealthBody")).to_contain_text("The node accepts this app's key")

    def test_a_poll_that_changes_the_nodes_state_reads_setup_health_again(
        self, authed_page: Page, app_url: str
    ) -> None:
        """A key fixed on the node's side: the header turned Ready on the next poll, its badge kept the old count."""
        api = _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc", "key_refused", reason="nuc refused the key.")])
        api.health_answer = _health(KEY_REFUSED)
        _open_node(authed_page, "n-nuc")
        badge = authed_page.locator("#nodeHealthTabBadge")
        expect(badge).to_have_text("1")
        reads = len(api.bodies("GET", "/nodes/n-nuc/health"))
        api.nodes[0].update(state="ready", reason="")
        api.health_answer = _health(KEY_ACCEPTED)

        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

        expect(authed_page.locator("#nodeModalState")).to_contain_text("Ready")
        expect(badge).to_have_class("sm-nb d-none")
        assert len(api.bodies("GET", "/nodes/n-nuc/health")) == reads + 1
        # A poll that finds the same state doesn't check again. The new name is drawn in the same step that would
        # send the check, so once it shows, one round trip to the page has delivered any request made.
        api.nodes[0]["name"] = "nuc-renamed"
        authed_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(authed_page.locator("#nodeModalName")).to_have_text("nuc-renamed")
        authed_page.evaluate("1")
        assert len(api.bodies("GET", "/nodes/n-nuc/health")) == reads + 1

    @pytest.mark.parametrize(
        ("state", "text"),
        [
            ("ready", "No GPU found. CPU work still runs on this node."),
            ("gpu_lost", "No GPU found. CPU work still runs on this node."),
            ("offline", "No GPU found."),
            ("connecting", "No GPU found."),
            ("disabled", "No GPU found."),
            ("update_needed", "No GPU found."),
            ("no_ffmpeg", "No GPU found."),
            ("temp_problem", "No GPU found."),
            ("key_refused", "No GPU found."),
            ("duplicate", "No GPU found."),
            ("access_problem", "No GPU found."),
        ],
    )
    def test_a_node_without_a_gpu_says_cpu_work_runs_only_when_it_gets_work(
        self, authed_page: Page, app_url: str, state: str, text: str
    ) -> None:
        """Beside "Offline", "Turned off" or "FFmpeg missing", "CPU work still runs on this node" wasn't true."""
        _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc", state, enabled=state != "disabled")])
        _open_node(authed_page, "n-nuc")
        _node_tab(authed_page, "overview")
        expect(authed_page.locator("#nodeGpuList")).to_have_text(text)

    def test_closing_with_unsaved_settings_asks_first(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeSetName").fill("tower-2")
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeDiscardFoot")).to_contain_text("Discard the unsaved settings?")
        expect(authed_page.locator("#nodeModal")).to_be_visible()

    def test_saved_mappings_close_without_asking_and_are_tested(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        pane.locator(".nd-node").first.fill("/mnt/media/Movies")
        with authed_page.expect_response(lambda r: r.url.endswith("/test-access")):
            authed_page.locator("#nodeSaveMappings").click()
        assert api.bodies("POST", "/nodes/n-tower/test-access") == [
            {"path_mappings": [{"app_prefix": "/data/Movies", "node_prefix": "/mnt/media/Movies"}]}
        ]
        authed_page.keyboard.press("Escape")
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        expect(authed_page.locator("#nodeDiscardFoot")).to_be_hidden()

    def test_use_this_edits_the_row_of_the_library_it_was_suggested_for(self, authed_page: Page, app_url: str) -> None:
        """Two rows can share one node folder, so Use this can't take the first row whose node path equals ``from``."""
        # Both libraries pointed at the node's media root: the natural mistake, and the one a real node can list.
        node = _node(
            "n-tower",
            "tower",
            path_mappings=[
                {"app_prefix": "/data/TV", "node_prefix": "/mnt/media"},
                {"app_prefix": "/data/Movies", "node_prefix": "/mnt/media"},
            ],
        )
        api = _open_nodes(authed_page, app_url, [node])
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        listing = {"/mnt/media": ["Movies", "TV"]}
        api.test_answers = [
            {
                "libraries": [
                    _library("TV", "/data/TV", False, "/mnt/media", nearby=listing,
                             suggestion={"from": "/mnt/media", "to": "/mnt/media/TV"}),
                    _library("Movies", "/data/Movies", False, "/mnt/media", nearby=listing,
                             suggestion={"from": "/mnt/media", "to": "/mnt/media/Movies"}),
                ]
            },
            {"libraries": []},
        ]  # fmt: skip
        pane.locator(".nd-test").click()
        card = pane.locator('.nd-fail[data-library="Movies"]')
        expect(card).to_be_visible()

        with authed_page.expect_response(lambda r: r.url.endswith("/test-access")):
            card.locator(".nd-use").click()

        expect(pane.locator(".nd-node").nth(1)).to_have_value("/mnt/media/Movies")
        expect(pane.locator(".nd-node").nth(0)).to_have_value("/mnt/media")

    def test_a_row_for_the_whole_disk_gets_its_library_chips(self, authed_page: Page, app_url: str) -> None:
        node = _node("n-tower", "tower", path_mappings=[{"app_prefix": "/", "node_prefix": "/mnt/app"}])
        api = _open_nodes(authed_page, app_url, [node])
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        api.test_answers = [{"libraries": [_library("Movies", "/data/Movies", True, "/mnt/app/data/Movies")]}]

        pane.locator(".nd-test").click()

        expect(pane.locator(".nd-map-row").nth(0).locator(".nd-chip-slot")).to_have_text("✓ Movies 3/3")
        expect(pane.locator(".nd-map-results .nd-lib-chips")).to_have_count(0)

    def test_libraries_of_the_same_name_on_two_servers_name_their_server(self, authed_page: Page, app_url: str) -> None:
        """Every Plex has its "Films": three chips reading "Films 0/3" can't be told apart."""
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        api.test_answers = [
            {
                "libraries": [
                    _library("Films", "/data/Movies", False, "/mnt/nas/Movies"),
                    {**_library("Films", "/data/Movies2", False, "/mnt/nas/Movies2"), "server": "Lab"},
                    _library("TV Shows", "/data/TV", True, "/mnt/nas/TV"),
                ]
            }
        ]

        pane.locator(".nd-test").click()

        results = pane.locator(".nd-map")
        expect(pane.locator(".nd-fail").first).to_contain_text("Films (Home):")
        expect(pane.locator(".nd-fail").nth(1)).to_contain_text("Films (Lab):")
        expect(results).to_contain_text("✗ Films (Home) 0/3")
        expect(results).to_contain_text("✗ Films (Lab) 0/3")
        # A name only one server uses stays as it is.
        expect(results).to_contain_text("✓ TV Shows 3/3")
        expect(results).not_to_contain_text("TV Shows (Home)")

    def test_an_empty_library_is_not_a_failure(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        empty = {"server": "Home", "library": "Kids", "app_root": "/data/Movies/Kids", "checked": 0, "ok": False,
                 "files": [], "error": "No video files found near the top of /data/Movies/Kids", "empty": True,
                 "outcome": "empty"}  # fmt: skip
        api.test_answers = [{"libraries": [_library("Movies", "/data/Movies", True, "/mnt/nas/Movies"), empty]}]

        pane.locator(".nd-test").click()

        expect(pane.locator(".nd-chip-slot").first).to_contain_text("Kids: no files to test")
        expect(pane.locator(".nd-map-results")).to_contain_text("The node sees every library, same files.")
        expect(pane.locator(".nd-fail")).to_have_count(0)

    def test_a_library_the_node_doesnt_mount_says_so(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        reason = (
            "tower doesn't have this library's folder. Mount it on the node, or give each library its own "
            "row and leave this one out, so other workers take its files."
        )
        api.test_answers = [
            {
                "libraries": [
                    _library("Movies", "/data/Movies", True, "/mnt/nas/Movies"),
                    _library("Open Films", "/data/Movies/Open", False, "/mnt/nas/Movies/Open", error=reason),
                ]
            }
        ]

        pane.locator(".nd-test").click()

        card = pane.locator('.nd-fail[data-library="Open Films"]')
        expect(card).to_contain_text(f"Open Films: {reason}")
        expect(card.locator(".nd-use")).to_have_count(0)

    def test_libraries_this_app_cant_open_share_one_neutral_note(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        skipped = [
            {"server": "Home", "library": f"Synth {i}", "app_root": f"/media/synth{i}", "checked": 0, "ok": False,
             "files": [], "error": f"This app can't open /media/synth{i}", "outcome": "skipped"}
            for i in range(3)
        ]  # fmt: skip
        # A second folder of the same library is one more result, not one more library.
        skipped.append(
            {**skipped[0], "app_root": "/media/synth0-old", "error": "This app can't open /media/synth0-old"}
        )
        api.test_answers = [
            {"libraries": [_library("Movies", "/data/Movies", False, "/mnt/nas/Movies"), *skipped]},
        ]
        pane.locator(".nd-test").click()

        results = pane.locator(".nd-map-results")
        expect(results.locator(".nd-fail")).to_have_count(1)
        expect(results.locator(".nd-fail")).to_contain_text("Movies")
        note = results.locator(".nd-skipped")
        expect(note).to_have_count(1)
        expect(note.locator("summary")).to_have_text("3 libraries skipped: this app can't open them.")
        expect(note.locator("li")).to_have_count(3)
        expect(note.locator("a")).to_have_attribute("href", "/servers")
        expect(results).not_to_contain_text("Synth 0: no files to test")

    def test_a_folder_this_app_cant_read_inside_a_library_is_a_failure(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        reason = "This app can't open /data/Movies/Disk 2"
        unreadable = {"server": "Home", "library": "Disk 2", "app_root": "/data/Movies/Disk 2", "checked": 0,
                      "ok": False, "files": [], "error": reason, "unreadable": True, "outcome": "unreadable"}  # fmt: skip
        api.test_answers = [{"libraries": [_library("Movies", "/data/Movies", True, "/mnt/nas/Movies"), unreadable]}]

        pane.locator(".nd-test").click()

        results = pane.locator(".nd-map-results")
        expect(results.locator('.nd-fail[data-library="Disk 2"]')).to_contain_text(reason)
        expect(results.locator(".nd-skipped")).to_have_count(0)
        expect(results.locator(".sm-vmsg.ok")).to_have_count(0)
        expect(pane.locator(".nd-chip-slot").first).to_contain_text("✗ Disk 2")

    def test_a_library_with_no_mapping_row_is_a_note_not_a_failure(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "media")
        unmapped = {
            "server": "Home", "library": "Anime", "app_root": "/data/Anime", "mapped": False, "checked": 0,
            "ok": False, "files": [], "error": "Not mapped on tower. Other workers take its files.",
            "outcome": "unmapped",
        }  # fmt: skip
        api.test_answers = [{"libraries": [_library("Movies", "/data/Movies", True, "/mnt/nas/Movies"), unmapped]}]
        pane.locator(".nd-test").click()

        results = pane.locator(".nd-map-results")
        expect(results.locator(".nd-fail")).to_have_count(0)
        expect(results.locator(".sm-vmsg.ok")).to_have_count(1)
        note = results.locator(".nd-skipped")
        expect(note.locator("summary")).to_have_text("1 library is not mapped on this node.")
        expect(note.locator("li")).to_contain_text("Other workers take its files.")

    def test_setup_health_shows_an_informational_failure_as_a_note_not_a_bucket(
        self, authed_page: Page, app_url: str
    ) -> None:
        api = NodesApi(authed_page, _four_nodes())
        note = {
            "id": "node_access_skipped",
            "label": "7 libraries skipped: this app can't open them",
            "ok": False,
            "severity": "info",
            "informational": True,
            "reason": "Home · Synth",
            "help_url": "/servers",
            "help_label": "Fix on Servers",
        }
        passing = {"id": "lib_movies", "label": "Movies visible", "ok": True, "severity": "critical"}
        api.health_answer = {"overall_ok": True, "sections": [{"id": "a", "title": "Media", "checks": [passing, note]}]}
        authed_page.goto(f"{app_url}/nodes")
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "health")
        body = authed_page.locator("#nodeHealthBody")
        expect(body.locator(".nd-note")).to_have_text("7 libraries skipped: this app can't open them. Fix on Servers")
        expect(body.locator('.readiness-bucket[data-tier="recommended"]')).to_have_count(0)
        expect(authed_page.locator("#nodeHealthSummary")).to_have_text("✓ All good")

    def test_a_node_that_needs_an_update_links_the_steps(self, authed_page: Page, app_url: str) -> None:
        docs = "https://mediapreviewgenerator.dev/guides/#updating-a-node"
        api = _open_nodes(authed_page, app_url, [_node("n-old", "old", "update_needed")])
        api.health_answer = {
            "overall_ok": False,
            "sections": [
                {
                    "id": "node_connection",
                    "title": "Connection",
                    "checks": [
                        {
                            "id": "node_version",
                            "label": "The node needs an update",
                            "ok": False,
                            "severity": "critical",
                            "fix_where": "node",
                            "docs_url": docs,
                            "help_label": "How to update a node",
                        }
                    ],
                }
            ],
        }
        _open_node(authed_page, "n-old")
        pane = _node_tab(authed_page, "health")
        link = pane.get_by_role("link", name="How to update a node")
        expect(link).to_have_attribute("href", docs)
        expect(link).to_have_attribute("target", "_blank")
        expect(authed_page.locator("#node-n-old .nd-status .pill:not(.nd-to-fix)").first).to_have_class("pill bad")

    def test_setup_health_uses_the_three_buckets(self, authed_page: Page, app_url: str) -> None:
        api = NodesApi(authed_page, _four_nodes())
        api.health_answer = {
            "overall_ok": False,
            "sections": [
                {
                    "id": "access",
                    "title": "Libraries",
                    "checks": [
                        {
                            "id": "lib_tv",
                            "label": "TV Shows isn't visible on this node",
                            "ok": False,
                            "severity": "critical",
                            "tooltip": "0 of 3 files found at the mapped path.",
                            "current": "/data/TV Shows → /media/tv",
                            "recommended": "/data/TV Shows → /media/TV Shows",
                            "fix_tab": "media",
                        },
                        {"id": "lib_movies", "label": "Movies visible, same files", "ok": True, "severity": "critical"},
                    ],
                },
                {
                    "id": "use",
                    "title": "Use",
                    "checks": [
                        {
                            "id": "no_group",
                            "label": "Not in any worker group yet",
                            "ok": False,
                            "severity": "recommended",
                            "reason": "Its 8 CPU cores sit idle until a group uses them.",
                            "help_url": "/settings#section-workers",
                            "help_label": "Open Workers",
                        },
                        {"id": "hidden", "label": "Internal detail", "ok": True, "severity": "info"},
                    ],
                },
            ],
        }
        authed_page.goto(f"{app_url}/nodes")
        expect(authed_page.locator("#node-n-nuc")).to_be_visible()
        _open_node(authed_page, "n-nuc")
        _node_tab(authed_page, "health")

        expect(authed_page.locator("#nodeHealthTitle")).to_have_text("nuc · Setup Health")
        expect(authed_page.locator("#nodeHealthSummary .pill")).to_have_text(["1 must fix", "1 recommended"])
        expect(authed_page.locator("#nodeHealthTabBadge")).to_have_text("1")
        must = authed_page.locator('.readiness-bucket[data-tier="critical"]')
        expect(must.locator("summary")).to_contain_text("Must fix")
        expect(must).to_contain_text("TV Shows isn't visible on this node")
        expect(must.locator(".readiness-current")).to_contain_text("/data/TV Shows → /media/tv")
        expect(must.locator(".readiness-recommended")).to_contain_text("/data/TV Shows → /media/TV Shows")
        recommended = authed_page.locator('.readiness-bucket[data-tier="recommended"]')
        expect(recommended).to_contain_text("Its 8 CPU cores sit idle")
        expect(recommended.locator("a", has_text="Open Workers")).to_have_attribute("href", "/settings#section-workers")
        good = authed_page.locator('.readiness-bucket[data-tier="ok"]')
        expect(good).to_contain_text("Movies visible, same files")
        expect(authed_page.locator("#nodeHealthBody")).not_to_contain_text("Internal detail")

        must.locator(".nd-health-fix").click()
        expect(authed_page.locator("#node-tab-media")).to_be_visible()

    @pytest.mark.parametrize("width", [390, 1440])
    def test_a_long_reason_shows_in_full_with_its_fix(self, authed_page: Page, app_url: str, width: int) -> None:
        """The reason was cut to one line, which hid the sentence that says what to do."""
        authed_page.set_viewport_size({"width": width, "height": 900})
        api = NodesApi(authed_page, _four_nodes())
        reason = (
            "The node can't write to Plex's database folder /config/Library/Application Support/Plex Media Server. "
            "Give the user the node runs as write access to that folder, then run this check again."
        )
        row = {"id": "w", "label": "Can write the database", "ok": False, "severity": "critical", "reason": reason}
        api.health_answer = {"overall_ok": False, "sections": [{"id": "db", "title": "Plex database", "checks": [row]}]}
        authed_page.goto(f"{app_url}/nodes")
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "health")
        shown = authed_page.locator("#nodeHealthBody .rd-reason")
        expect(shown).to_have_text(reason)
        cut = shown.evaluate("el => el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1")
        assert cut is False
        assert shown.evaluate("el => el.getBoundingClientRect().height") > 20  # Wrapped onto more than one line.

    def test_log_tab_shows_the_node_log(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "log")
        expect(authed_page.locator("#nodeLog")).to_have_text("14:01:02 INFO node started\n14:01:03 INFO 1 GPU found")
        api.log_answer = {"lines": [_log("14:05:00", "later")]}
        authed_page.locator("#nodeLogRefresh").click()
        expect(authed_page.locator("#nodeLog")).to_have_text("14:05:00 INFO later")
        assert any("/log" in path for _, path, _ in api.calls)
        # The API's ISO times (already in this app's zone) read as the app's own log reads its times.
        api.log_answer = {"lines": [_log("2026-10-15T20:00:00+11:00", "zoned"), _log("2026-10-15T09:00:01Z", "utc")]}
        authed_page.locator("#nodeLogRefresh").click()
        expect(authed_page.locator("#nodeLog")).to_have_text(
            "2026-10-15 20:00:00 INFO zoned\n2026-10-15 09:00:01 INFO utc"
        )

    def test_settings_save_keeps_the_masked_key(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        expect(authed_page.locator("#nodeSetKey")).to_have_value("****")
        authed_page.locator("#nodeSetName").fill("tower-2")
        authed_page.locator("label[for='nodeSetEnabled']").click()
        authed_page.locator("#nodeSettingsSave").click()
        expect(authed_page.locator("#nodeSettingsResult")).to_have_text("Saved")
        assert api.bodies("PUT", "/nodes/n-tower") == [
            {
                "name": "tower-2",
                "url": "http://tower.lan:9494",
                "key": "****",
                "enabled": False,
                "edit_tag": "n-tower-1",
            }
        ]
        expect(authed_page.locator("#nodeModalName")).to_have_text("tower-2")
        expect(authed_page.locator("#node-n-tower .nd-name")).to_have_text("tower-2")

    def test_a_save_over_a_change_made_in_another_tab_is_refused_and_says_so(
        self, authed_page: Page, app_url: str
    ) -> None:
        page = authed_page
        page.clock.install()
        api = _open_nodes(page, app_url, _four_nodes())
        _open_node(page, "n-tower")
        _node_tab(page, "settings")
        # Another tab renames the node; this tab's next poll reads the new row while the dialog is still open.
        api._find("n-tower").update({"name": "tower-renamed", "edit_tag": "n-tower-2"})
        page.clock.run_for(10_500)
        expect(page.locator("#node-n-tower .nd-name")).to_have_text("tower-renamed")

        page.locator("label[for='nodeSetEnabled']").click()
        page.locator("#nodeSettingsSave").click()

        expect(page.locator("#nodeSettingsResult")).to_have_text(CHANGED_ELSEWHERE)
        assert [body["edit_tag"] for body in api.bodies("PUT", "/nodes/n-tower")] == ["n-tower-1"]
        assert (api._find("n-tower")["name"], api._find("n-tower")["enabled"]) == ("tower-renamed", True)

    def test_a_node_removed_in_another_tab_closes_its_dialog_on_the_next_poll(
        self, authed_page: Page, app_url: str
    ) -> None:
        """The dialog stayed open on a node that was gone, and its Save did nothing."""
        page = authed_page
        page.clock.install()
        api = _open_nodes(page, app_url, _four_nodes())
        _open_node(page, "n-tower")
        _node_tab(page, "settings")
        page.locator("#nodeSetName").fill("tower-2")  # unsaved edits can't be saved anywhere now
        api.nodes.remove(api._find("n-tower"))

        page.clock.run_for(10_500)

        expect(page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        expect(page.locator("#toastBody")).to_have_text("tower was removed in another tab.")
        expect(page.locator("#node-n-tower")).to_have_count(0)

    @pytest.mark.parametrize("tab", ["settings", "media", "remove"])
    def test_a_save_after_the_node_was_removed_in_another_tab_closes_the_dialog_and_says_so(
        self, authed_page: Page, app_url: str, tab: str
    ) -> None:
        """Before this tab's next poll: the save answered "No node with id <hex>"."""
        page = authed_page
        nodes = _four_nodes()
        nodes[0]["used_by"] = {"groups": [], "servers": []}  # so Remove asks the app
        api = _open_nodes(page, app_url, nodes)
        _open_node(page, "n-tower")
        api.nodes.remove(api._find("n-tower"))

        if tab == "settings":
            _node_tab(page, "settings")
            page.locator("#nodeSetName").fill("tower-2")
            page.locator("#nodeSettingsSave").click()
        elif tab == "media":
            pane = _node_tab(page, "media")
            pane.locator(".nd-node").first.fill("/mnt/media/Movies")
            page.locator("#nodeSaveMappings").click()
        else:
            _node_tab(page, "settings")
            page.locator("#nodeRemove").click()
            accept_app_confirm(page)

        expect(page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        expect(page.locator("#toastBody")).to_have_text("tower was removed in another tab.")
        expect(page.locator("#node-n-tower")).to_have_count(0)

    def test_a_settings_save_then_a_mappings_save_in_one_dialog_both_go_through(
        self, authed_page: Page, app_url: str
    ) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, _four_nodes())
        _open_node(page, "n-tower")
        _node_tab(page, "settings")
        page.locator("#nodeSetName").fill("tower-2")
        page.locator("#nodeSettingsSave").click()
        expect(page.locator("#nodeSettingsResult")).to_have_text("Saved")

        pane = _node_tab(page, "media")
        pane.locator(".nd-node").first.fill("/mnt/media/Movies")
        page.locator("#nodeSaveMappings").click()

        expect(page.locator("#nodeMediaResult")).to_have_text("Saved")
        assert [body["edit_tag"] for body in api.bodies("PUT", "/nodes/n-tower")] == ["n-tower-1", "n-tower-2"]

    def test_a_slow_save_does_not_touch_the_next_nodes_dialog(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, _four_nodes())
        held = Held(page, "POST", "/nodes/probe")
        _open_node(page, "n-tower")
        _node_tab(page, "settings")
        page.locator("#nodeSetKey").fill("new-key")
        page.locator("#nodeSettingsSave").click()
        route = held.wait(page)
        page.locator("#nodeModal .btn-close").first.click()
        page.locator("#nodeDiscardConfirm").click()
        expect(page.locator("#nodeModal")).to_be_hidden()
        _open_node(page, "n-nuc")
        _node_tab(page, "settings")
        page.locator("#nodeSetKey").fill("typed-for-nuc")

        with page.expect_response(lambda r: r.request.method == "PUT"):
            _fulfill_json(route, {"ok": True, "info": _probe_info()})

        assert api.bodies("PUT", "/nodes/n-tower")[0]["edit_tag"] == "n-tower-1"
        page.wait_for_timeout(300)
        expect(page.locator("#nodeSetKey")).to_have_value("typed-for-nuc")
        expect(page.locator("#nodeSettingsResult")).to_have_text("")
        expect(page.locator("#nodeSettingsSave")).to_be_enabled()

    def test_a_new_key_the_node_refuses_is_not_saved(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.probe_answer = {"ok": False, "error": {"kind": "auth", "message": "The node refused this key."}}
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeSetKey").fill("wrong-key")
        authed_page.locator("#nodeSettingsSave").click()

        result = authed_page.locator("#nodeSettingsResult")
        expect(result).to_contain_text("Key refused.")
        expect(result).to_contain_text("Nothing was saved.")
        expect(result).to_have_class("sm-tres bad")
        expect(authed_page.locator("#nodeSetKey")).to_have_class(re.compile(r"\bis-invalid\b"))
        assert api.bodies("POST", "/nodes/probe") == [
            {"id": "n-tower", "url": "http://tower.lan:9494", "key": "wrong-key"}
        ]
        assert not api.bodies("PUT", "/nodes/n-tower")

    def test_a_new_key_the_node_accepts_is_saved(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeSetKey").fill("right-key")
        authed_page.locator("#nodeSettingsSave").click()
        expect(authed_page.locator("#nodeSettingsResult")).to_have_text("Saved")
        assert [b["key"] for b in api.bodies("PUT", "/nodes/n-tower")] == ["right-key"]

    def test_a_node_that_does_not_answer_still_saves_and_says_so(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.probe_answer = {
            "ok": False,
            "error": {"kind": "unreachable", "message": "down", "reason": "refused"},
        }
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeSetUrl").fill("http://tower2.lan:9494")
        authed_page.locator("#nodeSetKey").fill("right-key")
        authed_page.locator("#nodeSettingsSave").click()
        result = authed_page.locator("#nodeSettingsResult")
        expect(result).to_contain_text("Saved. ")
        expect(result).to_have_class("sm-tres warn")
        assert len(api.bodies("PUT", "/nodes/n-tower")) == 1

    def test_send_work_switch_and_its_label_have_room(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        switch = authed_page.locator("#nodeSetEnabled").bounding_box()
        label = authed_page.locator("label[for='nodeSetEnabled']").bounding_box()
        assert label["x"] - (switch["x"] + switch["width"]) >= 6

    def test_remove_of_a_node_in_use_says_by_what_before_asking(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeRemove").click()
        expect(authed_page.locator("#nodeRemoveResult")).to_have_text(
            'Still in use by worker group "GPU box". Take it out of those first.'
        )
        expect(authed_page.locator("#appConfirmModal")).to_be_hidden()
        assert not [c for c in api.calls if c[0] == "DELETE"]

    def test_remove_refused_while_in_use_names_the_users(self, authed_page: Page, app_url: str) -> None:
        # The list said nothing used it; the server, which knows better, refuses.
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.delete_answer = (
            409,
            {
                "error": "in use",
                "used_by": [
                    {"kind": "group", "id": "g1", "name": "GPU box"},
                    {"kind": "server", "id": "plex-1", "name": "Home"},
                ],
            },
        )
        _open_node(authed_page, "n-nuc")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeRemove").click()
        accept_app_confirm(authed_page)
        expect(authed_page.locator("#nodeRemoveResult")).to_have_text(
            'Still in use by worker group "GPU box", Plex server "Home". Take it out of those first.'
        )
        expect(authed_page.locator("#nodeModal")).to_be_visible()

    def test_remove_drops_the_row(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-old")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeRemove").click()
        accept_app_confirm(authed_page)
        expect(authed_page.locator("#nodeModal")).to_be_hidden(timeout=5000)
        expect(authed_page.locator("#node-n-old")).to_have_count(0)
        assert [c[1] for c in api.calls if c[0] == "DELETE"] == ["/nodes/n-old"]


@pytest.mark.e2e
class TestNodesFailuresAndShortcuts:
    def test_an_unreachable_app_says_what_to_do(self, authed_page: Page, app_url: str) -> None:
        authed_page.route("**/api/nodes**", lambda r: r.abort())

        authed_page.goto(f"{app_url}/nodes")

        expect(authed_page.locator("#nodeList .alert-danger")).to_have_text(
            "The app didn't answer. Check that it's running and that you can reach it."
        )

    def test_a_first_load_that_fails_says_so(self, authed_page: Page, app_url: str) -> None:
        api = NodesApi(authed_page, _four_nodes())
        api.failures["list"] = (500, {})

        authed_page.goto(f"{app_url}/nodes")

        expect(authed_page.locator("#nodeList .alert-danger")).to_have_text("Couldn't load nodes (HTTP 500)")

    def test_setup_health_that_fails_offers_a_retry_that_reads_it_again(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.failures["health"] = (500, {})
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "health")
        expect(pane).to_contain_text("Couldn't check this node (HTTP 500)")
        del api.failures["health"]
        api.health_answer = _health(KEY_ACCEPTED)

        pane.locator(".nd-health-retry").click()

        expect(pane).to_contain_text("The node accepts this app's key")
        expect(pane.locator(".nd-health-retry")).to_have_count(0)

    def test_a_key_check_that_fails_saves_nothing(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.failures["probe"] = (500, {})
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator("#nodeSetKey").fill("another-key")

        authed_page.locator("#nodeSettingsSave").click()

        expect(authed_page.locator("#nodeSettingsResult")).to_have_text("Couldn't check the key (HTTP 500)")
        assert not api.bodies("PUT", "/nodes/n-tower")

    @pytest.mark.parametrize("field", ["#nodeSetName", "#nodeSetUrl", "#nodeSetKey"])
    def test_an_empty_setting_is_flagged_and_nothing_is_sent(self, authed_page: Page, app_url: str, field: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        _open_node(authed_page, "n-tower")
        _node_tab(authed_page, "settings")
        authed_page.locator(field).fill("")

        authed_page.locator("#nodeSettingsSave").click()

        expect(authed_page.locator("#nodeSettingsResult")).to_have_text("Name, address and key are all needed.")
        expect(authed_page.locator(field)).to_have_class(re.compile(r"\bis-invalid\b"))
        assert not api.bodies("PUT", "/nodes/n-tower")
        assert not api.bodies("POST", "/nodes/probe")

    def test_a_refused_save_of_the_mappings_in_step_2_says_why(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        open_add_node(authed_page)
        TestAddNode._to_step_2(authed_page)
        api.nodes[-1]["edit_tag"] = "changed-elsewhere"

        authed_page.locator("#addNodeFinish").click()

        expect(authed_page.locator("#addNodeSaveError")).to_have_text(CHANGED_ELSEWHERE)
        expect(authed_page.locator("#addNodeModal")).to_be_visible()

    def test_a_setup_health_fix_with_a_suggestion_edits_the_row_and_tests_it(
        self, authed_page: Page, app_url: str
    ) -> None:
        node = _node("n-nuc", "nuc", path_mappings=[{"app_prefix": "/data/Movies", "node_prefix": "/mnt/media"}])
        api = _open_nodes(authed_page, app_url, [node])
        api.health_answer = _health(
            {
                **KEY_REFUSED,
                "fix_tab": "media",
                "fix_label": "Use the suggested path",
                "suggestion": {"from": "/mnt/media", "to": "/mnt/media/Movies", "app_root": "/data/Movies"},
            }
        )
        _open_node(authed_page, "n-nuc")
        pane = _node_tab(authed_page, "health")

        with authed_page.expect_response(lambda r: r.url.endswith("/test-access")):
            pane.locator(".nd-health-fix").click()

        expect(authed_page.locator("#node-tab-media .nd-node")).to_have_value("/mnt/media/Movies")
        assert api.bodies("POST", "/test-access")[-1] == {
            "path_mappings": [{"app_prefix": "/data/Movies", "node_prefix": "/mnt/media/Movies"}]
        }

    def test_a_setup_health_fix_that_asks_for_test_access_runs_it(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, _four_nodes())
        api.health_answer = _health(
            {**KEY_REFUSED, "fix_tab": "media", "fix_label": "Test access", "fix_action": "test_access"}
        )
        _open_node(authed_page, "n-tower")
        pane = _node_tab(authed_page, "health")

        with authed_page.expect_response(lambda r: r.url.endswith("/test-access")):
            pane.locator(".nd-health-fix").click()

        expect(authed_page.locator("#node-tab-media")).to_be_visible()
        assert len(api.bodies("POST", "/test-access")) == 1

    def test_the_add_address_opens_the_add_dialog(self, authed_page: Page, app_url: str) -> None:
        _open_nodes(authed_page, app_url, _four_nodes(), path="/nodes#add")

        expect(authed_page.locator("#addNodeModal")).to_be_visible()


@pytest.mark.e2e
class TestPlexDatabaseSelector:
    def _open(
        self, page: Page, app_url: str, agent: dict | None, details: dict | None = None, nodes: list | None = None
    ) -> dict:
        server = _plex_server()
        if agent is not None:
            server["markers"]["plex"]["agent"] = agent
        captured = _mock_server_page(page, server, _status(server, "ready", "", details or _plex_ready_details()))
        NodesApi(page, nodes or _four_nodes())
        _open_tab(page, app_url, server, tab="general")
        # The node list has answered once the gaming-pc entry is there.
        expect(page.locator("#markersPlexDatabase option[value='n-pc']")).to_be_attached(timeout=5000)
        return captured

    def test_lists_only_plex_database_nodes(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url, None)
        # tower, nuc and old-laptop are worker-only nodes: not a route to Plex's database.
        expect(authed_page.locator("#markersPlexDatabase option")).to_have_text(
            ["Open it from this app", "Through a Plex database node: gaming-pc"]
        )
        expect(authed_page.locator("#markersPlexDatabase")).to_have_value("")
        expect(authed_page.locator("#markersAgentState")).to_be_hidden()

    def test_choosing_a_node_saves_enabled_and_node_id(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url, None)
        authed_page.locator("#markersPlexDatabase").select_option("n-pc")
        expect(authed_page.locator("#markersAgentState")).to_contain_text("Save to use gaming-pc")
        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"]["plex"]["agent"] == {"enabled": True, "node_id": "n-pc"}

    def test_opening_from_this_app_saves_it_off(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url, {"enabled": True, "node_id": "n-pc"})
        authed_page.locator("#markersPlexDatabase").select_option("")
        expect(authed_page.locator("#markersAgentState")).to_be_hidden()
        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"]["plex"]["agent"] == {"enabled": False, "node_id": None}

    def test_untouched_server_without_a_route_posts_no_agent(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url, None)
        body = _save_and_read_put(authed_page, "plex-1")
        assert "agent" not in body["markers"]["plex"]

    def test_status_line_names_the_node_and_its_version(self, authed_page: Page, app_url: str) -> None:
        details = {**_plex_ready_details(), "agent": {"state": "connected", "version": APP_VERSION, "url": "x"}}
        self._open(authed_page, app_url, {"enabled": True, "node_id": "n-pc"}, details)
        expect(authed_page.locator("#markersPlexDatabase")).to_have_value("n-pc")
        state = authed_page.locator("#markersAgentState")
        expect(state).to_contain_text("Connected")
        expect(state).to_contain_text(f"gaming-pc · v{APP_VERSION}")
        expect(state.locator("#markersAgentCheckBtn")).to_be_visible()

    @pytest.mark.parametrize(
        ("agent_state", "badge"),
        [("unreachable", "Can't reach it"), ("rejected", "Key refused"), ("incompatible", "Update needed")],
    )
    def test_status_line_keeps_the_problem_badges(
        self, authed_page: Page, app_url: str, agent_state: str, badge: str
    ) -> None:
        details = {**_plex_ready_details(), "agent": {"state": agent_state}}
        self._open(authed_page, app_url, {"enabled": True, "node_id": "n-pc"}, details)
        expect(authed_page.locator("#markersAgentState")).to_contain_text(badge)

    def test_a_node_no_longer_listed_stays_selected(self, authed_page: Page, app_url: str) -> None:
        self._open(authed_page, app_url, {"enabled": True, "node_id": "n-gone"})
        select = authed_page.locator("#markersPlexDatabase")
        expect(select).to_have_value("n-gone")
        expect(select.locator("option[value='n-gone']")).to_contain_text("not on the Nodes page")
        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"]["plex"]["agent"] == {"enabled": True, "node_id": "n-gone"}

    def test_a_saved_node_that_hasnt_answered_yet_keeps_its_name(self, authed_page: Page, app_url: str) -> None:
        # After a restart a node reports no roles until its first check answers.
        waking = _node("n-wake", "plex-box", "connecting", roles=[], gpus=[], cpu={})
        self._open(authed_page, app_url, {"enabled": True, "node_id": "n-wake"}, nodes=[*_four_nodes(), waking])
        select = authed_page.locator("#markersPlexDatabase")
        expect(select).to_have_value("n-wake")
        expect(select.locator("option[value='n-wake']")).to_have_text("Through a Plex database node: plex-box")

    def test_a_node_turned_off_is_offered_and_a_server_left_on_this_app_remembers_it(
        self, authed_page: Page, app_url: str
    ) -> None:
        # The upgrade turns a switched-off Plex helper into a node turned off, which never answers with its roles; its
        # server opens the database itself and remembers the node for when it is switched back.
        off = _node("n-off", "plex-helper", "disabled", enabled=False, roles=[], gpus=[], cpu={})
        self._open(authed_page, app_url, {"enabled": False, "node_id": "n-off"}, nodes=[*_four_nodes(), off])
        select = authed_page.locator("#markersPlexDatabase")
        expect(select.locator("option[value='n-off']")).to_have_text(
            "Through a Plex database node: plex-helper · turned off"
        )
        expect(select).to_have_value("")
        body = _save_and_read_put(authed_page, "plex-1")
        assert body["markers"]["plex"]["agent"] == {"enabled": False, "node_id": "n-off"}

    @pytest.mark.parametrize("agent", [None, {"enabled": True, "node_id": "n-pc"}], ids=["this-app", "node"])
    def test_add_a_node_opens_the_nodes_page_and_keeps_the_choice(
        self, authed_page: Page, app_url: str, agent: dict | None
    ) -> None:
        self._open(authed_page, app_url, agent)
        chosen = "n-pc" if agent else ""
        with authed_page.context.expect_page() as opened:
            authed_page.locator("#markersAddPlexDbNode").click()
        new_page = opened.value
        new_page.wait_for_load_state("domcontentloaded")
        assert new_page.url.endswith("/nodes#add")
        new_page.close()
        expect(authed_page.locator("#markersPlexDatabase")).to_have_value(chosen)

    def test_add_a_node_is_not_an_edit_of_the_server(self, authed_page: Page, app_url: str) -> None:
        """The select's input event reached the dialog: Save turned on and closing asked to discard nothing."""
        self._open(authed_page, app_url, None)
        expect(authed_page.locator("#editServerSave")).to_be_disabled()
        with authed_page.context.expect_page() as opened:
            authed_page.locator("#markersAddPlexDbNode").click()
        opened.value.close()

        expect(authed_page.locator("#markersPlexDatabase")).to_have_value("")
        expect(authed_page.locator("#editServerDirty")).to_be_hidden()
        expect(authed_page.locator("#editServerSave")).to_be_disabled()

    @pytest.mark.parametrize("key", ["End", "ArrowDown"])
    def test_arrowing_through_the_choices_never_opens_the_nodes_page(
        self, authed_page: Page, app_url: str, key: str
    ) -> None:
        """Lab: "Add a Plex database node…" was the list's last entry, so End, or the arrow keys past the last node,
        opened the Nodes page in a new tab on every key press that reached it."""
        self._open(authed_page, app_url, None)
        select = authed_page.locator("#markersPlexDatabase")
        select.focus()
        opened: list[Page] = []
        authed_page.context.on("page", lambda tab: opened.append(tab))
        for _ in range(3):
            authed_page.keyboard.press(key)
        expect(select).to_have_value("n-pc")
        # A tab opened by a key press is announced before the next round trip to the page answers.
        authed_page.evaluate("1")
        assert not opened, [p.url for p in opened]

    def test_setup_health_link_lands_on_the_selector(self, authed_page: Page, app_url: str) -> None:
        server = _plex_server()
        _mock_server_page(authed_page, server, _status(server, "ready", "", _plex_ready_details()))
        NodesApi(authed_page, _four_nodes())
        check = {
            "id": "chapters_helper",
            "label": "Chapter thumbnails need Plex's database",
            "ok": False,
            "severity": "recommended",
            "reason": "Plex runs on another machine.",
            "actions": {},
            "note": {"text": "Pick a Plex database node on the Connection tab.", "configure_plex_helper": True},
        }
        section = {"id": "chapters", "title": "Chapters", "checks": [check]}
        envelope = {"vendor": "plex", "overall_ok": False, "sections": [section]}
        authed_page.route("**/api/servers/*/previews-readiness", lambda route: _fulfill_json(route, envelope))
        _open_tab(authed_page, app_url, server, tab="health")

        authed_page.locator(".chapter-helper-link").click()

        expect(authed_page.locator("#edit-tab-general")).to_be_visible()
        expect(authed_page.locator("#markersPlexDatabase")).to_be_in_viewport()
