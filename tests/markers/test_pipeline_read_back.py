"""Reading back what a server shows before an unchanged file is called up to date."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.marker_types import Marker, Source
from media_preview_generator.markers import (
    pipeline,
    pipeline_context,
)
from media_preview_generator.markers.outcomes import (
    FileOutcome,
    ServerStatus,
)
from media_preview_generator.markers.pipeline import check_item
from media_preview_generator.plex_db import database
from media_preview_generator.plex_db.errors import Capability, PublishError
from media_preview_generator.plex_db.plan import Shown
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import (
    ready_publisher,
    ready_publisher_for,
)
from tests.markers.older_build_rows import forget_item_state
from tests.markers.pipeline_helpers import (
    CHAPTERS_BOTH,
    CREDITS_CH,
    DUR,
    INTRO_CH,
    T,
    _ctx,
    _item,
    _probe,
    _registry,
    _rows,
    _run,
    detector_answer,
    short_path_lock_slice,  # noqa: F401 - fixtures
)
from tests.markers.store_seeds import lock_marker

P, J = ServerType.PLEX, ServerType.JELLYFIN


class TestReadBackVerify:
    """Before an unchanged file is "Up to date" on a server, the server is asked whether it still shows ours."""

    @staticmethod
    def _published_then_checked(store, media, stype, shows, *, redetect="restore"):
        reg = _registry(media, stype)
        sid = f"{stype.value}-1"
        if stype is ServerType.PLEX:
            reg.configs_by_id[sid].markers["plex"]["on_plex_redetect"] = redetect
        pub = ready_publisher_for(stype)
        _run(_ctx(store, reg), media, {sid: pub}, probe=_probe(CHAPTERS_BOTH))
        if isinstance(shows, Exception):
            pub.shows.side_effect = shows
        else:
            pub.shows.return_value = shows
        pub.write_fields["changed"] = True
        out, _ = _run(_ctx(store, reg), media, {sid: pub})
        return pub, out.publisher_rows[0], out

    # Plex takes every row; Jellyfin only the rows that differ by how the item is read (no keep mode, no versions).
    @pytest.mark.parametrize(
        ("stype", "shows", "redetect", "status", "message", "writes"),
        [
            (P, Shown.OURS, "restore", ServerStatus.UP_TO_DATE, "Up to date", 1),
            (P, None, "restore", ServerStatus.UP_TO_DATE, "Up to date", 1),  # couldn't be read
            (P, RuntimeError("HTTP 500"), "restore", ServerStatus.UP_TO_DATE, "Up to date", 1),
            (P, Shown.MISSING, "restore", ServerStatus.WRITTEN, "2 marker(s)", 2),
            (P, Shown.MISSING, "keep_plex", ServerStatus.WRITTEN, "2 marker(s)", 2),
            (P, Shown.REPLACED, "restore", ServerStatus.WRITTEN, "2 marker(s)", 2),
            # Whether Plex's own markers are kept is the publisher's call in its write (see the kept tests below).
            (P, Shown.REPLACED, "keep_plex", ServerStatus.WRITTEN, "2 marker(s)", 2),
            (P, Shown.VERSIONS_CHANGED, "restore", ServerStatus.WRITTEN, "2 marker(s)", 2),
            (J, Shown.OURS, "restore", ServerStatus.UP_TO_DATE, "Up to date", 1),
            (J, None, "restore", ServerStatus.UP_TO_DATE, "Up to date", 1),
            (J, Shown.MISSING, "restore", ServerStatus.WRITTEN, "2 marker(s)", 2),
            (J, Shown.REPLACED, "restore", ServerStatus.WRITTEN, "2 marker(s)", 2),
        ],
        ids=[
            "plex-ours",
            "plex-unreadable",
            "plex-read-raises",
            "plex-missing",
            "plex-missing-keep",
            "plex-replaced",
            "plex-replaced-keep",
            "plex-versions-changed",
            "jellyfin-ours",
            "jellyfin-unreadable",
            "jellyfin-missing",
            "jellyfin-replaced",
        ],
    )
    def test_matrix(self, store, media, stype, shows, redetect, status, message, writes):
        pub, row, out = self._published_then_checked(store, media, stype, shows, redetect=redetect)
        files = ("/plex/item-7.mkv",) if stype is ServerType.PLEX else None  # Jellyfin item ids are per version
        assert (row["status"], row["message"]) == (status.value, message)
        assert pub.write.call_count == writes
        assert [(c.args, c.kwargs) for c in pub.shows.call_args_list] == [
            ((f"item-{stype.value}-1", [INTRO_CH, CREDITS_CH]), {"kept_types": frozenset(), "item_files": files})
        ]
        # A read that failed is still "Up to date", but the job says it couldn't check.
        assert row.get("read_back_failed", False) is (shows is None or isinstance(shows, Exception))
        assert "verify_later" not in row
        if writes == 2:
            assert pub.write.call_args.kwargs["previous"] == [INTRO_CH, CREDITS_CH]
            assert out.outcome_key == FileOutcome.PUBLISHED.value

    @staticmethod
    def _keeping(pub, kept, shown, *, changed):
        def write(item_id, markers, **kwargs):
            ours = [m for m in markers if m.type in shown]
            return pub.answer(ours, changed=changed, kept_types=frozenset(kept))

        pub.write.side_effect = write

    @pytest.mark.parametrize("redetect", ["keep_plex", "restore"])
    def test_types_the_publisher_keeps_are_recorded_reported_and_passed_back(self, store, media, redetect):
        reg = _registry(media, ServerType.PLEX)
        reg.configs_by_id["plex-1"].markers["plex"]["on_plex_redetect"] = redetect
        pub = ready_publisher()
        _run(_ctx(store, reg), media, {"plex-1": pub}, probe=_probe(CHAPTERS_BOTH))
        pub.shows.return_value = Shown.REPLACED
        self._keeping(pub, {T.CREDITS}, {T.INTRO}, changed=False)

        first, _ = _run(_ctx(store, reg), media, {"plex-1": pub})

        assert pub.write.call_args.kwargs["kept_types"] == frozenset()
        assert (first.publisher_rows[0]["status"], first.publisher_rows[0]["message"]) == (
            ServerStatus.UP_TO_DATE.value,
            "Keeping Plex's credits",
        )
        item = store.get_item_publish_state("plex-1", "item-plex-1")
        assert (item.markers, item.kept_types) == ((INTRO_CH,), {T.CREDITS})

        pub.shows.return_value = Shown.OURS
        second, _ = _run(_ctx(store, reg), media, {"plex-1": pub})

        assert pub.shows.call_args.args == ("item-plex-1", [INTRO_CH])
        assert pub.shows.call_args.kwargs == {"kept_types": {T.CREDITS}, "item_files": ("/plex/item-7.mkv",)}
        if redetect == "keep_plex":
            assert pub.write.call_count == 2
            assert (second.publisher_rows[0]["status"], second.publisher_rows[0]["message"]) == (
                ServerStatus.UP_TO_DATE.value,
                "Keeping Plex's credits",
            )
        else:
            # Switched to restore: the kept credits go through the publisher again, which puts ours back.
            assert pub.write.call_count == 3
            assert pub.write.call_args.kwargs["kept_types"] == {T.CREDITS}

    @pytest.mark.parametrize(
        ("kept", "shown", "changed", "status", "message"),
        [
            ({T.CREDITS}, {T.INTRO}, True, ServerStatus.WRITTEN, "1 marker(s); keeping Plex's credits"),
            (
                {T.CREDITS},
                set(),
                True,
                ServerStatus.WRITTEN,
                "Cleared this app's markers from this server; keeping Plex's credits",
            ),
            ({T.INTRO, T.CREDITS}, set(), False, ServerStatus.UP_TO_DATE, "Keeping Plex's intro and credits"),
            (
                {T.INTRO, T.CREDITS},
                set(),
                True,
                ServerStatus.WRITTEN,
                "Cleared this app's markers from this server; keeping Plex's intro and credits",
            ),
            (set(), {T.INTRO, T.CREDITS}, True, ServerStatus.WRITTEN, "2 marker(s)"),
        ],
        ids=["written", "intro-not-shown", "all-kept", "cleared", "none-kept"],
    )
    def test_file_row_names_the_kept_types(self, store, media, kept, shown, changed, status, message):
        reg = _registry(media, ServerType.PLEX)
        pub = ready_publisher()
        self._keeping(pub, kept, shown, changed=changed)
        out, _ = _run(_ctx(store, reg), media, {"plex-1": pub}, probe=_probe(CHAPTERS_BOTH))
        assert (out.publisher_rows[0]["status"], out.publisher_rows[0]["message"]) == (status.value, message)
        assert store.get_item_publish_state("plex-1", "item-plex-1").kept_types == kept

    @pytest.mark.parametrize(
        ("stype", "setting", "writes"),
        [
            (ServerType.PLEX, "keep_plex", 2),
            (ServerType.PLEX, "restore", 3),
            (ServerType.EMBY, "keep_emby", 2),
            (ServerType.EMBY, "restore", 3),
        ],
    )
    def test_each_vendors_keep_setting_holds_or_releases_kept_types(self, store, media, stype, setting, writes):
        reg = _registry(media, stype)
        sid = f"{stype.value}-1"
        vendor = "Plex" if stype is ServerType.PLEX else "Emby"
        pub = ready_publisher_for(stype)
        _run(_ctx(store, reg), media, {sid: pub}, probe=_probe(CHAPTERS_BOTH))
        pub.shows.return_value = Shown.REPLACED
        self._keeping(pub, {T.CREDITS}, {T.INTRO}, changed=False)
        first, _ = _run(_ctx(store, reg), media, {sid: pub})
        assert first.publisher_rows[0]["message"] == f"Keeping {vendor}'s credits"

        block = "plex" if stype is ServerType.PLEX else "emby"
        key = "on_plex_redetect" if stype is ServerType.PLEX else "on_emby_redetect"
        reg.configs_by_id[sid].markers.setdefault(block, {})[key] = setting
        pub.shows.return_value = Shown.OURS
        second, _ = _run(_ctx(store, reg), media, {sid: pub})

        assert pub.write.call_count == writes
        if writes == 3:  # released: the kept credits go through the publisher again
            assert pub.write.call_args.kwargs["kept_types"] == {T.CREDITS}
        else:
            assert second.publisher_rows[0]["message"] == f"Keeping {vendor}'s credits"

    @pytest.mark.parametrize("publisher", ["plex_db", "emby_bridge"])
    def test_nothing_decided_on_an_item_of_kept_types_only_goes_through_the_write(self, store, media, publisher):
        # Emby's plugin still stores ours for a kept type; a Plex record left holding one is drift on every Check
        # servers run. The real Plex publisher sends nothing to Plex's DB then (test_publisher_contract).
        stype = ServerType.PLEX if publisher == "plex_db" else ServerType.EMBY
        sid = f"{stype.value}-1"
        reg = _registry(media, stype)
        pub = ready_publisher(publisher)
        self._keeping(pub, {T.INTRO, T.CREDITS}, set(), changed=True)
        _run(_ctx(store, reg), media, {sid: pub}, probe=_probe(CHAPTERS_BOTH))
        assert store.get_item_publish_state(sid, f"item-{sid}").kept_types == {T.INTRO, T.CREDITS}
        pub.write.side_effect = pub.succeed
        off = {"sources": [{"id": "theintrodb", "enabled": True}], "detect": {"intro": False, "credits": False}}

        _run(_ctx(store, reg, settings_raw=off), media, {sid: pub}, probe=_probe(CHAPTERS_BOTH))

        assert pub.write.call_count == 2
        call = pub.write.call_args
        assert call.args == (f"item-{sid}", []) and call.kwargs["previous"] == []
        assert call.kwargs["kept_types"] == {T.INTRO, T.CREDITS}
        assert store.get_item_publish_state(sid, f"item-{sid}").kept_types == frozenset()

    @pytest.mark.parametrize(
        ("kept", "shown", "changed", "status", "message"),
        [
            (set(), {T.INTRO, T.CREDITS}, True, ServerStatus.WRITTEN, "2 marker(s); Emby skips to the end of the file"),
            (set(), {T.INTRO, T.CREDITS}, False, ServerStatus.UP_TO_DATE, "Up to date; Emby skips to the end of the file"),
            ({T.INTRO}, {T.CREDITS}, True, ServerStatus.WRITTEN, "1 marker(s); keeping Emby's intro; Emby skips to the end of the file"),
        ],
        ids=["written", "unchanged", "kept"],
    )  # fmt: skip
    def test_a_note_for_markers_the_server_shows_differently_reaches_the_row(
        self, store, media, kept, shown, changed, status, message
    ):
        reg = _registry(media, ServerType.EMBY)
        emby = ready_publisher("emby_bridge")
        emby.projection_note.side_effect = lambda ms, **kw: (
            "Emby skips to the end of the file" if any(m.type is T.CREDITS for m in ms) else ""
        )
        self._keeping(emby, kept, shown, changed=changed)
        out, _ = _run(_ctx(store, reg), media, {"emby-1": emby}, probe=_probe(CHAPTERS_BOTH))
        row = out.publisher_rows[0]
        assert (row["status"], row["message"]) == (status.value, message)
        call = emby.projection_note.call_args
        assert call.args == ([m for m in (INTRO_CH, CREDITS_CH) if m.type in shown],)
        assert call.kwargs == {"duration_ms": DUR}

    def test_a_kept_type_is_kept_after_a_failed_write(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        pub = ready_publisher()
        self._keeping(pub, {T.CREDITS}, {T.INTRO}, changed=True)
        _run(_ctx(store, reg), media, {"plex-1": pub}, probe=_probe(CHAPTERS_BOTH))
        pub.write.side_effect = PublishError("Plex is busy", state=Capability.UNREACHABLE)
        os.utime(media, ns=(4, 4))
        _run(_ctx(store, reg), media, {"plex-1": pub}, probe=_probe(CHAPTERS_BOTH))
        assert store.get_item_publish_state("plex-1", "item-plex-1").kept_types == {T.CREDITS}
        self._keeping(pub, {T.CREDITS}, {T.INTRO}, changed=False)
        _run(_ctx(store, reg), media, {"plex-1": pub}, probe=_probe(CHAPTERS_BOTH))
        assert pub.write.call_args.kwargs["kept_types"] == {T.CREDITS}

    def test_nothing_of_ours_on_the_item_is_not_read_back(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        off = {"sources": [{"id": "theintrodb", "enabled": True}], "detect": {"intro": False, "credits": False}}
        cleared, _ = _run(_ctx(store, reg, settings_raw=off), media, {"plex-1": plex})
        assert cleared.publisher_rows[0]["message"] == "Cleared this app's markers from this server"
        again, _ = _run(_ctx(store, reg, settings_raw=off), media, {"plex-1": plex})
        assert again.publisher_rows[0]["status"] == ServerStatus.UP_TO_DATE.value
        plex.shows.assert_not_called()  # the item record holds nothing of ours to look for
        assert plex.write.call_count == 2  # nor is it written to record the item's versions
        assert "read_back_failed" not in again.publisher_rows[0]

    @pytest.mark.parametrize(
        ("history", "verify_later"),
        [("new", False), ("unchanged", False), ("replaced", True), ("replaced-no-op", True)],
    )
    def test_a_replaced_files_rows_ask_for_a_later_check(self, store, media, history, verify_later):
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        if history != "new":
            _run(_ctx(store, reg), media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        if history.startswith("replaced"):
            os.utime(media, ns=(7, 7))
        if history == "replaced":
            jf.write_fields["changed"] = True
        out, _ = _run(_ctx(store, reg), media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        row = out.publisher_rows[0]
        assert row.get("verify_later", False) is verify_later
        expected = ServerStatus.UP_TO_DATE if history in ("unchanged", "replaced-no-op") else ServerStatus.WRITTEN
        assert row["status"] == expected.value

    def test_a_replaced_file_a_worker_finishes_asks_for_a_later_check(self, store, media):
        # The checking stage stores the new file before it hands it to a worker (here credit text, checking the
        # chapter); the worker's stage still publishes a replaced file and says so.
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        spec = pipeline_context.LocalDetectorSpec(
            Source.CREDITS_TEXT,
            frozenset({T.CREDITS}),
            MagicMock(return_value=detector_answer()),
            reads_every_answer=True,
        )
        _run(
            _ctx(store, reg, detectors=(spec,)), media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH), stage="process"
        )
        os.utime(media, ns=(7, 7))
        ctx = _ctx(store, reg, detectors=(spec,))
        handed_on, _ = _run(ctx, media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        assert handed_on is None
        out, _ = _run(ctx, media, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH), stage="process")
        assert out.publisher_rows[0].get("verify_later") is True
        assert not ctx._replaced_at_start  # dropped with the file's outcome

    def test_a_replaced_file_that_waits_asks_for_no_later_check(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        os.utime(media, ns=(7, 7))
        reg.get("plex-1").resolve_remote_path_to_item_id.return_value = None
        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert out.publisher_rows[0]["status"] == ServerStatus.WAITING.value
        assert "verify_later" not in out.publisher_rows[0]


class TestReadBackVersions:
    def test_read_back_passes_the_item_files_recorded_at_the_last_write(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()

        plex.write_fields["item_files"] = ("/plex/a.mkv", "/plex/b.mkv")
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        row = store.get_item_publish_state("plex-1", "item-plex-1")
        assert row.item_files == ("/plex/a.mkv", "/plex/b.mkv")
        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert plex.shows.call_args.args == ("item-plex-1", [INTRO_CH, CREDITS_CH])
        assert plex.shows.call_args.kwargs == {"kept_types": frozenset(), "item_files": ("/plex/a.mkv", "/plex/b.mkv")}
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value


class TestAOneVersionPlexItemShowingOtherTimes:
    """The Plex publisher used to keep what a one-version item showed when a decision moved by under 2 s
    (intros ended at 113.0 s where 110.5-112.4 s was decided). The decision
    didn't change since, so its publish basis still matches: the next run publishes again instead of "Up to date"."""

    SHOWN_INTRO = Marker(T.INTRO, 126_771, 158_000, ("chapters",))

    def _published_as(self, store, media, shown, files):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()

        def write(item_id, markers, **kwargs):
            return plex.answer(shown, item_files=files)

        plex.write.side_effect = write
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert store.get_item_publish_state("plex-1", "item-plex-1").markers == tuple(shown)
        plex.write.side_effect = plex.succeed
        return reg, plex

    def test_a_one_version_item_showing_other_times_is_published_again(self, store, media):
        reg, plex = self._published_as(store, media, [self.SHOWN_INTRO, CREDITS_CH], ("/plex/a.mkv",))

        outs = [_run(_ctx(store, reg), media, {"plex-1": plex})[0] for _ in range(2)]

        assert plex.write.call_count == 2  # once more, then up to date
        assert plex.write.call_args.args == ("item-plex-1", [INTRO_CH, CREDITS_CH])
        assert plex.write.call_args.kwargs["previous"] == [self.SHOWN_INTRO, CREDITS_CH]
        assert store.get_item_publish_state("plex-1", "item-plex-1").markers == (INTRO_CH, CREDITS_CH)
        assert [o.outcome_key for o in outs] == [FileOutcome.PUBLISHED.value, FileOutcome.UP_TO_DATE.value]
        assert plex.shows.call_count == 1

    @pytest.mark.parametrize(
        ("shown", "files"),
        [
            (
                [SHOWN_INTRO, CREDITS_CH],
                ("/plex/a.mkv", "/plex/b.mkv"),
            ),  # another version: the item keeps agreeing times
            ([INTRO_CH, CREDITS_CH], ("/plex/a.mkv",)),  # shows what was decided
        ],
        ids=["two-versions", "same-times"],
    )
    def test_otherwise_the_item_is_up_to_date_without_a_write(self, store, media, shown, files):
        reg, plex = self._published_as(store, media, shown, files)

        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex})

        assert plex.write.call_count == 1
        assert plex.shows.call_count == 1
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value


class TestRealPlexPublisher:
    @pytest.fixture
    def real_plex(self, media, tmp_path, monkeypatch, plex_holds_the_database):
        """A ready Plex over a 1.43 database file holding ``media`` as item 7."""
        from tests.markers.plex_db_fixture import PLEX_VERSION, _make_db

        folder = tmp_path / "Plex Media Server"
        db = str(_make_db(folder, parts=((media, None),)))
        monkeypatch.setattr(database, "filesystem_type", lambda _path, **_kw: "ext4")
        reg = _registry(media, ServerType.PLEX)
        cfg = reg.configs_by_id["plex-1"]
        cfg.output = {"plex_config_folder": str(folder)}
        server = reg.get("plex-1")
        server.resolve_remote_path_to_item_id.return_value = "7"
        server.get_server_status.return_value = {"plex_pass": True, "version": PLEX_VERSION}
        return SimpleNamespace(registry=reg, server=server, config=cfg, db=db)

    def test_a_job_writes_without_asking_plex_for_its_own_detection_settings(self, store, media, real_plex):
        # The real factory and PlexMarkerPublisher against a Plex 1.43 database file: Plex's detection settings are
        # for the Edit dialog, and each job's capability check would otherwise ask Plex for them too.
        from tests.markers.plex_db_fixture import _served

        reg, server, db = real_plex.registry, real_plex.server, real_plex.db
        with patch.object(pipeline, "probe_media", return_value=_probe(CHAPTERS_BOTH)):
            out = check_item(_item(media), ctx=_ctx(store, reg))
        assert _rows(out)["plex-1"]["status"] == ServerStatus.WRITTEN.value
        assert [row[0] for row in _served(db)] == ["intro", "credits"]
        server.get_server_status.assert_called_with()  # the capability check did reach Plex
        server.get_marker_detection_prefs.assert_not_called()

    @pytest.mark.parametrize("left_by", ["plex", "a-run-before-this-fix"])
    def test_a_run_puts_back_an_episode_of_a_multi_episode_file_missing_its_markers(
        self, store, media, real_plex, left_by
    ):
        # One file, two episode items (each with its own copy of the part); the item id the job carries is the first.
        from tests.markers.plex_db_fixture import _add_item, _exec, _served

        reg, db = real_plex.registry, real_plex.db
        _exec(db, "UPDATE metadata_items SET library_section_id=1 WHERE id=7")
        second_part = _add_item(db, 8, [media])[0]

        def run() -> dict:
            with patch.object(pipeline, "probe_media", return_value=_probe(CHAPTERS_BOTH)):
                return _rows(check_item(_item(media), ctx=_ctx(store, reg)))["plex-1"]

        assert run()["status"] == ServerStatus.WRITTEN.value
        assert [row[0] for row in _served(db, 8)] == [row[0] for row in _served(db, 7)] == ["intro", "credits"]
        episode = store.get_item_publish_state("plex-1", "8")
        assert (episode.status, [m.type for m in episode.markers]) == ("written", [T.INTRO, T.CREDITS])
        assert episode.item_files == store.get_item_publish_state("plex-1", "7").item_files == (media,)
        _exec(db, "DELETE FROM taggings WHERE metadata_item_id=8")
        _exec(db, "UPDATE media_parts SET extra_data=NULL WHERE id=?", second_part)
        if left_by == "a-run-before-this-fix":
            # It wrote the first episode only, and kept no record of the second.
            forget_item_state(store, "8")

        assert run()["status"] == ServerStatus.WRITTEN.value
        assert [row[0] for row in _served(db, 8)] == ["intro", "credits"]
        assert run()["status"] == ServerStatus.UP_TO_DATE.value

    @pytest.mark.parametrize("release", ["set-to-use-ours", "locked"])
    def test_plexs_own_intro_kept_on_the_second_episode_only_goes_back_to_ours_when_released(
        self, store, media, real_plex, release
    ):
        from media_preview_generator.plex_db.codec import encode_extra_data
        from tests.markers.plex_db_fixture import (
            INTRO_ROW_EXTRA,
            NATIVE_INTROS,
            _add_item,
            _exec,
            _insert_taggings,
            _served,
            _set_part_extra,
        )

        reg, cfg, db = real_plex.registry, real_plex.config, real_plex.db
        _exec(db, "UPDATE metadata_items SET library_section_id=1 WHERE id=7")
        second_part = _add_item(db, 8, [media])[0]
        _insert_taggings(db, (8, 563, 0, "intro", 990, 29_306, INTRO_ROW_EXTRA))  # Plex's own, on episode 2 only
        _set_part_extra(db, second_part, encode_extra_data({"pv:intros": NATIVE_INTROS}))
        cfg.markers["plex"]["on_plex_redetect"] = "keep_plex"

        def run() -> dict:
            with patch.object(pipeline, "probe_media", return_value=_probe(CHAPTERS_BOTH)):
                return _rows(check_item(_item(media), ctx=_ctx(store, reg)))["plex-1"]

        assert run()["status"] == ServerStatus.WRITTEN.value
        assert _served(db, 8)[0] == ("intro", 990, 29_306)
        assert store.get_item_publish_state("plex-1", "8").kept_types == {T.INTRO}
        assert run()["status"] == ServerStatus.UP_TO_DATE.value

        if release == "locked":
            lock_marker(
                store,
                store.get_file(media).id,
                (Marker(T.INTRO, INTRO_CH.start_ms, INTRO_CH.end_ms, ("user",), locked=True),),
            )
        else:
            cfg.markers["plex"]["on_plex_redetect"] = "restore"
        assert run()["status"] == ServerStatus.WRITTEN.value
        assert _served(db, 8)[0] == _served(db, 7)[0] == ("intro", INTRO_CH.start_ms, INTRO_CH.end_ms)
        assert store.get_item_publish_state("plex-1", "8").kept_types == frozenset()
        assert run()["status"] == ServerStatus.UP_TO_DATE.value
