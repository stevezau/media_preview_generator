"""Season audio while something it reads goes missing."""

from __future__ import annotations

from media_preview_generator.markers.audio import season
from tests.markers.audio.test_heard_openings import (
    SIX,
    _at_the_start,
    _context,
    _fingerprint,
    _points,
    episodes,  # noqa: F401 - fixture
)


def test_a_sibling_whose_row_moved_during_the_run_is_judged_as_having_no_intro(store, episodes):  # noqa: F811
    paths = episodes(*SIX)
    points = _points(_at_the_start(1, 2, 3))
    _fingerprint(store, paths, points)
    ctx = _context(store, paths[0])
    rec = store.get_file(paths[0])
    span = (0, 18_000)
    with ctx._running(paths[0]):  # what a run keeps between its checks
        assert any(runs for _episode, runs in season._shared(ctx, rec, span))  # the siblings' runs are kept now
        for path in paths[1:]:
            assert store.move_file(store.get_file(path).id, path, path + ".moved") is not None

        shared = season._shared(ctx, rec, span, as_their_intro=True)

    assert shared and all(runs == [] for _episode, runs in shared)
