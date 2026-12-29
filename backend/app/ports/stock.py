"""StockCounter port: the available units kept in Redis (docs/spec/05-async.md, "Redis keys")."""

import uuid
from collections.abc import Mapping
from enum import Enum, auto
from typing import Protocol


class StockReply(Enum):
    RESERVED = auto()  # every counter was decremented
    SHORT = auto()  # at least one has too few units; nothing changed
    COLD = auto()  # at least one counter is missing; nothing changed


class StockCounter(Protocol):
    """Raises DependencyUnavailable. For reserve() and release() that is an unknown outcome: the
    change may have been applied, so neither is ever repeated."""

    async def initialise(self, available: Mapping[uuid.UUID, int]) -> None:
        """Set the units of each ticket type that has no counter yet; keep the existing ones.

        A reservation may have loaded and decremented a counter already, so it is never
        overwritten. Raises DependencyUnavailable.
        """
        ...

    async def reserve(self, units: Mapping[uuid.UUID, int]) -> StockReply:
        """Take the units of every ticket type, or of none."""
        ...

    async def release(self, units: Mapping[uuid.UUID, int]) -> None:
        """Give the units back and, in the same step, write a new release marker for each type.

        A missing counter is skipped (PostgreSQL reloads it later), but its marker is written.
        """
        ...

    # reconcile_stock only, in this order: marker(), read PostgreSQL, correct() (ADR 0017).

    async def marker(self, ticket_type_id: uuid.UUID) -> str:
        """The release marker, created in the same step if it is missing."""
        ...

    async def correct(self, ticket_type_id: uuid.UUID, *, available: int, marker: str) -> int:
        """Bring the counter towards `available`; the units added (or removed, negative).

        `available` was read from PostgreSQL after `marker`. Too many units are removed at once,
        unless the marker changed: then `available` may be older than a release. Too few are added
        only when an earlier run also saw them missing. A missing counter is left alone.
        """
        ...

    async def lock_reconcile(self) -> str | None:
        """The token of the lock, or None when another run holds it. It expires by itself."""
        ...

    async def unlock_reconcile(self, token: str) -> None:
        """Release the lock only if `token` still owns it."""
        ...
