"""AuditTrail contract: the structlog adapter (both runtimes) and the in-memory fake agree."""

import json
from collections.abc import Callable
from typing import Any

import pytest

from app.adapters.structlog_audit_trail import StructlogAuditTrail
from app.domain.audit import (
    ActorType,
    AuditAction,
    AuditEvent,
    Operation,
    Outcome,
    ResourceType,
)
from app.domain.ids import new_id
from app.infrastructure.logging import configure_logging
from app.ports.audit import AuditTrail
from tests.factories import make_settings
from tests.fakes.audit import InMemoryAuditTrail

type Recorder = Callable[[AuditEvent], dict[str, Any]]


@pytest.fixture(params=["structlog", "in_memory"])
def recorded(request: pytest.FixtureRequest, capsys: pytest.CaptureFixture[str]) -> Recorder:
    def through_structlog(event: AuditEvent) -> dict[str, Any]:
        configure_logging(make_settings("local", log_format="json"))
        trail: AuditTrail = StructlogAuditTrail()
        trail.record(event)
        line: dict[str, Any] = json.loads(capsys.readouterr().out)
        return line

    def through_memory(event: AuditEvent) -> dict[str, Any]:
        fake = InMemoryAuditTrail()
        trail: AuditTrail = fake
        trail.record(event)
        [stored] = fake.of(event.event)
        return {
            "event": stored.event.value,
            "level": stored.level,
            "action": stored.operation.value,
            "outcome": stored.outcome.value,
            "actor_type": (stored.actor_type or ActorType.ANONYMOUS).value,
            "resource_type": stored.resource_type and stored.resource_type.value,
            "resource_id": str(stored.resource_id),
            "reason": stored.reason,
            **stored.fields,
        }

    return through_structlog if request.param == "structlog" else through_memory


def test_the_fixed_schema_is_recorded(recorded: Recorder) -> None:
    resource_id = new_id()
    line = recorded(
        AuditEvent(
            event=AuditAction.INPUT_VALIDATION_FAILED,
            operation=Operation.REQUEST_VALIDATE,
            outcome=Outcome.FAILURE,
            level="warning",
            resource_type=ResourceType.EVENT,
            resource_id=resource_id,
            reason="validation_error",
            fields={"fields": "title"},
        )
    )
    expected = {
        "event": "input.validation_failed",
        "level": "warning",
        "action": "request.validate",
        "outcome": "failure",
        "actor_type": "anonymous",
        "resource_type": "event",
        "resource_id": str(resource_id),
        "reason": "validation_error",
        "fields": "title",
    }
    assert {key: line[key] for key in expected} == expected
