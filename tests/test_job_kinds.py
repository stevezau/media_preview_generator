"""The job kind tables, and the copies the dashboard's JavaScript keeps of them."""

import re
from pathlib import Path

import media_preview_generator
from media_preview_generator import job_kinds

APP_JS = (Path(media_preview_generator.__file__).parent / "web" / "static" / "js" / "app.js").read_text()


def _js_kind(name: str) -> str:
    """The value of one of app.js's ``JOB_KIND_*`` constants."""
    [value] = re.findall(rf"^const {name} = '(\w+)';", APP_JS, re.MULTILINE)
    return value


def test_every_kind_has_a_label():
    assert set(job_kinds.JOB_KIND_LABELS) == set(job_kinds.JOB_KINDS)


def test_every_kind_has_a_name_for_a_sentence():
    assert set(job_kinds.JOB_KIND_SENTENCE_NAMES) == set(job_kinds.JOB_KINDS)


def test_the_dashboard_shows_the_same_labels():
    [table] = re.findall(r"^const JOB_KINDS = \{(.*?)^\};", APP_JS, re.MULTILINE | re.DOTALL)

    labels = {_js_kind(name): label for name, label in re.findall(r"\[(JOB_KIND_\w+)\]: \{\s*label: '([^']+)'", table)}

    assert labels == job_kinds.JOB_KIND_LABELS


def test_the_dashboard_knows_which_kinds_have_their_own_runner():
    """app.js lists them by hand: a kind missing there gets the preview jobs' pause button and file list."""
    [body] = re.findall(r"^function _hasOwnRunner\(job\) \{(.*?)^\}", APP_JS, re.MULTILINE | re.DOTALL)

    kinds = {_js_kind(name) for name in re.findall(r"JOB_KIND_\w+", body)}

    assert kinds == job_kinds.SELF_PAUSED_KINDS
