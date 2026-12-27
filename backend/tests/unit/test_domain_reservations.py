from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from app.domain.errors import InvalidReservationTransition
from app.domain.ids import new_id
from app.domain.reservations import Reservation, ReservationItem, ReservationStatus, hold_expiry

NOW = datetime(2030, 1, 1, tzinfo=UTC)
ACTIONS: dict[ReservationStatus, Callable[[Reservation], None]] = {
    ReservationStatus.CONFIRMED: Reservation.confirm,
    ReservationStatus.EXPIRED: Reservation.expire,
    ReservationStatus.CANCELLED: Reservation.cancel,
}


def _reservation(status: ReservationStatus = ReservationStatus.HELD) -> Reservation:
    items = (ReservationItem(new_id(), 2, 1500), ReservationItem(new_id(), 1, 0))
    return Reservation(new_id(), new_id(), new_id(), NOW, items, status)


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


def test_total_comes_from_the_items() -> None:
    assert _reservation().total_cents == 3000
