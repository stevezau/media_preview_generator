"""A decision's reason is for people: code asks its rule and notes (``markers.decision_rules``), never its words."""

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

PACKAGE = Path(__file__).resolve().parents[1] / "media_preview_generator"
# Reads the words of a stored sentence, for rows from before the ids.
SENTENCE_READER = ("markers/store_rows.py", "read_sentence")
STRING_TESTS = {"startswith", "endswith", "find", "index", "count", "split", "rsplit", "partition", "removeprefix"}
REGEX_CALLS = {"match", "search", "fullmatch", "findall", "finditer"}
# ``reason`` of something that isn't a marker decision, as (file, source of the expression).
NOT_DECISIONS = {
    ("jobs/dispatch_claim.py", "requeue.reason in (REQUEUE_NODE_UNAVAILABLE, REQUEUE_NODE_NOT_STARTED)"),
    ("jobs/dispatch_claim.py", "requeue.reason == REQUEUE_NODE_UNAVAILABLE"),
    ("jobs/dispatch_claim.py", "requeue.reason == REQUEUE_NODE_NOT_STARTED"),
    ("jobs/node_members.py", "capacity.reason == _REASON_NODE_UNKNOWN"),
    ("markers/pipeline_lookups.py", "result.reason in _JOB_WIDE_REFUSALS"),
    ("markers/sources/theintrodb.py", "body.reason in (Refusal.KEY_REFUSED, Refusal.ACCOUNT_LOCKED)"),
    ("nodes/executor.py", "exc.reason != UNREACHABLE_TIMEOUT"),
    ("nodes/server/app.py", "exc.reason == protocol.NOT_VISIBLE_MISSING"),
    ("web/app.py", "exc.reason in ('network_error', 'unknown')"),
    ("web/routes/api_plex_webhook.py", "exc.reason == 'plex_pass_required'"),
    ("web/routes/api_plex_webhook.py", "exc.reason in ('missing_url', 'missing_token')"),
    ("web/webhook_router.py", "resolution.reason == _ANOTHER_PLEX"),
}
_SQL_ON_REASON = re.compile(r"\breason\s+(NOT\s+)?(LIKE|GLOB|IN|=|!=|<>)\s*[?('\"]", re.IGNORECASE)


def _is_reason(node: ast.AST) -> bool:
    """``x.reason`` or ``x["reason"]``."""
    if isinstance(node, ast.Attribute):
        return node.attr == "reason"
    return isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "reason"


def _holds_reason(node: ast.AST) -> bool:
    """The reason itself, or ``reason or ""``."""
    return _is_reason(node) or (isinstance(node, ast.BoolOp) and any(map(_is_reason, node.values)))


def _reads_words(node: ast.AST) -> bool:
    if isinstance(node, ast.Compare):
        if all(isinstance(op, ast.Is | ast.IsNot) for op in node.ops):
            return False
        return any(map(_holds_reason, (node.left, *node.comparators)))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in STRING_TESTS and _holds_reason(node.func.value):
            return True
        return node.func.attr in REGEX_CALLS and any(map(_holds_reason, node.args))
    return False


def _compared(source: str, name: str) -> list[str]:
    """The places in one module that test what a reason says."""
    tree = ast.parse(source)
    reader = {
        id(node)
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef) and (name, function.name) == SENTENCE_READER
        for node in ast.walk(function)
    }
    found = []
    for node in ast.walk(tree):
        if id(node) in reader:
            continue
        if _reads_words(node) and (name, ast.unparse(node)) not in NOT_DECISIONS:
            found.append(f"{name}:{node.lineno}: {ast.unparse(node)}")
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _SQL_ON_REASON.search(node.value):
            found.append(f"{name}:{node.lineno}: SQL tests the reason column")
    return found


def test_no_code_compares_a_decisions_reason():
    found = []
    for path in sorted(PACKAGE.rglob("*.py")):
        found += _compared(path.read_text(encoding="utf-8"), path.relative_to(PACKAGE).as_posix())
    assert not found, "Ask the decision's rule or notes instead:\n" + "\n".join(found)


@pytest.mark.parametrize(
    "source",
    [
        "d.reason == X",
        "d.reason != 'no evidence'",
        "X in d.reason",
        "X in (d.reason or '')",
        "d.reason in (A, B)",
        "row['reason'] == X",
        "d.reason.startswith(X)",
        "PATTERN.search(d.reason)",
        "sql = 'SELECT 1 FROM decisions WHERE reason LIKE ?'",
    ],
)
def test_the_check_sees_a_comparison(source):
    assert _compared(source, "markers/x.py")


@pytest.mark.parametrize("source", ["d.reason is None", "f'{d.reason}; x'", "len(d.reason)", "d.rule is X"])
def test_the_check_lets_other_uses_be(source):
    assert not _compared(source, "markers/x.py")
