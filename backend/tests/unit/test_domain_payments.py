"""Payment transitions, the stored decision, refund reasons and tickets (F2, S-03, S-22)."""

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.domain.ids import new_id
from app.domain.outbox import payment_refunded, reservation_confirmed
from app.domain.payments import (
    DecisionStatus,
    Payment,
    PaymentResult,
    PaymentStatus,
    RefundReason,
    refund_reason_for,
)
from app.domain.reservations import (
    HOLD_DURATION,
    Reservation,
    ReservationItem,
    ReservationStatus,
)
from app.domain.tickets import TicketStatus, tickets_for

EXPIRES_AT = datetime(2030, 1, 1, tzinfo=UTC)
IN_TIME = EXPIRES_AT - timedelta(microseconds=1)
ACTIONS: dict[PaymentStatus, Callable[[Payment], None]] = {
    PaymentStatus.APPROVED: Payment.approve,
    PaymentStatus.REJECTED: Payment.reject,
    PaymentStatus.REFUNDED: lambda payment: payment.refund(RefundReason.LIMIT_EXCEEDED),
}


def _reservation(status: ReservationStatus = ReservationStatus.HELD) -> Reservation:
    """Three units: two of one type and one of another."""
    return Reservation(
        id=new_id(),
        buyer_id=new_id(),
        event_id=new_id(),
        created_at=EXPIRES_AT - HOLD_DURATION,
        expires_at=EXPIRES_AT,
        items=(ReservationItem(new_id(), 2, 1500), ReservationItem(new_id(), 1, 500)),
        idempotency_key="key",
        idempotency_fingerprint="f" * 64,
        status=status,
    )


def _payment(reservation: Reservation) -> Payment:
    return Payment(
        id=new_id(),
        reservation_id=reservation.id,
        provider_ref=new_id(),
        amount_cents=reservation.total_cents,
    )


def _approval(payment: Payment) -> PaymentResult:
    return PaymentResult(
        provider_ref=payment.provider_ref,
        status=DecisionStatus.APPROVED,
        amount_cents=payment.amount_cents,
        currency=payment.currency,
        payment_fingerprint="c" * 64,
    )


@pytest.mark.parametrize("target", list(ACTIONS))
def test_pending_moves_to_every_final_state(target: PaymentStatus) -> None:
    payment = _payment(_reservation())
    ACTIONS[target](payment)
    assert payment.status is target
    refunded = target is PaymentStatus.REFUNDED
    assert payment.refund_reason is (RefundReason.LIMIT_EXCEEDED if refunded else None)


@pytest.mark.parametrize("start", list(ACTIONS))
@pytest.mark.parametrize("target", list(ACTIONS))
def test_leaving_a_final_state_is_a_bug_and_changes_nothing(
    start: PaymentStatus, target: PaymentStatus
) -> None:
    payment = replace(_payment(_reservation()), status=start)
    # Not a DomainError: that would end the task as an expected outcome.
    with pytest.raises(RuntimeError):
        ACTIONS[target](payment)
    assert (payment.status, payment.refund_reason) == (start, None)


def test_the_stored_decision_has_five_fields_and_reads_back_equal() -> None:
    result = _approval(_payment(_reservation()))
    stored = json.loads(json.dumps(result.to_stored()))
    assert stored == {
        "provider_ref": str(result.provider_ref),
        "status": "approved",
        "amount_cents": 3500,
        "currency": "ARS",
        "payment_fingerprint": "c" * 64,
    }
    assert PaymentResult.from_stored(stored) == result
    assert replace(result, status=DecisionStatus.REJECTED) != result


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("amount_cents", "3500"),
        ("amount_cents", 3500.0),
        ("amount_cents", True),
        ("amount_cents", None),
        ("currency", 32),
        ("currency", None),
        ("payment_fingerprint", 7),
        ("payment_fingerprint", None),
        ("provider_ref", 7),
        ("status", None),
    ],
)
def test_s03_a_stored_field_of_another_type_raises(field: str, value: object) -> None:
    stored = _approval(_payment(_reservation())).to_stored()
    with pytest.raises(TypeError, match=field):
        PaymentResult.from_stored({**stored, field: value})


def test_a_stored_decision_with_other_fields_or_values_raises() -> None:
    stored = _approval(_payment(_reservation())).to_stored()
    missing = {name: value for name, value in stored.items() if name != "currency"}
    for wrong in (missing, {**stored, "extra": 1}, {**stored, "status": "maybe"}):
        with pytest.raises(ValueError):
            PaymentResult.from_stored(wrong)


def test_s26_the_card_and_the_jti_are_not_in_the_repr() -> None:
    reservation = _reservation()
    assert "c" * 64 not in repr(_approval(_payment(reservation)))
    for ticket in tickets_for(reservation, IN_TIME):
        assert str(ticket.jti) not in repr(ticket)


def test_a_good_approval_has_no_refund_reason() -> None:
    reservation = _reservation()
    payment = _payment(reservation)
    # 3 + 3 = 6 units: exactly the limit.
    assert (
        refund_reason_for(payment, _approval(payment), reservation, card_units=3, now=IN_TIME)
        is None
    )


@pytest.mark.parametrize("cents", [-1, 1])
def test_s03_another_amount_is_refunded(cents: int) -> None:
    reservation = _reservation()
    payment = _payment(reservation)
    result = replace(_approval(payment), amount_cents=payment.amount_cents + cents)
    reason = refund_reason_for(payment, result, reservation, card_units=0, now=IN_TIME)
    assert reason is RefundReason.AMOUNT_MISMATCH


def test_the_first_reason_wins() -> None:
    """Everything is wrong at first; each step repairs what the previous one reported."""
    reservation = _reservation(ReservationStatus.EXPIRED)
    payment = _payment(reservation)
    good = _approval(payment)
    late = EXPIRES_AT

    def reason(result: PaymentResult, now: datetime) -> RefundReason | None:
        return refund_reason_for(payment, result, reservation, card_units=4, now=now)

    assert reason(replace(good, amount_cents=1, currency="USD"), late) == "amount_mismatch"
    assert reason(replace(good, currency="USD"), late) == "currency_mismatch"
    assert reason(good, late) == "reservation_not_held"
    reservation.status = ReservationStatus.HELD
    assert reason(good, late) == "reservation_expired"
    assert reason(good, IN_TIME) == "limit_exceeded"  # 4 + 3 = 7 units


def test_one_ticket_per_unit_waiting_for_its_pdf() -> None:
    reservation = _reservation()
    tickets = tickets_for(reservation, IN_TIME)
    two, one = reservation.items
    assert [t.ticket_type_id for t in tickets] == [
        two.ticket_type_id,
        two.ticket_type_id,
        one.ticket_type_id,
    ]
    assert len({t.id for t in tickets} | {t.jti for t in tickets}) == 6
    for ticket in tickets:
        assert (ticket.reservation_id, ticket.holder_id) == (reservation.id, reservation.buyer_id)
        assert ticket.status is TicketStatus.PENDING_PDF
        assert ticket.recover_at == IN_TIME + timedelta(seconds=60)


def test_the_payment_events_carry_the_ids_of_the_spec() -> None:
    reservation = _reservation()
    payment, tickets = _payment(reservation), tickets_for(reservation, IN_TIME)
    ids = {"reservation_id": str(reservation.id), "buyer_id": str(reservation.buyer_id)}
    confirmed = reservation_confirmed(reservation, tickets)
    assert confirmed.type == "ReservationConfirmed"
    assert confirmed.payload == {**ids, "ticket_ids": [str(t.id) for t in tickets]}
    refunded = payment_refunded(payment, reservation)
    assert refunded.type == "PaymentRefunded"
    assert refunded.payload == {**ids, "payment_id": str(payment.id)}
