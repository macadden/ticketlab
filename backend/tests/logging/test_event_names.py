"""S-26 (CWE-117): event names are constants from the catalogue (docs/spec/14-logging.md).

AST scan of app/: the event argument of every logger call is a LogEvent (or, from Day 2,
AuditAction) member, or a conversion LogEvent(<expr>) that raises for a name outside the enum (the
generic error handler reads the event from the exception class, 15-errors.md). No f-strings, `%`
or .format() in logger calls. Every LogEvent value is listed in 14-logging.md.
"""

import ast
import re
from pathlib import Path

import pytest

from app.domain.audit import AuditAction
from app.infrastructure.logging import LogEvent

pytestmark = pytest.mark.logging

BACKEND = Path(__file__).resolve().parents[2]
APP = BACKEND / "app"
SPEC = BACKEND.parent / "docs" / "spec" / "14-logging.md"
ENUMS = frozenset({"LogEvent", "AuditAction"})
LEVEL_METHODS = frozenset({"debug", "info", "warning", "error", "critical", "exception"})


def _is_logger(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and (node.id in {"log", "logger"} or node.id.endswith("_log"))


def _logger_calls() -> list[tuple[Path, ast.Call, ast.expr | None]]:
    found: list[tuple[Path, ast.Call, ast.expr | None]] = []
    for path in sorted(APP.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if not _is_logger(node.func.value):
                continue
            method = node.func.attr
            if method in LEVEL_METHODS:
                found.append((path, node, node.args[0] if node.args else None))
            elif method == "log":
                found.append((path, node, node.args[1] if len(node.args) > 1 else None))
    return found


def _is_catalogue_event(arg: ast.expr | None) -> bool:
    if isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name):
        return arg.value.id in ENUMS
    if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name):
        return arg.func.id in ENUMS and len(arg.args) == 1
    return False


def _is_formatting(node: ast.AST) -> bool:
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return isinstance(node.left, ast.Constant) and isinstance(node.left.value, str)
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
    )


def test_scan_finds_the_logger_calls() -> None:
    # Guards the scanner itself: the middleware's access line must be found.
    assert any(path.name == "middleware.py" for path, _, _ in _logger_calls())


def test_every_logger_call_uses_a_catalogue_event() -> None:
    offenders = [
        f"{path.relative_to(BACKEND)}:{call.lineno}"
        for path, call, event in _logger_calls()
        if not _is_catalogue_event(event)
    ]
    assert offenders == []


def test_no_string_formatting_in_logger_calls() -> None:
    offenders = [
        f"{path.relative_to(BACKEND)}:{call.lineno}"
        for path, call, _ in _logger_calls()
        if any(
            _is_formatting(node) for arg in [*call.args, *call.keywords] for node in ast.walk(arg)
        )
    ]
    assert offenders == []


def test_every_event_is_in_the_spec_catalogue() -> None:
    # The first cell of a row may name several events (and a `sec` name, which has no dot).
    cells = re.findall(r"^\| (`[^|]+)\|", SPEC.read_text(), flags=re.MULTILINE)
    catalogued = {name for cell in cells for name in re.findall(r"`([a-z_]+(?:\.[a-z_]+)+)`", cell)}
    assert {event.value for event in (*LogEvent, *AuditAction)} <= catalogued


def test_no_name_is_both_a_log_event_and_an_audit_action() -> None:
    assert {e.value for e in LogEvent}.isdisjoint(a.value for a in AuditAction)


def test_event_values_follow_the_naming_rule() -> None:
    for event in (*LogEvent, *AuditAction):
        assert re.fullmatch(r"[a-z_]+(\.[a-z_]+)+", event.value), event
