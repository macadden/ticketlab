"""Storing the gateway's decision over real PostgreSQL (F2 step 4; ADR 0019; S-03, S-16, S-26)."""

import asyncio
import json
import traceback
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
import sqlalchemy.exc
import structlog
from sqlalchemy import func, select, update

from app.adapters.structlog_audit_trail import StructlogAuditTrail
from app.adapters.structlog_failure_log import StructlogFailureLog
from app.domain.audit import (
    ActorType,
    AuditAction,
    AuditEvent,
    Operation,
    Outcome,
    ResourceType,
)
from app.domain.ids import new_id
from app.domain.payments import DecisionStatus, PaymentResult
from app.infrastructure.db.models import PaymentRow
from app.infrastructure.db.unit_of_work import SqlTransactions
from app.infrastructure.logging import LogEvent, configure_logging
from app.infrastructure.logging.processors import Redact
from app.ports.errors import CommitOutcomeUnknown
from tests.factories import make_settings
from tests.integration.box_office import CARD, BoxOffice, now, open_box_office
from tests.integration.conftest import Stack
from tests.integration.lossy_proxy import lossy_proxy

APPROVED, REJECTED = DecisionStatus.APPROVED, DecisionStatus.REJECTED


@pytest.fixture
async def office(migrated_stack: Stack) -> AsyncIterator[BoxOffice]:
    async with open_box_office(migrated_stack.settings) as opened:
        yield opened


async def _payment(office: BoxOffice) -> uuid.UUID:
    """A PENDING payment, with nothing recorded or sent yet."""
    event_id, [ticket] = await office.event(10)
    buyer = await office.buyer()
    held = (await office.reserve(buyer, event_id, {ticket: 2})).reservation
    payment_id = (await office.checkout(buyer, held.id)).payment_id
    office.audit.events.clear()
    office.tasks.dispatched.clear()
    return payment_id


def _event(action: AuditAction, payment_id: uuid.UUID | None, **fields: Any) -> AuditEvent:
    stored = action is AuditAction.PAYMENT_WEBHOOK_ACCEPTED
    return AuditEvent(
        event=action,
        operation=Operation.PAYMENT_RECEIVE,
        outcome=Outcome.SUCCESS if stored else Outcome.FAILURE,
        level="info" if stored else "warning",
        actor_type=ActorType.GATEWAY,
        resource_type=ResourceType.PAYMENT,
        resource_id=payment_id,
        fields=fields,
    )


def _accepted(payment_id: uuid.UUID) -> AuditEvent:
    return _event(AuditAction.PAYMENT_WEBHOOK_ACCEPTED, payment_id)


def _conflict(payment_id: uuid.UUID) -> AuditEvent:
    return _event(AuditAction.PAYMENT_DECISION_CONFLICT, payment_id)


def _sent(office: BoxOffice) -> list[tuple[str, tuple[uuid.UUID, ...]]]:
    return [(message.task, message.args) for message in office.tasks.dispatched]


async def test_the_same_decision_three_times_is_stored_and_sent_once(office: BoxOffice) -> None:
    payment_id = await _payment(office)
    decision = await office.approval(payment_id)
    arrived = now()
    office.clock = lambda: arrived
    await office.decide(decision)
    stored = await office.payment(payment_id)
    assert stored.status == "PENDING"  # process_payment applies it
    assert stored.raw_payload == {
        "provider_ref": str(decision.provider_ref),
        "status": "approved",
        "amount_cents": decision.amount_cents,
        "currency": "ARS",
        "payment_fingerprint": CARD,
    }
    assert PaymentResult.from_stored(stored.raw_payload) == decision
    assert stored.payment_fingerprint == CARD
    assert stored.decided_at == arrived
    assert stored.recover_at == arrived + timedelta(seconds=60)
    assert stored.recovery_attempts == 0

    office.clock = lambda: arrived + timedelta(seconds=5)
    for _ in range(2):
        await office.decide(decision)
    assert await office.payment(payment_id) == stored
    assert office.audit.events == [_accepted(payment_id)]
    assert _sent(office) == [("process_payment", (payment_id,))]


@pytest.mark.parametrize(("first", "second"), [(APPROVED, REJECTED), (REJECTED, APPROVED)])
async def test_the_first_decision_wins(
    office: BoxOffice, first: DecisionStatus, second: DecisionStatus
) -> None:
    payment_id = await _payment(office)
    await office.decide(await office.approval(payment_id, status=first))
    stored = await office.payment(payment_id)
    await office.decide(await office.approval(payment_id, status=second))
    assert await office.payment(payment_id) == stored
    assert stored.raw_payload["status"] == first.value
    assert office.audit.events == [_accepted(payment_id), _conflict(payment_id)]
    assert len(_sent(office)) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"status": REJECTED},
        {"amount_cents": 1},
        {"currency": "USD"},
        {"payment_fingerprint": "0" * 64},
    ],
    ids=lambda change: next(iter(change)),
)
async def test_a_repeat_has_the_five_fields_equal(
    office: BoxOffice, change: dict[str, Any]
) -> None:
    # The fifth, provider_ref, is how the payment is found: another value is another payment.
    payment_id = await _payment(office)
    decision = await office.approval(payment_id)
    await office.decide(decision)
    await office.decide(replace(decision, **change))
    assert office.audit.events == [_accepted(payment_id), _conflict(payment_id)]


async def test_two_decisions_at_once_store_one(office: BoxOffice) -> None:
    payment_id = await _payment(office)
    decisions = [await office.approval(payment_id, status=s) for s in (APPROVED, REJECTED)]
    async with office.engine.connect() as holder:
        await holder.execute(
            select(PaymentRow.id).where(PaymentRow.id == payment_id).with_for_update()
        )
        runs = [asyncio.create_task(office.decide(decision)) for decision in decisions]
        blocked = await office.wait_until_all_block(runs)
        await holder.rollback()
        results = await asyncio.gather(*runs, return_exceptions=True)
    assert results == [None, None]
    assert office.audit.events == [_accepted(payment_id), _conflict(payment_id)]
    assert len(_sent(office)) == 1
    assert all(query.startswith("UPDATE payments") for query in blocked)


@pytest.mark.parametrize("status", ["APPROVED", "REJECTED", "REFUNDED"])
async def test_a_finished_payment_is_never_reopened(office: BoxOffice, status: str) -> None:
    payment_id = await _payment(office)
    decision = await office.approval(payment_id)
    await office.decide(decision)
    reason = "limit_exceeded" if status == "REFUNDED" else None
    async with office.engine.begin() as db:
        done = update(PaymentRow).where(PaymentRow.id == payment_id)
        await db.execute(done.values(status=status, refund_reason=reason))
    finished = await office.payment(payment_id)
    await office.decide(decision)
    await office.decide(replace(decision, status=REJECTED))
    assert await office.payment(payment_id) == finished
    assert office.audit.events == [_accepted(payment_id), _conflict(payment_id)]
    assert len(_sent(office)) == 1


async def test_a_decision_for_an_unknown_payment_is_reported(office: BoxOffice) -> None:
    known = await office.approval(await _payment(office))
    provider_ref = new_id()

    async def payments() -> int:
        async with office.engine.connect() as db:
            return (await db.scalars(select(func.count()).select_from(PaymentRow))).one()

    before = await payments()
    await office.decide(replace(known, provider_ref=provider_ref))
    assert office.audit.events == [
        _event(AuditAction.PAYMENT_UNKNOWN, None, provider_ref=str(provider_ref))
    ]
    assert _sent(office) == []
    assert await payments() == before


async def test_a_refused_message_leaves_the_decision_for_the_sweep(office: BoxOffice) -> None:
    payment_id = await _payment(office)
    office.tasks.available = False
    arrived = now()
    office.clock = lambda: arrived
    await office.decide(await office.approval(payment_id))  # the gateway still gets its answer
    [absorbed] = office.failures.errors
    assert absorbed.log_context == {"dependency": "rabbitmq"}
    assert office.audit.events == [_accepted(payment_id)]
    stored = await office.payment(payment_id)
    assert (stored.status, stored.recover_at) == ("PENDING", arrived + timedelta(seconds=60))


# --- An unknown COMMIT ----------------------------------------------------------------------------


@pytest.mark.parametrize("ending", ["stored", "not stored", "cancelled"])
async def test_nothing_is_sent_after_an_unknown_commit(migrated_stack: Stack, ending: str) -> None:
    settings = migrated_stack.settings
    async with (
        lossy_proxy(settings.db_host, settings.db_port) as proxy,
        open_box_office(settings, db_host="127.0.0.1", db_port=proxy.port) as office,
        open_box_office(settings) as seed,
    ):
        payment_id = await _payment(seed)
        decision = await seed.approval(payment_id)
        proxy.lose_answer_after(
            b"UPDATE payments", b"COMMIT", cut=ending != "cancelled", deliver=ending != "not stored"
        )
        storing = asyncio.create_task(office.decide(decision))
        async with asyncio.timeout(10):
            await proxy.lost.wait()
        if ending == "cancelled":
            storing.cancel()
        with pytest.raises((CommitOutcomeUnknown, asyncio.CancelledError)):
            await storing
        assert _sent(office) == []
        assert (await seed.payment(payment_id)).raw_payload is None or ending != "not stored"

        # The gateway got no 202, so it sends the decision again.
        await office.decide(decision)
        unknown = replace(
            _accepted(payment_id),
            event=AuditAction.COMMIT_OUTCOME_UNKNOWN,
            outcome=Outcome.UNKNOWN,
            level="warning",
        )
        stored = await seed.payment(payment_id)
        assert stored.raw_payload == decision.to_stored()
        if ending == "not stored":
            assert office.audit.events == [unknown, _accepted(payment_id)]
            assert _sent(office) == [("process_payment", (payment_id,))]
        else:  # a repeat: the sweep sends it, because its recover_at was stored with it
            assert office.audit.events == [unknown]
            assert _sent(office) == []
            assert stored.recover_at is not None


# --- What the logs show ---------------------------------------------------------------------------


@pytest.fixture
def real_logs(office: BoxOffice, capsys: pytest.CaptureFixture[str]) -> pytest.CaptureFixture[str]:
    configure_logging(make_settings("local", log_format="json", log_level="DEBUG"))
    return capsys


def _assert_clean(output: str) -> list[dict[str, Any]]:
    assert CARD not in output
    assert "raw_payload" not in output
    assert "payment_fingerprint" not in output
    return [json.loads(line) for line in output.splitlines()]


@pytest.mark.logging
async def test_s26_no_outcome_logs_the_card_or_the_payload(
    office: BoxOffice, real_logs: pytest.CaptureFixture[str]
) -> None:
    payment_id = await _payment(office)
    decision = await office.approval(payment_id)
    office.audit = StructlogAuditTrail()  # type: ignore[assignment]
    office.failures = StructlogFailureLog()  # type: ignore[assignment]
    office.tasks.available = False
    real_logs.readouterr()
    await office.decide(decision)  # stored, and its message refused
    await office.decide(decision)
    await office.decide(replace(decision, payment_fingerprint=CARD[::-1]))
    await office.decide(replace(decision, provider_ref=new_id()))
    output = real_logs.readouterr().out
    assert CARD[::-1] not in output
    assert [line["event"] for line in _assert_clean(output)] == [
        "payment.webhook_accepted",
        "dependency.unavailable",
        "payment.decision_conflict",
        "payment.unknown",
    ]


@pytest.mark.logging
async def test_s26_a_database_error_in_the_store_is_logged_without_the_card(
    office: BoxOffice, real_logs: pytest.CaptureFixture[str]
) -> None:
    decision = await office.approval(await _payment(office))
    real_logs.readouterr()
    async with office.infrastructure.resources.sessions() as session:
        with pytest.raises(sqlalchemy.exc.IntegrityError) as broken:
            async with SqlTransactions(session)() as uow:
                await uow.payments.store_decision(
                    decision,
                    decided_at=now(),
                    recover_at=None,  # type: ignore[arg-type] # refused by a CHECK
                )
    # PostgreSQL quotes the row in the DETAIL of the cause: without that this test proves nothing.
    raw = "".join(traceback.format_exception(broken.value))
    assert CARD in raw
    # On its own, because the line also loses the start of a long stack trace to its size limit.
    redacted = Redact().text(raw)
    assert "[REDACTED:detail]" in redacted
    assert CARD not in redacted
    log = structlog.get_logger("app.test")
    log.error(LogEvent.ERROR_UNHANDLED, outcome="error", exc_info=broken.value)
    output = real_logs.readouterr().out
    assert CARD not in output
    [line] = [json.loads(text) for text in output.splitlines()]
    assert line["exc_type"] == "IntegrityError"
