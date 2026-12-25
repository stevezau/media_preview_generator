"""Functions of app.js run under node, each cut from the real file."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parent.parent / "media_preview_generator" / "web" / "static" / "js" / "app.js"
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
const libraryTypeLabel = () => '';
let librariesLoadError = null;
let libraryListErrors = {json.dumps(errors)};
{_function("_libraryCheckboxes")}
{_function("_libraryListErrorsHtml")}
{_function("_renderJobLibraryList")}
_renderJobLibraryList({json.dumps(libraries)});
console.log(JSON.stringify(list.innerHTML));
"""
    return _run(snippet)


OFFLINE = [{"server_id": "s2", "server_name": "Den", "error": "failed to list libraries: timed out"}]
NO_LIBRARIES = "No libraries for this server"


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
