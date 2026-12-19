"""Composition root: one Abstract Factory per runtime (10-design.md).

This module holds the shared base and build_infrastructure(); each family lives in its own module
(local_infrastructure.py, aws_infrastructure.py) and builds the complete adapter family for its
runtime. Ports are added on the day they are built.

Shared resources (async engine, Redis client) are created in start(), called from the FastAPI
lifespan or from worker_process_init inside the worker's asyncio.Runner (ADR 0011), and released
in aclose(). Nothing is created at import time or in __init__.
"""

import asyncio
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import assert_never

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from app.infrastructure.broker import broker_url
from app.infrastructure.db.engine import create_app_engine
from app.infrastructure.errors import ConfigurationError, DependencyUnavailable
from app.infrastructure.readiness import check_dependencies
from app.infrastructure.redis_client import create_redis
from app.infrastructure.settings import Settings

# /health/ready is unauthenticated and exempt from rate limits (06-api.md): one probe at a time and
# its outcome reused for this long, so the request rate never becomes the dependency-probe rate.
READINESS_CACHE_S = 5.0


@dataclass(frozen=True, slots=True)
class SharedResources:
    engine: AsyncEngine
    redis: Redis


class Infrastructure(ABC):
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._resources: SharedResources | None = None
        self._ready_lock = asyncio.Lock()
        self._ready_valid_until = 0.0
        self._ready_failure: DependencyUnavailable | None = None

    @property
    @abstractmethod
    def docs_enabled(self) -> bool:
        """Whether FastAPI serves /docs, /redoc and /openapi.json."""

    @property
    def resources(self) -> SharedResources:
        if self._resources is None:
            raise ConfigurationError(log_context={"reason": "infrastructure_not_started"})
        return self._resources

    async def start(self) -> None:
        if self._resources is None:
            self._resources = SharedResources(
                engine=create_app_engine(self.settings),
                redis=create_redis(self.settings),
            )

    async def aclose(self) -> None:
        resources, self._resources = self._resources, None
        if resources is not None:
            await resources.redis.aclose()
            await resources.engine.dispose()

    async def check_ready(self) -> None:
        """Raise DependencyUnavailable unless PostgreSQL, Redis and RabbitMQ answer.

        Single-flight with a short cache (READINESS_CACHE_S): concurrent callers wait for the one
        probe in progress, and callers inside the window get its outcome without a new probe.
        """
        resources = self.resources
        async with self._ready_lock:
            if time.monotonic() < self._ready_valid_until:
                if self._ready_failure is not None:
                    raise DependencyUnavailable(log_context=self._ready_failure.log_context)
                return
            try:
                await check_dependencies(
                    resources.engine, resources.redis, broker_url(self.settings)
                )
                self._ready_failure = None
            except DependencyUnavailable as exc:
                self._ready_failure = exc
                raise
            finally:
                self._ready_valid_until = time.monotonic() + READINESS_CACHE_S


def build_infrastructure(settings: Settings) -> Infrastructure:
    match settings.runtime:
        # Each family is imported only for its own runtime, so an aws process never loads
        # app.adapters.local (dev tokens, Lambda runner) at all (10-design.md, S-15).
        case "local":
            from app.infrastructure.local_infrastructure import LocalInfrastructure

            return LocalInfrastructure(settings)
        case "aws":
            from app.infrastructure.aws_infrastructure import AwsInfrastructure

            return AwsInfrastructure(settings)
        case _:
            # Fail closed: never fall back to an adapter family for an unknown runtime.
            assert_never(settings.runtime)
