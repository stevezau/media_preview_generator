"""The Settings page carries one hidden line per feature for older results (results versions, Task 9)."""

import re
from pathlib import Path

import pytest

from media_preview_generator.web.settings_manager import get_settings_manager

FEATURES = ("previews", "chapter_thumbnails", "intro_credits", "loudness")
JS = (
    Path(__file__).resolve().parent.parent / "media_preview_generator" / "web" / "static" / "js" / "results_versions.js"
)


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


def test_script_uses_the_endpoint_the_redo_button_and_the_failure_toast():
    source = JS.read_text()

    assert "/api/results-versions" in source
    assert "'resultsRedo-' + row.key" in source
    assert "btn btn-sm btn-outline-secondary" in source
    assert "showFailure('start the redo', err)" in source
    assert "innerHTML" not in source
