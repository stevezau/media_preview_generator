"""Small fakes for pipeline tests: registry, servers, publishers, online clients."""

from __future__ import annotations

import pathlib
from dataclasses import dataclass, field
from unittest.mock import MagicMock

from media_preview_generator.jobs.job_files import build_items
from media_preview_generator.markers import job_runner
from media_preview_generator.markers.ownership import marker_libraries
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.plex_db.errors import Capability, CapabilityReport
from media_preview_generator.plex_db.plan import Shown
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.emby import NOTHING_STORED, EmbyServer
from media_preview_generator.servers.jellyfin import JellyfinServer
from media_preview_generator.servers.ownership import find_owning_servers
from media_preview_generator.servers.plex import PlexServer


def server_config(sid, stype, *, root="/media", enabled=True, markers=None, libraries=None, exclude_paths=None):
    if markers is None:
        markers = {"enabled": True, "library_ids": None}
        if stype is ServerType.PLEX:
            markers["plex"] = {"db_write_confirmed_at": "2026-09-13T00:00:00+00:00", "on_plex_redetect": "restore"}
    return ServerConfig(
        id=sid,
        type=stype,
        name=sid.upper(),
        enabled=enabled,
        url=f"http://{sid}",
        auth={},
        libraries=libraries or [Library("1", "TV Shows", (root,))],
        markers=markers,
        exclude_paths=exclude_paths or [],
    )


_SERVER_CLASSES = {ServerType.PLEX: PlexServer, ServerType.EMBY: EmbyServer, ServerType.JELLYFIN: JellyfinServer}


def _answer_nothing_there(server: MagicMock, stype: ServerType) -> None:
    """Every reader of this vendor answers "no markers there" unless a test says otherwise."""
    server.get_external_ids.return_value = None
    if stype is ServerType.PLEX:
        server.get_markers.return_value = []
        # One version per item, unless a test says otherwise.
        server.get_part_durations.return_value = []
        server.get_version_count.return_value = None
        return
    server.get_chapter_markers.return_value = []
    server.get_plugin_names.return_value = []
    # The one read of an item's chapters and versions: the rows a test gives get_chapter_markers, and no other version
    # listed (so the item is the file's own), unless a test says otherwise.
    server.get_chapters_and_versions.side_effect = lambda item_id: (
        None if (rows := server.get_chapter_markers(item_id)) is None else (rows, [])
    )
    if stype is ServerType.JELLYFIN:
        server.get_media_segments.return_value = []
        server.get_bridge_markers.return_value = []
    else:
        # The Bridge plugin is installed (so a store that can't be read means "can't tell"), and stores nothing for
        # the item: every chapter marker row is the server's own.
        server.get_bridge_info_cached.return_value = {"installed": True, "version": "1.0.0.0", "features": ["markers"]}
        server.get_emby_marker_state.return_value = dict(NOTHING_STORED)


@dataclass
class FakeRegistry:
    """Registry over real ``ServerConfig``s: ownership uses the real library/path matching."""

    configs_by_id: dict[str, ServerConfig]
    servers_by_id: dict[str, MagicMock] = field(default_factory=dict)

    def configs(self):
        return list(self.configs_by_id.values())

    def get_config(self, sid):
        return self.configs_by_id.get(sid)

    def get(self, sid):
        if sid not in self.servers_by_id:
            stype = self.configs_by_id[sid].type
            # Spec'd on its own vendor's class, so asking it what only another vendor has fails as it would live.
            server = MagicMock(spec=_SERVER_CLASSES[stype], name=f"server-{sid}")
            # Instance attributes, which dir() of a class doesn't list.
            server.id = sid
            server.name = sid.upper()
            server.resolve_remote_path_to_item_id.return_value = f"item-{sid}"
            # The strict form answers as the best-effort one a test sets, so one stub covers both.
            server.find_item_id.side_effect = server.resolve_remote_path_to_item_id
            _answer_nothing_there(server, stype)
            self.servers_by_id[sid] = server
        return self.servers_by_id[sid]

    def find_owning_servers(self, path):
        return find_owning_servers(path, self.configs())


def list_marker_files(job_config, **listing):
    """``build_items`` as an Intro & Credits job calls it."""
    return build_items(
        job_config,
        enabled=job_runner.markers_on,
        libraries=marker_libraries,
        label="Intro & Credits",
        **listing,
    )


class FakeClient:
    def __init__(self, result: LookupResult):
        self.result = result
        self.calls = []

    def lookup(self, ids, *, duration_ms, priority, cancel_check=None, **extra):
        self.calls.append(
            {"ids": ids, "duration_ms": duration_ms, "priority": priority, "cancel_check": cancel_check, **extra}
        )
        return self.result


def unready_publisher():
    """A publisher whose server can't take markers (no plugin): its row is skipped and nothing is written."""
    pub = ready_publisher("emby_bridge")
    pub.capability.return_value = CapabilityReport(Capability.NEEDS_PLUGIN, "the plugin isn't installed")
    return pub


def ready_publisher(name="plex_db", types=("intro", "credits"), *, atomic_writes=None):
    """A ready publisher whose ``write`` answers with what it was asked to show (the per-version contract).

    ``atomic_writes`` defaults to False for the Jellyfin and Emby bridges (the plugin may store before an error) and
    True for everything else. Tests that make ``write`` fail restore it with ``pub.write.side_effect = pub.succeed``. A
    write changes the server unless ``previous`` already was that set; ``shows`` answers "still ours" unless a test says
    otherwise. ``answer(ours)`` is the ``PublishResult`` of a write that left ``ours``, for a test's own ``write``;
    ``write_fields`` overrides fields of every one.
    """
    from media_preview_generator.marker_types import MarkerType
    from media_preview_generator.markers.publishers.base import MarkerPublisher, PublishResult

    pub = MagicMock(spec=MarkerPublisher)
    pub.name = name
    pub.supported_types = frozenset(MarkerType(t) for t in types)
    bridge = name in ("jellyfin_bridge", "emby_bridge")
    pub.atomic_writes = not bridge if atomic_writes is None else atomic_writes
    pub.capability.return_value = CapabilityReport(Capability.READY, "ok")
    pub.project.side_effect = lambda ms: sorted(
        (m for m in ms if m.type in pub.supported_types), key=lambda m: (m.start_ms, m.type.value)
    )
    pub.projection_note.return_value = ""
    # None of the server's markers were made for an earlier file (tests of "can't tell" set None).
    pub.types_not_made_for_file.return_value = frozenset()
    pub.sibling_kept_types.return_value = frozenset()  # no other item holds the file
    pub.items_sharing_files.return_value = ()

    def answer(ours, **fields):
        return PublishResult(**{"ours": ours, "changed": True, "item_files": item_files, **pub.write_fields, **fields})

    def succeed(item_id, markers, **kwargs):
        ours = pub.project(markers)
        previous = kwargs.get("previous")
        changed = previous is None or [_served(m) for m in pub.project(previous)] != [_served(m) for m in ours]
        return answer(ours, **{"changed": changed, **pub.write_fields})

    pub.answer = answer
    pub.succeed = succeed
    pub.write.side_effect = pub.succeed
    pub.write_fields = {}
    # The Plex publisher records the item's versions on every write that has markers to leave; the pipeline writes a
    # Plex item recorded without them once more.
    item_files = ("/plex/item-7.mkv",) if name == "plex_db" else None
    pub.shows.return_value = Shown.OURS
    return pub


# The publisher each server type writes through.
_PUBLISHER_NAMES = {ServerType.PLEX: "plex_db", ServerType.EMBY: "emby_bridge", ServerType.JELLYFIN: "jellyfin_bridge"}


def ready_publisher_for(server_type: ServerType, types=("intro", "credits")):
    """:func:`ready_publisher` as this server type's own: the bridges' writes aren't atomic and record no item files."""
    return ready_publisher(_PUBLISHER_NAMES[server_type], types)


def _served(marker):
    return marker.type, marker.start_ms, marker.end_ms


def plex_server_entry(library_ids: list[str] | None = None, enabled: bool = True) -> dict:
    """A saved Plex server entry, id ``plex-1``: a movie library 1 and a TV library 2."""
    return {
        "id": "plex-1",
        "type": "plex",
        "name": "Plex",
        "enabled": True,
        "url": "http://127.0.0.1:9",
        "auth": {"method": "token", "token": "plex-token"},
        "libraries": [
            {"id": "1", "name": "Movies", "kind": "movie", "remote_paths": ["/data/movies"]},
            {"id": "2", "name": "TV Shows", "kind": "episode", "remote_paths": ["/data/tv"]},
        ],
        "output": {"plex_config_folder": "/plex"},
        "markers": {
            "enabled": enabled,
            "library_ids": library_ids,
            "plex": {"db_write_confirmed_at": "2026-09-01T00:00:00+00:00", "on_plex_redetect": "restore"},
        },
    }


JELLYFIN_ENTRY = {
    "id": "plex-1",
    "type": "jellyfin",
    "name": "Jellyfin",
    "enabled": True,
    "url": "http://127.0.0.1:9",
    "auth": {"method": "api_key", "api_key": "k"},
    "libraries": [{"id": "2", "name": "TV Shows", "remote_paths": []}],
    "markers": {"enabled": True, "library_ids": None},
}


def warnings_in(caplog) -> list[str]:
    """The WARNING messages ``caplog`` captured."""
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


def infos_in(caplog) -> list[str]:
    """The INFO messages ``caplog`` captured."""
    return [r.getMessage() for r in caplog.records if r.levelname == "INFO"]


# --- Helpers for tests that run a real child process ---


def process_state(pid: int) -> str:
    """The kernel's one-letter state of a process (``R``, ``S``, ``T`` for stopped, ``Z``...)."""
    return pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split(" ", 1)[0]


def read_count(path: pathlib.Path) -> int:
    """The integer a child process keeps rewriting in ``path`` (0 before it has written one)."""
    try:
        return int(path.read_text() or 0)
    except (FileNotFoundError, ValueError):
        return 0


class SettableClock:
    """A callable clock a test moves by assigning ``.now`` or with :meth:`advance`."""

    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


# --- Inspector editor API builders (shared by test_api_markers_edit and test_api_markers_publish_fallback) ---

EDITOR_DURATION_MS = 1_320_000
EDITOR_PLEX_TOKEN = "plex-token-SECRET-1234"


def editor_server(sid, stype, media, *, markers=True, extra_markers=None):
    """A ``media_servers`` settings entry over ``media/tv``, with Intro & Credits on (or off with ``markers=False``)."""
    block = {"enabled": markers, "library_ids": None, **(extra_markers or {})}
    if stype == "plex":
        block.setdefault("plex", {"db_write_confirmed_at": "2026-09-13T00:00:00+00:00", "on_plex_redetect": "restore"})
    return {
        "id": sid,
        "type": stype,
        "name": sid.upper(),
        "enabled": True,
        "url": "http://127.0.0.1:9",
        "auth": {"token": EDITOR_PLEX_TOKEN} if stype == "plex" else {"api_key": "key"},
        "libraries": [{"id": "1", "name": "TV Shows", "remote_paths": [str(media / "tv")]}],
        "markers": block,
    }


def publish_row(server_id, server_type, status, message=""):
    """One per-server row as ``publish_now`` returns it."""
    return {
        "server_id": server_id,
        "server_name": server_id.upper(),
        "server_type": server_type,
        "adapter_name": "markers",
        "status": status,
        "message": message,
        "canonical_path": "",
        "frame_source": "",
        "output_paths": [],
    }


def save_markers(client, episode, markers, **extra):
    """POST the editor's save request."""
    from tests.markers.conftest import api_headers

    return client.post(
        "/api/markers/item/markers", headers=api_headers(), json={"path": episode, "markers": markers, **extra}
    )


CREDIT_TEXT_START_S = 1_290.25  # where the ``find`` fixture's fake detector says credits start


def job_item(path="/m/a.mkv"):
    return ProcessableItem(canonical_path=path, server_id="")


def server_row(status, message, sid="jf-1", **extra):
    return {"server_id": sid, "status": status, "message": message, **extra}


def server_entry(sid, stype, *, markers=None, enabled=True, libraries=None, path_mappings=None, exclude_paths=None):
    return {
        "id": sid,
        "type": stype,
        "name": sid.upper(),
        "enabled": enabled,
        "markers": markers if markers is not None else {"enabled": True},
        "libraries": libraries
        if libraries is not None
        else [{"id": "1", "name": "TV Shows", "remote_paths": ["/media/tv"], "enabled": True}],
        "path_mappings": path_mappings or [],
        "exclude_paths": exclude_paths or [],
    }


def while_files_run(env, monkeypatch, report):
    """Call ``report(record)`` while the job waits for its files; ``record`` is the file-result callback the job
    registered."""
    set_cb = MagicMock()
    monkeypatch.setattr(job_runner, "set_file_result_callback", set_cb)

    def during_wait(timeout=None):
        report(set_cb.call_args_list[0].args[0])
        return True

    env.tracker.wait.side_effect = during_wait


def report_rows(env, monkeypatch, results):
    """Report each ``(path, outcome, server rows)`` of ``results`` while the job waits for its files."""

    def report(record):
        for path, outcome, rows in results:
            record(path, outcome, "", "Lookup", servers=rows)

    while_files_run(env, monkeypatch, report)


NOT_IN_LIBRARY_ROW = server_row("markers_waiting", "Not in this server's library yet", reason_code="not_in_library")
