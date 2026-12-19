"""Helpers for the runtime guards: walk app/ (and lambdas/) without private framework APIs."""

import ast
import importlib
import pkgutil
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

BACKEND_DIR = Path(__file__).resolve().parents[2]
APP_DIR = BACKEND_DIR / "app"
LAMBDAS_DIR = BACKEND_DIR.parent / "lambdas"
# Alembic's env.py runs migrations when imported; it is checked by the AST scans, not imported.
NOT_IMPORTABLE = ("app.infrastructure.db.alembic",)


def app_modules() -> Iterator[ModuleType]:
    import app

    for info in pkgutil.walk_packages(app.__path__, prefix="app."):
        if info.name.startswith(NOT_IMPORTABLE):
            continue
        yield importlib.import_module(info.name)


def module_values_of_type[T](module: ModuleType, kind: type[T]) -> Iterator[T]:
    """Module globals that are instances of `kind`, checked through type(value).

    isinstance() and inspect.isclass() read value.__class__, which evaluates Celery's lazy task
    proxies (and the Celery configuration with them); type(value) never goes through the proxy.
    """
    for value in list(vars(module).values()):
        if issubclass(type(value), kind):
            yield value


def python_sources(*roots: Path) -> Iterator[tuple[Path, ast.Module]]:
    for root in roots:
        for source in sorted(root.rglob("*.py")):
            if ".venv" in source.parts:
                continue
            yield source, ast.parse(source.read_text(), filename=str(source))
