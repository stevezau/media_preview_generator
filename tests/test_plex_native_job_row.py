"""The Setup Health row for Plex's own run of a job this app also does (``servers/plex_native_job_row.py``).

Every case runs through both sections that have the row, loudness and voice activity, so their words and switches
can't drift apart.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.loudness_readiness import loudness_readiness_section
from media_preview_generator.servers.plex_native_job_row import PlexNativeJob, plex_native_job_row
from media_preview_generator.servers.voice_readiness import voice_readiness_section

_JOB = PlexNativeJob(
    check_id="job_row",
    docs_anchor="job",
    pref="JobBehavior",
    library_pref="enableJob",
    music_counts=False,
    never_action="set_never",
    library_action="set_library_off",
    never_body="Never.",
    library_body="Turns it off in {titles}.",
    label_off="off",
    label_off_in_libraries="off here",
    label_on="on",
    tooltip="tooltip",
    explanation="explanation",
    reason_in="On in {where}.",
    reason_everywhere="On everywhere.",
    stored_noun="results",
    libraries_noun="the job",
    workers_noun="the job",
)


def test_a_library_name_is_html_escaped_in_the_confirm_body():
    """The Servers page renders the confirm body as HTML."""
    sections = [MagicMock(key="1", type="movie"), MagicMock(key="2", type="show")]
    server = MagicMock()
    server._connect.return_value.library.sections.return_value = sections
    selected = [Library(id="2", name="<b>TV</b>", remote_paths=(), kind="episode")]

    with patch(
        "media_preview_generator.servers.plex_scheduled_jobs.read_library_prefs",
        return_value={"2": {"enableJob": True}},
    ):
        row = plex_native_job_row(_JOB, server, "scheduled", True, selected, True)

    body = row["actions"]["disable"]["confirm"]["body"]
    assert body == "Turns it off in &lt;b&gt;TV&lt;/b&gt;."


@dataclass(frozen=True)
class _Kind:
    """What one section's row is expected to say, and what has to be patched to build it."""

    build: Callable
    block: str
    capability: str
    pref: str
    switch: str
    row_id: str
    never_action: str
    library_action: str
    label_off: str
    label_off_in_libraries: str
    label_on: str
    reason_in_films_and_tv: str
    never_body_terms: tuple[str, ...]
    stored_noun: str
    libraries_noun: str
    workers_noun: str


_LOUDNESS = _Kind(
    build=loudness_readiness_section,
    block="loudness",
    capability="media_preview_generator.loudness.guard.loudness_capability",
    pref="LoudnessAnalysisBehavior",
    switch="enableLoudnessAnalysis",
    row_id="loudness_plex_analysis",
    never_action="set_plex_loudness_never",
    library_action="set_plex_loudness_library_off",
    label_off="Plex's own loudness analysis is off",
    label_off_in_libraries="Plex's own loudness analysis is off in this app's libraries",
    label_on="Plex also analyzes loudness",
    reason_in_films_and_tv=(
        "Plex also analyzes loudness on its own schedule in Films, TV, repeating this app's work on the "
        "Plex machine's CPU."
    ),
    never_body_terms=("music", "unselected", "Existing measurements"),
    stored_noun="loudness measurements",
    libraries_noun="this app's loudness analysis",
    workers_noun="loudness analysis",
)
_VOICE = _Kind(
    build=voice_readiness_section,
    block="voice",
    capability="media_preview_generator.voice.guard.voice_capability",
    pref="GenerateVADBehavior",
    switch="enableVoiceActivityGeneration",
    row_id="voice_plex_detection",
    never_action="set_plex_voice_never",
    library_action="set_plex_voice_library_off",
    label_off="Plex's own voice activity detection is off",
    label_off_in_libraries="Plex's own voice activity detection is off in this app's libraries",
    label_on="Plex also makes voice activity data",
    reason_in_films_and_tv=(
        "Plex also makes voice activity data for new files in Films, TV, replacing this app's within minutes and "
        "repeating the work on the Plex machine's CPU."
    ),
    never_body_terms=("every library", "Existing data"),
    stored_noun="voice activity",
    libraries_noun="voice activity",
    workers_noun="voice activity",
)


@pytest.fixture(params=[_LOUDNESS, _VOICE], ids=["loudness", "voice"])
def kind(request) -> _Kind:
    return request.param


def _plex(*extra_sections) -> MagicMock:
    """A Plex holding this app's movie library 1 and TV library 2, and whatever else is named."""
    server = MagicMock()
    server._connect.return_value.library.sections.return_value = [
        MagicMock(key=key, type=section_type) for key, section_type in (("1", "movie"), ("2", "show"), *extra_sections)
    ]
    return server


def _section(
    kind, *, server=None, mode="scheduled", switches=None, library_ids=None, ready=True, capacity=2, probe_error=None
):
    """The kind's section and its Plex-job row (None when there is none).

    ``switches`` are Plex's per-library answers (on in both of this app's libraries when not given), or the error
    reading them raises.
    """
    server = server or _plex()
    config = ServerConfig(
        id="p1",
        type=ServerType.PLEX,
        name="Plex",
        enabled=True,
        url="http://plex",
        auth={},
        libraries=[
            Library(id="1", name="Films", remote_paths=(), enabled=True, kind="movie"),
            Library(id="2", name="TV", remote_paths=(), enabled=True, kind="episode"),
            Library(id="3", name="Music", remote_paths=(), enabled=True, kind="track"),
        ],
        **{kind.block: {"enabled": True, "library_ids": library_ids}},
    )
    if switches is None:
        switches = {"1": {kind.switch: True}, "2": {kind.switch: True}}
    read = {"side_effect": switches} if isinstance(switches, Exception) else {"return_value": switches}
    with (
        patch(kind.capability, return_value=MagicMock(ready=ready, message="Not ready"), side_effect=probe_error),
        patch("media_preview_generator.worker_groups.future_capacity", return_value=capacity),
        patch("media_preview_generator.servers.voice_readiness.verify_pinned"),
        patch("media_preview_generator.servers.plex_scheduled_jobs.read_library_prefs", **read),
    ):
        section = kind.build(server, config, None if mode is None else {kind.pref: mode})
    return section, next((row for row in section["checks"] if row["id"] == kind.row_id), None)


def test_server_wide_never_passes_without_reading_libraries(kind):
    server = _plex()

    section, row = _section(kind, server=server, mode="never")

    assert row["ok"] is True and section["ok"] is True
    assert row["label"] == kind.label_off
    assert row["actions"] == {} and row["reason"] is None
    server._connect.assert_not_called()


@pytest.mark.parametrize(
    ("mode", "current"),
    [("scheduled", "As a scheduled task"), ("asap", "As a scheduled task and when media is added")],
)
def test_plex_on_with_no_other_video_library_offers_server_wide_never(kind, mode, current):
    section, row = _section(kind, mode=mode)

    assert row["ok"] is False and section["ok"] is False
    assert row["label"] == kind.label_on
    assert row["current"] == f"{current}; on in Films, TV"
    assert row["recommended"] == "Never"
    assert row["reason"] == kind.reason_in_films_and_tv
    assert row["fix_label"] == "Set to Never" and row["fix_action"] == "disable"
    action = row["actions"]["disable"]
    assert action["action"] == kind.never_action
    assert all(term in action["confirm"]["body"] for term in kind.never_body_terms)
    assert row["bulk"] is False and row["meta"] == {"flag": kind.pref}
    assert row["severity"] == "recommended" and "fix_where" not in row and "informational" not in row


@pytest.mark.parametrize("mode", [None, "new-value", []])
def test_an_unknown_or_missing_server_setting_adds_no_row(kind, mode):
    section, row = _section(kind, mode=mode)

    assert row is None and section["ok"] is True


@pytest.mark.parametrize("section_type", ["movie", "show"])
def test_a_video_library_this_app_does_not_use_gets_the_per_library_fix(kind, section_type):
    """Only the libraries still on are named and switched off."""
    switches = {"1": {kind.switch: False}, "2": {kind.switch: True}}

    section, row = _section(kind, server=_plex(("5", section_type)), switches=switches)

    assert row["ok"] is False and section["ok"] is False
    assert "TV" in row["reason"] and "Films" not in row["reason"]
    assert row["current"] == "As a scheduled task; on in TV"
    assert row["recommended"] == "Off in Films, TV"
    assert row["fix_label"] == "Turn off in this app's libraries"
    action = row["actions"]["disable"]
    assert action["action"] == kind.library_action
    assert action["args"] == {"library_ids": ["2"]}
    assert "every other library" in action["confirm"]["body"] and "TV" in action["confirm"]["body"]
    assert row["bulk"] is False


def test_a_photo_library_does_not_count_as_another_library(kind):
    _, row = _section(kind, server=_plex(("7", "photo")))

    assert row["actions"]["disable"]["action"] == kind.never_action


@pytest.mark.parametrize(
    ("kind", "action"),
    [(_LOUDNESS, _LOUDNESS.library_action), (_VOICE, _VOICE.never_action)],
    ids=["loudness", "voice"],
)
def test_a_music_library_counts_for_loudness_only(kind, action):
    """Plex's loudness setting covers music, which this app doesn't analyze; music has no voice activity."""
    _, row = _section(kind, server=_plex(("9", "artist")))

    assert row["actions"]["disable"]["action"] == action


def test_off_in_every_library_of_this_app_is_ok(kind):
    switches = {"1": {kind.switch: False}, "2": {kind.switch: False}}

    section, row = _section(kind, server=_plex(("5", "show")), switches=switches)

    assert row["ok"] is True and section["ok"] is True
    assert row["label"] == kind.label_off_in_libraries
    assert row["actions"] == {} and row["reason"] is None


@pytest.mark.parametrize("switches", [RuntimeError("down"), {}, {"1": {}, "2": {}}])
def test_a_library_switch_that_cant_be_read_counts_as_still_on(kind, switches):
    section, row = _section(kind, server=_plex(("5", "show")), switches=switches)

    assert row["ok"] is False and section["ok"] is False
    assert row["actions"]["disable"]["args"] == {"library_ids": ["1", "2"]}


def test_unreadable_library_list_offers_no_action(kind):
    server = _plex()
    server._connect.return_value.library.sections.side_effect = RuntimeError("down")

    section, row = _section(kind, server=server)

    assert row["ok"] is False and section["ok"] is False
    assert row["actions"] == {}
    assert "Couldn't read Plex's libraries. Try Setup Health again." in row["reason"]


def test_libraries_are_listed_once(kind):
    server = _plex(("9", "artist"))

    _section(kind, server=server)

    server._connect.return_value.library.sections.assert_called_once()


@pytest.mark.parametrize(
    "failure", [{"ready": False}, {"probe_error": RuntimeError("offline")}], ids=["unready", "probe"]
)
def test_the_row_stays_without_a_fix_while_this_app_cannot_store_the_result(kind, failure):
    section, row = _section(kind, **failure)

    assert section["ok"] is False and section["severity"] == "critical"
    assert row["ok"] is False and row["actions"] == {}
    assert f"Set to Never is unavailable until this app can store {kind.stored_noun}." in row["reason"]


@pytest.mark.parametrize("library_ids", [[], ["missing"]])
def test_no_chosen_library_offers_no_action(kind, library_ids):
    _, row = _section(kind, library_ids=library_ids)

    assert row["actions"] == {}
    assert f"Choose at least one movie or TV library for {kind.libraries_noun} to use Set to Never." in row["reason"]


def test_no_cpu_capacity_offers_no_action(kind):
    _, row = _section(kind, capacity=0)

    assert row["actions"] == {}
    assert (
        f"Add CPU workers for {kind.workers_noun} with hours outside the Pause schedule before using Set to Never."
        in row["reason"]
    )
    assert row["help_url"] == "/settings#section-workers"
