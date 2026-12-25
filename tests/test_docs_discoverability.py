"""Production analytics gates are exercised through the real Jekyll build."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.docs_toolchain import DOCS_DIR, run_bundle
from tests.test_docs_site import site  # noqa: F401

pytestmark = [pytest.mark.tooling, pytest.mark.docs]


def _analytics_state(root: Path) -> dict[str, bool]:
    html = (root / "index.html").read_text()
    return {
        "endpoint": "data-endpoint=" in html,
        "toggle": 'id="docs-analytics-toggle"' in html,
        "endpoint_on_404": "data-endpoint=" in (root / "404.html").read_text(),
    }


def test_jekyll_analytics_gates(tmp_path: Path, site: Path) -> None:  # noqa: F811
    # The session build (production, the site's own endpoint and URL) is the "analytics on" case; the builds here
    # each switch one gate off.
    code = """require 'jekyll'; require 'json'
      cases = JSON.parse(ARGV[0])
      cases.each do |c|
        ENV['JEKYLL_ENV'] = c['environment']
        config = Jekyll.configuration({'source'=>Dir.pwd, 'destination'=>c['out'], 'disable_disk_cache'=>true,
          'url'=>c['url'], 'goatcounter_endpoint'=>c['endpoint']})
        Jekyll::Site.new(config).process
      end"""
    endpoint = "https://mpg-test.goatcounter.com/count"
    cases = [
        {"name": "disabled", "environment": "production", "endpoint": "", "url": "https://mediapreviewgenerator.dev"},
        {
            "name": "development",
            "environment": "development",
            "endpoint": endpoint,
            "url": "https://mediapreviewgenerator.dev",
        },
        {"name": "preview", "environment": "production", "endpoint": endpoint, "url": "https://preview.example.com"},
    ]
    for case in cases:
        case["out"] = str(tmp_path / case["name"])
    result = run_bundle(["ruby", "-e", code, json.dumps(cases)], out_dir=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    states = {case["name"]: _analytics_state(Path(case["out"])) for case in cases}
    states["session"] = _analytics_state(site)

    off = {"endpoint": False, "toggle": False, "endpoint_on_404": False}
    on = {"endpoint": True, "toggle": True, "endpoint_on_404": False}
    assert states == {"disabled": off, "development": off, "preview": off, "session": on}


def test_the_app_templates_carry_no_analytics() -> None:
    templates = DOCS_DIR.parent / "media_preview_generator/web/templates"
    sources = {path.name: path.read_text() for path in templates.rglob("*.html")}
    assert sources
    assert [name for name, text in sources.items() if "goatcounter" in text or "analytics.js" in text] == []
