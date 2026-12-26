"""A path in the media server's own namespace resolves through that server's path mappings (#254).

A Plex ``library.new`` webhook gives Plex's view of the file, so it must be translated to the local path
before the ownership check, like the library's folders are.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs.orchestrator import _run_webhook_paths_phase, resolve_webhook_path_to_canonical
from media_preview_generator.servers.registry import server_config_from_dict


def _plex_with_local_mapping() -> object:
    """Plex reports its TV library at ``/mnt/Media/TV``; this app mounts it at ``/media``."""
    return server_config_from_dict(
        {
            "id": "plex-1",
            "type": "plex",
            "name": "Plex",
            "enabled": True,
            "url": "http://plex:32400",
            "auth": {},
            "libraries": [
                {
                    "id": "2",
                    "name": "TV Shows",
                    "enabled": True,
                    "remote_paths": ["/mnt/Media/TV"],
                }
            ],
            "path_mappings": [
                {"plex_prefix": "/mnt/Media", "local_prefix": "/media", "webhook_prefixes": ["/data"]},
            ],
        }
    )


SERVER_NS_PATH = "/mnt/Media/TV/LBW - Love Beyond Wicket/Season 1/LBW - S01E01.mkv"
LOCAL_PATH = "/media/TV/LBW - Love Beyond Wicket/Season 1/LBW - S01E01.mkv"


class TestServerNamespaceWebhookResolution:
    def test_plex_namespace_path_resolves_through_path_mapping(self):
        """A Plex-namespace webhook path is translated to the local mount and owned (issue #254)."""
        configs = [_plex_with_local_mapping()]

        def _only_local_exists(p):
            return p == LOCAL_PATH

        with patch("media_preview_generator.jobs.orchestrator.os.path.exists", side_effect=_only_local_exists):
            canonical, owners = resolve_webhook_path_to_canonical(SERVER_NS_PATH, configs)

        assert canonical == LOCAL_PATH, canonical
        assert [m.server_id for m in owners] == ["plex-1"]

    def test_sonarr_namespace_path_still_resolves(self):
        """A webhook sender's own prefix (``/data``) is translated too."""
        configs = [_plex_with_local_mapping()]
        sonarr_path = "/data/TV/LBW - Love Beyond Wicket/Season 1/LBW - S01E01.mkv"

        def _only_local_exists(p):
            return p == LOCAL_PATH

        with patch("media_preview_generator.jobs.orchestrator.os.path.exists", side_effect=_only_local_exists):
            canonical, owners = resolve_webhook_path_to_canonical(sonarr_path, configs)

        assert canonical == LOCAL_PATH, canonical
        assert [m.server_id for m in owners] == ["plex-1"]

    def test_no_mapping_server_path_matches_directly(self):
        """With no path mapping, the server's path matches the library folder as it is."""
        cfg = server_config_from_dict(
            {
                "id": "plex-1",
                "type": "plex",
                "name": "Plex",
                "enabled": True,
                "url": "http://plex:32400",
                "auth": {},
                "libraries": [{"id": "2", "name": "TV Shows", "enabled": True, "remote_paths": ["/mnt/Media/TV"]}],
                "path_mappings": [],
            }
        )

        with patch("media_preview_generator.jobs.orchestrator.os.path.exists", return_value=True):
            canonical, owners = resolve_webhook_path_to_canonical(SERVER_NS_PATH, [cfg])

        assert canonical == SERVER_NS_PATH, canonical
        assert [m.server_id for m in owners] == ["plex-1"]


def _server(server_id: str, server_type: str, mount: str) -> object:
    return server_config_from_dict(
        {
            "id": server_id,
            "type": server_type,
            "name": server_id,
            "enabled": True,
            "url": "http://server",
            "auth": {},
            "libraries": [{"id": "1", "name": "Movies", "enabled": True, "remote_paths": [f"{mount}/Movies"]}],
            "path_mappings": [{"remote_prefix": mount, "local_prefix": mount, "webhook_prefixes": ["/data"]}],
        }
    )


class TestOneFileUnderTwoLocalMounts:
    """Publishing matches a server's own library folders, so each owner needs the file under its own mount."""

    def _dispatch(self, configs, on_disk, *, pin=None, hints=None, paths=("/data/Movies/X.mkv",)):
        registry = MagicMock()
        registry.configs.return_value = configs
        registry.get_config.side_effect = lambda sid: next((c for c in configs if c.id == sid), None)
        config = SimpleNamespace(
            webhook_paths=list(paths),
            webhook_item_id_hints=hints,
            server_id_filter=pin,
            library_ids_by_server=None,
            regenerate_thumbnails=False,
            retry_owed={},
            webhook_source=None,
            webhook_deleted_paths=None,
            routing_rules={},
        )
        dispatched: list = []
        with (
            patch(
                "media_preview_generator.servers.plex_client.expand_directory_to_media_files",
                side_effect=lambda paths, mappings, cancel_check=None: paths,
            ),
            patch("media_preview_generator.jobs.orchestrator.os.path.exists", side_effect=lambda p: p in on_disk),
        ):
            result = _run_webhook_paths_phase(
                config,
                registry,
                dispatch_items=lambda items, label: (
                    dispatched.extend(items)
                    or {"completed": len(items), "failed": 0, "cancelled": False, "outcome": {}}
                ),
                progress_callback=None,
                cancel_check=None,
                totals={"processed": 0, "successful": 0, "failed": 0, "cancelled": False},
                aggregate_outcome={},
            )
        return dispatched, result

    PLEX_PATH = "/plex-mount/Movies/X.mkv"
    EMBY_PATH = "/emby-mount/Movies/X.mkv"

    def _configs(self):
        return [_server("plex-1", "plex", "/plex-mount"), _server("emby-1", "emby", "/emby-mount")]

    def test_each_owner_gets_the_file_under_its_own_mount(self):
        dispatched, result = self._dispatch(self._configs(), {self.PLEX_PATH, self.EMBY_PATH})

        assert [item.canonical_path for item in dispatched] == [self.PLEX_PATH, self.EMBY_PATH]
        assert result["total_paths"] == result["resolved_count"] == 1
        assert set(result["input_by_canonical"]) == {self.PLEX_PATH, self.EMBY_PATH}
        assert set(result["input_by_canonical"].values()) == {"/data/Movies/X.mkv"}

    def test_two_spellings_of_one_file_are_processed_once_each(self):
        dispatched, _ = self._dispatch(
            self._configs(),
            {self.PLEX_PATH, self.EMBY_PATH},
            hints={self.PLEX_PATH: {"plex-1": "5"}},
            paths=("/data/Movies/X.mkv", self.PLEX_PATH),
        )

        assert [item.canonical_path for item in dispatched] == [self.PLEX_PATH, self.EMBY_PATH]
        # The second sender's id is kept, and the file still goes to every server that owns it.
        assert dispatched[0].item_id_by_server == {"plex-1": "5"}
        assert dispatched[0].server_id == ""

    @pytest.mark.parametrize(
        ("root", "processed", "refused"),
        [("/plex-mount", [PLEX_PATH], []), ("/elsewhere", [], ["/data/Movies/X.mkv"])],
        ids=["second-mount-outside", "both-outside"],
    )
    def test_every_local_path_is_held_to_media_root(self, root, processed, refused):
        with patch("media_preview_generator.allowed_paths.MEDIA_ROOT", root):
            dispatched, result = self._dispatch(self._configs(), {self.PLEX_PATH, self.EMBY_PATH})

        assert [item.canonical_path for item in dispatched] == processed
        assert result["outside_media_root"] == refused

    @pytest.mark.parametrize("on_disk", [{PLEX_PATH}, set()], ids=["one-form", "neither-form"])
    def test_a_form_that_is_not_on_disk_adds_no_item(self, on_disk):
        dispatched, _ = self._dispatch(self._configs(), on_disk)

        assert [item.canonical_path for item in dispatched] == [self.PLEX_PATH]

    @pytest.mark.parametrize(
        ("pin", "hints", "path"),
        [
            ("emby-1", None, EMBY_PATH),
            ("plex-1", None, PLEX_PATH),
            (None, {"/data/Movies/X.mkv": {"emby-1": "9"}}, EMBY_PATH),
        ],
        ids=["pinned-to-emby", "pinned-to-plex", "emby-webhook"],
    )
    def test_a_pinned_file_is_dispatched_only_as_its_server_sees_it(self, pin, hints, path):
        dispatched, _ = self._dispatch(self._configs(), {self.PLEX_PATH, self.EMBY_PATH}, pin=pin, hints=hints)

        assert [item.canonical_path for item in dispatched] == [path]

    def test_a_plex_hint_stays_on_the_form_plex_holds(self):
        dispatched, _ = self._dispatch(
            self._configs(), {self.PLEX_PATH, self.EMBY_PATH}, hints={"/data/Movies/X.mkv": {"plex-1": "5"}}
        )

        assert [(item.server_id, item.item_id_by_server) for item in dispatched] == [
            ("plex-1", {"plex-1": "5"}),
            ("", {}),
        ]


def test_an_intro_and_credits_job_says_a_path_outside_media_root_was_not_processed():
    from tests.markers.fakes import list_marker_files

    registry = MagicMock()
    registry.configs.return_value = [_server("plex-1", "plex", "/plex-mount")]
    with (
        patch("media_preview_generator.allowed_paths.MEDIA_ROOT", "/elsewhere"),
        patch(
            "media_preview_generator.servers.plex_client.expand_directory_to_media_files",
            side_effect=lambda paths, mappings, cancel_check=None: paths,
        ),
    ):
        items, warnings, _ = list_marker_files({"file_paths": ["/plex-mount/Movies/X.mkv"]}, registry=registry)

    assert items == []
    assert any("/plex-mount/Movies/X.mkv" in warning for warning in warnings), warnings
