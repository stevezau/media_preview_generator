"""EmbyMarkerPublisher: capability matrix, credits note, write/confirm/cleanup, Keep Emby's, versions, read-back."""

from __future__ import annotations

from unittest.mock import MagicMock, create_autospec

import pytest
import requests

from media_preview_generator.markers.inspect import _expected
from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.markers.publishers.base import Capability, ItemNotFoundError, PublishError, Shown
from media_preview_generator.markers.publishers.emby import (
    CREDITS_BEFORE_END_NOTE,
    ONE_CREDITS_SPAN_NOTE,
    EmbyMarkerPublisher,
    _post_body,
    _shows,
    credits_note,
    without_plugin_rows,
)
from media_preview_generator.markers.settings import load_server
from media_preview_generator.servers import EmbyServer
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import server_config
from tests.nodes.recording import recording

T = MarkerType
DUR = 1_321_472
INTRO = Marker(T.INTRO, 126_771, 157_068, ("chapters",))
CREDITS_TO_END = Marker(T.CREDITS, 1_295_324, DUR, ("chapters",))
CREDITS_EARLY = Marker(T.CREDITS, 1_250_000, 1_290_000, ("theintrodb", "server_markers"))
INTRO_GROUP = ("IntroStart", "IntroEnd")
OLD_INTRO = Marker(T.INTRO, 5_000, 35_000, ("chapters",))  # an intro this app published before a re-decision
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


def test_upgrade_republishes_existing_credits_without_redetection(emby):
    assert _write(emby, [CREDITS_EARLY]) == [CREDITS_EARLY]
    assert emby.markers_shown() == [("CreditsStart", CREDITS_EARLY.start_ms)]
    emby.server.get_bridge_info_cached.return_value = {
        "installed": True,
        "version": "1.1.0.0",
        "features": ["markers", "credits_end"],
    }
    assert emby.publisher.shows("42", [CREDITS_EARLY]) is Shown.MISSING
    assert _write(emby, [CREDITS_EARLY], previous=[CREDITS_EARLY]) == [CREDITS_EARLY]
    assert emby.markers_shown() == [
        ("CreditsStart", CREDITS_EARLY.start_ms),
        ("CreditsEnd", CREDITS_EARLY.end_ms),
    ]
    assert emby.publisher.shows("42", [CREDITS_EARLY]) is Shown.OURS
    assert ("Chapter", 0, "Chapter 1") in emby.rows
    assert _write(emby, [], previous=[CREDITS_EARLY]) == []
    assert emby.rows == [("Chapter", 0, "Chapter 1")]


def test_unreachable_bridge_does_not_attempt_a_native_markers_write(emby):
    # Unknown capabilities must not silently fall back to legacy start-only credits.
    emby.server.get_bridge_info_cached.return_value = None
    emby.server.get_bridge_info.return_value = None
    with pytest.raises(PublishError, match="Couldn't reach the Media Preview Bridge plugin on Emby"):
        _write(emby, [CREDITS_EARLY])
    emby.server.get_chapters_and_versions.assert_not_called()
    emby.server.put_emby_markers.assert_not_called()


def test_a_write_right_after_a_failed_ping_asks_the_plugin_again(emby):
    emby.server.get_bridge_info_cached.return_value = None
    emby.server.get_bridge_info.return_value = {"installed": True, "version": "1.1.0.0", "features": ["markers"]}

    assert _write(emby, [CREDITS_EARLY]) == [CREDITS_EARLY]
    assert emby.markers_shown() == [("CreditsStart", CREDITS_EARLY.start_ms)]


class TestStoppedPluginWrite:
    """Emby stopped between the plugin's store save and its chapter rows. The plugin's store
    names the set it replaces then, so the app's next write converges with no change on the app's side."""

    @pytest.mark.parametrize("setting", ["keep_emby", "restore"])
    @pytest.mark.parametrize("next_decision", ["new-intro", "nothing"])
    def test_the_next_write_after_a_stopped_post_replaces_the_rows_it_left(self, emby, setting, next_decision):
        publisher = _publisher(emby, setting)
        assert _write(emby, [OLD_INTRO], previous=[], publisher=publisher) == [OLD_INTRO]
        emby.stop_during_post([INTRO], 321)
        assert emby.markers_shown() == [("IntroStart", OLD_INTRO.start_ms), ("IntroEnd", OLD_INTRO.end_ms)]

        wanted = [INTRO] if next_decision == "new-intro" else []
        ours = _write(emby, wanted, previous=None, publisher=publisher)  # the POST failed: nothing known as ours

        assert ours == wanted and publisher.result.kept_types == frozenset()
        shown = [("IntroStart", INTRO.start_ms), ("IntroEnd", INTRO.end_ms)] if wanted else []
        assert emby.markers_shown() == shown and emby.replacing is None
        assert publisher.shows("42", ours) is Shown.OURS


class TestCapability:
    @pytest.mark.parametrize(
        ("setup", "state"),
        [
            (lambda s: setattr(s.get_bridge_info, "return_value", None), Capability.UNREACHABLE),
            (lambda s: setattr(s.get_bridge_info, "return_value", {"installed": False, "version": None, "features": []}), Capability.NEEDS_PLUGIN),
            (lambda s: setattr(s.get_bridge_info, "return_value", {"installed": True, "version": "0.9", "features": []}), Capability.PLUGIN_OUTDATED),
            (lambda s: setattr(s.get_bridge_markers_access, "return_value", "unauthorized"), Capability.MISCONFIGURED),
            (lambda s: setattr(s.get_bridge_markers_access, "return_value", "forbidden"), Capability.MISCONFIGURED),
            (lambda s: setattr(s.get_bridge_markers_access, "return_value", None), Capability.UNREACHABLE),
            (lambda s: None, Capability.READY),
        ],
    )  # fmt: skip
    def test_matrix(self, emby, setup, state):
        setup(emby.server)
        report = emby.publisher.capability()
        assert report.state is state
        # The Inspector asks Emby nothing more once it rejected the credentials.
        rejected = emby.server.get_bridge_markers_access.return_value == "unauthorized"
        assert report.details.get("credentials_rejected", False) is rejected
        if state is Capability.READY:
            assert report.details == {
                "plugin_version": "1.0.0.0",
                "can_show": ["intro", "credits"],
                "credits_end": False,
            }
        if state is Capability.NEEDS_PLUGIN:
            assert report.message == "Install the Media Preview Bridge for Emby plugin"
            assert report.details == {"catalog_listed": False}
        if state is Capability.PLUGIN_OUTDATED:
            assert report.details == {"plugin_version": "0.9"}

    def test_ready_reports_credits_end_when_the_plugin_has_it(self, emby):
        emby.server.get_bridge_info.return_value = {
            "installed": True,
            "version": "1.1.0.0",
            "features": ["markers", "credits_end"],
        }
        report = emby.publisher.capability()
        assert report.state is Capability.READY and report.details["credits_end"] is True

    def test_switched_off_is_disabled_without_asking_emby(self):
        server = create_autospec(EmbyServer, instance=True)
        cfg = server_config("emby-1", ServerType.EMBY, markers={"enabled": False, "library_ids": None})
        report = EmbyMarkerPublisher(server, cfg, load_server(cfg.markers, "emby")).capability()
        assert report.state is Capability.DISABLED and server.get_bridge_info.call_count == 0


class TestCreditsNote:
    @pytest.mark.parametrize(
        ("markers", "duration", "note"),
        [
            ([INTRO, CREDITS_TO_END], DUR, ""),
            ([Marker(T.CREDITS, 1_295_000, DUR - 2_000, ())], DUR, ""),
            ([Marker(T.CREDITS, 1_295_000, DUR - 2_001, ())], DUR, CREDITS_BEFORE_END_NOTE),
            ([INTRO, CREDITS_EARLY], DUR, CREDITS_BEFORE_END_NOTE),
            ([CREDITS_EARLY], None, ""),  # unknown duration: can't tell
            ([INTRO], DUR, ""),
        ],
    )  # fmt: skip
    def test_note_names_credits_that_end_before_the_file(self, emby, markers, duration, note):
        assert emby.publisher.projection_note(markers, duration_ms=duration) == note

    def test_every_decided_credits_marker_is_sent(self, emby):
        # Emby always gets the credits start, even when a scene follows the credits.
        assert emby.publisher.project([CREDITS_EARLY, INTRO, Marker(T.RECAP, 0, 30_000, ())]) == [INTRO, CREDITS_EARLY]


class TestSeveralCreditsSpans:
    LATE = Marker(T.CREDITS, 1_300_000, DUR, ("chapters",))

    def test_emby_gets_the_first_credits_start(self, emby):
        _write(emby, [self.LATE, CREDITS_EARLY])
        assert emby.server.put_emby_markers.call_args.kwargs["credits_start_ticks"] == 1_250_000 * 10_000

    def test_write_returns_every_credits_span_as_sent(self, emby):
        # The stored publish state is the decided set, so the next run's "unchanged" check matches it; the job log's
        # note says Emby shows only the first start.
        assert _write(emby, [self.LATE, CREDITS_EARLY]) == [CREDITS_EARLY, self.LATE]

    def test_the_note_says_emby_shows_one_credits_start(self, emby):
        note = emby.publisher.projection_note([CREDITS_EARLY, self.LATE], duration_ms=DUR)
        assert note == "Emby shows one credits start: the first."

    def test_the_first_start_on_the_item_counts_as_showing_ours(self, emby):
        _write(emby, [CREDITS_EARLY, self.LATE])
        assert emby.publisher.shows("42", [CREDITS_EARLY, self.LATE]) is Shown.OURS


class TestWrite:
    def test_posts_ticks_with_the_file_size_and_returns_ours(self, emby):
        assert _write(emby, [INTRO, CREDITS_TO_END]) == [INTRO, CREDITS_TO_END]
        call = emby.server.put_emby_markers.call_args
        assert call.args == ("42",)
        assert call.kwargs == {"intro_start_ticks": 1_267_710_000, "intro_end_ticks": 1_570_680_000,
                               "credits_start_ticks": 12_953_240_000, "file_size": 321, "replace_own": True}  # fmt: skip
        assert emby.markers_shown() == [("IntroStart", 126_771), ("IntroEnd", 157_068), ("CreditsStart", 1_295_324)]
        assert emby.publisher.result.changed is True
        assert emby.publisher.result.kept_types == frozenset() and emby.publisher.result.item_files is None

    def test_a_symlinked_file_sends_the_size_of_its_target(self, tmp_path):
        # The plugin measures the link's target, so the link's own few bytes would flag every marker set stale (#415).
        target = tmp_path / "target.mkv"
        target.write_bytes(b"x" * 321)
        link = tmp_path / "S01E01.mkv"
        link.symlink_to(target)
        fake = FakeEmby(str(link))
        fake.publisher = _publisher(fake)
        assert _write(fake, [INTRO]) == [INTRO]
        assert fake.server.put_emby_markers.call_args.kwargs["file_size"] == 321

    def test_a_set_not_recorded_as_ours_is_posted_without_reading_the_plugin_first(self, emby):
        # A bulk first publish costs one item read, one POST and one chapter read per item: the plugin's store is read
        # only when previous says this very set is already ours.
        _write(emby, [INTRO])
        emby.server.reset_mock()
        assert _write(emby, [INTRO], previous=[]) == [INTRO]
        emby.server.get_emby_marker_state.assert_not_called()
        assert emby.server.get_chapters_and_versions.call_count == 1
        assert emby.server.put_emby_markers.call_count == emby.server.get_chapter_markers.call_count == 1

    def test_credits_that_end_before_the_file_are_sent_too(self, emby):
        assert _write(emby, [INTRO, CREDITS_EARLY]) == [INTRO, CREDITS_EARLY]
        assert emby.server.put_emby_markers.call_args.kwargs["credits_start_ticks"] == 12_500_000_000

    def test_unchanged_set_for_this_file_sends_nothing(self, emby):
        _write(emby, [INTRO, CREDITS_TO_END])
        emby.server.reset_mock()
        assert _write(emby, [INTRO, CREDITS_TO_END], previous=[INTRO, CREDITS_TO_END]) == [INTRO, CREDITS_TO_END]
        emby.server.put_emby_markers.assert_not_called()
        assert emby.publisher.result.changed is False
        # One item read (chapters and versions together) and one plugin store read.
        assert emby.server.get_chapters_and_versions.call_count == emby.server.get_emby_marker_state.call_count == 1
        emby.server.get_chapter_markers.assert_not_called()

    @pytest.mark.parametrize(
        "change",
        [
            lambda e: setattr(e, "size", 1),  # the plugin holds another file's size
            lambda e: setattr(e, "stored", (1, 2, None)),  # the plugin holds other markers
            lambda e: setattr(e, "rows", [r for r in e.rows if r[0] == "Chapter"]),  # a refresh dropped the rows
        ],
        ids=["other-file-size", "other-markers-stored", "rows-gone"],
    )
    def test_unchanged_set_is_posted_again_when_emby_or_the_plugin_differ(self, emby, change):
        _write(emby, [INTRO])
        change(emby)
        emby.server.put_emby_markers.reset_mock()
        assert _write(emby, [INTRO], previous=[INTRO]) == [INTRO]
        assert emby.server.put_emby_markers.call_args.kwargs["file_size"] == 321
        assert emby.publisher.result.changed is True

    @pytest.mark.parametrize(
        ("previous", "kept", "deleted"),
        [(None, (), True), ([INTRO], (), True), ([], (), False), ([], (T.INTRO,), True)],
        ids=["unknown", "ours-there", "nothing-ours", "only-kept-types"],
    )
    def test_nothing_wanted_deletes_what_may_be_ours(self, emby, previous, kept, deleted):
        assert _write(emby, [], previous=previous, kept_types=kept) == []
        assert emby.server.delete_emby_markers.called is deleted
        assert emby.publisher.result.changed is deleted
        assert emby.publisher.result.kept_types == frozenset()

    def test_stale_answer_is_removed_and_fails(self, emby):
        emby.stale = True
        with pytest.raises(PublishError, match="different file size"):
            _write(emby, [INTRO])
        emby.server.delete_emby_markers.assert_called_once_with("42")
        assert emby.stored is None

    def test_chapters_not_showing_ours_are_removed_and_fail(self, emby):
        emby.show_nothing = True
        with pytest.raises(PublishError, match="chapters don't show"):
            _write(emby, [INTRO])
        emby.server.delete_emby_markers.assert_called_once_with("42")

    def test_unreadable_chapters_after_the_post_are_removed_and_fail(self, emby):
        emby.server.get_chapter_markers.side_effect = None
        emby.server.get_chapter_markers.return_value = None
        with pytest.raises(PublishError, match="couldn't confirm") as caught:
            _write(emby, [INTRO])
        assert caught.value.state is Capability.UNREACHABLE
        emby.server.delete_emby_markers.assert_called_once_with("42")

    @pytest.mark.parametrize(
        ("answer", "error", "state"),
        [
            (MagicMock(status_code=200, **{"json.return_value": {"Found": False, "Error": "item not found"}}), ItemNotFoundError, None),
            (MagicMock(status_code=200, **{"json.return_value": {"Found": True, "Error": "item is not a video"}}), PublishError, None),
            (MagicMock(status_code=200, **{"json.side_effect": ValueError}), PublishError, None),
            (MagicMock(status_code=404, **{"json.side_effect": ValueError}), PublishError, Capability.NEEDS_PLUGIN),
            (MagicMock(status_code=401), PublishError, Capability.MISCONFIGURED),
            (MagicMock(status_code=403), PublishError, Capability.MISCONFIGURED),
            (MagicMock(status_code=500, **{"json.return_value": {"Found": True, "Error": "couldn't write the item's chapters (IOException)"}}), PublishError, None),
            (MagicMock(status_code=503), PublishError, Capability.UNREACHABLE),
        ],
        ids=["not-found", "refused", "unreadable", "no-route", "401", "403", "500", "503"],
    )  # fmt: skip
    def test_answers_map_to_errors(self, emby, answer, error, state):
        emby.server.put_emby_markers.side_effect = None
        emby.server.put_emby_markers.return_value = answer
        with pytest.raises(error) as caught:
            _write(emby, [INTRO])
        assert type(caught.value) is error and caught.value.state is state

    def test_the_plugins_error_text_is_named(self, emby):
        body = {"Found": True, "Error": "couldn't write the item's chapters (IOException)"}
        emby.server.put_emby_markers.side_effect = None
        emby.server.put_emby_markers.return_value = MagicMock(status_code=500, **{"json.return_value": body})
        with pytest.raises(PublishError, match=r"HTTP 500: couldn't write the item's chapters \(IOException\)"):
            _write(emby, [INTRO])

    @pytest.mark.parametrize(
        ("status", "words"), [(401, "rejected this server's credentials"), (403, "needs administrator rights")]
    )
    def test_auth_answers_say_what_to_fix(self, emby, status, words):
        emby.server.put_emby_markers.side_effect = None
        emby.server.put_emby_markers.return_value = MagicMock(status_code=status)
        with pytest.raises(PublishError, match=words):
            _write(emby, [INTRO])

    def test_a_stale_store_is_posted_again_even_when_its_ticks_match(self, emby):
        _write(emby, [INTRO])
        state = emby.server.get_emby_marker_state.side_effect
        emby.server.get_emby_marker_state.side_effect = lambda item_id: {**state(item_id), "stale": True}
        emby.server.put_emby_markers.reset_mock()
        assert _write(emby, [INTRO], previous=[INTRO]) == [INTRO]
        assert emby.server.put_emby_markers.call_count == 1

    def test_transport_failure_is_unreachable(self, emby):
        emby.server.put_emby_markers.side_effect = requests.ConnectionError("down")
        with pytest.raises(PublishError) as caught:
            _write(emby, [INTRO])
        assert caught.value.state is Capability.UNREACHABLE

    @pytest.mark.parametrize(
        "delete_outcome",
        [
            pytest.param({"side_effect": requests.ConnectionError("refused")}, id="delete-transport-error"),
            pytest.param({"side_effect": None, "return_value": MagicMock(status_code=500)}, id="delete-http-500"),
        ],
    )
    def test_failed_cleanup_still_reports_the_verification_failure(self, emby, delete_outcome):
        emby.show_nothing = True
        emby.server.delete_emby_markers.configure_mock(**delete_outcome)
        with pytest.raises(PublishError, match="chapters don't show") as caught:
            _write(emby, [INTRO])
        assert caught.value.state is None
        emby.server.delete_emby_markers.assert_called_once_with("42")

    @pytest.mark.parametrize(
        ("delete_outcome", "error", "state"),
        [
            pytest.param(
                {"return_value": MagicMock(status_code=404, **{"json.side_effect": ValueError})},
                PublishError,
                Capability.NEEDS_PLUGIN,
                id="404-route",
            ),
            pytest.param(
                {"return_value": MagicMock(status_code=200, **{"json.return_value": {"Found": False}})},
                ItemNotFoundError,
                None,
                id="item-not-found",
            ),
            pytest.param({"return_value": MagicMock(status_code=503)}, PublishError, Capability.UNREACHABLE, id="503"),
            pytest.param(
                {"side_effect": requests.ConnectionError("refused")},
                PublishError,
                Capability.UNREACHABLE,
                id="transport-error",
            ),
        ],
    )
    def test_a_failed_delete_of_an_empty_set_is_an_error(self, emby, delete_outcome, error, state):
        emby.server.delete_emby_markers.configure_mock(**{"side_effect": None, **delete_outcome})
        with pytest.raises(error) as caught:
            _write(emby, [], previous=[INTRO])
        assert type(caught.value) is error and caught.value.state is state


class TestKeepEmbys:
    """ "When Emby has its own markers": Use ours (restore) sends ReplaceOwn; Keep Emby's leaves Emby's rows of a type."""

    @pytest.mark.parametrize("setting", ["restore", "keep_emby"])
    def test_emby_rows_on_a_first_publish_follow_the_setting(self, emby, setting):
        emby.rows += EMBY_INTRO
        publisher = _publisher(emby, setting)
        ours = _write(emby, [INTRO, CREDITS_TO_END], publisher=publisher)
        assert emby.replace_own == [setting == "restore"]
        if setting == "keep_emby":
            assert ours == [CREDITS_TO_END] and publisher.result.kept_types == frozenset({T.INTRO})
            assert emby.markers_shown() == [("IntroStart", 60_000), ("IntroEnd", 90_000), ("CreditsStart", 1_295_324)]
        else:
            assert ours == [INTRO, CREDITS_TO_END] and publisher.result.kept_types == frozenset()
            assert emby.markers_shown() == [("IntroStart", 126_771), ("IntroEnd", 157_068), ("CreditsStart", 1_295_324)]

    def test_a_type_left_undecided_for_embys_own_shows_the_same_but_isnt_stored_out_of_sight(self, emby):
        # The pipeline doesn't read a file for a type every server keeps its own of, so
        # that type reaches the write undecided. Emby shows the same; the plugin just holds no hidden copy of ours for
        # it, which it would have shown once Emby's own rows were gone (the next run reads the file then instead).
        def after(markers):
            fake = FakeEmby(emby.path)
            fake.rows += EMBY_INTRO
            publisher = _publisher(fake, "keep_emby")
            ours = _write(fake, markers, publisher=publisher)
            return (ours, fake.replace_own, fake.markers_shown(), publisher.result.kept_types), fake.stored

        decided, stored_when_decided = after([INTRO, CREDITS_TO_END])
        undecided, stored_when_undecided = after([CREDITS_TO_END])

        shown = [("IntroStart", 60_000), ("IntroEnd", 90_000), ("CreditsStart", 1_295_324)]
        assert decided == ([CREDITS_TO_END], [False], shown, frozenset({T.INTRO}))
        assert undecided == ([CREDITS_TO_END], [False], shown, frozenset())
        assert stored_when_decided == (1_267_710_000, 1_570_680_000, 12_953_240_000)
        assert stored_when_undecided == (None, None, 12_953_240_000)

    def test_kept_type_with_emby_rows_still_there_sends_nothing(self, emby):
        emby.rows += EMBY_INTRO
        publisher = _publisher(emby, "keep_emby")
        _write(emby, [INTRO, CREDITS_TO_END], publisher=publisher)
        emby.server.put_emby_markers.reset_mock()
        ours = _write(
            emby, [INTRO, CREDITS_TO_END], previous=[CREDITS_TO_END], kept_types={T.INTRO}, publisher=publisher
        )
        assert ours == [CREDITS_TO_END] and publisher.result.kept_types == frozenset({T.INTRO})
        emby.server.put_emby_markers.assert_not_called()
        assert publisher.result.changed is False
        assert publisher.shows("42", ours, kept_types=frozenset({T.INTRO})) is Shown.OURS

    def test_kept_type_emby_dropped_is_missing_and_ours_go_back(self, emby):
        emby.rows += EMBY_INTRO
        publisher = _publisher(emby, "keep_emby")
        _write(emby, [INTRO, CREDITS_TO_END], publisher=publisher)
        emby.rows = [r for r in emby.rows if r not in EMBY_INTRO]  # Emby removed its intro
        assert publisher.shows("42", [CREDITS_TO_END], kept_types=frozenset({T.INTRO})) is Shown.MISSING
        ours = _write(
            emby, [INTRO, CREDITS_TO_END], previous=[CREDITS_TO_END], kept_types={T.INTRO}, publisher=publisher
        )
        assert ours == [INTRO, CREDITS_TO_END] and publisher.result.kept_types == frozenset()

    def test_switching_to_use_ours_replaces_a_kept_type(self, emby):
        emby.rows += EMBY_INTRO
        _write(emby, [INTRO, CREDITS_TO_END], publisher=_publisher(emby, "keep_emby"))
        publisher = _publisher(emby, "restore")
        ours = _write(
            emby, [INTRO, CREDITS_TO_END], previous=[CREDITS_TO_END], kept_types={T.INTRO}, publisher=publisher
        )
        assert ours == [INTRO, CREDITS_TO_END] and publisher.result.kept_types == frozenset()
        assert emby.replace_own == [False, True]
        assert ("IntroStart", 60_000) not in emby.markers_shown()

    def test_the_saved_setting_is_read_at_write_time(self, emby):
        emby.rows += EMBY_INTRO
        live = {"setting": "restore"}

        def saved():
            return load_server(
                {"enabled": True, "library_ids": None, "emby": {"on_emby_redetect": live["setting"]}}, "emby"
            )

        publisher = _publisher(emby, "restore", settings_provider=saved)
        live["setting"] = "keep_emby"
        assert _write(emby, [INTRO], publisher=publisher) == []
        assert emby.replace_own == [False] and publisher.result.kept_types == frozenset({T.INTRO})

    def test_ours_written_back_for_a_kept_type_after_a_refresh_are_ours_again(self, emby):
        emby.rows += EMBY_INTRO
        publisher = _publisher(emby, "keep_emby")
        assert _write(emby, [INTRO, CREDITS_TO_END], publisher=publisher) == [CREDITS_TO_END]
        # "Replace all metadata" deletes every marker row; the plugin writes back what it stores, the kept intro too.
        emby.rows = [("Chapter", 0, "Chapter 1"), *_rows_for(emby.stored)]
        assert publisher.shows("42", [CREDITS_TO_END], kept_types=frozenset({T.INTRO})) is Shown.MISSING
        emby.server.put_emby_markers.reset_mock()
        ours = _write(
            emby, [INTRO, CREDITS_TO_END], previous=[CREDITS_TO_END], kept_types={T.INTRO}, publisher=publisher
        )
        assert ours == [INTRO, CREDITS_TO_END] and publisher.result.kept_types == frozenset()
        emby.server.put_emby_markers.assert_not_called()  # nothing to change on Emby, only the record
        assert publisher.shows("42", ours) is Shown.OURS

    def test_a_kept_intro_with_only_a_start_row_is_still_embys(self, emby):
        emby.rows += EMBY_INTRO[:1]  # another writer left an IntroStart without an IntroEnd
        publisher = _publisher(emby, "keep_emby")
        assert _write(emby, [INTRO, CREDITS_TO_END], publisher=publisher) == [CREDITS_TO_END]
        assert publisher.result.kept_types == frozenset({T.INTRO})
        assert publisher.shows("42", [CREDITS_TO_END], kept_types=frozenset({T.INTRO})) is Shown.OURS

    @pytest.mark.parametrize(("previous", "changed"), [([], False), ([OLD_INTRO], True)])
    def test_a_write_that_keeps_every_type_changes_nothing_unless_ours_were_there(self, emby, previous, changed):
        emby.rows += [*EMBY_INTRO, ("CreditsStart", 11_000_000_000, "Credits")]
        publisher = _publisher(emby, "keep_emby")
        assert _write(emby, [INTRO, CREDITS_TO_END], previous=previous, publisher=publisher) == []
        assert publisher.result.kept_types == frozenset({T.INTRO, T.CREDITS})
        assert publisher.result.changed is changed

    def test_rows_this_app_left_that_stay_are_never_taken_for_embys(self, emby):
        publisher = _publisher(emby, "keep_emby")
        _write(emby, [OLD_INTRO], publisher=publisher)
        emby.stored, emby.size = None, None
        real_apply = emby._apply
        emby._apply = lambda wanted, replace_own: real_apply(wanted, False)  # Emby ignores ReplaceOwn
        with pytest.raises(PublishError, match="chapters don't show"):
            _write(emby, [INTRO], previous=[OLD_INTRO], publisher=publisher)

    def test_rows_this_app_left_are_replaced_when_the_plugin_lost_its_store(self, emby):
        publisher = _publisher(emby, "keep_emby")
        _write(emby, [OLD_INTRO, CREDITS_TO_END], publisher=publisher)
        emby.stored, emby.size = None, None  # the plugin's store folder was removed; our rows stay on the item
        ours = _write(emby, [INTRO, CREDITS_TO_END], previous=[OLD_INTRO, CREDITS_TO_END], publisher=publisher)
        assert ours == [INTRO, CREDITS_TO_END] and publisher.result.kept_types == frozenset()
        assert emby.replace_own == [False, False, True, False]
        # The ReplaceOwn POST carries the whole set, not just the stale intro: Emby keeps none of these types, and a
        # POST carrying only the intro would take our credits row off the item until the POST after it put it back.
        replaced = emby.server.put_emby_markers.call_args_list[2].kwargs
        assert (replaced["intro_start_ticks"], replaced["credits_start_ticks"]) == (1_267_710_000, 12_953_240_000)
        assert emby.markers_shown() == [("IntroStart", 126_771), ("IntroEnd", 157_068), ("CreditsStart", 1_295_324)]
        assert emby.stored == (1_267_710_000, 1_570_680_000, 12_953_240_000)


OTHER_INTRO = Marker(T.INTRO, 127_900, 158_100, ("chapters",))  # within 2 s of INTRO
OTHER_CREDITS_EARLIER = Marker(T.CREDITS, 1_276_324, DUR + 10_000, ("chapters",))  # 19 s earlier: disagrees


@pytest.fixture
def versions(tmp_path):
    """Item 42 = S01E01 (321 bytes) and item 43 = its Extended cut (654 bytes), each listing both versions, 43 first."""
    mine, other = tmp_path / "S01E01.mkv", tmp_path / "S01E01 - Extended.mkv"
    mine.write_bytes(b"x" * 321)
    other.write_bytes(b"y" * 654)
    fake = FakeEmbyItems({"43": str(other), "42": str(mine)})
    fake.publisher = _publisher(fake)
    fake.mine, fake.other = str(mine), str(other)
    return fake


def _write_item(fake, item_id, markers, previous=(), path=None):
    return fake.publisher.write(item_id, list(markers), previous=None if previous is None else list(previous),
                                duration_ms=DUR, canonical_path=path or fake.items[item_id].path)  # fmt: skip


class TestVersions:
    """Emby's player shows the chapters of the version playing: each version is an item published on its own."""

    def test_each_version_gets_its_own_decision_with_its_own_file_size(self, versions):
        assert versions.items["42"].versions[0] == (versions.other, "43")  # the item's own file isn't listed first
        assert _write_item(versions, "42", [INTRO, CREDITS_TO_END]) == [INTRO, CREDITS_TO_END]
        assert versions.server.put_emby_markers.call_args.args == ("42",)
        assert versions.server.put_emby_markers.call_args.kwargs["file_size"] == 321
        assert _write_item(versions, "43", [OTHER_INTRO, OTHER_CREDITS_EARLIER]) == [OTHER_INTRO, OTHER_CREDITS_EARLIER]
        assert versions.server.put_emby_markers.call_args.args == ("43",)
        assert versions.server.put_emby_markers.call_args.kwargs["file_size"] == 654
        assert versions.items["42"].markers_shown() == [
            ("IntroStart", 126_771), ("IntroEnd", 157_068), ("CreditsStart", 1_295_324),
        ]  # fmt: skip
        assert versions.items["43"].markers_shown() == [
            ("IntroStart", 127_900), ("IntroEnd", 158_100), ("CreditsStart", 1_276_324),
        ]  # fmt: skip
        assert versions.publisher.result.item_files is None

    def test_a_version_never_decided_doesnt_hold_back_the_other(self, versions):
        assert _write_item(versions, "42", [INTRO], previous=[]) == [INTRO]
        versions.server.delete_emby_markers.assert_not_called()
        assert versions.items["43"].markers_shown() == []

    def test_a_file_emby_lists_as_another_versions_item_is_refused(self, versions):
        # The job found item 42 for the Extended file: its markers belong on item 43, whose chapters play with it.
        with pytest.raises(PublishError, match="This file is Emby item 43, another version of item 42") as caught:
            _write_item(versions, "42", [INTRO], path=versions.other)
        assert caught.value.state is None
        versions.server.put_emby_markers.assert_not_called()

    @pytest.mark.parametrize(
        "own_version",
        [
            pytest.param(("/elsewhere/a.mkv", "42"), id="no-version-is-this-file"),
            # Emby lists this file but names no item for it, so it can't be confirmed as item 42's own version.
            pytest.param(("MINE", None), id="this-file-without-an-item-id"),
        ],
    )
    def test_a_file_that_is_none_of_the_items_versions_is_not_in_the_library(self, versions, own_version):
        path, version_id = own_version
        versions.items["42"].versions = [
            (versions.items["42"].path if path == "MINE" else path, version_id),
            ("/elsewhere/b.mkv", "43"),
        ]
        with pytest.raises(ItemNotFoundError) as caught:
            _write_item(versions, "42", [INTRO])
        assert str(caught.value) == (
            "Emby doesn't show which of this item's versions is this file yet; if the file is already in Emby's "
            "library, check this server's path mappings"
        )
        versions.server.put_emby_markers.assert_not_called()

    @pytest.mark.parametrize("version_id", ["42", None], ids=["own-id", "no-item-id"])
    def test_one_file_is_the_item_the_job_found_even_when_its_path_doesnt_map_back(self, emby, version_id):
        emby.versions = [("/server/view/S01E01.mkv", version_id)]
        assert _write(emby, [INTRO]) == [INTRO]
        assert emby.server.put_emby_markers.call_args.kwargs["file_size"] == 321

    def test_an_unreadable_item_fails_without_writing(self, versions):
        versions.server.get_chapters_and_versions.side_effect = lambda item_id: None
        with pytest.raises(PublishError, match="Couldn't read this Emby item") as caught:
            _write_item(versions, "42", [INTRO])
        assert caught.value.state is None
        versions.server.put_emby_markers.assert_not_called()

    def test_read_back_ignores_item_files(self, versions):
        ours = _write_item(versions, "42", [INTRO])
        versions.server.reset_mock()
        assert versions.publisher.shows("42", ours, item_files=("/elsewhere/a.mkv",)) is Shown.OURS
        versions.server.get_chapters_and_versions.assert_not_called()
        assert versions.server.get_chapter_markers.call_count == 1


class TestShows:
    def test_ours_missing_and_replaced(self, emby):
        _write(emby, [INTRO, CREDITS_TO_END])
        assert emby.publisher.shows("42", [INTRO, CREDITS_TO_END]) is Shown.OURS
        emby.rows = [("Chapter", 0, "Chapter 1"), *EMBY_INTRO, ("CreditsStart", 12_953_240_000, "Credits")]
        assert emby.publisher.shows("42", [INTRO, CREDITS_TO_END]) is Shown.REPLACED
        emby.rows = [("Chapter", 0, "Chapter 1")]
        assert emby.publisher.shows("42", [INTRO]) is Shown.MISSING

    def test_credits_are_compared_by_their_start(self, emby):
        _write(emby, [CREDITS_EARLY])
        assert emby.publisher.shows("42", [CREDITS_EARLY]) is Shown.OURS
        assert emby.publisher.shows("42", [Marker(T.CREDITS, 1_250_001, DUR, ())]) is Shown.REPLACED

    def test_a_second_intro_beside_ours_is_not_ours(self, emby):
        _write(emby, [INTRO])
        emby.rows = sorted([*emby.rows, *EMBY_INTRO], key=lambda r: r[1])
        assert emby.publisher.shows("42", [INTRO]) is Shown.MISSING

    def test_kept_types_whose_plugin_store_cant_be_read_are_unknown(self, emby):
        emby.rows += EMBY_INTRO
        publisher = _publisher(emby, "keep_emby")
        _write(emby, [INTRO], publisher=publisher)
        emby.server.get_emby_marker_state.side_effect = lambda item_id: None
        assert publisher.shows("42", [], kept_types=frozenset({T.INTRO})) is None

    def test_unreadable_chapters_are_unknown(self, emby):
        emby.server.get_chapter_markers.side_effect = None
        emby.server.get_chapter_markers.return_value = None
        assert emby.publisher.shows("42", [INTRO]) is None


class TestNativeCreditsEnd:
    """The credits end a server with the plugin's native credits support keeps, against the legacy start-only rows."""

    SPAN = Marker(T.CREDITS, 100_000, 120_000, ())
    SECOND = Marker(T.CREDITS, 500_000, 520_000, ())
    START = {"marker_type": "CreditsStart", "start_ms": 100_000}
    END = {"marker_type": "CreditsEnd", "start_ms": 120_000}
    CHAPTER = {"marker_type": "Chapter", "start_ms": 0}

    def test_the_payload_carries_a_credits_end_only_when_native(self):
        assert "credits_end_ticks" not in _post_body([self.SPAN], 42)
        assert _post_body([self.SPAN], 42, native=True)["credits_end_ticks"] == 1_200_000_000

    def test_native_readback_requires_the_real_end(self):
        assert _shows([self.START], [self.SPAN], T.CREDITS)
        assert not _shows([self.START], [self.SPAN], T.CREDITS, native=True)
        assert _shows([self.START, self.END], [self.SPAN], T.CREDITS, native=True)
        assert not _shows([self.START, dict(self.END, start_ms=90_000)], [self.SPAN], T.CREDITS, native=True)
        assert not _shows([self.START, dict(self.END, start_ms=125_000)], [self.SPAN], T.CREDITS, native=True)
        assert not _shows([self.START, self.END, self.END], [self.SPAN], T.CREDITS, native=True)

    def test_the_plugins_rows_are_filtered_only_as_a_complete_pair(self):
        state = {
            "intro_start_ticks": None,
            "intro_end_ticks": None,
            "credits_start_ticks": 1_000_000_000,
            "credits_end_ticks": 1_200_000_000,
        }
        assert without_plugin_rows([self.CHAPTER, self.START, self.END], state) == [self.CHAPTER]
        assert without_plugin_rows([self.CHAPTER, self.START], state) == [self.CHAPTER, self.START]
        no_end = dict(state, credits_end_ticks=None)
        assert without_plugin_rows([self.CHAPTER, self.START, self.END], no_end) == [self.CHAPTER, self.END]

    def test_several_spans_publish_the_first_start_and_its_end(self):
        body = _post_body([self.SECOND, self.SPAN], 42, native=True)
        assert body["credits_start_ticks"] == 1_000_000_000
        assert body["credits_end_ticks"] == 1_200_000_000

    def test_several_spans_read_back_against_the_first_span(self):
        spans = [self.SPAN, self.SECOND]
        assert _shows([self.START, self.END], spans, T.CREDITS, native=True)
        assert _shows([self.START, self.END], spans[::-1], T.CREDITS, native=True)
        assert not _shows([self.START, dict(self.END, start_ms=520_000)], spans, T.CREDITS, native=True)

    def test_the_note_says_one_span_when_native_and_names_an_early_end_only_on_legacy(self):
        assert credits_note([self.SPAN, self.SECOND], 900_000, native=True) == ONE_CREDITS_SPAN_NOTE
        assert credits_note([self.SPAN], 900_000, native=True) == ""
        assert credits_note([self.SPAN], 900_000) == CREDITS_BEFORE_END_NOTE

    def test_the_inspector_expects_one_credits_span_on_emby(self):
        expected = _expected(ServerType.EMBY, [self.SECOND, self.SPAN], (), 900_000)
        assert [(e["start_ms"], e["end_ms"]) for e in expected if e["type"] == "credits"] == [(100_000, 120_000)]
