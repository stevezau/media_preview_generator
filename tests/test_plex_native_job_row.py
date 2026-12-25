"""The Setup Health row for one of Plex's own audio jobs (``servers/plex_native_job_row.py``)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from media_preview_generator.servers.base import Library
from media_preview_generator.servers.plex_native_job_row import PlexNativeJob, plex_native_job_row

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
