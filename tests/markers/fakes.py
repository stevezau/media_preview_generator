"""Small fakes for pipeline tests: registry, servers, publishers, online clients."""

from __future__ import annotations

import pathlib
import time
from dataclasses import dataclass, field
from unittest.mock import MagicMock

from media_preview_generator.markers.publishers.base import Capability, CapabilityReport, Shown, compare_shown
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.emby import NOTHING_STORED
from media_preview_generator.servers.ownership import find_owning_servers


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
            server = MagicMock(name=f"server-{sid}")
            server.id = sid
            server.resolve_remote_path_to_item_id.return_value = f"item-{sid}"
            server.get_external_ids.return_value = None
            # Every vendor reader answers "no markers there" unless a test says otherwise.
            server.get_markers.return_value = []
            server.get_media_segments.return_value = []
            server.get_bridge_markers.return_value = []
            server.get_chapter_markers.return_value = []
            # The Bridge plugin is installed (so a store that can't be read means "can't tell"), and stores nothing
            # for the item: every chapter marker row is the server's own.
            server.get_bridge_info_cached.return_value = {
                "installed": True,
                "version": "1.0.0.0",
                "features": ["markers"],
            }
            server.get_emby_marker_state.return_value = dict(NOTHING_STORED)
            # One version per item and no plugins, unless a test says otherwise.
            server.get_part_durations.return_value = []
            server.get_version_count.return_value = None
            # Emby's one read of an item's chapters and versions: the chapter rows a test gives get_chapter_markers,
            # and no other version listed (so the item is the file's own), unless a test says otherwise.
            server.get_chapters_and_versions.side_effect = lambda item_id: (
                None if (rows := server.get_chapter_markers(item_id)) is None else (rows, [])
            )
            server.get_plugin_names.return_value = []
            self.servers_by_id[sid] = server
        return self.servers_by_id[sid]

    def find_owning_servers(self, path):
        return find_owning_servers(path, self.configs())


class FakeClient:
    def __init__(self, result: LookupResult):
        self.result = result
        self.calls = []

    def lookup(self, ids, *, duration_ms, priority, cancel_check=None, **extra):
        self.calls.append(
            {"ids": ids, "duration_ms": duration_ms, "priority": priority, "cancel_check": cancel_check, **extra}
        )
        return self.result


def ready_publisher(name="plex_db", types=("intro", "credits"), *, atomic_writes=None):
    """A ready publisher whose ``write`` returns what it was asked to show (the per-version contract).

    ``atomic_writes`` defaults to False for the Jellyfin and Emby bridges (the plugin may store before an error) and True
    for everything else. Tests that make ``write`` fail restore it with ``pub.write.side_effect = pub.succeed``. A write
    changes the server unless ``previous`` already was that set; ``shows`` answers "still ours" unless a test says
    otherwise.
    """
    from media_preview_generator.markers.models import MarkerType
    from media_preview_generator.markers.publishers.base import MarkerPublisher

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
    pub.stale_types_unanswerable = False

    def succeed(item_id, markers, **kwargs):
        ours = pub.project(markers)
        previous = kwargs.get("previous")
        pub.last_write_changed = previous is None or [_served(m) for m in pub.project(previous)] != [
            _served(m) for m in ours
        ]
        return ours

    pub.succeed = succeed
    pub.write.side_effect = pub.succeed
    pub.last_write_changed = True
    pub.last_kept_types = frozenset()
    pub.last_replaced_own_types = frozenset()
    pub.last_replaced_stale_types = frozenset()
    # The Plex publisher records the item's versions on every write that has markers to leave; the pipeline writes a
    # Plex item recorded without them once more.
    pub.last_item_files = ("/plex/item-7.mkv",) if name == "plex_db" else None
    pub.shows.return_value = Shown.OURS
    return pub


def _served(marker):
    return marker.type, marker.start_ms, marker.end_ms


class FakePlexItems:
    """Plex-like server state: one marker set per item across all its versions (plex-item-publishing.md).

    ``parts`` maps an item id to the local paths of its versions, in Plex's order. Per type, the first version in that
    order with a decided marker of it decides it (a version never decided takes no part; the 2 s keep-what-is-shown
    tolerance of the real publisher is left out). Rows of a type that isn't written are removed only when they are
    exactly what ``previous`` says we left there; ``previous=None`` removes nothing.
    """

    def __init__(self, parts: dict[str, list[str]]):
        self.parts = parts
        self.shown: dict[str, list] = {}
        self.fail_next: Exception | None = None
        self.calls: list[dict] = []

    def publisher(self, sibling_markers, name="plex_db"):
        pub = ready_publisher(name, atomic_writes=True)

        def write(
            item_id,
            markers,
            *,
            previous,
            duration_ms,
            canonical_path,
            own_previous=None,
            kept_types=frozenset(),
            limits=None,
        ):
            self.calls.append(
                {
                    "item_id": item_id,
                    "path": canonical_path,
                    "markers": markers,
                    "previous": previous,
                    "own_previous": own_previous,
                }
            )
            if self.fail_next is not None:
                error, self.fail_next = self.fail_next, None
                raise error
            pub.last_item_files = tuple(sorted(self.parts[item_id]))
            desired: list = []
            for path in self.parts[item_id]:
                decided = (
                    {t: tuple(m for m in markers if m.type is t) for t in {m.type for m in markers}}
                    if path == canonical_path
                    else sibling_markers(path)
                )
                if decided is None:  # that version was never decided: it takes no part
                    continue
                taken = {m.type for m in desired}
                desired += [
                    m for m in pub.project(m for spans in decided.values() for m in spans) if m.type not in taken
                ]
            desired_types = {m.type for m in desired}
            ours_before = {_served(m) for m in (previous or [])}
            kept = [
                m for m in self.shown.get(item_id, []) if m.type not in desired_types and _served(m) not in ours_before
            ]
            before = self.served(item_id)
            self.shown[item_id] = sorted(kept + desired, key=lambda m: (m.start_ms, m.type.value))
            # own_previous: the real publisher takes the moved part's own copy of those markers off.
            pub.last_write_changed = self.served(item_id) != before or bool(own_previous)
            return sorted(desired, key=lambda m: (m.start_ms, m.type.value))

        def shows(item_id, ours, *, kept_types=frozenset(), item_files=None):
            if item_files is not None and tuple(sorted(self.parts[item_id])) != tuple(item_files):
                return Shown.VERSIONS_CHANGED
            served: dict = {}
            for mtype, start, end in self.served(item_id):
                served.setdefault(mtype, []).append((start, end))
            return compare_shown(ours, served, others_alongside=False)

        pub.succeed = write
        pub.write.side_effect = write
        pub.shows.side_effect = shows
        return pub

    def served(self, item_id):
        return [_served(m) for m in self.shown.get(item_id, [])]


# Every source in the order the decision rules are tested with (chapters first, a server's own markers last).
SOURCE_ORDER = (
    "chapters",
    "theintrodb",
    "introdb",
    "skipdb",
    "season_audio",
    "season_audio_previous",
    "credits_text",
    "server_markers",
    "server_markers_imported",
)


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


def poll_until(condition, *, within_s: float = 5.0) -> bool:
    """Poll ``condition`` until it holds or ``within_s`` passes; returns whether it held."""
    deadline = time.monotonic() + within_s
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    return condition()


def wait_for(predicate, timeout: float = 10.0, poll: float = 0.01) -> bool:
    """Poll ``predicate`` every ``poll`` seconds until it is true or ``timeout`` passes; returns whether it was."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(poll)
    return False


class SettableClock:
    """A callable clock a test moves by assigning ``.now``."""

    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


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
