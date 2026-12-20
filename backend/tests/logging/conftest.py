"""Helpers for the logging tests (docs/spec/14-logging.md, "Tests")."""

import json
from collections.abc import Callable
from typing import Any

import pytest

from app.infrastructure.logging import configure_logging
from tests.factories import make_settings

type LineReader = Callable[[], list[str]]
type JsonLineReader = Callable[[], list[dict[str, Any]]]


@pytest.fixture
def raw_lines(capsys: pytest.CaptureFixture[str]) -> LineReader:
    """Every line written to stdout so far in this test (logging writes one line per record)."""

    def read() -> list[str]:
        return [line for line in capsys.readouterr().out.splitlines() if line]

    return read


@pytest.fixture
def json_lines(raw_lines: LineReader) -> JsonLineReader:
    def read() -> list[dict[str, Any]]:
        return [json.loads(line) for line in raw_lines()]

    return read


@pytest.fixture
def json_logging() -> Callable[..., None]:
    """Configure logging for a local, strict, JSON-rendering process (no app needed)."""

    def configure(**overrides: Any) -> None:
        secrets = overrides.pop("secrets", ())
        overrides.setdefault("log_format", "json")
        configure_logging(make_settings("local", **overrides), secrets=secrets)

    return configure
