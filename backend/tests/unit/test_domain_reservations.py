from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from app.domain.errors import (
    InvalidReservationTransition,
    ReservationExpired,
    TicketLimitExceeded,
)
from app.domain.ids import new_id
from app.domain.reservations import (
    HOLD_DURATION,
    Reservation,
    ReservationItem,
    ReservationLine,
    ReservationStatus,
    ensure_within_limit,
    hold_expiry,
    request_fingerprint,
)

NOW = datetime(2030, 1, 1, tzinfo=UTC)
ACTIONS: dict[ReservationStatus, Callable[[Reservation], None]] = {
    ReservationStatus.CONFIRMED: Reservation.confirm,
    ReservationStatus.EXPIRED: Reservation.expire,
    ReservationStatus.CANCELLED: Reservation.cancel,
}


def _reservation(status: ReservationStatus = ReservationStatus.HELD) -> Reservation:
    items = (ReservationItem(new_id(), 2, 1500), ReservationItem(new_id(), 1, 0))
    return Reservation(
        id=new_id(),
        buyer_id=new_id(),
        event_id=new_id(),
        created_at=NOW - HOLD_DURATION,
        expires_at=NOW,
        items=items,
        idempotency_key="key",
        idempotency_fingerprint="f" * 64,
        status=status,
    )


@pytest.mark.parametrize("target", list(ACTIONS))
def test_held_moves_to_every_final_state(target: ReservationStatus) -> None:
    reservation = _reservation()
    ACTIONS[target](reservation)
    assert reservation.status is target


@pytest.mark.parametrize("start", list(ACTIONS))
@pytest.mark.parametrize("target", list(ACTIONS))
def test_no_transition_leaves_a_final_state(
    start: ReservationStatus, target: ReservationStatus
) -> None:
    reservation = _reservation(start)
    with pytest.raises(InvalidReservationTransition):
        ACTIONS[target](reservation)
    assert reservation.status is start


def test_hold_lasts_ten_minutes_or_until_the_event_starts() -> None:
    assert hold_expiry(NOW, NOW + timedelta(days=1)) == NOW + timedelta(minutes=10)
    assert hold_expiry(NOW, NOW + timedelta(minutes=3)) == NOW + timedelta(minutes=3)


def test_overdue_only_while_held() -> None:
    assert not _reservation().is_overdue(NOW - timedelta(seconds=1))
    assert _reservation().is_overdue(NOW)
    assert not _reservation(ReservationStatus.CONFIRMED).is_overdue(NOW)


def test_only_a_running_hold_can_be_paid() -> None:
    _reservation().ensure_payable(NOW - timedelta(seconds=1))
    with pytest.raises(ReservationExpired) as expired:
        _reservation().ensure_payable(NOW)
    assert expired.value.log_context["action"] == "payment.checkout"


@pytest.mark.parametrize("status", list(ACTIONS))
def test_a_finished_reservation_cannot_be_paid(status: ReservationStatus) -> None:
    # Past its deadline too: "not held" is the answer whatever the time.
    reservation = _reservation(status)
    with pytest.raises(InvalidReservationTransition) as refused:
        reservation.ensure_payable(NOW)
    assert refused.value.log_context == {
        "resource_type": "reservation",
        "resource_id": str(reservation.id),
        "action": "payment.checkout",
    }


def test_total_comes_from_the_items() -> None:
    assert _reservation().total_cents == 3000


def test_the_fingerprint_ignores_the_order_and_nothing_else() -> None:
    event, a, b = new_id(), ReservationLine(new_id(), 1), ReservationLine(new_id(), 2)
    fingerprint = request_fingerprint(event, [a, b])
    assert len(fingerprint) == 64
    assert fingerprint == request_fingerprint(event, [b, a])
    more = ReservationLine(b.ticket_type_id, 3)
    others = [
        request_fingerprint(new_id(), [a, b]),
        request_fingerprint(event, [a]),
        request_fingerprint(event, [a, more]),
    ]
    assert fingerprint not in others


def test_an_identity_holds_at_most_six_units() -> None:
    ensure_within_limit(new_id(), 4, 2)
    with pytest.raises(TicketLimitExceeded):
        ensure_within_limit(new_id(), 4, 3)
