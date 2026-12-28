"""FailureLog port (docs/spec/14-logging.md, "Implementation"; S-27; ADR 0015)."""

from typing import Protocol

from app.ports.errors import InfrastructureError


class FailureLog(Protocol):
    def handled(self, error: InfrastructureError) -> None:
        """Log, once, an infrastructure failure the service absorbs instead of raising.

        Only for that: a service that re-raises must not call it (the process boundary logs the
        error), and business outcomes go to AuditTrail. It is not a general logger.
        """
        ...
