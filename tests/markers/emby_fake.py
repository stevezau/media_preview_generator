"""An Emby server that stores chapters in memory, and a publisher for it."""

from __future__ import annotations

from unittest.mock import MagicMock, create_autospec

import pytest

from media_preview_generator.markers.models import MarkerType
from media_preview_generator.markers.publishers.emby import (
    EmbyMarkerPublisher,
)
from media_preview_generator.markers.settings import load_server
from media_preview_generator.servers import EmbyServer
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import server_config
from tests.nodes.recording import recording

T = MarkerType

DUR = 1_321_472

INTRO_GROUP = ("IntroStart", "IntroEnd")

# Rows Emby's own intro detection (or another plugin) leaves: the plugin never wrote them.
EMBY_INTRO = [("IntroStart", 600_000_000, "Intro"), ("IntroEnd", 900_000_000, "Intro End")]


def _ok(**extra):
    return MagicMock(status_code=200, **{"json.return_value": {"Found": True, "Stale": False, **extra}})


def _rows_for(stored):
    """The chapter rows the plugin writes for stored ticks (``MarkerChapters.RowsFor``)."""
    if stored is None:
        return []
    intro_start, intro_end, credits_start, *ends = stored
    rows = []
    if intro_start is not None:
        rows += [("IntroStart", intro_start, "Intro"), ("IntroEnd", intro_end, "Intro End")]
    if credits_start is not None:
        rows.append(("CreditsStart", credits_start, "Credits"))
        if ends and ends[0] is not None:
            rows.append(("CreditsEnd", ends[0], "Credits End"))
    return rows


def _post_ticks(markers):
    intro = next((m for m in markers if m.type is T.INTRO), None)
    credits = next((m for m in markers if m.type is T.CREDITS), None)
    return (
        intro.start_ms * 10_000 if intro else None,
        intro.end_ms * 10_000 if intro else None,
        credits.start_ms * 10_000 if credits else None,
    )


def _ready_server():
    server = create_autospec(EmbyServer, instance=True)
    info = {"installed": True, "version": "1.0.0.0", "features": ["markers"]}
    server.get_bridge_info.return_value = info
    server.get_bridge_info_cached.return_value = info
    server.get_bridge_markers_access.return_value = "ok"
    server.bridge_catalog_listed.return_value = False
    return server


class FakeEmby:
    """An autospec'd EmbyServer over a model of the Bridge plugin: one stored marker set per item and the item's chapter
    rows, merged the way ``MarkerChapters.Apply`` does (only the plugin's own rows are removed, those of the stored set
    and of the set a stopped write was replacing; a type that has someone else's rows keeps them unless
    ``ReplaceOwn``). ``versions`` is what Emby lists as the item's MediaSources: ``(path, version item id)``."""

    def __init__(self, media_path, *, server=None, item_id="42"):
        self.path = media_path
        self.versions = [(media_path, item_id)]
        self.stored = None  # (intro_start_ticks, intro_end_ticks, credits_start_ticks)
        self.replacing = None  # the set a write Emby stopped before its rows replaces (StoredMarkers.Replacing)
        self.size = None
        self.rows = [("Chapter", 0, "Chapter 1")]  # (MarkerType, ticks, name)
        self.stale = False  # the file on disk has another size than the one posted
        self.show_nothing = False  # Emby's item answer doesn't list the plugin's rows
        self.replace_own = []  # ReplaceOwn of every POST
        self.server = server
        if server is None:  # one item: the server answers every call from this model
            self.server = s = _ready_server()
            s.get_chapters_and_versions.side_effect = lambda item_id: (self._chapters(item_id), list(self.versions))
            s.put_emby_markers.side_effect = self._put
            s.delete_emby_markers.side_effect = self._delete
            s.get_chapter_markers.side_effect = self._chapters
            s.get_emby_marker_state.side_effect = self._state

    def _apply(self, wanted, replace_own):
        ours = _rows_for(self.stored) + _rows_for(self.replacing)
        rows = [r for r in self.rows if r not in ours]
        written = 0
        for group in (INTRO_GROUP, ("CreditsStart", "CreditsEnd")):
            add = [r for r in _rows_for(wanted) if r[0] in group]
            if not add:
                continue
            if any(r[0] in group for r in rows):
                if not replace_own:
                    continue
                rows = [r for r in rows if r[0] not in group]
            rows += add
            written += len(add)
        self.rows = sorted(rows, key=lambda r: r[1])
        return written

    def _put(
        self,
        item_id,
        *,
        intro_start_ticks,
        intro_end_ticks,
        credits_start_ticks,
        file_size,
        replace_own,
        credits_end_ticks=None,
    ):
        self.replace_own.append(replace_own)
        wanted = (intro_start_ticks, intro_end_ticks, credits_start_ticks)
        if credits_end_ticks is not None:
            wanted += (credits_end_ticks,)
        written = self._apply(None if self.stale else wanted, replace_own)
        self.stored, self.size, self.replacing = wanted, file_size, None
        return _ok(Stale=self.stale, Stored=written)

    def _delete(self, item_id):
        self._apply(None, False)
        self.stored, self.size, self.replacing = None, None, None
        return _ok(Stored=0)

    def stop_during_post(self, markers, file_size):
        """Emby stops after the plugin saved a POST's store (naming the set it replaces) and before the rows."""
        self.replacing = self.stored
        self.stored, self.size = _post_ticks(markers), file_size

    def _chapters(self, item_id, **_kwargs):
        ours = _rows_for(self.stored)
        rows = [r for r in self.rows if not (self.show_nothing and r in ours)]
        return [{"marker_type": t, "start_ms": ticks // 10_000, "name": name} for t, ticks, name in rows]

    def _state(self, item_id):
        m = self.stored or (None, None, None)
        return {"intro_start_ticks": m[0], "intro_end_ticks": m[1], "credits_start_ticks": m[2],
                "file_size": self.size, "stale": self.stale,
                **({"credits_end_ticks": m[3]} if len(m) > 3 else {})}  # fmt: skip

    def markers_shown(self):
        return [(t, ticks // 10_000) for t, ticks, _name in self.rows if t != "Chapter"]


class FakeEmbyItems:
    """Emby versions of one video: each its own item (own plugin store and chapters) behind one autospec'd EmbyServer.

    Every item lists all versions as its MediaSources in the order given (Emby's: the widest video first), so an item's
    own file isn't always first.
    """

    def __init__(self, paths_by_item: dict[str, str]):
        self.server = s = _ready_server()
        self.items = {item_id: FakeEmby(path, server=s, item_id=item_id) for item_id, path in paths_by_item.items()}
        for item in self.items.values():
            item.versions = [(path, item_id) for item_id, path in paths_by_item.items()]
        s.get_chapters_and_versions.side_effect = lambda item_id: (
            self.items[item_id]._chapters(item_id),
            list(self.items[item_id].versions),
        )
        s.put_emby_markers.side_effect = lambda item_id, **kw: self.items[item_id]._put(item_id, **kw)
        s.delete_emby_markers.side_effect = lambda item_id: self.items[item_id]._delete(item_id)
        s.get_chapter_markers.side_effect = lambda item_id, **_kw: self.items[item_id]._chapters(item_id)
        s.get_emby_marker_state.side_effect = lambda item_id: self.items[item_id]._state(item_id)


def _publisher(fake, setting="restore", **kwargs):
    cfg = server_config("emby-1", ServerType.EMBY, root="/")
    cfg.markers["emby"] = {"on_emby_redetect": setting}
    return recording(EmbyMarkerPublisher(fake.server, cfg, load_server(cfg.markers, "emby"), **kwargs))


@pytest.fixture
def emby(tmp_path):
    media = tmp_path / "S01E01.mkv"
    media.write_bytes(b"x" * 321)
    fake = FakeEmby(str(media))
    fake.publisher = _publisher(fake)
    return fake


def _write(emby, markers, previous=(), publisher=None, **kw):
    return (publisher or emby.publisher).write(
        "42",
        list(markers),
        previous=None if previous is None else list(previous),
        duration_ms=kw.get("duration_ms", DUR),
        canonical_path=emby.path,
        kept_types=frozenset(kw.get("kept_types", ())),
    )
