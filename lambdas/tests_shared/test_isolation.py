"""Lambdas never import backend/ code (10-design.md "Dependency rule", .claude/rules/lambdas.md).

The backend loads some handlers in-process locally; an import of `app` would pass there and fail
in AWS, so it is caught here for every function.
"""

import ast
from pathlib import Path

LAMBDAS_DIR = Path(__file__).resolve().parents[1]
BACKEND_PACKAGES = {"app", "backend"}


def _imported_roots(tree: ast.AST) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_no_lambda_imports_backend_code() -> None:
    offences = []
    for source in sorted(LAMBDAS_DIR.rglob("*.py")):
        if ".venv" in source.parts:
            continue
        roots = _imported_roots(ast.parse(source.read_text(), filename=str(source)))
        offences.extend(f"{source.relative_to(LAMBDAS_DIR)}: {name}" for name in roots & BACKEND_PACKAGES)
    assert offences == []
