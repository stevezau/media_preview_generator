"""The season payload, the servers a file's own markers go to, and the sharing field."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from media_preview_generator.markers import inspect
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.models import Candidate, FileIdentity, Marker, MediaIds, Source
from media_preview_generator.servers.base import Library, ServerType
from tests.markers.fakes import server_config
from tests.markers.inspect_helpers import (  # noqa: F401 - fixtures
    CONFIRMED,
    CREDITS,
    CREDITS_TEXT,
    CURRENT,
    DURATION,
    INTRO,
    KEPT_REASON,
    OLDER,
    PATH,
    PLEX_CREDITS,
    PLEX_INTRO,
    RECAP,
    T,
    _answer_version,
    _decided,
    _keeping_plex,
    _known_file,
    _none,
    _plex_markers,
    _plex_rows,
    _published,
    _registry,
    factory,
    store,
)


class TestSeasonPayload:
    @pytest.fixture
    def season(self, tmp_path, store):
        folder = tmp_path / "media" / "tv" / "Show (2020) {tvdb-1}" / "Season 01"
        folder.mkdir(parents=True)
        paths = []
        for e in (1, 2, 3):
            p = folder / f"Show (2020) - S01E{e:02d}.mkv"
            p.write_bytes(b"x")
            paths.append(str(p))
        (folder / "Show (2020) - S01E01-sample.mkv").write_bytes(b"x")
        root = str(tmp_path / "media")
        reg = _registry(
            server_config("plex-1", ServerType.PLEX, root=root),
            server_config("jf-1", ServerType.JELLYFIN, root=root, markers={"enabled": False, "library_ids": None}),
        )
        return SimpleNamespace(folder=str(folder), paths=paths, root=root, reg=reg, store=store)

    @staticmethod
    def _decide(store, path, intro=None, *, credits_proposed=False, evidence=()):
        st = os.stat(path)
        rec = store.upsert_file(
            FileIdentity(path, st.st_size, st.st_mtime_ns),
            duration_ms=DURATION,
            season_key=os.path.dirname(path),
            is_movie=False,
        )
        for source in (Source.SEASON_AUDIO, Source.SKIPDB):
            store.replace_evidence(rec.id, source, [c for c in evidence if c.source is source])
        server = [c for c in evidence if c.source is Source.SERVER_MARKERS]
        store.replace_evidence(rec.id, Source.SERVER_MARKERS, server, origin="plex-1")
        credits = (
            TypeDecision(T.CREDITS, DecisionStatus.NO_EVIDENCE, (), Marker(T.CREDITS, 1_296_000, DURATION, ("skipdb",)), "disagree")
            if credits_proposed
            else _none(T.CREDITS)
        )  # fmt: skip
        store.save_decisions(
            rec.id,
            {T.INTRO: _decided(intro) if intro else _none(T.INTRO), T.CREDITS: credits},
            settings_fingerprint="f",
        )
        return rec

    def test_lists_the_folders_episodes_with_decisions_chips_dots_and_counts(self, season):
        intro = Marker(T.INTRO, 127_000, 157_000, ("season_audio", "skipdb"))
        audio = Candidate(T.INTRO, 127_000, 157_000, Source.SEASON_AUDIO, 1.0, "2/2")
        skip = Candidate(T.INTRO, 128_000, 157_500, Source.SKIPDB, 0.9)
        on_plex = Candidate(T.INTRO, 76_000, 112_000, Source.SERVER_MARKERS, 1.0)
        e1 = self._decide(season.store, season.paths[0], intro, evidence=(audio, skip, on_plex))
        season.store.set_publish_state(
            e1.id, "plex-1", item_id="7", markers=[intro], status="written", message="1 marker(s)"
        )
        e2 = self._decide(season.store, season.paths[1], intro, credits_proposed=True, evidence=(audio,))
        season.store.set_publish_state(
            e2.id, "plex-1", item_id="8", markers=None, status="waiting", message="Not in this server's library yet"
        )

        payload = inspect.season_payload(season.paths[1], registry=season.reg, store=season.store)

        assert payload["folder"] == season.folder
        assert (payload["show"], payload["season"]) == ("Show (2020)", "Season 1")
        assert payload["servers"] == [
            {"server_id": "plex-1", "server_name": "PLEX-1", "server_type": "plex", "markers_enabled": True},
            {"server_id": "jf-1", "server_name": "JF-1", "server_type": "jellyfin", "markers_enabled": False},
        ]
        eps = payload["episodes"]
        assert [e["episode"] for e in eps] == ["E01", "E02", "E03"]  # the -sample extra isn't listed
        assert [(e["path"], e["name"]) for e in eps] == [(p, os.path.basename(p)) for p in season.paths]
        assert eps[0]["intro"] == {
            "status": "decided",
            "reason": "agreed",
            "markers": [{"type": "intro", "start_ms": 127_000, "end_ms": 157_000, "decided_by": ["season_audio", "skipdb"], "locked": False, "locked_at": None}],
            "proposed": None,
        }  # fmt: skip
        assert (eps[0]["known"], eps[0]["duration_ms"]) == (True, DURATION)
        assert [(e["credits"]["status"], e["credits"]["reason"]) for e in eps] == [
            ("no_evidence", "nothing found"),
            ("no_evidence", "disagree"),
            (None, ""),
        ]
        # Markers already on a server are the dots, not chips; only season audio carries its "2/2" label.
        assert eps[0]["evidence"] == [{"source": "season_audio", "label": "2/2"}, {"source": "skipdb", "label": ""}]
        assert eps[0]["servers"] == {
            "plex-1": {"state": "ok", "message": "1 marker(s)"},
            "jf-1": {"state": "off", "message": ""},
        }
        assert eps[1]["credits"] == {
            "status": "no_evidence",
            "reason": "disagree",
            "markers": [],
            "proposed": {"start_ms": 1_296_000, "end_ms": DURATION, "decided_by": ["skipdb"]},
        }
        assert eps[1]["servers"]["plex-1"] == {"state": "waiting", "message": "Not in this server's library yet"}
        assert (eps[2]["known"], eps[2]["duration_ms"], eps[2]["evidence"]) == (False, None, [])
        assert eps[2]["intro"] == {"status": None, "reason": "", "markers": [], "proposed": None}
        assert eps[2]["servers"]["plex-1"] == {"state": "none", "message": ""}
        # E02's decided intro is published whatever its credits came to: it counts as ready.
        assert payload["counts"] == {"episodes": 3, "total_episodes": 3, "ready": 2}

    @pytest.mark.parametrize(
        ("decisions", "ready"),
        [
            ({T.INTRO: "decided"}, 1),
            ({T.INTRO: "decided", T.CREDITS: "proposed"}, 1),
            ({T.INTRO: "decided", T.RECAP: "proposed"}, 1),
            ({T.RECAP: "decided"}, 1),
            ({T.PREVIEW: "proposed"}, 0),
            ({T.INTRO: "proposed", T.RECAP: "proposed"}, 0),
            ({T.CREDITS: "no_evidence"}, 0),
        ],
        ids=["intro", "intro-credits-proposed", "intro-recap-proposed", "recap-only", "preview-proposed",
             "two-proposed", "nothing"],
    )  # fmt: skip
    def test_counts_take_every_marker_type_as_a_job_publishes_them(self, season, decisions, ready):
        """Only a decided marker is ready; an undecided type's closest answer (its proposal) isn't sent."""
        st = os.stat(season.paths[0])
        rec = season.store.upsert_file(
            FileIdentity(season.paths[0], st.st_size, st.st_mtime_ns), duration_ms=DURATION, season_key=None, is_movie=False
        )  # fmt: skip
        markers = {
            T.INTRO: INTRO,
            T.CREDITS: CREDITS,
            T.RECAP: RECAP,
            T.PREVIEW: Marker(T.PREVIEW, 1_300_000, DURATION, ("skipdb",)),
        }
        stored = {}
        for mtype, state in decisions.items():
            if state == "decided":
                stored[mtype] = _decided(markers[mtype])
            elif state == "proposed":
                stored[mtype] = TypeDecision(mtype, DecisionStatus.NO_EVIDENCE, (), markers[mtype], "sources disagree")
            else:
                stored[mtype] = _none(mtype)
        season.store.save_decisions(rec.id, stored, settings_fingerprint="f")

        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)

        assert payload["counts"] == {"episodes": 3, "total_episodes": 3, "ready": ready}
        first = payload["episodes"][0]
        for mtype in (T.INTRO, T.CREDITS):
            if decisions.get(mtype) == "proposed":
                assert first[mtype.value]["status"] == "no_evidence"
                assert first[mtype.value]["markers"] == []
                assert first[mtype.value]["proposed"]["start_ms"] == markers[mtype].start_ms

    @pytest.mark.parametrize(
        ("folder_parts", "name", "season_label"),
        [
            (("Show (2020) {tvdb-1}",), "Show (2020) - S02E01.mkv", "Season 2"),
            (("Show (2020) {tvdb-1}",), "Show (2020) - S00E01.mkv", "Specials"),
            (("Show (2020) {tvdb-1}", "Season 02"), "Show (2020) - S02E01.mkv", "Season 2"),
            (("Show (2020) {tvdb-1}", "Specials"), "Show (2020) - S00E01.mkv", "Specials"),
        ],
        ids=["flat", "flat-specials", "season-folder", "specials-folder"],
    )
    def test_the_header_names_the_show_and_season_as_the_publish_job_does(
        self, tmp_path, store, folder_parts, name, season_label
    ):
        from media_preview_generator.markers import triggers

        folder = tmp_path.joinpath("media", "tv", *folder_parts)
        folder.mkdir(parents=True)
        for other in ("Show (2020) - S01E01.mkv", "Show (2020) - S01E02.mkv", name):
            (folder / other).write_bytes(b"x")
        asked = str(folder / name)
        reg = _registry(server_config("plex-1", ServerType.PLEX, root=str(tmp_path / "media")))

        payload = inspect.season_payload(asked, registry=reg, store=store)

        assert (payload["show"], payload["season"]) == ("Show (2020)", season_label)
        assert [e["name"] for e in payload["episodes"]] == [name]
        assert triggers._season_job_name(asked) == (f"Intro & Credits: {payload['show']} · {payload['season']}")

    def _older_answer_kept_by_plex(self, season, path, age=OLDER, item_id="rk-1"):
        rec = self._decide(season.store, path)
        season.store.save_decisions(rec.id, {T.CREDITS: _decided(CREDITS_TEXT)}, settings_fingerprint="f")
        answer = Candidate(T.CREDITS, CREDITS_TEXT.start_ms, DURATION, Source.CREDITS_TEXT)
        version = _answer_version("credits_text", age)
        season.store.replace_evidence(rec.id, Source.CREDITS_TEXT, [answer], version=version)
        _published(season.store, rec, "plex-1", item_id, [], kept={T.CREDITS})

    @pytest.mark.parametrize(
        ("age", "shown", "status", "ready"),
        [
            (OLDER, (PLEX_CREDITS,), "disabled", 0),
            # Plex lost its own credits since that publish: a job would send ours, so Publish stays on.
            (OLDER, (), "decided", 1),
            (OLDER, None, "decided", 1),  # Plex can't be read
            (CURRENT, (PLEX_CREDITS,), "decided", 1),
        ],
        ids=["older-still-shown", "older-no-longer-shown", "older-unreadable", "current"],
    )
    def test_an_older_answer_left_to_the_server_isnt_listed_as_decided_or_ready(
        self, season, age, shown, status, ready
    ):
        keeps = _plex_markers(enabled=True, redetect="keep_plex")
        reg = _registry(server_config("plex-1", ServerType.PLEX, root=season.root, markers=keeps))
        reg.get("plex-1").get_markers.return_value = None if shown is None else _plex_rows(*shown, final_credits=False)
        self._older_answer_kept_by_plex(season, season.paths[0], age)
        payload = inspect.season_payload(season.paths[0], registry=reg, store=season.store)
        credits = payload["episodes"][0]["credits"]
        assert credits["status"] == status
        if status == "disabled":
            assert (credits["reason"], credits["markers"]) == (KEPT_REASON, [])
        else:
            assert credits["markers"][0]["start_ms"] == CREDITS_TEXT.start_ms
        assert payload["counts"]["ready"] == ready

    @pytest.mark.parametrize(("readable", "asked"), [(True, ["rk-1", "rk-2", "rk-3"]), (False, ["rk-1"])])
    def test_the_season_asks_a_server_it_couldnt_read_only_once(self, season, readable, asked):
        # Only episodes with such an older answer are asked about at all; a server that is down would otherwise hold
        # the page for its timeout once per episode.
        keeps = _plex_markers(enabled=True, redetect="keep_plex")
        reg = _registry(server_config("plex-1", ServerType.PLEX, root=season.root, markers=keeps))
        plex = reg.get("plex-1")
        plex.get_markers.return_value = _plex_rows(PLEX_CREDITS, final_credits=False) if readable else None
        for n, path in enumerate(season.paths, start=1):
            self._older_answer_kept_by_plex(season, path, item_id=f"rk-{n}")
        payload = inspect.season_payload(season.paths[0], registry=reg, store=season.store)
        assert [call.args[0] for call in plex.get_markers.call_args_list] == asked
        assert payload["counts"]["ready"] == (0 if readable else 3)

    def test_the_season_asks_no_server_without_such_an_older_answer(self, season):
        intro = Marker(T.INTRO, 127_000, 157_000, ("season_audio", "skipdb"))
        for path in season.paths:
            self._decide(season.store, path, intro)
        inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert season.reg.get("plex-1").method_calls == []

    @pytest.mark.parametrize(
        ("status", "markers", "state"),
        [("written", [], "none"), ("failed", None, "failed"), ("skipped", None, "skipped")],
    )
    def test_dot_states(self, season, status, markers, state):
        rec = self._decide(season.store, season.paths[0])
        season.store.set_publish_state(rec.id, "plex-1", item_id="7", markers=markers, status=status, message="m")
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert payload["episodes"][0]["servers"]["plex-1"] == {"state": state, "message": "m"}
        # Known, but nothing decided: not ready.
        assert payload["counts"] == {"episodes": 3, "total_episodes": 3, "ready": 0}

    @pytest.mark.parametrize(("files", "listed"), [(40, 40), (60, 40)])
    def test_counts_the_seasons_episodes_before_the_40_nearest_cap(self, tmp_path, store, files, listed):
        folder = tmp_path / "media" / "tv" / "Show (2020)" / "Season 01"
        folder.mkdir(parents=True)
        paths = []
        for e in range(1, files + 1):
            p = folder / f"Show (2020) - S01E{e:02d}.mkv"
            p.write_bytes(b"x")
            paths.append(str(p))
        (folder / "Show (2020) - S02E01.mkv").write_bytes(b"x")  # another season in the folder isn't counted
        reg = _registry(server_config("plex-1", ServerType.PLEX, root=str(tmp_path / "media")))

        payload = inspect.season_payload(paths[0], registry=reg, store=store)

        assert len(payload["episodes"]) == listed
        assert (payload["counts"]["episodes"], payload["counts"]["total_episodes"]) == (listed, files)

    def test_a_season_split_over_two_disks_of_the_library_lists_both(self, tmp_path, store):
        disks = [tmp_path / "media" / f"disk{n}" / "TV Shows" for n in (1, 2)]
        paths = []
        for disk, episodes in zip(disks, ((8,), (1, 2)), strict=True):
            folder = disk / "Lioness (2023)" / "Season 02"
            folder.mkdir(parents=True)
            for e in episodes:
                (folder / f"Lioness (2023) - S02E{e:02d}.mkv").write_bytes(b"x")
                paths.append(str(folder / f"Lioness (2023) - S02E{e:02d}.mkv"))
        library = Library("1", "TV Shows", (str(disks[0]), str(disks[1])))
        reg = _registry(server_config("plex-1", ServerType.PLEX, libraries=[library]))

        payload = inspect.season_payload(paths[0], registry=reg, store=store)

        assert payload["folder"] == os.path.dirname(paths[0])
        assert [e["path"] for e in payload["episodes"]] == sorted(paths)
        assert (payload["counts"]["episodes"], payload["counts"]["total_episodes"]) == (3, 3)

    def test_a_failed_publish_keeps_its_last_markers_but_is_failed(self, season):
        intro = Marker(T.INTRO, 127_000, 157_000, ("skipdb",))
        rec = self._decide(season.store, season.paths[0], intro)
        season.store.set_publish_state(rec.id, "plex-1", item_id="7", markers=[intro], status="written", message="1")
        season.store.set_publish_state(rec.id, "plex-1", item_id="7", markers=None, status="failed", message="boom")
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert payload["episodes"][0]["servers"]["plex-1"] == {"state": "failed", "message": "boom"}

    def test_a_server_turned_off_on_the_servers_page_isnt_listed(self, season):
        # Like the Inspector's episode tab: a disabled server owns nothing and is never shown.
        season.reg.configs_by_id["plex-1"] = server_config("plex-1", ServerType.PLEX, root=season.root, enabled=False)
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert [s["server_id"] for s in payload["servers"]] == ["jf-1"]
        assert {tuple(e["servers"]) for e in payload["episodes"]} == {("jf-1",)}

    def test_a_library_not_selected_for_intro_and_credits_is_off(self, season):
        markers = {"enabled": True, "library_ids": ["other"], "plex": {"db_write_confirmed_at": CONFIRMED}}
        season.reg.configs_by_id["plex-1"] = server_config("plex-1", ServerType.PLEX, root=season.root, markers=markers)
        rec = self._decide(season.store, season.paths[0])
        season.store.set_publish_state(rec.id, "plex-1", item_id="7", markers=[INTRO], status="written", message="1")
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert payload["servers"][0] == {
            "server_id": "plex-1", "server_name": "PLEX-1", "server_type": "plex", "markers_enabled": False,
        }  # fmt: skip
        assert {e["servers"]["plex-1"]["state"] for e in payload["episodes"]} == {"off"}

    def test_an_episode_a_server_excludes_is_off_there_only(self, season):
        excluded = [{"value": season.paths[1], "type": "path"}]
        season.reg.configs_by_id["plex-1"] = server_config(
            "plex-1", ServerType.PLEX, root=season.root, exclude_paths=excluded
        )
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=season.store)
        assert [e["servers"]["plex-1"]["state"] for e in payload["episodes"]] == ["none", "off", "none"]

    def test_chips_skip_markers_on_servers_and_types_the_view_doesnt_show(self, season):
        st = os.stat(season.paths[0])
        rec = season.store.upsert_file(
            FileIdentity(season.paths[0], st.st_size, st.st_mtime_ns), duration_ms=DURATION, season_key=None, is_movie=False
        )  # fmt: skip
        store = season.store
        store.replace_evidence(
            rec.id, Source.CHAPTERS, [Candidate(T.INTRO, 1_000, 30_000, Source.CHAPTERS, origin="Opening")]
        )
        hint = Candidate(T.INTRO, 1_000, 30_000, Source.SEASON_AUDIO_PREVIOUS, 1.0, "4/4")
        store.replace_evidence(rec.id, Source.SEASON_AUDIO, [])
        store.replace_evidence(rec.id, Source.SEASON_AUDIO_PREVIOUS, [hint])
        store.replace_evidence(rec.id, Source.SKIPDB, [Candidate(T.RECAP, 0, 9_000, Source.SKIPDB)])
        store.replace_evidence(rec.id, Source.THEINTRODB, [], detail="no data")
        imported = Candidate(T.INTRO, 1_000, 30_000, Source.SERVER_MARKERS_IMPORTED)
        store.replace_evidence(rec.id, Source.SERVER_MARKERS_IMPORTED, [imported], origin="jf-1")
        payload = inspect.season_payload(season.paths[0], registry=season.reg, store=store)
        # The chapter's title isn't a chip label, the previous season's hint keeps its "4/4".
        assert payload["episodes"][0]["evidence"] == [
            {"source": "chapters", "label": ""},
            {"source": "season_audio_previous", "label": "4/4"},
        ]


class TestOwnMarkerTargets:
    def test_a_plex_with_no_record_of_what_was_sent_is_a_target_without_a_record(self, store, factory):
        _known_file(store)

        [target] = inspect.own_marker_targets(PATH, registry=_keeping_plex(), store=store)

        assert (target.cfg.id, target.types, target.previous) == ("plex", {T.INTRO, T.CREDITS}, [])
        assert target.has_record is False
        assert target.item_id

    def test_what_this_app_sent_is_not_its_own_and_is_handed_over_as_previous(self, store, factory):
        rec = _known_file(store)
        _published(store, rec, "plex", "rk-1", [PLEX_INTRO])

        [target] = inspect.own_marker_targets(PATH, registry=_keeping_plex(), store=store)

        assert (target.item_id, target.types, target.previous) == ("rk-1", {T.CREDITS}, [PLEX_INTRO])
        assert target.has_record is True

    def test_a_record_of_sending_nothing_is_a_record(self, store, factory):
        rec = _known_file(store)
        _published(store, rec, "plex", "rk-1", [])

        [target] = inspect.own_marker_targets(PATH, registry=_keeping_plex(), store=store)

        assert (target.previous, target.has_record) == ([], True)

    def test_another_server_id_leaves_nothing(self, store, factory):
        _known_file(store)
        assert inspect.own_marker_targets(PATH, registry=_keeping_plex(), store=store, server_id="other") == []

    def test_a_server_that_shows_nothing_is_left_out(self, store, factory):
        _known_file(store)
        registry = _keeping_plex()
        registry.get("plex").get_markers.return_value = []
        assert inspect.own_marker_targets(PATH, registry=registry, store=store) == []


class TestSharingField:
    @staticmethod
    def _settings(share_on, mode="sure"):
        from media_preview_generator.markers import settings as ms

        source = {"id": "theintrodb", "enabled": True, "api_key": "k", "share": share_on, "share_mode": mode}
        return ms.load_global({"sources": [source]})

    def test_none_when_sharing_is_off(self, store, monkeypatch):
        monkeypatch.setattr(inspect, "get_global_settings", lambda: self._settings(False))
        _known_file(store)
        assert inspect.item_payload(PATH, registry=_registry(), store=store)["sharing"] is None

    def test_none_for_an_unknown_file(self, store, monkeypatch):
        monkeypatch.setattr(inspect, "get_global_settings", lambda: self._settings(True))
        assert inspect.item_payload(PATH, registry=_registry(), store=store)["sharing"] is None

    def test_a_status_per_type(self, store, monkeypatch):
        monkeypatch.setattr(inspect, "get_global_settings", lambda: self._settings(True))
        rec = _known_file(store)
        store.queue_share(
            rec.id,
            T.CREDITS,
            ids=MediaIds("episode", tmdb="1", season=1, episode=1),
            episode_tvdb="9001",
            mapping=None,
            log_title="Show S01E01",
            start_ms=CREDITS.start_ms,
            end_ms=None,
            duration_ms=DURATION,
            locked=False,
            ready_at="2026-09-15T00:00:00+00:00",
        )
        sharing = inspect.item_payload(PATH, registry=_registry(), store=store)["sharing"]
        assert sharing["intro"] == {"status": "from_source", "at": None, "detail": "TheIntroDB", "resets_at": None}
        assert sharing["credits"] == {
            "status": "waiting",
            "at": "2026-09-15T00:00:00+00:00",
            "detail": "",
            "resets_at": None,
        }
        assert "recap" not in sharing
