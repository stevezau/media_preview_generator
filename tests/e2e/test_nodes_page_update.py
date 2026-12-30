"""E2E: updating a node from its card, by the node itself or with a command."""

from __future__ import annotations

import pytest
from playwright.sync_api import Locator, Page, expect

from media_preview_generator.nodes.server.plex_db import AGENT_VERSION
from tests.e2e._nodes_page import (
    APP_COMMIT,
    APP_VERSION,
    OVERFLOW_JS,
    NodesApi,
    _card_button,
    _choose,
    _command,
    _node,
    _node_tab,
    _open_node,
    _open_nodes,
    _syntax_ok,
    _words,
)

from ._helpers import expect_modal_shown, watch_modal_shown
from ._mocks import save_evidence

MAC_RAW = "https://raw.githubusercontent.com/stevezau/media_preview_generator"
MAC_FILES = "{install-worker.sh,uninstall-worker.sh,_common.sh,micromamba.pins,worker-env.lock}"
RELEASES = "https://github.com/stevezau/media_preview_generator/releases/download"
APP_IMAGE = f"stevezzau/media_preview_generator:{APP_VERSION}"
DEV_IMAGE = "stevezzau/media_preview_generator:dev"
DB_IMAGE = f"ghcr.io/stevezau/plex-marker-agent:{AGENT_VERSION}"
NAMES_APP = f"If the file names a version, change it to {APP_VERSION} first."
NAMES_DB = f"If the file names a version, change it to {AGENT_VERSION} first."
USE_DEV = "Set the image tag in that file to dev first."
KEPT = "Its name, folders and worker groups stay."
NO_MAC = "The Mac installer needs a released version or a published dev build. This app runs neither."
# Longer than one poll of the window (3 s) on a busy machine.
POLL_WAIT_MS = 15000


def _old(node_id: str = "n-mac", name: str = "Mac", os: str = "Darwin", **overrides) -> dict:
    fields = {"platform": {"os": os, "arch": "arm64"}, "url": "", "connects": "node", "update": None, **overrides}
    return _node(node_id, name, "update_needed", reason=f"Runs 5.1.0. This app runs {APP_VERSION}.", **fields)


def _self_updating(state: str = "", message: str = "", **overrides) -> dict:
    return _old(update={"state": state, "version": APP_VERSION if state else "", "message": message}, **overrides)


def _open_update(page: Page, node_id: str = "n-mac") -> Locator:
    watch_modal_shown(page, "nodeUpdateModal")
    _card_button(page, node_id, "update").click()
    expect_modal_shown(page, "nodeUpdateModal")
    return page.locator("#nodeUpdateModal")


def _show(page: Page, app_url: str, node: dict, **app_fields) -> tuple[NodesApi, Locator]:
    api = NodesApi(page, [node])
    api.app_fields.update(app_fields)
    page.goto(f"{app_url}/nodes")
    return api, _open_update(page, node["id"])


def _status(window: Locator) -> Locator:
    return window.get_by_role("status")


def _mac_command(*options: str, ref: str = APP_VERSION) -> str:
    install = " ".join(["./install-worker.sh", "--version", APP_VERSION, *options])
    return "\n".join(
        [
            "mkdir -p ~/mpg-node && cd ~/mpg-node &&",
            f'  curl -fsSLO --fail-early "{MAC_RAW}/{ref}/nodes/macos/{MAC_FILES}" &&',
            "  chmod +x *.sh &&",
            f"  {install}",
        ]
    )


@pytest.mark.e2e
class TestCard:
    def test_update_replaces_fix_unless_the_app_is_the_older_side(self, authed_page: Page, app_url: str) -> None:
        ahead = _old("n-new", "newer", cause="app_behind")
        _open_nodes(authed_page, app_url, [_old(), ahead])

        behind = authed_page.locator("#node-n-mac .nd-problem")
        expect(behind.get_by_role("button")).to_have_text("Update")
        expect(behind.get_by_role("button", name="Update Mac")).to_be_visible()
        other = authed_page.locator("#node-n-new .nd-problem")
        expect(other.get_by_role("button")).to_have_text("Fix")
        save_evidence(authed_page.locator("#node-n-mac"), "update-card.png")

    def test_setup_healths_update_opens_the_window_over_the_node(self, authed_page: Page, app_url: str) -> None:
        check = {
            "id": "node_version",
            "label": "The node needs an update",
            "ok": False,
            "severity": "critical",
            "fix_where": "node",
            "fix_tab": "update",
            "fix_label": "Update",
        }
        api = _open_nodes(authed_page, app_url, [_old()])
        api.health_answer = {"overall_ok": False, "sections": [{"id": "c", "title": "Connection", "checks": [check]}]}
        _open_node(authed_page, "n-mac")
        pane = _node_tab(authed_page, "health")
        expect(pane).not_to_contain_text("Fix on the node")

        watch_modal_shown(authed_page, "nodeUpdateModal")
        button = pane.get_by_role("button", name="Update", exact=True)
        button.click()
        expect_modal_shown(authed_page, "nodeUpdateModal")
        authed_page.keyboard.press("Escape")

        expect(authed_page.locator("#nodeUpdateModal")).to_be_hidden()
        expect(authed_page.locator("#nodeModal")).to_be_visible()
        expect(button).to_be_focused()


@pytest.mark.e2e
class TestMacCommand:
    def test_one_command_with_no_code_and_a_line_that_waits(self, authed_page: Page, app_url: str) -> None:
        api, window = _show(authed_page, app_url, _old())

        expect(window.locator("#nodeUpdateTitle")).to_have_text("Update Mac")
        expect(window.locator(".np-cmd-head span")).to_have_text("Paste this into Terminal on that Mac.")
        assert _command(window) == _mac_command()
        _syntax_ok(_command(window))
        expect(window).to_contain_text(KEPT)
        expect(_status(window)).to_have_text(f"Waiting for Mac to come back on {APP_VERSION}…")
        expect(window.get_by_role("button", name="Update now")).to_have_count(0)
        expect(window.locator(".np-kind")).to_have_count(0)
        expect(window.get_by_role("button", name="Copy")).to_be_focused()
        assert not api.bodies("POST", "/nodes/pairing")
        save_evidence(window.locator(".modal-content"), "update-mac-command.png")

    def test_the_port_is_left_to_the_installer(self, authed_page: Page, app_url: str) -> None:
        # The address may be a proxy's; the installer keeps the port the node listens on.
        _, window = _show(authed_page, app_url, _old(connects="address", url="http://mac.lan:9500"))

        assert _command(window) == _mac_command()
        expect(window).to_contain_text("Add --no-icon to the end of the command if you installed the node with it.")

    def test_a_dev_build_is_named_by_its_commit(self, authed_page: Page, app_url: str) -> None:
        _, window = _show(authed_page, app_url, _old(), app_released=False)

        assert _command(window) == _mac_command("--commit", APP_COMMIT, ref=APP_COMMIT)

    def test_an_unpublished_build_has_no_command(self, authed_page: Page, app_url: str) -> None:
        _, window = _show(authed_page, app_url, _old(), app_released=False, app_commit="")

        expect(window).to_contain_text(NO_MAC)
        expect(window.locator(".np-cmd")).to_be_hidden()
        expect(_status(window)).to_have_text("")


@pytest.mark.e2e
class TestDocker:
    @pytest.mark.parametrize(
        "released,roles,image,name,change",
        [
            (True, ["worker"], APP_IMAGE, "media-preview-node", NAMES_APP),
            (True, ["worker", "plex_db"], APP_IMAGE, "media-preview-node", NAMES_APP),
            (False, ["worker"], DEV_IMAGE, "media-preview-node", USE_DEV),
            (True, ["plex_db"], DB_IMAGE, "plex-marker-agent", NAMES_DB),
            (False, ["plex_db"], DB_IMAGE, "plex-marker-agent", NAMES_DB),
        ],
    )
    def test_each_way_of_installing_has_its_steps(
        self, authed_page: Page, app_url: str, tmp_path, released, roles, image, name, change
    ) -> None:
        worker = "worker" in roles
        version = APP_VERSION if worker else AGENT_VERSION
        _, window = _show(authed_page, app_url, _old("n-box", "box", "Linux", roles=roles), app_released=released)

        expect(window.get_by_role("radio", name="Compose")).to_be_checked()
        assert _command(window) == "docker compose pull && docker compose up -d"
        expect(window).to_contain_text(change)
        expect(window.get_by_text(KEPT)).to_have_count(1 if worker else 0)
        expect(_status(window)).to_have_text(f"Waiting for box to come back on {version}…")
        if worker and released:
            save_evidence(window.locator(".modal-content"), "update-docker-compose.png")

        _choose(window, "docker run")
        docker = 'docker() { printf "%s\\0" "$@"; }\n'
        assert _words(docker + _command(window), tmp_path) == ["pull", image, "stop", name, "rm", name]
        expect(window).to_contain_text(
            f"Then run your docker run command with {image}. The node's settings stay in its /config volume."
        )

        _choose(window, "Unraid")
        expect(window).to_contain_text("Update the node's container on the Docker tab.")
        pinned = "names a version" if image != DEV_IMAGE else f"isn't {DEV_IMAGE}"
        expect(window).to_contain_text(
            f"If its Repository {pinned}, edit the container, set Repository to {image} and click Apply."
        )
        expect(window.locator(".np-cmd")).to_be_hidden()


@pytest.mark.e2e
class TestUnknownSystem:
    """A node on another protocol says nothing about its machine."""

    @pytest.mark.parametrize(
        "roles,choices", [(["worker"], ["Docker", "Mac"]), (["plex_db"], ["Docker", "Mac", "Windows"])]
    )
    def test_no_steps_until_the_person_says_how_it_runs(
        self, authed_page: Page, app_url: str, roles: list[str], choices: list[str]
    ) -> None:
        _, window = _show(authed_page, app_url, _old("n-box", "box", roles=roles, platform={}))

        picker = window.get_by_role("radiogroup", name="Runs on")
        expect(picker.locator("label")).to_have_text(choices)
        expect(picker.locator("input:checked")).to_have_count(0)
        expect(picker.get_by_role("radio", name="Docker")).to_be_focused()
        expect(window.locator(".np-cmd")).to_be_hidden()
        expect(window.get_by_role("radiogroup", name="Installed with")).to_be_hidden()

        picker.get_by_text("Docker", exact=True).click()
        assert _command(window) == "docker compose pull && docker compose up -d"
        _choose(window, "docker run")
        name = "media-preview-node" if roles == ["worker"] else "plex-marker-agent"
        assert f"docker stop {name} " in _command(window)

        _choose(window, "Mac")
        expect(window.get_by_role("radiogroup", name="Installed with")).to_be_hidden()
        if roles == ["worker"]:
            assert _command(window) == _mac_command()
        else:
            assert f"{RELEASES}/marker-agent-v{AGENT_VERSION}/PlexDbNode-macos.tar.gz" in _command(window)
            _choose(window, "Windows")
            assert f"{RELEASES}/marker-agent-v{AGENT_VERSION}/PlexDbNode-windows.zip" in _command(window)


@pytest.mark.e2e
class TestPlexDatabaseNode:
    @pytest.mark.parametrize(
        "url,flag", [("http://pc.lan:9494", ""), ("http://pc.lan:9500", " -Port 9500"), ("https://pc.example:8443", "")]
    )
    def test_windows_downloads_and_installs_without_a_key(
        self, authed_page: Page, app_url: str, url: str, flag: str
    ) -> None:
        node = _old("n-pc", "pc", "Windows", roles=["plex_db"], connects="address", url=url)
        _, window = _show(authed_page, app_url, node)

        command = _command(window)
        assert f"{RELEASES}/marker-agent-v{AGENT_VERSION}/PlexDbNode-windows.zip" in command
        assert f'powershell -ExecutionPolicy Bypass -File "$node\\install.ps1"{flag}\n}}' in command
        assert "NODE_KEY" not in command and "AddFirewallRule" not in command
        named = "" if flag else "-Port, "
        expect(window).to_contain_text(
            f"Add {named}-AtStartup, -PlexConfigDir or -NoIcon if you installed it with them."
        )
        expect(window.locator(".np-kind")).to_have_count(0)
        expect(_status(window)).to_have_text(f"Waiting for pc to come back on {AGENT_VERSION}…")
        save_evidence(window.locator(".modal-content"), "update-windows.png")

    @pytest.mark.parametrize(
        "url,flag", [("http://m.lan:9494", ""), ("http://m.lan:9500", " --port 9500"), ("https://m.example:8443", "")]
    )
    def test_mac_downloads_and_installs_without_a_key(
        self, authed_page: Page, app_url: str, url: str, flag: str
    ) -> None:
        _, window = _show(authed_page, app_url, _old(roles=["plex_db"], connects="address", url=url))

        command = _command(window)
        _syntax_ok(command)
        assert command.splitlines()[-1] == f"  ./PlexDbNode-macos/install.sh --allow-firewall{flag}"
        assert f"{RELEASES}/marker-agent-v{AGENT_VERSION}/PlexDbNode-macos.tar.gz" in command
        assert "NODE_KEY" not in command
        named = "" if flag else "--port, "
        expect(window).to_contain_text(f"Add {named}--no-icon or --plex-config-dir if you installed it with them.")


@pytest.mark.e2e
class TestUpdateNow:
    def test_it_shows_each_step_and_then_that_the_node_is_up_to_date(self, authed_page: Page, app_url: str) -> None:
        api, window = _show(authed_page, app_url, _self_updating())
        button = window.get_by_role("button", name="Update now")
        expect(button).to_be_focused()
        expect(window).to_contain_text("macOS may ask on that Mac to let Python reach your network. Click Allow there.")
        expect(window.locator("details")).not_to_have_attribute("open", "")
        expect(window.locator(".np-cmd")).to_be_hidden()
        expect(_status(window)).to_have_text("")
        save_evidence(window.locator(".modal-content"), "update-mac-now.png")

        button.click()

        status = _status(window)
        expect(status).to_have_text("Waiting for the files on it to finish…")
        assert api.bodies("POST", "/nodes/n-mac/update") == [None]
        expect(button).to_be_hidden()
        expect(window.locator("details")).to_be_hidden()
        node = api.nodes[0]
        node["update"] = {"state": "downloading", "version": APP_VERSION, "message": ""}
        expect(status).to_have_text(f"Downloading version {APP_VERSION}…", timeout=POLL_WAIT_MS)
        node["update"] = {"state": "installing", "version": APP_VERSION, "message": ""}
        expect(status).to_have_text("Installing. The node stops for a short time…", timeout=POLL_WAIT_MS)
        node.update(state="offline", update=None)
        expect(status).to_have_text(f"Waiting for Mac to come back on {APP_VERSION}…", timeout=POLL_WAIT_MS)
        expect(button).to_be_hidden()
        node.update(state="ready", version=APP_VERSION, update={"state": "", "version": "", "message": ""})
        expect(status).to_have_text("Mac is up to date", timeout=POLL_WAIT_MS)
        expect(button).to_be_hidden()
        expect(window.locator(".np-cmd")).to_be_hidden()
        # The card behind follows.
        expect(authed_page.locator("#node-n-mac .nd-status .pill").first).to_have_text("✓ Ready")

    def test_the_command_is_one_click_away(self, authed_page: Page, app_url: str) -> None:
        _, window = _show(authed_page, app_url, _self_updating())

        window.get_by_text("Update with a command instead").click()

        expect(window.locator(".np-cmd-text")).to_be_visible()
        assert _command(window) == _mac_command()
        expect(_status(window)).to_have_text(f"Waiting for Mac to come back on {APP_VERSION}…")

    def test_a_failure_says_why_and_offers_both_ways_again(self, authed_page: Page, app_url: str) -> None:
        reason = "The download stopped. Its log is /tmp/install.log."
        api, window = _show(authed_page, app_url, _self_updating("failed", reason))

        expect(_status(window).locator(".np-title")).to_have_text("Couldn't update Mac")
        expect(_status(window).locator(".sm-hint")).to_have_text(reason)
        expect(window.locator(".np-cmd-text")).to_be_visible()
        assert _command(window) == _mac_command()
        # Why it failed comes before the ways to try again.
        button_top = window.get_by_role("button", name="Try again").bounding_box()["y"]
        assert _status(window).bounding_box()["y"] < button_top
        save_evidence(window.locator(".modal-content"), "update-mac-failed.png")

        window.get_by_role("button", name="Try again").click()

        expect(_status(window)).to_have_text("Waiting for the files on it to finish…")
        assert len(api.bodies("POST", "/nodes/n-mac/update")) == 1

    def test_a_refusal_gives_way_to_the_update_that_runs_after_all(self, authed_page: Page, app_url: str) -> None:
        api, window = _show(authed_page, app_url, _self_updating())
        api.failures["update"] = (409, {"error": "Mac didn't start the update: This node is already updating."})
        window.get_by_role("button", name="Update now").click()
        expect(_status(window)).to_contain_text("Mac didn't start the update: This node is already updating.")

        api.nodes[0]["update"] = {"state": "downloading", "version": APP_VERSION, "message": ""}

        expect(_status(window)).to_have_text(f"Downloading version {APP_VERSION}…", timeout=POLL_WAIT_MS)
        expect(window.get_by_role("button", name="Try again")).to_be_hidden()

    def test_a_build_the_app_cant_name_gives_the_command_alone(self, authed_page: Page, app_url: str) -> None:
        _, window = _show(authed_page, app_url, _self_updating(), app_commit="")

        assert _command(window) == _mac_command()
        expect(window.get_by_role("button", name="Update now")).to_be_hidden()

    def test_a_failure_of_an_older_update_is_not_this_ones(self, authed_page: Page, app_url: str) -> None:
        node = _self_updating("failed", "The download stopped.")
        node["update"]["version"] = "5.0.9"
        _, window = _show(authed_page, app_url, node)

        expect(window.get_by_role("button", name="Update now")).to_be_visible()
        expect(_status(window)).to_have_text("")
        expect(window.locator(".np-cmd")).to_be_hidden()

    @pytest.mark.parametrize(
        "state,words",
        [
            ("waiting", "Waiting for the files on it to finish…"),
            ("installing", "Installing. The node stops for a short time…"),
        ],
    )
    def test_a_node_that_says_it_is_updating_is_left_to_it(
        self, authed_page: Page, app_url: str, state: str, words: str
    ) -> None:
        authed_page.clock.install()
        _, window = _show(authed_page, app_url, _self_updating(state))

        for _ in range(3):
            authed_page.clock.fast_forward("05:00")
            authed_page.clock.run_for(4000)

        expect(_status(window)).to_have_text(words)
        expect(window.locator("details")).to_be_hidden()

    def test_a_node_that_stays_away_gets_the_command_too(self, authed_page: Page, app_url: str) -> None:
        authed_page.clock.install()
        api, window = _show(authed_page, app_url, _self_updating("installing"))
        api.nodes[0].update(state="offline", update=None)
        authed_page.clock.run_for(4000)
        expect(_status(window)).to_have_text(f"Waiting for Mac to come back on {APP_VERSION}…")
        expect(window.locator("details")).to_be_hidden()

        authed_page.clock.fast_forward("10:00")
        authed_page.clock.run_for(4000)

        expect(_status(window)).to_contain_text(f"Mac isn't back on {APP_VERSION} yet")
        expect(window.locator(".np-cmd-text")).to_be_visible()
        assert _command(window) == _mac_command()
        expect(window.get_by_role("button", name="Update now")).to_be_hidden()
        expect(_status(window)).to_contain_text("If it stays away, run the command below on that Mac.")

    def test_a_refusal_from_the_app_is_shown(self, authed_page: Page, app_url: str) -> None:
        api, window = _show(authed_page, app_url, _self_updating())
        api.failures["update"] = (502, {"error": "Mac didn't answer."})

        window.get_by_role("button", name="Update now").click()

        expect(_status(window).locator(".np-title")).to_have_text("Couldn't update Mac")
        expect(_status(window).locator(".sm-hint")).to_have_text("Mac didn't answer.")
        expect(window.get_by_role("button", name="Try again")).to_be_visible()

    def test_reopening_it_while_the_node_updates_shows_it_running(self, authed_page: Page, app_url: str) -> None:
        api, window = _show(authed_page, app_url, _self_updating("downloading"))

        expect(_status(window)).to_have_text(f"Downloading version {APP_VERSION}…")
        expect(window.get_by_role("button", name="Update now")).to_be_hidden()
        expect(window.locator("details")).to_be_hidden()
        assert not api.bodies("POST", "/nodes/n-mac/update")


@pytest.mark.e2e
class TestWindow:
    def test_escape_gives_focus_back_to_the_cards_button(self, authed_page: Page, app_url: str) -> None:
        _show(authed_page, app_url, _old())

        authed_page.keyboard.press("Escape")

        expect(authed_page.locator("#nodeUpdateModal")).to_be_hidden()
        expect(_card_button(authed_page, "n-mac", "update")).to_be_focused()

    def test_copy_puts_the_command_on_the_clipboard(self, authed_page: Page, app_url: str) -> None:
        authed_page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        _, window = _show(authed_page, app_url, _old())

        window.get_by_role("button", name="Copy").click()

        expect(authed_page.locator("#toastNotification")).to_contain_text("The command is on your clipboard.")
        assert authed_page.evaluate("navigator.clipboard.readText()") == _mac_command()

    def test_a_node_removed_elsewhere_closes_it(self, authed_page: Page, app_url: str) -> None:
        api, window = _show(authed_page, app_url, _old())

        api.nodes.clear()

        expect(window).to_be_hidden(timeout=POLL_WAIT_MS)
        expect(authed_page.locator("#toastNotification")).to_contain_text("Mac was removed in another tab.")

    def test_a_closed_window_stops_asking(self, authed_page: Page, app_url: str) -> None:
        authed_page.clock.install()
        api, window = _show(authed_page, app_url, _old())
        authed_page.clock.run_for(1000)
        window.locator(".btn-close").click()
        authed_page.clock.run_for(1000)
        expect(window).to_be_hidden()

        api.calls.clear()
        authed_page.clock.run_for(9000)
        authed_page.evaluate("0")

        assert not api.bodies("POST", "/nodes/n-mac/check")

    @pytest.mark.parametrize("theme", ["light", "dark"])
    def test_it_fits_a_phone(self, authed_page: Page, app_url: str, theme: str) -> None:
        authed_page.set_viewport_size({"width": 390, "height": 844})
        authed_page.add_init_script(f"localStorage.setItem('theme', '{theme}')")
        _, window = _show(authed_page, app_url, _self_updating("failed", "The download stopped."))

        expect(window.locator(".np-cmd-text")).to_be_visible()
        assert authed_page.evaluate(OVERFLOW_JS, "#nodeUpdateModal") == []
        save_evidence(authed_page, f"update-phone-{theme}.png")
