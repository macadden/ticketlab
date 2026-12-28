"""StockCounter port: the available units kept in Redis (docs/spec/05-async.md, "Redis keys")."""

import uuid
from collections.abc import Mapping
from typing import Protocol


class StockCounter(Protocol):
    async def initialise(self, available: Mapping[uuid.UUID, int]) -> None:
        """Set the units of each ticket type that has no counter yet; keep the existing ones.

        A reservation may have loaded and decremented a counter already, so it is never
        overwritten. Raises DependencyUnavailable.
        """
        ...
