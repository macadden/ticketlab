"""FailureLog over the shared error logger (14-logging.md; S-27). Same in both runtimes."""

from app.infrastructure.logging.handled import log_handled_error
from app.ports.errors import InfrastructureError


class StructlogFailureLog:
    def handled(self, error: InfrastructureError) -> None:
        log_handled_error(error)
