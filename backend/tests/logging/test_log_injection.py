"""S-26 (CWE-117, ASVS 16.4.1): control characters are escaped, one call is one line."""

import json
from collections.abc import Callable

import pytest
import structlog

from app.infrastructure.logging import LogEvent
from app.infrastructure.logging.processors import MAX_STRING_CHARS
from app.main import create_app
from tests.conftest import running_client
from tests.factories import make_settings
from tests.logging.conftest import LineReader

pytestmark = pytest.mark.logging

# Header values travel as bytes (latin-1 on the server side), so U+2028 is tested in a field below.
HOSTILE = b'curl\r\n{"event": "user.provisioned", "level": "info"}\x1b[31mRED\x00\x85end'
log = structlog.get_logger("app.tests.injection")


@pytest.mark.parametrize("log_format", ["json", "console"])
async def test_hostile_user_agent_produces_one_escaped_line(
    log_format: str, raw_lines: LineReader
) -> None:
    app = create_app(make_settings("local", log_format=log_format))
    async with running_client(app) as client:
        await client.get("/api/v1/unknown", headers=[(b"User-Agent", HOSTILE)])
    access = [line for line in raw_lines() if "http.request.completed" in line]
    assert len(access) == 1
    line = access[0]
    for raw in ("\r", "\x1b", "\x00", "\x85"):
        assert raw not in line
    if log_format == "json":
        record = json.loads(line)
        assert record["event"] == "http.request.completed"
        value = record["user_agent"]
        # Escaped by sanitize as visible text, kept as inert text inside one value.
        assert "\\r\\n" in value and "\\x1b" in value and "\\x00" in value and "\\x85" in value
        assert "user.provisioned" in value
    else:
        # key=value quoting doubles the backslash of each escape.
        assert "\\\\r\\\\n" in line and "\\\\x1b" in line and "\\\\x85" in line


@pytest.mark.parametrize("log_format", ["json", "console"])
def test_unicode_line_separators_are_escaped(
    log_format: str, json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    json_logging(log_format=log_format)
    log.info(LogEvent.APP_STOPPED, reason="a\u2028b\u2029c\nd")
    [line] = raw_lines()
    assert "\u2028" not in line and "\u2029" not in line
    assert "u2028" in line and "u2029" in line


def test_long_values_are_truncated(
    json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    json_logging()
    log.info(LogEvent.APP_STOPPED, reason="x" * 10_000)
    [line] = raw_lines()
    assert len(json.loads(line)["reason"]) == MAX_STRING_CHARS


def test_stack_trace_is_escaped_and_capped(
    json_logging: Callable[..., None], raw_lines: LineReader
) -> None:
    json_logging()
    try:
        raise RuntimeError("line one\nline two " + "y" * 20_000)
    except RuntimeError:
        log.exception(LogEvent.ERROR_UNHANDLED, outcome="error")
    [line] = raw_lines()
    record = json.loads(line)
    assert "\n" not in record["exc_info"]
    assert len(line) < 16_000
