"""Levels and the last-resort handlers (14-logging.md, "Levels"; 15-errors.md; S-27)."""

from collections.abc import Callable
from typing import Any

import pytest
import structlog
from fastapi import FastAPI

from app.infrastructure.errors import DependencyUnavailable
from app.infrastructure.logging import LogEvent
from app.infrastructure.logging.configure import configure_logging
from app.main import create_app
from tests.conftest import running_client
from tests.factories import make_settings
from tests.logging.conftest import JsonLineReader, LineReader

pytestmark = pytest.mark.logging

_SEVERE = {"warning", "error", "critical"}


def _app() -> FastAPI:
    app = create_app(make_settings("local", log_format="json"))

    @app.get("/api/v1/test-boom")
    async def boom() -> None:
        raise RuntimeError("unexpected: ana.perez@example.com")

    @app.get("/api/v1/test-down")
    async def down() -> None:
        raise DependencyUnavailable(log_context={"dependency": "redis"})

    return app


def _events(lines: list[dict[str, Any]], event: str) -> list[dict[str, Any]]:
    return [line for line in lines if line["event"] == event]


async def test_404_logs_nothing_at_warning_or_above(json_lines: JsonLineReader) -> None:
    async with running_client(_app()) as client:
        assert (await client.get("/api/v1/missing")).status_code == 404
    assert [line for line in json_lines() if line["level"] in _SEVERE] == []


async def test_unexpected_exception_logs_exactly_one_error_unhandled(
    json_lines: JsonLineReader,
) -> None:
    async with running_client(_app()) as client:
        response = await client.get("/api/v1/test-boom")
    assert response.status_code == 500
    body = response.json()
    request_id = response.headers["X-Request-ID"]
    # S-27: no detail, no exception text; request_id only.
    assert body == {
        "type": "https://ticketlab.dev/errors/internal_error",
        "title": "Internal error",
        "status": 500,
        "code": "internal_error",
        "request_id": request_id,
    }
    lines = json_lines()
    severe = [line for line in lines if line["level"] in _SEVERE]
    assert len(severe) == 1
    [error] = severe
    assert error["event"] == "error.unhandled"
    assert error["level"] == "error"
    assert error["outcome"] == "error"
    assert error["request_id"] == request_id
    assert error["exc_type"] == "RuntimeError"
    assert "test-boom" in error["exc_info"] or "boom" in error["exc_info"]
    assert "ana.perez" not in error["exc_info"]
    [access] = _events(lines, "http.request.completed")
    assert access["status"] == 500


async def test_handled_dependency_error_logs_once_without_stack(
    json_lines: JsonLineReader,
) -> None:
    async with running_client(_app()) as client:
        response = await client.get("/api/v1/test-down")
    assert response.status_code == 503
    assert response.json()["request_id"] == response.headers["X-Request-ID"]
    lines = json_lines()
    severe = [line for line in lines if line["level"] in _SEVERE]
    assert len(severe) == 1
    [line] = severe
    assert line["event"] == "dependency.unavailable"
    assert line["level"] == "error"
    assert line["dependency"] == "redis"
    assert line["error_code"] == "service_unavailable"
    assert "exc_info" not in line


def test_failing_processor_falls_back_to_a_minimal_line(
    monkeypatch: pytest.MonkeyPatch, raw_lines: LineReader
) -> None:
    # 14-logging.md: logging never breaks a request. Without log_strict a processor failure
    # yields timestamp, level, event and request_id, and the caller never sees an exception.
    from app.infrastructure.logging import processors

    def broken(_logger: object, _method: str, _event_dict: object) -> object:
        raise RuntimeError("processor bug")

    monkeypatch.setattr(processors, "sanitize", broken)
    from app.infrastructure.logging import configure

    monkeypatch.setattr(configure, "sanitize", broken)
    configure_logging(make_settings("local", log_format="json", log_strict=False))
    structlog.contextvars.bind_contextvars(request_id="019a4b7e-6c1d-7f3a-9b2e-5d8c4a1f0e77")
    try:
        structlog.get_logger("app.tests.levels").info(LogEvent.APP_STOPPED, reason="x")
    finally:
        structlog.contextvars.clear_contextvars()
    [line] = raw_lines()
    assert line.startswith("{") and '"event": "app.stopped"' in line
    assert '"request_id": "019a4b7e-6c1d-7f3a-9b2e-5d8c4a1f0e77"' in line
    assert "reason" not in line


def test_debug_is_dropped_at_info(json_logging: Callable[..., None], raw_lines: LineReader) -> None:
    json_logging()
    structlog.get_logger("app.tests.levels").debug(LogEvent.APP_STOPPED)
    assert raw_lines() == []
