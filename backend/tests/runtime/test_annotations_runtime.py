"""Guard R-03 (docs/spec/13-runtime.md): annotations stay resolvable at runtime under PEP 649."""

import ast
import typing

import pytest
from fastapi import APIRouter
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from sqlalchemy.orm import configure_mappers

from tests.runtime._modules import APP_DIR, app_modules, module_values_of_type, python_sources

pytestmark = pytest.mark.runtime


def test_no_future_annotations_import_in_app() -> None:
    offences = [
        str(source.relative_to(APP_DIR.parent))
        for source, tree in python_sources(APP_DIR)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
    ]
    assert offences == []


def _api_routes() -> list[APIRoute]:
    routes: list[APIRoute] = []
    for module in app_modules():
        for router in module_values_of_type(module, APIRouter):
            routes.extend(r for r in router.routes if isinstance(r, APIRoute))
    return routes


def _dependency_calls(dependant: Dependant) -> list[object]:
    calls: list[object] = []
    for sub in dependant.dependencies:
        if sub.call is not None:
            calls.append(sub.call)
        calls.extend(_dependency_calls(sub))
    return calls


def test_routes_were_found() -> None:
    assert {route.path for route in _api_routes()} >= {"/health", "/health/ready"}


def test_every_route_endpoint_and_dependency_has_resolvable_hints() -> None:
    for route in _api_routes():
        typing.get_type_hints(route.endpoint, include_extras=True)
        for call in _dependency_calls(route.dependant):
            typing.get_type_hints(call, include_extras=True)


def test_sqlalchemy_mappers_configure() -> None:
    list(app_modules())
    configure_mappers()
