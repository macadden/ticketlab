"""S-26: only allow-listed keys reach a line (docs/spec/14-logging.md, "Line schema")."""

from collections.abc import Callable

import pytest
import structlog

from app.infrastructure.logging import LogEvent
from app.infrastructure.logging.events import EVENT_FIELDS, SCHEMA_KEYS
from app.infrastructure.logging.processors import UnknownLogKeyError
from tests.logging.conftest import JsonLineReader

pytestmark = pytest.mark.logging

log = structlog.get_logger("app.tests.allowed_keys")


def test_unknown_key_raises_with_log_strict(json_logging: Callable[..., None]) -> None:
    json_logging(log_strict=True)
    with pytest.raises(UnknownLogKeyError) as caught:
        log.info(LogEvent.APP_STARTED, email="ana@example.com")
    # The error names the key, never the value.
    assert "email" in str(caught.value)
    assert "ana@example.com" not in str(caught.value)


def test_unknown_key_is_dropped_without_log_strict(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    json_logging(log_strict=False)
    log.info(LogEvent.APP_STARTED, email="ana@example.com", adapter_family="local")
    [line] = json_lines()
    assert "email" not in line
    assert line["adapter_family"] == "local"
    assert line["event"] == "app.started"


def test_declared_event_field_is_allowed_only_for_its_event(
    json_logging: Callable[..., None],
) -> None:
    json_logging(log_strict=True)
    log.info(LogEvent.OUTBOX_RELAYED, count=3)
    with pytest.raises(UnknownLogKeyError):
        log.info(LogEvent.APP_STOPPED, count=3)


def test_every_line_carries_the_service_fields(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    json_logging(service_name="worker-default", app_version="3f2c9e1")
    log.info(LogEvent.APP_STOPPED)
    [line] = json_lines()
    assert line["service"] == "worker-default"
    assert line["env"] == "local"
    assert line["version"] == "3f2c9e1"
    assert line["logger"] == "ticketlab.tests.allowed_keys"
    assert line["timestamp"].endswith("Z")
    assert len(line["timestamp"]) == len("2026-12-20T10:00:00.000Z")
    assert set(line) <= SCHEMA_KEYS


def test_event_fields_never_shadow_schema_keys() -> None:
    for event, fields in EVENT_FIELDS.items():
        assert not fields & SCHEMA_KEYS, event
