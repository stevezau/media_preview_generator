"""Production analytics gates are exercised through the real Jekyll build."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.docs_toolchain import DOCS_DIR, run_bundle
from tests.test_docs_site import site  # noqa: F401

pytestmark = pytest.mark.tooling


def _check_pages(root: Path, *, analytics_on: bool) -> None:
    html = (root / "index.html").read_text()
    assert ("data-endpoint=" in html) == analytics_on
    assert ('id="docs-analytics-toggle"' in html) == analytics_on
    assert "data-endpoint=" not in (root / "404.html").read_text()
    assert '<meta property="og:image:width" content="1280"' in html
    assert '<meta property="og:image:height" content="640"' in html
    assert '<meta property="og:image:alt"' in html


def test_jekyll_analytics_gates_and_social_image_metadata(tmp_path: Path, site: Path) -> None:  # noqa: F811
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
    _check_pages(site, analytics_on=True)
    for case in cases:
        _check_pages(Path(case["out"]), analytics_on=False)
    # No analytics script can accidentally be imported into the private Flask app.
    templates = DOCS_DIR.parent / "media_preview_generator/web/templates"
    assert not any("goatcounter" in p.read_text() or "analytics.js" in p.read_text() for p in templates.rglob("*.html"))
