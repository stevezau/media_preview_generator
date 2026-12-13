"""The Settings page carries one hidden line per feature for older results (results versions, Task 9)."""

import re

import pytest

from media_preview_generator.web.settings_manager import get_settings_manager

FEATURES = ("previews", "chapter_thumbnails", "intro_credits", "loudness")


@pytest.fixture
def page(client):
    get_settings_manager().set("setup_complete", True)
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    response = client.get("/settings")
    assert response.status_code == 200
    return response.get_data(as_text=True)


@pytest.mark.parametrize("feature", FEATURES)
def test_settings_has_one_hidden_container_per_feature(page, feature):
    pattern = rf'<div class="results-version-line[^"]*" data-feature="{feature}" hidden></div>'

    assert len(re.findall(pattern, page)) == 1


def test_settings_loads_the_script_once(page):
    assert page.count("js/results_versions.js") == 1
