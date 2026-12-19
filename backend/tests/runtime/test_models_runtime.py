"""Guard R-02 (docs/spec/13-runtime.md): Pydantic and ORM models are complete and module-level."""

import ast

import pytest
from pydantic import BaseModel

from tests.runtime._modules import (
    APP_DIR,
    LAMBDAS_DIR,
    app_modules,
    module_values_of_type,
    python_sources,
)

pytestmark = pytest.mark.runtime

MODEL_BASES = {"BaseModel", "BaseSettings", "Base", "DeclarativeBase"}


def _app_models() -> list[type[BaseModel]]:
    models: list[type[BaseModel]] = []
    for module in app_modules():
        for cls in module_values_of_type(module, type):
            if issubclass(cls, BaseModel) and cls.__module__ == module.__name__:
                models.append(cls)
    return models


def test_models_were_found() -> None:
    names = {model.__name__ for model in _app_models()}
    assert {"HealthResponse", "ReadinessResponse", "Problem", "Settings"} <= names


@pytest.mark.parametrize("model", _app_models(), ids=lambda m: f"{m.__module__}.{m.__name__}")
def test_model_is_complete_and_builds_its_schema(model: type[BaseModel]) -> None:
    assert model.__pydantic_complete__
    model.model_json_schema()


def _base_names(node: ast.ClassDef) -> set[str]:
    names: set[str] = set()
    for base in node.bases:
        if isinstance(base, ast.Name):
            names.add(base.id)
        elif isinstance(base, ast.Attribute):
            names.add(base.attr)
    return names


def test_no_model_class_is_defined_inside_a_function() -> None:
    offences: list[str] = []
    for source, tree in python_sources(APP_DIR, LAMBDAS_DIR):
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(func):
                if isinstance(node, ast.ClassDef) and _base_names(node) & MODEL_BASES:
                    offences.append(f"{source}:{node.lineno} {node.name}")
    assert offences == []
