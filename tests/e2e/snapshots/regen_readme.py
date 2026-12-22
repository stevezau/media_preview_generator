#!/usr/bin/env python3
"""Regenerate the app tour and Nodes screenshots — dark mode, no real data, WebP, 2x.

Usage:
    python tests/e2e/snapshots/regen_readme.py --out docs/images/

Boots the app in a temp config dir that has been pre-seeded with
fake Plex / Jellyfin / Emby servers (see ``readme_fixture.py``) and a
handful of plausible job rows (open films), then drives
Playwright to capture one idea per shot, each one element, no full-page
scrolls:

    /           -> dashboard.webp     (the Dashboard: workers and job queue, for the README)
    /automation -> tour-trigger.webp  (Sonarr/Radarr webhook setup)
    /servers    -> tour-resolve.webp  (one card per server)
    /           -> tour-extract.webp  (GPU workers making previews)
    /           -> tour-retry.webp    (a job waiting out a retry)
    /?job=...   -> tour-publish.webp  (one file's per-server publish pills)
    /nodes      -> nodes.webp         (two Ready remote nodes: a GPU worker and a Windows Plex database)

Each shot is captured as a PNG at ``device_scale_factor=2`` (2x — CSS size
is half the pixel size) and immediately converted to WebP (quality 88,
method 6) via ``_to_webp()``; the PNG is deleted, not kept alongside it.

All captures are dark-mode + desktop-only — this script targets the
README and the docs site. For the visual-regression matrix (light + dark ×
desktop + mobile × 7 surfaces), use ``collect.py`` instead.

Defense-in-depth against leaking real data: we (a) boot against an
isolated temp config dir with fake servers, (b) stub
``/api/system/media-servers`` so the dashboard's "connected" badges
don't depend on actually reaching the fake hosts, (c) override
``window.location.origin`` to a placeholder so the webhook URL panel
renders ``http://192.168.1.10:8080/...``, and (d) run a
MutationObserver that scrubs any stray IP (and any name listed in
``SCREENSHOT_SCRUB``, comma separated, e.g. your own domain) that
slips into a text node — belt-and-braces, in case an unseen surface
renders one. The four fake LAN addresses from ``readme_fixture.py``
(``APP_HOST`` + one per vendor) are allow-listed in that scrub so they
render intact instead of being collapsed to a single placeholder.

Requires: ``playwright install chromium`` (one-time setup).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Put the repo root first so ``media_preview_generator.*`` imports work
# when this file is invoked as an absolute path (the common case: see
# scripts/regen_readme_screenshots.sh). Then the parent dir so siblings
# (collect, readme_fixture) import cleanly.
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from collect import (  # noqa: E402
    _get_free_port,
    _login_and_get_cookie,
    _mark_setup_complete,
    _start_app,
)
from PIL import Image  # noqa: E402
from playwright.sync_api import BrowserContext, Page, sync_playwright  # noqa: E402
from readme_fixture import (  # noqa: E402
    APP_HOST,
    APP_PORT,
    EMBY_HOST,
    FAKE_GPUS,
    FAKE_SERVERS,
    FAKE_WORKER_GROUPS,
    JELLYFIN_HOST,
    PLEX_HOST,
    seed_jobs,
    write_settings,
)

PLACEHOLDER_ORIGIN = f"http://{APP_HOST}:{APP_PORT}"
# Every fake LAN address the fixture intentionally renders. The init-script
# IP scrub (below) leaves these alone and only rewrites IPs it doesn't
# recognize, so the three vendor cards keep their distinct addresses instead
# of collapsing to one placeholder.
FAKE_NODE_HOSTS = ["192.168.1.40", "192.168.1.41"]
ALLOWED_IPS = [APP_HOST, PLEX_HOST, JELLYFIN_HOST, EMBY_HOST, *FAKE_NODE_HOSTS]
# Names of your own that must never show in a published picture. Kept out of the repo on purpose.
SCRUB_NAMES = [name.strip() for name in os.environ.get("SCREENSHOT_SCRUB", "").split(",") if name.strip()]

# Init script (runs in every page before app JS boots). Two jobs:
# 1. Override window.location.origin so _refreshWebhookUrls() in
#    _automation_triggers.html writes placeholder URLs instead of the
#    capture-host URL.
# 2. Install a MutationObserver that rewrites text nodes + <input>
#    values containing a real IP to the placeholder host.
INIT_SCRIPT = (
    """
(() => {
  const PLACEHOLDER_ORIGIN = '__PLACEHOLDER_ORIGIN__';
  const PLACEHOLDER_HOST = '__PLACEHOLDER_HOST__';
  const ALLOWED_IPS = __ALLOWED_IPS__;
  const NAMES_RX = __NAMES_RX__;
  window.__scrubRan = true;
  try { localStorage.setItem('theme', 'dark'); } catch (e) {}

  // Any string matching one of these patterns is a leak risk and gets
  // rewritten to the placeholder. ``http://localhost:NNNN`` covers the
  // webhook URL widget (servers and automation pages)
  // which builds its value from ``window.location.origin`` — Location.origin
  // is a getter on the prototype, so defineProperty overrides are brittle;
  // text-level scrub is simpler and safer. IPs in ALLOWED_IPS are the
  // fixture's own fake LAN addresses (readme_fixture.py) and are left
  // alone — everything else looks like a leak and gets rewritten.
  const IP_RX = /\\b(?:\\d{1,3}\\.){3}\\d{1,3}(?::\\d+)?\\b/g;
  const LOCALHOST_RX = /https?:\\/\\/(?:localhost|127\\.0\\.0\\.1)(?::\\d+)?/gi;

  const scrubIps = (s) => s.replace(IP_RX, (match) => {
    const bareHost = match.split(':')[0];
    return ALLOWED_IPS.includes(bareHost) ? match : PLACEHOLDER_HOST;
  });

  const scrub = (s) => {
    if (typeof s !== 'string') return s;
    const clean = scrubIps(s.replace(LOCALHOST_RX, PLACEHOLDER_ORIGIN));
    return NAMES_RX ? clean.replace(new RegExp(NAMES_RX, 'gi'), PLACEHOLDER_HOST) : clean;
  };

  const walkNode = (node) => {
    if (!node) return;
    if (node.nodeType === 3) {
      const after = scrub(node.nodeValue);
      if (after !== node.nodeValue) node.nodeValue = after;
      return;
    }
    if (node.nodeType !== 1) return;
    if (node.tagName === 'INPUT' || node.tagName === 'TEXTAREA') {
      const cur = node.value;
      const after = scrub(cur);
      if (after !== cur) node.value = after;
    }
    for (const child of node.childNodes) walkNode(child);
  };

  const start = () => {
    walkNode(document.body);
    const obs = new MutationObserver((muts) => {
      for (const m of muts) {
        if (m.type === 'characterData') walkNode(m.target);
        for (const n of m.addedNodes) walkNode(n);
      }
    });
    obs.observe(document.body, {
      childList: true,
      subtree: true,
      characterData: true,
    });
    // Direct ``.value = ...`` assignments on <input> don't fire a
    // MutationObserver notification (the value property isn't in the
    // DOM tree), so re-sweep inputs every 250ms. Cheap — fewer than
    // a dozen inputs per page.
    setInterval(() => {
      document.querySelectorAll('input, textarea').forEach((el) => {
        const after = scrub(el.value);
        if (after !== el.value) el.value = after;
      });
    }, 250);
  };
  if (document.body) start();
  else document.addEventListener('DOMContentLoaded', start);
})();
""".replace("__PLACEHOLDER_ORIGIN__", PLACEHOLDER_ORIGIN)
    .replace("__PLACEHOLDER_HOST__", APP_HOST)
    .replace("__ALLOWED_IPS__", json.dumps(ALLOWED_IPS))
    .replace(
        "__NAMES_RX__",
        json.dumps(f"(?:{'|'.join(map(re.escape, SCRUB_NAMES))})[a-z0-9.-]*" if SCRUB_NAMES else ""),
    )
)


def _latest_release_tag() -> str:
    """Read the current release version from the latest git tag.

    Excludes the ``plugin-v*`` (Jellyfin and Emby plugin) and ``marker-agent-v*``
    tags — separate tag namespaces, not app releases — so the dashboard "Version"
    line matches an actual shipped release instead of a stray dev snapshot
    like ``4.0.2.dev14``.
    """
    try:
        result = subprocess.run(
            [
                "git",
                "describe",
                "--tags",
                "--abbrev=0",
                "--exclude",
                "*plugin-v*",
                "--exclude",
                "marker-agent-v*",
            ],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        return "0.0.0"


def _fake_library_rows(server_id: str | None = None) -> list[dict]:
    """Flatten FAKE_SERVERS' enabled libraries into /api/libraries rows.

    Mirrors the shape ``_libraries_for_all_configured_servers()`` builds in
    ``api_libraries.py`` (id / title / type / server_id / server_name /
    server_type), scoped to one server when ``server_id`` is given.
    """
    rows = []
    for s in FAKE_SERVERS:
        if server_id and s["id"] != server_id:
            continue
        for lib in s["libraries"]:
            if not lib.get("enabled", True):
                continue
            rows.append(
                {
                    "id": lib["id"],
                    "title": lib["title"],
                    "type": lib["type"],
                    "server_id": s["id"],
                    "server_name": s["name"],
                    "server_type": s["type"],
                }
            )
    return rows


# The first three GPU workers are shown mid-extraction, one per lab film, so
# the dashboard tour shot (tour-extract.webp, "GPU workers making previews
# for three films") reads as a real job in flight instead of an idle pool.
# Matches three of ``readme_fixture.seed_jobs``' single-file jobs.
BUSY_WORKER_SPECS: list[dict] = [
    {
        "current_title": "Tears of Steel (2012)",
        "library_name": "Movies",
        "progress_percent": 34.0,
        "speed": "1.4x",
        "eta": "5m 40s",
    },
    {
        "current_title": "Sintel (2010)",
        "library_name": "Movies",
        "progress_percent": 61.0,
        "speed": "1.1x",
        "eta": "3m 05s",
    },
    {
        "current_title": "Big Buck Bunny (2008)",
        "library_name": "Movies",
        "progress_percent": 82.0,
        "speed": "1.6x",
        "eta": "1m 10s",
    },
]


# Two CPU workers are mid-loudness-analysis so the CPU group looks as busy as the GPU one.
BUSY_CPU_LOUDNESS_SPECS: list[dict] = [
    {
        "current_title": "Elephants Dream (2006)",
        "library_name": "Movies",
        "progress_percent": 47.0,
        "speed": "2.3x",
        "eta": "3m 20s",
    },
    {
        "current_title": "Cosmos Laundromat (2015)",
        "library_name": "Movies",
        "progress_percent": 18.0,
        "speed": "1.9x",
        "eta": "6m 05s",
    },
    {
        "current_title": "Spring (2019)",
        "library_name": "Movies",
        "progress_percent": 71.0,
        "speed": "2.1x",
        "eta": "1m 50s",
    },
]


# The one remote-node worker on the dashboard: a busy preview worker on the "gpu-box" node. Field values mirror
# what ``/api/jobs/workers`` returns for a node member (``api_jobs.py``: ``node_worker_label``, ``node_ref``,
# ``group_resource_key``).
FAKE_NODE_ID = "gpu-box"
FAKE_NODE_GPU = {"device": "cuda:0", "name": "NVIDIA GeForce RTX 3060", "type": "nvidia", "status": "ok"}
BUSY_NODE_WORKER_SPEC: dict = {
    "current_title": "Caminandes: Llamigos (2016)",
    "library_name": "Movies",
    "progress_percent": 45.0,
    "speed": "1.8x",
    "eta": "2m 30s",
}


def _fake_node_worker(worker_id: int, idle_entry: dict) -> dict:
    """The busy preview worker on the fake ``gpu-box`` node, shaped like a node row of ``/api/jobs/workers``."""
    return {
        **idle_entry,
        "worker_id": worker_id,
        "slot_number": 1,
        "worker_type": "GPU",
        "worker_name": f"{FAKE_NODE_ID} · GPU Worker 1 ({FAKE_NODE_GPU['name']})",
        "group_id": "node-gpu-group",
        "member_id": "node-gpu",
        "group_name": "gpu-box workers",
        "group_resource": f"node:{FAKE_NODE_ID}:gpu:{FAKE_NODE_GPU['device']}",
        "retiring": False,
        "node": {"id": FAKE_NODE_ID, "name": FAKE_NODE_ID},
        "node_state": "ready",
        "node_cause": "",
        **BUSY_NODE_WORKER_SPEC,
        "status": "processing",
        "ffmpeg_started": True,
    }


def _fake_worker_statuses() -> list[dict]:
    """Worker rows for the dashboard's "WORKERS" panel — the first three busy, the rest idle.

    ``GET /api/jobs/workers`` is a real API call, but unstubbed it's built
    server-side from ``_ensure_gpu_cache()`` — the SAME real hardware
    detection ``/api/system/status`` hits (see ``handle_system_status``
    above), except this path runs in-process on the capture host and can't
    be reached with a Playwright route stub targeting a different endpoint.
    Left unstubbed, a capture host with a real GPU (e.g. a build box with
    an NVIDIA card) leaks its actual model into the "WORKERS" panel —
    "GPU Worker 1 (Quadro P5000)" instead of the configured
    "GPU Worker 1 (NVIDIA TITAN RTX)". Mirrors the label format from
    ``jobs/worker_naming.py`` (``gpu_worker_label`` / ``cpu_worker_label``).
    """
    idle_entry = {
        "status": "idle",
        "current_title": "",
        "library_name": "",
        "progress_percent": 0,
        "speed": "0.0x",
        "remaining_time": 0.0,
        "fallback_active": False,
        "fallback_reason": None,
        "ffmpeg_started": False,
        "current_phase": "",
    }
    workers = []
    worker_id = 0
    busy_index = 0
    cpu_busy_index = 0
    members = [(group, member) for group in FAKE_WORKER_GROUPS for member in group["members"]]
    for group, member in members:
        device_name = next((gpu["name"] for gpu in FAKE_GPUS if gpu["device"] == member["device"]), "CPU")
        for index in range(member["count"]):
            worker_id += 1
            entry = dict(idle_entry)
            if member["id"] == "gpu-nvidia" and busy_index < len(BUSY_WORKER_SPECS):
                spec = BUSY_WORKER_SPECS[busy_index]
                busy_index += 1
                entry.update(status="processing", ffmpeg_started=True, **spec)
            elif member["id"] == "cpu" and cpu_busy_index < len(BUSY_CPU_LOUDNESS_SPECS):
                spec = BUSY_CPU_LOUDNESS_SPECS[cpu_busy_index]
                cpu_busy_index += 1
                entry.update(status="processing", ffmpeg_started=True, job_kind="loudness", **spec)
            workers.append(
                {
                    "worker_id": worker_id,
                    "slot_number": index + 1,
                    "worker_type": member["resource"].upper(),
                    "worker_name": f"{device_name} {index + 1}",
                    "group_id": group["id"],
                    "member_id": member["id"],
                    "group_name": group["name"],
                    "group_resource": member["resource"],
                    "retiring": False,
                    **entry,
                }
            )
    workers.append(_fake_node_worker(worker_id + 1, idle_entry))
    return workers


def _add_fake_node_group(data: dict) -> None:
    """Add the ``gpu-box`` worker group and node to a ``GET /api/worker-groups`` answer, as the real API lists them.

    The dashboard builds its group sections from this answer, so a node worker only lands in a section (instead of
    "Workers without group details") when the group, its capacity row and the node are all here.
    """
    member = {
        "id": "node-gpu",
        "resource": "gpu",
        "device": FAKE_NODE_GPU["device"],
        "node": FAKE_NODE_ID,
        "count": 1,
        "job_types": ["previews"],
    }
    data["groups"].append(
        {
            "id": "node-gpu-group",
            "name": "gpu-box workers",
            "enabled": True,
            "availability": {"mode": "always", "windows": []},
            "members": [member],
            **{k: member[k] for k in ("resource", "device", "count", "job_types")},
        }
    )
    member_row = {
        "id": "node-gpu",
        "resource": "gpu",
        "device": FAKE_NODE_GPU["device"],
        "node": FAKE_NODE_ID,
        "node_name": FAKE_NODE_ID,
        "reason": "",
        "desired": 1,
        "target": 1,
        "available": 0,
        "busy": 1,
        "finishing": 0,
        "state": "active",
        "next_available_at": None,
    }
    group_row = {k: member_row[k] for k in ("desired", "target", "available", "busy", "finishing", "next_available_at")}
    data["capacity"]["groups"].append(
        {"id": "node-gpu-group", "name": "gpu-box workers", "state": "active", **group_row, "members": [member_row]}
    )
    data["capacity"]["nodes_current"]["gpu"] = 1
    data["capacity"]["nodes_peak"]["gpu"] = 1
    data["nodes"] = [
        {
            "id": FAKE_NODE_ID,
            "name": FAKE_NODE_ID,
            "state": "ready",
            "reason": "",
            "cause": "",
            "roles": ["worker"],
            "devices": [FAKE_NODE_GPU],
            "cpu_cores": 12,
        }
    ]


def _fake_nodes_body(app_version: str) -> dict:
    """``GET /api/nodes`` with two Ready nodes, shaped like ``_list_body()`` / ``_node_row()`` in ``api_nodes.py``."""
    now = datetime.now(UTC).timestamp()
    common = {
        "enabled": True,
        "state": "ready",
        "reason": "",
        "version": app_version,
        "legacy": False,
        "last_seen": now - 12,
        "checking": False,
        "path_mappings": [],
        "to_fix": {"must_fix": 0, "recommended": 0},
        "edit_tag": "0000000000000000",
    }
    nodes = [
        {
            **common,
            "id": FAKE_NODE_ID,
            "name": FAKE_NODE_ID,
            "url": f"http://{FAKE_NODE_HOSTS[0]}:9494",
            "roles": ["worker"],
            "platform": {"os": "Linux", "arch": "x86_64"},
            "gpus": [FAKE_NODE_GPU],
            "cpu": {"cores": 12, "load1": 0.6, "ram_total": 33_500_000_000, "ram_available": 24_000_000_000},
            "busy": 1,
            "used_by": {"groups": [{"id": "node-gpu-group", "name": "gpu-box workers"}], "servers": []},
        },
        {
            **common,
            "id": "plex-windows",
            "name": "plex-windows",
            "url": f"http://{FAKE_NODE_HOSTS[1]}:9494",
            "roles": ["plex_db"],
            "platform": {"os": "Windows", "arch": "AMD64"},
            "gpus": [],
            "cpu": {"cores": 8, "load1": None, "ram_total": 17_100_000_000, "ram_available": 9_000_000_000},
            "busy": 0,
            "used_by": {"groups": [], "servers": [{"id": "plex-home", "name": "Home Plex"}]},
        },
    ]
    this_app = {
        "gpus": [{k: gpu[k] for k in ("device", "name", "type", "status")} for gpu in FAKE_GPUS],
        "cpu": {"cores": 16},
        "busy": len(BUSY_WORKER_SPECS),
        "used_by": {"groups": [{"id": g["id"], "name": g["name"]} for g in FAKE_WORKER_GROUPS]},
    }
    return {"nodes": nodes, "this_app": this_app, "app_version": app_version}


def _install_api_stubs(ctx: BrowserContext, current_version: str) -> None:
    """Stub API responses that would otherwise fail / leak / look staged.

    Several endpoints probe the real server over the network — our fake
    hosts don't resolve, so left unstubbed they repaint the cards with
    "Auth failed" / "unreachable" badges. We intercept each relevant
    endpoint and return a synthetic "everything looks great" response.
    """

    def handle_media_servers(route):
        servers = [
            {
                "id": s["id"],
                "name": s["name"],
                "type": s["type"],
                "enabled": s["enabled"],
                "url": s["url"],
                "status": "connected",
                "server_id": s.get("server_identity"),
            }
            for s in FAKE_SERVERS
        ]
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"servers": servers, "cached": False, "ttl": 30}),
        )

    def handle_test_connection(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"ok": True, "message": "Connected"}),
        )

    def handle_health_check(route):
        # Full-shape "everything is fine" response so the Edit modal's
        # unified "Previews readiness" panel renders green. Matches the
        # shape consumed in servers.js:1564+ (trickplay_options,
        # activation, libraries, plugin_ok flags).
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "issue_count": 0,
                    "issues": [],
                    "trickplay_options": {"ok": True},
                    "activation": {"ok": True, "summary": "Next scan"},
                    "libraries": {"ok": True},
                    "plugin": {"ok": True, "installed": True, "version": "1.0.0"},
                }
            ),
        )

    def handle_notifications(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"notifications": []}),
        )

    def handle_previews_readiness(route):
        # Empty sections -> no critical/recommended checks -> the Servers
        # page's inline readiness glyph and connection pill both settle to
        # "healthy" instead of hanging on "Checking…". Without this stub,
        # servers.js's sequential per-server probe loop awaits the real
        # (unstubbed) endpoint, which tries to reach the fake host over the
        # network and blocks every server queued after it.
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"vendor": "generic", "overall_ok": True, "sections": []}),
        )

    def handle_version(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "current_version": current_version,
                    "latest_version": current_version,
                    "update_available": False,
                    "install_type": "docker",
                }
            ),
        )

    def handle_libraries(route):
        # Unstubbed, this hits the fake hosts over the network per
        # configured server and leaves the Dashboard's "Counting
        # libraries…" spinner running past the capture window.
        from urllib.parse import parse_qs, urlparse

        server_id = (parse_qs(urlparse(route.request.url).query).get("server_id") or [None])[0]
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"libraries": _fake_library_rows(server_id)}),
        )

    def handle_system_status(route):
        # Real GPU detection (gpu/enumeration.py) returns raw lspci/nvidia-smi
        # strings, which can be long ("Intel Corporation Raptor Lake-S GT1
        # [UHD Graphics 770] (rev 04)") and get ellipsis-truncated by the
        # narrow dashboard/settings columns. Stub with the same clean names
        # FAKE_SERVERS' gpu_config uses so every surface agrees.
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"gpus": FAKE_GPUS, "gpu_stats": [], "running_job": None, "pending_jobs": 0}),
        )

    ctx.route("**/api/system/media-servers", handle_media_servers)
    ctx.route("**/api/servers/*/test-connection", handle_test_connection)
    ctx.route("**/api/servers/*/health-check", handle_health_check)
    ctx.route("**/api/servers/*/previews-readiness", handle_previews_readiness)
    ctx.route("**/api/system/notifications", handle_notifications)

    def handle_jobs_workers(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"workers": _fake_worker_statuses()}),
        )

    def handle_worker_groups(route):
        """Report the fake GPUs as detected and every group as running at its configured size."""
        if route.request.method != "GET":
            route.continue_()
            return
        response = route.fetch()
        data = response.json()
        data["hardware"] = [{k: gpu[k] for k in ("device", "name", "type", "status")} for gpu in FAKE_GPUS]
        data["warnings"] = []
        busy_by_member = {"gpu-nvidia": len(BUSY_WORKER_SPECS), "cpu": len(BUSY_CPU_LOUDNESS_SPECS)}
        for group_row in data["capacity"]["groups"]:
            group_busy = 0
            for row in group_row.get("members", []):
                busy = busy_by_member.get(row["id"], 0)
                row.update(state="active", target=row["desired"], available=row["desired"] - busy, busy=busy)
                group_busy += busy
            group_row.update(
                state="active",
                target=group_row["desired"],
                available=group_row["desired"] - group_busy,
                busy=group_busy,
            )
        _add_fake_node_group(data)
        route.fulfill(response=response, json=data)

    def handle_nodes(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_fake_nodes_body(current_version.lstrip("v"))),
        )

    ctx.route("**/api/nodes", handle_nodes)
    ctx.route("**/api/system/version", handle_version)
    ctx.route("**/api/system/status", handle_system_status)
    ctx.route("**/api/libraries*", handle_libraries)
    ctx.route("**/api/jobs/workers", handle_jobs_workers)
    ctx.route("**/api/worker-groups", handle_worker_groups)


def _to_webp(png_path: Path, quality: int = 88, method: int = 6) -> Path:
    """Convert a captured PNG to WebP in place and delete the PNG.

    Docs/README images ship as WebP only -- smaller files, same quality at
    this content type (flat UI screenshots). ``quality=88`` (up from the
    encoder default of 85) keeps small text crisp at 2x capture; ``method=6``
    is Pillow's slowest-but-smallest WebP encoder effort -- fine for a
    handful of one-off regenerations.
    """
    webp_path = png_path.with_suffix(".webp")
    with Image.open(png_path) as im:
        im.save(webp_path, "WEBP", quality=quality, method=method)
    png_path.unlink()
    print(f"[regen_readme] {png_path.name} -> {webp_path.name} ({webp_path.stat().st_size:,} bytes)", file=sys.stderr)
    return webp_path


def _install_queue_job_stub(ctx: BrowserContext) -> None:
    """Replace the dashboard's job list with four realistic queue rows.

    A job waiting out a retry lasts minutes in real life and can't be seeded (JobManager turns stored
    RUNNING rows into FAILED at startup), so the real /api/jobs response is fetched and its rows swapped
    for: one running, one retrying, one completed, one pending.
    """

    def job(job_id: str, title: str, status: str, server: tuple[str, str, str], minutes_ago: int, **extra) -> dict:
        now = datetime.now(UTC)
        started = (now - timedelta(minutes=minutes_ago)).isoformat()
        progress = {"percent": 0, "total_items": 1, "processed_items": 0, **extra.pop("progress", {})}
        config = {"trigger": "webhook", "path_count": 1, **extra.pop("config", {})}
        return {
            "id": job_id,
            "status": status,
            "paused": False,
            "library_name": title,
            "server_id": server[0],
            "server_name": server[1],
            "server_type": server[2],
            "created_at": started,
            "started_at": started if status in ("running", "completed") else None,
            "completed_at": (now - timedelta(minutes=minutes_ago - 6)).isoformat() if status == "completed" else None,
            "progress": progress,
            "config": config,
            **extra,
        }

    plex = ("plex-home", "Home Plex", "plex")
    jellyfin = ("jellyfin-home", "Home Jellyfin", "jellyfin")
    emby = ("emby-home", "Home Emby", "emby")

    def handle(route) -> None:
        response = route.fetch()
        data = response.json()
        now = datetime.now(UTC)
        data["jobs"] = [
            job("3f9a1c7e", "Tears of Steel (2012)", "running", plex, 3, progress={"percent": 62.0}),
            job(
                "b84d02e6",
                "Sintel (2010)",
                "pending",
                jellyfin,
                4,
                progress={"retry_eta": (now + timedelta(minutes=4)).isoformat(), "retry_wait_total": 300},
                config={"is_retry_chain": True, "retry_attempt": 2, "max_retries": 5},
            ),
            job(
                "c61e5a0d",
                "Big Buck Bunny (2008)",
                "completed",
                emby,
                32,
                progress={"percent": 100.0, "processed_items": 1, "outcome": {"created": 1, "skipped": 0, "failed": 0}},
            ),
            job("7d20f9b3", "Elephants Dream (2006)", "pending", plex, 1),
        ]
        data["total"] = len(data["jobs"])
        route.fulfill(response=response, json=data)

    def handle_stats(route) -> None:
        stats = {"total": 4, "pending": 2, "running": 1, "completed": 1, "failed": 0, "cancelled": 0}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(stats))

    ctx.route(re.compile(r".*/api/jobs\?page="), handle)
    ctx.route("**/api/jobs/stats", handle_stats)


SHOT_PADDING = 24
SHOT_WIDTH = 1280
# Hides the sticky navbar and any floating chrome so a clip never includes them.
HIDE_CHROME_CSS = """
nav.navbar, .sticky-top, .toast-container, #updateBanner, #whatsNewModal { display: none !important; }
html, body { scroll-behavior: auto !important; }
"""


def _clip_padded(page: Page, selector: str, out_path: Path, *, full_width: bool = True) -> None:
    """Screenshot the page region around ``selector``, padded with the page background.

    The clip is cut from the page (not the element), so the padding is the app's own background
    instead of a hard element edge. ``full_width`` makes every shot the same 1280px width.
    """
    page.add_style_tag(content=HIDE_CHROME_CSS)
    # Blank everything except the target and the elements around it in the tree, so the padding shows only
    # the page background rather than slivers of neighbouring cards.
    page.evaluate(
        """(sel) => {
            const target = document.querySelector(sel);
            document.querySelectorAll('body *').forEach((el) => {
                if (!el.contains(target) && !target.contains(el)) el.style.visibility = 'hidden';
            });
        }""",
        selector,
    )
    page.wait_for_timeout(200)
    box = page.evaluate(
        """(sel) => {
            const r = document.querySelector(sel).getBoundingClientRect();
            return {x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height};
        }""",
        selector,
    )
    if full_width:
        x, width = 0.0, float(SHOT_WIDTH)
    else:
        x, width = max(box["x"] - SHOT_PADDING, 0.0), box["w"] + 2 * SHOT_PADDING
    clip = {"x": x, "y": max(box["y"] - SHOT_PADDING, 0.0), "width": width, "height": box["h"] + 2 * SHOT_PADDING}
    page.screenshot(path=str(out_path), clip=clip, full_page=True, animations="disabled")
    print(f"[regen_readme] wrote {out_path.name}", file=sys.stderr)


def _capture_element(
    page: Page,
    app_url: str,
    path: str,
    selector: str,
    out_path: Path,
    *,
    ready: str | None = None,
    full_width: bool = True,
) -> None:
    """Screenshot one element with padding: one idea per shot, no full-page scrolls."""
    page.goto(f"{app_url}{path}", wait_until="domcontentloaded", timeout=15_000)
    page.wait_for_selector(selector, state="visible", timeout=15_000)
    if ready:
        page.wait_for_function(ready, timeout=15_000)
    page.wait_for_timeout(1200)
    _clip_padded(page, selector, out_path, full_width=full_width)


TOUR_SHOTS = [
    # (file, app path, element, ready condition, full 1280px width)
    ("tour-trigger", "/automation", "#section-webhooks-sonarr-radarr", None, False),
    (
        "tour-resolve",
        "/servers",
        "#serverList",
        "() => document.querySelectorAll('#serverList .card').length >= 3",
        True,
    ),
    (
        "tour-extract",
        "/",
        ".card:has(#workerStatusContainer)",
        "() => document.querySelectorAll('#workerStatusContainer .progress').length >= 6"
        " && [...document.querySelectorAll('#workerStatusContainer .node-chip')].some(c => c.textContent === 'gpu-box')",
        True,
    ),
    (
        "tour-retry",
        "/",
        ".card:has(.queue-table-wrap)",
        "() => /Retry starting/.test(document.getElementById('jobQueue').innerText)",
        True,
    ),
    # Not a tour step: the Settings -> Nodes list, for the remote-nodes docs.
    ("nodes", "/nodes", "#nodeList", "() => document.querySelectorAll('#nodeList .nd-row').length >= 2", False),
]


def _capture_publish(page: Page, app_url: str, job_id: str, out_path: Path) -> None:
    """The Tears of Steel job's Files tab: one pill per server that received a preview."""
    page.goto(f"{app_url}/?job={job_id}", wait_until="domcontentloaded", timeout=15_000)
    page.click("#filesTab", timeout=15_000)
    page.wait_for_selector("#filesTabPane .badge", state="visible", timeout=15_000)
    page.wait_for_timeout(800)
    _clip_padded(page, "#logsModal .modal-content", out_path, full_width=False)


def _capture_dashboard(page: Page, app_url: str, out_path: Path, version: str) -> None:
    """The Dashboard as a user opens it: navbar, workers and the job queue, top of the page down to the queue."""
    page.goto(f"{app_url}/", wait_until="domcontentloaded", timeout=15_000)
    page.wait_for_function(
        "() => document.querySelectorAll('#workerStatusContainer .progress').length >= 6"
        " && /Retry starting/.test(document.getElementById('jobQueue').innerText)",
        timeout=15_000,
    )
    page.add_style_tag(
        content=".toast-container, #updateBanner, #whatsNewModal, #navVersionDot { display: none !important; }"
    )
    # The navbar shows the checkout's own build (e.g. 4.3.dev1); show the release the System card reports.
    page.evaluate(
        "(v) => { document.getElementById('navVersionText').textContent = v.startsWith('v') ? v : 'v' + v; }", version
    )
    page.wait_for_timeout(1200)
    bottom = page.evaluate(
        "() => { const r = document.querySelector('.card:has(.queue-table-wrap)').getBoundingClientRect();"
        " return r.bottom + scrollY; }"
    )
    clip = {"x": 0.0, "y": 0.0, "width": float(SHOT_WIDTH), "height": bottom + SHOT_PADDING}
    page.screenshot(path=str(out_path), clip=clip, full_page=True, animations="disabled")
    print(f"[regen_readme] wrote {out_path.name}", file=sys.stderr)


def regenerate(out_dir: Path) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    config_dir = tempfile.mkdtemp(prefix="regen_readme_")
    print(f"[regen_readme] seeding fixture in {config_dir}", file=sys.stderr)
    write_settings(config_dir)
    seeded = seed_jobs(config_dir)
    print(f"[regen_readme] seeded {seeded['count']} jobs", file=sys.stderr)

    current_version = _latest_release_tag()
    print(f"[regen_readme] stubbing version as {current_version} (no update banner)", file=sys.stderr)

    port = _get_free_port()
    print(f"[regen_readme] booting app on :{port}", file=sys.stderr)
    proc = _start_app(config_dir, port)
    app_url = f"http://localhost:{port}"

    try:
        # Setup is already complete via settings.json, but the helper is
        # idempotent and the login flow below assumes the setup gate is
        # closed. Safe to call either way.
        try:
            _mark_setup_complete(app_url)
        except Exception:
            # settings.json already sets setup_complete=True so the
            # endpoint may 204 or noop; ignore.
            pass
        cookie = _login_and_get_cookie(app_url)

        with sync_playwright() as p:
            browser = p.chromium.launch()
            try:
                ctx = browser.new_context(viewport={"width": 1280, "height": 720}, device_scale_factor=2)
                ctx.add_cookies([cookie])
                ctx.add_init_script(INIT_SCRIPT)
                _install_api_stubs(ctx, current_version)
                _install_queue_job_stub(ctx)
                page = ctx.new_page()

                # Prime localStorage by visiting any page once; init
                # script already sets theme=dark before every page but
                # the initial load needs a rendered DOM first.
                page.goto(f"{app_url}/", wait_until="domcontentloaded", timeout=15_000)
                page.wait_for_timeout(500)

                written_pngs = []
                dashboard_png = out_dir / "dashboard.png"
                _capture_dashboard(page, app_url, dashboard_png, current_version)
                written_pngs.append(dashboard_png)

                for name, path, selector, ready, full_width in TOUR_SHOTS:
                    png_path = out_dir / f"{name}.png"
                    _capture_element(page, app_url, path, selector, png_path, ready=ready, full_width=full_width)
                    written_pngs.append(png_path)

                publish_png = out_dir / "tour-publish.png"
                _capture_publish(page, app_url, seeded["tears_job_id"], publish_png)
                written_pngs.append(publish_png)

                ctx.close()

                for png_path in written_pngs:
                    _to_webp(png_path)
            finally:
                browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()

    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--out",
        type=Path,
        default=Path("docs/images"),
        help="Directory to write PNGs into (default: docs/images)",
    )
    args = ap.parse_args()
    return regenerate(args.out)


if __name__ == "__main__":
    raise SystemExit(main())
