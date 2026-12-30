"""Canned nodes, the mocked ``/api/nodes*`` routes and page steps shared by the Nodes page tests."""

from __future__ import annotations

import json
import subprocess
import time

from playwright.sync_api import Locator, Page, Route, expect

from ._helpers import (
    expect_modal_shown,
    watch_modal_shown,
)
from ._mocks import _fulfill_json

APP_VERSION = "5.2.0"


APP_COMMIT = "0123456789abcdef0123456789abcdef01234567"


CHANGED_ELSEWHERE = "This node was changed in another tab. Reload the page, then make your change again."


NODE_REMOVED = "This node was removed in another tab."


# The codes the fake hands out, one per POST /api/nodes/pairing.
PAIR_CODES = ["K7QF-29XM", "M3TD-84HW", "P9BN-52KC", "R4VS-67JD"]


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
    "workers": [{"device": "cuda:0", "count": 2}, {"device": None, "count": 1}],
    "running": [],
}


def _health(*checks: dict) -> dict:
    return {
        "overall_ok": all(c["ok"] for c in checks),
        "sections": [{"id": "node_connection", "title": "Connection", "checks": list(checks)}],
    }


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
        "platform": {"os": "linux", "arch": "x86_64", "python": "3.12"},
        "gpus": [],
        "cpu": {"cores": 8, "load1": 0.4, "ram_total": 32e9, "ram_available": 20e9},
        "busy": 0,
        "workers": [],
        "running": [],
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
            workers=[{"device": "cuda:0", "count": 3}, {"device": None, "count": 2}],
            running=[
                {"title": "Film 1", "kind": "previews", "percent": 12.4, "device": "cuda:0"},
                {"title": "Show S01E02", "kind": "intro_credits", "percent": 80.6, "device": "cuda:0"},
            ],
            path_mappings=[{"app_prefix": "/data/Movies", "node_prefix": "/mnt/nas/Movies"}],
            used_by={"groups": [{"id": "g1", "name": "GPU box", "only_node": False}], "servers": []},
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
        # Make "list", "probe", "health" or "pairing" answer with this status and body instead.
        self.failures: dict[str, tuple[int, dict]] = {}
        # The app's build, as the list says it.
        self.app_fields: dict = {"app_commit": APP_COMMIT, "app_released": True}
        # Check again: how many list reads after it still say the nodes are being checked; the next shows what changed.
        self.check_reads = 0
        self.after_check: dict[str, dict] = {}
        self._checking = 0
        # Pairing: what the next code carries besides its own id and code, and what asking about it answers.
        self.pair_fields: dict = {
            "version": APP_VERSION,
            "released": True,
            "commit": "",
            "puid": 1000,
            "pgid": 1000,
        }
        self.pair_state: dict = _pair_state("waiting")
        self.pair_count = 0
        page.route("**/api/nodes**", self._handle)

    def bodies(self, method: str, suffix: str) -> list:
        return [body for m, path, body in self.calls if m == method and path.endswith(suffix)]

    def _list(self, *, checking: bool) -> dict:
        return {
            "nodes": [{**node, "checking": checking} for node in self.nodes],
            "this_app": self.this_app,
            "app_version": APP_VERSION,
            **self.app_fields,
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
        if parts == ["nodes", "pairing"]:
            code = PAIR_CODES[self.pair_count % len(PAIR_CODES)]
            self.pair_count += 1
            answer = {"id": f"pair-{self.pair_count}", "code": code, "expires_at": time.time() + 1800}
            return _fulfill_json(route, {**answer, **self.pair_fields}, 201)
        if parts[:2] == ["nodes", "pairing"]:
            # Only the newest code: a page still asking after an older one must not see this one's node connect.
            newest = parts[2:] == [f"pair-{self.pair_count}"] and request.method == "GET"
            return _fulfill_json(route, self.pair_state if newest else _pair_state("expired"))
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
            self._checking = self.check_reads + 1
            return _fulfill_json(route, {**node, "checking": True}, 202)
        if action == "update":
            node["update"] = {"state": "waiting", "version": APP_VERSION, "message": ""}
            return _fulfill_json(route, node, 202)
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


def _pair_state(state: str, **fields) -> dict:
    """``GET /api/nodes/pairing/<id>`` as the app answers it."""
    empty = {"kind": "", "message": "", "node_id": "", "name": "", "gpu": "", "was_here": False}
    return {"state": state, **empty, **fields}


def _log(time_of_day: str, message: str, level: str = "INFO") -> dict:
    return {"time": time_of_day, "level": level, "message": message}


def _probe_info(roles: list[str] | None = None, version: str = APP_VERSION, version_match: bool = True) -> dict:
    """The probe's ``info`` as ``POST /api/nodes/probe`` answers it for a worker node."""
    return {
        "node": {"id": "uid-1", "name": "tower", "version": version, "roles": roles or ["worker"]},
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


def _card_button(page: Page, node_id: str, act: str) -> Locator:
    """A button on the node's card: ``edit``, ``remove``, ``fix``, ``check`` or ``health`` (the "to fix" count)."""
    return page.locator(f'#node-{node_id} [data-act="{act}"]')


def _open_node(page: Page, node_id: str, act: str = "edit") -> Locator:
    watch_modal_shown(page, "nodeModal")
    _card_button(page, node_id, act).click()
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


def _command(panel: Locator) -> str:
    return panel.locator(".np-cmd-text").text_content() or ""


def _choose(panel: Locator, label: str) -> None:
    panel.locator(".np-kind label", has_text=label).click()


def _words(script: str, tmp_path) -> list[str]:
    """The words bash hands the first command of ``script``, which is replaced by one that prints them."""
    result = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path, env={"PATH": "/usr/bin:/bin", "HOME": "/nowhere"}, capture_output=True
    )
    assert result.returncode == 0, result.stderr.decode()
    return result.stdout.decode().split("\0")[:-1]


def _docker_words(command: str, tmp_path) -> list[str]:
    return _words('docker() { printf "%s\\0" "$@"; }\n' + command, tmp_path)


def _syntax_ok(command: str) -> None:
    result = subprocess.run(["bash", "-n"], input=command.encode(), capture_output=True)
    assert result.returncode == 0, result.stderr.decode()


# What sticks out of the page, or is cut off, inside the element the selector names.
OVERFLOW_JS = """(root) => {
    const bad = [];
    for (const el of document.querySelector(root).querySelectorAll('*')) {
        const box = el.getBoundingClientRect();
        if (!box.width || !box.height || el.closest('.visually-hidden') || el.matches('.btn-check')) continue;
        const style = getComputedStyle(el);
        const cut = style.overflowX !== 'visible' && el.scrollWidth > el.clientWidth + 1 && !el.matches('input, pre');
        if (box.right > window.innerWidth + 0.5 || box.left < -0.5 || cut) {
            bad.push(`${el.tagName}.${el.className} ${Math.round(box.left)}..${Math.round(box.right)}`);
        }
    }
    return bad;
}"""
