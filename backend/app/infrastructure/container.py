"""Composition root: one Abstract Factory per runtime (10-design.md).

Each factory builds the complete adapter family for its runtime. Ports are added here on the day
they are built; `AwsInfrastructure` never imports anything from `app.adapters.local`.
"""

from abc import ABC, abstractmethod
from typing import assert_never

from app.infrastructure.settings import Settings


class Infrastructure(ABC):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    @abstractmethod
    def docs_enabled(self) -> bool:
        """Whether FastAPI serves /docs, /redoc and /openapi.json."""

    @abstractmethod
    async def start(self) -> None:
        """Open shared resources (engines, clients). Called from the FastAPI lifespan."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release what start() opened."""


class LocalInfrastructure(Infrastructure):
    @property
    def docs_enabled(self) -> bool:
        return True

    async def start(self) -> None:
        return None  # No shared resources yet (database and Redis arrive on Day 1B).

    async def aclose(self) -> None:
        return None


class AwsInfrastructure(Infrastructure):
    @property
    def docs_enabled(self) -> bool:
        # S-15: no interactive docs or OpenAPI document in aws.
        return False

    async def start(self) -> None:
        return None  # No shared resources yet (AWS adapters arrive on Day 8).

    async def aclose(self) -> None:
        return None


def build_infrastructure(settings: Settings) -> Infrastructure:
    match settings.runtime:
        case "local":
            return LocalInfrastructure(settings)
        case "aws":
            return AwsInfrastructure(settings)
        case _:
            # Fail closed: never fall back to an adapter family for an unknown runtime.
            assert_never(settings.runtime)
