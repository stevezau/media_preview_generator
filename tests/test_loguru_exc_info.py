"""loguru takes ``exc_info=True`` as a format argument and writes no traceback: ``logger.opt(exception=True)`` does."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.tooling

_PACKAGE = Path(__file__).resolve().parents[1] / "media_preview_generator"


def _is_loguru_call_with_exc_info(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not any(keyword.arg == "exc_info" for keyword in node.keywords):
        return False
    receiver = node.func
    # ``logger.warning(...)`` and ``logger.opt(...).warning(...)``: the name the chain starts from is ``logger``.
    while isinstance(receiver, ast.Attribute | ast.Call):
        receiver = receiver.value if isinstance(receiver, ast.Attribute) else receiver.func
    return isinstance(receiver, ast.Name) and receiver.id == "logger"


def test_no_loguru_call_passes_exc_info():
    offenders = [
        f"{path.relative_to(_PACKAGE.parent)}:{node.lineno}"
        for path in sorted(_PACKAGE.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if _is_loguru_call_with_exc_info(node)
    ]

    assert offenders == [], "use logger.opt(exception=True) here"
