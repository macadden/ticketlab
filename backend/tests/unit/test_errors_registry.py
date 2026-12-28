"""The exception registry matches docs/spec/15-errors.md and the 14-logging.md events (S-27)."""

import importlib
import pickle
import pkgutil
import re
from collections import Counter
from pathlib import Path

import pytest

import app
from app.api.error_codes import concrete_errors, error_codes
from app.domain import errors as domain
from app.domain.audit import AuditAction
from app.domain.errors import TicketLabError
from app.infrastructure import errors as infrastructure
from app.infrastructure.logging import LogEvent
from app.ports import errors as ports

SPEC = Path(__file__).resolve().parents[3] / "docs" / "spec" / "15-errors.md"

# The only classes answered with the access line alone (15-errors.md, "Handler pipeline").
WITHOUT_EVENT = {
    domain.NotFound,
    domain.MalformedRequest,
    domain.IdempotencyKeyRequired,
    domain.MethodNotAllowed,
    domain.PayloadTooLarge,
    domain.UnsupportedMediaType,
}
FAMILY_STATUSES: dict[type[TicketLabError], set[int]] = {
    domain.DomainError: {404, 409, 422},
    domain.Conflict: {409},
    domain.RuleViolation: {422},
    domain.AccessError: {401, 403, 429},
    domain.RequestError: {400, 405, 413, 415, 422},
    infrastructure.InfrastructureError: {500, 503},
}
FAMILY_LEVELS: dict[type[TicketLabError], set[str]] = {
    # WARNING where the event catalogue says so (invalid_upload, idempotency_key_reused).
    domain.DomainError: {"info", "warning"},
    domain.AccessError: {"warning"},
    domain.RequestError: {"info"},
    infrastructure.InfrastructureError: {"error", "critical"},
}
# Catalogued codes whose class waits for its flow and its audit event (Day 4).
PENDING_CODES = {"ticket_not_ready", "payment_not_pending"}

ERRORS = concrete_errors()
_ROW = re.compile(r"^\| `(\w+)`( \(iteration 2\))? \| (\d{3}) \| ([^|]+) \| ([^|]+) \|", re.M)


def _catalogue() -> dict[str, tuple[int, str]]:
    """MVP rows of the API table: code -> (status, title)."""
    api = SPEC.read_text().split("### API (`/api/v1`)")[1].split("### Door check-in Lambda")[0]
    return {
        code: (int(status), title.strip())
        for code, later, status, _cls, title in _ROW.findall(api)
        if not later
    }


@pytest.mark.parametrize("cls", ERRORS, ids=lambda c: c.__name__)
def test_event_and_level_are_catalogued(cls: type[TicketLabError]) -> None:
    if cls.log_event is None:
        assert cls in WITHOUT_EVENT
    else:
        assert cls.log_event in (*LogEvent, *AuditAction)
        if cls.log_event in AuditAction:
            assert cls.operation is not None
    [levels] = [levels for base, levels in FAMILY_LEVELS.items() if issubclass(cls, base)]
    assert cls.log_level in levels


def test_only_the_pinned_classes_have_no_event() -> None:
    assert {cls for cls in ERRORS if cls.log_event is None} == WITHOUT_EVENT


@pytest.mark.parametrize("cls", ERRORS, ids=lambda c: c.__name__)
def test_status_belongs_to_the_family(cls: type[TicketLabError]) -> None:
    families = [statuses for base, statuses in FAMILY_STATUSES.items() if issubclass(cls, base)]
    assert families
    for statuses in families:
        assert cls.http_status in statuses


def test_codes_are_unique_except_internal_error() -> None:
    repeated = {code for code, n in Counter(cls.code for cls in ERRORS).items() if n > 1}
    assert repeated == {"internal_error"}


def test_registry_and_catalogue_do_not_drift() -> None:
    declared = {cls.code: (cls.http_status, cls.title) for cls in ERRORS}
    catalogue = _catalogue()
    assert len(catalogue) > 20, "the catalogue table was not parsed"
    assert set(declared).isdisjoint(PENDING_CODES), "remove the implemented code from PENDING_CODES"
    assert declared == {c: row for c, row in catalogue.items() if c not in PENDING_CODES}


def test_every_error_class_lives_in_the_three_registry_modules() -> None:
    # Problem.code's enum is built from them; a class declared elsewhere would be missing.
    for module in pkgutil.walk_packages(app.__path__, "app."):
        if ".alembic" not in module.name:
            importlib.import_module(module.name)
    homes = {cls.__module__ for cls in concrete_errors()}
    assert homes == {domain.__name__, ports.__name__, infrastructure.__name__}
    assert error_codes() == sorted({cls.code for cls in concrete_errors()})


def test_api_never_marks_a_client_error_retryable() -> None:
    retryable = {cls.__name__ for cls in ERRORS if cls.retryable}
    assert retryable == {"DependencyUnavailable", "TransactionAborted"}


def test_every_error_survives_pickling() -> None:
    # Otherwise Celery logs and stores a wrapper instead of the error (task.failed, exc_type).
    samples: list[TicketLabError] = [
        ports.DependencyUnavailable(log_context={"dependency": "redis"}),
        ports.CommitOutcomeUnknown(log_context={"dependency": "postgres"}),
        domain.RateLimited(7, log_context={"bucket": "ip"}),
        domain.Unauthenticated(domain.TokenRejection.EXPIRED),
        domain.InvalidRequest((domain.FieldError("title", "too_long", "Too long"),)),
    ]
    for error in samples:
        copy = pickle.loads(pickle.dumps(error))
        assert type(copy) is type(error)
        assert (copy.args, vars(copy)) == (error.args, vars(error))
