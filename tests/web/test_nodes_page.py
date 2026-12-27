"""Smoke test for the /nodes HTML page and its place in the navbar."""

from __future__ import annotations

import re

from media_preview_generator.nodes.server.plex_db import AGENT_VERSION

SHARED_FLASK_APP = "signed_in"


class TestNodesPage:
    def test_unauthenticated_redirects_to_login(self, client):
        response = client.get("/nodes", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.headers.get("Location", "")

    def test_authenticated_renders_the_page_and_its_dialogs(self, authenticated_client):
        response = authenticated_client.get("/nodes")
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert "<title>Nodes - Media Preview Generator</title>" in body
        for landmark in (
            'id="nodeList"',
            'id="nodesCheckNow"',
            'id="nodesAddBtn"',
            'id="addNodeModal"',
            'id="addNodePair"',
            'id="addNodeByAddress"',
            'id="nodeLinkPanel"',
            "js/node_command.js",
            "js/node_pairing.js",
            "js/plex_db_node.js",
            f'data-version="{AGENT_VERSION}"',
            'id="addNodeUrl"',
            'placeholder="http://host.lan:9494"',
            'id="nodeModal"',
            'data-bs-target="#node-tab-health"',
            'data-bs-target="#node-tab-log"',
            "js/nodes.js",
            "css/pages/nodes.css",
        ):
            assert landmark in body, landmark
        # The key field never shows what was typed.
        assert 'type="password" class="form-control" id="addNodeKey"' in body

    def test_settings_menu_links_to_the_page_and_marks_it_current(self, authenticated_client):
        body = authenticated_client.get("/nodes").get_data(as_text=True)
        assert (
            'href="/nodes" aria-label="Nodes: other machines that lend this app their GPU, CPU or Plex database"'
            in (body.replace(' aria-current="page"', "").replace(" active", ""))
        )
        assert 'class="dropdown-item active" href="/nodes"' in body
        settings_toggle = body.split('id="navSettingsDropdown"')[0].rsplit("<a ", 1)[1]
        assert "active" in settings_toggle

    def test_the_navbar_settings_list_and_the_sidebar_name_and_group_the_sections_alike(self, authenticated_client):
        body = authenticated_client.get("/settings").get_data(as_text=True)
        menu = body.split('id="navSettingsMenu"', 1)[1].split("</ul>", 1)[0]
        sidebar = body.split('id="settings-sidebar"', 1)[1].split("</nav>", 1)[0]

        menu_groups = re.findall(r'class="dropdown-header">([^<]+)<', menu)
        assert menu_groups == re.findall(r'class="settings-nav-group">([^<]+)<', sidebar)
        menu_names = re.findall(r"<b>([^<]+)</b>", menu)
        assert menu_names == [name.strip() for name in re.findall(r"</i>([^<]+)", sidebar)]
        assert "Processing options" in menu_names

    def test_other_pages_do_not_mark_nodes_current(self, authenticated_client):
        body = authenticated_client.get("/servers").get_data(as_text=True)
        assert 'href="/nodes"' in body
        assert 'class="dropdown-item active" href="/nodes"' not in body
