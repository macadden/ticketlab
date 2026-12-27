"""Identifier generation for every primary key (backend rules: Identifiers).

UUIDv7 ids sort by creation time. They are not secrets and never authorise anything:
ownership or assignment is always checked separately.
"""

import uuid


def new_id() -> uuid.UUID:
    """Return a new UUIDv7. The only place in the repository that creates one."""
    return uuid.uuid7()  # noqa: TID251 - the single allowed call; everything else uses new_id()


def parse_id(value: str) -> uuid.UUID:
    """Parse an identifier TicketLab created (never a token's sub, S-28)."""
    return uuid.UUID(value)
