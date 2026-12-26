"""Markers, fake publishers, servers and stored files shared by the inspect tests."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers import inspect
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.models import Candidate, FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers.publishers.base import Capability, CapabilityReport
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.versions import answer_versions
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import FakeRegistry, server_config

T = MarkerType


CONFIRMED = "2026-09-13T00:00:00+00:00"


DURATION = 1_320_000


INTRO = Marker(T.INTRO, 11_000, 37_000, ("chapters", "theintrodb"))


CREDITS = Marker(T.CREDITS, 1_290_000, DURATION, ("chapters",))


RECAP = Marker(T.RECAP, 0, 9_000, ("chapters",))


def _plex_markers(*, enabled, confirmed=CONFIRMED, library_ids=None, redetect="restore"):
    return {
        "enabled": enabled,
        "library_ids": library_ids,
        "plex": {"db_write_confirmed_at": confirmed, "on_plex_redetect": redetect},
    }


class _PublisherFactory:
    """Stands in for ``publisher_for``: records every call, answers a report per server type."""

    def __init__(self, reports=None, *, raises=None):
        self.calls = []
        self.reports = reports or {}
        self.raises = raises
        # What ``types_not_made_for_file`` answers (an exception is raised): Plex can't tell, unless a test says.
        self.stale = None
        self.built = []  # (server id, publisher_for kwargs, publisher)

    def __call__(self, server, config, **kwargs):
        self.calls.append({"server": server, "config": config, **kwargs})
        pub = MagicMock(name=f"publisher-{config.id}")
        if self.raises is not None:
            pub.capability.side_effect = self.raises
        else:
            pub.capability.return_value = self.reports.get(config.type, CapabilityReport(Capability.READY, "ok"))
        if isinstance(self.stale, Exception):
            pub.types_not_made_for_file.side_effect = self.stale
        else:
            pub.types_not_made_for_file.return_value = self.stale
        self.built.append((config.id, kwargs, pub))
        return pub

    def stale_asks(self):
        """Every stale check made: (server id, publisher_for kwargs, item ids ``types_not_made_for_file`` was asked)."""
        return [
            (sid, kwargs, [c.args for c in pub.types_not_made_for_file.call_args_list])
            for sid, kwargs, pub in self.built
            if pub.types_not_made_for_file.called
        ]


@pytest.fixture
def factory(monkeypatch):
    fake = _PublisherFactory()
    monkeypatch.setattr(inspect, "publisher_for", fake)
    return fake


PATH = "/media/tv/Show/Season 01/Show - S01E01.mkv"


@pytest.fixture
def store(tmp_path):
    s = MarkerStore(str(tmp_path / "markers.db"), clock=lambda: datetime(2026, 9, 14, tzinfo=UTC))
    yield s
    s.close()


def _registry(*configs):
    return FakeRegistry({c.id: c for c in configs})


def _decided(marker):
    return TypeDecision(marker.type, DecisionStatus.DECIDED, (marker,), None, "agreed")


def _none(mtype, status=DecisionStatus.NO_EVIDENCE, reason="nothing found"):
    return TypeDecision(mtype, status, (), None, reason)


def _known_file(store, decisions=None):
    rec = store.upsert_file(
        FileIdentity(PATH, 100, 200), duration_ms=DURATION, season_key="/media/tv/Show", is_movie=False
    )
    store.replace_evidence(
        rec.id, Source.CHAPTERS, [Candidate(T.INTRO, 11_000, 37_000, Source.CHAPTERS, origin="Opening")]
    )
    store.replace_evidence(rec.id, Source.THEINTRODB, [], detail="no data")
    store.save_decisions(
        rec.id,
        decisions
        or {
            T.INTRO: _decided(INTRO),
            T.CREDITS: _decided(CREDITS),
            T.RECAP: _none(T.RECAP),
            T.PREVIEW: _none(T.PREVIEW, DecisionStatus.DISABLED, "not detected"),
        },
        settings_fingerprint="f",
    )
    return rec


def _published(
    store, rec, server_id, item_id, ours, *, basis_for=None, status="written", message="2 marker(s)", kept=None
):
    store.set_publish_state(rec.id, server_id, item_id=item_id, markers=list(ours), status=status, message=message)
    version = store.set_item_publish_state(server_id, item_id, list(ours), "written", kept_types=kept)
    if basis_for is not None:
        store.set_publish_basis(
            rec.id, server_id, decided_hash=MarkerStore.markers_hash(basis_for), item_version=version
        )
    return version


def _plex_rows(*markers, final_credits=True):
    return [
        {
            "type": m.type.value,
            "start_ms": m.start_ms,
            "end_ms": m.end_ms,
            "final": m.type is T.CREDITS and final_credits,
        }
        for m in markers
    ]


def _jf_rows(*markers):
    names = {T.INTRO: "Intro", T.CREDITS: "Outro", T.RECAP: "Recap", T.PREVIEW: "Preview"}
    return [{"Type": names[m.type], "StartTicks": m.start_ms * 10_000, "EndTicks": m.end_ms * 10_000} for m in markers]


def _row(payload, server_id):
    return next(r for r in payload["servers"] if r["server_id"] == server_id)


PLEX_CREDITS = Marker(T.CREDITS, 1_250_000, 1_280_000, ())


PLEX_INTRO = Marker(T.INTRO, 60_000, 90_000, ())


def _emby_rows(*markers):
    rows = []
    for m in markers:
        if m.type is T.INTRO:
            rows += [
                {"marker_type": "IntroStart", "start_ms": m.start_ms},
                {"marker_type": "IntroEnd", "start_ms": m.end_ms},
            ]
        else:
            rows.append({"marker_type": "CreditsStart", "start_ms": m.start_ms})
    return rows


CREDITS_TEXT = Marker(T.CREDITS, 1_290_000, DURATION, ("credits_text",))


KEPT_REASON = "kept Plex's own marker"


OLDER, CURRENT = "older", "current"


def _answer_version(key, age):
    now = next(a for a in answer_versions() if a.key == key).version
    return now - 1 if age == OLDER else now


def _keeping_plex(redetect="keep_plex"):
    registry = _registry(server_config("plex", ServerType.PLEX, markers=_plex_markers(enabled=True, redetect=redetect)))
    registry.get("plex").get_markers.return_value = _plex_rows(PLEX_INTRO, PLEX_CREDITS, final_credits=False)
    return registry
