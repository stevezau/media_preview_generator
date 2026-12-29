"""Page builders, mocked data and waits that several browser-test files share.

Fixtures are in ``conftest.py``; single-endpoint mocks are in ``_mocks.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import Thread
from urllib.parse import parse_qs, urlparse

import pytest
from flask import Flask
from flask.testing import FlaskClient
from playwright.sync_api import Locator, Page, Request, Route, expect
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from werkzeug.serving import make_server

from media_preview_generator.jobs.sources import source_label

from ._mocks import (
    _fulfill_json,
    capture_settings_save,
    mock_check_files,
    mock_dashboard_defaults,
    mock_emby_password_auth,
    mock_media_servers_status,
    mock_server_connection_probe,
    mock_server_previews_readiness,
    mock_servers_list,
    mock_servers_test_connection,
    mock_settings_backups,
    mock_settings_get,
    mock_setup_status,
    mock_system_status,
    mock_worker_groups,
)

# The window sizes the layout tests use.
DESKTOP = {"width": 1440, "height": 900}
PHONE = {"width": 390, "height": 844}

# Waits


def wait_until(page: Page, condition: Callable[[], object], timeout_ms: int = 5000) -> None:
    """Wait for ``condition`` while letting Playwright run the route handlers (they only run while the page waits)."""
    waited = 0
    while not condition():
        assert waited < timeout_ms, "timed out waiting for the mocked API"
        page.wait_for_timeout(20)
        waited += 20


def settle(page: Page) -> None:
    """Round-trip a request, so anything the page started just before has reached the route handlers."""
    page.evaluate("fetch('/login').then((r) => r.status)")


# A real app served from the test process


@contextmanager
def serve_flask(app: Flask) -> Iterator[str]:
    """Serve ``app`` on a free local port and yield its address."""
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, name="e2e-real-server", daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def sign_in(page: Page, app: Flask, client: FlaskClient, url: str) -> None:
    """Give ``page`` the session cookie the signed-in test client holds for ``app``."""
    cookie = client.get_cookie(app.config["SESSION_COOKIE_NAME"])
    page.context.add_cookies([{"name": cookie.key, "value": cookie.value, "url": url}])


# Dialogs


# The longest a dialog may take to open. It ends as soon as the dialog is there, so it costs a passing test nothing.
DIALOG_OPENS_MS = 20_000


def watch_modal_shown(page: Page, modal_id: str) -> None:
    """Start listening for a Bootstrap modal's ``shown.bs.modal`` before the click that opens it.

    Bootstrap ignores a close (its ✕, a ``data-bs-dismiss`` button, Escape, ``hide()``) while a dialog is still opening
    (until its ``.modal-dialog`` has slid in, after the fade), and Playwright's "visible" is true from the fade's first
    frame, so a test that closes a dialog it just opened pairs this with :func:`expect_modal_shown`. The listener is on
    the document (Bootstrap's events bubble), so it also catches a dialog the click creates (the folder picker).
    """
    page.evaluate(
        "(id) => { const el = document.getElementById(id); if (el) delete el.dataset.e2eShown;"
        " const mark = (event) => { if (event.target.id !== id) return; event.target.dataset.e2eShown = '1';"
        " document.removeEventListener('shown.bs.modal', mark); };"
        " document.addEventListener('shown.bs.modal', mark); }",
        modal_id,
    )


def expect_server_dialog(page: Page) -> None:
    """Wait until the Edit Server dialog is open. It draws the most of any dialog: on a busy machine that took 9 s."""
    expect(page.locator("#editServerModal")).to_be_visible(timeout=DIALOG_OPENS_MS)


def expect_modal_shown(page: Page, modal_id: str, timeout: int = DIALOG_OPENS_MS) -> None:
    """Wait until the modal :func:`watch_modal_shown` armed has finished opening."""
    expect(page.locator(f'#{modal_id}[data-e2e-shown="1"]')).to_be_attached(timeout=timeout)


def touch_edit_form(page: Page) -> None:
    """Mark the open Edit Server dialog as edited without changing a value.

    Save stays disabled until the form is edited, so a test that saves exactly what was loaded first re-enters one
    field the way a user retyping it would (an ``input`` event on the display name). Works from any tab.
    """
    page.evaluate(
        "() => document.getElementById('editServerDisplayName').dispatchEvent(new Event('input', { bubbles: true }))"
    )


# The socket stub: events the page would get from the app


# The socket.io client script sets window.io as it loads; this stub keeps its place, records the handlers the
# Inspector registers on '/jobs', and lets a test call them as if the server had sent the event.
_SOCKET_STUB = """
(() => {
    const sockets = [];
    const io = function (namespace, options) {
        const handlers = {};
        const ioHandlers = {};
        const socket = {
            // The manager, which reports a connection that dropped and came back.
            io: { on(name, fn) { (ioHandlers[name] = ioHandlers[name] || []).push(fn); } },
            ioHandlers: ioHandlers,
            namespace: namespace,
            options: options,
            handlers: handlers,
            on(name, fn) { (handlers[name] = handlers[name] || []).push(fn); return socket; },
            off() { return socket; },
            emit() { return socket; },
            disconnect() { return socket; },
        };
        sockets.push(socket);
        return socket;
    };
    window.__inspectorSockets = sockets;
    Object.defineProperty(window, 'io', { configurable: true, get() { return io; }, set(_ignored) {} });
})();
"""


def _emit(page: Page, name: str, payload: dict) -> None:
    page.evaluate(
        """([name, payload]) => window.__inspectorSockets
            .filter((s) => s.namespace === '/jobs')
            .forEach((s) => (s.handlers[name] || []).forEach((fn) => fn(payload)))""",
        [name, payload],
    )


# Jobs on the Dashboard


_SERVERS = [
    {"id": "plex-1", "name": "Home Plex", "type": "plex", "enabled": True, "status": "connected", "url": "http://p"},
    {
        "id": "jf-1",
        "name": "Home Jellyfin",
        "type": "jellyfin",
        "enabled": True,
        "status": "connected",
        "url": "http://j",
    },
]


# Library ids repeat across servers (Plex and Jellyfin both have a "1"), so the body must carry server + library pairs.
_LIBRARIES = [
    {
        "id": "1",
        "name": "Movies",
        "type": "movie",
        "server_id": "plex-1",
        "server_name": "Home Plex",
        "server_type": "plex",
    },
    {
        "id": "2",
        "name": "TV Shows",
        "type": "show",
        "server_id": "plex-1",
        "server_name": "Home Plex",
        "server_type": "plex",
    },
    {
        "id": "1",
        "name": "Anime",
        "type": "show",
        "server_id": "jf-1",
        "server_name": "Home Jellyfin",
        "server_type": "jellyfin",
    },
]


def _job(job_id: str, **overrides) -> dict:
    job = {
        "id": job_id,
        "status": "completed",
        "created_at": "2026-09-14T01:00:00+00:00",
        "started_at": "2026-09-14T01:00:01+00:00",
        "completed_at": "2026-09-14T01:05:00+00:00",
        "library_id": None,
        "library_name": "Rick and Morty S01",
        "server_id": None,
        "server_name": None,
        "server_type": None,
        "publishers": [],
        "progress": {
            "percent": 100.0,
            "current_item": "",
            "total_items": 11,
            "processed_items": 11,
            "speed": "0.0x",
            "current_file": "",
            "workers": [],
            "outcome": None,
            "retry_eta": None,
            "retry_wait_total": None,
        },
        "error": None,
        "config": {},
        "paused": False,
        "priority": 2,
        "parent_schedule_id": "",
        "kind": "previews",
    }
    for key, value in overrides.items():
        if key == "progress":
            job["progress"].update(value)
        else:
            job[key] = value
    source = (job["config"] or {}).get("source") or ("schedule" if job["parent_schedule_id"] else "")
    job.setdefault("source_label", source_label(source))
    return job


def _preview_job() -> dict:
    return _job(
        "e64567e1-0000-4000-8000-000000000001",
        config={"source": "sonarr"},
        publishers=[
            {
                "server_id": "plex-1",
                "server_name": "Home Plex",
                "server_type": "plex",
                "counts": {"published": 11},
                "frame_sources": {"extracted": 11},
            }
        ],
        progress={"outcome": {"generated": 11}},
    )


def _markers_job(job_id: str = "7c1f09aa-0000-4000-8000-000000000002", **overrides) -> dict:
    base = {
        "library_name": "Intro & Credits · Rick and Morty S01",
        "kind": "intro_credits",
        "priority": 3,
        "config": {
            "kind": "intro_credits",
            "source": "sonarr",
            "libraries": [],
            "file_paths": ["/data/tv/Rick and Morty/Season 01/e01.mkv"],
            "follows_job_id": "e64567e1-0000-4000-8000-000000000001",
            "force": False,
        },
        "publishers": [
            {
                "server_id": "plex-1",
                "server_name": "Home Plex",
                "server_type": "plex",
                "counts": {"markers_written": 8, "markers_none": 3},
            },
            {
                "server_id": "jf-1",
                "server_name": "Home Jellyfin",
                "server_type": "jellyfin",
                "counts": {"markers_written": 8, "markers_up_to_date": 3},
            },
            {
                "server_id": "emby-1",
                "server_name": "Home Emby",
                "server_type": "emby",
                "counts": {"markers_skipped": 11},
                "messages": {"markers_skipped": "Emby plugin not installed"},
            },
        ],
        "progress": {"outcome": {"markers_published": 8, "markers_none": 3}},
    }
    base.update(overrides)
    return _job(job_id, **base)


def _serve_jobs(page: Page, jobs_ref: dict) -> None:
    """GET /api/jobs?... returns ``jobs_ref["jobs"]`` at call time, so a test can change the queue mid-test."""

    def handler(route: Route) -> None:
        selected = jobs_ref["jobs"]
        status = parse_qs(urlparse(route.request.url).query).get("status", [""])[0]
        if status in {"active", "paused"}:
            selected = [job for job in selected if job["status"] in {"pending", "running"}]
            if status == "paused":
                selected = [job for job in selected if job.get("paused")]
        elif status and status != "all":
            selected = [job for job in selected if job["status"] == status]
        _fulfill_json(route, {"jobs": selected, "total": len(selected), "page": 1, "pages": 1})

    page.route("**/api/jobs?**", handler)


def show_queue(page: Page, jobs: list[dict]) -> None:
    """Serve ``jobs`` as the Dashboard's queue from now on, and reload so their rows are drawn."""
    _serve_jobs(page, {"jobs": jobs})
    page.reload()
    if any(job["status"] not in {"pending", "running"} for job in jobs):
        page.locator("#jobStatusFilter").select_option("")


def open_job_from_row(page: Page, job_id: str) -> None:
    """Open a job's dialog with the View logs button on its queue row."""
    page.locator(f'#job-row-{job_id} button[aria-label="View logs"]').click()
    expect(page.locator("#logsModal")).to_be_visible()


def _serve_file_lists(page: Page, file_lists: dict, asked: list[str]) -> None:
    """GET /api/jobs/<id>/file-list answers ``file_lists[id]`` (no files by default) and records each id asked."""

    def handler(route: Route) -> None:
        job_id = route.request.url.split("/api/jobs/", 1)[1].split("/", 1)[0]
        asked.append(job_id)
        _fulfill_json(route, file_lists.get(job_id, {"files": [], "total": 0}))

    page.route("**/api/jobs/*/file-list*", handler)


def _files_response(files: list[dict]) -> dict:
    return {
        "files": files,
        "page": 1,
        "total_pages": 1,
        "filtered_count": len(files),
        "total": len(files),
        "processed_total": len(files),
        "list_truncated": False,
    }


# A server's edit dialog


CONFIRMED_AT = "2026-09-01T10:00:00+00:00"


PLEX_DB = "/plex/Library/Application Support/Plex Media Server/Plug-in Support/Databases/com.plexapp.plugins.library.db"


def _libraries(vendor: str) -> list[dict]:
    # The kind the app stores for a TV library: plexapi's METADATA_TYPE for Plex, the CollectionType for the others.
    tv = "episode" if vendor == "plex" else "tvshows"
    return [
        {"id": "1", "name": "Movies", "kind": "movie", "enabled": True, "remote_paths": []},
        {"id": "2", "name": "TV Shows", "kind": tv, "enabled": True, "remote_paths": []},
        {"id": "3", "name": "Sports", "kind": tv, "enabled": True, "remote_paths": []},
    ]


# The stored ``markers.plex.agent`` blocks, and whether each means Plex's database is reached through a node.
_AGENT_BLOCKS = [
    pytest.param({"enabled": True, "node_id": "n-pc"}, True, id="node"),
    pytest.param({"enabled": True, "node_id": None}, True, id="node-not-moved-by-upgrade"),
    pytest.param(None, False, id="no-block"),
    pytest.param({"enabled": False, "node_id": "n-pc"}, False, id="switched-off"),
]


def _plex_server(markers: dict | None = None) -> dict:
    return {
        "id": "plex-1",
        "type": "plex",
        "name": "Plex Lab",
        "enabled": True,
        "url": "http://plex.invalid:32400",
        "auth": {"method": "token"},
        "verify_ssl": True,
        "timeout": 30,
        "libraries": _libraries("plex"),
        "path_mappings": [],
        "exclude_paths": [],
        "output": {"adapter": "plex_bundle", "plex_config_folder": "/tmp"},
        "markers": markers
        or {
            "enabled": False,
            "library_ids": None,
            "plex": {"db_write_confirmed_at": None, "on_plex_redetect": "restore"},
        },
    }


def _plex_markers_on(library_ids: list[str] | None = None, redetect: str = "restore") -> dict:
    return {
        "enabled": True,
        "library_ids": library_ids,
        "plex": {"db_write_confirmed_at": CONFIRMED_AT, "on_plex_redetect": redetect},
    }


def _vendor_server(vendor: str, server_id: str, markers: dict | None = None) -> dict:
    return {
        "id": server_id,
        "type": vendor,
        "name": f"{vendor.title()} Lab",
        "enabled": True,
        "url": f"http://{vendor}.invalid:8096",
        "auth": {"method": "api_key"},
        "verify_ssl": True,
        "timeout": 30,
        "libraries": _libraries(vendor),
        "path_mappings": [],
        "exclude_paths": [],
        "output": {},
        "markers": markers or {"enabled": False, "library_ids": None},
    }


def _status(server: dict, state: str, message: str = "", details: dict | None = None) -> dict:
    can_show = {
        "plex": ["intro", "credits"],
        "jellyfin": ["intro", "credits", "recap", "preview"],
        "emby": ["intro", "credits"],
    }[server["type"]]
    return {
        "server_id": server["id"],
        "server_type": server["type"],
        "enabled": server["markers"]["enabled"],
        "settings": server["markers"],
        "capability": {"state": state, "message": message, "details": details or {}, "warning": ""},
        "can_show": can_show,
        "libraries": [
            {"id": lib["id"], "name": lib["name"], "kind": lib["kind"], "default_selected": lib["name"] != "Sports"}
            for lib in server["libraries"]
        ],
    }


def _plex_ready_details(**overrides) -> dict:
    details = {
        "db_path": PLEX_DB,
        "fs_type": "ext4",
        "lock_holder": True,
        "plex_pass": True,
        "plex_version": "1.43.0.10162",
        "detection": {"intro": "scheduled", "credits": "scheduled"},
    }
    details.update(overrides)
    return details


def _mock_server_page(page: Page, server: dict, status: dict | None, *, status_code: int = 200) -> dict:
    """Route the Servers page + Edit dialog for one server; returns the captured requests."""
    captured: dict = {"puts": [], "installs": [], "status_calls": 0}
    state = {"status": status, "status_code": status_code}

    def list_handler(route: Route) -> None:
        if route.request.method == "GET":
            _fulfill_json(route, {"servers": [server]})
        else:
            route.continue_()

    def single_handler(route: Route) -> None:
        if route.request.method == "GET":
            _fulfill_json(route, server)
        elif route.request.method == "PUT":
            captured["puts"].append(route.request.post_data_json)
            _fulfill_json(route, server)
        else:
            route.continue_()

    def status_handler(route: Route) -> None:
        captured["status_calls"] += 1
        if state["status_code"] != 200:
            _fulfill_json(route, {"error": "Couldn't check this server's Intro & Credits status"}, state["status_code"])
        else:
            _fulfill_json(route, state["status"])

    captured["install_answer"] = {"ok": True, "steps": []}

    def install_handler(route: Route) -> None:
        captured["installs"].append({"method": route.request.method, "url": route.request.url})
        _fulfill_json(route, captured["install_answer"])

    mock_server_connection_probe(page, ok=True, server_name=server["name"])
    mock_server_previews_readiness(page, vendor=server["type"], critical_count=0)
    page.route("**/api/servers", list_handler)
    page.route(f"**/api/servers/{server['id']}", single_handler)
    # The trailing * takes the ?refresh=1 a re-check asks with.
    page.route(f"**/api/markers/servers/{server['id']}/status*", status_handler)
    page.route(f"**/api/servers/{server['id']}/install-plugin", install_handler)
    captured["state"] = state
    return captured


def _open_tab(page: Page, app_url: str, server: dict, tab: str = "markers") -> None:
    page.goto(f"{app_url}/servers")
    page.wait_for_load_state("domcontentloaded")
    edit_btn = page.locator(f".edit-server-btn[data-id='{server['id']}']")
    edit_btn.wait_for(state="visible", timeout=10000)
    # Opened, not just visible: its focus trap starts when it has, and would take the focus from a dialog opened
    # over it before then.
    watch_modal_shown(page, "editServerModal")
    edit_btn.click()
    expect_server_dialog(page)
    expect_modal_shown(page, "editServerModal")
    _switch_tab(page, tab)


def _switch_tab(page: Page, tab: str) -> None:
    tab = "processing" if tab in {"markers", "loudness"} else tab
    page.locator(f'#editServerModal [data-bs-target="#edit-tab-{tab}"]').click()
    expect(page.locator(f"#edit-tab-{tab}")).to_be_visible(timeout=5000)


def _save_and_read_put(page: Page, server_id: str) -> dict:
    """Click Save and return the body of the one PUT the page sent until the dialog closed."""
    puts: list[Request] = []

    def record(request: Request) -> None:
        if request.method == "PUT" and request.url.endswith(f"/api/servers/{server_id}"):
            puts.append(request)

    touch_edit_form(page)
    page.on("request", record)
    with page.expect_response(lambda r: r.url.endswith(f"/api/servers/{server_id}") and r.request.method == "PUT"):
        page.locator("#editServerSave").click()
    expect(page.locator("#editServerModal")).to_be_hidden(timeout=10000)
    page.remove_listener("request", record)
    assert len(puts) == 1, f"expected exactly one PUT, got {len(puts)}"
    return puts[0].post_data_json


def _tooltip(locator: Locator) -> str | None:
    """An element's hover text. Bootstrap moves ``title`` to ``data-bs-original-title`` once the tooltip is set up."""
    return locator.evaluate("el => el.getAttribute('data-bs-original-title') || el.getAttribute('title')")


# Info buttons


MORE = "Click for more."


# What a rendered ⓘ says about itself: whether a detail is attached (the three ways app.js's click handler finds
# one), its hover text, whether it has the pointer class, and the cursor it actually shows.
_AUDIT_JS = """() => Array.from(document.querySelectorAll('.info-icon')).map((el) => {
    const tpl = el.dataset.explainTemplate ? document.getElementById(el.dataset.explainTemplate) : null;
    return {
        where: el.id || el.getAttribute('data-explain-title') || el.closest('label, h6, th, div')?.textContent.trim().slice(0, 60) || '',
        hasDetail: !!(el._explanationHtml || (tpl && tpl.innerHTML.trim()) || el.dataset.explainHtml),
        hint: el.getAttribute('data-bs-original-title') ?? el.getAttribute('title') ?? '',
        pointerClass: el.classList.contains('info-icon-more'),
        cursor: getComputedStyle(el).cursor,
    };
})"""


# Seeded servers


def _seeded_server() -> dict:
    """A Plex server entry in the on-disk shape (matches settings.json schema)."""
    return {
        "id": "plex-edit-test",
        "type": "plex",
        "name": "Original Plex",
        "enabled": True,
        "url": "http://plex.invalid:32400",
        "auth": {"method": "token", "token": "x" * 20},
        "verify_ssl": True,
        "timeout": 60,
        "libraries": [
            {"id": "1", "name": "Movies", "remote_paths": [], "enabled": True},
            {"id": "2", "name": "TV Shows", "remote_paths": [], "enabled": True},
            {"id": "3", "name": "Music", "remote_paths": [], "enabled": False},
        ],
        "path_mappings": [],
        "exclude_paths": [],
        "output": {
            "adapter": "plex_bundle",
            # Use /tmp because it always exists in CI; the server-payload
            # validator rejects nonexistent paths with HTTP 400.
            "plex_config_folder": "/tmp",
            "frame_interval": 10,
        },
    }


# A webhook makes a preview job only for a file in a library with Previews on, so this server holds /data/TV.
# A Plex server with no address or token: a job stops in configuration validation, so it fails without a worker.
_UNFINISHED_PLEX = [{"id": "plex-1", "name": "Plex", "type": "plex", "enabled": True}]

_WEBHOOK_SERVERS = [
    {
        "id": "jf-1",
        "type": "jellyfin",
        "name": "Jellyfin",
        "enabled": True,
        "url": "http://127.0.0.1:9",
        "auth": {"method": "api_key", "api_key": "k"},
        "libraries": [{"id": "1", "name": "TV", "remote_paths": ["/data/TV"], "enabled": True}],
    }
]


# Logs and activity


def _resume(page: Page, vendor: str, *, missing: bool = False) -> tuple[list, list]:
    mock_settings_get(page)
    mock_setup_status(page, complete=False)
    mock_system_status(page)
    mock_check_files(page)
    state = {"step": 3, "data": {"chosenVendor": vendor, "chosenEjServerId": "saved-server"}}
    saves, updates = [], []

    def state_route(route):
        if route.request.method == "POST":
            body = route.request.post_data_json
            saves.append(body)
            state.update(body)
            _fulfill_json(route, {"success": True})
        else:
            _fulfill_json(route, state)

    def server_route(route):
        if route.request.method == "PATCH":
            updates.append(route.request.post_data_json)
        _fulfill_json(
            route,
            {
                "id": "saved-server",
                "name": "Home " + vendor.title(),
                "type": vendor,
                "libraries": [{"id": "1", "name": "Movies", "remote_paths": ["/server"], "enabled": True}],
                "path_mappings": [{"remote_prefix": "/server", "local_prefix": "/media"}],
                "exclude_paths": [{"value": "/media/trailers", "type": "path"}],
            },
            status=404 if missing else 200,
        )

    page.route("**/api/setup/state", state_route)
    page.route("**/api/servers/saved-server", server_route)
    page.route(
        "**/api/settings/validate-local-path", lambda route: _fulfill_json(route, {"exists": True, "readable": True})
    )
    return saves, updates


def _activity(page):
    events = [
        {
            "timestamp": "2026-10-04T10:00:00Z",
            "source": "sonarr",
            "status": "triggered",
            "server_id": "p",
            "server_name": "Home Plex",
            "server_type": "plex",
            "title": "The Example",
            "files_preview": ["/media/episode.mkv"],
        },
        {
            "timestamp": "2026-10-04T09:00:00Z",
            "source": "radarr",
            "status": "error",
            "server_id": "j",
            "server_name": "Home Jellyfin",
            "server_type": "jellyfin",
            "title": "Another movie",
        },
    ]
    page.route("**/api/webhooks/history", lambda route: _fulfill_json(route, {"events": events}))


def _logs(page):
    page.route("**/socket.io/**", lambda route: route.abort())
    page.route(
        "**/api/logs/history**",
        lambda route: _fulfill_json(
            route,
            {
                "lines": [
                    {
                        "ts": "2026-10-04 10:00:00.000",
                        "level": "INFO",
                        "mod": "worker",
                        "func": "process",
                        "line": 42,
                        "msg": "Processing /media/Example.mkv",
                    },
                    {
                        "ts": "2026-10-04 10:01:00.000",
                        "level": "ERROR",
                        "mod": "publisher",
                        "func": "publish",
                        "line": 17,
                        "msg": "Permission denied <script>alert(1)</script>",
                    },
                ],
                "has_more": False,
            },
        ),
    )


# Menus


# True once the section sits right under the pinned navbar (at the page's scroll-padding-top), or, for a section too
# near the end to get there, once the page is scrolled to its end with the section on screen.
_LANDED = """(id) => {
    const top = document.getElementById(id).getBoundingClientRect().top;
    const pad = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
    const atEnd = Math.ceil(window.scrollY + window.innerHeight) >= document.documentElement.scrollHeight - 1;
    return Math.abs(top - pad) <= 2 || (atEnd && top >= pad - 2 && top < window.innerHeight - 100);
}"""


def _box(page: Page, selector: str) -> dict:
    box = page.locator(selector).bounding_box()
    assert box is not None, f"{selector} has no box"
    return box


def _expect_landed(page: Page, anchor: str) -> None:
    page.wait_for_function(_LANDED, arg=anchor, timeout=10_000)
    nav = _box(page, "nav.navbar")
    assert _box(page, f"#{anchor}")["y"] >= nav["y"] + nav["height"]
    # And stays there while the page fills in from its API calls (which once pushed Settings sections off screen).
    try:
        page.wait_for_load_state("networkidle", timeout=2000)
    except PlaywrightTimeoutError:
        pass  # A page that keeps polling is never idle; the API calls it makes at load have long finished.
    assert page.evaluate(_LANDED, anchor)


# Setup wizard


def expect_wizard_step(page: Page, step: int) -> None:
    # Scoped to .setup-step: the progress indicator has data-step attributes too.
    expect(page.locator(f'div.setup-step[data-step="{step}"]')).to_have_class("setup-step active")


def connect_plex_by_hand(page: Page) -> None:
    """On step 1, pick Plex and connect with a URL and token (no sign-in popup), until Next is enabled."""
    page.locator('.wizard-vendor-btn[data-vendor="plex"]').click()
    page.evaluate("document.getElementById('manualConnectDetails').open = true")
    page.locator("#manualPlexUrl").fill("http://plex.local:32400")
    page.locator("#manualPlexToken").fill("tok")
    page.locator("#manualPlexTestBtn").click()
    expect(page.locator("#manualPlexResult")).to_contain_text("Connected", timeout=5000)
    expect(page.locator("#step1Next")).to_be_visible()
    expect(page.locator("#step1Next")).to_be_enabled()


def fill_emby_connection(page: Page, app_url: str) -> None:
    """Open the wizard, pick Emby and fill its URL, username and password."""
    page.goto(f"{app_url}/setup")
    page.locator('.wizard-vendor-btn[data-vendor="emby"]').click()
    page.locator("#serverUrl").fill("http://emby.local:8096")
    page.locator("#authUsername").fill("admin")
    page.locator("#authPassword").fill("hunter2")


def add_emby_server(page: Page, app_url: str) -> None:
    """Add an Emby server on step 1 and arrive on step 3. Needs ``mock_wizard`` and ``capture_servers_save``."""
    mock_emby_password_auth(page)
    mock_servers_test_connection(page, server_name="Test Emby")
    fill_emby_connection(page, app_url)
    page.locator("#serverName").fill("Test Emby")
    page.locator("#step-connect-test").click()
    expect(page.locator("#connectResult")).to_contain_text("Connected")
    page.locator("#step-result-save").click()
    expect_wizard_step(page, 3)


def drive_wizard_to(page: Page, app_url: str, step: int) -> None:
    """Open the wizard and walk the Plex path to ``step`` (1 to 5). Needs the mocks of ``mock_wizard``.

    Step 1 is left connected with Next enabled; step 2 ticks the first library on the way out.
    """
    page.goto(f"{app_url}/setup")
    page.wait_for_load_state("domcontentloaded")
    connect_plex_by_hand(page)
    if step >= 2:
        page.locator("#step1Next").click()
        expect_wizard_step(page, 2)
    if step >= 3:
        page.locator(".library-card").first.click()
        page.locator("#step2Next").click()
        expect_wizard_step(page, 3)
    if step >= 4:
        page.locator("#wizardPlexConfigFolder").fill("/plex")
        page.locator("#step3Next").click()
        expect_wizard_step(page, 4)
    if step >= 5:
        page.locator("#step4Next").click()
        expect_wizard_step(page, 5)


# Starting jobs by hand


_MANUAL_SERVERS = [
    {"id": "plex-1", "name": "Home Plex", "type": "plex", "enabled": True},
    {"id": "jf-1", "name": "Home Jellyfin", "type": "jellyfin", "enabled": True},
]


def _open_manual(page: Page, radio: str = "manualKindPreviews") -> None:
    page.get_by_role("button", name="Process a file or folder", exact=True).click()
    expect(page.locator("#manualTriggerModal")).to_be_visible()
    expect(page.locator("#manualServerScope option")).to_have_count(3)
    page.locator("#" + radio).check()


def _paste_paths(page: Page, paths: str) -> None:
    page.locator("#manualAdvanced summary").click()
    page.locator("#manualFilePaths").fill(paths)


# Schedules


def _seed_servers_for_schedule_modal(page: Page) -> None:
    """Common setup for the schedule modal: dashboard defaults + server list +
    /api/schedules with one Jellyfin schedule and one Plex schedule already in
    place so the table renders with vendor badges."""
    mock_dashboard_defaults(page)
    servers = [
        {
            "id": "plex-1",
            "name": "Home Plex",
            "type": "plex",
            "enabled": True,
            "status": "connected",
            "url": "http://plex.local:32400",
        },
        {
            "id": "jf-1",
            "name": "Home Jellyfin",
            "type": "jellyfin",
            "enabled": True,
            "status": "connected",
            "url": "http://jf.local:8096",
        },
        {
            "id": "emby-1",
            "name": "Home Emby",
            "type": "emby",
            "enabled": True,
            "status": "connected",
            "url": "http://emby.local:8096",
        },
    ]
    mock_media_servers_status(page, servers=servers)
    mock_servers_list(page, servers=servers)
    # Libraries endpoint: one library per server, grouped by server in the dialog.
    page.route(
        "**/api/libraries**",
        lambda r: _fulfill_json(
            r,
            {
                "libraries": [
                    {
                        "id": "1",
                        "name": "TV Shows",
                        "type": "show",
                        "server_id": "plex-1",
                        "server_name": "Home Plex",
                        "server_type": "plex",
                    },
                    {
                        "id": "lib-1",
                        "name": "Movies",
                        "type": "movie",
                        "server_id": "jf-1",
                        "server_name": "Home Jellyfin",
                        "server_type": "jellyfin",
                    },
                    {
                        "id": "lib-2",
                        "name": "Films",
                        "type": "movie",
                        "server_id": "emby-1",
                        "server_name": "Home Emby",
                        "server_type": "emby",
                    },
                ]
            },
        ),
    )
    # Schedules list (empty initially so the table renders without
    # cluttering up the assertions).
    page.route(
        "**/api/schedules",
        lambda r: _fulfill_json(r, {"schedules": []}) if r.request.method == "GET" else r.continue_(),
    )


def _open_new_schedule(page: Page, app_url: str) -> None:
    page.goto(f"{app_url}/automation#schedules")
    page.wait_for_load_state("domcontentloaded")
    # Opened, not just visible: a click that lands while the dialog is still sliding in can miss.
    watch_modal_shown(page, "newScheduleModal")
    page.locator('button:has-text("Add schedule")').first.click()
    expect(page.locator("#newScheduleForm")).to_be_visible(timeout=2000)
    expect_modal_shown(page, "newScheduleModal")


def _capture_schedule_writes(page: Page, schedules: list[dict]) -> list[tuple[str, dict]]:
    """GET /api/schedules serves ``schedules``; POST and PUT bodies are captured as ``(method, body)``."""
    captured: list[tuple[str, dict]] = []

    def handler(route: Route) -> None:
        method = route.request.method
        if method in ("POST", "PUT"):
            captured.append((method, route.request.post_data_json or {}))
            _fulfill_json(route, {"id": "sch-ic", "enabled": True}, status=201 if method == "POST" else 200)
        else:
            _fulfill_json(route, {"schedules": schedules})

    page.route("**/api/schedules", handler)
    page.route("**/api/schedules/*", handler)
    return captured


def _save_schedule(page: Page, path: str, method: str = "POST") -> None:
    """Click Save and wait for the write's RESPONSE: waiting for the request would let a caller's assertion run
    before ``_capture_schedule_writes`` recorded the body (it flakes under ``-n 8``)."""
    with page.expect_response(lambda r: r.request.method == method and r.url.endswith(path), timeout=5000):
        page.locator("#scheduleSubmitBtn").click()


# Worker groups


def open_worker_groups_settings(page: Page, url: str) -> list:
    mock_settings_get(page)
    mock_setup_status(page, complete=True)
    mock_system_status(page)
    mock_settings_backups(page)
    captured = capture_settings_save(page)
    page.goto(url + "/settings")
    expect(page.locator('#workerGroupRows [data-group-id="cpu-night"]')).to_be_visible()
    return captured


# Nodes page


def open_add_node(page: Page) -> Locator:
    """Open the Nodes page's Add node dialog from its button."""
    watch_modal_shown(page, "addNodeModal")
    page.locator("#nodesAddBtn").click()
    expect_modal_shown(page, "addNodeModal")
    return page.locator("#addNodeModal")


def open_add_worker_node(page: Page) -> Locator:
    """Open Add node on the command that sets up a worker node."""
    modal = open_add_node(page)
    modal.get_by_role("button", name="Help with the work").click()
    expect(page.locator("#addNodePair")).to_be_visible()
    return modal


def open_add_node_by_address(page: Page) -> Locator:
    """Open Add node on the address and key fields."""
    modal = open_add_node(page)
    page.locator("#addNodeByAddress").click()
    expect(page.locator("#addNodeUrl")).to_be_focused()
    return modal


# Servers page


def open_add_server(page: Page, app_url: str) -> None:
    """Open the Servers page's Add server dialog from its button."""
    page.goto(f"{app_url}/servers")
    page.locator(".page-actions button").wait_for(state="visible", timeout=10000)
    watch_modal_shown(page, "addServerModal")
    page.locator(".page-actions button").click()
    expect(page.locator("#addServerModal")).to_be_visible(timeout=5000)
    expect_modal_shown(page, "addServerModal")


# Settings page


def open_settings(page: Page, app_url: str, settings: dict | None = None) -> Page:
    """Open /settings on mocked data (saving is captured, not stored) and wait until the form is filled in."""
    mock_settings_get(page, settings=settings)
    mock_worker_groups(page)
    mock_setup_status(page, complete=True, plex_authenticated=True)
    mock_system_status(page)
    mock_settings_backups(page)
    capture_settings_save(page)
    page.goto(f"{app_url}/settings")
    # The GPU cards are drawn once loadSettings() has filled the form and the GPU answer is in.
    expect(page.locator("#gpuConfigList .gpu-tuning-threads")).to_have_count(2)
    return page
