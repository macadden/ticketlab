"""Guard R-05 (docs/spec/13-runtime.md): no process pools that would rely on fork semantics."""

import ast

import pytest

from tests.runtime._modules import APP_DIR, LAMBDAS_DIR, python_sources

pytestmark = pytest.mark.runtime

POOL_CALLS = {"ProcessPoolExecutor", "Pool", "set_start_method"}


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def test_no_process_pool_without_explicit_mp_context() -> None:
    offences: list[str] = []
    for source, tree in python_sources(APP_DIR, LAMBDAS_DIR):
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) in POOL_CALLS:
                if _call_name(node) == "set_start_method" or not any(
                    keyword.arg == "mp_context" for keyword in node.keywords
                ):
                    offences.append(f"{source}:{node.lineno} {_call_name(node)}")
    assert offences == []
