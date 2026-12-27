"""E2E: adding a worker node with a pasted command, and moving a node onto that way of connecting."""

from __future__ import annotations

import re
import socket
import subprocess
import time
from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import Locator, Page, expect

from media_preview_generator.nodes.mappings import COMMAND_MEDIA
from tests.e2e._navbar import WIDE_FONT
from tests.e2e._nodes_page import (
    APP_VERSION,
    OVERFLOW_JS,
    NodesApi,
    _choose,
    _command,
    _docker_words,
    _node,
    _node_tab,
    _open_node,
    _open_nodes,
    _pair_state,
    _syntax_ok,
    _words,
)

from ._helpers import open_add_worker_node
from ._mocks import save_evidence

APP = "http://192.168.1.10:8080"
# The page rounds to the second, so a slow machine may read a few more than the 30 the node was made with.
CALLED_BEFORE = re.compile(r"\bLast called \d+s ago\.")
IMAGE = "stevezzau/media_preview_generator"
MAC_RAW = "https://raw.githubusercontent.com/stevezau/media_preview_generator"
MAC_FILES = "{install-worker.sh,uninstall-worker.sh,_common.sh,micromamba.pins,worker-env.lock}"
LOCALHOST_HINT = "Enter this machine's address on your network: the node can't reach localhost."
NO_MAC = (
    "The Mac installer needs a released version or a published dev build. This app runs neither, so it can't use a Mac "
    "node."
)
GPU_ARGS = {
    "nvidia": ["--gpus", "all", "-e", "NVIDIA_DRIVER_CAPABILITIES=all"],
    "intel-amd": ["--device", "/dev/dri:/dev/dri"],
    "cpu": [],
}


def _linked(node_id: str = "n-pc", name: str = "gaming-pc", state: str = "ready", **overrides) -> dict:
    fields = {"url": "", "connects": "node", "last_called": time.time() - 30, **overrides}
    return _node(node_id, name, state, **fields)


def _open_dialog(page: Page, app_url: str, nodes: list[dict] | None = None) -> NodesApi:
    api = _open_nodes(page, app_url, nodes or [])
    open_add_worker_node(page)
    return api


def _panel(page: Page, host: str = "addNodePair") -> Locator:
    return page.locator(f"#{host}")


def _asks(api: NodesApi) -> int:
    """How often the page has asked what became of its code."""
    return sum(1 for method, path, _ in api.calls if method == "GET" and "/nodes/pairing/" in path)


def _asking(page: Page):
    return page.expect_request(re.compile(r"/api/nodes/pairing/"))


def _shows(element: Locator, words: str) -> bool:
    """Whether the element shows these words within a second."""
    try:
        expect(element).to_contain_text(words, timeout=1000)
    except AssertionError:
        return False
    return True


def _let_polls_pass(page: Page) -> None:
    """Move the page's fake clock past several polls; a request one of them made has arrived when this returns."""
    for _ in range(3):
        page.clock.run_for(2500)
        page.evaluate("0")


def _installer_words(command: str, tmp_path) -> list[str]:
    line = command.strip().splitlines()[-1].strip()
    assert line.startswith("./install-worker.sh ")
    return _words("printf '%s\\0' " + line.removeprefix("./install-worker.sh "), tmp_path)


def _run_mac_command(command: str, tmp_path, *, curl: str) -> tuple[int, bool]:
    """Run the pasted command with a stand-in ``curl``, where an older installer was left behind.

    Returns:
        The command's exit code, and whether that older installer ran.
    """
    folder, stubs, ran = tmp_path / "mpg-node", tmp_path / "stubs", tmp_path / "ran"
    for path, text in ((folder / "install-worker.sh", f'touch "{ran}"'), (stubs / "curl", curl)):
        path.parent.mkdir()
        path.write_text(f"#!/bin/sh\n{text}\n")
        path.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{stubs}:/usr/bin:/bin"}
    done = subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True, timeout=20)
    return done.returncode, ran.exists()


def _expected_docker(gpu: list[str], *, name: str = "", folder: str = "/mnt/media", app: str = APP) -> list[str]:
    return [
        "run",
        "-d",
        "--name",
        "media-preview-node",
        "--restart",
        "unless-stopped",
        *gpu,
        "-e",
        "MODE=node",
        "-e",
        f"APP_URL={app}",
        "-e",
        "NODE_CODE=K7QF-29XM",
        "-e",
        # Left empty, the command asks the machine it runs on.
        f"NODE_NAME={name or socket.gethostname()}",
        "-e",
        "PUID=1000",
        "-e",
        "PGID=1000",
        "-v",
        f"{folder}:{COMMAND_MEDIA}:ro",
        "-v",
        "media-preview-node:/config",
        f"{IMAGE}:{APP_VERSION}",
    ]


@pytest.mark.e2e
class TestCommand:
    @pytest.mark.parametrize(
        "choice,gpu", [("Docker, NVIDIA", "nvidia"), ("Docker, Intel or AMD", "intel-amd"), ("Docker, CPU only", "cpu")]
    )
    def test_each_docker_choice_gives_its_command(
        self, authed_page: Page, app_url: str, tmp_path, choice: str, gpu: str
    ) -> None:
        api = _open_dialog(authed_page, app_url)
        panel = _panel(authed_page)
        panel.get_by_label("This app is at").fill(APP)
        _choose(panel, choice)
        expect(panel.locator(".np-cmd-text")).to_contain_text(f"APP_URL={APP}")

        command = _command(panel)

        _syntax_ok(command)
        assert _docker_words(command, tmp_path) == _expected_docker(GPU_ARGS[gpu])
        assert api.bodies("POST", "/nodes/pairing") == [{}]

    def test_the_mac_choice_downloads_the_installer_and_runs_it(
        self, authed_page: Page, app_url: str, tmp_path
    ) -> None:
        _open_dialog(authed_page, app_url)
        panel = _panel(authed_page)
        panel.get_by_label("This app is at").fill(APP)
        panel.get_by_label("Name").fill("studio")
        _choose(panel, "Mac")
        expect(panel.get_by_label("Media folder")).to_be_hidden()
        expect(panel.locator(".np-cmd-text")).to_contain_text("install-worker.sh --version")

        command = _command(panel)

        _syntax_ok(command)
        assert f'curl -fsSLO --fail-early "{MAC_RAW}/{APP_VERSION}/nodes/macos/{MAC_FILES}"' in command
        assert _installer_words(command, tmp_path) == [
            "--version",
            APP_VERSION,
            "--app",
            APP,
            "--code",
            "K7QF-29XM",
            "--name",
            "studio",
        ]

    def test_name_folder_and_address_change_the_command(self, authed_page: Page, app_url: str, tmp_path) -> None:
        _open_dialog(authed_page, app_url)
        panel = _panel(authed_page)
        panel.get_by_label("This app is at").fill("https://previews.example.com/app/")
        panel.get_by_label("Name").fill("nas")
        panel.get_by_label("Media folder").fill("/srv/films")

        expect(panel.locator(".np-cmd-text")).to_contain_text(f"/srv/films:{COMMAND_MEDIA}:ro")
        assert _docker_words(_command(panel), tmp_path) == _expected_docker(
            GPU_ARGS["nvidia"], name="nas", folder="/srv/films", app="https://previews.example.com/app"
        )

    @pytest.mark.parametrize(
        "value",
        [
            "has space",
            "it's",
            'say "hi"',
            "$HOME",
            "`echo PWNED`",
            "$(echo PWNED)",
            "a';echo PWNED;'b",
            "back\\slash & ; | > * ~",
        ],
    )
    def test_odd_values_reach_the_command_as_typed(self, authed_page: Page, app_url: str, tmp_path, value: str) -> None:
        _open_dialog(authed_page, app_url)
        panel = _panel(authed_page)
        folder, app = f"/mnt/{value}", f"http://host/{value}"
        panel.get_by_label("This app is at").fill(app)
        panel.get_by_label("Name").fill(value)
        panel.get_by_label("Media folder").fill(folder)
        expect(panel.locator(".np-cmd-text")).to_contain_text("MODE=node")

        docker = _command(panel)
        _syntax_ok(docker)
        assert _docker_words(docker, tmp_path) == _expected_docker(
            GPU_ARGS["nvidia"], name=value, folder=folder, app=app
        )
        _choose(panel, "Mac")
        expect(panel.locator(".np-cmd-text")).to_contain_text("install-worker.sh")
        mac = _command(panel)
        _syntax_ok(mac)
        assert _installer_words(mac, tmp_path) == [
            "--version",
            APP_VERSION,
            "--app",
            app,
            "--code",
            "K7QF-29XM",
            "--name",
            value,
        ]

    def test_localhost_leaves_the_address_empty_with_no_command(self, authed_page: Page, app_url: str) -> None:
        """The test app is at 127.0.0.1, which another machine can't reach."""
        _open_dialog(authed_page, app_url)
        panel = _panel(authed_page)
        address = panel.get_by_label("This app is at")
        expect(address).to_have_value("")
        expect(panel).to_contain_text(LOCALHOST_HINT)
        expect(panel.get_by_role("button", name="Copy")).to_be_hidden()
        expect(panel.locator(".np-cmd")).to_be_hidden()

        address.fill("http://localhost:8080")
        expect(panel).to_contain_text(LOCALHOST_HINT)
        expect(panel.locator(".np-cmd")).to_be_hidden()
        address.fill("192.168.1.10:8080")
        expect(panel).to_contain_text("Start the address with http:// or https://.")
        expect(panel.locator(".np-cmd")).to_be_hidden()
        address.fill(APP)
        expect(panel.get_by_role("button", name="Copy")).to_be_visible()

    @pytest.mark.parametrize(
        "href,expected",
        [
            ("http://192.168.1.10:8080/nodes", "http://192.168.1.10:8080"),
            ("https://host.example/previews/nodes#add", "https://host.example/previews"),
            ("http://localhost:8080/nodes", ""),
            ("http://127.0.0.1:8080/nodes", ""),
            ("http://[::1]:8080/nodes", ""),
        ],
    )
    def test_the_address_starts_as_the_browsers_own(
        self, authed_page: Page, app_url: str, href: str, expected: str
    ) -> None:
        _open_nodes(authed_page, app_url, [])
        assert authed_page.evaluate("(href) => window.NodePairing.addressFrom(href)", href) == expected

    def test_a_dev_build_uses_the_dev_image_and_its_commit_on_a_mac(
        self, authed_page: Page, app_url: str, tmp_path
    ) -> None:
        commit = "0123456789" * 4
        api = _open_nodes(authed_page, app_url, [])
        api.pair_fields = {**api.pair_fields, "version": "5.7.0.dev3", "released": False, "commit": commit}
        open_add_worker_node(authed_page)
        panel = _panel(authed_page)
        panel.get_by_label("This app is at").fill(APP)
        expect(panel.locator(".np-cmd-text")).to_contain_text(f"{IMAGE}:dev")

        _choose(panel, "Mac")
        expect(panel.locator(".np-cmd-text")).to_contain_text("install-worker.sh --version")

        command = _command(panel)
        _syntax_ok(command)
        assert f'curl -fsSLO --fail-early "{MAC_RAW}/{commit}/nodes/macos/{MAC_FILES}"' in command
        words = ["--version", "5.7.0.dev3", "--commit", commit, "--app", APP, "--code", "K7QF-29XM"]
        assert _installer_words(command, tmp_path) == words

    def test_a_failed_download_on_a_mac_never_runs_an_older_installer(
        self, authed_page: Page, app_url: str, tmp_path
    ) -> None:
        """The older one would build the new version with the packages of its own."""
        _open_dialog(authed_page, app_url)
        panel = _panel(authed_page)
        panel.get_by_label("This app is at").fill(APP)
        _choose(panel, "Mac")
        expect(panel.locator(".np-cmd-text")).to_contain_text("install-worker.sh --version")
        command = _command(panel)

        (tmp_path / "ok").mkdir()
        (tmp_path / "failed").mkdir()
        assert _run_mac_command(command, tmp_path / "ok", curl="exit 0") == (0, True)
        assert _run_mac_command(command, tmp_path / "failed", curl="exit 22") == (22, False)

    def test_a_build_with_no_known_commit_has_no_mac(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        api.pair_fields = {**api.pair_fields, "version": "5.7.0.dev3+g415a1014", "released": False}
        open_add_worker_node(authed_page)
        panel = _panel(authed_page)
        panel.get_by_label("This app is at").fill(APP)
        expect(panel.locator(".np-cmd-text")).to_contain_text(f"{IMAGE}:dev")

        _choose(panel, "Mac")

        expect(panel).to_contain_text(NO_MAC)
        expect(panel.locator(".np-cmd")).to_be_hidden()
        expect(panel.get_by_role("status")).to_be_hidden()

    def test_copy_puts_the_command_on_the_clipboard(self, authed_page: Page, app_url: str) -> None:
        authed_page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        _open_dialog(authed_page, app_url)
        panel = _panel(authed_page)
        panel.get_by_label("This app is at").fill(APP)

        panel.get_by_role("button", name="Copy").click()

        expect(authed_page.locator(".toast", has_text="Copied")).to_be_visible()
        assert authed_page.evaluate("() => navigator.clipboard.readText()") == _command(panel)


@pytest.mark.e2e
class TestWaiting:
    def test_waiting_then_connected_then_step_2(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        page.set_viewport_size({"width": 1280, "height": 900})
        api = _open_dialog(page, app_url)
        panel = _panel(page)
        state = panel.get_by_role("status")
        next_btn = page.locator("#addNodeNext")
        expect(state).to_contain_text("Waiting for the node…")
        expect(state).to_contain_text(re.compile(r"The code works once, until \d{1,2}:\d\d"))
        expect(next_btn).to_be_disabled()
        expect(page.locator("#addNodeStepLabel")).to_have_text("Step 1 of 2")
        address = panel.get_by_label("This app is at")
        address.fill(APP)
        save_evidence(page, "ui-add.png")

        api.nodes.append(_linked())
        api.pair_state = _pair_state("connected", node_id="n-pc", name="gaming-pc", gpu="NVIDIA RTX 3060")

        expect(state).to_contain_text("gaming-pc connected", timeout=6000)
        expect(state).to_contain_text("NVIDIA RTX 3060")
        expect(address).to_be_focused()
        expect(page.locator("#node-n-pc")).to_be_visible()
        expect(next_btn).to_be_enabled()
        expect(next_btn).to_have_text("Next: where it sees your media →")
        next_btn.click()

        expect(page.locator("#addNodeStep2")).to_be_visible()
        expect(page.locator("#addNodeStepLabel")).to_have_text("Step 2 of 2")
        expect(page.locator("#addNodeStep2 .nd-map-head h3")).to_have_text("Where gaming-pc sees your media")
        expect(page.locator("#addNodeStep2 .nd-app").first).to_be_focused()
        assert not api.bodies("POST", "/nodes"), "the node is already saved"
        api.suggest_answer = {"path_mappings": [], "media_setup": {"servers": 1, "libraries": 1}}
        page.locator("#addNodeStep2 .nd-app").first.fill("/data")
        page.locator("#addNodeStep2 .nd-node").first.fill("/media")
        page.locator("#addNodeFinish").click()
        expect(page.locator("#addNodeModal")).to_be_hidden()
        assert api.bodies("PUT", "/nodes/n-pc") == [
            {"path_mappings": [{"app_prefix": "/data", "node_prefix": "/media"}], "edit_tag": "n-pc-1"}
        ]

    def test_step_2_of_a_node_with_no_folders_shows_the_suggested_ones(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_dialog(page, app_url)
        api.suggest_answer = {"path_mappings": [{"app_prefix": "/data/tv", "node_prefix": "/media/tv"}]}
        api.nodes.append(_linked())
        api.pair_state = _pair_state("connected", node_id="n-pc", name="gaming-pc")
        expect(page.locator("#addNodeNext")).to_be_enabled(timeout=6000)

        page.locator("#addNodeNext").click()

        expect(page.locator("#addNodeStep2 .nd-node").first).to_have_value("/media/tv")

    def test_it_keeps_asking_until_the_gpus_name_is_there(self, authed_page: Page, app_url: str) -> None:
        authed_page.clock.install()
        api = _open_dialog(authed_page, app_url)
        state = _panel(authed_page).get_by_role("status")
        api.nodes.append(_linked())
        api.pair_state = _pair_state("connected", node_id="n-pc", name="gaming-pc")
        expect(state).to_contain_text("gaming-pc connected", timeout=6000)
        expect(authed_page.locator("#addNodeNext")).to_be_enabled()

        api.pair_state = _pair_state("connected", node_id="n-pc", name="gaming-pc", gpu="NVIDIA RTX 3060")
        expect(state).to_contain_text("NVIDIA RTX 3060", timeout=6000)
        asked = _asks(api)

        _let_polls_pass(authed_page)

        assert _asks(api) == asked

    def test_a_node_removed_meanwhile_says_so(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [_node("n-nuc", "nuc")])
        _open_node(authed_page, "n-nuc")
        pane = _node_tab(authed_page, "settings")
        api.failures["pairing"] = (404, {"error": "This node was removed in another tab."})

        pane.get_by_role("button", name="Let the node connect to this app").click()

        expect(_panel(authed_page, "nodeLinkPanel").get_by_role("status")).to_contain_text(
            "Couldn't make a command: This node was removed in another tab."
        )

    def test_a_node_the_app_already_had_says_so(self, authed_page: Page, app_url: str) -> None:
        api = _open_dialog(authed_page, app_url)
        api.nodes.append(_linked())
        api.pair_state = _pair_state("connected", node_id="n-pc", name="gaming-pc", was_here=True)

        expect(_panel(authed_page).get_by_role("status")).to_contain_text(
            "It was already set up. Its folders and worker groups stay.", timeout=6000
        )

    def test_a_refusal_shows_the_apps_words_and_keeps_waiting(self, authed_page: Page, app_url: str) -> None:
        api = _open_dialog(authed_page, app_url)
        state = _panel(authed_page).get_by_role("status")
        message = "This node is 5.6.1 and the app is 5.7.0. Run 5.7.0 on the node."
        api.pair_state = _pair_state("refused", kind="version", message=message)

        expect(state).to_contain_text(message, timeout=6000)
        expect(state).to_contain_text(re.compile(r"The code still works once, until \d{1,2}:\d\d"))
        expect(authed_page.locator("#addNodeNext")).to_be_disabled()
        api.pair_state = _pair_state("connected", node_id="n-pc", name="gaming-pc")
        expect(state).to_contain_text("gaming-pc connected", timeout=6000)

    def test_text_from_the_app_is_never_markup(self, authed_page: Page, app_url: str) -> None:
        api = _open_dialog(authed_page, app_url)
        state = _panel(authed_page).get_by_role("status")
        api.pair_state = _pair_state("connected", node_id="x", name="<img src=x>", gpu="<b>gpu</b>")

        expect(state).to_contain_text("<img src=x> connected", timeout=6000)
        expect(state).to_contain_text("<b>gpu</b>")
        expect(state.locator("img, b")).to_have_count(0)

    def test_a_code_that_ran_out_is_replaced_by_itself(self, authed_page: Page, app_url: str) -> None:
        api = _open_dialog(authed_page, app_url)
        panel = _panel(authed_page)
        panel.get_by_label("This app is at").fill(APP)
        expect(panel.locator(".np-cmd-text")).to_contain_text("K7QF-29XM")

        api.pair_state = _pair_state("expired")
        expect(panel.locator(".np-cmd-text")).to_contain_text("M3TD-84HW", timeout=6000)
        api.pair_state = _pair_state("waiting")

        expect(panel.get_by_role("status")).to_contain_text(
            "The last code ran out, so the command has a new one.", timeout=6000
        )

    @pytest.mark.parametrize(
        "choice,where", [("Docker, NVIDIA", "docker logs media-preview-node"), ("Mac", "the Terminal window")]
    )
    def test_two_minutes_of_nothing_says_where_to_look(
        self, authed_page: Page, app_url: str, choice: str, where: str
    ) -> None:
        authed_page.clock.install()
        _open_dialog(authed_page, app_url)
        panel = _panel(authed_page)
        _choose(panel, choice)
        state = panel.get_by_role("status")
        expect(state).to_contain_text("Waiting for the node…")

        authed_page.clock.fast_forward("02:05")

        expect(state).to_contain_text(f"Nothing yet. Look at the node's output: {where}", timeout=6000)
        expect(state).to_contain_text("The app keeps waiting.")

    def test_a_code_that_cant_be_made_says_why(self, authed_page: Page, app_url: str) -> None:
        api = _open_nodes(authed_page, app_url, [])
        api.failures["pairing"] = (500, {"error": "the settings can't be written"})
        open_add_worker_node(authed_page)
        state = _panel(authed_page).get_by_role("status")
        expect(state).to_contain_text("Couldn't make a command: the settings can't be written")

        del api.failures["pairing"]
        _panel(authed_page).get_by_role("button", name="Try again").click()

        expect(state).to_contain_text("Waiting for the node…")

    def test_it_asks_only_while_open_and_visible(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        page.clock.install()
        api = _open_dialog(page, app_url)
        state = _panel(page).get_by_role("status")

        def set_hidden(hidden: bool) -> None:
            page.evaluate(
                """(hidden) => {
                    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
                    document.dispatchEvent(new Event('visibilitychange'));
                }""",
                hidden,
            )

        def answered(words: str) -> None:
            # Once the page shows an answer it has also set the timer for its next ask. An answer still on its way when
            # the clock moves sets its timer after that, so the clock moves until the page has asked again.
            api.pair_state = _pair_state("refused", kind="version", message=words)
            for _ in range(5):
                page.clock.run_for(2000)
                if _shows(state, words):
                    return
            expect(state).to_contain_text(words)

        # From here time only passes when the test says so.
        page.clock.pause_at(datetime.now(UTC) + timedelta(seconds=10))
        answered("first answer")
        answered("second answer")
        before = _asks(api)
        page.clock.run_for(1900)
        page.evaluate("0")
        assert _asks(api) == before, "not sooner than every 2 seconds"
        with _asking(page):
            page.clock.run_for(100)
        answered("third answer")

        set_hidden(True)
        before = _asks(api)
        _let_polls_pass(page)
        assert _asks(api) == before

        with _asking(page):
            set_hidden(False)
            page.clock.run_for(100)
        answered("fourth answer")
        page.keyboard.press("Escape")
        expect(page.locator("#addNodeModal")).to_be_hidden()
        closed = _asks(api)
        _let_polls_pass(page)
        assert _asks(api) == closed

    def test_opening_it_again_makes_a_new_code(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        api = _open_dialog(page, app_url)
        expect(_panel(page).get_by_role("status")).to_contain_text("Waiting")
        page.keyboard.press("Escape")
        expect(page.locator("#addNodeModal")).to_be_hidden()

        open_add_worker_node(page)

        _panel(page).get_by_label("This app is at").fill(APP)
        expect(_panel(page).locator(".np-cmd-text")).to_contain_text("M3TD-84HW")
        assert len(api.bodies("POST", "/nodes/pairing")) == 2
        assert not [1 for method, _, _ in api.calls if method == "DELETE"], "closing doesn't cancel a code"

    def test_connect_by_address_shows_todays_fields(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        page.clock.install()
        api = _open_dialog(page, app_url)
        _panel(page).get_by_label("Name").fill("nas")
        expect(page.locator("#addNodeUrl")).to_be_hidden()
        with _asking(page):
            page.clock.run_for(2500)

        page.locator("#addNodeByAddress").click()

        expect(_panel(page)).to_be_hidden()
        expect(page.locator("#addNodeUrl")).to_be_focused()
        expect(page.locator("#addNodeKey")).to_be_visible()
        expect(page.locator("#addNodeName")).to_have_value("nas")
        expect(page.locator("#addNodeConnect")).to_be_visible()
        expect(page.locator("#addNodeCancel")).to_be_visible()
        expect(page.locator("#addNodeNext")).to_be_hidden()
        expect(page.locator("#addNodeByAddress")).to_be_hidden()
        page.evaluate("0")
        before = len(api.calls)
        _let_polls_pass(page)
        assert not [1 for _, path, _ in api.calls[before:] if "/pairing" in path]

    def test_it_works_from_the_keyboard(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        _open_dialog(page, app_url)
        panel = _panel(page)
        expect(panel.get_by_role("radio", name="Docker, NVIDIA")).to_be_focused()
        page.keyboard.press("ArrowRight")
        expect(panel.get_by_role("radio", name="Docker, Intel or AMD")).to_be_checked()
        page.keyboard.press("Tab")
        expect(panel.get_by_label("Name")).to_be_focused()


@pytest.mark.e2e
class TestLinkedNode:
    def test_its_card_says_when_it_last_called_once_it_stops_calling(self, authed_page: Page, app_url: str) -> None:
        offline_reason = "old hasn't called since 21:04. Check that it's on and can reach http://192.168.1.10:8080."
        _open_nodes(
            authed_page,
            app_url,
            [_linked(), _linked("n-off", "old", "offline", reason=offline_reason)],
        )
        card = authed_page.locator("#node-n-pc")
        # Ready says it is connected.
        expect(card.locator(".nd-sub")).not_to_contain_text(re.compile("called|answered", re.I))
        off = authed_page.locator("#node-n-off")
        expect(off.locator(".nd-sub")).to_contain_text(CALLED_BEFORE)
        expect(off).to_contain_text(offline_reason)

    def test_settings_has_new_command_and_no_address_or_key(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        gpu = [{"type": "INTEL", "device": "/dev/dri/renderD128", "name": "UHD 770", "status": "ok"}]
        api = _open_nodes(page, app_url, [_linked(gpus=gpu)])
        modal = _open_node(page, "n-pc")
        expect(page.locator("#nodeModalUrl")).to_have_text("Connected")
        pane = _node_tab(page, "settings")
        expect(pane.locator("#nodeSetUrl")).to_be_hidden()
        expect(pane.locator("#nodeSetKey")).to_be_hidden()
        expect(pane.locator("#nodeConnState")).to_have_text("Connected")
        assert not api.bodies("POST", "/nodes/pairing"), "no code until it is asked for"

        pane.get_by_role("button", name="New command").click()

        panel = _panel(page, "nodeLinkPanel")
        expect(panel.get_by_role("radio", name="Docker, Intel or AMD")).to_be_checked()
        expect(panel.get_by_role("radio", name="Docker, Intel or AMD")).to_be_focused()
        expect(panel.get_by_label("Name")).to_have_count(0)
        panel.get_by_label("This app is at").fill(APP)
        expect(panel.locator(".np-cmd-text")).to_contain_text("NODE_CODE=K7QF-29XM")
        expect(panel.locator(".np-cmd-text")).to_contain_text("--device /dev/dri:/dev/dri")
        expect(panel.get_by_role("status")).to_contain_text("Waiting for gaming-pc…")
        expect(panel.get_by_role("status")).not_to_contain_text("only for")
        assert api.bodies("POST", "/nodes/pairing") == [{"node_id": "n-pc"}]
        expect(modal).to_be_visible()

        page.locator("#nodeSetName").fill("desk")
        page.locator("#nodeSettingsSave").click()
        expect(page.locator("#nodeSettingsResult")).to_have_text("Saved")
        assert api.bodies("PUT", "/nodes/n-pc") == [{"name": "desk", "edit_tag": "n-pc-1"}]
        assert not api.bodies("POST", "/nodes/probe")

    @pytest.mark.parametrize("platform,choice", [("Linux", "Docker"), ("Darwin", "Mac")])
    def test_a_node_by_address_can_be_moved(
        self, authed_page: Page, app_url: str, tmp_path, platform: str, choice: str
    ) -> None:
        page = authed_page
        api = _open_nodes(page, app_url, [_node("n-nuc", "nuc", platform={"os": platform, "arch": "x86_64"})])
        _open_node(page, "n-nuc")
        pane = _node_tab(page, "settings")
        expect(pane.locator("#nodeSetUrl")).to_be_visible()
        expect(pane.get_by_role("button", name="New command")).to_be_hidden()

        pane.get_by_role("button", name="Let the node connect to this app").click()

        panel = _panel(page, "nodeLinkPanel")
        expect(panel.get_by_role("radio", name=choice, exact=True)).to_be_checked()
        expect(panel.get_by_role("radio")).to_have_count(2)
        expect(panel.get_by_label("Media folder")).to_have_count(0)
        panel.get_by_label("This app is at").fill(APP)
        expect(panel.locator(".np-cmd-text")).to_contain_text("K7QF-29XM")
        command = _command(panel)
        _syntax_ok(command)
        if choice == "Docker":
            expect(panel).to_contain_text(
                "Add these two variables to the container's environment, then recreate the container"
            )
            assert command == f"APP_URL={APP}\nNODE_CODE=K7QF-29XM"
        else:
            expect(panel).to_contain_text("Run this on the other machine")
            assert _installer_words(command, tmp_path) == [
                "--version",
                APP_VERSION,
                "--app",
                APP,
                "--code",
                "K7QF-29XM",
            ]
        state = panel.get_by_role("status")
        expect(state).to_contain_text("Waiting for nuc…")
        expect(state).to_contain_text("The code is only for nuc")
        assert api.bodies("POST", "/nodes/pairing") == [{"node_id": "n-nuc"}]
        if choice == "Docker":
            pane.locator("#nodeConnSec").evaluate("(el) => el.scrollIntoView()")
            save_evidence(page, "ui-move.png")

        api.nodes[0].update({"url": "", "connects": "node", "edit_tag": "n-nuc-2", "last_called": None})
        api.pair_state = _pair_state("connected", node_id="n-nuc", name="nuc", was_here=True)

        expect(state).to_contain_text("nuc connected", timeout=6000)
        expect(pane.locator("#nodeSetUrl")).to_be_hidden()
        expect(pane.locator("#nodeSetKey")).to_be_hidden()
        page.locator("#nodeSettingsSave").click()
        expect(page.locator("#nodeSettingsResult")).to_have_text("Saved")
        assert api.bodies("PUT", "/nodes/n-nuc") == [{"name": "nuc", "edit_tag": "n-nuc-2"}]

    @pytest.mark.parametrize("roles", [["plex_db"], ["worker", "plex_db"]])
    def test_a_plex_database_node_has_neither(self, authed_page: Page, app_url: str, roles: list[str]) -> None:
        _open_nodes(authed_page, app_url, [_node("n-db", "plexbox", roles=roles)])
        _open_node(authed_page, "n-db")
        pane = _node_tab(authed_page, "settings")
        expect(pane.locator("#nodeSetUrl")).to_be_visible()
        expect(pane.locator("#nodeConnSec")).to_be_hidden()

    def test_closing_the_node_ends_its_command(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        page.clock.install()
        api = _open_nodes(page, app_url, [_node("n-nuc", "nuc")])
        modal = _open_node(page, "n-nuc")
        _node_tab(page, "settings").get_by_role("button", name="Let the node connect to this app").click()
        expect(_panel(page, "nodeLinkPanel").get_by_role("status")).to_contain_text("Waiting")
        with _asking(page):
            page.clock.run_for(2500)
        page.keyboard.press("Escape")
        expect(modal).to_be_hidden()
        before = len(api.calls)
        _let_polls_pass(page)
        assert not [1 for _, path, _ in api.calls[before:] if "/pairing" in path]
        _open_node(page, "n-nuc")
        pane = _node_tab(page, "settings")
        expect(_panel(page, "nodeLinkPanel")).to_be_empty()
        expect(pane.get_by_role("button", name="Let the node connect to this app")).to_be_visible()


# Anything in a dialog wider than it shows: past the screen's edge, or cut off by its own box.
@pytest.mark.e2e
class TestPhoneWithAWideFont:
    def _phone(self, page: Page) -> None:
        page.set_viewport_size({"width": 390, "height": 844})

    def _wide(self, page: Page) -> None:
        page.add_style_tag(content=WIDE_FONT)
        assert "DejaVu Sans" in page.evaluate("() => getComputedStyle(document.body).fontFamily")

    @pytest.mark.parametrize("choice", ["Docker, NVIDIA", "Mac"])
    def test_add_node_fits(self, authed_page: Page, app_url: str, choice: str) -> None:
        page = authed_page
        self._phone(page)
        api = _open_dialog(page, app_url)
        self._wide(page)
        panel = _panel(page)
        _choose(panel, choice)
        panel.get_by_label("This app is at").fill("https://a-rather-long-host-name.example.com:8443/previews")
        api.pair_state = _pair_state(
            "connected", node_id="n", name="a-very-long-node-name-without-any-space-in-it-at-all", gpu="NVIDIA RTX 3060"
        )
        expect(panel.get_by_role("status")).to_contain_text("connected", timeout=6000)

        assert page.evaluate(OVERFLOW_JS, "#addNodeModal") == []
        if choice != "Mac":
            panel.get_by_role("status").scroll_into_view_if_needed()
            save_evidence(page, "ui-add-phone.png")

    def test_moving_a_node_and_its_card_fit(self, authed_page: Page, app_url: str) -> None:
        page = authed_page
        self._phone(page)
        _open_nodes(page, app_url, [_node("n-nuc", "nuc"), _linked()])
        self._wide(page)
        assert page.evaluate(OVERFLOW_JS, "#nodeList") == []
        _open_node(page, "n-nuc")
        _node_tab(page, "settings").get_by_role("button", name="Let the node connect to this app").click()
        panel = _panel(page, "nodeLinkPanel")
        panel.get_by_label("This app is at").fill(APP)
        expect(panel.get_by_role("status")).to_contain_text("Waiting")
        expect(panel.locator(".np-cmd-text")).to_contain_text("NODE_CODE")
        page.evaluate("() => document.fonts.ready.then(() => true)")

        assert page.evaluate(OVERFLOW_JS, "#nodeModal") == []
