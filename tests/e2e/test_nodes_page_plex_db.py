"""E2E: what Add node asks first, and setting up a Plex database node from there."""

from __future__ import annotations

import re
import socket
from pathlib import Path

import pytest
from playwright.sync_api import Locator, Page, Route, expect

from media_preview_generator.nodes.server.plex_db import AGENT_VERSION
from tests.e2e._navbar import WIDE_FONT
from tests.e2e._nodes_page import (
    OVERFLOW_JS,
    Held,
    NodesApi,
    _choose,
    _command,
    _docker_words,
    _node,
    _open_nodes,
    _probe_info,
    _syntax_ok,
    _words,
)

from ._helpers import _plex_markers_on, _plex_server, expect_modal_shown, open_add_node, watch_modal_shown
from ._mocks import _fulfill_json, save_evidence

ROOT = Path(__file__).resolve().parents[2]
RELEASE = f"https://github.com/stevezau/media_preview_generator/releases/download/marker-agent-v{AGENT_VERSION}"
KEY = re.compile(r"^[0-9a-f]{48}$")


def _server(server_id: str = "plex-1", name: str = "Plex Lab", **fields) -> dict:
    return {**_plex_server(), "id": server_id, "name": name, "url": "http://192.168.1.20:32400", **fields}


class ServersApi:
    """Answers ``/api/servers*`` with these servers and keeps what the page saved."""

    def __init__(self, page: Page, servers: list[dict]) -> None:
        self.servers = servers
        self.saved: list[tuple[str, dict]] = []
        self.refusal: str = ""
        page.route(re.compile(r"/api/servers(/[^/]+)?$"), self._handle)

    def _handle(self, route: Route) -> None:
        name = route.request.url.rsplit("/", 1)[1]
        if name == "servers":
            return _fulfill_json(route, {"servers": self.servers})
        server = next(s for s in self.servers if s["id"] == name)
        if route.request.method == "PUT":
            self.saved.append((name, route.request.post_data_json))
            if self.refusal:
                return _fulfill_json(route, {"error": self.refusal}, 400)
        return _fulfill_json(route, server)


def _plex_db_info(name: str = "plex-box", machine: str = "") -> dict:
    return {
        **_probe_info(roles=["plex_db"], version=AGENT_VERSION),
        "node": {"id": "uid-9", "name": name, "version": AGENT_VERSION, "roles": ["plex_db"]},
        "worker": None,
        "version_match": None,
        "suggested_path_mappings": [],
        "plex_db": {"config_dir": "/plex", "db_present": True, "machine_identifier": machine},
    }


def _open(
    page: Page, app_url: str, servers: list[dict], *, nodes: list[dict] | None = None, path: str = "/nodes#add-plex-db"
) -> tuple[NodesApi, ServersApi]:
    """The Nodes page with its Add node dialog on the Plex database screen."""
    servers_api = ServersApi(page, servers)
    api = _open_nodes(page, app_url, nodes or [], path=path)
    api.probe_answer = {"ok": True, "info": _plex_db_info()}
    # Focused once the dialog has finished opening: it ignores Esc until then.
    expect(page.locator("#addNodePlexDbCommand input:checked")).to_be_focused()
    return api, servers_api


def _panel(page: Page) -> Locator:
    return page.locator("#addNodePlexDbCommand")


def _key_in(page: Page) -> str:
    """The key in the command shown now."""
    found = re.search(r"NODE_KEY\W+([0-9a-f]+)", _command(_panel(page)))
    assert found and KEY.match(found[1])
    return found[1]


def _connect(page: Page, address: str = "http://plex-box.lan:9494") -> None:
    page.locator("#addNodeUrl").fill(address)
    page.locator("#addNodeConnect").click()
    expect(page.locator("#addNodeProbe")).to_contain_text("✓ Database found")
    # What it found is in view, and the button that goes on has the focus Connect had.
    expect(page.locator("#addNodeFor")).to_be_in_viewport(ratio=0.95)
    expect(page.locator("#addNodeConnect")).to_be_hidden()
    expect(page.locator("#addNodeNext")).to_be_focused()


@pytest.mark.e2e
class TestWhatTheNodeIsFor:
    def test_it_asks_first_and_explains_both_kinds(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        modal = open_add_node(authed_page)

        expect(modal.get_by_role("heading", name="What should this node do?")).to_be_visible()
        worker = modal.get_by_role("button", name="Help with the work")
        plex_db = modal.get_by_role("button", name="Open Plex's database")
        expect(worker).to_contain_text("Worker node")
        expect(worker).to_contain_text("needs to see your media files")
        expect(worker).to_be_focused()
        expect(plex_db).to_contain_text("Plex database node")
        expect(plex_db).to_contain_text("when Plex runs on another machine, or is installed on Windows or a Mac")
        for hidden in ("#addNodePair", "#addNodePlexDb", "#addNodeStep1", "#addNodeNext", "#addNodeConnect"):
            expect(authed_page.locator(hidden)).to_be_hidden()
        assert not api.bodies("POST", "/nodes/pairing"), "no code is made before it is asked for"
        save_evidence(modal.locator(".modal-content"), "ui-add-choice.png")

    def test_back_returns_to_the_question_with_nothing_kept(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        _open_nodes(page, app_url, [])
        modal = open_add_node(page)
        back = modal.get_by_role("button", name="Back")
        expect(back).to_be_hidden()
        page.locator("#addNodeByAddress").click()
        page.locator("#addNodeUrl").fill("http://old.lan:9494")

        back.click()

        expect(page.locator("#addNodeStep1")).to_be_hidden()
        expect(back).to_be_hidden()
        first = modal.get_by_role("button", name="Help with the work")
        expect(first).to_be_focused()
        first.click()
        page.locator("#addNodePair").get_by_label("This app is at").fill("http://192.168.1.10:8080")
        expect(page.locator("#addNodePair .np-cmd-text")).to_contain_text("NODE_CODE=")
        expect(page.locator("#addNodeStepLabel")).to_have_text("Step 1 of 2")
        back.click()
        page.locator("#addNodeByAddress").click()
        expect(page.locator("#addNodeUrl")).to_have_value("")

    def test_a_connected_worker_has_no_way_back(self, authed_page: Page, app_url: str) -> None:
        """The app has saved that node: going back would look like undoing it."""
        api = _open_nodes(authed_page, app_url, [])
        modal = open_add_node(authed_page)
        modal.get_by_role("button", name="Help with the work").click()
        expect(modal.get_by_role("button", name="Back")).to_be_visible()

        api.pair_state = {**api.pair_state, "state": "connected", "node_id": "n", "name": "nas"}

        expect(authed_page.locator("#addNodeNext")).to_be_enabled(timeout=6000)
        expect(modal.get_by_role("button", name="Back")).to_be_hidden()

    def test_the_servers_page_has_a_shortcut_to_nodes(self, authed_page: Page, app_url: str) -> None:
        ServersApi(authed_page, [_server()])
        authed_page.goto(f"{app_url}/servers")
        expect(authed_page.locator("#serversNodesLink")).to_have_text("Nodes")
        expect(authed_page.locator("#serversNodesLink")).to_have_attribute("href", "/nodes")


@pytest.mark.e2e
class TestCommand:
    def test_the_docker_command_reaches_docker_as_the_readme_has_it(
        self, authed_page: Page, app_url: str, tmp_path: Path
    ) -> None:
        page = authed_page
        api, _ = _open(page, app_url, [])
        panel = _panel(page)
        expect(panel.locator(".np-cmd")).to_be_hidden()
        expect(panel).to_contain_text("Enter Plex's config folder to get the command.")

        panel.get_by_label("Plex's config folder").fill("/mnt/it's here/plex/")
        panel.get_by_label("User and group").fill("99:100")

        key = _key_in(page)
        compose = (ROOT / "nodes/plex-db/docker-compose.yml").read_text()
        (image,) = re.findall(r"^\s+image: (\S+)$", compose, re.M)
        assert _docker_words(_command(panel), tmp_path) == [
            *("run", "-d", "--name", "plex-marker-agent", "--restart", "unless-stopped", "--user", "99:100"),
            *("-e", f"NODE_KEY={key}", "-e", f"NODE_NAME={socket.gethostname()}"),
            *("-e", "PLEX_CONFIG_DIR=/plex/Library/Application Support/Plex Media Server"),
            *("-v", "/mnt/it's here/plex:/plex", "-v", "plex-db-node-config:/config", "-p", "9494:9494"),
            *("--security-opt", "no-new-privileges:true", "--cap-drop", "ALL", image),
        ]
        # The node is asked with the key its command gave it.
        _connect(page)
        assert api.bodies("POST", "/nodes/probe") == [{"url": "http://plex-box.lan:9494", "key": key}]
        save_evidence(page.locator("#addNodeModal .modal-content"), "ui-add-plex-db.png")

    @pytest.mark.parametrize("owner", ["", "plex", "1000", "1000:1000; id"])
    def test_a_user_that_isnt_two_numbers_gives_no_command(self, authed_page: Page, app_url: str, owner: str) -> None:
        _open(authed_page, app_url, [])
        panel = _panel(authed_page)
        panel.get_by_label("Plex's config folder").fill("/opt/plex")
        expect(panel.locator(".np-cmd")).to_be_visible()

        panel.get_by_label("User and group").fill(owner)

        expect(panel.locator(".np-cmd")).to_be_hidden()
        expect(panel).to_contain_text("two numbers, for example 1000:1000")

    def test_the_mac_command_runs_the_installer_of_this_apps_release(
        self, authed_page: Page, app_url: str, tmp_path: Path
    ) -> None:
        _open(authed_page, app_url, [])
        panel = _panel(authed_page)
        _choose(panel, "Mac")

        command = _command(panel)

        _syntax_ok(command)
        assert f"curl -fsSLO {RELEASE}/PlexDbNode-macos.tar.gz &&" in command
        expect(panel.get_by_label("Plex's config folder")).to_be_hidden()
        run = command.strip().splitlines()[-1].strip()
        key = _key_in(authed_page)
        assert _words(f"printf '%s\\0' {run}", tmp_path) == [
            f"NODE_KEY={key}",
            "./PlexDbNode-macos/install.sh",
            "--allow-firewall",
        ]

    def test_the_windows_command_stops_when_the_download_fails(self, authed_page: Page, app_url: str) -> None:
        _open(authed_page, app_url, [])
        panel = _panel(authed_page)
        _choose(panel, "Windows")

        lines = [line.strip() for line in _command(panel).splitlines()]

        assert lines == [
            "& {",
            '$ErrorActionPreference = "Stop"; $ProgressPreference = "SilentlyContinue"',
            '$node = "$env:TEMP\\PlexDbNode-windows"',
            f'Invoke-WebRequest -UseBasicParsing {RELEASE}/PlexDbNode-windows.zip -OutFile "$node.zip"',
            'Expand-Archive "$node.zip" $node -Force',
            f'$env:NODE_KEY = "{_key_in(authed_page)}"',
            'powershell -ExecutionPolicy Bypass -File "$node\\install.ps1" -AddFirewallRule',
            "}",
        ]

    def test_the_files_it_downloads_are_the_ones_the_release_publishes(self) -> None:
        workflow = (ROOT / ".github/workflows/marker-agent.yml").read_text()
        for name in ("PlexDbNode-windows.zip", "PlexDbNode-macos.tar.gz"):
            assert name in workflow, name

    def test_the_key_stays_until_the_node_is_added(self, authed_page: Page, app_url: str) -> None:
        """Closing the dialog to run the command and coming back made a key the node didn't have."""
        page = authed_page
        _open(page, app_url, [])
        _choose(_panel(page), "Mac")
        key = _key_in(page)
        page.keyboard.press("Escape")
        expect(page.locator("#addNodeModal")).to_be_hidden(timeout=5000)

        open_add_node(page).get_by_role("button", name="Open Plex's database").click()
        _choose(_panel(page), "Mac")
        assert _key_in(page) == key
        _connect(page)
        page.locator("#addNodeNext").click()
        expect(page.locator("#addNodeModal")).to_be_hidden(timeout=5000)

        open_add_node(page).get_by_role("button", name="Open Plex's database").click()
        _choose(_panel(page), "Mac")
        assert _key_in(page) != key


@pytest.mark.e2e
class TestConnectAndUse:
    @pytest.mark.parametrize(
        ("server_url", "address"),
        [
            ("http://192.168.1.20:32400", "http://192.168.1.20:9494"),
            ("https://192-168-1-20.0123456789abcdef0123456789abcdef.plex.direct:32400", "http://192.168.1.20:9494"),
            ("http://host.docker.internal:32400", "http://host.docker.internal:9494"),
            ("http://plex.lan:32400", "http://plex.lan:9494"),
            ("http://nas:32400", "http://nas:9494"),
            ("http://localhost:32400", ""),
            # A public address: the page doesn't offer to send the key there.
            ("https://plex.example.com:32400", ""),
            ("https://203-0-113-7.0123456789abcdef0123456789abcdef.plex.direct:32400", ""),
            ("", ""),
        ],
    )
    def test_the_address_is_that_of_the_plex_server(
        self, authed_page: Page, app_url: str, server_url: str, address: str
    ) -> None:
        with authed_page.expect_response(re.compile(r"/api/servers$")):
            _open(authed_page, app_url, [_server(url=server_url)])
        expect(authed_page.locator("#addNodeUrl")).to_have_value(address)
        expect(authed_page.locator("#addNodeKey")).to_be_hidden()
        expect(authed_page.locator("#addNodeName")).to_be_hidden()

    def test_it_is_added_and_used_for_the_server_the_link_named(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        second = _server("plex-2", "Cabin", url="http://cabin.lan:32400")
        api, servers = _open(page, app_url, [_server(), second], path="/nodes#add-plex-db-plex-2")
        expect(page.locator("#addNodeUrl")).to_have_value("http://cabin.lan:9494")
        key = page.locator("#addNodeKey").input_value()
        page.locator("#addNodeConnect").click()

        use = page.get_by_label("Use it for")
        expect(use).to_have_value("plex-2")
        expect(use.locator("option")).to_have_text(["Plex Lab", "Cabin", "Choose later"])
        page.get_by_role("button", name="Add node").last.click()

        expect(page.locator("#addNodeModal")).to_be_hidden(timeout=5000)
        expect(page.locator(".toast-body").last).to_contain_text(
            "This app now opens Cabin's database through plex-box."
        )
        assert api.bodies("POST", "/nodes") == [
            {"name": "plex-box", "url": "http://cabin.lan:9494", "key": key, "path_mappings": []}
        ]
        # Only the choice is sent: the app keeps the rest of that server's settings as they are saved.
        assert servers.saved == [("plex-2", {"markers": {"plex": {"agent": {"enabled": True, "node_id": "n-new"}}}})]
        # Opening the address again must not open the dialog again.
        expect(page).to_have_url(f"{app_url}/nodes")

    def test_choose_later_adds_it_and_leaves_the_servers_alone(self, authed_page: Page, app_url: str) -> None:
        api, servers = _open(authed_page, app_url, [_server()])
        _connect(authed_page)
        authed_page.get_by_label("Use it for").select_option(label="Choose later")
        authed_page.locator("#addNodeNext").click()
        expect(authed_page.locator("#addNodeModal")).to_be_hidden(timeout=5000)
        assert len(api.bodies("POST", "/nodes")) == 1
        assert servers.saved == []

    def test_only_the_plex_beside_the_node_is_offered(self, authed_page: Page, app_url: str) -> None:
        near, far = _server("near", "Near", server_identity="aa11"), _server("far", "Far", server_identity="bb22")
        api, _ = _open(authed_page, app_url, [far, near])
        api.probe_answer = {"ok": True, "info": _plex_db_info(machine="aa11")}
        _connect(authed_page)
        expect(authed_page.get_by_label("Use it for").locator("option")).to_have_text(["Near", "Choose later"])
        expect(authed_page.get_by_label("Use it for")).to_have_value("near")

    @pytest.mark.parametrize(("machine", "chosen"), [("aa11", "near"), ("", "")], ids=["beside-near", "says-nothing"])
    def test_the_wrong_plex_is_never_guessed(self, authed_page: Page, app_url: str, machine: str, chosen: str) -> None:
        """The first server without a known id was picked, so its markers could go into another Plex's database."""
        unknown, near = _server("unknown", "Unknown"), _server("near", "Near", server_identity="aa11")
        api, _ = _open(authed_page, app_url, [unknown, near])
        api.probe_answer = {"ok": True, "info": _plex_db_info(machine=machine)}
        _connect(authed_page)
        use = authed_page.get_by_label("Use it for")
        expect(use.locator("option")).to_have_text(["Unknown", "Near", "Choose later"])
        expect(use).to_have_value(chosen)

    def test_a_node_beside_a_plex_the_app_doesnt_have_says_so(self, authed_page: Page, app_url: str) -> None:
        api, servers = _open(authed_page, app_url, [_server(server_identity="bb22")])
        api.probe_answer = {"ok": True, "info": _plex_db_info(machine="aa11")}
        _connect(authed_page)
        expect(authed_page.locator("#addNodeServer")).to_be_hidden()
        expect(authed_page.locator("#addNodeFor")).to_contain_text("No matching Plex server was found in this app.")
        authed_page.locator("#addNodeNext").click()
        expect(authed_page.locator("#addNodeModal")).to_be_hidden(timeout=5000)
        assert servers.saved == []

    def test_a_server_that_uses_a_node_keeps_it_unless_picked(self, authed_page: Page, app_url: str) -> None:
        markers = _plex_markers_on()
        markers["plex"]["agent"] = {"enabled": True, "node_id": "n-other"}
        _open(authed_page, app_url, [_server(markers=markers)])
        _connect(authed_page)
        use = authed_page.get_by_label("Use it for")
        expect(use.locator("option")).to_have_text(["Plex Lab (uses another node now)", "Choose later"])
        expect(use).to_have_value("")

    def test_a_refused_choice_says_the_node_is_added(self, authed_page: Page, app_url: str) -> None:
        _, servers = _open(authed_page, app_url, [_server()])
        servers.refusal = "That node isn't on the Nodes page any more."
        _connect(authed_page)
        authed_page.locator("#addNodeNext").click()
        said = authed_page.locator(".toast-body", has_text="That node isn't on the Nodes page any more.")
        expect(said).to_contain_text("The node is added: choose it in that server's Connection tab")

    @pytest.mark.parametrize(
        ("names", "name"),
        [(["Plex-Box"], "plex-box (Plex)"), (["plex-box", "plex-box (Plex)"], "plex-box (Plex 2)")],
    )
    def test_a_name_in_use_gets_plex_added(self, authed_page: Page, app_url: str, names: list[str], name: str) -> None:
        """A worker node on the Plex machine has that machine's name already, and names can't repeat."""
        nodes = [_node(f"n-{i}", taken) for i, taken in enumerate(names)]
        api, _ = _open(authed_page, app_url, [], nodes=nodes)
        _connect(authed_page)
        authed_page.locator("#addNodeNext").click()
        expect(authed_page.locator("#addNodeModal")).to_be_hidden(timeout=5000)
        assert api.bodies("POST", "/nodes")[0]["name"] == name

    def test_a_node_already_added_is_told_its_new_key(self, authed_page: Page, app_url: str) -> None:
        """The command replaced its key, so opening it from the list alone finds a node that refuses the app."""
        api, _ = _open(authed_page, app_url, [_server()])
        api.probe_answer["info"]["already_added"] = {"id": "n-1", "name": "attic"}
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text(
            "Copy NODE_KEY from the command into that node's Settings tab."
        )
        expect(authed_page.locator("#addNodeNext")).to_be_hidden()

    def test_back_during_the_save_keeps_the_question_open(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        _, servers = _open(page, app_url, [_server()])
        _connect(page)
        held = Held(page, "POST", "/api/nodes")
        page.locator("#addNodeNext").click()
        route = held.wait(page)

        page.locator("#addNodeBack").click()
        route.fallback()

        expect(page.locator(".toast-body").last).to_contain_text("This app now opens Plex Lab's database")
        # Bootstrap takes "show" away as soon as a dialog starts to close.
        expect(page.locator("#addNodeModal")).to_have_class(re.compile(r"\bshow\b"))
        expect(page.locator("#addNodeChoice")).to_be_visible()
        assert len(servers.saved) == 1

    def test_it_is_added_once_and_the_window_waits_for_the_choice(self, authed_page: Page, app_url: str) -> None:
        """The button worked again before the server was saved: a second click was told the node is already added, and
        closing and opening the window meanwhile had the old save close the new one."""
        page = authed_page
        api, _ = _open(page, app_url, [_server()])
        _connect(page)
        held: list[Route] = []
        page.route("**/api/servers/plex-1", lambda r: held.append(r) if r.request.method == "PUT" else r.fallback())
        with page.expect_request(lambda r: r.method == "PUT"):
            page.locator("#addNodeNext").click()
        expect(page.locator("#addNodeNext")).to_be_disabled()
        page.locator("#addNodeUrl").press("Enter")
        page.keyboard.press("Escape")
        expect(page.locator("#addNodeModal")).to_be_hidden(timeout=5000)
        open_add_node(page)

        held[0].fallback()

        expect(page.locator(".toast-body").last).to_contain_text("This app now opens Plex Lab's database")
        expect(page.locator("#addNodeModal")).to_be_visible()
        assert len(api.bodies("POST", "/nodes")) == 1

    def test_a_refused_key_says_to_run_the_command_again(self, authed_page: Page, app_url: str) -> None:
        api, _ = _open(authed_page, app_url, [_server()])
        api.probe_answer = {"ok": False, "error": {"kind": "auth", "message": "refused"}}
        authed_page.locator("#addNodeConnect").click()
        expect(authed_page.locator("#addNodeError")).to_contain_text("was started with another key")
        expect(authed_page.locator("#addNodeFor")).to_be_hidden()


@pytest.mark.e2e
@pytest.mark.parametrize("screen", ["choice", "plex-db"])
def test_it_fits_a_phone_with_a_wide_font(authed_page: Page, app_url: str, screen: str) -> None:
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    if screen == "choice":
        _open_nodes(page, app_url, [])
        watch_modal_shown(page, "addNodeModal")
        page.locator("#nodesAddBtn").click()
        expect_modal_shown(page, "addNodeModal")
    else:
        _open(page, app_url, [_server(name="A Plex server with a rather long name in it")])
        _panel(page).get_by_label("Plex's config folder").fill("/mnt/user/appdata/plex-media-server/config")
        _connect(page)
    page.add_style_tag(content=WIDE_FONT)
    assert page.evaluate(OVERFLOW_JS, "#addNodeModal") == []
    save_evidence(page, f"ui-add-{screen}-phone.png")
