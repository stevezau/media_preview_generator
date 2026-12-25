"""Old page addresses carry any query to the new page, including keys url_for would read as its own arguments."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = True


@pytest.mark.parametrize(
    ("old", "path", "anchor", "added"),
    [
        ("/webhooks", "/automation", "webhooks", {}),
        ("/schedules", "/automation", "schedules", {"tab": ["schedules"]}),
        ("/bif-viewer", "/inspector", "", {}),
    ],
)
@pytest.mark.parametrize("key", ["_anchor", "endpoint", "_method", "_external", "_scheme"])
def test_a_reserved_query_key_is_carried_as_an_ordinary_one(client, old, path, anchor, added, key):
    get_settings_manager().set("setup_complete", True)
    with client.session_transaction() as sess:
        sess["authenticated"] = True

    response = client.get(f"{old}?{key}=1")

    assert response.status_code == 302
    target = urlsplit(response.headers["Location"])
    assert (target.scheme, target.netloc, target.path, target.fragment) == ("", "", path, anchor)
    assert parse_qs(target.query) == {key: ["1"], **added}
