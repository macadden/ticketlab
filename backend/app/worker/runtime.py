"""Per-process async runtime for Celery workers (02-architecture.md "Execution model", ADR 0011).

worker_process_init (in each prefork child) calls start_worker_runtime(): one asyncio.Runner and,
inside it, the infrastructure (async engine, Redis client, adapters). Task bodies run one coroutine
through it with current_runtime().run(...). worker_process_shutdown calls stop_worker_runtime().

The module-level slot below is process state set by that signal, never at import time and never
shared across processes; it is how ADR 0011 hands the child's runtime to its tasks. It records the
pid that built it, so a runtime inherited through fork is refused instead of reused.
"""

import asyncio
import contextvars
import os
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from app.infrastructure.container import Infrastructure, build_infrastructure
from app.infrastructure.errors import ConfigurationError
from app.infrastructure.settings import Settings

# Bounds the shutdown of a recycled or stopping child: a hung Redis close or engine dispose on a
# dead peer must not keep the process alive.
SHUTDOWN_TIMEOUT_S = 5.0


@dataclass(frozen=True, slots=True)
class WorkerRuntime:
    runner: asyncio.Runner
    infrastructure: Infrastructure
    pid: int

    def run[T](self, coroutine: Coroutine[Any, Any, T]) -> T:
        # A fresh copy of the caller's context per task: values bound before the task (Celery
        # signals, correlation ids) are visible inside, and nothing a task sets leaks into the next.
        return self.runner.run(coroutine, context=contextvars.copy_context())


_runtime: WorkerRuntime | None = None


def _refuse_inherited(runtime: WorkerRuntime) -> None:
    if runtime.pid != os.getpid():
        # Built in another process (e.g. the parent before fork): its engine and sockets belong
        # there. Never reuse or close it here (ADR 0011).
        raise ConfigurationError(log_context={"reason": "worker_runtime_inherited"})


def start_worker_runtime(settings: Settings) -> WorkerRuntime:
    global _runtime
    if _runtime is not None:
        _refuse_inherited(_runtime)
        return _runtime
    runner = asyncio.Runner()
    infrastructure = build_infrastructure(settings)
    try:
        runner.run(infrastructure.start())
    except BaseException:
        # Partial start: release whatever start() created, then let the caller fail the child.
        try:
            runner.run(infrastructure.aclose())
        finally:
            runner.close()
        raise
    _runtime = WorkerRuntime(runner=runner, infrastructure=infrastructure, pid=os.getpid())
    return _runtime


async def _bounded_aclose(infrastructure: Infrastructure) -> None:
    async with asyncio.timeout(SHUTDOWN_TIMEOUT_S):
        await infrastructure.aclose()


def stop_worker_runtime() -> None:
    global _runtime
    runtime, _runtime = _runtime, None
    if runtime is None or runtime.pid != os.getpid():
        return
    try:
        runtime.run(_bounded_aclose(runtime.infrastructure))
    finally:
        runtime.runner.close()


def current_runtime() -> WorkerRuntime:
    if _runtime is None:
        # A task ran outside a prefork child (e.g. -P solo) or before worker_process_init.
        raise ConfigurationError(log_context={"reason": "worker_runtime_not_started"})
    _refuse_inherited(_runtime)
    return _runtime
