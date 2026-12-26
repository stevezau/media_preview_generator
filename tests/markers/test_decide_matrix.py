"""Every source alone and in pairs, and which sources count as one."""

import itertools

import pytest

from media_preview_generator.markers.decide import (
    decide,
)
from media_preview_generator.markers.decide_chapters import (
    TEXT_CHECKS_CHAPTER_REASON,
)
from media_preview_generator.markers.decide_model import (
    DecisionStatus,
)
from media_preview_generator.markers.decide_sources import (
    SEASON_AUDIO_WITH_SERVER_REASON,
)
from media_preview_generator.markers.models import (
    SEASON_AUDIO_SOURCES,
    SERVER_SOURCES,
    Candidate,
)
from tests.markers.decision_helpers import DUR, ORDER, S, T, _can_answer, credits, ctx, intro, the_marker


def _agreed(start, end, decided_by, reason):
    return (DecisionStatus.DECIDED, start, end, decided_by, reason)


def _only(names, mtype, why="an online answer needs a check against the file"):
    """A lone answer: nothing decided, nothing agreed, and the reason names who answered."""
    verb = "found" if why.startswith("at ") else "have"
    return (DecisionStatus.NO_EVIDENCE, None, None, None, f"only {names} {verb} the {mtype}; {why}")


_COPY = "a server's imported marker"


_IDB_AND_COPY_INTRO = _only(f"IntroDB and {_COPY}", "intro")


_TIDB_AND_COPY_INTRO = _only(f"TheIntroDB and {_COPY}", "intro")


_SKIPDB_AND_COPY_INTRO = _only(f"SkipDB and {_COPY}", "intro")


_IDB_AND_COPY_CREDITS = _only(f"IntroDB and {_COPY}", "credits")


_TIDB_AND_COPY_CREDITS = _only(f"TheIntroDB and {_COPY}", "credits")


_SKIPDB_AND_COPY_CREDITS = _only(f"SkipDB and {_COPY}", "credits")


_SKIPDB_COPY_INTRO = _agreed(
    128_000, 157_000, ("skipdb", "server_markers_imported"), "sources agree: skipdb, server_markers_imported"
)


_INTRODB_COPY_INTRO = _agreed(
    128_000, 157_000, ("introdb", "server_markers_imported"), "sources agree: introdb, server_markers_imported"
)


_SKIPDB_COPY_CREDITS = _agreed(
    1_241_000, DUR, ("skipdb", "server_markers_imported"), "sources agree: skipdb, server_markers_imported"
)


_INTRODB_COPY_CREDITS = _agreed(
    1_241_000, DUR, ("introdb", "server_markers_imported"), "sources agree: introdb, server_markers_imported"
)


class TestImportedCopiesJoinTheDatabaseTheyImport:
    """Rule 8: an importer plugin's markers are in the independence group of the database it
    imports. AniSkip's, and one whose database can't be told (""), stay with IntroDB/TheIntroDB."""

    @pytest.mark.parametrize(
        ("crowd", "copied_from", "outcome"),
        [
            # SkipDB and its copy are one source, and SkipDB alone never decides (rule 6)
            (S.SKIPDB, "skipdb", _SKIPDB_AND_COPY_INTRO),
            (S.SKIPDB, "introdb", _SKIPDB_COPY_INTRO),
            (S.SKIPDB, "aniskip", _SKIPDB_COPY_INTRO),
            (S.SKIPDB, "", _SKIPDB_COPY_INTRO),
            (S.INTRODB, "introdb", _IDB_AND_COPY_INTRO),
            (S.THEINTRODB, "introdb", _TIDB_AND_COPY_INTRO),
            (S.INTRODB, "skipdb", _INTRODB_COPY_INTRO),
            # AniSkip copies stay with the crowd group: what they copy isn't measured
            (S.INTRODB, "aniskip", _IDB_AND_COPY_INTRO),
            (S.INTRODB, "", _IDB_AND_COPY_INTRO),
        ],
        ids=[
            "skipdb+skipdb-copy",
            "skipdb+introdb-copy",
            "skipdb+aniskip-copy",
            "skipdb+unknown-copy",
            "introdb+introdb-copy",
            "theintrodb+introdb-copy",
            "introdb+skipdb-copy",
            "introdb+aniskip-copy",
            "introdb+unknown-copy",
        ],
    )
    def test_intro(self, crowd, copied_from, outcome):
        copy = Candidate(T.INTRO, 128_000, 160_000, S.SERVER_MARKERS_IMPORTED, origin="jf-1", copied_from=copied_from)
        d = decide([intro(crowd, 127_000, 157_000), copy], ctx(types=(T.INTRO,)), {})[T.INTRO]
        got = (
            d.status,
            *(
                (the_marker(d).start_ms, the_marker(d).end_ms, the_marker(d).decided_by)
                if the_marker(d)
                else (None,) * 3
            ),
        )
        assert (*got, d.reason) == outcome

    @pytest.mark.parametrize(
        ("crowd", "copied_from", "outcome"),
        [
            # SkipDB and its copy are one source, and SkipDB alone never decides credits (rule 6)
            (S.SKIPDB, "skipdb", _SKIPDB_AND_COPY_CREDITS),
            (S.SKIPDB, "introdb", _SKIPDB_COPY_CREDITS),
            (S.SKIPDB, "aniskip", _SKIPDB_COPY_CREDITS),
            (S.SKIPDB, "", _SKIPDB_COPY_CREDITS),
            (S.INTRODB, "introdb", _IDB_AND_COPY_CREDITS),
            (S.THEINTRODB, "introdb", _TIDB_AND_COPY_CREDITS),
            (S.INTRODB, "skipdb", _INTRODB_COPY_CREDITS),
            (S.INTRODB, "aniskip", _IDB_AND_COPY_CREDITS),
            (S.INTRODB, "", _IDB_AND_COPY_CREDITS),
        ],
        ids=[
            "skipdb+skipdb-copy",
            "skipdb+introdb-copy",
            "skipdb+aniskip-copy",
            "skipdb+unknown-copy",
            "introdb+introdb-copy",
            "theintrodb+introdb-copy",
            "introdb+skipdb-copy",
            "introdb+aniskip-copy",
            "introdb+unknown-copy",
        ],
    )
    def test_credits(self, crowd, copied_from, outcome):
        copy = Candidate(T.CREDITS, 1_242_000, None, S.SERVER_MARKERS_IMPORTED, origin="jf-1", copied_from=copied_from)
        d = decide([credits(crowd, 1_241_000), copy], ctx(types=(T.CREDITS,)), {})[T.CREDITS]
        got = (
            d.status,
            *(
                (the_marker(d).start_ms, the_marker(d).end_ms, the_marker(d).decided_by)
                if the_marker(d)
                else (None,) * 3
            ),
        )
        assert (*got, d.reason) == outcome

    def test_copied_from_means_nothing_on_a_servers_own_markers(self):
        own = Candidate(T.INTRO, 128_000, 160_000, S.SERVER_MARKERS, origin="plex-1", copied_from="skipdb")
        d = decide([intro(S.SKIPDB, 127_000, 157_000), own], ctx(types=(T.INTRO,)), {})[T.INTRO]
        assert (d.status, the_marker(d).start_ms, the_marker(d).end_ms) == (DecisionStatus.DECIDED, 128_000, 157_000)
        assert the_marker(d).decided_by == ("skipdb", "server_markers")


# Every source alone and in every pair (an importer plugin's copy once per database it can name), for every marker type
# the cells rules 3, 4, 6, 7 and 8 and the season-audio and server-marker rules give, written out
# plainly rather than through decide.py.
_MATRIX_KINDS = (
    (S.CHAPTERS, ""),
    (S.THEINTRODB, ""),
    (S.INTRODB, ""),
    (S.SKIPDB, ""),
    (S.SEASON_AUDIO, ""),
    (S.SEASON_AUDIO_PREVIOUS, ""),
    (S.CREDITS_TEXT, ""),
    (S.SERVER_MARKERS, ""),
    (S.SERVER_MARKERS_IMPORTED, ""),
    (S.SERVER_MARKERS_IMPORTED, "introdb"),
    (S.SERVER_MARKERS_IMPORTED, "skipdb"),
    (S.SERVER_MARKERS_IMPORTED, "aniskip"),
)


# Two sane places per type, far enough apart that answers at the two never agree.
_MATRIX_NEAR = {T.INTRO: (60_000, 90_000), T.RECAP: (10_000, 40_000), T.CREDITS: (1_250_000, None),
                T.PREVIEW: (1_290_000, 1_310_000)}  # fmt: skip


_MATRIX_FAR = {T.INTRO: (150_000, 200_000), T.RECAP: (100_000, 140_000), T.CREDITS: (1_100_000, None),
               T.PREVIEW: (1_000_000, 1_020_000)}  # fmt: skip


_MATRIX_ONLY_AGREE = {S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS, S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED}


# Pairs use one kind per behaviour group (see _plain_group), so no two cells hit the same branch; every kind still runs
# alone above. The pairs inside one group (two crowd sources, an importer's copy of a database, this season's audio and
# the previous season's) are the extra cells where a group has more than one source.
_MATRIX_PAIR_KINDS = (
    (S.CHAPTERS, ""),
    (S.THEINTRODB, ""),
    (S.SKIPDB, ""),
    (S.SEASON_AUDIO, ""),
    (S.CREDITS_TEXT, ""),
    (S.SERVER_MARKERS, ""),
    (S.SERVER_MARKERS_IMPORTED, "introdb"),
)


_MATRIX_SAME_GROUP_PAIRS = (
    ((S.THEINTRODB, ""), (S.INTRODB, "")),
    ((S.INTRODB, ""), (S.SERVER_MARKERS_IMPORTED, "introdb")),
    ((S.SKIPDB, ""), (S.SERVER_MARKERS_IMPORTED, "skipdb")),
    ((S.SEASON_AUDIO, ""), (S.SEASON_AUDIO_PREVIOUS, "")),
)


_MATRIX_AGREEING_PAIRS = [
    *itertools.combinations_with_replacement(_MATRIX_PAIR_KINDS, 2),
    *_MATRIX_SAME_GROUP_PAIRS,
]


_MATRIX_DISAGREEING_PAIRS = [
    *itertools.product(_MATRIX_PAIR_KINDS, repeat=2),
    *_MATRIX_SAME_GROUP_PAIRS,
    *(pair[::-1] for pair in _MATRIX_SAME_GROUP_PAIRS),
]


def _matrix_cells(groups):
    """Each (kinds, type) of ``groups`` whose sources can all answer that type."""
    return [(kinds, t) for kinds in groups for t in T if all(_can_answer(source, t) for source, _ in kinds)]


def _kind_id(kind):
    source, copied_from = kind
    return source.value + (f"[{copied_from}]" if copied_from else "")


def _matrix_candidate(kind, mtype, place):
    source, copied_from = kind
    start, end = place[mtype]
    return Candidate(
        mtype, start, end, source, origin="plex-1" if source in SERVER_SOURCES else "", copied_from=copied_from
    )


def _plain_group(kind):
    source, copied_from = kind
    if source in (S.INTRODB, S.THEINTRODB):
        return "crowd"
    if source is S.SERVER_MARKERS_IMPORTED:
        return "skipdb" if copied_from == "skipdb" else "crowd"  # AniSkip's and an unknown copy: crowd
    return "season_audio" if source is S.SEASON_AUDIO_PREVIOUS else source.value


def _decides_alone(source, mtype):
    """Rule 6: credit text alone, season audio alone for intros; SkipDB never."""
    return source is S.CREDITS_TEXT or (source is S.SEASON_AUDIO and mtype is T.INTRO)


def _credited(*sources):
    rank = {s: (ORDER.index(s.value) if s.value in ORDER else len(ORDER), list(S).index(s)) for s in sources}
    return tuple(s.value for s in sorted(set(sources), key=rank.__getitem__))


def _own(c):
    return (c.start_ms, DUR if c.end_ms is None else c.end_ms)


# How a lone answer's reason names its source and says why it waits.
_MATRIX_NAME_AND_WHY = {
    S.THEINTRODB: ("TheIntroDB", "an online answer needs a check against the file"),
    S.INTRODB: ("IntroDB", "an online answer needs a check against the file"),
    S.SKIPDB: ("SkipDB", "an online answer needs a check against the file"),
    S.SEASON_AUDIO: ("season audio", "matching audio needs another source to agree"),
    S.SEASON_AUDIO_PREVIOUS: ("last season's audio", "matching audio needs another source to agree"),
    S.CREDITS_TEXT: ("credit text", "it needs another source to agree"),
    S.SERVER_MARKERS: ("a server's own marker", "a server's marker needs another source to agree"),
    S.SERVER_MARKERS_IMPORTED: ("a server's imported marker", "a server's marker needs another source to agree"),
}


def _lone(*cands):
    """The lone-answer reason the matrix expects for these candidates of one type."""
    sources = sorted({c.source for c in cands}, key=list(S).index)
    names = " and ".join(_MATRIX_NAME_AND_WHY[s][0] for s in sources)
    if set(sources) <= SEASON_AUDIO_SOURCES | {S.CREDITS_TEXT}:
        verb = "found"
    else:
        verb = "has" if len(sources) == 1 else "have"
    why = _MATRIX_NAME_AND_WHY[S(_credited(*sources)[0])][1]
    return f"only {names} {verb} the {cands[0].type.value}; {why}"


def _expected_alone(c):
    if c.source is S.CHAPTERS:
        return DecisionStatus.DECIDED, _own(c), ("chapters",), "chapters"
    if _decides_alone(c.source, c.type):
        return DecisionStatus.DECIDED, _own(c), (c.source.value,), f"single source ({c.source.value})"
    return DecisionStatus.NO_EVIDENCE, None, None, _lone(c)


def _expected_agreeing(kinds, a, b):
    sources = {a.source, b.source}
    if S.CHAPTERS in sources:  # one agreeing source leaves a chapter as it is (rule 3)
        return DecisionStatus.DECIDED, _own(a), ("chapters",), "chapters"
    if _plain_group(kinds[0]) == _plain_group(kinds[1]):  # one source twice (rule 8): as if alone
        deciders = [c.source for c in (a, b) if _decides_alone(c.source, c.type)]
        if deciders:
            return DecisionStatus.DECIDED, _own(a), _credited(*sources), f"single source ({deciders[0].value})"
        return DecisionStatus.NO_EVIDENCE, None, None, _lone(a, b)
    if sources <= _MATRIX_ONLY_AGREE:  # Season audio vs a server's own, and rule 7: nothing here makes an agreeing pair
        audio = next((c for c in (a, b) if c.source is S.SEASON_AUDIO), None)
        if audio is not None and _decides_alone(audio.source, audio.type):
            # A server's own marker agreeing with season audio doesn't hold it back, nor is it credited.
            return DecisionStatus.DECIDED, _own(audio), ("season_audio",), "single source (season_audio)"
        if sources & SERVER_SOURCES and sources - SERVER_SOURCES:
            return DecisionStatus.NO_EVIDENCE, None, None, SEASON_AUDIO_WITH_SERVER_REASON
        return DecisionStatus.NO_EVIDENCE, None, None, _lone(a, b)
    reason = "sources agree: " + ", ".join(_credited(*sources))
    winner = S(_credited(*(sources - SERVER_SOURCES))[0])
    if a.type is T.CREDITS and winner is S.CREDITS_TEXT and not sources <= {S.CREDITS_TEXT, *SERVER_SOURCES}:
        reason += "; start from credit text"  # credit text supplied the start over another source
    return DecisionStatus.DECIDED, _own(a), _credited(*sources), reason


def _expected_disagreeing(kinds, near, far):
    chapter = next((c for c in (near, far) if c.source is S.CHAPTERS), None)
    if chapter is not None:  # one contradicting source never overrides a chapter (rule 3)
        other = far if chapter is near else near
        start, end = _own(chapter)
        if chapter.type is T.CREDITS and _plain_group(kinds[1] if chapter is near else kinds[0]) == "skipdb":
            # but SkipDB against a credits chapter nothing else agrees with has credit text read the file first
            return DecisionStatus.NO_EVIDENCE, None, None, TEXT_CHECKS_CHAPTER_REASON
        # Rule 7: a server's own credits/preview starting inside the decided skip, more than 10 s from both ends,
        # moves the start to it.
        if other.source is S.SERVER_MARKERS and chapter.type in (T.CREDITS, T.PREVIEW):
            if start + 10_000 < other.start_ms < end - 10_000:
                note = "chapters; start shortened to the server's own marker (plex-1)"
                return DecisionStatus.DECIDED, (other.start_ms, end), ("chapters", "server_markers"), note
        return DecisionStatus.DECIDED, (start, end), ("chapters",), "chapters"
    if _plain_group(kinds[0]) == _plain_group(kinds[1]):
        if any(_decides_alone(c.source, c.type) for c in (near, far)):
            return DecisionStatus.NO_EVIDENCE, None, None, "source disagrees with itself"
        return DecisionStatus.NO_EVIDENCE, None, None, _lone(near, far)
    # Two groups disagree: credit text decides with its own edges (measured: only credit text wins a disagreement);
    # otherwise nothing is decided.
    deciders = [c for c in (near, far) if c.source is S.CREDITS_TEXT]
    if deciders:
        decider = deciders[0]
        other = far if decider is near else near
        start, end = _own(decider)
        reason = f"single source ({decider.source.value}); sources disagree: "
        # Rule 7 still moves a decided credits/preview start to a server's own marker inside the skip.
        if other.source is S.SERVER_MARKERS and decider.type in (T.CREDITS, T.PREVIEW):
            if start + 10_000 < other.start_ms < end - 10_000:
                return DecisionStatus.DECIDED, (other.start_ms, end), (decider.source.value, "server_markers"), reason
        return DecisionStatus.DECIDED, (start, end), (decider.source.value,), reason
    return DecisionStatus.NO_EVIDENCE, None, None, "sources disagree: "


def _got(decision):
    marker = the_marker(decision)
    shown = (marker.start_ms, marker.end_ms) if marker else None
    return decision.status, shown, marker.decided_by if marker else None, decision.reason


class TestDecisionMatrix:
    """Every source alone and in every pair x every marker type it can answer (testing.md "Cover the matrix")."""

    @pytest.mark.parametrize(
        ("kinds", "mtype"),
        _matrix_cells([(k,) for k in _MATRIX_KINDS]),
        ids=lambda v: _kind_id(v[0]) if isinstance(v, tuple) else v.value,
    )
    def test_alone(self, kinds, mtype):
        (kind,) = kinds
        c = _matrix_candidate(kind, mtype, _MATRIX_NEAR)
        assert _got(decide([c], ctx(types=(mtype,)), {})[mtype]) == _expected_alone(c)

    @pytest.mark.parametrize(
        ("kinds", "mtype"),
        _matrix_cells(_MATRIX_AGREEING_PAIRS),
        ids=lambda v: "+".join(_kind_id(k) for k in v) if isinstance(v, tuple) else v.value,
    )
    def test_agreeing_pair(self, kinds, mtype):
        a, b = (_matrix_candidate(k, mtype, _MATRIX_NEAR) for k in kinds)
        expected = _expected_agreeing(kinds, a, b)
        for order in ([a, b], [b, a]):
            assert _got(decide(order, ctx(types=(mtype,)), {})[mtype]) == expected

    @pytest.mark.parametrize(
        ("kinds", "mtype"),
        _matrix_cells(_MATRIX_DISAGREEING_PAIRS),
        ids=lambda v: "near-" + _kind_id(v[0]) + "+far-" + _kind_id(v[1]) if isinstance(v, tuple) else v.value,
    )
    def test_disagreeing_pair(self, kinds, mtype):
        near = _matrix_candidate(kinds[0], mtype, _MATRIX_NEAR)
        far = _matrix_candidate(kinds[1], mtype, _MATRIX_FAR)
        status, shown, decided_by, reason = _expected_disagreeing(kinds, near, far)
        for order in ([near, far], [far, near]):
            got = _got(decide(order, ctx(types=(mtype,)), {})[mtype])
            assert got[:3] == (status, shown, decided_by)
            assert got[3].startswith(reason) if reason.endswith(": ") else got[3] == reason
