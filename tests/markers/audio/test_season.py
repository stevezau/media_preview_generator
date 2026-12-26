"""The season step: which files make a season, its fingerprints, weekly releases and remote nodes."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from media_preview_generator.marker_types import FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers.audio import (
    end_picture,
    matcher,
    season,
    season_clock,
    season_files,
    season_matching,
    season_members,
    season_pairs,
)
from media_preview_generator.markers.decide_model import DecisionStatus
from media_preview_generator.markers.outcomes import FileOutcome
from media_preview_generator.media.ffprobe import StreamStarts
from media_preview_generator.nodes import protocol
from media_preview_generator.nodes.executor import FileNotVisibleError, Placement, placed_on
from media_preview_generator.nodes.registry import set_registry
from media_preview_generator.servers.base import ServerType
from media_preview_generator.utils import VIDEO_EXTENSIONS
from tests.markers.audio.helpers import (
    SEASON_RAW,
    Audio,
    early_points,
    fake_points,
    planted_ms,
    season_spec,
)
from tests.markers.audio.season_helpers import (
    _cache_previous_season,
    _chapter_probe,
    _Chapters,
    _end_picture_keys,
    _episode_noise,
    _evidence,
    _intro_decision,
    _introdb_answer,
    _job,
    _write,
    season_context,
)
from tests.markers.audio.store_helpers import on_disk_identity, record
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _ctx, _registry, _run
from tests.nodes.executor_fakes import NODE_ID, NODE_NAME, identity_registry


class TestGroup:
    def test_episodes_of_the_folder_sorted_without_extras_or_other_files(self, show):
        e1, e2 = show(2, 2)
        folder = os.path.dirname(e1)
        for name in ("Show (2020) - S02E02-sample.mkv", "notes.txt", "Show - Making Of.mkv"):
            open(os.path.join(folder, name), "wb").close()
        os.mkdir(os.path.join(folder, "Extras"))
        assert season_files.season_group(e2) == season_files.SeasonGroup(folder, (e1, e2))

    def test_episodes_are_grouped_by_the_season_number_in_their_names(self, tmp_path):
        folder = tmp_path / "media" / "tv" / "Show {tvdb-1}"
        folder.mkdir(parents=True)
        names = ("Show - S01E01.mkv", "Show - S01E02.mkv", "Show - S02E01.mkv", "Show - 101.mkv", "Show - 102.mkv")
        s01e01, s01e02, s02e01, a101, a102 = (str(folder / n) for n in names)
        for path in (s01e01, s01e02, s02e01, a101, a102):
            Path(path).write_bytes(b"x")
        assert season_files.season_group(s01e02).episodes == (s01e01, s01e02)
        assert season_files.season_group(s02e01).episodes == (s02e01,)
        assert season_files.season_group(a102).episodes == (
            a101,
            a102,
        )  # files without a season number are their own group

    def test_episodes_in_every_video_type_are_members(self, tmp_path):
        folder = tmp_path / "media" / "tv" / "Show {tvdb-1}"
        folder.mkdir(parents=True)
        paths = [str(folder / f"Show - S01E{e:02d}{ext}") for e, ext in enumerate(sorted(VIDEO_EXTENSIONS), 1)]
        for path in paths:
            Path(path).write_bytes(b"x")
        assert season_files.season_group(paths[0]).episodes == tuple(paths)

    @pytest.mark.parametrize(
        ("episode", "first", "last"),
        [(150, 130, 169), (1, 1, 40), (300, 261, 300), (21, 1, 40)],
    )
    def test_a_flat_folder_group_is_the_40_nearest_episodes(self, tmp_path, episode, first, last):
        folder = tmp_path / "media" / "anime" / "Show {tvdb-1}"
        folder.mkdir(parents=True)
        for e in range(1, 301):
            (folder / f"Show - S01E{e:03d}.mkv").write_bytes(b"x")
        group = season_files.season_group(str(folder / f"Show - S01E{episode:03d}.mkv"))
        # Ties go by name: E130 (distance 20) comes before E170 for E150, E1 before E41 for E21.
        assert group.episodes == tuple(str(folder / f"Show - S01E{e:03d}.mkv") for e in range(first, last + 1))

    def test_a_flat_folder_without_episode_numbers_takes_the_nearest_names(self, tmp_path):
        folder = tmp_path / "media" / "tv" / "Show {tvdb-1}"
        folder.mkdir(parents=True)
        paths = [str(folder / f"Show - Part {n:03d}.mkv") for n in range(100)]
        for path in paths:
            Path(path).write_bytes(b"x")
        assert season_files.season_group(paths[50]).episodes == tuple(paths[30:70])

    def test_previous_season_is_the_first_four_episodes_of_the_season_numbered_one_lower(self, show):
        s1 = show(1, 6)
        (s2e1,) = show(2, 1)
        assert season_files.previous_season_files(s2e1) == tuple(s1[:4])
        assert season_files.previous_season_files(s1[0]) == ()

    def test_previous_season_folder_with_other_padding_is_found(self, tmp_path):
        prev = tmp_path / "media" / "tv" / "Show {tvdb-1}" / "Season 1"
        cur = tmp_path / "media" / "tv" / "Show {tvdb-1}" / "Season 02"
        prev.mkdir(parents=True), cur.mkdir(parents=True)
        (prev / "Show - S01E01.mkv").write_bytes(b"x")
        (cur / "Show - S02E01.mkv").write_bytes(b"x")
        assert season_files.previous_season_files(str(cur / "Show - S02E01.mkv")) == (str(prev / "Show - S01E01.mkv"),)

    def test_a_show_kept_without_season_folders_takes_the_season_from_the_name(self, tmp_path):
        folder = tmp_path / "media" / "anime" / "Show {tvdb-1}"
        folder.mkdir(parents=True)
        names = ("Show - S01E01.mkv", "Show - S02E01.mkv", "Show - S03E01.mkv", "Show - 101.mkv")
        first, second, third, unnumbered = (str(folder / n) for n in names)
        for path in (first, second, third, unnumbered):
            Path(path).write_bytes(b"x")
        assert season_files.previous_season_files(second) == (first,)
        assert season_files.previous_season_files(third) == (second,)
        assert season_files.previous_season_files(first) == season_files.previous_season_files(unnumbered) == ()

    def test_a_file_of_another_season_in_the_previous_seasons_folder_is_left_out(self, show, tmp_path):
        (s1e1,) = show(1, 1)
        (s2e1,) = show(2, 1)
        stray = Path(s1e1).parent / "Show - S03E01.mkv"
        stray.write_bytes(b"x")
        assert season_files.previous_season_files(s2e1) == (s1e1,)

    def test_specials_have_no_previous_season(self, tmp_path):
        folder = tmp_path / "media" / "tv" / "Show {tvdb-1}" / "Specials"
        folder.mkdir(parents=True)
        (folder / "Show - S00E01.mkv").write_bytes(b"x")
        assert season_files.previous_season_files(str(folder / "Show - S00E01.mkv")) == ()


class TestSeasonAudio:
    def test_first_episode_fingerprints_the_season_and_finds_its_intro(self, store, show):
        e1, e2, e3 = show(1, 3)
        ctx = season_context(store, e1)
        with Audio() as audio:
            out, _ = _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
        assert sorted(audio.computed) == [e1, e2, e3]
        (cand,) = _evidence(store, e1, Source.SEASON_AUDIO)
        start, end = planted_ms(e1)
        assert abs(cand.start_ms - start) <= 500 and abs(cand.end_ms - end) <= 500
        assert cand.origin == "2/2" and cand.confidence == 1.0
        # Season audio decides an intro alone.
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert all(store.get_fingerprint(store.get_file(p).id, "intro") is not None for p in (e1, e2, e3))

    def test_the_rest_of_the_season_matches_on_the_checking_thread(self, store, show):
        e1, e2, e3 = show(1, 3)
        ctx = season_context(store, e1)
        with Audio() as audio:
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            audio.computed.clear()
            out, _ = _run(ctx, e2, {"plex-1": ready_publisher()})  # check stage
        assert out is not None and audio.computed == []
        (cand,) = _evidence(store, e2, Source.SEASON_AUDIO)
        assert cand.origin == "2/2"

    def test_a_lone_audio_match_publishes_the_intro(self, store, show):
        # "If it doesn't exist online then use the GPU/CPU check": no online source answers here.
        e1, _, _ = show(1, 3)
        pub = ready_publisher()
        with Audio():
            out, _ = _run(season_context(store, e1), e1, {"plex-1": pub}, stage="process")
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        rec = store.get_file(e1)
        decision = store.get_decisions(rec.id)[MarkerType.INTRO]
        assert (decision.status, decision.reason) == (DecisionStatus.DECIDED, "single source (season_audio)")
        (cand,) = _evidence(store, e1, Source.SEASON_AUDIO)
        marker = Marker(MarkerType.INTRO, cand.start_ms, cand.end_ms, ("season_audio",))
        assert store.get_markers(rec.id)[MarkerType.INTRO][0] == marker
        assert pub.write.call_args.args[1] == [marker]

    def test_an_agreeing_online_source_publishes_the_audio_intro(self, store, show):
        e1, _, _ = show(1, 3)
        start, end = planted_ms(e1)
        pub = ready_publisher()
        ctx = season_context(store, e1, SEASON_RAW, clients=_introdb_answer(start - 2_000, end + 3_000))
        with Audio():
            out, _ = _run(ctx, e1, {"plex-1": pub}, stage="process")
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        (cand,) = _evidence(store, e1, Source.SEASON_AUDIO)
        marker = store.get_markers(store.get_file(e1).id)[MarkerType.INTRO][0]
        # Season audio reads this file, so it sets the agreed end though IntroDB ranks first in the user's order
        # (IntroDB's times are another release's); its later start shortens the skip.
        assert marker == Marker(MarkerType.INTRO, cand.start_ms, cand.end_ms, ("introdb", "season_audio"))
        assert pub.write.call_args.args[1] == [marker]

    def test_a_current_answer_is_not_matched_again(self, store, show):
        e1, _, _ = show(1, 3)
        ctx = season_context(store, e1, SEASON_RAW)
        with Audio(), patch.object(matcher, "pair_runs", wraps=matcher.pair_runs) as runs:
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            first = runs.call_count
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
        assert first == 2 and runs.call_count == 2

    def test_pairs_are_cached_the_same_way_round(self, store, show):
        e1, e2 = show(1, 2)
        ctx = season_context(store, e1, SEASON_RAW)
        with Audio():
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            with patch.object(matcher, "pair_runs", side_effect=AssertionError("recomputed")):
                _run(ctx, e2, {"plex-1": ready_publisher()})
        a, b = store.get_file(e1), store.get_file(e2)
        assert (
            store.get_season_pair(a.id, b.id, season_clock.PAIR_RUNS_VERSION) is not None
            and store.get_season_pair(b.id, a.id, season_clock.PAIR_RUNS_VERSION) is None
        )

    def test_a_member_no_server_takes_still_counts_in_its_siblings_matches(self, store, show):
        paths = show(1, 4)
        excluded = paths[2]
        registry = _registry(paths[0], ServerType.PLEX)
        registry.configs_by_id["plex-1"].exclude_paths.append({"value": r"S01E03", "type": "regex"})
        ctx = _ctx(store, registry, settings_raw=SEASON_RAW, detectors=(season_spec(),))
        siblings = [p for p in paths if p != excluded]
        with Audio() as audio:
            for path in siblings:
                if _run(ctx, path, {"plex-1": ready_publisher()})[0] is None:
                    _run(ctx, path, {"plex-1": ready_publisher()}, stage="process")
        assert excluded in audio.computed
        # Three partners each, so the excluded episode is one of them.
        assert [_evidence(store, path, Source.SEASON_AUDIO)[0].origin for path in siblings] == ["3/3"] * 3

    def test_a_run_reads_its_season_once(self, store, show):
        e1, e2, e3 = show(1, 3)
        start, end = planted_ms(e1)
        ctx = season_context(store, e1, SEASON_RAW, clients=_introdb_answer(start - 2_000, end + 3_000))
        with Audio():
            for path in (e1, e2, e3):  # E2's and E3's intro is listed elsewhere: their frames are read
                assert _run(ctx, path, {"plex-1": ready_publisher()}, stage="process")[0] is not None
            assert store.get_markers(store.get_file(e1).id)[MarkerType.INTRO][0].decided_by == (
                "introdb",
                "season_audio",
            )
            (e4,) = show(1, 4)[3:]  # never seen: E2's answer is due and needs a worker
            with (
                patch.object(season_files, "folder_videos", wraps=season_files.folder_videos) as scans,
                patch.object(season_members, "season_group", wraps=season_files.season_group) as groups,
                patch.object(season_members, "_signature_item", wraps=season_members._signature_item) as items,
            ):
                # E1: decided with its season audio answer: chapter step, early-stop check.
                assert _run(ctx, e1, {"plex-1": ready_publisher()})[0] is None
                runs = {"E1": (scans.call_count, sorted(c.args[0] for c in groups.call_args_list))}
                assert sorted(c.args[1] for c in items.call_args_list) == [e1, e2, e3, e4]
                for mock in (scans, groups, items):
                    mock.reset_mock()
                # E2: undecided: chapter step, pending check, needs_worker.
                assert _run(ctx, e2, {"plex-1": ready_publisher()})[0] is None
                runs["E2"] = (scans.call_count, sorted(c.args[0] for c in groups.call_args_list))
                assert sorted(c.args[1] for c in items.call_args_list) == [e1, e2, e3, e4]
        assert runs == {"E1": (1, [e1]), "E2": (1, [e2])}  # one folder scan and one group each

    def test_the_detector_is_registered_with_the_season_audio_source_and_version(self):
        spec = season_spec()
        assert (spec.source, spec.types) == (Source.SEASON_AUDIO, frozenset({MarkerType.INTRO}))
        assert spec.version == season_files.SEASON_AUDIO_ANSWER_VERSION
        assert spec.stored_sources == {Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS}
        assert (spec.due, spec.needs_worker) == (season.season_audio_due, season.season_audio_needs_worker)

    def test_a_never_seen_sibling_needs_a_worker_and_a_fingerprinted_season_does_not(self, store, show):
        e1, e2 = show(1, 2)
        ctx = season_context(store, e1)
        with Audio():
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
            assert season.season_audio_needs_worker(store.get_file(e1), ctx) is False
            (e3,) = show(1, 3)[2:]
            assert season.season_audio_needs_worker(store.get_file(e1), ctx) is True


_END_CARD = np.tile(np.linspace(0, 255, 64, dtype=np.float32), (36, 1))  # the same end card in every episode


class _Node:
    """A node's client that finishes each season-audio task at once and can't see the files in ``unseen``."""

    def __init__(self, unseen: set[str], points=fake_points) -> None:
        self.unseen, self.points = unseen, points
        self.tasks: dict[str, dict] = {}

    def start_task(self, spec: dict) -> str:
        task_id, path, params = spec[protocol.CLIENT_TASK_ID_FIELD], spec["path"], spec["params"]
        if path in self.unseen:
            reason = protocol.NOT_VISIBLE_MISSING
            state = {"status": protocol.STATUS_FILE_NOT_VISIBLE, "error": {"kind": protocol.KIND_FILE_NOT_VISIBLE,
                     "reason": reason, "message": f"{path} doesn't exist on this node"}}  # fmt: skip
        elif spec["op"] == protocol.OP_INTRO_FINGERPRINT:
            state = {
                "status": protocol.STATUS_DONE,
                "result": {"points": protocol.encode_array(self.points(path), "uint32")},
            }
        else:
            start, length = float(params["start_s"]), float(params["length_s"])
            frames = [{"t": start + i * 0.25, "frame": protocol.encode_array(_END_CARD, "float32")}
                      for i in range(int(length / 0.25) + 1)]  # fmt: skip
            state = {"status": protocol.STATUS_DONE, "result": {"frames": frames}}
        self.tasks[task_id] = {"id": task_id, "log": [], **state}
        return task_id

    def poll_task(self, task_id: str, *, log_from: int = 0) -> dict:
        return self.tasks[task_id]

    def delete_task(self, task_id: str, *, read_timeout: float | None = None) -> None:
        pass


@pytest.fixture
def on_node():
    """Runs the block's heavy steps on a node whose client is ``_Node(unseen, points)``; yields the registry."""

    @contextmanager
    def node(unseen: set[str], points=fake_points):
        registry = identity_registry(_Node(unseen, points))
        set_registry(registry)
        try:
            with placed_on(Placement(NODE_ID, NODE_NAME)):
                yield registry
        finally:
            set_registry(None)

    return node


class TestOnANode:
    """A remote worker's season step reads every sibling on its node. One the node can't see (another disk, its user
    can't read it) was handed back as the episode's own "not visible": every episode of the season gave up on the
    node, and each one counted towards pausing it."""

    @pytest.mark.parametrize("unseen", ["sibling", "own"])
    def test_a_sibling_the_node_cant_see_is_left_out_of_the_fingerprints_unlike_the_episode_itself(
        self, store, show, on_node, unseen
    ):
        e1, _e2, e3 = show(1, 3)
        ctx = season_context(store, e1)
        hidden = e3 if unseen == "sibling" else e1
        with Audio(), on_node({hidden}) as registry:
            if unseen == "own":
                with pytest.raises(FileNotVisibleError):
                    _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
                assert [r[:3] for r in registry.reports] == [("not_visible", "node-a", e1)]
                return
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process")
        (cand,) = _evidence(store, e1, Source.SEASON_AUDIO)
        assert cand.origin == "1/1"
        assert registry.reports == []
        # Not ffmpeg's failure on it: a worker that sees it fingerprints it on the next run.
        assert store.member_fingerprint_failed_at(FileIdentity(e3, *on_disk_identity(e3))) is None

    @pytest.mark.parametrize("unseen", ["partner", "own"])
    def test_an_end_picture_partner_the_node_cant_see_is_left_out_unlike_the_episode_itself(
        self, store, show, on_node, unseen
    ):
        e1, e2, e3 = show(1, 3)
        real_share = end_picture.Reader.share
        with Audio(points=early_points) as audio:
            _run(season_context(store, e2), e2, {"plex-1": ready_publisher()}, stage="process")  # fingerprints all here
            assert len(audio.computed) == 3
        hidden = e3 if unseen == "partner" else e1
        with (
            Audio(points=early_points),
            patch.object(end_picture.Reader, "share", real_share),
            patch.object(end_picture, "stream_starts", return_value=StreamStarts(0.0, 0.0, True, "yuv420p")),
            on_node({hidden}, early_points) as registry,
        ):
            if unseen == "own":
                with pytest.raises(FileNotVisibleError):
                    _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
                assert [r[:3] for r in registry.reports] == [("not_visible", "node-a", e1)]
                return
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
        assert registry.reports == []
        # Not ffmpeg's failure on it: other workers, which may see it, aren't kept off it for a day.
        assert store.end_picture_failed_at(FileIdentity(e3, *on_disk_identity(e3))) is None
        # The partner it could see was compared.
        assert any(a == store.get_file(e1).id and b == store.get_file(e2).id for a, b in _end_picture_keys(store))


class TestWeeklyReleases:
    def test_a_new_seasons_only_episode_gets_a_hint_from_the_cached_previous_season(self, store, show):
        s1 = show(1, 4)
        (s2e1,) = show(2, 1)
        _cache_previous_season(store, s1)
        ctx = season_context(store, s2e1)
        with Audio() as audio:
            out, _ = _run(ctx, s2e1, {"plex-1": ready_publisher()}, stage="process")
        assert audio.computed == [s2e1]
        assert _evidence(store, s2e1, Source.SEASON_AUDIO) == []
        (hint,) = _evidence(store, s2e1, Source.SEASON_AUDIO_PREVIOUS)
        assert hint.origin == "4/4"
        start, end = planted_ms(s2e1)
        assert abs(hint.start_ms - start) <= 500 and abs(hint.end_ms - end) <= 500
        assert out.outcome_key == FileOutcome.NO_MARKERS.value  # a hint needs a second source even at Medium
        assert _intro_decision(store, s2e1) == (
            DecisionStatus.NO_EVIDENCE,
            "only last season's audio found the intro; matching audio needs another source to agree",
            None,
        )
        # This episode is the matcher's first file in every pair (the order few_siblings.py measured), and the previous
        # season's episodes are never asked about again: they aren't this season's.
        new = store.get_file(s2e1)
        for path in s1:
            old = store.get_file(path)
            assert (
                store.get_season_pair(new.id, old.id, season_clock.PAIR_RUNS_VERSION) is not None
                and store.get_season_pair(old.id, new.id, season_clock.PAIR_RUNS_VERSION) is None
            )

    def test_a_previous_season_file_replaced_while_it_is_matched_makes_the_hint_due_again(self, store, show):
        s1 = show(1, 4)
        (s2e1,) = show(2, 1)
        _cache_previous_season(store, s1)
        ctx = season_context(store, s2e1)
        real_runs = season_matching.season_pair_runs

        def runs(a, b):
            if store.get_file(s1[0]).size < 500:
                _write(s1[0], 999)  # a new release of S01E01 lands and its own run records it
                record(store, s1[0], season_key=os.path.dirname(s1[0]))
            return real_runs(a, b)

        with Audio(), patch.object(season_pairs, "season_pair_runs", side_effect=runs):
            _run(ctx, s2e1, {"plex-1": ready_publisher()}, stage="process")
            (hint,) = _evidence(store, s2e1, Source.SEASON_AUDIO_PREVIOUS)
            assert hint.origin == "4/4"  # matched with the fingerprint S01E01 had
            assert season.season_audio_due(store.get_file(s2e1), ctx) is True

    def test_one_cached_episode_of_the_previous_season_is_enough_for_a_hint(self, store, show):
        _cache_previous_season(store, show(1, 1))
        (s2e1,) = show(2, 1)
        with Audio():
            _run(season_context(store, s2e1), s2e1, {"plex-1": ready_publisher()}, stage="process")
        (hint,) = _evidence(store, s2e1, Source.SEASON_AUDIO_PREVIOUS)
        assert (hint.origin, hint.confidence) == ("1/1", 1.0)

    def test_a_hint_confirmed_by_an_online_source_publishes(self, store, show):
        _cache_previous_season(store, show(1, 4))
        (s2e1,) = show(2, 1)
        start, end = planted_ms(s2e1)
        ctx = season_context(store, s2e1, SEASON_RAW, clients=_introdb_answer(start, end - 1_000))
        with Audio():
            out, _ = _run(ctx, s2e1, {"plex-1": ready_publisher()}, stage="process")
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        marker = store.get_markers(store.get_file(s2e1).id)[MarkerType.INTRO][0]
        assert marker.decided_by == ("introdb", "season_audio_previous")

    def test_no_cached_previous_season_gives_no_hint_and_fingerprints_nothing_else(self, store, show):
        show(1, 4)
        (s2e1,) = show(2, 1)
        with Audio() as audio:
            _run(season_context(store, s2e1), s2e1, {"plex-1": ready_publisher()}, stage="process")
        assert audio.computed == [s2e1] and _evidence(store, s2e1, Source.SEASON_AUDIO_PREVIOUS) == []

    def test_a_sibling_without_a_fingerprint_is_not_a_reason_to_use_the_previous_season(self, store, show):
        _cache_previous_season(store, show(1, 4))
        s2e1, s2e2 = show(2, 2)
        with Audio(fail={s2e2}):
            _run(season_context(store, s2e1), s2e1, {"plex-1": ready_publisher()}, stage="process")
        assert _evidence(store, s2e1, Source.SEASON_AUDIO_PREVIOUS) == []
        assert _evidence(store, s2e1, Source.SEASON_AUDIO) == []

    def test_the_second_episode_arriving_re_decides_the_first(self, store, show):
        _cache_previous_season(store, show(1, 4))
        (s2e1,) = show(2, 1)
        ctx = season_context(store, s2e1)
        with Audio():
            _run(ctx, s2e1, {"plex-1": ready_publisher()}, stage="process")
            s2e2 = show(2, 2)[1]
            assert season.season_audio_due(store.get_file(s2e1), ctx) is True
            _run(ctx, s2e2, {"plex-1": ready_publisher()}, stage="process")
            out, _ = _run(ctx, s2e1, {"plex-1": ready_publisher()})  # the first episode's next run
        (cand,) = _evidence(store, s2e1, Source.SEASON_AUDIO)
        assert cand.origin == "1/1" and _evidence(store, s2e1, Source.SEASON_AUDIO_PREVIOUS) == []
        # The hint alone kept it in review; this season's audio decides it alone.
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        marker = store.get_markers(store.get_file(s2e1).id)[MarkerType.INTRO][0]
        assert marker == Marker(MarkerType.INTRO, cand.start_ms, cand.end_ms, ("season_audio",))
        assert season.season_audio_due(store.get_file(s2e1), ctx) is False


class TestFlatFolder:
    def test_a_300_episode_folder_matches_and_compares_40_episodes(self, store, tmp_path):
        folder = tmp_path / "media" / "anime" / "Show {tvdb-1}"
        folder.mkdir(parents=True)
        paths = [str(folder / f"Show - S01E{e:03d}.mkv") for e in range(1, 301)]
        for i, path in enumerate(paths):
            _write(path, 100 + i % 7)
        target = paths[149]
        probed = []

        def probe(path, **kwargs):  # no chapters, so the intro stays undecided and season audio runs
            probed.append(path)
            return _chapter_probe(None)

        ctx = _ctx(store, _registry(target, ServerType.PLEX), settings_raw=SEASON_RAW, detectors=(season_spec(),))
        with Audio(points=_episode_noise) as audio, patch.object(season_members, "probe_media", side_effect=probe):
            _run(ctx, target, {"plex-1": ready_publisher()}, stage="process", probe_effect=probe)
            assert _run(ctx, target, {"plex-1": ready_publisher()}, probe_effect=probe)[0] is not None
        group = set(paths[129:169])
        assert set(audio.computed) == group and len(audio.computed) == 40
        assert set(probed) == group and len(probed) == 40
        # Both runs together fingerprinted only the 40, not the whole folder's 300 fingerprints and 44,850 pairs.


class TestLimitStored:
    def test_the_limit_is_stored_when_it_changes_though_the_decision_does_not(self, store, tmp_path):
        folder = tmp_path / "media" / "tv" / "Show (2020) {tvdb-1}" / "Season 01"
        folder.mkdir(parents=True)
        paths = {e: str(folder / f"Show (2020) - S01E{e:02d}.mkv") for e in (1, 2, 3, 4)}
        registry = _registry(paths[1], ServerType.PLEX)
        with _Chapters({1: 10_000, 2: 12_000, 3: 14_000, 4: 16_000}) as chapters:
            for e in (1, 2, 3):
                _write(paths[e], 100 + e)
            _job(store, registry, [paths[e] for e in (1, 2, 3)], chapters)
            e1 = store.get_file(paths[1])
            assert store.get_intro_chapter_limit(e1.id) == (True, 43_000)  # others 12 s and 14 s
            decided_at = store.get_decisions(e1.id)[MarkerType.INTRO].decided_at
            _write(paths[4], 104)
            _job(store, registry, [paths[4]], chapters)  # E1's decision doesn't change
            _job(store, registry, [paths[1]], chapters)
        assert store.get_decisions(e1.id)[MarkerType.INTRO].decided_at == decided_at  # not saved again
        assert store.get_intro_chapter_limit(e1.id) == (True, 44_000)  # others 12, 14 and 16 s
