"""Shared Playwright route-mock helpers for the e2e suite.

Every helper takes a ``page`` and registers ``page.route()`` handlers
that intercept the relevant API endpoints and return canned responses.
This keeps the wizard / settings / dashboard tests self-contained: no
real Plex/Emby/Jellyfin needed, and writeable endpoints don't pollute
the session-scoped subprocess's settings.json/jobs.db.

Two flavours of helper:

* ``mock_*`` — fire-and-forget; just register the route.
* ``capture_*`` — register the route AND return a list that captures
  the JSON bodies sent to it. Tests can assert against the captured
  payload to verify the wizard/page sent the right shape.

Every handler that captures MUST append before it calls ``_fulfill_json``: tests wait for the *response* to know the
body was recorded (waiting for the request doesn't, the browser sends that before this handler runs), so fulfilling
first silently reintroduces a capture race that only shows under ``-n 8``.

A handler that serves only some methods hands the others over with ``route.fallback()``, so two mocks of one URL work
together. ``route.continue_()`` would send them to the network past the other mock.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.sync_api import Locator, Page, Request, Route

from media_preview_generator.worker_groups import MAX_CPU_WORKERS, MAX_GPU_WORKERS


def save_evidence(target: Page | Locator, filename: str, **options: Any) -> None:
    """Save a picture of ``target`` when ``MPG_UX_EVIDENCE_DIR`` asks for them, for a person to check."""
    folder = os.environ.get("MPG_UX_EVIDENCE_DIR")
    if not folder:
        return
    Path(folder).mkdir(parents=True, exist_ok=True)
    target.screenshot(path=str(Path(folder) / filename), animations="disabled", **options)


def _fulfill_json(route: Route, body: Any, status: int = 200) -> None:
    route.fulfill(
        status=status,
        content_type="application/json",
        body=json.dumps(body),
    )


# ---------------------------------------------------------------------------
# Plex (wizard step 2 + manual sign-in)
# ---------------------------------------------------------------------------


def mock_plex_libraries(page: Page, libs: list[dict] | None = None, status: int = 200) -> None:
    """GET /api/plex/libraries — default 3 sensible libraries (Movies, TV, Other)."""
    if libs is None:
        libs = [
            {"id": "1", "name": "Movies", "type": "movie", "agent": "tv.plex.agents.movie"},
            {"id": "2", "name": "TV Shows", "type": "show", "agent": "tv.plex.agents.series"},
            {"id": "3", "name": "Documentaries", "type": "movie", "agent": "tv.plex.agents.movie"},
        ]
    body = {"libraries": libs} if status == 200 else {"error": "Unauthorized", "libraries": []}

    def handler(route: Route) -> None:
        _fulfill_json(route, body, status=status)

    page.route("**/api/plex/libraries**", handler)


def mock_plex_test(page: Page, server_name: str = "Attic Plex") -> None:
    """POST /api/plex/test: the connected server's own name."""

    def handler(route: Route) -> None:
        _fulfill_json(route, {"success": True, "server_name": server_name, "error": None})

    page.route("**/api/plex/test", handler)


# ---------------------------------------------------------------------------
# Servers (CRUD + auth + test-connection)
# ---------------------------------------------------------------------------


def mock_servers_list(page: Page, servers: list[dict] | None = None) -> None:
    """GET /api/servers — return a static list. Doesn't intercept POST."""
    servers = servers if servers is not None else []

    def handler(route: Route) -> None:
        if route.request.method == "GET":
            _fulfill_json(route, {"servers": servers})
        else:
            route.fallback()

    page.route("**/api/servers", handler)


def capture_servers_save(
    page: Page,
    vendor: str = "plex",
    *,
    server_id: str = "srv-test-1",
    extra_response: dict | None = None,
) -> list[dict]:
    """Mock POST /api/servers (+ PATCH for path-mapping updates) and capture bodies.

    Tests assert against captured[0] to verify the wizard/page sent the
    right payload shape (URL, auth, output, etc.). The PATCH mock keeps
    the post-3.8 Emby/Jellyfin wizard flow happy — Step 3 of the wizard
    now PATCHes the just-added server with {path_mappings, exclude_paths}
    after vendor-parity changes, and without this stub it would hit the
    real backend and 404 because the server doesn't exist in the test fixture.
    """
    captured: list[dict] = []
    response = {
        "id": server_id,
        "type": vendor,
        "name": f"{vendor.title()} Test",
        "enabled": True,
        "libraries": [],
        "path_mappings": [],
        "exclude_paths": [],
        **(extra_response or {}),
    }

    def handler(route: Route) -> None:
        if route.request.method == "POST":
            captured.append(route.request.post_data_json or {})
            _fulfill_json(route, response, status=201)
        elif route.request.method == "GET":
            _fulfill_json(route, {"servers": []})
        else:
            route.fallback()

    def patch_handler(route: Route) -> None:
        # PATCH /api/servers/<id> — used by the E/J wizard Step 3 to attach
        # path mappings + exclude paths to the just-added server. Returns
        # the updated record shape the route normally produces.
        if route.request.method in ("GET", "PATCH", "PUT"):
            _fulfill_json(route, response)
        else:
            route.fallback()

    page.route("**/api/servers", handler)
    page.route(f"**/api/servers/{server_id}", patch_handler)
    return captured


def record_server_patches(page: Page, server_id: str) -> list[dict]:
    """The bodies of PATCH /api/servers/<id>, in order. The mock or route registered before it answers them."""
    patched: list[dict] = []

    def record(route: Route) -> None:
        if route.request.method == "PATCH":
            patched.append(route.request.post_data_json)
        route.fallback()

    page.route(f"**/api/servers/{server_id}", record)
    return patched


def mock_servers_test_connection(
    page: Page,
    ok: bool = True,
    *,
    server_name: str = "Test Server",
    version: str | None = "1.40.0",
    message: str = "Connected",
) -> None:
    """POST /api/servers/test-connection — connection probe used by Add Server modal."""
    body = {
        "ok": ok,
        "server_id": "machine-1" if ok else None,
        "server_name": server_name if ok else None,
        "version": version if ok else None,
        "message": message,
    }

    def handler(route: Route) -> None:
        _fulfill_json(route, body)

    page.route("**/api/servers/test-connection", handler)


def mock_emby_password_auth(page: Page, ok: bool = True, *, token: str = "emby-tok") -> None:
    """POST /api/servers/auth/emby/password."""
    body = {
        "ok": ok,
        "access_token": token if ok else None,
        "user_id": "emby-user-1" if ok else None,
        "server_id": "emby-machine-1" if ok else None,
        "server_name": None,
        "message": "Authenticated" if ok else "Invalid credentials",
    }

    def handler(route: Route) -> None:
        _fulfill_json(route, body)

    page.route("**/api/servers/auth/emby/password", handler)


def mock_jellyfin_quick_connect(
    page: Page,
    *,
    code: str = "ABC123",
    secret: str = "qc-secret",
    poll_attempts_until_authenticated: int = 1,
    final_token: str = "jf-qc-tok",
) -> list[bool]:
    """Mock the three Jellyfin Quick Connect endpoints to walk through the device-code flow.

    initiate → returns the code+secret.
    poll → authenticated from poll number ``poll_attempts_until_authenticated`` on, still waiting before it, so 1
            never shows the pending state.
    exchange → returns the final access_token + user_id.

    Returns what each poll was told: False while waiting, True once authenticated.
    """
    polls: list[bool] = []

    def initiate(route: Route) -> None:
        _fulfill_json(route, {"ok": True, "code": code, "secret": secret, "message": "Initiated"})

    def poll(route: Route) -> None:
        authenticated = len(polls) + 1 >= poll_attempts_until_authenticated
        polls.append(authenticated)
        message = "Approved" if authenticated else "Pending"
        _fulfill_json(route, {"ok": True, "authenticated": authenticated, "message": message})

    def exchange(route: Route) -> None:
        _fulfill_json(
            route,
            {
                "ok": True,
                "access_token": final_token,
                "user_id": "jf-qc-user",
                "server_id": "jf-machine-1",
                "server_name": "Jellyfin",
                "message": "Authenticated via Quick Connect",
            },
        )

    page.route("**/api/servers/auth/jellyfin/quick-connect/initiate", initiate)
    page.route("**/api/servers/auth/jellyfin/quick-connect/poll", poll)
    page.route("**/api/servers/auth/jellyfin/quick-connect/exchange", exchange)
    return polls


def mock_server_connection_probe(
    page: Page,
    *,
    ok: bool = True,
    server_name: str = "Jellyfin Test",
    version: str | None = "10.11.8",
    message: str = "Connected",
) -> None:
    """POST /api/servers/<id>/test-connection — per-card connection probe.

    Runs sequentially per server on /servers page load. On success
    the readiness probe fires next; on failure the readiness probe
    is skipped (gated in servers.js).
    """
    body = {
        "ok": ok,
        "server_id": "machine-1" if ok else None,
        "server_name": server_name if ok else None,
        "version": version if ok else None,
        "message": message if ok else "Connection failed",
    }

    def handler(route: Route) -> None:
        _fulfill_json(route, body)

    page.route("**/api/servers/*/test-connection", handler)


def mock_server_previews_readiness(
    page: Page,
    *,
    vendor: str = "jellyfin",
    critical_count: int = 1,
    recommended_count: int = 0,
) -> None:
    """GET /api/servers/<id>/previews-readiness — drives the inline
    ✓/⚠/❗ glyph next to each server name on /servers.

    Returns the unified envelope {vendor, overall_ok, sections[]}
    with at least one section containing the requested number of
    critical / recommended failing checks.
    """
    checks = []
    for i in range(critical_count):
        checks.append(
            {
                "id": f"critical-{i}",
                "label": f"Critical check {i}",
                "tooltip": "Critical issue",
                "explanation": "",
                "ok": False,
                "severity": "critical",
                "current": False,
                "recommended": True,
                "actions": {},
                "reason": "Needs attention",
                "meta": {},
            }
        )
    for i in range(recommended_count):
        checks.append(
            {
                "id": f"rec-{i}",
                "label": f"Recommended check {i}",
                "tooltip": "Recommended improvement",
                "explanation": "",
                "ok": False,
                "severity": "recommended",
                "current": False,
                "recommended": True,
                "actions": {},
                "reason": "Could be improved",
                "meta": {},
            }
        )
    overall_ok = len(checks) == 0
    worst_severity = "critical" if critical_count else ("recommended" if recommended_count else "info")
    payload = {
        "vendor": vendor,
        "overall_ok": overall_ok,
        "sections": [
            {
                "id": "library_settings",
                "title": "Library settings",
                "ok": overall_ok,
                "severity": worst_severity,
                "checks": checks,
            }
        ],
    }
    page.route(
        "**/api/servers/*/previews-readiness",
        lambda route: _fulfill_json(route, payload),
    )


def mock_servers_refresh_libraries(page: Page, count: int = 2) -> list[str]:
    """POST /api/servers/<id>/refresh-libraries. Returns a list capturing each call's url, so a test can pin
    which server was refreshed (the glob matches any id)."""
    called: list[str] = []

    def handler(route: Route) -> None:
        called.append(route.request.url)
        server_id = route.request.url.rsplit("/", 2)[1]
        libraries = [
            {"id": str(n), "name": f"Library {n}", "remote_paths": [f"/data/{n}"], "enabled": True, "kind": "movie"}
            for n in range(1, count + 1)
        ]
        _fulfill_json(route, {"server_id": server_id, "count": count, "libraries": libraries, "new_libraries_off": []})

    page.route("**/api/servers/*/refresh-libraries", handler)
    return called


# ---------------------------------------------------------------------------
# Setup wizard endpoints
# ---------------------------------------------------------------------------


def checked_file(library: str = "Movies", status: str = "ok", **fields) -> dict:
    """One row of a check-files answer: a library folder's file, usable unless ``status`` says otherwise."""
    path = f"/media/{library}/Film (2024).mkv"
    return {
        "library_id": "1",
        "library": library,
        "server_path": path,
        "local_path": path,
        "status": status,
        "reason": "",
        "title": f"{library} film",
        "size": 1000,
        **fields,
    }


def mock_check_files(
    page: Page, files: list[dict] | None = None, suggested: list[dict] | None = None, *, saves_beside: bool = False
) -> list[dict]:
    """POST /api/servers/<id>/check-files. Returns the bodies sent, each with its ``server_id``.

    ``files`` defaults to one usable film. Change the two lists between calls to change the next answer.
    """
    answer = {
        "files": [checked_file()] if files is None else files,
        "suggested_mappings": suggested or [],
        "saves_beside_the_video": saves_beside,
    }
    asked: list[dict] = []

    def handler(route: Route) -> None:
        asked.append({"server_id": route.request.url.rsplit("/", 2)[1], **(route.request.post_data_json or {})})
        _fulfill_json(route, answer)

    page.route("**/api/servers/*/check-files", handler)
    return asked


def mock_setup_workers(page: Page) -> list[bool]:
    """POST /api/setup/workers. Returns a list with an entry for each call."""
    called: list[bool] = []

    def handler(route: Route) -> None:
        called.append(True)
        _fulfill_json(route, {"success": True})

    page.route("**/api/setup/workers", handler)
    return called


def mock_first_preview(
    page: Page,
    *,
    outcome: str = "generated",
    reason: str = "",
    preview: dict | None = None,
    ends: str = "completed",
    error: str | None = None,
) -> list[dict]:
    """The job the wizard's last step starts, its result and its preview. Returns the bodies that started it.

    The job runs for two polls, so a check that looks once a second sees it. Then it has the status ``ends`` and the
    job's own ``error``, and its file ends with ``outcome`` and ``reason``; ``outcome=""`` leaves the file out.
    ``preview`` is what the app then finds for the file: a Plex BIF of 40 thumbnails by default, ``{}`` for nothing.
    """
    started: list[dict] = []
    polls: list[str] = []
    if preview is None:
        preview = {"kind": "bif", "path": "/plex/index-sd.bif", "server_id": "plex-1", "frame_count": 40}

    def start(route: Route) -> None:
        started.append(route.request.post_data_json)
        polls.clear()
        _fulfill_json(route, {"id": "job-1", "status": "pending", "progress": {"percent": 0}}, status=201)

    def job(route: Route) -> None:
        polls.append(route.request.url)
        done = {"status": ends, "progress": {"percent": 100}, "error": error}
        running = {"status": "running", "progress": {"percent": 42.4}}
        _fulfill_json(route, {"id": "job-1", "error": None, **(running if len(polls) < 3 else done)})

    page.route("**/api/jobs/manual", start)
    page.route("**/api/jobs/job-1", job)
    page.route(
        "**/api/jobs/job-1/files",
        lambda route: _fulfill_json(route, {"files": [{"outcome": outcome, "reason": reason}] if outcome else []}),
    )
    page.route("**/api/inspector/file?**", lambda route: _fulfill_json(route, {"preview": preview or None}))
    pixel = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
    page.route("**/api/bif/**", lambda route: route.fulfill(content_type="image/gif", body=pixel))
    return started


def mock_readiness(page: Page, checks: list[dict] | None = None) -> None:
    """GET /api/servers/<id>/previews-readiness with one section holding ``checks``; nothing to fix by default."""
    section = {"id": "server", "title": "Server", "checks": checks or []}
    page.route(
        "**/api/servers/*/previews-readiness",
        lambda route: _fulfill_json(route, {"overall_ok": not checks, "sections": [section]}),
    )


def mock_setup_complete(page: Page, redirect: str = "/") -> list[bool]:
    """POST /api/setup/complete — returns truthy redirect. Captures whether it was called."""
    called: list[bool] = []

    def handler(route: Route) -> None:
        called.append(True)
        _fulfill_json(route, {"success": True, "redirect": redirect})

    page.route("**/api/setup/complete", handler)
    return called


def mock_setup_status(
    page: Page, *, complete: bool = False, current_step: int = 0, plex_authenticated: bool = False
) -> None:
    """GET /api/setup/status — the wizard reads it to pick the step to resume, the dashboard to offer setup."""

    def handler(route: Route) -> None:
        _fulfill_json(
            route,
            {
                "configured": complete,
                "setup_complete": complete,
                "current_step": current_step,
                "plex_authenticated": plex_authenticated,
            },
        )

    page.route("**/api/setup/status", handler)


def mock_setup_state(page: Page, *, current_step: int = 1, state: dict | None = None) -> None:
    """GET + POST /api/setup/state — wizard persistence (resume capability).

    Without this mock, the wizard subprocess actually persists state to
    setup_state.json — so e.g. a previous test that walked to step 5
    leaves a state file that auto-resumes step 5 in the next test,
    hiding the vendor picker. Mock GET to always return step 1 + an
    empty state, and accept POSTs as no-ops.
    """

    def handler(route: Route) -> None:
        if route.request.method == "GET":
            _fulfill_json(route, {"step": current_step, "data": state or {}})
        else:
            _fulfill_json(route, {"success": True})

    page.route("**/api/setup/state", handler)


def mock_setup_skip(page: Page) -> list[bool]:
    """POST /api/setup/skip — used by step-1 'Skip setup' link."""
    called: list[bool] = []

    def handler(route: Route) -> None:
        called.append(True)
        _fulfill_json(route, {"success": True})

    page.route("**/api/setup/skip", handler)
    return called


# ---------------------------------------------------------------------------
# Settings + system
# ---------------------------------------------------------------------------


SETTINGS_DEFAULTS: dict = {
    "cpu_threads": 1,
    "thumbnail_interval": 2,
    "thumbnail_quality": 4,
    "tonemap_algorithm": "hable",
    "log_level": "INFO",
    "log_rotation_size": "10 MB",
    "log_retention_count": 5,
    "job_history_days": 30,
    "config_backup_keep": 10,
    "config_backup_max_age_days": 0,
    "gpu_config": [],
    "path_mappings": [],
    "exclude_paths": [],
    "plex_verify_ssl": True,
}


def mock_settings_get(page: Page, settings: dict | None = None) -> None:
    """GET /api/settings."""
    body = settings or SETTINGS_DEFAULTS

    def handler(route: Route) -> None:
        if route.request.method == "GET":
            _fulfill_json(route, body)
        else:
            route.fallback()

    page.route("**/api/settings", handler)


def capture_settings_save(page: Page) -> list[dict]:
    """POST /api/settings — captures bodies. Combine with mock_settings_get for read-back."""
    captured: list[dict] = []

    def handler(route: Route) -> None:
        if route.request.method == "POST":
            captured.append(route.request.post_data_json or {})
            _fulfill_json(route, {"success": True})
        else:
            route.fallback()

    page.route("**/api/settings", handler)
    return captured


def mock_settings_backups(
    page: Page, files: list[dict] | None = None, *, markers_restore_pending: bool = False
) -> None:
    """GET /api/settings/backups — multi-history shape."""
    if files is None:
        files = [
            {
                "name": "settings.json",
                "live_path": "/config/settings.json",
                "live_mtime": 2000.0,
                "backups": [
                    {
                        "filename": "settings.json.20260201-100000.bak",
                        "path": "/config/settings.json.20260201-100000.bak",
                        "timestamp": "20260201-100000",
                        "mtime": 1900.0,
                        "legacy": False,
                        "readable": True,
                    },
                    {
                        "filename": "settings.json.20260101-100000.bak",
                        "path": "/config/settings.json.20260101-100000.bak",
                        "timestamp": "20260101-100000",
                        "mtime": 1500.0,
                        "legacy": False,
                        "readable": True,
                    },
                    {
                        "filename": "settings.json.bak",
                        "path": "/config/settings.json.bak",
                        "timestamp": None,
                        "mtime": 500.0,
                        "legacy": True,
                        "readable": True,
                    },
                ],
                "has_bak": True,
                "bak_newer": False,
            }
        ]

    def handler(route: Route) -> None:
        if route.request.method == "GET":
            _fulfill_json(route, {"files": files, "markers_restore_pending": markers_restore_pending})
        else:
            route.fallback()

    page.route("**/api/settings/backups", handler)


def capture_settings_backups_restore(page: Page) -> list[dict]:
    """POST /api/settings/backups/restore — captures {file, backup} bodies."""
    captured: list[dict] = []

    def handler(route: Route) -> None:
        captured.append(route.request.post_data_json or {})
        body = captured[-1] if captured else {}
        _fulfill_json(
            route,
            {"success": True, "file": body.get("file"), "backup": body.get("backup")},
        )

    page.route("**/api/settings/backups/restore", handler)
    return captured


def mock_full_backup_restore(page: Page, *, restored: list[str] | None = None) -> list[dict]:
    """POST /api/settings/full-backup/restore: records each request's content type and body, answers success."""
    captured: list[dict] = []

    def handler(route: Route) -> None:
        request = route.request
        captured.append(
            {"content_type": request.headers.get("content-type", ""), "body": request.post_data_buffer or b""}
        )
        _fulfill_json(
            route,
            {
                "success": True,
                "restored": restored if restored is not None else ["settings.json", "auth.json"],
                "markers_restore_pending": False,
                "token_from_env": False,
            },
        )

    page.route("**/api/settings/full-backup/restore", handler)
    return captured


def mock_validate_plex_config_folder(
    page: Page, *, valid: bool = True, error: str | None = None, valid_paths: set[str] | None = None
) -> list[str]:
    """POST /api/settings/validate-plex-config-folder. Returns the paths it was asked about.

    ``valid_paths`` answers by the posted path (those are valid, every other is not) and overrides ``valid``.
    """
    found = {
        "exists": True,
        "valid_plex_structure": True,
        "shard_count": 16,
        "writable": True,
        "detail": "Plex config folder found, and this app can write to it.",
        "error": None,
        "suggested_folder": None,
    }
    missing = {
        "exists": False,
        "valid_plex_structure": False,
        "shard_count": 0,
        "writable": False,
        "detail": "",
        "error": error or "Folder not found",
        "suggested_folder": None,
    }
    asked: list[str] = []

    def handler(route: Route) -> None:
        path = route.request.post_data_json["path"]
        asked.append(path)
        ok = valid if valid_paths is None else path in valid_paths
        _fulfill_json(route, found if ok else missing)

    page.route("**/api/settings/validate-plex-config-folder", handler)
    return asked


def mock_validate_local_path(page: Page, *, exists: bool = True, error: str | None = None) -> None:
    """POST /api/settings/validate-local-path."""
    body = {"exists": exists, "readable": exists, "error": error}

    def handler(route: Route) -> None:
        _fulfill_json(route, body)

    page.route("**/api/settings/validate-local-path", handler)


def mock_system_status(page: Page, gpus: list[dict] | None = None) -> None:
    """GET /api/system/status — drives the per-GPU panel."""
    if gpus is None:
        gpus = [
            {"type": "nvidia", "device": "/dev/nvidia0", "name": "Test GPU 0", "status": "ok"},
            {"type": "nvidia", "device": "/dev/nvidia1", "name": "Test GPU 1", "status": "ok"},
        ]

    def handler(route: Route) -> None:
        _fulfill_json(
            route,
            {"gpus": gpus, "gpu_check_unfinished": "", "gpu_check_error": "", "running_job": None, "pending_jobs": 0},
        )

    page.route("**/api/system/status", handler)


def mock_system_rescan_gpus(page: Page, gpus: list[dict] | None = None) -> list[bool]:
    """POST /api/system/rescan-gpus — captures call + returns gpus."""
    called: list[bool] = []
    if gpus is None:
        gpus = [{"type": "nvidia", "device": "/dev/nvidia0", "name": "Test GPU 0", "status": "ok"}]

    def handler(route: Route) -> None:
        called.append(True)
        _fulfill_json(route, {"gpus": gpus, "gpu_check_unfinished": "", "gpu_check_error": ""})

    page.route("**/api/system/rescan-gpus", handler)
    return called


def mock_browse_directories(
    page: Page,
    entries: list[dict] | None = None,
    path: str | None = None,
    *,
    tree: dict[str, list[dict]] | None = None,
) -> None:
    """GET /api/system/browse — folder picker contents.

    If `path` is None, the mock echoes back the requested ``?path=`` query
    string so the picker can navigate. Pass an explicit `path` to pin the
    response (useful for "always return /plex" tests). ``tree`` gives each
    folder its own entries, for tests that move between folders.
    """
    from urllib.parse import parse_qs, urlparse

    if entries is None:
        entries = [{"name": name, "path": f"/{name}", "is_dir": True} for name in ("data", "plex", "config")]

    def handler(route: Route) -> None:
        if path is not None:
            resolved = path
        else:
            qs = parse_qs(urlparse(route.request.url).query)
            resolved = (qs.get("path") or ["/"])[0] or "/"
        _fulfill_json(
            route,
            {
                "path": resolved,
                "parent": None if resolved == "/" else os.path.dirname(resolved),
                "entries": entries if tree is None else tree.get(resolved, []),
                "error": None,
            },
        )

    page.route("**/api/system/browse**", handler)


def mock_token_set(page: Page, *, ok: bool = True, error: str | None = None) -> list[dict]:
    """POST /api/token/set."""
    captured: list[dict] = []
    body = {"success": True, "token": "****wxyz"} if ok else {"success": False, "error": error or "Bad token"}
    status = 200 if ok else 400

    def handler(route: Route) -> None:
        captured.append(route.request.post_data_json or {})
        _fulfill_json(route, body, status=status)

    page.route("**/api/token/set", handler)
    return captured


# What the route answers: secrets.token_urlsafe(32), shown in full this one time.
NEW_ACCESS_TOKEN = "f3Qk9Zr1vTn7YbXcJd2LmPa8SuWe4HgR0iOq5KxVt6M"


def mock_token_regenerate(page: Page) -> list[bool]:
    """POST /api/token/regenerate."""
    called: list[bool] = []

    def handler(route: Route) -> None:
        called.append(True)
        _fulfill_json(route, {"success": True, "token": NEW_ACCESS_TOKEN})

    page.route("**/api/token/regenerate", handler)
    return called


# ---------------------------------------------------------------------------
# Dashboard / pages with many endpoints — sensible defaults
# ---------------------------------------------------------------------------


def capture_posts(page: Page, pattern: str, response: dict, status: int = 201) -> list[dict]:
    """Answer each POST to ``pattern`` with ``response`` and collect the bodies; other methods go on to older routes.

    A body that isn't JSON raises here, and Playwright hands the error to the test at its next call.
    """
    captured: list[dict] = []

    def handler(route: Route) -> None:
        if route.request.method != "POST":
            route.fallback()
            return
        captured.append(route.request.post_data_json or {})
        _fulfill_json(route, response, status=status)

    page.route(pattern, handler)
    return captured


def mock_dashboard_defaults(page: Page, *, with_gpus: bool = True) -> None:
    """Register sensible defaults for every endpoint the dashboard polls.

    Tests that want to assert specific behaviour should override the
    relevant handler AFTER calling this (last-registered route wins
    in Playwright). Keeps test bodies focused on the assertion.
    """
    mock_setup_status(page, complete=True, plex_authenticated=True)
    mock_settings_get(page)

    if with_gpus:
        mock_system_status(
            page,
            gpus=[
                {"type": "nvidia", "device": "/dev/nvidia0", "name": "GPU 0", "status": "ok"},
            ],
        )
    else:
        mock_system_status(page, gpus=[])

    page.route("**/api/system/config", lambda r: _fulfill_json(r, {"gpu_threads": 0, "cpu_threads": 1}))
    mock_media_servers_status(page, servers=[])
    page.route("**/api/libraries", lambda r: _fulfill_json(r, {"libraries": []}))
    page.route(
        "**/api/jobs?**",
        lambda r: _fulfill_json(
            r,
            {
                "jobs": [],
                "filter_options": {"servers": [], "libraries": []},
                "chapter_warning_count": 0,
                "total": 0,
                "page": 1,
                "per_page": 50,
                "pages": 1,
            },
        ),
    )
    page.route(
        "**/api/jobs/stats",
        lambda r: _fulfill_json(
            r, {"total": 0, "pending": 0, "running": 0, "completed": 0, "failed": 0, "cancelled": 0}
        ),
    )
    page.route("**/api/jobs/workers", lambda r: _fulfill_json(r, {"workers": []}))
    page.route("**/api/schedules", lambda r: _fulfill_json(r, {"schedules": [], "load_status": {"status": "ok"}}))
    page.route("**/api/processing/state", lambda r: _fulfill_json(r, {"paused": False, "reasons": []}))
    page.route("**/api/webhooks/pending", lambda r: _fulfill_json(r, {"pending": []}))
    page.route(
        "**/api/system/version",
        lambda r: _fulfill_json(
            r,
            {
                "current_version": "1.0.0",
                "latest_version": "1.0.0",
                "update_available": False,
                "install_type": "docker",
                "label": "v1.0.0",
                "state": "current",
            },
        ),
    )
    page.route("**/api/system/notifications", lambda r: _fulfill_json(r, {"notifications": []}))


def mock_version_with_update(page: Page) -> None:
    """Override /api/system/version to report an available update."""
    page.route(
        "**/api/system/version",
        lambda r: _fulfill_json(
            r,
            {
                "current_version": "1.0.0",
                "latest_version": "2.0.0",
                "update_available": True,
                "install_type": "docker",
                "label": "v1.0.0",
                "state": "update",
            },
        ),
    )


def mock_media_servers_status(page: Page, servers: list[dict] | None = None) -> None:
    """Override the dashboard's /api/system/media-servers status panel."""
    if servers is None:
        servers = [
            {
                "id": "plex-1",
                "name": "Home Plex",
                "type": "plex",
                "enabled": True,
                "status": "connected",
                "url": "http://plex.local:32400",
            }
        ]
    page.route(
        "**/api/system/media-servers", lambda r: _fulfill_json(r, {"servers": servers, "cached": False, "ttl": 30})
    )


def _scale_worker_group(groups: list[dict], target: str, body: dict) -> tuple[int, str] | None:
    """Apply a ``POST /api/worker-groups/<target>/scale`` body to ``groups`` as the app does.

    Args:
        groups: The stored groups, changed in place.
        target: ``<group id>`` or ``<group id>/members/<member id>``.
        body: ``{"enabled": bool}`` for a group, ``{"delta": 1 or -1}`` for a member (all the page sends).

    Returns:
        The refusal's status and message, or None when the change was applied.
    """
    group_id, _, member_id = target.partition("/members/")
    group = next((group for group in groups if group["id"] == group_id), None)
    if group is None:
        return 404, "Worker group no longer exists"
    if not member_id:
        group["enabled"] = body["enabled"]
        return None
    member = next((member for member in group["members"] if member["id"] == member_id), None)
    if member is None:
        return 404, "That device is no longer in this group"
    if not group["enabled"]:
        return 409, "Enable the group first"
    count = member["count"] + body["delta"]
    limit = MAX_CPU_WORKERS if member["resource"] == "cpu" else MAX_GPU_WORKERS
    if not 1 <= count <= limit:
        return 400, f"A device needs 1 to {limit} workers. To use zero, remove it in Settings, Workers."
    member["count"] = count
    return None


def _refused_member_count(groups: list[dict]) -> str | None:
    """The app's refusal of the first device in a saved ``groups`` whose worker count is out of range, or None."""
    for group in groups:
        for member in group["members"]:
            limit = MAX_CPU_WORKERS if member["resource"] == "cpu" else MAX_GPU_WORKERS
            if not 1 <= member["count"] <= limit:
                label = "CPU" if member["resource"] == "cpu" else member["device"]
                return (
                    f"{group['name']} ({label}): worker count must be between 1 and {limit}; "
                    "remove the device to use zero"
                )
    return None


def _default_worker_group_state(cpu_count: int) -> dict:
    return {
        "groups": [
            {
                "id": "cpu",
                "name": "CPU workers",
                "enabled": cpu_count > 0,
                "availability": {"mode": "always", "windows": []},
                "members": [
                    {
                        "id": "m1",
                        "resource": "cpu",
                        "device": None,
                        "count": max(1, cpu_count),
                        "job_types": ["previews", "intro_credits", "loudness"],
                    }
                ],
            },
            {
                "id": "gpu",
                "name": "GPU video",
                "enabled": True,
                "availability": {"mode": "always", "windows": []},
                "members": [
                    {
                        "id": "m1",
                        "resource": "gpu",
                        "device": "/dev/nvidia0",
                        "count": 1,
                        "job_types": ["previews", "intro_credits"],
                    }
                ],
            },
        ],
        "revision": 1,
        "timezone": "Australia/Sydney",
        "timezone_label": "Australia/Sydney",
        "limits": {"cpu": MAX_CPU_WORKERS, "gpu": MAX_GPU_WORKERS},
        "hardware": [{"device": "/dev/nvidia0", "name": "GPU 0", "type": "nvidia", "status": "ok"}],
        "nodes": [],
        "capacity": {"groups": []},
        "warnings": [],
        "processing_paused": False,
        "pause_reasons": [],
    }


def mock_worker_groups(page: Page, *, cpu_count: int = 1, state: dict | None = None) -> dict:
    """Stateful group settings/scaling API, the one fake of it.

    Serves ``state`` (by default one CPU group of ``cpu_count`` workers and one GPU group), changes it as the app
    would, and records each write as ``{"url", "method", "body"}`` in ``result["writes"]``. Set ``result["error"]``
    to make the next writes fail with that message.
    """
    state = _default_worker_group_state(cpu_count) if state is None else state
    result = {"state": state, "writes": [], "error": None}

    def handler(route: Route) -> None:
        if route.request.method == "GET":
            _fulfill_json(route, state)
            return
        body = route.request.post_data_json
        result["writes"].append({"url": route.request.url, "method": route.request.method, "body": body})
        if result["error"]:
            route.fulfill(status=400, json={"error": result["error"]})
            return
        if route.request.method == "PUT":
            if body["revision"] != state["revision"]:
                conflict = "Worker groups changed elsewhere. Reload them before applying your edits."
                route.fulfill(status=409, json={"error": conflict, "revision": state["revision"]})
                return
            refusal = _refused_member_count(body["groups"])
            if refusal:
                route.fulfill(status=400, json={"error": refusal})
                return
            state["groups"] = body["groups"]
        else:
            target = route.request.url.partition("/api/worker-groups/")[2].removesuffix("/scale")
            refusal = _scale_worker_group(state["groups"], target, body)
            if refusal:
                status, message = refusal
                route.fulfill(status=status, json={"error": message})
                return
        state["revision"] += 1
        _fulfill_json(route, {**state, "success": True})

    page.route("**/api/worker-groups**", handler)
    return result


def pick_job_kind(page, kind_id: str) -> None:
    """Make one job type the only ticked card in the Start-job dialog (the cards are checkboxes)."""
    page.locator(f"#{kind_id}").check()
    for other in ("jobKindPreviews", "jobKindMarkers", "jobKindLoudness", "jobKindVoice"):
        if other != kind_id:
            page.locator(f"#{other}").uncheck()


# ---------------------------------------------------------------------------
# The whole setup wizard
# ---------------------------------------------------------------------------


@dataclass
class WizardMocks:
    """What the wizard sent to the mocked app."""

    settings_saved: list[dict]
    worker_groups: dict
    completed: list[bool]
    files_checked: list[dict]
    workers_added: list[bool]


def mock_wizard(
    page: Page,
    *,
    libs: list[dict] | None = None,
    gpus: list[dict] | None = None,
    plex_folder_valid: bool = True,
) -> WizardMocks:
    """Every endpoint a walk through the setup wizard touches.

    The Plex server (``plex-1``) is there once step 2 has saved it.

    A mock registered afterwards takes over its own URL.
    """
    mock_plex_libraries(page, libs)
    mock_plex_test(page)
    settings_saved = capture_settings_save(page)
    mock_settings_get(page)
    mock_setup_status(page, complete=False)
    mock_validate_plex_config_folder(page, valid=plex_folder_valid)
    mock_system_status(page, gpus)
    worker_groups = mock_worker_groups(page)
    completed = mock_setup_complete(page)
    mock_readiness(page)
    mock_servers_refresh_libraries(page)

    # Seen on the request, so a test that answers /api/settings itself still gets the server step 2 saved.
    picks: list[dict] = []

    def note_picks(request: Request) -> None:
        if request.method == "POST" and request.url.endswith("/api/settings"):
            picks.extend((request.post_data_json or {}).get("selected_libraries", []))

    page.on("request", note_picks)

    def servers(route: Route) -> None:
        if route.request.method != "GET":
            route.fallback()
            return
        libraries = [{**lib, "enabled": True} for lib in picks]
        plex = {"id": "plex-1", "type": "plex", "name": "Home Plex", "enabled": True, "libraries": libraries}
        _fulfill_json(route, {"servers": [plex] if picks else []})

    page.route("**/api/servers", servers)
    return WizardMocks(settings_saved, worker_groups, completed, mock_check_files(page), mock_setup_workers(page))
