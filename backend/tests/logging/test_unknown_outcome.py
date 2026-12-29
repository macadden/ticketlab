"""commit.outcome_unknown is neither a success nor a failure for any alarm (14-logging.md; S-16)."""

import re
from collections.abc import Callable
from pathlib import Path

import pytest

from app.adapters.structlog_audit_trail import StructlogAuditTrail
from app.domain.audit import AuditAction, AuditEvent, Operation, Outcome
from tests.logging.conftest import JsonLineReader

pytestmark = pytest.mark.logging

SPEC = Path(__file__).resolve().parents[3] / "docs" / "spec" / "14-logging.md"


def test_no_metric_filter_counts_an_unknown_outcome(
    json_logging: Callable[..., None], json_lines: JsonLineReader
) -> None:
    json_logging()
    declared = AuditEvent(
        event=AuditAction.USER_PROVISIONED,  # its own line does carry a security_event
        operation=Operation.USER_PROVISION,
        outcome=Outcome.SUCCESS,
    )
    StructlogAuditTrail().record(declared.as_unknown())
    [line] = json_lines()
    assert (line["event"], line["outcome"], line["level"], line["action"]) == (
        "commit.outcome_unknown",
        "unknown",
        "warning",
        "user.provision",
    )
    assert "security_event" not in line
    alerting = SPEC.read_text().partition("## Alerting")[2].partition("\n## ")[0]
    conditions = re.findall(r'\$\.(\w+) = "([^"]+)"', alerting)
    assert len(conditions) >= 6  # the scan reads the filters of the table
    assert "outcome" not in {key for key, _ in conditions}
    assert [(key, value) for key, value in conditions if line.get(key) == value] == []
