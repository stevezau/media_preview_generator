"""A season's intro chapters, and when a re-check leaves a stored season audio answer alone."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from media_preview_generator.marker_types import Candidate, FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers import (
    intro_passes,
    pipeline,
)
from media_preview_generator.markers.audio import (
    season,
    season_files,
    season_members,
)
from media_preview_generator.markers.decide_model import (
    DecisionStatus,
)
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.markers.external_ids import ids_from_path
from media_preview_generator.markers.outcomes import FileOutcome
from media_preview_generator.markers.sources.chapters import CHAPTER_RULES_VERSION
from media_preview_generator.media.ffprobe import Chapter, MediaProbe
from media_preview_generator.servers.base import ServerType
from tests.markers.audio.helpers import (
    DUR,
    SEASON_RAW,
    Audio,
    noise,
)
from tests.markers.audio.season_helpers import (
    _Chapters,
    _check,
    _evidence,
    _intro_decision,
    _introdb_answer,
    _job,
    _store_fingerprint,
    _write,
    season_context,
)
from tests.markers.audio.store_helpers import record
from tests.markers.fakes import FakeRegistry, ready_publisher
from tests.markers.pipeline_helpers import _ctx, _registry, _run
from tests.markers.store_seeds import lock_marker


class TestSeasonIntroChapters:
    """An intro chapter far longer than the rest of its season's may not decide alone, whatever order the
    season's episodes are checked or arrive in."""

    # Reservation Dogs S01 (Disney+): two "Intro" chapters are story, the others 3-11 s.
    RESERVATION_DOGS = {1: 3_000, 2: 6_931, 3: 7_000, 4: 11_000, 5: 125_834, 6: 86_545, 7: None}

    def test_the_story_chapters_decide_nothing_and_the_others_publish(self, store, show):
        paths = show(1, 7)
        ctx = _ctx(store, _registry(paths[0], ServerType.PLEX), settings_raw=SEASON_RAW)
        with _Chapters(self.RESERVATION_DOGS) as chapters:
            outs = {i + 1: _check(ctx, p, chapters) for i, p in enumerate(paths)}
        # Every episode here resolves to the same Plex item, so E05's publish takes E04's intro off it: that write
        # counts the file as written. E06 then has nothing of ours there and nothing to send.
        assert [outs[e].outcome_key for e in (5, 6)] == [FileOutcome.PUBLISHED.value, FileOutcome.NO_MARKERS.value]
        for e in (5, 6):
            assert f"intro: none ({Rule.LONG_INTRO_CHAPTER.phrase})" in outs[e].message
            assert _intro_decision(store, paths[e - 1]) == (
                DecisionStatus.NO_EVIDENCE,
                Rule.LONG_INTRO_CHAPTER.phrase,
                None,
            )
        for e in (1, 2, 3, 4):
            assert outs[e].outcome_key == FileOutcome.PUBLISHED.value
            assert _intro_decision(store, paths[e - 1])[:2] == (DecisionStatus.DECIDED, "chapters")

    def test_the_first_episode_checked_already_sees_the_whole_folder(self, store, show):
        # Mr. Robot S04E01 (88 s against 14 s) comes first in a library backfill: its siblings aren't known yet.
        paths = show(4, 4)
        ctx = _ctx(store, _registry(paths[0], ServerType.PLEX), settings_raw=SEASON_RAW)
        with _Chapters({1: 88_000, 2: 14_000, 3: 13_000, 4: 15_000}) as chapters:
            out = _check(ctx, paths[0], chapters)
            assert sorted(chapters.probed) == sorted(paths)
            chapters.probed.clear()
            _check(ctx, paths[1], chapters)
        assert out.outcome_key == FileOutcome.NO_MARKERS.value
        assert _intro_decision(store, paths[0]) == (DecisionStatus.NO_EVIDENCE, Rule.LONG_INTRO_CHAPTER.phrase, None)
        assert chapters.probed == []  # the season step stored its siblings' chapters: nothing is read twice

    def test_fewer_than_two_other_intro_chapters_is_no_check(self, store, show):
        paths = show(1, 3)
        ctx = _ctx(store, _registry(paths[0], ServerType.PLEX), settings_raw=SEASON_RAW)
        with _Chapters({1: 10_000, 2: 126_000, 3: None}) as chapters:
            for p in paths:
                _check(ctx, p, chapters)
        assert _intro_decision(store, paths[1]) == (
            DecisionStatus.DECIDED,
            "chapters",
            Marker(MarkerType.INTRO, 30_000, 156_000, ("chapters",)),
        )

    def test_a_flagged_episode_with_an_agreeing_online_source_publishes(self, store, show):
        paths = show(1, 6)
        clients = _introdb_answer(140_000, 153_000)  # the season's usual short intro, at the end of the long chapter
        ctx = _ctx(store, _registry(paths[0], ServerType.PLEX), settings_raw=SEASON_RAW, clients=clients)
        with _Chapters(self.RESERVATION_DOGS) as chapters:
            out = _check(ctx, paths[4], chapters)
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert _intro_decision(store, paths[4]) == (
            DecisionStatus.DECIDED,
            "chapters",
            Marker(MarkerType.INTRO, 140_000, 155_834, ("chapters", "introdb")),
        )

    def test_intro_detection_off_reads_no_siblings(self, store, show):
        paths = show(1, 4)
        raw = {**SEASON_RAW, "detect": {"intro": False, "credits": True}}
        ctx = _ctx(store, _registry(paths[0], ServerType.PLEX), settings_raw=raw)
        with _Chapters({1: 88_000, 2: 14_000, 3: 13_000, 4: 15_000}) as chapters:
            _check(ctx, paths[0], chapters)
        assert chapters.probed == [paths[0]]

    def test_a_sibling_changed_on_disk_is_left_out(self, store, show):
        paths = show(1, 3)
        stale = store.upsert_file(FileIdentity(paths[2], 1, 1), duration_ms=DUR, season_key=None, is_movie=False)
        ctx = _ctx(store, _registry(paths[0], ServerType.PLEX), settings_raw=SEASON_RAW)
        with _Chapters({1: 88_000, 2: 14_000, 3: 13_000}) as chapters:
            _check(ctx, paths[0], chapters)
        assert paths[2] not in chapters.probed and store.get_file(paths[2]) == stale
        assert _intro_decision(store, paths[0])[:2] == (DecisionStatus.DECIDED, "chapters")  # one other isn't a season


class TestSeasonChapterState:
    """The intro-chapter limit a decision used is stored with it, and members' chapters are read once and kept."""

    LENGTHS = {1: 10_000, 2: 12_000, 3: 126_000, 4: 200_000, 5: 210_000}

    @pytest.fixture
    def season_folder(self, tmp_path):
        folder = tmp_path / "media" / "tv" / "Show (2020) {tvdb-1}" / "Season 01"
        folder.mkdir(parents=True)
        return folder

    def _paths(self, folder, episodes):
        return {e: str(folder / f"Show (2020) - S01E{e:02d}.mkv") for e in episodes}

    def test_the_limit_is_stored_with_the_decision_and_unchanged_siblings_are_not_decided_again(
        self, store, season_folder
    ):
        paths = self._paths(season_folder, (1, 2, 3))
        for e, path in paths.items():
            _write(path, 100 + e)
        registry = _registry(paths[1], ServerType.PLEX)
        with _Chapters({1: 10_000, 2: 40_000, 3: 75_000}) as chapters:
            _job(store, registry, list(paths.values()), chapters)
            limits = [store.get_intro_chapter_limit(store.get_file(paths[e]).id) for e in (1, 2, 3)]
            with patch.object(pipeline, "decide_from_stored", wraps=intro_passes.decide_from_stored) as decided:
                _job(store, registry, [paths[1]], chapters)
        # E3's others are 10 s and 40 s (median 25 s, limit 55 s). Its own 75 s isn't one of them: with it, the median
        # would be 40 s and the limit 80 s.
        assert limits == [(True, 115_000), (True, 85_000), (True, 55_000)]
        assert _intro_decision(store, paths[3]) == (DecisionStatus.NO_EVIDENCE, Rule.LONG_INTRO_CHAPTER.phrase, None)
        assert all(c.args[1].canonical_path == paths[1] for c in decided.call_args_list)  # siblings' limits held

    def test_a_member_read_with_older_chapter_rules_is_probed_again(self, store, season_folder):
        paths = self._paths(season_folder, (1, 2))
        for e, path in paths.items():
            _write(path, 100 + e)
        old = record(store, paths[2])
        store.replace_evidence(old.id, Source.CHAPTERS, [], version=CHAPTER_RULES_VERSION - 1)
        ctx = _ctx(store, _registry(paths[1], ServerType.PLEX), settings_raw=SEASON_RAW)
        with _Chapters({1: 10_000, 2: 12_000}) as chapters:
            season_members.season_intro_chapter_limit(ctx, paths[1])
        assert paths[2] in chapters.probed
        assert store.evidence_version(old.id, Source.CHAPTERS) == CHAPTER_RULES_VERSION
        assert [c.start_ms for c in store.get_evidence(old.id)] == [30_000]

    def test_a_member_replaced_while_it_is_probed_is_not_recorded(self, store, season_folder):
        paths = self._paths(season_folder, (1, 2))
        for e, path in paths.items():
            _write(path, 100 + e)
        ctx = _ctx(store, _registry(paths[1], ServerType.PLEX), settings_raw=SEASON_RAW)
        with _Chapters({1: 10_000, 2: 12_000}) as chapters:

            def probe(path, **kwargs):
                answer = chapters.probe(path, **kwargs)
                if path == paths[2]:
                    _write(path, 777)  # a new release lands while ffprobe reads the old one
                return answer

            with patch.object(season_members, "probe_media", side_effect=probe):
                season_members.season_intro_chapter_limit(ctx, paths[1])
        assert store.get_file(paths[2]) is None


class TestMemberEpisodeOnlyChapterNames:
    """The season step stores each member's chapter evidence, so it decides the episode-only chapter names
    for files no run of their own has reached yet -- and it reads each member's own
    path for that, never the asking episode's kind."""

    ENDING = MediaProbe(
        DUR,
        (
            Chapter(0, 30_000, "Chapter 1"),
            Chapter(30_000, 120_000, "Intro"),
            Chapter(120_000, 1_200_000, "Part B"),
            Chapter(1_200_000, None, "Ending"),
        ),
    )

    def _limits(self, store, tmp_path, folder_name, names):
        folder = tmp_path / "media" / "tv" / folder_name / "Season 01"
        folder.mkdir(parents=True)
        paths = [str(folder / name) for name in names]
        for i, path in enumerate(paths):
            _write(path, 100 + i)
        ctx = _ctx(store, _registry(paths[0], ServerType.PLEX), settings_raw=SEASON_RAW)
        with patch.object(season_members, "probe_media", side_effect=lambda path, **kw: self.ENDING):
            season_members.season_intro_chapter_limit(ctx, paths[0])
        return paths

    @staticmethod
    def _chapter_rows(store, path):
        rec = store.get_file(path)
        return [(r.type, r.label) for r in store.evidence_rows(rec.id) if r.source is Source.CHAPTERS]

    def test_a_member_named_like_an_episode_gets_the_ending_credits_candidate(self, store, tmp_path):
        paths = self._limits(
            store, tmp_path, "Show (2020) {tvdb-1}", ["Show - S01E01.mkv", "Show - S01E02.mkv", "Show - S01E03.mkv"]
        )
        # The sibling the season step probed on E01's behalf, before any run of its own.
        assert self._chapter_rows(store, paths[1]) == [(MarkerType.INTRO, "Intro"), (MarkerType.CREDITS, "Ending")]
        assert store.evidence_version(store.get_file(paths[1]).id, Source.CHAPTERS) == CHAPTER_RULES_VERSION

    def test_a_member_whose_name_has_no_sxxeyy_does_not(self, store, tmp_path):
        # A flat/absolute-numbered folder: season_group takes every file whose parsed season is None, so a
        # member can be a file its own run would not read as an episode. Handing the asking episode's kind
        # down would give such a member the episode-only reading of "Ending" -- the last-scene mistake the
        # scope exists to prevent.
        paths = self._limits(store, tmp_path, "Show {tvdb-1}", ["Show - 101.mkv", "Show - 102.mkv"])
        assert not any(ids_from_path(p).is_episode for p in paths)
        assert self._chapter_rows(store, paths[1]) == [(MarkerType.INTRO, "Intro")]


class TestAnswersThatBarelyMove:
    """A season re-check that moves an episode's season audio answer by less than ``KEEP_STORED_TIMES_MS`` at both ends
    keeps the answer's stored times: the decision doesn't change, and nothing is sent to the servers.

    Seen in production: one episode was sent to the same Plex item 8 times in 4 hours, always showing
    1:09–2:12. Every episode that joined the season matched it again and moved its answer by a few milliseconds, and
    each move was a new decision (142 such sends across 59 files).
    """

    def _published(self, store, show):
        e1, _, _ = show(1, 3)
        pub = ready_publisher()
        with Audio():
            out, _ = _run(season_context(store, e1), e1, {"plex-1": pub}, stage="process")
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        (first,) = _evidence(store, e1, Source.SEASON_AUDIO)
        assert first.origin == "2/2"
        return e1, first

    def _season_grows(self, store, show, e1, *, start_ms, end_ms):
        """E04 arrives, so E01's answer is due; its season step now answers ``start_ms``/``end_ms`` later."""
        show(1, 4)
        real_intro = season._intro

        def moved(ctx, target, *args, **kwargs):
            segment = real_intro(ctx, target, *args, **kwargs)
            if segment is None or target != e1:
                return segment
            return segment._replace(start_s=segment.start_s + start_ms / 1000, end_s=segment.end_s + end_ms / 1000)

        pub = ready_publisher()
        with Audio(), patch.object(season, "_intro", side_effect=moved):
            out, _ = _run(season_context(store, e1), e1, {"plex-1": pub}, stage="process")
        return out, pub

    @pytest.mark.parametrize(("start_ms", "end_ms"), [(3, 5), (-7, 2), (499, -499), (0, 0)])
    def test_an_answer_that_moved_under_half_a_second_keeps_its_times_and_sends_nothing(
        self, store, show, start_ms, end_ms
    ):
        e1, first = self._published(store, show)
        rec = store.get_file(e1)
        decided_at = store.get_decisions(rec.id)[MarkerType.INTRO].decided_at

        out, pub = self._season_grows(store, show, e1, start_ms=start_ms, end_ms=end_ms)

        (kept,) = _evidence(store, e1, Source.SEASON_AUDIO)
        assert (kept.start_ms, kept.end_ms) == (first.start_ms, first.end_ms)
        assert kept.origin == "3/3"  # the new match's support: the season was read again
        # Current with the season on disk: not due again on the next scan.
        assert not season.season_audio_due(store.get_file(e1), season_context(store, e1))
        assert store.get_markers(rec.id)[MarkerType.INTRO][0] == Marker(
            MarkerType.INTRO, first.start_ms, first.end_ms, ("season_audio",)
        )
        assert store.get_decisions(rec.id)[MarkerType.INTRO].decided_at == decided_at
        pub.write.assert_not_called()
        assert out.outcome_key == FileOutcome.UP_TO_DATE.value

    @pytest.mark.parametrize(
        ("start_ms", "end_ms"),
        [(500, 0), (0, 500), (-600, -600), (2_000, 2_000)],
        ids=["start", "end", "earlier", "2s"],
    )
    def test_an_answer_that_moved_half_a_second_or_more_is_published(self, store, show, start_ms, end_ms):
        e1, first = self._published(store, show)
        out, pub = self._season_grows(store, show, e1, start_ms=start_ms, end_ms=end_ms)

        (moved,) = _evidence(store, e1, Source.SEASON_AUDIO)
        assert (moved.start_ms, moved.end_ms) == (first.start_ms + start_ms, first.end_ms + end_ms)
        marker = Marker(MarkerType.INTRO, moved.start_ms, moved.end_ms, ("season_audio",))
        assert store.get_markers(store.get_file(e1).id)[MarkerType.INTRO][0] == marker
        assert pub.write.call_args.args[1] == [marker]
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    @pytest.mark.parametrize("start_ms", [5, 900], ids=["under", "over"])
    def test_a_locked_intro_stays_as_the_user_set_it_whatever_season_audio_does(self, store, show, start_ms):
        e1, first = self._published(store, show)
        rec = store.get_file(e1)
        mine = Marker(MarkerType.INTRO, first.start_ms + 1_000, first.end_ms + 1_000, ("user",), locked=True)
        lock_marker(store, rec.id, (mine,))

        _, pub = self._season_grows(store, show, e1, start_ms=start_ms, end_ms=start_ms)

        assert store.get_markers(rec.id)[MarkerType.INTRO][0] == mine
        # Whatever the run sends is the user's own intro; season audio never moves it.
        assert pub.write.call_args.args[1] == [mine]

    def test_an_answer_of_an_older_version_takes_the_new_times_however_little_they_moved(self, store, show):
        # A version bump is how a precision fix reaches users: its answers are stored as found, even 100 ms apart.
        e1, first = self._published(store, show)
        rec = store.get_file(e1)
        store.restamp_evidence_version(rec.id, Source.SEASON_AUDIO, "", season_files.SEASON_AUDIO_ANSWER_VERSION - 1)

        out, pub = self._season_grows(store, show, e1, start_ms=100, end_ms=100)

        (moved,) = _evidence(store, e1, Source.SEASON_AUDIO)
        assert (moved.start_ms, moved.end_ms) == (first.start_ms + 100, first.end_ms + 100)
        assert pub.write.call_args.args[1] == [
            Marker(MarkerType.INTRO, moved.start_ms, moved.end_ms, ("season_audio",))
        ]
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    @pytest.mark.parametrize(
        ("stored_source", "kept"),
        [(Source.SEASON_AUDIO, True), (Source.SEASON_AUDIO_PREVIOUS, False)],
        ids=["same-source", "previous-seasons-hint"],
    )
    def test_only_an_answer_from_the_same_source_keeps_its_times(self, store, show, stored_source, kept):
        # A match with this season replacing the previous season's hint is another answer, not the same one moved.
        e1, _, _ = show(1, 3)
        rec = record(store, e1, season_key=os.path.dirname(e1))
        stored = Candidate(MarkerType.INTRO, 37_000, 66_000, stored_source, origin="1/1")
        store.replace_detector_answer(
            rec.id,
            {source: [stored] if source is stored_source else [] for source in (Source.SEASON_AUDIO,
                                                                                  Source.SEASON_AUDIO_PREVIOUS)},
            version=season_files.SEASON_AUDIO_ANSWER_VERSION,
        )  # fmt: skip
        found = Candidate(MarkerType.INTRO, 37_100, 65_900, Source.SEASON_AUDIO, confidence=1.0, origin="2/2")

        answer = season._with_stored_times(SimpleNamespace(store=store), rec, found)

        stored_times = Candidate(MarkerType.INTRO, 37_000, 66_000, Source.SEASON_AUDIO, confidence=1.0, origin="2/2")
        assert answer == (stored_times if kept else found)

    def test_a_user_edit_under_half_a_second_is_still_published(self, store, show):
        # The tolerance is on season audio's own answer, not on what is published: a small edit of the user's is sent.
        e1, first = self._published(store, show)
        rec = store.get_file(e1)
        mine = Marker(MarkerType.INTRO, first.start_ms + 200, first.end_ms - 200, ("user",), locked=True)
        store.save_user_markers(rec.id, [mine], settings_fingerprint="old")
        pub = ready_publisher()
        with Audio():
            out, _ = _run(season_context(store, e1), e1, {"plex-1": pub}, stage="process")
        assert pub.write.call_args.args[1] == [mine]
        assert out.outcome_key == FileOutcome.PUBLISHED.value


class TestWhatTheRulesAskOfSeasonAudio:
    """``season_audio_compared`` (a rule-change keep counts season audio's "no match" only when it had another episode
    to compare) and ``season_audio_failed_here`` (a rule waiting for season audio stops when this episode's own file
    couldn't be fingerprinted)."""

    def test_an_episode_with_a_fingerprinted_sibling_was_compared(self, store, show):
        first, second = show(1, 2)
        rec = _store_fingerprint(store, first, noise(1, 3_000))
        _store_fingerprint(store, second, noise(2, 3_000))
        assert season.season_audio_compared(rec, _ctx(store, FakeRegistry({}))) is True

    def test_an_episode_whose_siblings_have_no_fingerprint_was_not_compared(self, store, show):
        first, second = show(1, 2)
        rec = _store_fingerprint(store, first, noise(1, 3_000))
        ctx = _ctx(store, FakeRegistry({}))
        assert season.season_audio_compared(rec, ctx) is False  # the sibling was never read
        record(store, second, season_key=os.path.dirname(second))
        assert season.season_audio_compared(rec, ctx) is False  # read, but never fingerprinted

    def test_an_episode_alone_in_its_season_was_not_compared(self, store, show):
        (only,) = show(1, 1)
        rec = _store_fingerprint(store, only, noise(1, 3_000))
        assert season.season_audio_compared(rec, _ctx(store, FakeRegistry({}))) is False

    def test_the_run_lists_the_season_once_for_the_due_check_and_this(self, store, show):
        first, second = show(1, 2)
        rec = _store_fingerprint(store, first, noise(1, 3_000))
        _store_fingerprint(store, second, noise(2, 3_000))
        ctx = _ctx(store, FakeRegistry({}))
        with (
            patch.object(season_files, "folder_videos", wraps=season_files.folder_videos) as listed,
            ctx._running(first),
        ):
            season.season_audio_due(rec, ctx)
            assert season.season_audio_compared(rec, ctx) is True
        assert [c.args[0] for c in listed.call_args_list] == [os.path.dirname(first)]

    def test_a_fingerprint_failure_recorded_for_the_file_is_a_failure_here(self, store, show):
        (only,) = show(1, 1)
        rec = _store_fingerprint(store, only, noise(1, 3_000))
        ctx = SimpleNamespace(store=store, registry=FakeRegistry({}))
        assert season.season_audio_failed_here(rec, ctx) is False
        store.set_detector_failure(rec.id, Source.SEASON_AUDIO, "fingerprint failed")
        assert season.season_audio_failed_here(rec, ctx) is True
