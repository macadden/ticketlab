"""Payment states (docs/spec/03-domain.md). The entity's rules arrive with F2 on Day 4."""

from enum import StrEnum

CURRENCY = "ARS"


class PaymentStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    REFUNDED = "REFUNDED"
