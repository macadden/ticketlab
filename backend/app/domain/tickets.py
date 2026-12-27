"""Ticket states (docs/spec/03-domain.md). The entity's rules arrive with F3 on Day 4."""

from enum import StrEnum


class TicketStatus(StrEnum):
    PENDING_PDF = "PENDING_PDF"
    ISSUED = "ISSUED"
    VOID = "VOID"  # iteration 2 (CU-16)
