"""What the Inspector says about a server's markers when the file's length isn't known: an end is compared as it is."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers import inspect
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.models import FileIdentity, Marker, MarkerType
from media_preview_generator.markers.publishers.base import Capability, CapabilityReport
from media_preview_generator.servers.base import ServerType
from tests.markers.fakes import FakeRegistry, server_config

T = MarkerType
PATH = "/media/tv/Show/Season 01/Show - S01E01.mkv"
OUR_INTRO = Marker(T.INTRO, 1_000, 30_000, ("chapters",))
OUR_CREDITS = Marker(T.CREDITS, 1_250_000, 1_300_000, ("chapters",))
SAME_START_OTHER_END = {"type": "intro", "start_ms": 1_000, "end_ms": 90_000, "final": False}
AS_SENT = {"type": "intro", "start_ms": 1_000, "end_ms": 30_000, "final": False}
# Plex's last credits are read as having no end of their own: they run to the end of the file.
FINAL_CREDITS = {"type": "credits", "start_ms": 1_250_000, "end_ms": 1_300_000, "final": True}


@pytest.fixture
def plex(monkeypatch):
    """A registry with one ready Plex that doesn't say how long the file is."""
    publisher = MagicMock(name="publisher")
    publisher.capability.return_value = CapabilityReport(Capability.READY, "ok")
    publisher.types_not_made_for_file.return_value = None
    monkeypatch.setattr(inspect, "publisher_for", lambda *_args, **_kwargs: publisher)
    return FakeRegistry({"plex": server_config("plex", ServerType.PLEX)})


@pytest.mark.parametrize(
    ("sent", "shown", "ours"),
    [
        (OUR_INTRO, SAME_START_OTHER_END, False),
        (OUR_INTRO, AS_SENT, True),
        (OUR_CREDITS, FINAL_CREDITS, True),
    ],
    ids=["another-end", "same-end", "credits-to-the-end"],
)
def test_a_file_not_checked_yet_tells_this_apps_marker_from_plexs_own_by_its_end(store, plex, sent, shown, ours):
    # Another version of the same Plex item put the marker there before this file was seen.
    store.set_item_publish_state("plex", "item-plex", [sent], "written")
    plex.get("plex").get_markers.return_value = [shown]

    [row] = inspect.item_payload(PATH, registry=plex, store=store)["servers"]
    targets = inspect.own_marker_targets(PATH, registry=plex, store=store)

    assert row["duration_ms"] is None
    assert [m["ours"] for m in row["current"]] == [ours]
    assert [t.types for t in targets] == ([] if ours else [{sent.type}])


@pytest.mark.parametrize(
    ("shown", "plan"),
    [(SAME_START_OTHER_END, "will_replace"), (AS_SENT, "up_to_date")],
    ids=["another-end", "same-end"],
)
def test_a_locked_marker_on_a_file_without_a_stored_length_is_compared_by_its_end(store, plex, shown, plan):
    rec = store.upsert_file(FileIdentity(PATH, 100, 200), duration_ms=None, season_key=None, is_movie=False)
    locked = Marker(T.INTRO, OUR_INTRO.start_ms, OUR_INTRO.end_ms, ("user",), locked=True)
    store.save_decisions(
        rec.id,
        {T.INTRO: TypeDecision(T.INTRO, DecisionStatus.DECIDED, (locked,), None, "locked")},
        settings_fingerprint="f",
    )
    plex.get("plex").get_markers.return_value = [shown]

    [row] = inspect.item_payload(PATH, registry=plex, store=store)["servers"]

    assert row["plan"] == plan
