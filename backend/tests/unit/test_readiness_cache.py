"""The readiness probe is single-flight with a short cache (security review of Day 1B, S-01/S-15).

/health/ready is unauthenticated and exempt from rate limits, so a burst of requests must not turn
into a burst of database, Redis and RabbitMQ connections.
"""

import asyncio

import pytest

from app.infrastructure import container as container_module
from app.infrastructure.container import build_infrastructure
from app.infrastructure.errors import DependencyUnavailable
from tests.factories import make_settings


async def test_concurrent_and_repeated_calls_share_one_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def probe(*_: object) -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)

    monkeypatch.setattr(container_module, "check_dependencies", probe)
    infrastructure = build_infrastructure(make_settings("local"))
    await infrastructure.start()
    try:
        await asyncio.gather(*(infrastructure.check_ready() for _ in range(20)))
        await infrastructure.check_ready()
    finally:
        await infrastructure.aclose()
    assert calls == 1


async def test_failure_is_cached_and_still_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def probe(*_: object) -> None:
        nonlocal calls
        calls += 1
        raise DependencyUnavailable(log_context={"dependency": "redis"})

    monkeypatch.setattr(container_module, "check_dependencies", probe)
    infrastructure = build_infrastructure(make_settings("local"))
    await infrastructure.start()
    try:
        for _ in range(3):
            with pytest.raises(DependencyUnavailable):
                await infrastructure.check_ready()
    finally:
        await infrastructure.aclose()
    assert calls == 1


async def test_probe_runs_again_after_the_cache_window(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def probe(*_: object) -> None:
        nonlocal calls
        calls += 1

    monkeypatch.setattr(container_module, "check_dependencies", probe)
    monkeypatch.setattr(container_module, "READINESS_CACHE_S", 0.0)
    infrastructure = build_infrastructure(make_settings("local"))
    await infrastructure.start()
    try:
        await infrastructure.check_ready()
        await infrastructure.check_ready()
    finally:
        await infrastructure.aclose()
    assert calls == 2
