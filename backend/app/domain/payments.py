"""Payment lifecycle and the rules of a gateway decision (03-domain.md, F2 in 04-flows.md, S-03)."""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Self

from app.domain.reservations import Reservation, ReservationStatus

CURRENCY = "ARS"
MAX_UNITS_PER_CARD = 6  # per event, confirmed purchases (business rule 11, S-22)
# How long after its creation a row whose work may have been lost is due for its sweep (ADR 0019).
RECOVER_AFTER = timedelta(seconds=60)
# The longest wait between two recoveries of the same row, and the largest power of 2 on the way to
# it. The exponent has its own cap: 60 s * 2^n is out of range for an interval at n = 38 (ADR 0019).
RECOVER_AT_MOST = timedelta(hours=1)
RECOVER_MAX_EXPONENT = 6


class PaymentStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    REFUNDED = "REFUNDED"


class DecisionStatus(StrEnum):
    """What the gateway says, in its own words; PaymentStatus is what we did with it."""

    APPROVED = "approved"
    REJECTED = "rejected"


class RefundReason(StrEnum):
    """Why an approved payment was not applied (business rule 15). Stored, never returned."""

    AMOUNT_MISMATCH = "amount_mismatch"
    CURRENCY_MISMATCH = "currency_mismatch"
    RESERVATION_NOT_HELD = "reservation_not_held"
    RESERVATION_EXPIRED = "reservation_expired"
    LIMIT_EXCEEDED = "limit_exceeded"


_TRANSITIONS: dict[PaymentStatus, frozenset[PaymentStatus]] = {
    PaymentStatus.PENDING: frozenset(
        {PaymentStatus.APPROVED, PaymentStatus.REJECTED, PaymentStatus.REFUNDED}
    ),
    PaymentStatus.APPROVED: frozenset(),
    PaymentStatus.REJECTED: frozenset(),
    PaymentStatus.REFUNDED: frozenset(),
}


_STORED_TYPES: dict[str, type] = {
    "provider_ref": str,
    "status": str,
    "amount_cents": int,
    "currency": str,
    "payment_fingerprint": str,
}


@dataclass(frozen=True, slots=True)
class PaymentResult:
    """The gateway's decision, already validated. Two are the same decision when they are equal."""

    provider_ref: uuid.UUID
    status: DecisionStatus
    amount_cents: int
    currency: str
    payment_fingerprint: str = field(repr=False)  # never logged (S-26)

    def to_stored(self) -> dict[str, str | int]:
        """The JSON of `payments.raw_payload`: these five fields and nothing else (ADR 0019)."""
        return {
            "provider_ref": str(self.provider_ref),
            "status": self.status.value,
            "amount_cents": self.amount_cents,
            "currency": self.currency,
            "payment_fingerprint": self.payment_fingerprint,
        }

    @classmethod
    def from_stored(cls, stored: Mapping[str, Any]) -> Self:
        """Reads what to_stored() wrote. Any other fields or types are a bug and raise.

        Without this an amount stored as "1000" would differ from 1000 and refund a good payment.
        """
        if stored.keys() != _STORED_TYPES.keys():
            raise ValueError("a stored decision does not have its five fields")
        for name, expected in _STORED_TYPES.items():
            if type(stored[name]) is not expected:  # isinstance() would take a bool as an int
                raise TypeError(f"{name} of a stored decision is not {expected.__name__}")
        return cls(
            provider_ref=uuid.UUID(stored["provider_ref"]),
            status=DecisionStatus(stored["status"]),
            amount_cents=stored["amount_cents"],
            currency=stored["currency"],
            payment_fingerprint=stored["payment_fingerprint"],
        )


@dataclass(slots=True)
class Payment:
    id: uuid.UUID
    reservation_id: uuid.UUID
    provider_ref: uuid.UUID
    amount_cents: int
    currency: str = CURRENCY
    status: PaymentStatus = PaymentStatus.PENDING
    refund_reason: RefundReason | None = None

    def approve(self) -> None:
        self._move_to(PaymentStatus.APPROVED)

    def reject(self) -> None:
        self._move_to(PaymentStatus.REJECTED)

    def refund(self, reason: RefundReason) -> None:
        self._move_to(PaymentStatus.REFUNDED)
        self.refund_reason = reason

    def _move_to(self, target: PaymentStatus) -> None:
        if target not in _TRANSITIONS[self.status]:
            # A bug, never an outcome: the caller checks PENDING under the row lock. A DomainError
            # would end the task as if nothing had happened (15-errors.md).
            raise RuntimeError(f"payment {self.id} cannot go from {self.status} to {target}")
        self.status = target


def refund_reason_for(
    payment: Payment,
    result: PaymentResult,
    reservation: Reservation,
    *,
    card_units: int,
    now: datetime,
) -> RefundReason | None:
    """Why this approval cannot be applied, or None to confirm. The first match wins.

    It returns the reason instead of raising it: an exception would roll the refund back.
    `card_units` are the units already confirmed in this event with the same card, read under the
    advisory lock (S-22). Everything else is read under the row locks.
    """
    if result.amount_cents != payment.amount_cents:
        return RefundReason.AMOUNT_MISMATCH
    if result.currency != payment.currency:
        return RefundReason.CURRENCY_MISMATCH
    if reservation.status is not ReservationStatus.HELD:
        return RefundReason.RESERVATION_NOT_HELD
    if reservation.is_overdue(now):
        return RefundReason.RESERVATION_EXPIRED
    if card_units + reservation.units > MAX_UNITS_PER_CARD:
        return RefundReason.LIMIT_EXCEEDED
    return None
