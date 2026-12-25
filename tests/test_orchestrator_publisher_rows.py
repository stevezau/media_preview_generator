"""The job's per-server publisher rows: one builder for both stages, and how a retry chain's attempts merge."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from media_preview_generator.jobs.orchestrator import (
    _publisher_rows_from_result,
    merge_chain_publishers_best_per_path,
)
from media_preview_generator.servers.base import ServerType


def _attempt(status: str) -> dict:
    return {"file": "/m/a.mkv", "servers": [{"id": "s1", "name": "S", "type": "plex", "status": status}]}


@pytest.mark.parametrize(
    ("statuses", "shown"),
    [
        (["published_pending_registration", "failed"], "failed"),
        (["skipped_not_indexed", "failed"], "failed"),
        (["skipped_not_in_library", "failed"], "failed"),
        (["skipped_not_indexed", "skipped_not_indexed", "failed"], "failed"),
        (["published_pending_registration", "skipped_output_exists"], "skipped_output_exists"),
        (["skipped_not_indexed", "skipped_not_indexed"], "skipped_not_indexed"),
        (["failed", "skipped_not_indexed"], "skipped_not_indexed"),
        (["published", "skipped_output_exists"], "published"),
    ],
)
def test_a_pending_status_gives_way_to_a_later_final_one(statuses, shown):
    merged = merge_chain_publishers_best_per_path([_attempt(status) for status in statuses])

    assert merged[0]["counts"] == {shown: 1}


@pytest.mark.parametrize(("server_type", "shown"), [(ServerType.EMBY, "emby"), (None, "")])
def test_a_rows_server_type_comes_from_the_registry(server_type, shown):
    server = SimpleNamespace(type=server_type) if server_type else None
    registry = SimpleNamespace(get_config=lambda server_id: server)
    publisher = SimpleNamespace(
        server_id="s1", server_name="S", adapter_name="a", status="published", message=None, output_paths=[]
    )

    rows = _publisher_rows_from_result(SimpleNamespace(publishers=[publisher]), "/m/a.mkv", registry)

    assert rows[0]["server_type"] == shown
    assert rows[0]["canonical_path"] == "/m/a.mkv"
    assert rows[0]["frame_source"] == "extracted"
