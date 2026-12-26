"""What the pipeline knows of a file: identity, probe, movie or episode, and its length."""

from __future__ import annotations

import dataclasses
import os
import subprocess
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.marker_types import Candidate, FileIdentity, Marker, MediaIds, Source
from media_preview_generator.markers import (
    intro_passes,
    pipeline,
    pipeline_item,
)
from media_preview_generator.markers.credits import frames
from media_preview_generator.markers.credits.detector_due import cut_short_reason
from media_preview_generator.markers.decide import decide as decide_mod
from media_preview_generator.markers.decide_model import DecisionStatus, FittedCandidates
from media_preview_generator.markers.outcomes import (
    FileOutcome,
    ServerStatus,
)
from media_preview_generator.markers.pipeline import check_item
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.media.ffprobe import IMPLAUSIBLE_LENGTH_MS, Chapter, MediaProbe, ProbeError
from media_preview_generator.servers.base import ServerType
from tests.helpers.skips import posix_not_root
from tests.markers import pipeline_helpers
from tests.markers.fakes import (
    FakeClient,
    ready_publisher,
)
from tests.markers.older_build_rows import forget_frame_rates, unstamp
from tests.markers.pipeline_helpers import (
    CHAPTERS_BOTH,
    CHAPTERS_OPENING,
    CREDITS_CH,
    CREDITS_DEFAULTS,
    DUR,
    END_CREDITS_CH,
    EPISODE_IDS,
    INTRO_CH,
    MOVIE_IDS,
    NEW_CUT,
    NO_DATA,
    OPENING_CH,
    UNKNOWN_IDS,
    T,
    _clients,
    _ctx,
    _probe,
    _registry,
    _rows,
    _run,
    _state,
    capture_write_line,
    patched_publisher_for,
    short_path_lock_slice,  # noqa: F401 - fixtures
    store_file,
)
from tests.markers.store_seeds import duration_remeasured, set_detector_run


class TestIdentityAndProbe:
    def test_missing_file(self, store, tmp_path):
        path = str(tmp_path / "media" / "gone.mkv")
        reg = _registry(path, ServerType.PLEX)
        plex = ready_publisher()
        out, probe = _run(_ctx(store, reg), path, {"plex-1": plex})
        assert out.outcome_key == FileOutcome.FILE_NOT_FOUND.value
        probe.assert_not_called()
        plex.write.assert_not_called()
        assert store.get_file(path) is None

    def test_directory_at_the_path_is_not_a_file(self, store, tmp_path):
        path = tmp_path / "media" / "folder.mkv"
        path.mkdir(parents=True)
        reg = _registry(str(path), ServerType.PLEX)
        out, probe = _run(_ctx(store, reg), str(path), {"plex-1": ready_publisher()})
        assert out.outcome_key == FileOutcome.FILE_NOT_FOUND.value
        probe.assert_not_called()

    @posix_not_root
    def test_unreadable_folder_fails_instead_of_not_found(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        folder = os.path.dirname(media)
        os.chmod(folder, 0)
        try:
            out, probe = _run(_ctx(store, reg), media, {"plex-1": ready_publisher()})
        finally:
            os.chmod(folder, 0o755)
        assert out.outcome_key == FileOutcome.FAILED.value and "PermissionError" in out.message
        probe.assert_not_called()

    def test_probe_error_fails_item(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex}, probe_effect=ProbeError("bad file"))
        assert out.outcome_key == "failed" and "bad file" in out.message
        plex.write.assert_not_called()
        assert store.get_file(media) is None

    def test_probe_error_on_vanished_file_is_file_not_found(self, store, media):
        # The file went between the existence check and ffprobe: not the file's fault, and not a failure.
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()

        def vanish(path, **kwargs):
            os.remove(path)
            raise ProbeError("No such file")

        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex}, probe_effect=vanish)
        assert out.outcome_key == FileOutcome.FILE_NOT_FOUND.value
        plex.write.assert_not_called()

    def test_an_original_title_from_the_listing_is_stored_with_the_file(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        item = dataclasses.replace(pipeline_helpers._item(media), original_title="PREZIDENTKA")
        with (
            patch.object(pipeline, "probe_media", return_value=MediaProbe(DUR, ())),
            patched_publisher_for(return_value=ready_publisher()),
        ):
            check_item(item, ctx=_ctx(store, reg))
        assert store.get_file(media).original_title == "PREZIDENTKA"

    def test_a_probed_file_keeps_its_frame_rate(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        _run(_ctx(store, reg), media, {"plex-1": ready_publisher()}, probe=MediaProbe(DUR, (), frame_rate=25.0))
        assert store.get_frame_rate(store.get_file(media).id) == (True, 25.0)

    @staticmethod
    def _known_from_before_frame_rates(store, reg, media, tmp_path, clients=None):
        """The file as a build from before frame rates left it: decided, with its answers, and no rate."""
        _run(_ctx(store, reg, clients=clients), media, {"plex-1": ready_publisher()}, probe=MediaProbe(DUR, ()))
        forget_frame_rates(tmp_path / "markers.db")
        rec = store.get_file(media)
        assert store.get_frame_rate(rec.id) == (False, None)
        return rec

    def test_without_an_online_answer_its_rate_isnt_read(self, store, media, tmp_path):
        reg = _registry(media, ServerType.PLEX)
        rec = self._known_from_before_frame_rates(store, reg, media, tmp_path)
        _, probe = _run(
            _ctx(store, reg), media, {"plex-1": ready_publisher()}, probe=MediaProbe(DUR, (), frame_rate=25.0)
        )
        probe.assert_not_called()
        assert store.get_frame_rate(rec.id) == (False, None)

    def test_a_stored_answer_of_a_source_turned_off_since_doesnt_have_its_rate_read(self, store, media, tmp_path):
        reg = _registry(media, ServerType.PLEX)
        answer = self._introdb_and(Candidate(T.INTRO, 118_000, 149_000, Source.SKIPDB))
        rec = self._known_from_before_frame_rates(store, reg, media, tmp_path, clients=answer)
        off = {"sources": [{"id": "theintrodb", "enabled": True}, {"id": "introdb", "enabled": False}]}
        _, probe = _run(_ctx(store, reg, settings_raw=off), media, {"plex-1": ready_publisher()},
                        probe=MediaProbe(DUR, (), frame_rate=25.0))  # fmt: skip
        probe.assert_not_called()
        assert store.get_frame_rate(rec.id) == (False, None)

    @staticmethod
    def _introdb_and(other=None):
        """IntroDB's intro, and SkipDB's answer (``other``) beside it."""
        introdb = LookupResult("ok", (Candidate(T.INTRO, 126_000, 157_000, Source.INTRODB),))
        return _clients(introdb=introdb, skipdb=LookupResult("ok", (other,)) if other else NO_DATA)

    @pytest.mark.parametrize(
        ("other", "read"),
        [
            (None, False),
            (Candidate(T.CREDITS, 1_250_000, 1_300_000, Source.SKIPDB), False),
            (Candidate(T.INTRO, 128_000, 158_000, Source.SKIPDB), False),
            (Candidate(T.INTRO, 118_000, 149_000, Source.SKIPDB), True),
        ],
        ids=[
            "online-answer-alone",
            "another-group-other-type",
            "another-group-agrees-as-it-is",
            "another-group-disagrees",
        ],
    )
    def test_an_online_answers_rate_is_read_only_when_another_group_answers_its_type(
        self, store, media, tmp_path, other, read
    ):
        # Rule 12 reads online times scaled only to agree with another source's candidate of the same type, and keeps a
        # raw reading that already agrees: otherwise the rate can't change the decision and isn't read.
        reg = _registry(media, ServerType.PLEX)
        rec = self._known_from_before_frame_rates(store, reg, media, tmp_path, clients=self._introdb_and(other))
        _, probe = _run(
            _ctx(store, reg), media, {"plex-1": ready_publisher()}, probe=MediaProbe(DUR, (), frame_rate=25.0)
        )
        assert probe.call_count == int(read)
        assert store.get_frame_rate(rec.id) == ((True, 25.0) if read else (False, None))

    def test_an_online_answer_has_its_rate_read_once(self, store, media, tmp_path):
        # IntroDB's times may come from a release at the other speed (decide reads them on the file's clock by it).
        reg = _registry(media, ServerType.PLEX)
        answer = self._introdb_and(Candidate(T.INTRO, 118_000, 149_000, Source.SKIPDB))
        rec = self._known_from_before_frame_rates(store, reg, media, tmp_path, clients=answer)
        _, probe = _run(
            _ctx(store, reg), media, {"plex-1": ready_publisher()}, probe=MediaProbe(DUR, (), frame_rate=25.0)
        )
        probe.assert_called_once_with(media, ffprobe="ffprobe")
        assert store.get_frame_rate(rec.id) == (True, 25.0)
        _, probe = _run(_ctx(store, reg), media, {"plex-1": ready_publisher()}, probe=MediaProbe(DUR, ()))
        probe.assert_not_called()

    def test_a_rate_that_cant_be_read_is_left_unknown_and_not_read_again_for_a_day(self, store, media, tmp_path):
        reg = _registry(media, ServerType.PLEX)
        answer = self._introdb_and(Candidate(T.INTRO, 118_000, 149_000, Source.SKIPDB))
        rec = self._known_from_before_frame_rates(store, reg, media, tmp_path, clients=answer)
        out, probe = _run(_ctx(store, reg), media, {"plex-1": ready_publisher()}, probe_effect=ProbeError("bad file"))
        assert probe.call_count == 1
        assert out.outcome_key != FileOutcome.FAILED.value
        assert store.get_frame_rate(rec.id) == (False, None)
        assert store.member_probe_failed_at(FileIdentity(media, rec.size, rec.mtime_ns)) is not None
        _, probe = _run(
            _ctx(store, reg), media, {"plex-1": ready_publisher()}, probe=MediaProbe(DUR, (), frame_rate=25.0)
        )
        probe.assert_not_called()
        later = _ctx(store, reg, now=lambda: datetime(2026, 9, 14, 1, tzinfo=UTC))
        _, probe = _run(later, media, {"plex-1": ready_publisher()}, probe=MediaProbe(DUR, (), frame_rate=25.0))
        probe.assert_called_once_with(media, ffprobe="ffprobe")
        assert store.get_frame_rate(rec.id) == (True, 25.0)

    @pytest.mark.parametrize("frame_rate", [25.0, None], ids=["25-fps", "no-rate"])
    def test_decisions_are_made_with_the_files_frame_rate(self, store, media, frame_rate):
        reg = _registry(media, ServerType.PLEX)
        seen = []
        real = decide_mod

        def spy(candidates, dctx, locked, **kwargs):
            seen.append(dctx.frame_rate)
            return real(candidates, dctx, locked, **kwargs)

        with patch.object(intro_passes, "decide", side_effect=spy):
            _run(
                _ctx(store, reg), media, {"plex-1": ready_publisher()}, probe=MediaProbe(DUR, (), frame_rate=frame_rate)
            )
        assert seen and set(seen) == {frame_rate}

    def test_probe_uses_the_context_ffprobe(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        ctx = _ctx(store, reg)
        ctx.ffprobe = "/usr/lib/jellyfin-ffmpeg/ffprobe"
        _, probe = _run(ctx, media, {"plex-1": ready_publisher()}, probe=_probe(CHAPTERS_BOTH))
        probe.assert_called_once_with(media, ffprobe="/usr/lib/jellyfin-ffmpeg/ffprobe")

    def test_unknown_duration_fails_without_publishing_and_is_probed_again(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        ctx = _ctx(store, reg)
        out, _ = _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH, duration=None))
        assert out.outcome_key == FileOutcome.FAILED.value and "duration" in out.message
        plex.write.assert_not_called()
        out, probe = _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert probe.call_count == 1 and out.outcome_key == FileOutcome.PUBLISHED.value

    def test_unchanged_file_is_not_probed_twice_and_changed_file_is(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        pubs = {"plex-1": ready_publisher()}
        ctx = _ctx(store, reg)
        _, probe1 = _run(ctx, media, pubs, probe=_probe(CHAPTERS_BOTH))
        _, probe2 = _run(ctx, media, pubs, probe=_probe(CHAPTERS_BOTH))
        assert probe1.call_count == 1 and probe2.call_count == 0
        os.utime(media, ns=(1, 2))
        _, probe3 = _run(ctx, media, pubs, probe=_probe(CHAPTERS_BOTH))
        assert probe3.call_count == 1

    def test_force_probes_an_unchanged_file_again(self, store, media):
        # Chapter names are re-read on re-detect, so a newer chapter-name rule reaches already analysed files.
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        _run(_ctx(store, reg), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH[:3]))
        assert plex.write.call_args.args[1] == [INTRO_CH]
        _, probe = _run(_ctx(store, reg, force=True), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        assert probe.call_count == 1
        assert plex.write.call_args.args[1] == [INTRO_CH, CREDITS_CH]

    def test_changed_file_republishes_with_previous_markers(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        ctx = _ctx(store, reg)
        _run(ctx, media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        os.utime(media, ns=(5, 6))
        new_chapters = (
            Chapter(0, 10_000, "Chapter 1"),
            Chapter(10_000, 40_000, "Intro"),
            Chapter(40_000, None, "Chapter 2"),
        )
        _run(ctx, media, {"plex-1": plex}, probe=_probe(new_chapters, NEW_CUT))  # another cut: no credits carried
        args, kwargs = plex.write.call_args
        assert args[1] == [Marker(T.INTRO, 10_000, 40_000, ("chapters",))]
        assert [m.type for m in kwargs["previous"]] == [T.INTRO, T.CREDITS]

    def test_changed_file_with_identical_markers_is_offered_again_to_every_server(self, store, media):
        # A changed identity clears every server's basis, so each publisher decides whether its server needs them
        # again (the Jellyfin plugin must store the new file's size: TestJellyfinReadBackVerify in the contract tests).
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        plex, jf = ready_publisher(), ready_publisher("jellyfin_bridge")
        pubs = {"plex-1": plex, "jellyfin-1": jf}
        ctx = _ctx(store, reg)
        _run(ctx, media, pubs, probe=_probe(CHAPTERS_BOTH))
        os.utime(media, ns=(5, 6))

        out, _ = _run(ctx, media, pubs, probe=_probe(CHAPTERS_BOTH))

        for pub, sid in ((plex, "plex-1"), (jf, "jellyfin-1")):
            assert pub.write.call_count == 2
            args, kwargs = pub.write.call_args
            assert args == (f"item-{sid}", [INTRO_CH, CREDITS_CH])
            assert kwargs["previous"] == [INTRO_CH, CREDITS_CH]
        rows = _rows(out)
        # Neither write changed its server here; both are still checked again later: servers rescan a replaced file.
        assert (rows["plex-1"]["status"], rows["jellyfin-1"]["status"]) == (
            ServerStatus.UP_TO_DATE.value,
            ServerStatus.UP_TO_DATE.value,
        )
        assert rows["plex-1"]["verify_later"] is True and rows["jellyfin-1"]["verify_later"] is True
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value

    def test_file_changed_during_analysis_is_detected_again_before_publishing(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        new_chapters = (Chapter(0, 10_000, "Chapter 1"), Chapter(10_000, 40_000, "Intro"), Chapter(40_000, None, "B"))
        probes = []

        def probe(path, *, ffprobe):
            probes.append(path)
            if len(probes) == 1:
                os.utime(path, ns=(7, 7))  # e.g. Sonarr replaced the file while chapters were read
                return _probe(CHAPTERS_BOTH)
            return _probe(new_chapters, NEW_CUT)  # another cut: nothing of the replaced one carries over

        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex}, probe_effect=probe)
        assert len(probes) == 2
        plex.write.assert_called_once()
        assert plex.write.call_args.args[1] == [Marker(T.INTRO, 10_000, 40_000, ("chapters",))]
        assert store.get_file(media).mtime_ns == 7
        assert _state(store, media, "plex-1").markers == (Marker(T.INTRO, 10_000, 40_000, ("chapters",)),)
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_file_changed_between_two_servers_restarts_before_the_next_write(self, store, media):
        reg = _registry(media, ServerType.PLEX, ServerType.JELLYFIN)
        plex, jf = ready_publisher(), ready_publisher("jellyfin_bridge")
        order = []

        def plex_write(*args, **kwargs):
            order.append("plex")
            if len(order) == 1:
                os.utime(media, ns=(9, 9))
            return plex.answer(args[1])

        plex.write.side_effect = plex_write
        jf.write.side_effect = lambda *a, **k: order.append("jellyfin") or jf.answer(a[1])
        out, probe = _run(_ctx(store, reg), media, {"plex-1": plex, "jellyfin-1": jf}, probe=_probe(CHAPTERS_BOTH))
        assert order == ["plex", "plex", "jellyfin"]  # jellyfin never received markers for the replaced file
        assert probe.call_count == 2
        assert {r["status"] for r in out.publisher_rows} == {ServerStatus.WRITTEN.value}
        assert store.get_file(media).mtime_ns == 9

    def test_file_that_keeps_changing_fails_without_publishing(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()
        stamps = iter(range(10, 100))

        def probe(path, *, ffprobe):
            os.utime(path, ns=(next(stamps), next(stamps)))
            return _probe(CHAPTERS_BOTH)

        out, probe_mock = _run(_ctx(store, reg), media, {"plex-1": plex}, probe_effect=probe)
        assert out.outcome_key == FileOutcome.FAILED.value and "changing" in out.message
        assert probe_mock.call_count == pipeline.MAX_ATTEMPTS
        plex.write.assert_not_called()

    def test_file_removed_before_publishing_is_not_found(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        plex = ready_publisher()

        def probe(path, *, ffprobe):
            os.remove(path)
            return _probe(CHAPTERS_BOTH)

        out, _ = _run(_ctx(store, reg), media, {"plex-1": plex}, probe_effect=probe)
        assert out.outcome_key == FileOutcome.FILE_NOT_FOUND.value
        plex.write.assert_not_called()


class TestKind:
    """A path that reads as a movie is confirmed by the owning server; intros and recaps exist for episodes only."""

    def _run_kind(self, store, path, server_ids, *, chapters=CHAPTERS_OPENING, types=("jellyfin",), clients=None):
        reg = _registry(path, *(ServerType(name) for name in types))
        pubs = {sid: ready_publisher(sid, ("intro", "credits", "recap")) for sid in reg.configs_by_id}
        for sid, answer in server_ids.items():
            if answer == "no-item":
                reg.get(sid).resolve_remote_path_to_item_id.return_value = None
            else:
                reg.get(sid).get_external_ids.return_value = answer
        ctx = _ctx(
            store,
            reg,
            clients=clients,
            settings_raw={"sources": [{"id": "theintrodb", "enabled": True}], "detect": {"recap": True}},
        )
        out, _ = _run(ctx, path, pubs, probe=_probe(chapters))
        return out, reg, pubs, ctx

    def test_path_movie_that_the_server_calls_an_episode_gets_intros(self, store, ambiguous):
        out, reg, pubs, _ = self._run_kind(store, ambiguous, {"jellyfin-1": EPISODE_IDS})
        reg.get("jellyfin-1").get_external_ids.assert_called_once_with("item-jellyfin-1")
        assert pubs["jellyfin-1"].write.call_args.args[1] == [OPENING_CH, END_CREDITS_CH]
        rec = store.get_file(ambiguous)
        assert rec.is_movie is False and rec.season_key == os.path.dirname(ambiguous)

    def test_server_episode_ids_replace_the_path_movie_ids(self, store, ambiguous):
        clients = _clients()
        self._run_kind(store, ambiguous, {"jellyfin-1": EPISODE_IDS}, chapters=(), clients=clients)
        assert clients["theintrodb"].calls[0]["ids"] == MediaIds("episode", None, "tt7654321", "999", 1, 3)

    def test_server_confirmed_movie_detects_credits_only_even_with_an_opening_chapter(self, store, ambiguous):
        out, _, pubs, _ = self._run_kind(store, ambiguous, {"jellyfin-1": MOVIE_IDS})
        assert pubs["jellyfin-1"].write.call_args.args[1] == [END_CREDITS_CH]
        rec = store.get_file(ambiguous)
        assert rec.is_movie is True and rec.season_key is None
        assert store.get_decisions(rec.id)[T.INTRO].status is DecisionStatus.DISABLED
        assert store.get_decisions(rec.id)[T.RECAP].status is DecisionStatus.DISABLED

    @pytest.mark.parametrize(
        ("answer", "expected"),
        [
            ({**MOVIE_IDS, "title": "Ms. President", "original_title": "PREZIDENTKA"}, "PREZIDENTKA"),
            ({**MOVIE_IDS, "title": "Same", "original_title": "same"}, None),
            (MOVIE_IDS, None),
        ],
        ids=["differs", "same-as-title", "none-given"],
    )
    def test_the_original_title_in_the_servers_answer_is_stored_with_the_file(self, store, ambiguous, answer, expected):
        self._run_kind(store, ambiguous, {"jellyfin-1": answer})
        assert store.get_file(ambiguous).original_title == expected

    def test_server_confirmed_movie_keeps_path_ids_first(self, store, ambiguous):
        clients = _clients()
        self._run_kind(store, ambiguous, {"jellyfin-1": MOVIE_IDS}, chapters=(), clients=clients)
        assert clients["theintrodb"].calls[0]["ids"] == MediaIds("movie", "1234", "tt0114709", None, None, None)

    @pytest.mark.parametrize("answer", [None, "no-item"], ids=["server-cant-answer", "not-in-server-yet"])
    def test_unconfirmed_path_movie_keeps_the_movie_kind_and_skips_online_lookups(self, store, ambiguous, answer):
        clients = _clients()
        out, reg, pubs, _ = self._run_kind(store, ambiguous, {"jellyfin-1": answer}, clients=clients)
        if answer is None:
            assert pubs["jellyfin-1"].write.call_args.args[1] == [END_CREDITS_CH]
        else:
            reg.get("jellyfin-1").get_external_ids.assert_not_called()
        assert store.get_file(ambiguous).is_movie is True
        assert all(c.calls == [] for c in clients.values())

    def test_unconfirmed_movie_is_looked_up_once_a_server_confirms_it(self, store, ambiguous):
        clients = _clients()
        self._run_kind(store, ambiguous, {"jellyfin-1": None}, chapters=(), clients=clients)
        assert clients["theintrodb"].calls == []
        self._run_kind(store, ambiguous, {"jellyfin-1": EPISODE_IDS}, chapters=(), clients=clients)
        assert clients["theintrodb"].calls[0]["ids"].is_episode
        assert store.get_file(ambiguous).is_movie is False

    def test_second_server_answers_when_the_first_cant(self, store, ambiguous):
        out, reg, pubs, _ = self._run_kind(
            store, ambiguous, {"plex-1": None, "jellyfin-1": EPISODE_IDS}, types=("plex", "jellyfin")
        )
        reg.get("plex-1").get_external_ids.assert_called_once_with("item-plex-1")
        assert pubs["jellyfin-1"].write.call_args.args[1] == [OPENING_CH, END_CREDITS_CH]

    def test_server_unknown_kind_wins_over_path_movie(self, store, ambiguous):
        clients = _clients()
        out, _, pubs, _ = self._run_kind(store, ambiguous, {"jellyfin-1": UNKNOWN_IDS}, clients=clients)
        assert pubs["jellyfin-1"].write.call_args.args[1] == [END_CREDITS_CH]
        assert store.get_file(ambiguous).is_movie is False
        assert all(c.calls == [] for c in clients.values())  # no ids to ask with

    def test_server_exception_counts_as_no_answer(self, store, ambiguous):
        reg = _registry(ambiguous, ServerType.JELLYFIN)
        reg.get("jellyfin-1").get_external_ids.side_effect = RuntimeError("HTTP 500")
        jf = ready_publisher("jellyfin_bridge")
        out, _ = _run(_ctx(store, reg), ambiguous, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_OPENING))
        assert jf.write.call_args.args[1] == [END_CREDITS_CH]
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_hint_item_id_confirms_the_kind_without_a_path_lookup(self, store, ambiguous):
        reg = _registry(ambiguous, ServerType.JELLYFIN)
        reg.get("jellyfin-1").get_external_ids.return_value = EPISODE_IDS
        jf = ready_publisher("jellyfin_bridge")
        _run(
            _ctx(store, reg), ambiguous, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_OPENING), hints={"jellyfin-1": "abc"}
        )
        reg.get("jellyfin-1").get_external_ids.assert_called_once_with("abc")
        reg.get("jellyfin-1").resolve_remote_path_to_item_id.assert_not_called()
        assert jf.write.call_args.args[0] == "abc"

    def test_server_kind_is_asked_once_while_the_file_is_unchanged(self, store, ambiguous):
        reg = _registry(ambiguous, ServerType.JELLYFIN)
        server = reg.get("jellyfin-1")
        server.get_external_ids.return_value = EPISODE_IDS
        jf = ready_publisher("jellyfin_bridge")
        _run(_ctx(store, reg), ambiguous, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_OPENING))
        out, _ = _run(_ctx(store, reg), ambiguous, {"jellyfin-1": jf})
        assert server.get_external_ids.call_count == 1
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value  # still an episode: the intro stays
        assert store.get_server_kind(store.get_file(ambiguous).id) == "episode"
        os.utime(ambiguous, ns=(3, 3))
        server.get_external_ids.return_value = MOVIE_IDS
        _run(_ctx(store, reg), ambiguous, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_OPENING))
        assert server.get_external_ids.call_count == 2
        assert jf.write.call_args.args[1] == [END_CREDITS_CH]

    @pytest.mark.parametrize(
        ("answer", "expected"),
        [
            (EPISODE_IDS, MediaIds("episode", None, "tt7654321", "999", 1, 3)),
            # A cached movie keeps the path's tmdb id first and still gets the server's imdb id.
            (MOVIE_IDS, MediaIds("movie", "1234", "tt0114709", None, None, None)),
        ],
        ids=["episode", "movie"],
    )
    def test_cached_server_kind_still_completes_ids_when_a_lookup_needs_them(self, store, ambiguous, answer, expected):
        reg = _registry(ambiguous, ServerType.JELLYFIN)
        server = reg.get("jellyfin-1")
        server.get_external_ids.return_value = answer
        clients = _clients()
        _run(
            _ctx(store, reg, clients=clients),
            ambiguous,
            {"jellyfin-1": ready_publisher("jellyfin_bridge")},
            probe=_probe(CHAPTERS_OPENING),
        )
        assert server.get_external_ids.call_count == 1  # the kind and the ids in one answer
        _run(
            _ctx(store, reg, clients=clients, force=True),
            ambiguous,
            {"jellyfin-1": ready_publisher("jellyfin_bridge")},
            probe=_probe(CHAPTERS_OPENING),
        )
        assert server.get_external_ids.call_count == 2  # the kind came from the store; the ids had to be fetched
        assert [call["ids"] for call in clients["theintrodb"].calls] == [expected, expected]

    def test_cached_unknown_kind_is_never_looked_up(self, store, ambiguous):
        reg = _registry(ambiguous, ServerType.JELLYFIN)
        reg.get("jellyfin-1").get_external_ids.return_value = UNKNOWN_IDS
        clients = _clients()
        outs = [
            _run(_ctx(store, reg, clients=clients), ambiguous, {"jellyfin-1": ready_publisher("jellyfin_bridge")})[0]
            for _ in range(2)
        ]
        assert outs[0].outcome_key == FileOutcome.NO_MARKERS.value
        assert store.get_server_kind(store.get_file(ambiguous).id) == "unknown"
        assert all(c.calls == [] for c in clients.values())

    @pytest.mark.parametrize("cached", ["unknown", "movie"])
    def test_cached_server_kind_is_used_without_asking(self, store, ambiguous, cached):
        reg = _registry(ambiguous, ServerType.JELLYFIN)
        server = reg.get("jellyfin-1")
        server.get_external_ids.return_value = UNKNOWN_IDS if cached == "unknown" else MOVIE_IDS
        clients = _clients()
        jf = ready_publisher("jellyfin_bridge")
        _run(_ctx(store, reg, clients=clients), ambiguous, {"jellyfin-1": jf}, probe=_probe(CHAPTERS_OPENING))
        calls_after_first = [len(c.calls) for c in clients.values()]
        out, _ = _run(_ctx(store, reg, clients=clients), ambiguous, {"jellyfin-1": jf})
        # Not even for the job log's title: the first run's answer is the file's one lookup this process.
        assert server.get_external_ids.call_count == 1
        assert store.get_file(ambiguous).is_movie is (cached == "movie")
        assert [len(c.calls) for c in clients.values()] == calls_after_first
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value

    def test_path_episode_is_not_confirmed_when_nothing_needs_ids(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        reg.get("plex-1").get_external_ids.return_value = MOVIE_IDS
        plex = ready_publisher()
        raw = {"sources": [{"id": sid, "enabled": False} for sid in ("theintrodb", "introdb", "skipdb")]}
        _run(_ctx(store, reg, settings_raw=raw), media, {"plex-1": plex}, probe=_probe(CHAPTERS_BOTH))
        reg.get("plex-1").get_external_ids.assert_not_called()
        assert plex.write.call_args.args[1] == [INTRO_CH, CREDITS_CH]

    def test_path_episode_ignores_server_ids_of_another_kind(self, store, media):
        reg = _registry(media, ServerType.PLEX)
        reg.get("plex-1").get_external_ids.return_value = MOVIE_IDS
        clients = _clients()
        _run(_ctx(store, reg, clients=clients), media, {"plex-1": ready_publisher()})
        assert clients["introdb"].calls[0]["ids"] == MediaIds("episode", None, None, "275274", 1, 1)

    def test_path_episode_with_an_imdb_id_never_asks_the_server_for_ids(self, store, tmp_path):
        folder = tmp_path / "media" / "tv" / "Show (2020) {imdb-tt1234567}" / "Season 01"
        folder.mkdir(parents=True)
        path = str(folder / "Show - S01E02.mkv")
        open(path, "wb").close()
        reg = _registry(path, ServerType.PLEX)
        reg.get("plex-1").get_external_ids.return_value = EPISODE_IDS
        clients = _clients()
        off = {
            "sources": [{"id": "theintrodb", "enabled": False}]
        }  # TheIntroDB asks the server for the episode's order
        _run(_ctx(store, reg, clients=clients, settings_raw=off), path, {"plex-1": ready_publisher()})
        reg.get("plex-1").get_external_ids.assert_not_called()
        assert clients["introdb"].calls[0]["ids"] == MediaIds("episode", None, "tt1234567", None, 1, 2)

    def test_a_theintrodb_episode_read_asks_the_server_for_the_order_even_with_an_id_in_the_folder(
        self, store, tmp_path
    ):
        folder = tmp_path / "media" / "tv" / "Show (2020) {imdb-tt1234567}" / "Season 01"
        folder.mkdir(parents=True)
        path = str(folder / "Show - S01E02.mkv")
        open(path, "wb").close()
        reg = _registry(path, ServerType.PLEX)
        reg.get("plex-1").get_external_ids.return_value = {**EPISODE_IDS, "episode_tvdb": "9001"}
        clients = _clients()
        _run(_ctx(store, reg, clients=clients), path, {"plex-1": ready_publisher()})
        assert clients["theintrodb"].calls[0]["tvdb_episode_id"] == "9001"

    def test_path_without_kind_asks_the_server(self, store, tmp_path):
        folder = tmp_path / "media" / "tv" / "Anime Show"
        folder.mkdir(parents=True)
        path = str(folder / "Anime Show - 001.mkv")
        open(path, "wb").close()
        out, _, pubs, _ = self._run_kind(store, path, {"jellyfin-1": EPISODE_IDS})
        assert pubs["jellyfin-1"].write.call_args.args[1] == [OPENING_CH, END_CREDITS_CH]

    def test_movie_detects_credits_only(self, store, tmp_path):
        folder = tmp_path / "media" / "movies" / "Toy Story (1995) {tmdb-862}"
        folder.mkdir(parents=True)
        path = folder / "Toy Story (1995) {imdb-tt0114709}.mkv"
        path.write_bytes(b"x")
        reg = _registry(str(path), ServerType.PLEX)
        chapters = (
            Chapter(0, 60_000, "Intro"),
            Chapter(60_000, 4_629_000, "Movie"),
            Chapter(4_629_000, None, "End Credits"),
        )
        plex = ready_publisher()
        _run(_ctx(store, reg), str(path), {"plex-1": plex}, probe=MediaProbe(4_866_050, chapters))
        assert plex.write.call_args.args[1] == [Marker(T.CREDITS, 4_629_000, 4_866_050, ("chapters",))]

    def test_path_without_ids_uses_server_metadata(self, store, tmp_path):
        folder = tmp_path / "media" / "tv" / "Some Show" / "Season 02"
        folder.mkdir(parents=True)
        path = folder / "Some Show - S02E05.mkv"
        path.write_bytes(b"x")
        reg = _registry(str(path), ServerType.PLEX)
        reg.get("plex-1").get_external_ids.return_value = {
            "kind": "episode",
            "tmdb": "1",
            "imdb": "tt1",
            "tvdb": None,
            "season": 2,
            "episode": 5,
        }
        client = FakeClient(NO_DATA)
        clients = {"theintrodb": client, "introdb": FakeClient(NO_DATA), "skipdb": FakeClient(NO_DATA)}
        _run(_ctx(store, reg, clients=clients), str(path), {"plex-1": ready_publisher()})
        reg.get("plex-1").get_external_ids.assert_called_once_with("item-plex-1")
        assert client.calls[0]["ids"] == MediaIds("episode", "1", "tt1", None, 2, 5)


class TestCutShortFile:
    """A file whose video stops well before its stated length gets no credits marker past that end.

    The end comes from the reason the credit text detector kept for the file; nothing is read from the file here.
    """

    READABLE_S = 600.0  # a 22:01 file whose video stops at 10:00

    SOURCES = {
        "online": (CREDITS_DEFAULTS, None),
        "chapters": ({"sources": [{"id": "chapters", "enabled": True}], **CREDITS_DEFAULTS}, CHAPTERS_BOTH),
    }

    @staticmethod
    def _keep_reason(store, media, readable_s):
        rec = store_file(store, media)
        if readable_s is not None:
            store.set_detector_failure(rec.id, Source.CREDITS_TEXT, cut_short_reason(readable_s, DUR))

    def _check(self, store, media, source, readable_s, credits_start=1_239_000):
        raw, chapters = self.SOURCES[source]
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")
        clients = _clients()
        if source == "online":
            clients = _clients(
                introdb=LookupResult("ok", (Candidate(T.CREDITS, credits_start, None, Source.INTRODB),)),
                skipdb=LookupResult("ok", (Candidate(T.CREDITS, credits_start + 2000, None, Source.SKIPDB),)),
            )
        self._keep_reason(store, media, readable_s)
        ctx = _ctx(store, reg, clients=clients, settings_raw=raw)
        out, _ = _run(ctx, media, {"jellyfin-1": jf}, probe=_probe(chapters or (), duration=DUR))
        return out, jf

    @pytest.mark.parametrize("source", ["online", "chapters"])
    def test_cut_short_file_publishes_no_credits_past_end(self, store, media, source):
        out, jf = self._check(store, media, source, self.READABLE_S)

        assert out.outcome_key == FileOutcome.NO_MARKERS.value
        jf.write.assert_not_called()
        assert T.CREDITS not in store.get_markers(store.get_file(media).id)

    @pytest.mark.parametrize("source", ["online", "chapters"])
    def test_a_file_that_reads_to_its_end_publishes_credits(self, store, media, source):
        out, jf = self._check(store, media, source, None)

        assert out.outcome_key == FileOutcome.PUBLISHED.value
        jf.write.assert_called_once()

    @pytest.mark.parametrize("readable_s", [READABLE_S, None], ids=["cut short", "whole"])
    def test_the_file_is_never_read_for_its_end(self, store, media, monkeypatch, readable_s):
        """The end comes from the stored reason: neither the detector's end reading nor any process is started."""
        read_end = MagicMock(return_value=None)
        monkeypatch.setattr(frames, "readable_video_s", read_end)
        started = MagicMock()
        monkeypatch.setattr(subprocess, "run", started)
        monkeypatch.setattr(subprocess, "Popen", started)

        self._check(store, media, "online", readable_s)

        read_end.assert_not_called()
        started.assert_not_called()

    def test_a_marker_running_past_the_end_is_shortened_to_it(self, store, media, monkeypatch):
        lines: list[str] = []
        capture_write_line(monkeypatch, lambda text, level="INFO": lines.append(f"{level} {text}"))

        out, jf = self._check(store, media, "online", 1280.0)

        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert store.get_markers(store.get_file(media).id)[T.CREDITS][0].end_ms == 1_280_000
        shortened = [line for line in lines if "Credits marker shortened" in line]
        assert len(shortened) == 1
        assert shortened[0].startswith("WARNING ")
        assert shortened[0].endswith("Credits marker shortened to 21:20: the file can only be read that far.")
        assert not any("skipped" in line for line in lines)

    def test_the_job_log_says_which_marker_was_skipped_once(self, store, media, monkeypatch):
        lines: list[str] = []
        capture_write_line(monkeypatch, lambda text, level="INFO": lines.append(f"{level} {text}"))
        self._check(store, media, "online", self.READABLE_S)

        skipped = [line for line in lines if "Credits marker skipped" in line]
        assert len(skipped) == 1
        assert skipped[0].startswith("WARNING ")
        assert skipped[0].endswith("Credits marker skipped: it starts at 20:39 but the file can only be read to 10:00.")

    def test_a_whole_file_logs_nothing_about_its_end(self, store, media, monkeypatch):
        lines: list[str] = []
        capture_write_line(monkeypatch, lambda text, level="INFO": lines.append(text))
        out, _ = self._check(store, media, "online", None)

        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert not any("can only be read" in line for line in lines)


class TestLogFitted:
    """What the job log says of a cut-short file's candidates, by what happened to them."""

    END = 600_000

    @staticmethod
    def _log(monkeypatch, fitted, logged=None):
        lines: list[tuple[str, str]] = []
        capture_write_line(monkeypatch, lambda text, level="INFO": lines.append((level, text)))
        rec = SimpleNamespace(canonical_path="/m/Show/S01E01.mkv")
        ctx = SimpleNamespace(_fitted_logged={} if logged is None else logged)
        intro_passes._log_fitted(rec, fitted, TestLogFitted.END, ctx)
        return lines

    def test_a_dropped_preview_marker_is_no_warning(self, monkeypatch):
        preview = Candidate(T.PREVIEW, 1_200_000, None, Source.CHAPTERS)

        lines = self._log(monkeypatch, FittedCandidates([], [preview], []))

        assert lines == []

    def test_a_trimmed_preview_marker_is_no_warning(self, monkeypatch):
        preview = Candidate(T.PREVIEW, 500_000, None, Source.CHAPTERS)

        assert self._log(monkeypatch, FittedCandidates([], [], [preview])) == []

    def test_a_dropped_and_a_trimmed_credits_marker_log_both(self, monkeypatch):
        dropped = Candidate(T.CREDITS, 1_200_000, None, Source.INTRODB)
        trimmed = Candidate(T.CREDITS, 500_000, None, Source.SKIPDB)

        lines = self._log(monkeypatch, FittedCandidates([], [dropped], [trimmed]))

        assert [level for level, _ in lines] == ["WARNING", "WARNING"]
        assert "Credits marker skipped" in lines[0][1]
        assert "Credits marker shortened to 10:00" in lines[1][1]

    def test_the_same_warning_is_logged_once_a_run(self, monkeypatch):
        dropped = Candidate(T.CREDITS, 1_200_000, None, Source.INTRODB)
        memo: dict = {}

        first = self._log(monkeypatch, FittedCandidates([], [dropped], []), memo)
        second = self._log(monkeypatch, FittedCandidates([], [dropped], []), memo)

        assert len(first) == 1
        assert second == []

    def test_logged_once_across_decisions_around_a_detector_run(self, monkeypatch, store):
        # Real sequence: decide, credit text runs (``run_memo(path).clear()``), decide again on another thread's stage.
        dropped = Candidate(T.CREDITS, 1_200_000, None, Source.INTRODB)
        fitted = FittedCandidates([], [dropped], [])
        lines: list = []
        capture_write_line(monkeypatch, lambda text, level="INFO": lines.append(text))
        ctx = _ctx(store, _registry("/media/Show/S01E01.mkv", ServerType.JELLYFIN))
        rec = SimpleNamespace(canonical_path="/media/Show/S01E01.mkv")
        with ctx._running(rec.canonical_path):
            intro_passes._log_fitted(rec, fitted, self.END, ctx)
            ctx.run_memo(rec.canonical_path).clear()
            intro_passes._log_fitted(rec, fitted, self.END, ctx)
        intro_passes._log_fitted(rec, fitted, self.END, ctx)  # outside a run: the memo is empty
        other = threading.Thread(target=intro_passes._log_fitted, args=(rec, fitted, self.END, ctx))
        other.start()
        other.join()

        assert len(lines) == 1
        pipeline_item.forget_run(ctx, rec.canonical_path)
        intro_passes._log_fitted(rec, fitted, self.END, ctx)
        assert len(lines) == 2

    def test_nothing_changed_logs_nothing(self, monkeypatch):
        assert self._log(monkeypatch, FittedCandidates([Candidate(T.INTRO, 1, 2, Source.CHAPTERS)], [], [])) == []


class TestLongStoredDuration:
    """A stored length over 12 h is measured again once per file as it is, whatever the answer."""

    RAW = {"sources": [{"id": "chapters", "enabled": True}], "detect": {"intro": False, "credits": True}}

    def _runs(self, store, media):
        reg = _registry(media, ServerType.JELLYFIN)
        jf = ready_publisher("jellyfin_bridge")

        def run(**kwargs):
            return _run(_ctx(store, reg, settings_raw=self.RAW), media, {"jellyfin-1": jf}, **kwargs)

        return run

    def test_overlong_stored_duration_is_reprobed_once(self, store, media):
        # An older build stored a subtitle track's 49 days as the file's length.
        run = self._runs(store, media)
        run(probe=_probe(duration=4_297_767_936))
        unstamp(store, store.get_file(media).id)  # an older build stored it
        assert store.get_file(media).duration_ms == 4_297_767_936

        _, probe_mock = run(probe=_probe(duration=DUR))
        assert probe_mock.call_count == 1
        assert store.get_file(media).duration_ms == DUR

        _, probe_mock = run(probe=_probe(duration=1))
        assert probe_mock.call_count == 0

    def test_a_length_that_is_still_long_is_not_measured_a_third_time(self, store, media):
        run = self._runs(store, media)
        run(probe=_probe(duration=4_297_767_936))
        unstamp(store, store.get_file(media).id)  # an older build stored it

        _, again = run(probe=_probe(duration=4_297_767_936))
        _, third = run(probe=_probe(duration=4_297_767_936))

        assert (again.call_count, third.call_count) == (1, 0)

    def test_a_stop_before_the_length_is_stored_leaves_it_to_be_measured_again(self, store, media):
        run = self._runs(store, media)
        run(probe=_probe(duration=4_297_767_936))
        unstamp(store, store.get_file(media).id)  # an older build stored it
        stop = threading.Event()

        def probe_then_stop(*_args, **_kwargs):
            stop.set()
            return _probe(duration=DUR)

        out, _ = run(probe_effect=probe_then_stop, cancel_check=stop.is_set)
        assert out.outcome_key == FileOutcome.FAILED.value
        assert not duration_remeasured(store, store.get_file(media).id)
        assert store.get_file(media).duration_ms == 4_297_767_936

        _, again = run(probe=_probe(duration=DUR))
        assert again.call_count == 1
        assert store.get_file(media).duration_ms == DUR

    def test_a_failed_remeasure_keeps_the_stored_length_and_is_not_asked_again(self, store, media):
        run = self._runs(store, media)
        run(probe=_probe(duration=4_297_767_936))
        unstamp(store, store.get_file(media).id)  # an older build stored it

        out, probe_mock = run(probe_effect=ProbeError("ffprobe timed out"))
        assert probe_mock.call_count == 1
        assert out.outcome_key != FileOutcome.FAILED.value
        assert store.get_file(media).duration_ms == 4_297_767_936

        _, probe_mock = run(probe_effect=ProbeError("ffprobe timed out"))
        assert probe_mock.call_count == 0

    def test_a_length_whose_end_read_never_answered_is_measured_again(self, store, media):
        run = self._runs(store, media)
        unchecked = dataclasses.replace(_probe(duration=4_297_767_936), end_read_unanswered=True)

        run(probe=unchecked)
        assert not duration_remeasured(store, store.get_file(media).id)
        _, again = run(probe=_probe(duration=DUR))

        assert again.call_count == 1
        assert store.get_file(media).duration_ms == DUR

    def test_an_unchecked_length_does_not_replace_the_stored_one(self, store, media):
        run = self._runs(store, media)
        run(probe=_probe(duration=3_070_859))
        rec = store.get_file(media)
        credits = Candidate(T.CREDITS, 2_862_000, None, Source.CREDITS_TEXT)
        store.replace_evidence(rec.id, Source.CREDITS_TEXT, [credits], version=5)

        run(probe=dataclasses.replace(_probe(duration=4_297_767_936), end_read_unanswered=True))

        assert store.get_file(media).duration_ms == 3_070_859
        assert [r for r in store.evidence_rows(rec.id) if r.source is Source.CREDITS_TEXT]

    def test_a_new_file_that_cannot_be_probed_still_fails(self, store, media):
        run = self._runs(store, media)

        out, _ = run(probe_effect=ProbeError("ffprobe timed out"))

        assert out.outcome_key == FileOutcome.FAILED.value

    def test_a_file_recorded_as_cut_short_is_not_measured_again(self, store, media):
        # Its container length is real (a truncated film); only a length over 12 h is doubted.
        run = self._runs(store, media)
        run(probe=_probe(duration=DUR))
        rec = store.get_file(media)
        store.set_detector_failure(rec.id, Source.CREDITS_TEXT, cut_short_reason(600.0, DUR))

        _, again = run(probe=_probe(duration=DUR))

        assert again.call_count == 0

    def test_a_length_of_exactly_12_hours_is_not_measured_again(self, store, media):
        run = self._runs(store, media)
        run(probe=_probe(duration=IMPLAUSIBLE_LENGTH_MS))
        unstamp(store, store.get_file(media).id)

        _, again = run(probe=_probe(duration=DUR))

        assert again.call_count == 0
        assert store.get_file(media).duration_ms == IMPLAUSIBLE_LENGTH_MS

    def test_a_length_just_over_12_hours_is_measured_again_once(self, store, media):
        run = self._runs(store, media)
        run(probe=_probe(duration=IMPLAUSIBLE_LENGTH_MS + 1))
        unstamp(store, store.get_file(media).id)

        _, again = run(probe=_probe(duration=DUR))
        _, third = run(probe=_probe(duration=DUR))

        assert (again.call_count, third.call_count) == (1, 0)

    def test_a_measured_length_that_differs_drops_the_credit_text_answer(self, store, media):
        run = self._runs(store, media)
        run(probe=_probe(duration=4_297_767_936))
        rec = store.get_file(media)
        credits = Candidate(T.CREDITS, 2_862_000, None, Source.CREDITS_TEXT)
        store.replace_evidence(rec.id, Source.CREDITS_TEXT, [credits], version=5)
        set_detector_run(store, rec.id, Source.CREDITS_TEXT, "look-back")
        unstamp(store, rec.id)

        _, again = run(probe=_probe(duration=7_497_792))

        assert again.call_count == 1
        fixed = store.get_file(media)
        assert fixed.duration_ms == 7_497_792
        assert duration_remeasured(store, fixed.id)
        assert not [r for r in store.evidence_rows(fixed.id) if r.source is Source.CREDITS_TEXT]
        assert store.evidence_version(fixed.id, Source.CREDITS_TEXT) is None
        assert store.get_detector_run(fixed.id, Source.CREDITS_TEXT) is None

    def test_a_stop_after_the_answer_is_forgotten_and_before_the_length_is_stored_still_repairs(self, store, media):
        run = self._runs(store, media)
        run(probe=_probe(duration=4_297_767_936))
        rec = store.get_file(media)
        credits = Candidate(T.CREDITS, 2_862_000, None, Source.CREDITS_TEXT)
        store.replace_evidence(rec.id, Source.CREDITS_TEXT, [credits], version=5)
        unstamp(store, rec.id)
        with (
            patch.object(store, "upsert_file", side_effect=RuntimeError("killed")),
            pytest.raises(RuntimeError),
        ):
            run(probe=_probe(duration=7_497_792))
        assert not [r for r in store.evidence_rows(rec.id) if r.source is Source.CREDITS_TEXT]
        assert store.get_file(media).duration_ms == 4_297_767_936
        assert not duration_remeasured(store, rec.id)

        _, again = run(probe=_probe(duration=7_497_792))

        assert again.call_count == 1
        assert store.get_file(media).duration_ms == 7_497_792
        assert duration_remeasured(store, rec.id)

    def test_a_long_length_that_stays_keeps_the_credit_text_answer(self, store, media):
        run = self._runs(store, media)
        run(probe=_probe(duration=4_297_767_936))
        rec = store.get_file(media)
        credits = Candidate(T.CREDITS, 1_000_000, None, Source.CREDITS_TEXT)
        store.replace_evidence(rec.id, Source.CREDITS_TEXT, [credits], version=5)
        unstamp(store, rec.id)

        _, again = run(probe=_probe(duration=4_297_767_936))

        assert again.call_count == 1
        assert [r for r in store.evidence_rows(rec.id) if r.source is Source.CREDITS_TEXT]

    def test_a_stored_file_of_normal_length_is_not_probed_again(self, store, media):
        run = self._runs(store, media)
        run(probe=_probe(duration=DUR))
        assert duration_remeasured(store, store.get_file(media).id)

        _, again = run(probe=_probe(duration=1))

        assert again.call_count == 0
