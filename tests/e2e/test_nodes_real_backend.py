"""E2E against the real backend: the Nodes page talking to a real app process and a real node server.

The app runs as a subprocess with a Plex server whose two libraries are tmp folders of
tiny video files. The node is ``create_node_app`` served in-process by werkzeug on 127.0.0.1, with GPU detection
patched to report one NVIDIA GPU (the only fake: no machine running the suite is assumed to have a GPU). The node
sees the same files through "NAS" folders of hard links, so size and mtime match exactly as on a real share.

The Plex server's database selector is fed by a real Plex database node (``create_node_app(roles=["plex_db"])`` over a
tmp Plex folder holding an empty database file). One older than this app takes is a tiny in-process Flask app that
answers ``/v1/ping`` as version 1.2.0 did and nothing else.

Screenshots are saved only when ``MPG_UX_EVIDENCE_DIR`` is set.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from flask import Flask, jsonify, request
from playwright.sync_api import BrowserContext, Locator, Page, expect

from media_preview_generator.plex_db.remote import MIN_AGENT_VERSION

from ._helpers import _switch_tab, expect_modal_shown, open_add_node_by_address, serve_flask, watch_modal_shown
from ._mocks import save_evidence
from .conftest import _capture_session_cookie, accept_app_confirm, reset_shared_backend

NODE_KEY = "e2e-node-key-0123456789"
OLD_NODE_KEY = "e2e-old-node-key-0123456789"
NODE_NAME = "e2e-node"
PLEX_DB_NODE_NAME = "plex-box"
FAKE_GPU = ("NVIDIA", "cuda", {"name": "NVIDIA RTX 4000 (fake)"})


def _video(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x1a\x45\xdf\xa3" + b"\0" * size)


def _share(app_file: Path, app_media: Path, nas: Path) -> None:
    """The same file as the node sees it: a hard link, so size and mtime_ns are the app's own."""
    target = nas / app_file.relative_to(app_media)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.link(app_file, target)


@pytest.fixture(scope="module")
def media(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Two libraries as the app sees them, and the node's share holding the same files one level up."""
    root = tmp_path_factory.mktemp("nodes_media")
    app_media = root / "app" / "media"
    nas = root / "nas" / "share"
    files = [
        app_media / "Movies" / "Alpha (2020).mkv",
        app_media / "Movies" / "Beta (2021).mkv",
        app_media / "TV Shows" / "Show" / "Season 01" / "Show - S01E01.mkv",
    ]
    for i, path in enumerate(files):
        _video(path, 100 + i)
        _share(path, app_media, nas)
    return {
        "movies": app_media / "Movies",
        "tv": app_media / "TV Shows",
        "nas": nas,
    }


def _plex_server(media: dict[str, Path]) -> dict:
    return {
        "id": "plex-home",
        "type": "plex",
        "name": "Home",
        "enabled": True,
        # Port 9 refuses at once: nothing in these tests needs Plex itself.
        "url": "http://127.0.0.1:9",
        "auth": {"method": "token", "token": "x" * 20},
        "verify_ssl": True,
        "timeout": 5,
        "libraries": [
            {"id": "1", "name": "Movies", "remote_paths": [str(media["movies"])], "enabled": True},
            {"id": "2", "name": "TV Shows", "remote_paths": [str(media["tv"])], "enabled": True},
        ],
        "path_mappings": [],
        "exclude_paths": [],
        "output": {"adapter": "plex_bundle", "plex_config_folder": "/tmp", "frame_interval": 10},
    }


@pytest.fixture
def real_app(_shared_backend_process, media: dict[str, Path]) -> str:
    """The module's shared app, reset and set up with the Plex server above."""
    url, _ = _shared_backend_process
    reset_shared_backend(url, {"media_servers": [_plex_server(media)]})
    return url


@pytest.fixture
def real_page(page: Page, context: BrowserContext, real_app: str) -> Page:
    context.add_cookies([_capture_session_cookie(real_app)])
    page.set_viewport_size({"width": 1440, "height": 1000})
    return page


@pytest.fixture
def node_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A real worker node on 127.0.0.1, reporting one (fake) NVIDIA GPU."""
    from media_preview_generator.gpu import detect
    from media_preview_generator.nodes.server.app import EXTENSION, create_node_app

    monkeypatch.setattr(detect, "detect_all_gpus", lambda: [FAKE_GPU])
    monkeypatch.setenv("NODE_NAME", NODE_NAME)
    monkeypatch.setenv("NODE_TEMP_DIR", str(tmp_path / "node-temp"))

    def never_called(ctx, node_path, params):  # the op table must not be empty
        raise AssertionError("no task is started in these tests")

    app = create_node_app(
        config_dir=str(tmp_path / "node-config"), roles=["worker"], ops={"preview.frames": never_called}, key=NODE_KEY
    )
    try:
        with serve_flask(app) as url:
            yield url
    finally:
        app.extensions[EXTENSION].close()


@pytest.fixture
def plex_db_node_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A real Plex database node on 127.0.0.1 over a tmp Plex folder whose database file exists."""
    from media_preview_generator.nodes.server.app import EXTENSION, create_node_app
    from media_preview_generator.plex_db.locks import plex_db_path

    plex_dir = tmp_path / "Plex Media Server"
    database = Path(plex_db_path(str(plex_dir)))
    database.parent.mkdir(parents=True)
    database.write_bytes(b"")
    monkeypatch.setenv("NODE_NAME", PLEX_DB_NODE_NAME)
    monkeypatch.setenv("PLEX_CONFIG_DIR", str(plex_dir))
    app = create_node_app(config_dir=str(tmp_path / "plex-node-config"), roles=["plex_db"], key=NODE_KEY)
    try:
        with serve_flask(app) as url:
            yield url
    finally:
        app.extensions[EXTENSION].close()


@pytest.fixture
def old_node_url() -> Iterator[str]:
    """A Plex database node that only has ``/v1/ping`` (the agent block); every node route is a 404."""
    app = Flask("e2e-old-plex-db-node")

    @app.get("/v1/ping")
    def ping():
        agent = {"version": "1.2.0", "protocols": [1], "capabilities": []}
        if request.headers.get("Authorization") != f"Bearer {OLD_NODE_KEY}":
            return jsonify({"ok": False, "agent": agent}), 401
        return jsonify({"ok": True, "agent": agent, "result": {}})

    with serve_flask(app) as url:
        yield url


def _fill_and_connect(page: Page, url: str, key: str) -> None:
    page.locator("#addNodeUrl").fill(url)
    page.locator("#addNodeKey").fill(key)
    page.locator("#addNodeConnect").click()


def _connect(page: Page, url: str, key: str) -> Locator:
    _fill_and_connect(page, url, key)
    probe = page.locator("#addNodeProbe")
    expect(probe).to_contain_text("✓ Connected", timeout=30000)
    return probe


def _node_tab(page: Page, tab: str) -> Locator:
    page.locator(f'#nodeModal .sm-rail [data-tab="{tab}"]').click()
    pane = page.locator(f"#node-tab-{tab}")
    expect(pane).to_be_visible()
    return pane


@pytest.mark.e2e
def test_a_worker_node_end_to_end(real_page: Page, real_app: str, node_url: str, media: dict[str, Path]) -> None:
    page = real_page
    page.goto(f"{real_app}/nodes")
    expect(page.locator("#nodeList")).to_contain_text("No nodes yet", timeout=10000)

    # Add node, step 1: the probe shows what the real node reports.
    modal = open_add_node_by_address(page)
    probe = _connect(page, node_url, NODE_KEY)
    expect(probe).to_contain_text("same as this app")
    expect(probe).to_contain_text("Worker")
    expect(probe).to_contain_text("cuda:0 · NVIDIA RTX 4000 (fake) · test decode ✓")
    expect(probe).to_contain_text("CPU cores")
    expect(probe).to_contain_text("free temp")
    expect(page.locator("#addNodeName")).to_have_value(NODE_NAME)

    # Step 2: one pre-filled row per library folder, the same path on the node.
    page.locator("#addNodeNext").click()
    expect(page.locator("#addNodeStep2")).to_be_visible()
    editor = page.locator("#addNodeMappings")
    rows = editor.locator(".nd-map-row")
    expect(rows).to_have_count(2)
    expect(rows.nth(0).locator(".nd-app")).to_have_value(str(media["movies"]))
    expect(rows.nth(0).locator(".nd-node")).to_have_value(str(media["movies"]))
    expect(rows.nth(1).locator(".nd-app")).to_have_value(str(media["tv"]))

    # Movies points at the share itself (the folder is one level down); TV Shows is right.
    rows.nth(0).locator(".nd-node").fill(str(media["nas"]))
    rows.nth(1).locator(".nd-node").fill(str(media["nas"] / "TV Shows"))
    editor.locator(".nd-test").click()
    expect(rows.nth(0).locator(".nd-chip-slot")).to_have_text("✗ Movies 0/2", timeout=15000)
    expect(rows.nth(1).locator(".nd-chip-slot")).to_have_text("✓ TV Shows 1/1")
    card = editor.locator('.nd-fail[data-library="Movies"]')
    expect(card).to_contain_text("Movies: not found on the node.")
    expect(card).to_contain_text(f"Tried {media['nas'] / 'Alpha (2020).mkv'}")
    expect(card).to_contain_text(f"Folders the node does see under {media['nas']}:")
    expect(card.locator(".pill")).to_have_text(["Movies", "TV Shows"])
    expect(card.locator(".nd-diff")).to_have_text(f"{media['nas']} → {media['nas'] / 'Movies'}")
    save_evidence(modal.locator(".modal-content"), "real-add-step2-failed.png")

    with page.expect_response(lambda r: r.url.endswith("/test-access")):
        card.locator(".nd-use").click()
    expect(rows.nth(0).locator(".nd-node")).to_have_value(str(media["nas"] / "Movies"))
    expect(rows.nth(0).locator(".nd-chip-slot")).to_have_text("✓ Movies 2/2")
    expect(editor.locator(".nd-map-results")).to_contain_text("The node sees every library, same files.")
    save_evidence(modal.locator(".modal-content"), "real-add-step2-fixed.png")

    page.locator("#addNodeFinish").click()
    expect(modal).to_be_hidden(timeout=10000)

    # The list: the real registry's state after a check.
    row = page.locator("#nodeList .nd-row").first
    expect(row.locator(".nd-name")).to_have_text(NODE_NAME)
    page.locator("#nodesCheckNow").click()
    expect(row.locator(".nd-status .pill:not(.nd-to-fix)")).to_have_text("✓ Ready", timeout=20000)
    expect(row.locator(".nd-chips")).to_contain_text("NVIDIA RTX 4000 (fake)")
    expect(row.locator(".nd-chips")).to_contain_text("idle")
    expect(row.locator(".nd-status")).to_contain_text("seen")
    save_evidence(page.locator(".nodes-page"), "real-nodes-page.png")

    # The node dialog: Overview.
    watch_modal_shown(page, "nodeModal")
    row.locator('[data-act="edit"]').click()
    expect_modal_shown(page, "nodeModal")
    overview = page.locator("#nodeOverview")
    expect(overview).to_contain_text("✓ Ready")
    expect(overview).to_contain_text("same as this app")
    expect(overview).to_contain_text("cores")
    expect(page.locator("#nodeGpuList")).to_contain_text("NVIDIA RTX 4000 (fake)")
    expect(page.locator("#nodeGpuList")).to_contain_text("✓ Working")

    # Media: the saved rows pass, which Setup Health then remembers.
    media_tab = _node_tab(page, "media")
    expect(media_tab.locator(".nd-node").first).to_have_value(str(media["nas"] / "Movies"))
    with page.expect_response(lambda r: r.url.endswith("/test-access")):
        media_tab.locator(".nd-test").click()
    expect(media_tab.locator(".nd-map-results")).to_contain_text("The node sees every library, same files.")

    # Setup Health: nothing to fix; not in a worker group yet is the one recommendation, with its link.
    _node_tab(page, "health")
    page.locator("#nodeHealthRefresh").click()
    expect(page.locator("#nodeHealthSummary .pill")).to_have_text(["1 recommended"], timeout=15000)
    recommended = page.locator('.readiness-bucket[data-tier="recommended"]')
    expect(recommended).to_contain_text("Not used in any worker group yet")
    expect(recommended.locator("a", has_text="Open Workers")).to_have_attribute("href", "/settings#section-workers")
    page.locator('.readiness-bucket[data-tier="ok"] summary').click()
    good = page.locator('.readiness-bucket[data-tier="ok"]')
    expect(good).to_contain_text(f"{NODE_NAME} answers")
    expect(good).to_contain_text("Home · Movies: the node sees its files")
    expect(good).to_contain_text("NVIDIA RTX 4000 (fake) works")
    expect(page.locator('.readiness-bucket[data-tier="critical"]')).to_have_count(0)
    save_evidence(page.locator("#nodeModal .modal-content"), "real-node-health.png")

    # Log: the node's own lines, as time, level, message.
    _node_tab(page, "log")
    expect(page.locator("#nodeLog")).to_contain_text(f"INFO Node {NODE_NAME}", timeout=10000)
    expect(page.locator("#nodeLog")).not_to_contain_text("{'time'")
    assert NODE_KEY not in page.locator("#nodeLog").inner_text()

    # Remove.
    _node_tab(page, "settings")
    page.locator("#nodeRemove").click()
    accept_app_confirm(page)
    expect(page.locator("#nodeModal")).to_be_hidden(timeout=10000)
    expect(page.locator("#nodeList")).to_contain_text("No nodes yet")


@pytest.mark.e2e
def test_a_node_added_twice_is_named_at_connect(real_page: Page, real_app: str, node_url: str) -> None:
    page = real_page
    page.goto(f"{real_app}/nodes")
    expect(page.locator("#nodeList")).to_contain_text("No nodes yet", timeout=10000)
    open_add_node_by_address(page)
    _connect(page, node_url, NODE_KEY)
    page.locator("#addNodeNext").click()
    expect(page.locator("#addNodeStep2")).to_be_visible()
    page.locator("#addNodeCancel").click()
    expect(page.locator("#nodeList .nd-row")).to_have_count(1)

    open_add_node_by_address(page)
    page.locator("#addNodeUrl").fill(node_url)
    page.locator("#addNodeKey").fill("not-the-key")
    page.locator("#addNodeConnect").click()
    expect(page.locator("#addNodeError")).to_contain_text("Key refused", timeout=15000)

    page.locator("#addNodeKey").fill(NODE_KEY)
    page.locator("#addNodeConnect").click()
    expect(page.locator("#addNodeError")).to_contain_text(f'This node is already added as "{NODE_NAME}"', timeout=15000)
    expect(page.locator("#addNodeNext")).to_be_hidden()


def _open_node_settings(page: Page) -> None:
    watch_modal_shown(page, "nodeModal")
    page.locator('#nodeList [data-act="edit"]').first.click()
    expect_modal_shown(page, "nodeModal")
    _node_tab(page, "settings")


@pytest.mark.e2e
def test_a_tab_opened_before_another_tabs_save_cant_undo_it(
    real_page: Page, context: BrowserContext, real_app: str, node_url: str
) -> None:
    tab_a = real_page
    tab_a.goto(f"{real_app}/nodes")
    expect(tab_a.locator("#nodeList")).to_contain_text("No nodes yet", timeout=10000)
    open_add_node_by_address(tab_a)
    _connect(tab_a, node_url, NODE_KEY)
    tab_a.locator("#addNodeNext").click()
    expect(tab_a.locator("#addNodeStep2")).to_be_visible()
    # Finish later saves the rows step 2 shows: the add flow's own save goes through.
    with tab_a.expect_response(lambda r: r.request.method == "PUT" and "/api/nodes/" in r.url) as kept:
        tab_a.locator("#addNodeCancel").click()
    assert kept.value.status == 200

    tab_b = context.new_page()
    tab_b.set_viewport_size({"width": 1440, "height": 1000})
    tab_b.goto(f"{real_app}/nodes")
    expect(tab_b.locator("#nodeList .nd-row")).to_have_count(1, timeout=10000)
    _open_node_settings(tab_b)

    _open_node_settings(tab_a)
    tab_a.locator("#nodeSetName").fill("e2e-node-renamed")
    tab_a.locator("#nodeSettingsSave").click()
    expect(tab_a.locator("#nodeSettingsResult")).to_have_text("Saved", timeout=15000)

    # Tab B still shows the old name; saving there would put that name back.
    expect(tab_b.locator("#nodeSetName")).to_have_value(NODE_NAME)
    tab_b.locator("#nodeSettingsSave").click()

    expect(tab_b.locator("#nodeSettingsResult")).to_have_text(
        "This node was changed in another tab. Reload the page, then make your change again.", timeout=15000
    )
    (stored,) = tab_a.request.get(f"{real_app}/api/nodes").json()["nodes"]
    assert (stored["name"], stored["enabled"]) == ("e2e-node-renamed", True)

    # Reloaded, tab B saves its change on top of tab A's.
    tab_b.goto(f"{real_app}/nodes")
    expect(tab_b.locator("#nodeList .nd-row .nd-name")).to_have_text("e2e-node-renamed", timeout=10000)
    _open_node_settings(tab_b)
    tab_b.locator("#nodeSetName").fill("e2e-node-again")
    tab_b.locator("#nodeSettingsSave").click()
    expect(tab_b.locator("#nodeSettingsResult")).to_have_text("Saved", timeout=15000)
    (stored,) = tab_b.request.get(f"{real_app}/api/nodes").json()["nodes"]
    assert (stored["name"], stored["enabled"]) == ("e2e-node-again", True)

    # The card's Pause saves through the real app, and Resume puts it back.
    tab_b.locator("#nodeModal .btn-close").first.click()
    expect(tab_b.locator("#nodeModal")).to_be_hidden()
    card = tab_b.locator("#nodeList .nd-row")
    for press, chip, enabled in (("Pause", "Paused", False), ("Resume", None, True)):
        card.get_by_role("button", name=f"{press} e2e-node-again").click()
        if chip:
            expect(card.locator(".nd-status .pill:not(.nd-to-fix)")).to_have_text(chip, timeout=15000)
        expect(card.locator('[data-act="pause"]')).to_have_text("Resume" if not enabled else "Pause", timeout=15000)
        (stored,) = tab_b.request.get(f"{real_app}/api/nodes").json()["nodes"]
        assert stored["enabled"] is enabled


@pytest.mark.e2e
def test_plex_database_nodes_are_added_and_offered_to_the_plex_server(
    real_page: Page, real_app: str, plex_db_node_url: str, old_node_url: str, tmp_path: Path
) -> None:
    page = real_page
    page.goto(f"{real_app}/nodes")
    expect(page.locator("#nodeList")).to_contain_text("No nodes yet", timeout=10000)

    # A Plex database node: no media step, its database facts in the probe.
    modal = open_add_node_by_address(page)
    probe = _connect(page, plex_db_node_url, NODE_KEY)
    expect(probe).to_contain_text("Plex database")
    expect(probe).not_to_contain_text("Worker")
    expect(probe).not_to_contain_text("same as this app")
    expect(probe).to_contain_text("✓ Database found")
    expect(probe).to_contain_text(str(tmp_path / "Plex Media Server"))
    expect(page.locator("#addNodeName")).to_have_value(PLEX_DB_NODE_NAME)
    expect(page.locator("#addNodeNext")).to_have_text("Add node")
    # The one Plex server is offered, and saved with the node.
    expect(page.locator("#addNodeServer")).to_have_value("plex-home")
    save_evidence(modal.locator(".modal-content"), "real-add-plex-db-node.png")
    page.locator("#addNodeNext").click()
    expect(modal).to_be_hidden(timeout=10000)

    # A Plex database node older than this app takes: refused, with the version it needs.
    modal = open_add_node_by_address(page)
    _fill_and_connect(page, old_node_url, OLD_NODE_KEY)
    expect(page.locator("#addNodeError")).to_contain_text(
        f"is version 1.2.0; this app needs {MIN_AGENT_VERSION} or newer. Update the node.", timeout=30000
    )
    expect(page.locator("#addNodeNext")).to_be_hidden()
    page.locator("#addNodeCancel").click()
    expect(modal).to_be_hidden(timeout=10000)

    page.locator("#nodesCheckNow").click()
    plex_box = page.locator("#nodeList .nd-row", has_text=PLEX_DB_NODE_NAME)
    expect(plex_box.locator(".nd-status .pill:not(.nd-to-fix)")).to_have_text("✓ Ready", timeout=20000)
    expect(plex_box.locator(".nd-ico i")).to_have_class("bi bi-database")
    expect(page.locator("#nodeList .nd-row")).to_have_count(1)

    page.goto(f"{real_app}/servers")
    edit = page.locator(".edit-server-btn[data-id='plex-home']")
    edit.wait_for(state="visible", timeout=10000)
    watch_modal_shown(page, "editServerModal")
    edit.click()
    expect_modal_shown(page, "editServerModal")
    _switch_tab(page, "general")
    expect(page.locator("#markersPlexDatabase option")).to_have_text(
        ["Open it from this app", f"Through a Plex database node: {PLEX_DB_NODE_NAME}"], timeout=10000
    )
    expect(page.locator("#markersPlexDatabase option:checked")).to_have_text(
        f"Through a Plex database node: {PLEX_DB_NODE_NAME}"
    )
