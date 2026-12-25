"""What a route logs on an unexpected error, which servers a marker save asks, and testing hand-written node rows."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers.models import MarkerType
from media_preview_generator.markers.publishers import emby
from media_preview_generator.web.routes import api_markers, api_nodes
from media_preview_generator.web.routes._helpers import log_failure
from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = "signed_in"

AUTH = {"Authorization": "Bearer test-token-12345678"}
SECRET = "SECRET-1234"


@pytest.fixture
def client(shared_flask_app):
    return shared_flask_app.test_client()


class TestLogFailure:
    def test_holds_type_message_and_traceback_without_the_token(self, loguru_caplog):
        def broken_lookup():
            raise KeyError(f"token={SECRET}")

        try:
            broken_lookup()
        except KeyError as exc:
            log_failure("WARNING", "Season view data failed", exc)

        assert "Season view data failed: KeyError" in loguru_caplog.text
        assert "Traceback" in loguru_caplog.text and "broken_lookup" in loguru_caplog.text
        assert SECRET not in loguru_caplog.text


def _publish_row(server_type: str, status: str) -> dict:
    return {"server_id": "s1", "server_name": "S", "server_type": server_type, "status": status, "message": ""}


def _marker(kind: MarkerType) -> MagicMock:
    return MagicMock(type=kind, start_ms=1_000, end_ms=2_000)


class TestEmbyIsAskedOnlyForANote:
    @pytest.mark.parametrize(
        ("status", "kind", "asked"),
        [
            ("markers_written", MarkerType.CREDITS, True),
            ("markers_written", MarkerType.INTRO, False),
            ("markers_skipped", MarkerType.CREDITS, False),
        ],
        ids=["took-credits", "took-an-intro-only", "intro-and-credits-off"],
    )
    def test_the_server_is_asked_what_it_keeps_only_then(self, monkeypatch, status, kind, asked):
        supported = MagicMock(return_value=True)
        monkeypatch.setattr(emby, "native_credits_supported", supported)

        api_markers._editor_server_row(
            _publish_row("emby", status),
            saved=[_marker(kind)],
            duration_ms=60_000,
            enabled_ids=set(),
            registry=MagicMock(),
        )

        assert supported.called is asked

    def test_a_server_no_client_could_be_built_for_is_not_asked(self, monkeypatch):
        supported = MagicMock(return_value=True)
        monkeypatch.setattr(emby, "native_credits_supported", supported)
        registry = MagicMock()
        registry.get.return_value = None

        api_markers._editor_server_row(
            _publish_row("emby", "published"),
            saved=[_marker(MarkerType.CREDITS)],
            duration_ms=60_000,
            enabled_ids=set(),
            registry=registry,
        )

        supported.assert_not_called()


class TestNodeAccessWithHandWrittenRows:
    def test_an_incomplete_saved_row_is_skipped(self, client, monkeypatch):
        rows = [{"app_prefix": "/only-half"}, {"app_prefix": "/media", "node_prefix": "/mnt"}]
        settings = get_settings_manager()
        settings.set(
            "nodes", [{"id": "n1", "name": "nuc", "url": "http://nuc:9494", "key": "k", "path_mappings": rows}]
        )
        tested = MagicMock(return_value={"libraries": []})
        monkeypatch.setattr(api_nodes, "run_test_access", tested)
        monkeypatch.setattr(api_nodes, "_make_client", lambda url, key: MagicMock())
        monkeypatch.setattr(api_nodes, "get_registry", MagicMock())

        resp = client.post("/api/nodes/n1/test-access", headers=AUTH, json={})

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert [(m.app_prefix, m.node_prefix) for m in tested.call_args.args[1]] == [("/media", "/mnt")]
