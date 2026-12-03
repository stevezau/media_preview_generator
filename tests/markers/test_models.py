"""Value-object behavior for the Intro & Credits models (later tasks build on these exact shapes)."""

from media_preview_generator.markers.models import (
    MAX_CREDITS_SPANS,
    SERVER_SOURCES,
    Marker,
    MarkerType,
    MediaIds,
    Source,
    ordered_spans,
    spans_problem,
)


def _m(mtype: MarkerType, start_s: int, end_s: int) -> Marker:
    return Marker(mtype, start_s * 1000, end_s * 1000, ("chapters",))


class TestMediaIds:
    def test_is_episode_true_when_kind_is_episode(self):
        assert MediaIds(kind="episode", season=1, episode=3).is_episode is True

    def test_is_episode_false_when_kind_is_movie_or_unknown(self):
        assert MediaIds(kind="movie").is_episode is False
        assert MediaIds().is_episode is False  # default kind is "unknown"


class TestServerSources:
    def test_server_sources_are_a_servers_own_markers_and_an_importer_plugins_copy(self):
        assert SERVER_SOURCES == {Source.SERVER_MARKERS, Source.SERVER_MARKERS_IMPORTED}

    def test_the_imported_source_round_trips_by_value(self):
        assert Source("server_markers_imported") is Source.SERVER_MARKERS_IMPORTED


class TestSpanRules:
    def test_credits_allow_eight_spans_and_intro_one(self):
        assert MarkerType.CREDITS.max_spans == MAX_CREDITS_SPANS == 8
        assert MarkerType.INTRO.max_spans == 1
        eight = [_m(MarkerType.CREDITS, i * 20, i * 20 + 10) for i in range(8)]
        assert spans_problem(MarkerType.CREDITS, eight) is None
        nine = [*eight, _m(MarkerType.CREDITS, 500, 510)]
        assert spans_problem(MarkerType.CREDITS, nine) == "credits can have at most 8 sections"

    def test_overlap_is_a_problem(self):
        spans = [_m(MarkerType.CREDITS, 0, 10), _m(MarkerType.CREDITS, 5, 20)]
        assert spans_problem(MarkerType.CREDITS, spans) == "credits sections overlap"

    def test_touching_spans_are_fine(self):
        spans = [_m(MarkerType.CREDITS, 0, 10), _m(MarkerType.CREDITS, 10, 20)]
        assert spans_problem(MarkerType.CREDITS, spans) is None

    def test_two_intros_are_a_problem(self):
        spans = [_m(MarkerType.INTRO, 0, 10), _m(MarkerType.INTRO, 20, 30)]
        assert spans_problem(MarkerType.INTRO, spans) == "intro can have only one section"

    def test_a_span_of_another_type_is_a_problem(self):
        assert (
            spans_problem(MarkerType.CREDITS, [_m(MarkerType.INTRO, 0, 10)])
            == "a section of another type is among the credits sections"
        )

    def test_a_span_ending_before_it_starts_is_a_problem(self):
        assert (
            spans_problem(MarkerType.CREDITS, [_m(MarkerType.CREDITS, 10, 5)])
            == "a credits section ends before it starts"
        )

    def test_ordered_spans_sorts_by_start(self):
        late, early = _m(MarkerType.CREDITS, 50, 60), _m(MarkerType.CREDITS, 10, 20)
        assert ordered_spans([late, early]) == (early, late)
