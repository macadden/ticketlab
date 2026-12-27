"""The ticketlab.audit stream (docs/spec/14-logging.md, "Line schema"; S-16)."""

from collections.abc import Callable

import pytest
import structlog

from app.adapters.structlog_audit_trail import SECURITY_EVENTS, StructlogAuditTrail
from app.domain.audit import AuditAction, AuditEvent, Operation, Outcome
from app.domain.ids import new_id
from tests.logging.conftest import JsonLineReader

pytestmark = pytest.mark.logging


def _event(**overrides: object) -> AuditEvent:
    values: dict[str, object] = {
        "event": AuditAction.AUTHZ_DENIED,
        "operation": Operation.REQUEST_AUTHORIZE,
        "outcome": Outcome.FAILURE,
        "level": "warning",
        **overrides,
    }
    return AuditEvent(**values)  # type: ignore[arg-type]


def test_line_has_the_audit_logger_and_the_owasp_name(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    json_logging()
    StructlogAuditTrail().record(_event())
    [line] = json_lines()
    assert line["logger"] == "ticketlab.audit"
    assert line["security_event"] == SECURITY_EVENTS[AuditAction.AUTHZ_DENIED] == "authz_fail"
    assert line["actor_type"] == "anonymous"


def test_the_actor_bound_to_the_request_is_kept(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    json_logging()
    actor_id = str(new_id())
    with structlog.contextvars.bound_contextvars(actor_type="organizer", actor_id=actor_id):
        StructlogAuditTrail().record(_event())
    [line] = json_lines()
    assert (line["actor_type"], line["actor_id"]) == ("organizer", actor_id)


def test_extra_fields_cannot_override_the_schema(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    json_logging()
    StructlogAuditTrail().record(_event(fields={"outcome": "success", "action": "x"}))
    [line] = json_lines()
    assert (line["outcome"], line["action"]) == ("failure", "request.authorize")


def test_operations_and_event_names_are_separate_vocabularies() -> None:
    assert {o.value for o in Operation}.isdisjoint(a.value for a in AuditAction)
