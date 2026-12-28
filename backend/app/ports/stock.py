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
        """Give the units back. A missing counter is skipped: PostgreSQL reloads it later."""
        ...
