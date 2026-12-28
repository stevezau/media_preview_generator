"""Pure functions of ``static/js/app.js``, run under node."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[2] / "media_preview_generator" / "web" / "static" / "js" / "app.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")


def _function(name: str) -> str:
    source = APP_JS.read_text()
    match = re.search(rf"^(?:async )?function {name}\(.*?^}}$", source, re.DOTALL | re.MULTILINE)
    assert match, f"app.js has no function {name}"
    return match.group(0)


def _run(snippet: str):
    """The JSON document the snippet prints."""
    result = subprocess.run([NODE, "-e", snippet], capture_output=True, text=True, timeout=10, check=True)
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        ({"error": "No such job", "message": "other"}, "No such job"),
        ({"message": " Busy "}, "Busy"),
        ({"error": {"code": 1}}, ""),
        (None, ""),
    ],
)
def test_an_answers_reason_is_its_error_then_its_message(data, reason: str) -> None:
    assert _run(f"{_function('apiReason')}\nconsole.log(JSON.stringify(apiReason({json.dumps(data)})));") == reason


def _library_list(libraries: list, errors: list) -> str:
    """The HTML the library picker draws for one GET /api/libraries answer."""
    snippet = f"""
const list = {{ innerHTML: '', querySelectorAll: () => [] }};
const document = {{ getElementById: (id) => id === 'jobLibraryList' ? list : null, querySelectorAll: () => [] }};
const escapeHtml = (s) => String(s).replace(/</g, '&lt;');
const _vendorLogo = () => '';
const _libraryDomId = () => 'x';
const libraryTypeLabel = (lib) => lib.type || '';
let librariesLoadError = null;
let libraryListErrors = {json.dumps(errors)};
{_function("_libraryCheckboxes")}
{_function("_libraryListErrorsHtml")}
{_function("_libraryTypeTag")}
{_function("_renderJobLibraryList")}
_renderJobLibraryList({json.dumps(libraries)});
console.log(JSON.stringify(list.innerHTML));
"""
    return _run(snippet)


OFFLINE = [{"server_id": "s2", "server_name": "Den", "error": "failed to list libraries: timed out"}]
NO_LIBRARIES = "No libraries for this server"


@pytest.mark.parametrize(("name", "shown"), [("Movies", False), ("movies", False), ("Kids", True)])
def test_a_library_shows_its_type_only_when_its_name_does_not_say_it(name: str, shown: bool) -> None:
    html = _library_list([{"id": "1", "name": name, "type": "Movies", "server_id": "s1", "server_name": "Loft"}], [])
    assert name in html
    assert ('<span class="ov-lib-tag">Movies</span>' in html) is shown


def test_a_server_that_could_not_be_listed_is_named_with_its_reason() -> None:
    html = _library_list([{"id": "1", "name": "Films", "server_id": "s1", "server_name": "Loft"}], OFFLINE)

    assert "Couldn't load libraries from <strong>Den</strong>: failed to list libraries: timed out" in html
    assert "Films" in html


def test_every_server_offline_does_not_advise_adding_a_library() -> None:
    html = _library_list([], OFFLINE)

    assert "Den" in html
    assert NO_LIBRARIES not in html


def test_an_empty_list_without_errors_says_where_to_add_a_library() -> None:
    assert NO_LIBRARIES in _library_list([], [])


@pytest.mark.parametrize(
    ("extra", "message", "tone"),
    [
        ({}, "Job abcdef12 is pending.", "success"),
        ({"processing_paused": True}, "Job abcdef12 is pending. The Pause schedule still holds it.", "warning"),
    ],
)
def test_a_rerun_says_when_the_pause_schedule_still_holds_the_job(extra: dict, message: str, tone: str) -> None:
    snippet = f"""
const apiPost = async () => ({json.dumps({"id": "abcdef12-0000", **extra})});
const loadJobs = () => {{}};
const loadJobStats = () => {{}};
const showToast = (title, text, type) => console.log(JSON.stringify([text, type]));
{_function("reprocessJob")}
reprocessJob('old');
"""
    assert _run(snippet) == [message, tone]


def test_every_marker_source_has_a_card_name_a_sentence_name_and_an_explanation() -> None:
    from media_preview_generator.marker_types import Source
    from media_preview_generator.markers.carry_over import CARRIED_OVER

    table = re.search(r"^const MARKER_SOURCE_INFO = \{.*?^\};$", APP_JS.read_text(), re.DOTALL | re.MULTILINE)
    assert table
    info = _run(f"{table.group(0)}\nconsole.log(JSON.stringify(MARKER_SOURCE_INFO));")

    assert set(info) == {source.value for source in Source} | {CARRIED_OVER}
    assert all(entry["name"] and entry["inline"] and entry["about"] for entry in info.values())


def _pager(page: int, total_pages: int) -> str:
    """The HTML renderPager draws for one page of a list."""
    snippet = f"""
const controls = {{ innerHTML: '' }};
{_function("renderPager")}
renderPager(controls, {page}, {total_pages}, () => {{}});
console.log(JSON.stringify(controls.innerHTML));
"""
    return _run(snippet)


def test_the_pager_draws_buttons_that_cannot_be_reached_when_they_lead_nowhere() -> None:
    buttons = re.findall(r"<button [^>]*>", _pager(1, 3))

    assert len(buttons) == 5, "previous, three pages, next"
    assert all('type="button"' in b for b in buttons)
    assert " disabled" in buttons[0] and 'aria-label="Previous"' in buttons[0]
    assert 'aria-current="page"' in buttons[1]
    assert not any(" disabled" in b for b in buttons[1:])
    assert "<a " not in _pager(1, 3)


@pytest.mark.parametrize(
    ("seconds_ago", "text"),
    [(0, "just now"), (30, "30s ago"), (600, "10 min ago"), (7200, "2 h ago"), (3 * 86400, "3 d ago")],
)
def test_a_past_moment_is_worded_one_way(seconds_ago: int, text: str) -> None:
    snippet = f"""
{_function("relativeTimeText")}
console.log(JSON.stringify(relativeTimeText(Date.now() - {seconds_ago} * 1000)));
"""
    assert _run(snippet) == text


def test_a_moment_over_a_week_old_is_worded_as_its_date() -> None:
    snippet = f"""
{_function("relativeTimeText")}
console.log(JSON.stringify(relativeTimeText(Date.UTC(2020, 2, 5, 12))));
"""
    assert _run(snippet) == _run(
        "console.log(JSON.stringify(new Date(Date.UTC(2020, 2, 5, 12)).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })))"
    )


def test_a_click_on_a_reveal_button_shows_the_secret_and_the_next_one_hides_it() -> None:
    snippet = f"""
const input = {{ type: 'password' }};
const icon = {{ className: '' }};
const state = {{ 'aria-pressed': 'false' }};
const button = {{
    parentElement: {{ querySelector: () => input }},
    querySelector: () => icon,
    getAttribute: (name) => state[name],
    setAttribute: (name, value) => {{ state[name] = value; }},
}};
const event = {{ target: {{ closest: (sel) => sel === '[data-toggle-secret]' ? button : null }} }};
{_function("setSecretShown")}
{_function("_onSecretToggleClick")}
const seen = [];
for (let i = 0; i < 2; i++) {{
    _onSecretToggleClick(event);
    seen.push([input.type, state['aria-pressed'], icon.className]);
}}
console.log(JSON.stringify(seen));
"""
    assert _run(snippet) == [["text", "true", "bi bi-eye-slash"], ["password", "false", "bi bi-eye"]]


def test_a_patch_sends_its_body_and_a_callers_headers_go_with_the_request() -> None:
    patch = re.search(r"^function apiPatch\(.*$", APP_JS.read_text(), re.MULTILINE)
    get = re.search(r"^function apiGet\(.*$", APP_JS.read_text(), re.MULTILINE)
    assert patch and get
    snippet = f"""
const sent = [];
const fetch = async (url, options) => {{ sent.push([url, options]); return {{ ok: true, status: 200, json: async () => ({{}}) }}; }};
{_function("apiRequest")}
{_function("_apiCall")}
{patch.group(0)}
{get.group(0)}
apiPatch('/a', {{ x: 1 }}).then(() => apiGet('/b', {{ headers: {{ 'X-Plex-Token': 't' }} }}))
    .then(() => console.log(JSON.stringify(sent)));
"""
    assert _run(snippet) == [
        ["/a", {"method": "PATCH", "headers": {"Content-Type": "application/json"}, "body": '{"x":1}'}],
        ["/b", {"method": "GET", "headers": {"X-Plex-Token": "t"}}],
    ]


@pytest.mark.parametrize(
    ("schedule", "label"),
    [
        ({"library_ids": [], "library_name": "All Libraries"}, "All libraries"),
        ({"library_ids": [], "library_id": None, "library_name": ""}, "All libraries"),
        ({"library_ids": ["1"], "library_name": "Films"}, "Films"),
        ({"library_id": "1", "library_name": "Films"}, "Films"),
    ],
    ids=["saved-with-the-old-words", "no-name", "picked", "single-id-only"],
)
def test_a_schedule_is_named_by_the_libraries_it_picks(schedule: dict, label: str) -> None:
    constant = re.search(r"^const ALL_LIBRARIES_LABEL = .*$", APP_JS.read_text(), re.MULTILINE)
    assert constant
    snippet = f"""
{constant.group(0)}
{_function("scheduleLibraryLabel")}
console.log(JSON.stringify(scheduleLibraryLabel({json.dumps(schedule)})));
"""
    assert _run(snippet) == label


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0s"), (6, "6s"), (68, "1m 8s"), (8040, "2h 14m"), (3600, "1h"), (68.9, "1m 8s"), (-5, "0s")],
)
def test_format_duration_counts_hours_minutes_and_seconds(seconds, text):
    assert _run(f"{_function('formatDuration')}\nconsole.log(JSON.stringify(formatDuration({seconds})));") == text


@pytest.mark.parametrize(
    ("progress", "text"),
    [
        ({"processed_items": 12, "total_items": 3000}, "12 of 3,000 files"),
        ({"total_items": 2}, "0 of 2 files"),
        ({"processed_items": 0, "total_items": 1}, ""),
        ({"processed_items": 5, "total_items": 0}, ""),
        (None, ""),
    ],
)
def test_the_count_under_a_jobs_bar_names_its_files_and_is_left_out_for_one_file(progress, text: str) -> None:
    snippet = f"""
{_function("countNoun")}
{_function("_queueFilesText")}
console.log(JSON.stringify(_queueFilesText({json.dumps(progress)})));
"""
    assert _run(snippet) == text


@pytest.mark.parametrize(
    ("job", "text"),
    [
        ({"progress": {"current_item": "0/1 completed", "processed_items": 0, "total_items": 1}}, ""),
        (
            {"progress": {"current_item": "Checking existing previews… 3/10", "processed_items": 3, "total_items": 10}},
            "Checking existing previews",
        ),
        (
            {"config": {"resource_wait": {"reason": "No free GPU"}}, "progress": {"current_item": "Starting 2 files…"}},
            "No free GPU",
        ),
        ({}, ""),
    ],
)
def test_a_jobs_activity_is_its_wait_or_step_without_the_count(job: dict, text: str) -> None:
    snippet = f"""
{_function("_dedupeActivityCount")}
{_function("_jobActivity")}
console.log(JSON.stringify(_jobActivity({json.dumps(job)})));
"""
    assert _run(snippet) == text
