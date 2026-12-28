"""InMemoryFailureLog: lets tests assert the failures a service absorbed."""

from app.ports.errors import InfrastructureError


class InMemoryFailureLog:
    def __init__(self) -> None:
        self.errors: list[InfrastructureError] = []

    def handled(self, error: InfrastructureError) -> None:
        self.errors.append(error)
